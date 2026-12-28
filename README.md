# VaultPine — Zero-Secret Personal Knowledge & Governance Agent on a Fly.io Sprite

[![Fly.io Hack-mas 2026](https://img.shields.io/badge/Fly.io-Hack--mas%202026-10b981)](https://fly.io/hackmas/)
[![Zero Secrets](https://img.shields.io/badge/Raw%20Secrets%20in%20Sprite%20Env-0-059669)](#zero-secret-architecture)
[![Connectors](https://img.shields.io/badge/Fly.io%20Sprites%20Connectors-6%20Live-f59e0b)](#6-live-zero-secret-connectors)

**Live Demo on Fly.io Sprite:** https://sp-vaultpine-b7tco.sprites.app/

**VaultPine** is a persistent, zero-secret personal knowledge vault and governance agent running on a hardware-isolated **Fly.io Sprite** (`sp-vaultpine`). It archives markdown documents and live GitHub repository snapshots into **Box**, embeds and indexes them in **Pinecone** (`llama-text-embed-v2` + `bge-reranker-v2-m3` cross-encoder reranking), binds every action to a **WorkOS**-verified identity inside a tamper-evident SHA-256 hash-chained SQLite ledger, and delivers voice questions & spoken executive briefings through **Deepgram** (`nova-3` STT + `aura-2` TTS) — with **0 raw API keys or OAuth tokens anywhere inside the Sprite**.

---

## Why VaultPine?

Personal AI agents touch your most sensitive repositories, files, vector memory, and identity directories — yet most prototypes dump half a dozen plaintext API keys into `.env`. If an untrusted document or prompt injection executes a shell command inside the agent container, every credential is instantly leaked.

**VaultPine proves a better pattern on Fly.io Sprites:**
- **Zero credentials inside the VM:** Every upstream API call routes over local plain HTTP through `http://sprite.internal/v1/gateway/<provider>/<connector_id>/...`. Fly.io injects encrypted OAuth tokens / API keys outside the Sprite boundary.
- **Hardware-enforced least privilege:** Fly.io's Box OAuth Connector blocks destructive file deletion & sharing administration; Fly.io's Pinecone Connector blocks index deletion & reconfiguration.
- **Tamper-evident WorkOS governance:** Every ingest, Box sync, semantic search, and spoken briefing resolves live WorkOS user/org identity and appends a SHA-256 hash-chained audit record verified by `/api/audit`.

---

## 6 Live Zero-Secret Connectors

| Partner | Connector Mode | Live Gateway Capabilities Used |
|---|---|---|
| **Box** | Fly.io OAuth Connector | Creates/browses vault folder, uploads Markdown docs (`/upload/files/content`), auto-versions on 409 name collision (`/upload/files/:id/content`), downloads live files (`/2.0/files/:id/content`), syncs unindexed Box files → Pinecone |
| **Pinecone** | Fly.io BYOK Connector | Serverless 1024-dim index (`vaultpine-docs`), hosted embeddings (`/embed` · `llama-text-embed-v2`), vector upsert & similarity search (`/indexes/vaultpine-docs/query`), cross-encoder reranking (`/rerank` · `bge-reranker-v2-m3`) |
| **WorkOS** | Fly.io Custom API Connector | Live verified user & organization resolution (`/user_management/users`, `/organizations`) + AuthKit hosted sign-in link + cryptographic actor binding in SHA-256 audit ledger |
| **Deepgram** | Fly.io BYOK Connector | Voice question transcription (`POST /v1/listen?model=nova-3&smart_format=true`) & spoken executive briefings (`POST /v1/speak?model=aura-2-thalia-en&encoding=mp3`) |
| **GitHub** | Fly.io OAuth Connector | One-click repository metadata, recent commit history, and README ingestion straight into Box + Pinecone |
| **Fly.io Machines** | Fly.io Custom API Connector | Live fleet telemetry (`/v1/apps?org_slug=personal`) |

---

## Quickstart & Verification

### Run Unit Tests Locally (Zero External Dependencies)
```bash
python -m unittest discover -s tests -v
```

### Live Endpoints on `sp-vaultpine`
- `GET /` — Nordic Pine & Copper interactive web app
- `GET /healthz` — Liveness & zero-secret check
- `GET /api/status` — Live 6-connector latency, Box file count, Pinecone vector count, WorkOS identity & audit-chain verification
- `GET /api/vault/proof` — Runtime `os.environ` secret scan + gateway route manifest + hardware guardrails
- `POST /api/ingest` — Upload/version Markdown to Box → embed via Pinecone → upsert vectors → append WorkOS SHA-256 audit record
- `POST /api/ingest/github` — Fetch GitHub repo + README via OAuth Connector → archive in Box → index in Pinecone
- `POST /api/search` — 3-stage Pinecone RAG (`llama-text-embed-v2` → `vaultpine-docs` vector query → `bge-reranker-v2-m3` cross-encoder rerank) with Box source citations
- `POST /api/briefing/audio` — Deepgram Aura-2 spoken executive briefing
- `POST /api/voice/ask` — Deepgram Nova-3 STT → Pinecone RAG → Deepgram Aura-2 audio answer
- `GET /api/box/files` & `GET /api/box/file/:id` & `POST /api/box/sync` — Live Box folder browser, file reader, and Box → Pinecone sync
- `GET /api/workos/policy` & `GET /api/audit` — Live WorkOS org/user policy + SHA-256 ledger integrity check

---

## Deploy to Your Own Fly.io Sprite

```bash
fly sprites create sp-vaultpine
fly sprites config update -s sp-vaultpine --url-auth public
fly sprites exec -s sp-vaultpine -- mkdir -p /home/sprite/vaultpine
# Upload server.py & index.html, then register the persistent HTTP service:
fly sprites services register http -s sp-vaultpine --port 8080 --cmd "python3 /home/sprite/vaultpine/server.py"
fly sprites checkpoint create -s sp-vaultpine
```

## License
MIT — see [LICENSE](LICENSE).
