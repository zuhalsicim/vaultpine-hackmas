#!/usr/bin/env python3
"""Unit tests for VaultPine (zero-secret Fly.io Sprite agent)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import server


class FakeGateway(server.GatewayClient):
    """Deterministic in-memory mock of all 6 Fly.io Sprites Connectors."""

    def __init__(self) -> None:
        super().__init__(gateway_base="http://sprite.internal/v1/gateway")
        self.box_files: dict[str, dict[str, Any]] = {}
        self.vectors: list[dict[str, Any]] = []
        self.upload_calls: list[tuple[str, bool]] = []

    def box_me(self) -> tuple[int, Any]:
        return 200, {"id": "53971870945", "name": "Zuhal Karadavut"}

    def box_list_folder(self, folder_id: str = server.BOX_FOLDER_ID) -> tuple[int, Any]:
        entries = [
            {
                "type": "file",
                "id": fid,
                "name": info["name"],
                "size": len(info["bytes"]),
                "modified_at": "2026-12-28T17:00:00Z",
                "sha1": "abc123",
            }
            for fid, info in self.box_files.items()
        ]
        return 200, {"total_count": len(entries), "entries": entries}

    def box_upload_or_version(
        self, filename: str, content_bytes: bytes, folder_id: str = server.BOX_FOLDER_ID
    ) -> tuple[int, Any, bool]:
        for fid, info in self.box_files.items():
            if info["name"] == filename:
                info["bytes"] = content_bytes
                self.upload_calls.append((filename, True))
                return 201, {"entries": [{"id": fid, "name": filename}]}, True
        fid = str(100000 + len(self.box_files) + 1)
        self.box_files[fid] = {"name": filename, "bytes": content_bytes}
        self.upload_calls.append((filename, False))
        return 201, {"entries": [{"id": fid, "name": filename}]}, False

    def box_download_file(self, file_id: str) -> tuple[int, bytes]:
        if file_id in self.box_files:
            return 200, self.box_files[file_id]["bytes"]
        return 404, b"not found"

    def box_file_info(self, file_id: str) -> tuple[int, Any]:
        if file_id in self.box_files:
            info = self.box_files[file_id]
            return 200, {"id": file_id, "name": info["name"], "modified_at": "2026-12-28T17:00:00Z"}
        return 404, {}

    def pinecone_describe_index(self) -> tuple[int, Any]:
        return 200, {"name": "vaultpine-docs", "dimension": 1024, "status": {"state": "Ready"}}

    def pinecone_index_stats(self) -> tuple[int, Any]:
        return 200, {
            "totalVectorCount": len(self.vectors),
            "namespaces": {server.PINECONE_NAMESPACE: {"vectorCount": len(self.vectors)}},
        }

    def pinecone_embed(self, texts: list[str], input_type: str = "passage") -> tuple[int, list[list[float]], Any]:
        return 200, [[0.01 * (i + 1)] * 8 for i, _ in enumerate(texts)], {"model": server.PINECONE_EMBED_MODEL}

    def pinecone_upsert(self, vectors: list[dict[str, Any]]) -> tuple[int, Any]:
        by_id = {v["id"]: v for v in self.vectors}
        for v in vectors:
            by_id[v["id"]] = v
        self.vectors = list(by_id.values())
        return 200, {"upsertedCount": len(vectors)}

    def pinecone_query(self, vector: list[float], top_k: int = 8) -> tuple[int, Any]:
        matches = [
            {"id": v["id"], "score": 0.88 - (idx * 0.05), "metadata": v["metadata"]}
            for idx, v in enumerate(self.vectors[:top_k])
        ]
        return 200, {"matches": matches}

    def pinecone_rerank(self, query: str, documents: list[dict[str, str]], top_n: int = 5) -> tuple[int, Any]:
        ranked = []
        for idx, d in enumerate(documents[:top_n]):
            score = 0.94 if "zero" in d["text"].lower() or "box" in d["text"].lower() else 0.42
            ranked.append({"index": idx, "document": d, "score": score})
        ranked.sort(key=lambda x: x["score"], reverse=True)
        return 200, {"data": ranked}

    def workos_identity(self, force: bool = False) -> dict[str, Any]:
        return {
            "ok": True,
            "users_http": 200,
            "orgs_http": 200,
            "user_count": 1,
            "org_count": 1,
            "actor_id": "user_01TEST",
            "actor_email": "sicimzuhal@gmail.com",
            "actor_name": "Zuhal Karadavut",
            "email_verified": True,
            "org_id": "org_01TEST",
            "org_name": "Test Organization",
            "authkit_url": server.WORKOS_AUTHKIT_URL,
            "users": [],
            "organizations": [],
        }

    def deepgram_speak(self, text: str) -> tuple[int, bytes]:
        return 200, b"ID3" + (b"\x00" * 1024)

    def deepgram_listen(self, audio_bytes: bytes, content_type: str = "audio/webm") -> tuple[int, Any]:
        return 200, {
            "results": {
                "channels": [{"alternatives": [{"transcript": "Explain zero secret Box vault", "confidence": 0.98}]}]
            }
        }

    def github_user(self) -> tuple[int, Any]:
        return 200, {"login": "zuhalsicim"}

    def github_repo_and_readme(self, repo_slug: str) -> tuple[int, dict[str, Any]]:
        return 200, {
            "full_name": repo_slug,
            "description": "Test repo description",
            "stars": 42,
            "forks": 5,
            "language": "Python",
            "html_url": f"https://github.com/{repo_slug}",
            "commits": ["- `abc1234` (Zuhal): Ship VaultPine"],
            "readme": "Zero-secret Fly.io Sprite with Box and Pinecone.",
        }

    def fly_apps(self) -> tuple[int, Any]:
        return 200, {"total_apps": 2, "apps": []}


class VaultPineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "vaultpine.db"
        self.audio_dir = Path(self.tmp.name) / "audio"
        self.gw = FakeGateway()
        self.srv = server.create_server(
            host="127.0.0.1", port=0, db_path=self.db_path, audio_dir=self.audio_dir, gw=self.gw
        )
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", payload: Any = None, raw_body: bytes | None = None) -> tuple[int, Any]:
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {}
        data = raw_body
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read()
                ctype = r.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    return r.status, json.loads(body.decode("utf-8"))
                return r.status, body
        except urllib.error.HTTPError as e:
            body = e.read()
            try:
                return e.code, json.loads(body.decode("utf-8"))
            except Exception:
                return e.code, body

    def test_chunking_and_multipart_order(self) -> None:
        text = ("Zero-secret Fly.io Sprite agents keep credentials outside the VM. " * 30).strip()
        chunks = server.chunk_text(text, max_chars=300, overlap=60)
        self.assertGreaterEqual(len(chunks), 4)
        self.assertTrue(all(len(c) <= 300 for c in chunks))

        body, ctype = server.build_multipart_box_upload("note.md", b"# Hi", parent_folder_id="452042421127")
        self.assertIn("multipart/form-data; boundary=", ctype)
        # Box requires 'attributes' to precede 'file'
        self.assertLess(body.index(b'name="attributes"'), body.index(b'name="file"'))

    def test_secret_scanner(self) -> None:
        self.assertEqual(server.scan_sprite_secrets({"PATH": "/usr/bin", "PORT": "8080"}), [])
        self.assertEqual(
            server.scan_sprite_secrets({"BOX_API_KEY": "nope", "GITHUB_TOKEN": "nope", "PORT": "8080"}),
            ["BOX_API_KEY", "GITHUB_TOKEN"],
        )

    def test_ingest_versioning_search_audio_and_chain(self) -> None:
        # Initial ingest
        st, res = self._req(
            "/api/ingest",
            method="POST",
            payload={
                "title": "Zero Secret Spec",
                "category": "architecture",
                "content": "VaultPine routes Box, Pinecone, WorkOS, and Deepgram through Fly.io Sprites Gateway.",
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        self.assertFalse(res["versioned"])
        fid = res["box"]["file_id"]

        # Re-ingest same title -> triggers Box version bump!
        st2, res2 = self._req(
            "/api/ingest",
            method="POST",
            payload={
                "title": "Zero Secret Spec",
                "category": "architecture",
                "content": "Updated Box version with Pinecone BGE cross-encoder reranking.",
            },
        )
        self.assertEqual(st2, 200)
        self.assertTrue(res2["versioned"])
        self.assertEqual(res2["box"]["file_id"], fid)

        # Read live file back from Box
        st_f, file_data = self._req(f"/api/box/file/{fid}")
        self.assertEqual(st_f, 200)
        self.assertIn("Updated Box version", file_data["content"])

        # Semantic Search + Rerank
        st_s, search = self._req("/api/search", method="POST", payload={"query": "zero secret Box"})
        self.assertEqual(st_s, 200)
        self.assertTrue(search["ok"])
        self.assertEqual(search["results"][0]["box_file_id"], fid)
        self.assertGreater(search["results"][0]["rerank_score"], 0.9)

        # Audio briefing + valid MP3 fetch + invalid filename rejection
        st_a, audio = self._req("/api/briefing/audio", method="POST", payload={"text": "Hello judges!"})
        self.assertEqual(st_a, 200)
        st_mp3, mp3_bytes = self._req(audio["audio_url"])
        self.assertEqual(st_mp3, 200)
        self.assertTrue(mp3_bytes.startswith(b"ID3"))
        st_bad, _ = self._req("/api/audio/../secret.mp3")
        self.assertEqual(st_bad, 400)

        # Voice ask (Deepgram STT -> Pinecone -> Deepgram TTS)
        st_v, vres = self._req("/api/voice/ask", method="POST", raw_body=b"\x11" * 512)
        self.assertEqual(st_v, 200)
        self.assertTrue(vres["ok"])
        self.assertIn("zero secret", vres["transcript"].lower())

        # Audit chain integrity check + tamper detection
        st_au, aud = self._req("/api/audit")
        self.assertEqual(st_au, 200)
        self.assertTrue(aud["chain"]["valid"])
        self.assertGreaterEqual(aud["chain"]["entries"], 5)

        # Tamper with DB row and verify chain flags invalid!
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE audit_log SET summary='TAMPERED' WHERE id=1")
        conn.commit()
        conn.close()
        st_au2, aud2 = self._req("/api/audit")
        self.assertEqual(st_au2, 200)
        self.assertFalse(aud2["chain"]["valid"])
        self.assertEqual(aud2["chain"]["broken_at_id"], 1)

    def test_github_ingest_and_box_sync_and_head(self) -> None:
        st_h, _ = self._req("/", method="HEAD")
        self.assertEqual(st_h, 200)

        st_g, gres = self._req("/api/ingest/github", method="POST", payload={"repo": "superfly/flyctl"})
        self.assertEqual(st_g, 200)
        self.assertTrue(gres["ok"])
        self.assertEqual(gres["github"]["full_name"], "superfly/flyctl")

        # Drop an unindexed file directly into Box and sync it into Pinecone
        self.gw.box_files["999001"] = {"name": "external-drop.md", "bytes": b"Direct Box upload content."}
        st_sy, sy = self._req("/api/box/sync", method="POST")
        self.assertEqual(st_sy, 200)
        self.assertEqual(sy["synced_count"], 1)

        # Reject malformed repo & Box ID
        st_bad_r, _ = self._req("/api/ingest/github", method="POST", payload={"repo": "not-valid-repo"})
        self.assertEqual(st_bad_r, 400)
        st_bad_b, _ = self._req("/api/box/file/abc-not-digits")
        self.assertEqual(st_bad_b, 400)


if __name__ == "__main__":
    unittest.main()
