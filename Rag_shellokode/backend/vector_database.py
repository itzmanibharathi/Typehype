# vector_database.py - MongoDB Atlas Vector Search implementation

import os
import math
import asyncio
import uuid
import logging
from datetime import datetime, timezone
from typing import List, Dict, Optional, Any
from dotenv import load_dotenv

from pymongo import ASCENDING
from pymongo.errors import OperationFailure
from voyageai import Client as VoyageClient
from voyageai.error import VoyageError

from database import db, users, vector_chunks

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

voyage_client = VoyageClient(api_key=os.getenv("VOYAGE_API_KEY"))

VOYAGE_MODEL = "voyage-context-3"
EMBEDDING_DIMENSIONS = 1024
SIMILARITY_METRIC = "cosine"
VECTOR_INDEX_NAME = "vector_index"

SAFE_BATCH_SIZE = 8
BASE_DELAY = 20
MAX_RETRIES = 10

ESTIMATED_BYTES_PER_CHUNK = 1024 * 4 + 1000
USER_STORAGE_LIMIT_MB = 500

_ALLOWED_METADATA_FILTERS = {"document_id", "source", "collection_name"}
_indexes_initialized = False


def validate_embedding(embedding: Any, expected_dim: int = EMBEDDING_DIMENSIONS) -> List[float]:
    """Validate an embedding vector and normalize elements to finite floats."""
    if not isinstance(embedding, (list, tuple)) or len(embedding) != expected_dim:
        actual = len(embedding) if isinstance(embedding, (list, tuple)) else type(embedding).__name__
        raise ValueError(f"Invalid embedding dimensions: expected {expected_dim}, got {actual}")

    normalized: List[float] = []
    for idx, val in enumerate(embedding):
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError(f"Invalid embedding value at index {idx}: {val!r}")
        normalized.append(float(val))
    return normalized


def _resolve_user_id(user_id: Optional[str] = None, collection_name: Optional[str] = None) -> Optional[str]:
    """Resolve user_id directly or from the legacy vector_collection name."""
    if user_id:
        return str(user_id)
    if collection_name:
        user_doc = users.find_one({"vector_collection": collection_name}, {"user_id": 1})
        if user_doc and user_doc.get("user_id"):
            return str(user_doc["user_id"])
    return None


def _ensure_standard_indexes() -> None:
    """Create B-tree indexes on vector_chunks for fast filtering and idempotent upserts."""
    vector_chunks.create_index("chunk_id", unique=True, background=True)
    vector_chunks.create_index([("user_id", ASCENDING), ("source", ASCENDING)], background=True)
    vector_chunks.create_index([("user_id", ASCENDING), ("document_id", ASCENDING)], background=True)
    vector_chunks.create_index([("collection_name", ASCENDING), ("source", ASCENDING)], background=True)


def _get_vector_index_status() -> Optional[Dict[str, Any]]:
    """Return the existing Atlas vector search index metadata, if present."""
    try:
        existing = list(vector_chunks.list_search_indexes(name=VECTOR_INDEX_NAME))
        return existing[0] if existing else None
    except OperationFailure as e:
        logger.warning(f"Could not list search indexes: {e}")
        return None


def ensure_vector_indexes_sync(wait_for_ready: bool = False, timeout_seconds: int = 90) -> None:
    """Ensure the collection, standard indexes, and Atlas Vector Search index exist."""
    global _indexes_initialized

    if vector_chunks.name not in db.list_collection_names():
        db.create_collection(vector_chunks.name)

    _ensure_standard_indexes()

    existing = _get_vector_index_status()
    if existing is None:
        logger.info(
            f"Creating Atlas Vector Search index '{VECTOR_INDEX_NAME}' on '{vector_chunks.name}' "
            f"(dimensions={EMBEDDING_DIMENSIONS}, similarity={SIMILARITY_METRIC})"
        )
        index_definition = {
            "fields": [
                {
                    "type": "vector",
                    "path": "embedding",
                    "numDimensions": EMBEDDING_DIMENSIONS,
                    "similarity": SIMILARITY_METRIC,
                },
                {"type": "filter", "path": "user_id"},
                {"type": "filter", "path": "document_id"},
                {"type": "filter", "path": "source"},
                {"type": "filter", "path": "collection_name"},
            ]
        }
        try:
            db.command(
                {
                    "createSearchIndexes": vector_chunks.name,
                    "indexes": [
                        {
                            "name": VECTOR_INDEX_NAME,
                            "type": "vectorSearch",
                            "definition": index_definition,
                        }
                    ],
                }
            )
        except OperationFailure as e:
            # Handle race condition if another process created the index concurrently
            if "already exists" not in str(e).lower() and "duplicate" not in str(e).lower():
                logger.error(f"Failed to create Atlas Vector Search index: {e}")
                raise

    if wait_for_ready:
        import time

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            status_doc = _get_vector_index_status()
            if status_doc and (status_doc.get("queryable") is True or status_doc.get("status") == "READY"):
                logger.info(f"Vector Search index '{VECTOR_INDEX_NAME}' is ready.")
                break
            if status_doc and status_doc.get("status") == "FAILED":
                raise RuntimeError(f"Vector Search index '{VECTOR_INDEX_NAME}' failed to build: {status_doc}")
            time.sleep(2)

    _indexes_initialized = True


async def ensure_vector_indexes(wait_for_ready: bool = False, timeout_seconds: int = 90) -> None:
    """Async wrapper to ensure vector_chunks indexes exist without blocking the event loop."""
    if _indexes_initialized and not wait_for_ready:
        return
    await asyncio.to_thread(ensure_vector_indexes_sync, wait_for_ready, timeout_seconds)


async def embed_batch_with_retry(batch: List[str]) -> List[List[float]]:
    """Generate contextualized document embeddings via Voyage AI with rate-limit backoff."""
    for attempt in range(MAX_RETRIES):
        try:
            response = await asyncio.to_thread(
                voyage_client.contextualized_embed,
                model=VOYAGE_MODEL,
                inputs=[batch],
                input_type="document",
            )
            return response.results[0].embeddings
        except VoyageError as e:
            msg = str(e).lower()
            if "rate limit" in msg or "rpm" in msg or "tpm" in msg:
                wait = BASE_DELAY + (attempt * 10)
                logger.warning(f"Rate limited. Waiting {wait}s...")
                await asyncio.sleep(wait)
                continue
            raise
        except Exception:
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(10 * (2 ** attempt))
                continue
            raise
    raise RuntimeError("Exceeded maximum retries while generating embeddings")


async def embed_and_store(
    chunks: List[str],
    source: str,
    collection_name: Optional[str] = None,
    user_id: Optional[str] = None,
    document_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> int:
    """Embed text chunks using Voyage AI and store them in MongoDB vector_chunks."""
    resolved_user_id = _resolve_user_id(user_id=user_id, collection_name=collection_name)
    if not resolved_user_id:
        raise ValueError("A valid user_id or collection_name mapped to a user is required.")

    await ensure_vector_indexes(wait_for_ready=False)

    if not chunks:
        return 0

    upload_batch_id = str(uuid.uuid4())
    stored = 0
    extra_meta = dict(metadata or {})

    for i in range(0, len(chunks), SAFE_BATCH_SIZE):
        batch = chunks[i : i + SAFE_BATCH_SIZE]
        embeddings = await embed_batch_with_retry(batch)
        now = datetime.now(timezone.utc)

        docs_to_insert = []
        for j, (emb, chunk) in enumerate(zip(embeddings, batch)):
            validated_emb = validate_embedding(emb)
            chunk_idx = i + j
            chunk_meta = {
                **extra_meta,
                "source": source,
                "chunk_index": chunk_idx,
            }
            if collection_name:
                chunk_meta["collection_name"] = collection_name

            docs_to_insert.append(
                {
                    "chunk_id": str(uuid.uuid4()),
                    "user_id": resolved_user_id,
                    "document_id": document_id,
                    "collection_name": collection_name,
                    "text": chunk,
                    "embedding": validated_emb,
                    "source": source,
                    "chunk_index": chunk_idx,
                    "metadata": chunk_meta,
                    "upload_batch_id": upload_batch_id,
                    "created_at": now,
                }
            )

        if docs_to_insert:
            vector_chunks.insert_many(docs_to_insert, ordered=True)
            stored += len(docs_to_insert)

        if i + SAFE_BATCH_SIZE < len(chunks):
            await asyncio.sleep(BASE_DELAY)

    # Atomically remove older chunks for this user's file only after all new batches succeed
    vector_chunks.delete_many(
        {
            "user_id": resolved_user_id,
            "source": source,
            "upload_batch_id": {"$ne": upload_batch_id},
        }
    )

    logger.info(
        f"Stored {stored} chunks from '{source}' for user_id={resolved_user_id} in MongoDB '{vector_chunks.name}'"
    )
    return stored


def _build_vector_search_filter(
    user_id: str,
    document_id: Optional[str] = None,
    source: Optional[str] = None,
    metadata_filters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a strict user-isolated MQL filter for MongoDB Atlas $vectorSearch."""
    conditions: List[Dict[str, Any]] = [{"user_id": user_id}]

    if document_id:
        conditions.append({"document_id": document_id})
    if source:
        conditions.append({"source": source})
    if metadata_filters:
        for key, value in metadata_filters.items():
            if key in _ALLOWED_METADATA_FILTERS and value is not None:
                conditions.append({key: value})

    if len(conditions) == 1:
        return conditions[0]
    return {"$and": conditions}


async def embed_query_with_retry(question: str) -> List[float]:
    """Generate a single query embedding via Voyage AI with rate-limit retry."""
    for attempt in range(3):
        try:
            resp = await asyncio.to_thread(
                voyage_client.contextualized_embed,
                model=VOYAGE_MODEL,
                inputs=[[question]],
                input_type="query",
            )
            return validate_embedding(resp.results[0].embeddings[0])
        except VoyageError as e:
            msg = str(e).lower()
            if ("rate limit" in msg or "rpm" in msg or "tpm" in msg) and attempt < 2:
                wait = BASE_DELAY + (attempt * 5)
                logger.warning(f"Query embedding rate limited. Waiting {wait}s...")
                await asyncio.sleep(wait)
                continue
            raise
    raise RuntimeError("Exceeded retries while generating query embedding")


async def search_relevant_chunks(
    question: str,
    collection_name: Optional[str] = None,
    top_k: int = 8,
    user_id: Optional[str] = None,
    document_id: Optional[str] = None,
    source: Optional[str] = None,
    metadata_filters: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Perform semantic retrieval using MongoDB Atlas $vectorSearch scoped strictly to the user."""
    resolved_user_id = _resolve_user_id(user_id=user_id, collection_name=collection_name)
    if not resolved_user_id:
        logger.warning("Search aborted: unable to resolve user_id for isolation.")
        return []

    if vector_chunks.count_documents({"user_id": resolved_user_id}, limit=1) == 0:
        logger.info(f"No vector chunks stored for user_id={resolved_user_id}")
        return []

    await ensure_vector_indexes(wait_for_ready=False)

    try:
        vector = await embed_query_with_retry(question)
    except Exception as e:
        logger.error(f"Query embedding failed: {e}")
        return []

    return search_by_vector(
        query_vector=vector,
        user_id=resolved_user_id,
        top_k=top_k,
        document_id=document_id,
        source=source,
        metadata_filters=metadata_filters,
    )


def search_by_vector(
    query_vector: List[float],
    user_id: str,
    top_k: int = 8,
    document_id: Optional[str] = None,
    source: Optional[str] = None,
    metadata_filters: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Execute MongoDB Atlas $vectorSearch aggregation directly with an existing query vector."""
    validated_vector = validate_embedding(query_vector)
    search_filter = _build_vector_search_filter(
        user_id=user_id,
        document_id=document_id,
        source=source,
        metadata_filters=metadata_filters,
    )

    pipeline = [
        {
            "$vectorSearch": {
                "index": VECTOR_INDEX_NAME,
                "path": "embedding",
                "queryVector": validated_vector,
                "numCandidates": max(top_k * 10, 100),
                "limit": top_k,
                "filter": search_filter,
            }
        },
        {
            "$project": {
                "_id": 0,
                "text": 1,
                "source": 1,
                "chunk_index": 1,
                "document_id": 1,
                "user_id": 1,
                "metadata": 1,
                "score": {"$meta": "vectorSearchScore"},
            }
        },
    ]

    try:
        results = list(vector_chunks.aggregate(pipeline))
        return [
            {
                "text": r.get("text", ""),
                "source": r.get("source", ""),
                "chunk_index": r.get("chunk_index", 0),
                "document_id": r.get("document_id"),
                "score": float(r.get("score", 0.0)),
            }
            for r in results
        ]
    except Exception as e:
        logger.error(f"MongoDB $vectorSearch error: {e}")
        return []


async def delete_user_document(
    collection_name: Optional[str] = None,
    filename: str = "",
    user_id: Optional[str] = None,
    document_id: Optional[str] = None,
) -> int:
    """Delete all vector chunks belonging to a user's document."""
    resolved_user_id = _resolve_user_id(user_id=user_id, collection_name=collection_name)
    if not resolved_user_id:
        logger.info("Delete skipped: unable to resolve user_id")
        return 0

    delete_query: Dict[str, Any] = {"user_id": resolved_user_id}
    if document_id:
        delete_query["document_id"] = document_id
    elif filename:
        delete_query["source"] = filename
    else:
        raise ValueError("Either filename or document_id must be provided for deletion.")

    try:
        result = vector_chunks.delete_many(delete_query)
        logger.info(
            f"Deleted {result.deleted_count} chunks for '{filename or document_id}' "
            f"(user_id={resolved_user_id})"
        )
        return result.deleted_count
    except Exception as e:
        logger.error(f"Delete failed for '{filename or document_id}': {e}")
        raise


def get_collection_stats(
    collection_name: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Return per-user vector storage stats from MongoDB vector_chunks."""
    try:
        resolved_user_id = _resolve_user_id(user_id=user_id, collection_name=collection_name)
        if not resolved_user_id:
            return {
                "total_chunks": 0,
                "used_mb": 0,
                "available_mb": USER_STORAGE_LIMIT_MB,
                "limit_mb": USER_STORAGE_LIMIT_MB,
            }

        total_chunks = vector_chunks.count_documents({"user_id": resolved_user_id})
        used_mb = round((total_chunks * ESTIMATED_BYTES_PER_CHUNK) / (1024 * 1024), 2)
        available_mb = max(0, round(USER_STORAGE_LIMIT_MB - used_mb, 2))
        return {
            "total_chunks": total_chunks,
            "used_mb": used_mb,
            "available_mb": available_mb,
            "limit_mb": USER_STORAGE_LIMIT_MB,
        }
    except Exception as e:
        logger.error(f"Stats error: {e}")
        return {
            "total_chunks": 0,
            "used_mb": 0,
            "available_mb": USER_STORAGE_LIMIT_MB,
            "limit_mb": USER_STORAGE_LIMIT_MB,
        }
