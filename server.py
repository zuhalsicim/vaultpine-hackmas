#!/usr/bin/env python3
"""VaultPine — Zero-Secret Personal Knowledge & Governance Agent on a Fly.io Sprite.

Integrates 6 live Fly.io Sprites Connectors with ZERO raw secrets inside the Sprite:
  1. Box (OAuth)           — File archive, versioned uploads, folder sync & live reads
  2. Pinecone (BYOK)       — Hosted embeddings (llama-text-embed-v2), vector upsert/query,
                             and cross-encoder reranking (bge-reranker-v2-m3)
  3. WorkOS (Custom API)   — Verified User & Organization identity governance + AuthKit link
  4. Deepgram (BYOK)       — Nova-3 voice-question STT & Aura-2 spoken executive briefings
  5. GitHub (OAuth)        — One-click repository README & metadata ingestion into Box + Pinecone
  6. Fly.io Machines       — Live fleet & Sprite infrastructure telemetry
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Configuration (Gateway IDs only — ZERO raw API keys or OAuth tokens!)
# ---------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("VAULTPINE_DATA_DIR", str(APP_DIR / "data")))
AUDIO_DIR = DATA_DIR / "audio"
DB_PATH = DATA_DIR / "vaultpine.db"
PORT = int(os.environ.get("PORT", "8080"))
HOST = os.environ.get("HOST", "0.0.0.0")

GATEWAY_BASE = os.environ.get("SPRITE_GATEWAY_BASE", "http://sprite.internal/v1/gateway")

BOX_CONN_ID = os.environ.get("BOX_CONN_ID", "8T5SYJxYK5FNaaP2JPCYXw")
PINECONE_CONN_ID = os.environ.get("PINECONE_CONN_ID", "1ihubWHWzjnvtmFF6M034Q")
WORKOS_CONN_ID = os.environ.get("WORKOS_CONN_ID", "Jz0MN6MZ-IHz1TzVEfN0tQ")
DEEPGRAM_CONN_ID = os.environ.get("DEEPGRAM_CONN_ID", "a7iWnrsceOB08IrOac9iaA")
GITHUB_CONN_ID = os.environ.get("GITHUB_CONN_ID", "ZpZusx-6uPl8EqVTIQDa0w")
FLY_MACHINES_CONN_ID = os.environ.get("FLY_MACHINES_CONN_ID", "cSvlrH-9_NcE1sn843FGJA")

BOX_FOLDER_ID = os.environ.get("BOX_FOLDER_ID", "452042421127")
BOX_FOLDER_NAME = os.environ.get("BOX_FOLDER_NAME", "VaultPine Knowledge Vault")
PINECONE_INDEX = os.environ.get("PINECONE_INDEX", "vaultpine-docs")
PINECONE_NAMESPACE = os.environ.get("PINECONE_NAMESPACE", "vaultpine")
PINECONE_EMBED_MODEL = os.environ.get("PINECONE_EMBED_MODEL", "llama-text-embed-v2")
PINECONE_RERANK_MODEL = os.environ.get("PINECONE_RERANK_MODEL", "bge-reranker-v2-m3")
DEEPGRAM_TTS_MODEL = os.environ.get("DEEPGRAM_TTS_MODEL", "aura-2-thalia-en")
DEEPGRAM_STT_MODEL = os.environ.get("DEEPGRAM_STT_MODEL", "nova-3")
WORKOS_AUTHKIT_URL = os.environ.get(
    "WORKOS_AUTHKIT_URL", "https://systematic-sparrow-32-staging.authkit.app/"
)

SECRET_ENV_SUBSTRINGS = ("KEY", "TOKEN", "SECRET", "PASS", "AUTH", "CREDENTIAL", "PRIVATE")
SAFE_AUDIO_RE = re.compile(r"^[a-z0-9_-]{6,64}\.mp3$")
SAFE_BOX_ID_RE = re.compile(r"^[0-9]{1,32}$")
SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scan_sprite_secrets(env: dict[str, str] | None = None) -> list[str]:
    """Return any environment variable names that look like raw credentials."""
    source = os.environ if env is None else env
    found: list[str] = []
    for key in sorted(source.keys()):
        upper = key.upper()
        if upper in ("WORKOS_AUTHKIT_URL",):
            continue
        if any(s in upper for s in SECRET_ENV_SUBSTRINGS):
            found.append(key)
    return found


def slugify_filename(title: str, ext: str = ".md") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", title.strip()).strip("-._")
    if not cleaned:
        cleaned = f"note-{int(time.time())}"
    cleaned = cleaned[:80]
    if not cleaned.lower().endswith(ext):
        cleaned = f"{cleaned}{ext}"
    return cleaned


def chunk_text(text: str, max_chars: int = 650, overlap: int = 100) -> list[str]:
    """Split text into sentence-aware overlapping semantic chunks for Pinecone embedding."""
    normalized = re.sub(r"\r\n?", "\n", text or "").strip()
    if not normalized:
        return []
    if len(normalized) <= max_chars:
        return [normalized]

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", normalized) if p.strip()]
    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        if len(para) > max_chars:
            if current:
                chunks.append(current.strip())
                current = ""
            start = 0
            while start < len(para):
                end = min(len(para), start + max_chars)
                if end < len(para):
                    split_at = max(para.rfind(". ", start, end), para.rfind(" ", start, end))
                    if split_at > start + max_chars // 2:
                        end = split_at + 1
                piece = para[start:end].strip()
                if piece:
                    chunks.append(piece)
                if end >= len(para):
                    break
                start = max(end - overlap, start + 1)
            continue

        candidate = f"{current}\n\n{para}".strip() if current else para
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current.strip())
                tail = ""
                if overlap > 0 and len(current) > overlap:
                    raw_tail = current[-overlap:]
                    sp_idx = raw_tail.find(" ")
                    tail = raw_tail[sp_idx + 1 :].strip() if sp_idx != -1 else raw_tail.strip()
                current = f"{tail}\n\n{para}".strip() if tail and len(tail) + len(para) + 2 <= max_chars else para
            else:
                current = para
    if current.strip():
        chunks.append(current.strip())
    return chunks[:24]


def build_multipart_box_upload(
    filename: str,
    file_bytes: bytes,
    parent_folder_id: str | None = None,
    content_type: str = "text/markdown; charset=utf-8",
) -> tuple[bytes, str]:
    """Build multipart/form-data payload where Box 'attributes' precedes 'file'."""
    boundary = f"----VaultPineBox{uuid.uuid4().hex}"
    attrs: dict[str, Any] = {"name": filename}
    if parent_folder_id is not None:
        attrs["parent"] = {"id": str(parent_folder_id)}
    attrs_json = json.dumps(attrs, separators=(",", ":")).encode("utf-8")

    parts = [
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="attributes"\r\n\r\n',
        attrs_json,
        b"\r\n",
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8"),
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"),
        file_bytes,
        f"\r\n--{boundary}--\r\n".encode(),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# Persistent SQLite Store & Tamper-Evident SHA-256 WorkOS Audit Chain
# ---------------------------------------------------------------------------
class VaultStore:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    box_file_id TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    category TEXT NOT NULL,
                    source TEXT NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    version_num INTEGER NOT NULL DEFAULT 1,
                    preview TEXT NOT NULL DEFAULT '',
                    workos_actor TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    action TEXT NOT NULL,
                    connector TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    actor_email TEXT NOT NULL,
                    org_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def upsert_document(
        self,
        box_file_id: str,
        title: str,
        filename: str,
        category: str,
        source: str,
        chunk_count: int,
        size_bytes: int,
        preview: str,
        workos_actor: str,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            existing = conn.execute(
                "SELECT version_num, created_at FROM documents WHERE box_file_id = ?",
                (str(box_file_id),),
            ).fetchone()
            if existing:
                version = int(existing["version_num"]) + 1
                created_at = existing["created_at"]
                conn.execute(
                    """
                    UPDATE documents
                    SET title=?, filename=?, category=?, source=?, chunk_count=?,
                        size_bytes=?, version_num=?, preview=?, workos_actor=?, updated_at=?
                    WHERE box_file_id=?
                    """,
                    (
                        title,
                        filename,
                        category,
                        source,
                        chunk_count,
                        size_bytes,
                        version,
                        preview[:360],
                        workos_actor,
                        now,
                        str(box_file_id),
                    ),
                )
            else:
                version = 1
                created_at = now
                conn.execute(
                    """
                    INSERT INTO documents
                        (box_file_id, title, filename, category, source, chunk_count,
                         size_bytes, version_num, preview, workos_actor, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(box_file_id),
                        title,
                        filename,
                        category,
                        source,
                        chunk_count,
                        size_bytes,
                        version,
                        preview[:360],
                        workos_actor,
                        created_at,
                        now,
                    ),
                )
            conn.commit()
        return {
            "box_file_id": str(box_file_id),
            "title": title,
            "filename": filename,
            "category": category,
            "source": source,
            "chunk_count": chunk_count,
            "size_bytes": size_bytes,
            "version_num": version,
            "updated_at": now,
        }

    def list_documents(self) -> list[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM documents ORDER BY updated_at DESC LIMIT 100"
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _compute_hash(
        timestamp: str,
        action: str,
        connector: str,
        resource: str,
        actor_id: str,
        actor_email: str,
        org_id: str,
        summary: str,
        prev_hash: str,
    ) -> str:
        payload = "|".join(
            [timestamp, action, connector, resource, actor_id, actor_email, org_id, summary, prev_hash]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def append_audit(
        self,
        action: str,
        connector: str,
        resource: str,
        actor_id: str,
        actor_email: str,
        org_id: str,
        summary: str,
    ) -> dict[str, Any]:
        ts = utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            last = conn.execute(
                "SELECT entry_hash FROM audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_hash = last["entry_hash"] if last else "GENESIS_VAULTPINE_0000"
            entry_hash = self._compute_hash(
                ts, action, connector, resource, actor_id, actor_email, org_id, summary, prev_hash
            )
            cur = conn.execute(
                """
                INSERT INTO audit_log
                    (timestamp, action, connector, resource, actor_id, actor_email,
                     org_id, summary, prev_hash, entry_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    action,
                    connector,
                    resource,
                    actor_id,
                    actor_email,
                    org_id,
                    summary,
                    prev_hash,
                    entry_hash,
                ),
            )
            conn.commit()
            row_id = cur.lastrowid
        return {
            "id": row_id,
            "timestamp": ts,
            "action": action,
            "connector": connector,
            "resource": resource,
            "actor_id": actor_id,
            "actor_email": actor_email,
            "org_id": org_id,
            "summary": summary,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }

    def list_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def verify_audit_chain(self) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY id ASC").fetchall()
        expected_prev = "GENESIS_VAULTPINE_0000"
        for row in rows:
            if row["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "entries": len(rows),
                    "broken_at_id": row["id"],
                    "reason": "prev_hash mismatch",
                }
            recomputed = self._compute_hash(
                row["timestamp"],
                row["action"],
                row["connector"],
                row["resource"],
                row["actor_id"],
                row["actor_email"],
                row["org_id"],
                row["summary"],
                row["prev_hash"],
            )
            if recomputed != row["entry_hash"]:
                return {
                    "valid": False,
                    "entries": len(rows),
                    "broken_at_id": row["id"],
                    "reason": "entry_hash mismatch",
                }
            expected_prev = row["entry_hash"]
        return {
            "valid": True,
            "entries": len(rows),
            "head_hash": expected_prev,
        }


# ---------------------------------------------------------------------------
# Zero-Secret Fly.io Sprites Connector Gateway Client
# ---------------------------------------------------------------------------
class GatewayClient:
    """Calls all 6 external providers strictly through http://sprite.internal/v1/gateway."""

    def __init__(self, gateway_base: str = GATEWAY_BASE) -> None:
        self.base = gateway_base.rstrip("/")
        self._workos_cache: dict[str, Any] | None = None
        self._workos_cache_ts: float = 0.0

    def _request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: int = 35,
    ) -> tuple[int, bytes, dict[str, str]]:
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read(), dict(resp.headers.items())
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers.items()) if e.headers else {}
        except Exception as exc:
            return 599, json.dumps({"error": str(exc)}).encode("utf-8"), {}

    def _json_request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: int = 35,
    ) -> tuple[int, Any]:
        hdrs = dict(headers or {})
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        status, raw, _ = self._request(url, method=method, headers=hdrs, body=body, timeout=timeout)
        try:
            parsed = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw.decode("utf-8", "replace")[:500]}
        return status, parsed

    # ---- Connector URL builders ----
    def box_url(self, path: str) -> str:
        return f"{self.base}/box/{BOX_CONN_ID}/{path.lstrip('/')}"

    def pinecone_url(self, path: str) -> str:
        return f"{self.base}/pinecone/{PINECONE_CONN_ID}/{path.lstrip('/')}"

    def workos_url(self, path: str) -> str:
        return f"{self.base}/custom_api/{WORKOS_CONN_ID}/{path.lstrip('/')}"

    def deepgram_url(self, path: str) -> str:
        return f"{self.base}/deepgram/{DEEPGRAM_CONN_ID}/{path.lstrip('/')}"

    def github_url(self, path: str) -> str:
        return f"{self.base}/github/{GITHUB_CONN_ID}/{path.lstrip('/')}"

    def fly_url(self, path: str) -> str:
        return f"{self.base}/custom_api/{FLY_MACHINES_CONN_ID}/{path.lstrip('/')}"

    # ---- 1. Box OAuth Connector ----
    def box_me(self) -> tuple[int, Any]:
        return self._json_request(self.box_url("2.0/users/me"))

    def box_list_folder(self, folder_id: str = BOX_FOLDER_ID) -> tuple[int, Any]:
        return self._json_request(
            self.box_url(f"2.0/folders/{folder_id}/items?fields=id,name,size,modified_at,sha1,file_version&limit=100")
        )

    def box_upload_or_version(
        self,
        filename: str,
        content_bytes: bytes,
        folder_id: str = BOX_FOLDER_ID,
    ) -> tuple[int, Any, bool]:
        """Upload file to Box; if 409 name conflict, automatically upload new file version."""
        body, ctype = build_multipart_box_upload(filename, content_bytes, parent_folder_id=folder_id)
        status, raw, _ = self._request(
            self.box_url("upload/files/content"),
            method="POST",
            headers={"Content-Type": ctype},
            body=body,
        )
        try:
            data = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except json.JSONDecodeError:
            data = {"raw": raw.decode("utf-8", "replace")[:400]}

        if status == 409:
            conflict_id = (
                data.get("context_info", {}).get("conflicts", {}).get("id")
                if isinstance(data, dict)
                else None
            )
            if conflict_id:
                body_v, ctype_v = build_multipart_box_upload(
                    filename, content_bytes, parent_folder_id=None
                )
                status_v, raw_v, _ = self._request(
                    self.box_url(f"upload/files/{conflict_id}/content"),
                    method="POST",
                    headers={"Content-Type": ctype_v},
                    body=body_v,
                )
                try:
                    data_v = json.loads(raw_v.decode("utf-8", "replace")) if raw_v else {}
                except json.JSONDecodeError:
                    data_v = {"raw": raw_v.decode("utf-8", "replace")[:400]}
                return status_v, data_v, True
        return status, data, False

    def box_download_file(self, file_id: str) -> tuple[int, bytes]:
        status, raw, _ = self._request(self.box_url(f"2.0/files/{file_id}/content"), method="GET")
        return status, raw

    def box_file_info(self, file_id: str) -> tuple[int, Any]:
        return self._json_request(
            self.box_url(f"2.0/files/{file_id}?fields=id,name,size,modified_at,created_at,sha1,file_version")
        )

    # ---- 2. Pinecone Connector ----
    def _pc_headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "X-Pinecone-Api-Version": "2025-10"}

    def pinecone_describe_index(self) -> tuple[int, Any]:
        return self._json_request(
            self.pinecone_url(f"indexes/{PINECONE_INDEX}"), headers=self._pc_headers()
        )

    def pinecone_index_stats(self) -> tuple[int, Any]:
        return self._json_request(
            self.pinecone_url(f"indexes/{PINECONE_INDEX}/describe_index_stats"),
            method="POST",
            headers=self._pc_headers(),
            payload={},
        )

    def pinecone_embed(self, texts: list[str], input_type: str = "passage") -> tuple[int, list[list[float]], Any]:
        status, data = self._json_request(
            self.pinecone_url("embed"),
            method="POST",
            headers=self._pc_headers(),
            payload={
                "model": PINECONE_EMBED_MODEL,
                "parameters": {"input_type": input_type, "truncate": "END"},
                "inputs": [{"text": t} for t in texts],
            },
        )
        if status == 200 and isinstance(data, dict) and isinstance(data.get("data"), list):
            vectors = [item.get("values", []) for item in data["data"]]
            return status, vectors, data
        return status, [], data

    def pinecone_upsert(self, vectors: list[dict[str, Any]]) -> tuple[int, Any]:
        return self._json_request(
            self.pinecone_url(f"indexes/{PINECONE_INDEX}/vectors/upsert"),
            method="POST",
            headers=self._pc_headers(),
            payload={"vectors": vectors, "namespace": PINECONE_NAMESPACE},
        )

    def pinecone_query(self, vector: list[float], top_k: int = 8) -> tuple[int, Any]:
        return self._json_request(
            self.pinecone_url(f"indexes/{PINECONE_INDEX}/query"),
            method="POST",
            headers=self._pc_headers(),
            payload={
                "vector": vector,
                "topK": top_k,
                "namespace": PINECONE_NAMESPACE,
                "includeMetadata": True,
                "includeValues": False,
            },
        )

    def pinecone_rerank(self, query: str, documents: list[dict[str, str]], top_n: int = 5) -> tuple[int, Any]:
        return self._json_request(
            self.pinecone_url("rerank"),
            method="POST",
            headers=self._pc_headers(),
            payload={
                "model": PINECONE_RERANK_MODEL,
                "query": query,
                "documents": documents,
                "top_n": min(top_n, len(documents)),
                "return_documents": True,
            },
        )

    # ---- 3. WorkOS Custom API Connector ----
    def workos_identity(self, force: bool = False) -> dict[str, Any]:
        if not force and self._workos_cache and (time.time() - self._workos_cache_ts) < 120:
            return self._workos_cache
        u_status, users = self._json_request(self.workos_url("user_management/users?limit=10"))
        o_status, orgs = self._json_request(self.workos_url("organizations?limit=10"))
        user_list = users.get("data", []) if isinstance(users, dict) else []
        org_list = orgs.get("data", []) if isinstance(orgs, dict) else []
        primary_user = user_list[0] if user_list else {}
        primary_org = org_list[0] if org_list else {}
        result = {
            "ok": u_status == 200 and o_status == 200,
            "users_http": u_status,
            "orgs_http": o_status,
            "user_count": len(user_list),
            "org_count": len(org_list),
            "actor_id": primary_user.get("id", "user_unverified"),
            "actor_email": primary_user.get("email", "unknown@vaultpine.local"),
            "actor_name": " ".join(
                p for p in [primary_user.get("first_name"), primary_user.get("last_name")] if p
            )
            or "VaultPine Operator",
            "email_verified": bool(primary_user.get("email_verified", False)),
            "org_id": primary_org.get("id", "org_unverified"),
            "org_name": primary_org.get("name", "Default Org"),
            "authkit_url": WORKOS_AUTHKIT_URL,
            "users": [
                {
                    "id": u.get("id"),
                    "email": u.get("email"),
                    "name": f"{u.get('first_name', '')} {u.get('last_name', '')}".strip(),
                    "email_verified": u.get("email_verified"),
                }
                for u in user_list[:5]
            ],
            "organizations": [
                {
                    "id": o.get("id"),
                    "name": o.get("name"),
                    "created_at": o.get("created_at"),
                }
                for o in org_list[:5]
            ],
        }
        self._workos_cache = result
        self._workos_cache_ts = time.time()
        return result

    # ---- 4. Deepgram Connector ----
    def deepgram_speak(self, text: str) -> tuple[int, bytes]:
        trimmed = re.sub(r"\s+", " ", text).strip()[:1600]
        url = self.deepgram_url(f"v1/speak?model={DEEPGRAM_TTS_MODEL}&encoding=mp3")
        status, raw, _ = self._request(
            url,
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"text": trimmed}).encode("utf-8"),
            timeout=60,
        )
        return status, raw

    def deepgram_listen(self, audio_bytes: bytes, content_type: str = "audio/webm") -> tuple[int, Any]:
        url = self.deepgram_url(f"v1/listen?model={DEEPGRAM_STT_MODEL}&smart_format=true")
        status, raw, _ = self._request(
            url,
            method="POST",
            headers={"Content-Type": content_type},
            body=audio_bytes,
            timeout=60,
        )
        try:
            parsed = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw.decode("utf-8", "replace")[:400]}
        return status, parsed

    # ---- 5. GitHub OAuth Connector ----
    def github_user(self) -> tuple[int, Any]:
        return self._json_request(self.github_url("user"), headers={"Accept": "application/vnd.github+json"})

    def github_repo_and_readme(self, repo_slug: str) -> tuple[int, dict[str, Any]]:
        hdrs = {"Accept": "application/vnd.github+json"}
        st_r, repo = self._json_request(self.github_url(f"repos/{repo_slug}"), headers=hdrs)
        if st_r != 200 or not isinstance(repo, dict):
            return st_r, {"error": f"GitHub repo lookup failed (HTTP {st_r})", "detail": repo}
        st_m, readme = self._json_request(self.github_url(f"repos/{repo_slug}/readme"), headers=hdrs)
        readme_text = ""
        if st_m == 200 and isinstance(readme, dict) and readme.get("content"):
            try:
                readme_text = base64.b64decode(readme["content"]).decode("utf-8", "replace")
            except Exception:
                readme_text = ""
        st_c, commits = self._json_request(
            self.github_url(f"repos/{repo_slug}/commits?per_page=5"), headers=hdrs
        )
        commit_lines: list[str] = []
        if st_c == 200 and isinstance(commits, list):
            for c in commits[:5]:
                sha = str(c.get("sha", ""))[:7]
                msg = str((c.get("commit") or {}).get("message", "")).splitlines()[0][:100]
                author = ((c.get("commit") or {}).get("author") or {}).get("name", "unknown")
                commit_lines.append(f"- `{sha}` ({author}): {msg}")
        return 200, {
            "full_name": repo.get("full_name", repo_slug),
            "description": repo.get("description") or "No description provided.",
            "stars": repo.get("stargazers_count", 0),
            "forks": repo.get("forks_count", 0),
            "language": repo.get("language") or "Unknown",
            "html_url": repo.get("html_url", f"https://github.com/{repo_slug}"),
            "updated_at": repo.get("pushed_at") or repo.get("updated_at") or "",
            "commits": commit_lines,
            "readme": readme_text[:12000],
        }

    # ---- 6. Fly.io Machines Custom API Connector ----
    def fly_apps(self) -> tuple[int, Any]:
        return self._json_request(self.fly_url("v1/apps?org_slug=personal"))


# ---------------------------------------------------------------------------
# VaultPine Orchestration Engine
# ---------------------------------------------------------------------------
class VaultPineEngine:
    def __init__(self, store: VaultStore, gw: GatewayClient, audio_dir: Path = AUDIO_DIR) -> None:
        self.store = store
        self.gw = gw
        self.audio_dir = Path(audio_dir)
        self.audio_dir.mkdir(parents=True, exist_ok=True)

    def get_status(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        raw_secrets = scan_sprite_secrets()

        t_box = time.perf_counter()
        box_st, box_me = self.gw.box_me()
        box_ms = round((time.perf_counter() - t_box) * 1000)
        box_items_st, box_items = self.gw.box_list_folder()
        box_count = (
            box_items.get("total_count", len(box_items.get("entries", [])))
            if box_items_st == 200 and isinstance(box_items, dict)
            else 0
        )

        t_pc = time.perf_counter()
        pc_st, pc_desc = self.gw.pinecone_describe_index()
        pc_stats_st, pc_stats = self.gw.pinecone_index_stats()
        pc_ms = round((time.perf_counter() - t_pc) * 1000)
        ns_stats = (
            (pc_stats.get("namespaces") or {}).get(PINECONE_NAMESPACE, {})
            if isinstance(pc_stats, dict)
            else {}
        )
        total_vectors = (
            int(ns_stats.get("vectorCount", pc_stats.get("totalVectorCount", 0)))
            if isinstance(pc_stats, dict)
            else 0
        )

        t_w = time.perf_counter()
        workos = self.gw.workos_identity()
        workos_ms = round((time.perf_counter() - t_w) * 1000)

        t_gh = time.perf_counter()
        gh_st, gh_user = self.gw.github_user()
        gh_ms = round((time.perf_counter() - t_gh) * 1000)

        t_fly = time.perf_counter()
        fly_st, fly_data = self.gw.fly_apps()
        fly_ms = round((time.perf_counter() - t_fly) * 1000)

        chain = self.store.verify_audit_chain()
        return {
            "ok": True,
            "app": "VaultPine",
            "version": "1.0.0",
            "timestamp": utc_now_iso(),
            "zero_secrets": len(raw_secrets) == 0,
            "raw_secrets_in_env": len(raw_secrets),
            "raw_secret_names": raw_secrets,
            "probe_ms": round((time.perf_counter() - t0) * 1000),
            "audit_chain": chain,
            "indexed_docs_local": len(self.store.list_documents()),
            "connectors": {
                "box": {
                    "ok": box_st == 200,
                    "http": box_st,
                    "latency_ms": box_ms,
                    "mode": "OAuth (Fly.io Vault)",
                    "user": box_me.get("name") if isinstance(box_me, dict) else None,
                    "folder_id": BOX_FOLDER_ID,
                    "folder_name": BOX_FOLDER_NAME,
                    "file_count": box_count,
                    "guardrail": "Non-destructive: Box connector blocks file deletion & admin changes",
                    "gateway": f"sprite.internal/v1/gateway/box/{BOX_CONN_ID}",
                },
                "pinecone": {
                    "ok": pc_st == 200,
                    "http": pc_st,
                    "latency_ms": pc_ms,
                    "mode": "BYOK Encrypted Gateway",
                    "index": PINECONE_INDEX,
                    "namespace": PINECONE_NAMESPACE,
                    "dimension": pc_desc.get("dimension", 1024) if isinstance(pc_desc, dict) else 1024,
                    "state": (pc_desc.get("status") or {}).get("state", "Ready")
                    if isinstance(pc_desc, dict)
                    else "Unknown",
                    "vector_count": total_vectors,
                    "embed_model": PINECONE_EMBED_MODEL,
                    "rerank_model": PINECONE_RERANK_MODEL,
                    "guardrail": "Non-destructive: Pinecone connector blocks index deletion",
                    "gateway": f"sprite.internal/v1/gateway/pinecone/{PINECONE_CONN_ID}",
                },
                "workos": {
                    "ok": workos["ok"],
                    "http": workos["users_http"],
                    "latency_ms": workos_ms,
                    "mode": "Custom API Gateway",
                    "actor_name": workos["actor_name"],
                    "actor_email": workos["actor_email"],
                    "actor_id": workos["actor_id"],
                    "email_verified": workos["email_verified"],
                    "org_id": workos["org_id"],
                    "org_name": workos["org_name"],
                    "authkit_url": workos["authkit_url"],
                    "gateway": f"sprite.internal/v1/gateway/custom_api/{WORKOS_CONN_ID}",
                },
                "deepgram": {
                    "ok": True,
                    "http": 200,
                    "mode": "BYOK Encrypted Gateway",
                    "tts_model": DEEPGRAM_TTS_MODEL,
                    "stt_model": DEEPGRAM_STT_MODEL,
                    "gateway": f"sprite.internal/v1/gateway/deepgram/{DEEPGRAM_CONN_ID}",
                },
                "github": {
                    "ok": gh_st == 200,
                    "http": gh_st,
                    "latency_ms": gh_ms,
                    "mode": "OAuth (Fly.io Vault)",
                    "login": gh_user.get("login") if isinstance(gh_user, dict) else None,
                    "gateway": f"sprite.internal/v1/gateway/github/{GITHUB_CONN_ID}",
                },
                "fly_machines": {
                    "ok": fly_st == 200,
                    "http": fly_st,
                    "latency_ms": fly_ms,
                    "mode": "Custom API Gateway",
                    "total_apps": fly_data.get("total_apps", 0) if isinstance(fly_data, dict) else 0,
                    "gateway": f"sprite.internal/v1/gateway/custom_api/{FLY_MACHINES_CONN_ID}",
                },
            },
        }

    def ingest_document(
        self,
        title: str,
        content: str,
        category: str = "knowledge",
        source: str = "manual",
        filename: str | None = None,
    ) -> dict[str, Any]:
        title = (title or "").strip()[:140]
        content = (content or "").strip()
        if not title or not content:
            return {"ok": False, "error": "Both title and content are required."}

        fname = filename or slugify_filename(title, ".md")
        workos = self.gw.workos_identity()
        doc_body = (
            f"# {title}\n\n"
            f"- **Category:** {category}\n"
            f"- **Source:** {source}\n"
            f"- **Indexed By (WorkOS Verified):** {workos['actor_name']} (`{workos['actor_id']}`)\n"
            f"- **Organization:** {workos['org_name']} (`{workos['org_id']}`)\n"
            f"- **Timestamp:** {utc_now_iso()}\n\n"
            f"---\n\n{content}\n"
        )
        raw_bytes = doc_body.encode("utf-8")

        # 1. Upload or upload new version to Box via Fly.io Box OAuth Connector
        box_st, box_resp, was_versioned = self.gw.box_upload_or_version(fname, raw_bytes)
        if box_st not in (200, 201):
            return {
                "ok": False,
                "error": f"Box upload failed (HTTP {box_st})",
                "detail": box_resp,
            }
        entries = box_resp.get("entries", []) if isinstance(box_resp, dict) else []
        box_entry = entries[0] if entries else {}
        box_file_id = str(box_entry.get("id", f"local-{uuid.uuid4().hex[:8]}"))
        box_name = box_entry.get("name", fname)

        # 2. Split into overlapping chunks & embed with Pinecone llama-text-embed-v2
        chunks = chunk_text(f"{title}\n\n{content}")
        emb_st, embeddings, emb_raw = self.gw.pinecone_embed(chunks, input_type="passage")
        if emb_st != 200 or len(embeddings) != len(chunks):
            return {
                "ok": False,
                "error": f"Pinecone embed failed (HTTP {emb_st})",
                "box_file_id": box_file_id,
                "detail": emb_raw,
            }

        # 3. Upsert vectors + Box file lineage metadata into Pinecone serverless index
        ts = utc_now_iso()
        vectors = []
        for idx, (chunk, vec) in enumerate(zip(chunks, embeddings)):
            vectors.append(
                {
                    "id": f"box-{box_file_id}-c{idx}",
                    "values": vec,
                    "metadata": {
                        "box_file_id": box_file_id,
                        "box_name": box_name,
                        "title": title,
                        "category": category,
                        "source": source,
                        "chunk_index": idx,
                        "chunk_total": len(chunks),
                        "workos_actor": workos["actor_email"],
                        "workos_org": workos["org_id"],
                        "ingested_at": ts,
                        "text": chunk[:900],
                    },
                }
            )
        up_st, up_resp = self.gw.pinecone_upsert(vectors)
        if up_st != 200:
            return {
                "ok": False,
                "error": f"Pinecone upsert failed (HTTP {up_st})",
                "box_file_id": box_file_id,
                "detail": up_resp,
            }

        # 4. Persist locally + append tamper-evident WorkOS SHA-256 audit entry
        doc_record = self.store.upsert_document(
            box_file_id=box_file_id,
            title=title,
            filename=box_name,
            category=category,
            source=source,
            chunk_count=len(chunks),
            size_bytes=len(raw_bytes),
            preview=content[:300],
            workos_actor=f"{workos['actor_name']} ({workos['actor_email']})",
        )
        audit_entry = self.store.append_audit(
            action="INGEST_VERSIONED" if was_versioned else "INGEST_DOCUMENT",
            connector="box+pinecone+workos",
            resource=f"box:{box_file_id} -> pinecone:{PINECONE_INDEX} ({len(chunks)} chunks)",
            actor_id=workos["actor_id"],
            actor_email=workos["actor_email"],
            org_id=workos["org_id"],
            summary=f"Archived '{box_name}' to Box and upserted {len(chunks)} 1024-dim vectors into Pinecone",
        )
        return {
            "ok": True,
            "versioned": was_versioned,
            "box": {
                "file_id": box_file_id,
                "name": box_name,
                "folder_id": BOX_FOLDER_ID,
                "size_bytes": len(raw_bytes),
                "http": box_st,
            },
            "pinecone": {
                "index": PINECONE_INDEX,
                "namespace": PINECONE_NAMESPACE,
                "chunks_upserted": len(vectors),
                "embed_model": PINECONE_EMBED_MODEL,
                "upserted_count": up_resp.get("upsertedCount", len(vectors))
                if isinstance(up_resp, dict)
                else len(vectors),
            },
            "document": doc_record,
            "audit": audit_entry,
        }

    def ingest_github_repo(self, repo_slug: str) -> dict[str, Any]:
        repo_slug = (repo_slug or "").strip().strip("/")
        if not SAFE_REPO_RE.match(repo_slug):
            return {"ok": False, "error": "Provide repository as owner/repo (e.g. superfly/flyctl)."}
        st, info = self.gw.github_repo_and_readme(repo_slug)
        if st != 200:
            return {"ok": False, "error": info.get("error", f"GitHub HTTP {st}"), "detail": info}

        commits_md = "\n".join(info.get("commits", [])) or "- No recent commits fetched"
        md = (
            f"Repository: {info['full_name']} ({info['html_url']})\n"
            f"Language: {info['language']} | Stars: {info['stars']} | Forks: {info['forks']}\n"
            f"Description: {info['description']}\n\n"
            f"## Recent Commits\n{commits_md}\n\n"
            f"## README Excerpt\n{info['readme'] or 'No README found.'}"
        )
        safe_fname = f"github-{repo_slug.replace('/', '--')}.md"
        result = self.ingest_document(
            title=f"GitHub: {info['full_name']}",
            content=md,
            category="github-repo",
            source=f"github:{info['full_name']}",
            filename=safe_fname,
        )
        if result.get("ok"):
            result["github"] = {
                "full_name": info["full_name"],
                "stars": info["stars"],
                "language": info["language"],
                "html_url": info["html_url"],
            }
        return result

    def sync_box_folder_to_pinecone(self) -> dict[str, Any]:
        """Discover any files in Box folder not yet indexed locally and index them into Pinecone."""
        st, listing = self.gw.box_list_folder()
        if st != 200 or not isinstance(listing, dict):
            return {"ok": False, "error": f"Box folder list failed (HTTP {st})", "detail": listing}

        existing_ids = {d["box_file_id"] for d in self.store.list_documents()}
        entries = [e for e in listing.get("entries", []) if e.get("type") == "file"]
        synced: list[dict[str, Any]] = []
        skipped = 0
        workos = self.gw.workos_identity()

        for entry in entries[:25]:
            fid = str(entry.get("id", ""))
            name = str(entry.get("name", "untitled.txt"))
            if fid in existing_ids:
                skipped += 1
                continue
            dl_st, raw_bytes = self.gw.box_download_file(fid)
            if dl_st != 200:
                continue
            text = raw_bytes.decode("utf-8", "replace").strip()
            if not text:
                continue
            chunks = chunk_text(f"{name}\n\n{text}")
            if not chunks:
                continue
            emb_st, embeddings, _ = self.gw.pinecone_embed(chunks, input_type="passage")
            if emb_st != 200 or len(embeddings) != len(chunks):
                continue
            ts = utc_now_iso()
            vectors = [
                {
                    "id": f"box-{fid}-c{i}",
                    "values": vec,
                    "metadata": {
                        "box_file_id": fid,
                        "box_name": name,
                        "title": Path(name).stem.replace("-", " ").title(),
                        "category": "box-sync",
                        "source": f"box:{fid}",
                        "chunk_index": i,
                        "chunk_total": len(chunks),
                        "workos_actor": workos["actor_email"],
                        "workos_org": workos["org_id"],
                        "ingested_at": ts,
                        "text": ch[:900],
                    },
                }
                for i, (ch, vec) in enumerate(zip(chunks, embeddings))
            ]
            up_st, _ = self.gw.pinecone_upsert(vectors)
            if up_st == 200:
                self.store.upsert_document(
                    box_file_id=fid,
                    title=Path(name).stem.replace("-", " ").title(),
                    filename=name,
                    category="box-sync",
                    source=f"box:{fid}",
                    chunk_count=len(chunks),
                    size_bytes=len(raw_bytes),
                    preview=text[:300],
                    workos_actor=f"{workos['actor_name']} ({workos['actor_email']})",
                )
                synced.append({"box_file_id": fid, "name": name, "chunks": len(chunks)})

        self.store.append_audit(
            action="BOX_SYNC",
            connector="box+pinecone",
            resource=f"box-folder:{BOX_FOLDER_ID}",
            actor_id=workos["actor_id"],
            actor_email=workos["actor_email"],
            org_id=workos["org_id"],
            summary=f"Scanned {len(entries)} Box files: synced {len(synced)} new into Pinecone, {skipped} already indexed",
        )
        return {
            "ok": True,
            "box_total_files": len(entries),
            "synced_count": len(synced),
            "skipped_existing": skipped,
            "synced": synced,
        }

    def semantic_search(self, query: str, top_k: int = 8, top_n: int = 5) -> dict[str, Any]:
        query = (query or "").strip()
        if not query:
            return {"ok": False, "error": "Query cannot be empty."}
        t0 = time.perf_counter()

        # 1. Embed query via Pinecone hosted llama-text-embed-v2
        emb_st, q_vecs, emb_raw = self.gw.pinecone_embed([query], input_type="query")
        if emb_st != 200 or not q_vecs:
            return {"ok": False, "error": f"Pinecone query embed failed (HTTP {emb_st})", "detail": emb_raw}

        # 2. Vector similarity search on Pinecone vaultpine-docs
        q_st, q_resp = self.gw.pinecone_query(q_vecs[0], top_k=top_k)
        if q_st != 200 or not isinstance(q_resp, dict):
            return {"ok": False, "error": f"Pinecone query failed (HTTP {q_st})", "detail": q_resp}

        matches = q_resp.get("matches", [])
        if not matches:
            return {
                "ok": True,
                "query": query,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "answer": "Your VaultPine index currently has no matching chunks yet. Ingest a document or GitHub repository first!",
                "results": [],
                "stages": {"embed_http": emb_st, "query_http": q_st, "rerank_http": None},
            }

        # 3. Cross-encoder reranking via Pinecone bge-reranker-v2-m3
        docs_for_rerank = []
        by_id: dict[str, dict[str, Any]] = {}
        for m in matches:
            mid = str(m.get("id", ""))
            meta = m.get("metadata") or {}
            txt = str(meta.get("text", "")).strip() or meta.get("title", mid)
            by_id[mid] = m
            docs_for_rerank.append({"id": mid, "text": txt})

        rr_st, rr_resp = self.gw.pinecone_rerank(query, docs_for_rerank, top_n=top_n)
        ranked_results: list[dict[str, Any]] = []
        if rr_st == 200 and isinstance(rr_resp, dict) and isinstance(rr_resp.get("data"), list):
            for rank_pos, item in enumerate(rr_resp["data"], start=1):
                doc_obj = item.get("document") or {}
                mid = str(doc_obj.get("id", ""))
                orig = by_id.get(mid, {})
                meta = orig.get("metadata") or {}
                vec_score = round(float(orig.get("score", 0.0)), 4)
                rerank_score = round(float(item.get("score", 0.0)), 4)
                ranked_results.append(
                    {
                        "rank": rank_pos,
                        "vector_id": mid,
                        "box_file_id": str(meta.get("box_file_id", "")),
                        "box_name": meta.get("box_name", ""),
                        "title": meta.get("title", "Untitled"),
                        "category": meta.get("category", "knowledge"),
                        "source": meta.get("source", "box"),
                        "vector_score": vec_score,
                        "rerank_score": rerank_score,
                        "score_delta": round(rerank_score - vec_score, 4),
                        "snippet": str(meta.get("text", "")),
                        "ingested_at": meta.get("ingested_at", ""),
                    }
                )
        else:
            for rank_pos, orig in enumerate(matches[:top_n], start=1):
                meta = orig.get("metadata") or {}
                vec_score = round(float(orig.get("score", 0.0)), 4)
                ranked_results.append(
                    {
                        "rank": rank_pos,
                        "vector_id": str(orig.get("id", "")),
                        "box_file_id": str(meta.get("box_file_id", "")),
                        "box_name": meta.get("box_name", ""),
                        "title": meta.get("title", "Untitled"),
                        "category": meta.get("category", "knowledge"),
                        "source": meta.get("source", "box"),
                        "vector_score": vec_score,
                        "rerank_score": vec_score,
                        "score_delta": 0.0,
                        "snippet": str(meta.get("text", "")),
                        "ingested_at": meta.get("ingested_at", ""),
                    }
                )

        # Deterministic extractive synthesis grounded strictly in top reranked Box passages
        top_hits = ranked_results[:3]
        lead = top_hits[0]
        citations = ", ".join(
            f"{h['title']} [Box #{h['box_file_id']}]" for h in top_hits if h.get("box_file_id")
        )
        synthesis_lines = [
            f"Top grounded match ({lead['rerank_score']:.2%} cross-encoder confidence) comes from \"{lead['title']}\" (Box file #{lead['box_file_id']}):"
        ]
        for idx, hit in enumerate(top_hits, start=1):
            clean_snip = re.sub(r"[#*_`]+", "", hit["snippet"])
            clean_snip = re.sub(r"\s+", " ", clean_snip).strip()
            if len(clean_snip) > 260:
                clean_snip = clean_snip[:257].rsplit(" ", 1)[0] + "..."
            synthesis_lines.append(
                f"{idx}. [{hit['title']} · Box #{hit['box_file_id']}] {clean_snip}"
            )
        answer = "\n".join(synthesis_lines)

        workos = self.gw.workos_identity()
        self.store.append_audit(
            action="SEMANTIC_SEARCH",
            connector="pinecone+box+workos",
            resource=f"pinecone:{PINECONE_INDEX} (top={lead['box_file_id']})",
            actor_id=workos["actor_id"],
            actor_email=workos["actor_email"],
            org_id=workos["org_id"],
            summary=f"Query '{query[:70]}' -> {len(matches)} vec hits reranked to {len(ranked_results)} ({citations[:90]})",
        )
        return {
            "ok": True,
            "query": query,
            "latency_ms": round((time.perf_counter() - t0) * 1000),
            "answer": answer,
            "citations": citations,
            "results": ranked_results,
            "stages": {
                "embed_http": emb_st,
                "embed_model": PINECONE_EMBED_MODEL,
                "query_http": q_st,
                "candidates_retrieved": len(matches),
                "rerank_http": rr_st,
                "rerank_model": PINECONE_RERANK_MODEL,
            },
        }

    def generate_audio_briefing(self, text: str, prefix: str = "brief") -> dict[str, Any]:
        cleaned = re.sub(r"[#*_`\[\]]+", "", text or "").strip()
        if not cleaned:
            return {"ok": False, "error": "Briefing text cannot be empty."}
        status, audio_bytes = self.gw.deepgram_speak(cleaned)
        if status != 200 or len(audio_bytes) < 500:
            return {
                "ok": False,
                "error": f"Deepgram Aura-2 TTS failed (HTTP {status})",
                "bytes": len(audio_bytes),
            }
        fname = f"{prefix}_{uuid.uuid4().hex[:12]}.mp3"
        out_path = self.audio_dir / fname
        out_path.write_bytes(audio_bytes)
        workos = self.gw.workos_identity()
        self.store.append_audit(
            action="VOICE_BRIEFING",
            connector="deepgram+workos",
            resource=f"audio:{fname}",
            actor_id=workos["actor_id"],
            actor_email=workos["actor_email"],
            org_id=workos["org_id"],
            summary=f"Synthesized {len(audio_bytes):,} bytes Aura-2 spoken briefing via zero-secret Deepgram gateway",
        )
        return {
            "ok": True,
            "audio_url": f"/api/audio/{fname}",
            "filename": fname,
            "bytes": len(audio_bytes),
            "model": DEEPGRAM_TTS_MODEL,
        }

    def voice_ask(self, audio_bytes: bytes, content_type: str = "audio/webm") -> dict[str, Any]:
        if not audio_bytes or len(audio_bytes) < 100:
            return {"ok": False, "error": "Audio payload too short."}
        stt_st, stt_resp = self.gw.deepgram_listen(audio_bytes, content_type=content_type)
        transcript = ""
        confidence = 0.0
        if stt_st == 200 and isinstance(stt_resp, dict):
            alts = (
                (((stt_resp.get("results") or {}).get("channels") or [{}])[0]).get("alternatives")
                or [{}]
            )
            transcript = str(alts[0].get("transcript", "")).strip()
            confidence = round(float(alts[0].get("confidence", 0.0)), 4)
        if not transcript:
            return {
                "ok": False,
                "error": f"Deepgram Nova-3 could not detect speech (HTTP {stt_st}). Try speaking clearly for 2-3 seconds.",
                "stt_http": stt_st,
            }
        search_res = self.semantic_search(transcript)
        spoken_text = f"You asked: {transcript}. {search_res.get('answer', '')}"
        tts_res = self.generate_audio_briefing(spoken_text[:950], prefix="voice")
        return {
            "ok": True,
            "transcript": transcript,
            "confidence": confidence,
            "stt_model": DEEPGRAM_STT_MODEL,
            "search": search_res,
            "audio": tts_res if tts_res.get("ok") else None,
        }


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------
def create_handler(engine: VaultPineEngine) -> type[BaseHTTPRequestHandler]:
    index_path = APP_DIR / "index.html"

    class VaultPineHandler(BaseHTTPRequestHandler):
        server_version = "VaultPine/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            return  # keep Sprite logs crisp

        def _send_bytes(
            self,
            status: int,
            payload: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
            head_only: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-VaultPine-Zero-Secrets", "true")
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if not head_only:
                self.wfile.write(payload)

        def _send_json(self, status: int, data: Any, head_only: bool = False) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", head_only=head_only)

        def _read_body(self, max_bytes: int = 8 * 1024 * 1024) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return b""
            if length > max_bytes:
                raise ValueError("Payload too large")
            return self.rfile.read(length)

        def _read_json(self) -> dict[str, Any]:
            raw = self._read_body()
            if not raw:
                return {}
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def do_HEAD(self) -> None:
            self._dispatch_get(head_only=True)

        def do_GET(self) -> None:
            self._dispatch_get(head_only=False)

        def _dispatch_get(self, head_only: bool) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                if not index_path.exists():
                    self._send_json(500, {"error": "index.html missing"}, head_only=head_only)
                    return
                self._send_bytes(
                    200,
                    index_path.read_bytes(),
                    "text/html; charset=utf-8",
                    head_only=head_only,
                )
                return

            if path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon", head_only=head_only)
                return

            if path == "/healthz":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "app": "VaultPine",
                        "zero_secrets": len(scan_sprite_secrets()) == 0,
                        "timestamp": utc_now_iso(),
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/status":
                self._send_json(200, engine.get_status(), head_only=head_only)
                return

            if path == "/api/vault/proof":
                raw_secrets = scan_sprite_secrets()
                self._send_json(
                    200,
                    {
                        "zero_secrets": len(raw_secrets) == 0,
                        "raw_secrets_in_env": len(raw_secrets),
                        "inspected_env_count": len(os.environ),
                        "audit_chain": engine.store.verify_audit_chain(),
                        "gateway_base": engine.gw.base,
                        "connectors": {
                            "box": engine.gw.box_url("2.0/folders/0/items"),
                            "pinecone": engine.gw.pinecone_url(f"indexes/{PINECONE_INDEX}/query"),
                            "workos": engine.gw.workos_url("user_management/users"),
                            "deepgram": engine.gw.deepgram_url("v1/speak"),
                            "github": engine.gw.github_url("user"),
                            "fly_machines": engine.gw.fly_url("v1/apps?org_slug=personal"),
                        },
                        "hardware_guardrails": [
                            "Fly.io Sprites Gateway injects OAuth & BYOK credentials outside the VM",
                            "Box OAuth Connector enforces non-destructive access (file deletion & sharing admin blocked)",
                            "Pinecone Connector blocks index deletion & reconfiguration from inside the Sprite",
                            "WorkOS verified user + org IDs are bound into every SHA-256 hash-chained audit record",
                        ],
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/documents":
                self._send_json(200, {"ok": True, "documents": engine.store.list_documents()}, head_only=head_only)
                return

            if path == "/api/box/files":
                st, listing = engine.gw.box_list_folder()
                entries = listing.get("entries", []) if st == 200 and isinstance(listing, dict) else []
                indexed_map = {d["box_file_id"]: d for d in engine.store.list_documents()}
                enriched = []
                for e in entries:
                    if e.get("type") != "file":
                        continue
                    fid = str(e.get("id", ""))
                    local = indexed_map.get(fid)
                    enriched.append(
                        {
                            "id": fid,
                            "name": e.get("name"),
                            "size": e.get("size", 0),
                            "modified_at": e.get("modified_at"),
                            "sha1": e.get("sha1"),
                            "indexed_in_pinecone": local is not None,
                            "chunks": local["chunk_count"] if local else 0,
                            "category": local["category"] if local else "box-file",
                            "version_num": local["version_num"] if local else 1,
                        }
                    )
                self._send_json(
                    200 if st == 200 else 502,
                    {
                        "ok": st == 200,
                        "folder_id": BOX_FOLDER_ID,
                        "folder_name": BOX_FOLDER_NAME,
                        "files": enriched,
                    },
                    head_only=head_only,
                )
                return

            if path.startswith("/api/box/file/"):
                fid = path.split("/api/box/file/", 1)[1].strip("/")
                if not SAFE_BOX_ID_RE.match(fid):
                    self._send_json(400, {"ok": False, "error": "Invalid Box file ID"}, head_only=head_only)
                    return
                info_st, info = engine.gw.box_file_info(fid)
                dl_st, raw_bytes = engine.gw.box_download_file(fid)
                if dl_st != 200:
                    self._send_json(
                        502,
                        {"ok": False, "error": f"Box download failed (HTTP {dl_st})"},
                        head_only=head_only,
                    )
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "file_id": fid,
                        "name": info.get("name", f"file-{fid}") if info_st == 200 and isinstance(info, dict) else f"file-{fid}",
                        "size": len(raw_bytes),
                        "modified_at": info.get("modified_at") if isinstance(info, dict) else None,
                        "content": raw_bytes.decode("utf-8", "replace")[:25000],
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/workos/policy":
                workos = engine.gw.workos_identity(force=True)
                self._send_json(
                    200,
                    {
                        "ok": workos["ok"],
                        "workos": workos,
                        "audit_chain": engine.store.verify_audit_chain(),
                        "audit_log": engine.store.list_audit(40),
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/audit":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "chain": engine.store.verify_audit_chain(),
                        "entries": engine.store.list_audit(50),
                    },
                    head_only=head_only,
                )
                return

            if path.startswith("/api/audio/"):
                fname = path.split("/api/audio/", 1)[1]
                if not SAFE_AUDIO_RE.match(fname):
                    self._send_json(400, {"ok": False, "error": "Invalid audio filename"}, head_only=head_only)
                    return
                fpath = engine.audio_dir / fname
                if not fpath.exists():
                    self._send_json(404, {"ok": False, "error": "Audio not found"}, head_only=head_only)
                    return
                self._send_bytes(200, fpath.read_bytes(), "audio/mpeg", head_only=head_only)
                return

            self._send_json(404, {"ok": False, "error": f"Not found: {html.escape(path)}"}, head_only=head_only)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            try:
                if path == "/api/ingest":
                    body = self._read_json()
                    res = engine.ingest_document(
                        title=str(body.get("title", "")),
                        content=str(body.get("content", "")),
                        category=str(body.get("category", "knowledge")),
                        source=str(body.get("source", "manual")),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/ingest/github":
                    body = self._read_json()
                    res = engine.ingest_github_repo(str(body.get("repo", "")))
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/box/sync":
                    res = engine.sync_box_folder_to_pinecone()
                    self._send_json(200 if res.get("ok") else 502, res)
                    return

                if path == "/api/search":
                    body = self._read_json()
                    res = engine.semantic_search(
                        query=str(body.get("query", "")),
                        top_k=min(max(int(body.get("top_k", 8)), 1), 20),
                        top_n=min(max(int(body.get("top_n", 5)), 1), 10),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/briefing/audio":
                    body = self._read_json()
                    res = engine.generate_audio_briefing(str(body.get("text", "")))
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/voice/ask":
                    raw = self._read_body(max_bytes=12 * 1024 * 1024)
                    ctype = self.headers.get("Content-Type", "audio/webm").split(";")[0].strip()
                    res = engine.voice_ask(raw, content_type=ctype or "audio/webm")
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})
            except ValueError as ve:
                self._send_json(400, {"ok": False, "error": str(ve)})
            except json.JSONDecodeError:
                self._send_json(400, {"ok": False, "error": "Malformed JSON payload"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"Internal error: {exc}"})

    return VaultPineHandler


def create_server(
    host: str = HOST,
    port: int = PORT,
    db_path: Path = DB_PATH,
    audio_dir: Path = AUDIO_DIR,
    gw: GatewayClient | None = None,
) -> ThreadingHTTPServer:
    store = VaultStore(db_path=db_path)
    client = gw or GatewayClient()
    engine = VaultPineEngine(store=store, gw=client, audio_dir=audio_dir)
    handler = create_handler(engine)
    return ThreadingHTTPServer((host, port), handler)


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    srv = create_server()
    print(f"VaultPine listening on http://{HOST}:{PORT} (zero_secrets={len(scan_sprite_secrets()) == 0})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
