"""Resumable migration script: Qdrant -> MongoDB Atlas Vector Search.

Features:
- Read-only export from Qdrant (never deletes Qdrant collections or points).
- Reuses existing 1024-dim Voyage embeddings without regenerating them.
- Resumable via checkpoint file and idempotent MongoDB upserts on `chunk_id`.
- Validates embeddings, dimensions, text, and user/document ownership mapping.
- Logs invalid/failed records to a separate JSONL file without halting the batch.
- Verifies migrated counts and compares sample vector-search results.

Usage:
    python migrate_qdrant_to_mongo.py --mode migrate
    python migrate_qdrant_to_mongo.py --mode export --export-file qdrant_export.jsonl
    python migrate_qdrant_to_mongo.py --mode import --export-file qdrant_export.jsonl
    python migrate_qdrant_to_mongo.py --mode verify
"""

import argparse
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from pymongo import UpdateOne

from database import documents, users, vector_chunks
from vector_database import (
    EMBEDDING_DIMENSIONS,
    ensure_vector_indexes_sync,
    search_by_vector,
    validate_embedding,
)

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("qdrant_to_mongo_migration")

DEFAULT_EXPORT_FILE = "qdrant_export.jsonl"
DEFAULT_CHECKPOINT_FILE = "migration_checkpoint.json"
DEFAULT_FAILED_FILE = "migration_failed_records.jsonl"
BATCH_SIZE = 100


def _load_checkpoint(checkpoint_path: Path) -> Dict[str, Any]:
    if checkpoint_path.exists():
        with checkpoint_path.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "completed_collections": [],
        "export_offsets": {},
        "imported_lines": 0,
        "stats": {"exported": 0, "imported": 0, "skipped": 0, "failed": 0},
    }


def _save_checkpoint(checkpoint_path: Path, state: Dict[str, Any]) -> None:
    tmp_path = checkpoint_path.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    tmp_path.replace(checkpoint_path)


def _append_failed_record(failed_path: Path, reason: str, raw_record: Dict[str, Any]) -> None:
    safe_record = {
        "reason": reason,
        "chunk_id": raw_record.get("chunk_id"),
        "collection_name": raw_record.get("collection_name"),
        "source": raw_record.get("source"),
        "user_id": raw_record.get("user_id"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    with failed_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(safe_record) + "\n")


def _get_qdrant_client():
    from qdrant_client import QdrantClient

    url = os.getenv("QDRANT_URL")
    api_key = os.getenv("QDRANT_API_KEY")
    if not url:
        raise ValueError("QDRANT_URL is required in .env to connect to Qdrant.")
    return QdrantClient(url=url, api_key=api_key, timeout=60.0)


def _extract_vector(raw_vector: Any) -> Any:
    if isinstance(raw_vector, dict):
        if len(raw_vector) == 1:
            return next(iter(raw_vector.values()))
        if "" in raw_vector:
            return raw_vector[""]
        raise ValueError(f"Ambiguous named vectors: {list(raw_vector.keys())}")
    return raw_vector


def _resolve_owner_and_doc(
    collection_name: str,
    payload: Dict[str, Any],
    user_cache: Dict[str, Optional[str]],
    doc_cache: Dict[Tuple[str, str], str],
) -> Tuple[Optional[str], Optional[str]]:
    user_id = payload.get("user_id")
    if not user_id:
        if collection_name not in user_cache:
            user_doc = users.find_one({"vector_collection": collection_name}, {"user_id": 1})
            user_cache[collection_name] = str(user_doc["user_id"]) if user_doc and user_doc.get("user_id") else None
        user_id = user_cache[collection_name]
    else:
        user_id = str(user_id)

    if not user_id:
        return None, None

    source = str(payload.get("source") or payload.get("filename") or "unknown")
    document_id = payload.get("document_id")
    if document_id:
        return user_id, str(document_id)

    cache_key = (user_id, source)
    if cache_key not in doc_cache:
        existing_doc = documents.find_one({"user_id": user_id, "filename": source})
        if existing_doc:
            resolved_doc_id = existing_doc.get("document_id") or str(existing_doc["_id"])
            if not existing_doc.get("document_id"):
                documents.update_one(
                    {"_id": existing_doc["_id"]},
                    {"$set": {"document_id": resolved_doc_id}},
                )
        else:
            resolved_doc_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{user_id}:{source}"))
        doc_cache[cache_key] = resolved_doc_id

    return user_id, doc_cache[cache_key]


def export_qdrant_to_jsonl(
    export_path: Path,
    checkpoint_path: Path,
    failed_path: Path,
    qdrant_client: Any = None,
    scroll_limit: int = BATCH_SIZE,
) -> Dict[str, int]:
    """Export all Qdrant collections with vectors and payloads to a JSONL file (resumable)."""
    qc = qdrant_client or _get_qdrant_client()
    state = _load_checkpoint(checkpoint_path)
    completed = set(state.get("completed_collections", []))
    offsets = state.get("export_offsets", {})

    collections = [c.name for c in qc.get_collections().collections]
    logger.info(f"Found {len(collections)} Qdrant collections: {collections}")

    exported_now = 0
    failed_now = 0

    for col_name in collections:
        if col_name in completed:
            logger.info(f"Skipping already exported collection '{col_name}'.")
            continue

        offset = offsets.get(col_name)
        logger.info(f"Exporting Qdrant collection '{col_name}' starting at offset={offset}...")

        while True:
            points, next_offset = qc.scroll(
                collection_name=col_name,
                limit=scroll_limit,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )

            if not points:
                break

            with export_path.open("a", encoding="utf-8") as f:
                for pt in points:
                    payload = dict(pt.payload or {})
                    try:
                        vec = _extract_vector(pt.vector)
                    except Exception as e:
                        failed_now += 1
                        _append_failed_record(
                            failed_path,
                            f"Vector extraction failed: {e}",
                            {"chunk_id": str(pt.id), "collection_name": col_name, **payload},
                        )
                        continue

                    record = {
                        "chunk_id": str(pt.id),
                        "collection_name": col_name,
                        "vector": vec,
                        "payload": payload,
                    }
                    f.write(json.dumps(record) + "\n")
                    exported_now += 1

            offsets[col_name] = next_offset
            state["export_offsets"] = offsets
            state["stats"]["exported"] = state["stats"].get("exported", 0) + len(points)
            _save_checkpoint(checkpoint_path, state)

            if next_offset is None:
                break
            offset = next_offset

        completed.add(col_name)
        state["completed_collections"] = sorted(completed)
        offsets.pop(col_name, None)
        state["export_offsets"] = offsets
        _save_checkpoint(checkpoint_path, state)
        logger.info(f"Completed export for collection '{col_name}'.")

    return {"exported": exported_now, "failed": failed_now}


def import_jsonl_to_mongo(
    export_path: Path,
    checkpoint_path: Path,
    failed_path: Path,
    batch_size: int = BATCH_SIZE,
    wait_for_index: bool = True,
) -> Dict[str, int]:
    """Import exported Qdrant records from JSONL into MongoDB vector_chunks (resumable & idempotent)."""
    if not export_path.exists():
        raise FileNotFoundError(f"Export file not found: {export_path}")

    ensure_vector_indexes_sync(wait_for_ready=wait_for_index)

    state = _load_checkpoint(checkpoint_path)
    start_line = int(state.get("imported_lines", 0))

    user_cache: Dict[str, Optional[str]] = {}
    doc_cache: Dict[Tuple[str, str], str] = {}

    operations: List[UpdateOne] = []
    imported_now = 0
    skipped_now = 0
    failed_now = 0
    current_line = 0

    def _flush_batch(ops: List[UpdateOne], line_num: int) -> Tuple[int, int]:
        if not ops:
            return 0, 0
        res = vector_chunks.bulk_write(ops, ordered=False)
        inserted = res.upserted_count
        already_present = len(ops) - inserted
        state["imported_lines"] = line_num
        state["stats"]["imported"] = state["stats"].get("imported", 0) + inserted
        state["stats"]["skipped"] = state["stats"].get("skipped", 0) + already_present
        _save_checkpoint(checkpoint_path, state)
        return inserted, already_present

    with export_path.open("r", encoding="utf-8") as f:
        for line_idx, raw_line in enumerate(f, start=1):
            current_line = line_idx
            if line_idx <= start_line:
                continue

            raw_line = raw_line.strip()
            if not raw_line:
                continue

            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError as e:
                failed_now += 1
                _append_failed_record(failed_path, f"Malformed JSON line {line_idx}: {e}", {})
                continue

            chunk_id = str(rec.get("chunk_id") or "")
            collection_name = str(rec.get("collection_name") or "")
            payload = dict(rec.get("payload") or {})
            text = payload.get("text")

            if not chunk_id:
                failed_now += 1
                _append_failed_record(failed_path, "Missing chunk_id", rec)
                continue

            if not isinstance(text, str) or not text.strip():
                failed_now += 1
                _append_failed_record(failed_path, "Missing or empty text chunk", {"chunk_id": chunk_id, "collection_name": collection_name})
                continue

            try:
                embedding = validate_embedding(rec.get("vector"), expected_dim=EMBEDDING_DIMENSIONS)
            except ValueError as e:
                failed_now += 1
                _append_failed_record(
                    failed_path,
                    str(e),
                    {"chunk_id": chunk_id, "collection_name": collection_name, "source": payload.get("source")},
                )
                continue

            user_id, document_id = _resolve_owner_and_doc(collection_name, payload, user_cache, doc_cache)
            if not user_id:
                failed_now += 1
                _append_failed_record(
                    failed_path,
                    f"Unable to map collection '{collection_name}' to a user_id",
                    {"chunk_id": chunk_id, "collection_name": collection_name, "source": payload.get("source")},
                )
                continue

            source = str(payload.get("source") or payload.get("filename") or "unknown")
            chunk_index = int(payload.get("chunk_index", 0))
            metadata = {**payload}
            metadata.setdefault("source", source)
            metadata.setdefault("chunk_index", chunk_index)
            if collection_name:
                metadata.setdefault("collection_name", collection_name)

            mongo_doc = {
                "chunk_id": chunk_id,
                "user_id": user_id,
                "document_id": document_id,
                "collection_name": collection_name or None,
                "text": text,
                "embedding": embedding,
                "source": source,
                "chunk_index": chunk_index,
                "metadata": metadata,
                "migrated_from": "qdrant",
                "created_at": datetime.now(timezone.utc),
            }

            operations.append(
                UpdateOne({"chunk_id": chunk_id}, {"$setOnInsert": mongo_doc}, upsert=True)
            )

            if len(operations) >= batch_size:
                ins, skp = _flush_batch(operations, current_line)
                imported_now += ins
                skipped_now += skp
                operations.clear()

    if operations:
        ins, skp = _flush_batch(operations, current_line)
        imported_now += ins
        skipped_now += skp
    else:
        state["imported_lines"] = max(start_line, current_line)
        state["stats"]["failed"] = state["stats"].get("failed", 0) + failed_now
        _save_checkpoint(checkpoint_path, state)

    logger.info(
        f"Import finished: imported={imported_now}, already_present={skipped_now}, failed={failed_now}"
    )
    return {"imported": imported_now, "skipped": skipped_now, "failed": failed_now}


def verify_migration(
    export_path: Optional[Path] = None,
    qdrant_client: Any = None,
    sample_limit: int = 3,
) -> Dict[str, Any]:
    """Verify migrated record counts and compare sample vector-search results."""
    ensure_vector_indexes_sync(wait_for_ready=True)

    mongo_total = vector_chunks.count_documents({})
    report: Dict[str, Any] = {
        "mongo_total_chunks": mongo_total,
        "export_valid_records": None,
        "qdrant_collections": {},
        "sample_comparisons": [],
        "verified": True,
    }

    if export_path and export_path.exists():
        with export_path.open("r", encoding="utf-8") as f:
            report["export_valid_records"] = sum(1 for line in f if line.strip())

    qc = qdrant_client
    if qc is None and os.getenv("QDRANT_URL"):
        try:
            qc = _get_qdrant_client()
            qc.get_collections()
        except Exception as e:
            logger.warning(f"Qdrant unavailable for live comparison: {e}")
            qc = None

    if qc is not None:
        for col in qc.get_collections().collections:
            info = qc.get_collection(col.name)
            mongo_col_count = vector_chunks.count_documents({"collection_name": col.name})
            report["qdrant_collections"][col.name] = {
                "qdrant_points": info.points_count,
                "mongo_chunks": mongo_col_count,
                "match": info.points_count == mongo_col_count,
            }
            if info.points_count != mongo_col_count:
                report["verified"] = False

    # Sample vector search check directly using stored embeddings (no extra Voyage AI call)
    sample_docs = list(vector_chunks.find({}, {"_id": 0, "chunk_id": 1, "user_id": 1, "source": 1, "embedding": 1}).limit(sample_limit))
    for doc in sample_docs:
        mongo_hits = search_by_vector(
            query_vector=doc["embedding"],
            user_id=doc["user_id"],
            top_k=5,
        )
        top_sources = [h["source"] for h in mongo_hits]
        comp: Dict[str, Any] = {
            "chunk_id": doc["chunk_id"],
            "user_id": doc["user_id"],
            "expected_source": doc["source"],
            "mongo_hit_count": len(mongo_hits),
            "mongo_top_source": top_sources[0] if top_sources else None,
        }

        if qc is not None:
            user_doc = users.find_one({"user_id": doc["user_id"]}, {"vector_collection": 1})
            col_name = user_doc.get("vector_collection") if user_doc else None
            if col_name:
                q_res = qc.query_points(
                    collection_name=col_name,
                    query=doc["embedding"],
                    limit=5,
                    with_payload=True,
                )
                q_sources = [p.payload.get("source") for p in q_res.points]
                comp["qdrant_top_source"] = q_sources[0] if q_sources else None
                comp["top_source_matches"] = comp["mongo_top_source"] == comp["qdrant_top_source"]

        report["sample_comparisons"].append(comp)

    logger.info(f"Verification report: {json.dumps(report, indent=2)}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate vectors from Qdrant to MongoDB Atlas Vector Search.")
    parser.add_argument(
        "--mode",
        choices=["migrate", "export", "import", "verify"],
        default="migrate",
        help="Migration phase to execute.",
    )
    parser.add_argument("--export-file", default=DEFAULT_EXPORT_FILE, help="Path to JSONL export file.")
    parser.add_argument("--checkpoint-file", default=DEFAULT_CHECKPOINT_FILE, help="Path to checkpoint JSON file.")
    parser.add_argument("--failed-file", default=DEFAULT_FAILED_FILE, help="Path to failed records JSONL file.")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE, help="Batch size for scroll and bulk upsert.")
    args = parser.parse_args()

    export_path = Path(args.export_file)
    checkpoint_path = Path(args.checkpoint_file)
    failed_path = Path(args.failed_file)

    if args.mode in {"export", "migrate"}:
        export_stats = export_qdrant_to_jsonl(
            export_path=export_path,
            checkpoint_path=checkpoint_path,
            failed_path=failed_path,
            scroll_limit=args.batch_size,
        )
        logger.info(f"Export summary: {export_stats}")

    if args.mode in {"import", "migrate"}:
        import_stats = import_jsonl_to_mongo(
            export_path=export_path,
            checkpoint_path=checkpoint_path,
            failed_path=failed_path,
            batch_size=args.batch_size,
        )
        logger.info(f"Import summary: {import_stats}")

    if args.mode in {"verify", "migrate"}:
        verify_migration(export_path=export_path)


if __name__ == "__main__":
    main()
