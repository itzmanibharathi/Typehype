"""Comprehensive tests for MongoDB Atlas Vector Search migration & RAG backend."""

import asyncio
import io
import json
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import database
import main
import migrate_qdrant_to_mongo as migrator
import vector_database


def _make_unit_vector(dominant_idx: int, dim: int = 1024) -> list:
    vec = [0.0] * dim
    vec[dominant_idx] = 1.0
    return vec


# ==================== UNIT TESTS: EMBEDDING VALIDATION & FILTERING ====================


def test_validate_embedding_accepts_1024_floats():
    vec = [0.1] * 1024
    validated = vector_database.validate_embedding(vec)
    assert len(validated) == 1024
    assert all(isinstance(x, float) for x in validated)


@pytest.mark.parametrize(
    "bad_vec",
    [
        None,
        [],
        [0.1] * 512,
        [0.1] * 1025,
        [float("nan")] * 1024,
        [float("inf")] * 1024,
        ["bad"] * 1024,
    ],
)
def test_validate_embedding_rejects_invalid_vectors(bad_vec):
    with pytest.raises(ValueError):
        vector_database.validate_embedding(bad_vec)


def test_build_vector_search_filter_enforces_user_and_metadata():
    single = vector_database._build_vector_search_filter(user_id="user_a")
    assert single == {"user_id": "user_a"}

    multi = vector_database._build_vector_search_filter(
        user_id="user_a",
        document_id="doc_1",
        source="notes.txt",
        metadata_filters={"collection_name": "rag_usera", "ignored_key": "x"},
    )
    assert "$and" in multi
    assert {"user_id": "user_a"} in multi["$and"]
    assert {"document_id": "doc_1"} in multi["$and"]
    assert {"source": "notes.txt"} in multi["$and"]
    assert {"collection_name": "rag_usera"} in multi["$and"]
    assert all("ignored_key" not in cond for cond in multi["$and"])


# ==================== LIVE ATLAS INTEGRATION TESTS (ISOLATED TEST DATA) ====================


def test_live_mongodb_vector_search_isolation_and_crud():
    """Verify real MongoDB Atlas storage, $vectorSearch, metadata filtering, user isolation, and deletion."""
    async def _run():
        test_tag = uuid.uuid4().hex[:8]
        user_a = f"test_uA_{test_tag}"
        user_b = f"test_uB_{test_tag}"
        col_a = f"rag_test_a_{test_tag}"
        col_b = f"rag_test_b_{test_tag}"
        doc_a1 = f"docA1_{test_tag}"
        doc_a2 = f"docA2_{test_tag}"
        doc_b1 = f"docB1_{test_tag}"

        vec_alpha = _make_unit_vector(0)
        vec_beta = _make_unit_vector(1)
        vec_gamma = _make_unit_vector(2)

        try:
            vector_database.ensure_vector_indexes_sync(wait_for_ready=True, timeout_seconds=90)

            with patch.object(
                vector_database,
                "embed_batch_with_retry",
                side_effect=[
                    [vec_alpha],
                    [vec_beta],
                    [vec_gamma],
                ],
            ):
                stored_a1 = await vector_database.embed_and_store(
                    ["Alpha secret belongs to User A doc 1"],
                    source="alpha.txt",
                    collection_name=col_a,
                    user_id=user_a,
                    document_id=doc_a1,
                )
                stored_a2 = await vector_database.embed_and_store(
                    ["Beta secret belongs to User A doc 2"],
                    source="beta.txt",
                    collection_name=col_a,
                    user_id=user_a,
                    document_id=doc_a2,
                )
                stored_b1 = await vector_database.embed_and_store(
                    ["Alpha-like secret belongs ONLY to User B"],
                    source="alpha.txt",
                    collection_name=col_b,
                    user_id=user_b,
                    document_id=doc_b1,
                )

            assert stored_a1 == 1
            assert stored_a2 == 1
            assert stored_b1 == 1

            # Verify stats isolation
            stats_a = vector_database.get_collection_stats(user_id=user_a)
            stats_b = vector_database.get_collection_stats(user_id=user_b)
            assert stats_a["total_chunks"] == 2
            assert stats_b["total_chunks"] == 1

            # Wait briefly for Atlas Search (mongot) eventual consistency on newly inserted docs
            hits_a = []
            for _ in range(20):
                hits_a = vector_database.search_by_vector(query_vector=vec_alpha, user_id=user_a, top_k=5)
                if len(hits_a) >= 2:
                    break
                time.sleep(0.5)

            assert len(hits_a) >= 1
            assert hits_a[0]["source"] == "alpha.txt"
            assert hits_a[0]["document_id"] == doc_a1
            assert all("User B" not in h["text"] for h in hits_a)

            # Verify metadata filtering by document_id
            hits_a_doc2 = vector_database.search_by_vector(
                query_vector=vec_alpha,
                user_id=user_a,
                top_k=5,
                document_id=doc_a2,
            )
            assert len(hits_a_doc2) == 1
            assert hits_a_doc2[0]["document_id"] == doc_a2
            assert hits_a_doc2[0]["source"] == "beta.txt"

            # Verify User B searching with vec_gamma retrieves only User B's doc
            hits_b = vector_database.search_by_vector(query_vector=vec_gamma, user_id=user_b, top_k=5)
            assert len(hits_b) == 1
            assert hits_b[0]["document_id"] == doc_b1
            assert "User B" in hits_b[0]["text"]

            # Verify User A deleting alpha.txt does NOT delete User B's alpha.txt
            deleted_a = await vector_database.delete_user_document(filename="alpha.txt", user_id=user_a)
            assert deleted_a == 1
            assert vector_database.get_collection_stats(user_id=user_a)["total_chunks"] == 1
            assert vector_database.get_collection_stats(user_id=user_b)["total_chunks"] == 1

        finally:
            database.vector_chunks.delete_many({"user_id": {"$in": [user_a, user_b]}})

    asyncio.run(_run())


# ==================== FASTAPI ENDPOINT & AUTH TESTS ====================


def test_fastapi_auth_upload_query_docs_stats_delete_and_isolation():
    """Test FastAPI endpoints end-to-end with isolated test users in MongoDB."""
    client = TestClient(main.app)
    tag = uuid.uuid4().hex[:8]
    email_a = f"test_a_{tag}@example.com"
    email_b = f"test_b_{tag}@example.com"

    created_user_ids = []
    try:
        # Root health check
        r_root = client.get("/")
        assert r_root.status_code == 200

        # Unauthorized access rejected
        assert client.get("/me").status_code in (401, 403)
        assert client.get("/me", headers={"Authorization": "Bearer invalid_token"}).status_code == 401

        # Register User A and User B
        reg_a = client.post(
            "/register",
            json={
                "firstName": f"Alice{tag}",
                "lastName": "Tester",
                "email": email_a,
                "phoneNumber": "1234567890",
                "password": "secretA",
            },
        )
        assert reg_a.status_code == 200
        uid_a = reg_a.json()["user_id"]
        created_user_ids.append(uid_a)

        reg_b = client.post(
            "/register",
            json={
                "firstName": f"Bob{tag}",
                "lastName": "Tester",
                "email": email_b,
                "phoneNumber": "0987654321",
                "password": "secretB",
            },
        )
        assert reg_b.status_code == 200
        uid_b = reg_b.json()["user_id"]
        created_user_ids.append(uid_b)

        # Login User A and User B
        login_a = client.post("/login", json={"email": email_a, "password": "secretA"})
        assert login_a.status_code == 200
        token_a = login_a.json()["token"]
        headers_a = {"Authorization": f"Bearer {token_a}"}

        login_b = client.post("/login", json={"email": email_b, "password": "secretB"})
        assert login_b.status_code == 200
        token_b = login_b.json()["token"]
        headers_b = {"Authorization": f"Bearer {token_b}"}

        # /me check
        me_a = client.get("/me", headers=headers_a)
        assert me_a.status_code == 200
        assert me_a.json()["id"] == uid_a

        # Upload document for User A (mock Voyage & OpenRouter to avoid rate limits/external flakiness)
        vec_a = _make_unit_vector(5)
        with patch.object(vector_database, "embed_batch_with_retry", return_value=[vec_a]):
            up_a = client.post(
                "/embed",
                headers=headers_a,
                files={"file": ("project_plan.txt", io.BytesIO(b"TypeHype Atlas migration milestone 42"), "text/plain")},
            )
        assert up_a.status_code == 200
        up_json = up_a.json()
        assert up_json["chunks_stored"] == 1
        assert up_json["filename"] == "project_plan.txt"
        assert "document_id" in up_json

        # /my-docs and /collection-stats for User A vs User B
        docs_a = client.get("/my-docs", headers=headers_a).json()["documents"]
        docs_b = client.get("/my-docs", headers=headers_b).json()["documents"]
        assert len(docs_a) == 1
        assert docs_a[0]["filename"] == "project_plan.txt"
        assert docs_b == []

        stats_a = client.get("/collection-stats", headers=headers_a).json()
        stats_b = client.get("/collection-stats", headers=headers_b).json()
        assert stats_a["total_chunks"] == 1
        assert stats_b["total_chunks"] == 0

        # Query as User A succeeds with retrieved context; User B gets 0 sources
        mock_query_resp = SimpleNamespace(results=[SimpleNamespace(embeddings=[vec_a])])
        with (
            patch.object(vector_database.voyage_client, "contextualized_embed", return_value=mock_query_resp),
            patch.object(main, "query_with_openrouter", side_effect=lambda ctx, q: f"CTX:{ctx[0]}") as llm_mock,
        ):
            # Poll briefly for Atlas Search indexing of newly uploaded chunk
            q_a = None
            for _ in range(20):
                q_a = client.post("/query", headers=headers_a, json={"question": "What milestone?"})
                if q_a.status_code == 200 and "milestone 42" in q_a.json()["answer"]:
                    break
                time.sleep(0.5)

            assert q_a is not None and q_a.status_code == 200
            assert q_a.json()["sources_used"] == 1
            assert "milestone 42" in q_a.json()["answer"]

            q_b = client.post("/query", headers=headers_b, json={"question": "What milestone?"})
            assert q_b.status_code == 200
            assert q_b.json()["sources_used"] == 1  # fallback message only
            assert "No relevant information found" in q_b.json()["answer"]
            assert llm_mock.call_count >= 2

        # User B attempting to delete User A's filename does not touch User A's chunks
        del_b = client.post("/delete", headers=headers_b, json={"filename": "project_plan.txt"})
        assert del_b.status_code == 200
        assert client.get("/collection-stats", headers=headers_a).json()["total_chunks"] == 1

        # User A deletes own document
        del_a = client.post("/delete", headers=headers_a, json={"filename": "project_plan.txt"})
        assert del_a.status_code == 200
        assert client.get("/collection-stats", headers=headers_a).json()["total_chunks"] == 0
        assert client.get("/my-docs", headers=headers_a).json()["documents"] == []

    finally:
        if created_user_ids:
            database.vector_chunks.delete_many({"user_id": {"$in": created_user_ids}})
            database.documents.delete_many({"user_id": {"$in": created_user_ids}})
            database.users.delete_many({"user_id": {"$in": created_user_ids}})


# ==================== MIGRATION SCRIPT TESTS ====================


def test_migration_export_import_resume_dedup_and_verify(tmp_path):
    """Test Qdrant->MongoDB migration script: export, invalid handling, resume, dedup, and verify."""
    tag = uuid.uuid4().hex[:8]
    test_user_id = f"mig_user_{tag}"
    test_col = f"rag_mig_{tag}"
    database.users.insert_one(
        {
            "user_id": test_user_id,
            "username": f"mig_{tag}",
            "vector_collection": test_col,
        }
    )

    vec1 = _make_unit_vector(10)
    vec2 = _make_unit_vector(11)

    class FakeQdrant:
        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name=test_col)])

        def get_collection(self, name):
            return SimpleNamespace(points_count=2)

        def scroll(self, collection_name, limit=100, offset=None, with_payload=True, with_vectors=True):
            p1 = SimpleNamespace(
                id=f"pt1_{tag}",
                vector=vec1,
                payload={"text": "First migrated chunk", "source": "doc1.pdf", "chunk_index": 0, "custom_tag": "v1"},
            )
            p2 = SimpleNamespace(
                id=f"pt2_{tag}",
                vector=vec2,
                payload={"text": "Second migrated chunk", "source": "doc1.pdf", "chunk_index": 1},
            )
            p_bad_dim = SimpleNamespace(
                id=f"pt_bad_dim_{tag}",
                vector=[0.1] * 128,
                payload={"text": "Invalid dimension", "source": "bad.pdf", "chunk_index": 0},
            )
            p_empty_text = SimpleNamespace(
                id=f"pt_empty_{tag}",
                vector=vec1,
                payload={"text": "   ", "source": "empty.pdf", "chunk_index": 0},
            )
            if offset is None:
                return [p1, p_bad_dim], "page_2"
            return [p2, p_empty_text], None

        def query_points(self, collection_name, query, limit=5, with_payload=True):
            return SimpleNamespace(points=[SimpleNamespace(payload={"source": "doc1.pdf"})])

    export_file = tmp_path / "export.jsonl"
    checkpoint_file = tmp_path / "checkpoint.json"
    failed_file = tmp_path / "failed.jsonl"

    try:
        fake_qc = FakeQdrant()
        exp_stats = migrator.export_qdrant_to_jsonl(
            export_path=export_file,
            checkpoint_path=checkpoint_file,
            failed_path=failed_file,
            qdrant_client=fake_qc,
        )
        assert exp_stats["exported"] == 4
        assert export_file.exists()

        # First import batch_size=1 to force multiple checkpoint updates
        imp_stats = migrator.import_jsonl_to_mongo(
            export_path=export_file,
            checkpoint_path=checkpoint_file,
            failed_path=failed_file,
            batch_size=1,
            wait_for_index=True,
        )
        assert imp_stats["imported"] == 2
        assert imp_stats["failed"] == 2

        # Failed records file captured invalid dimension and empty text
        failed_lines = [json.loads(line) for line in failed_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(failed_lines) == 2

        # Re-run import (simulating resume / retry after removing checkpoint) -> zero duplicates!
        checkpoint_file.unlink()
        re_stats = migrator.import_jsonl_to_mongo(
            export_path=export_file,
            checkpoint_path=checkpoint_file,
            failed_path=failed_file,
            batch_size=10,
            wait_for_index=False,
        )
        assert re_stats["imported"] == 0
        assert re_stats["skipped"] == 2

        migrated_docs = list(database.vector_chunks.find({"user_id": test_user_id}))
        assert len(migrated_docs) == 2
        assert migrated_docs[0]["metadata"]["custom_tag"] == "v1" or migrated_docs[1]["metadata"]["custom_tag"] == "v1"
        assert all(len(d["embedding"]) == 1024 for d in migrated_docs)
        assert all(d["document_id"] for d in migrated_docs)

        # Wait briefly for Atlas Search indexing of migrated docs, then verify
        for _ in range(20):
            if vector_database.search_by_vector(query_vector=vec1, user_id=test_user_id, top_k=1):
                break
            time.sleep(0.5)

        # Verify helper confirms count match & sample search
        report = migrator.verify_migration(export_path=export_file, qdrant_client=fake_qc)
        assert report["qdrant_collections"][test_col]["qdrant_points"] == 2
        assert report["qdrant_collections"][test_col]["mongo_chunks"] == 2
        assert report["qdrant_collections"][test_col]["match"] is True
        assert report["sample_comparisons"][0]["mongo_top_source"] == "doc1.pdf"
        assert report["verified"] is True

    finally:
        database.vector_chunks.delete_many({"user_id": test_user_id})
        database.documents.delete_many({"user_id": test_user_id})
        database.users.delete_many({"user_id": test_user_id})
