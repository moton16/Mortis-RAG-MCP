# Mortis'RAG MCP

[![CI](https://github.com/moton16/Mortis-RAG-MCP/actions/workflows/ci.yml/badge.svg)](https://github.com/moton16/Mortis-RAG-MCP/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Version: 0.10.0](https://img.shields.io/badge/Version-0.10.0-blue.svg)](CHANGELOG_user.md)

English | [简体中文](README.md)

> A modern, standard-library-first RAG (Retrieval-Augmented Generation) MCP server for Obsidian and local knowledge bases.
> Source files stay securely on your machine. Rich support for hybrid search, text-to-image multimodal retrieval, virtual doc store, intelligent multi-vault routing, and pinpoint reading.

---

## 🚀 Current Release: v0.10.0 (Link Navigation · `_atlas/` Clue Pages · Universal WebDAV Index Sync)

v0.10.0 lets you follow clues from one note to the next, and lets several computers share one already-built index. It adds note-link and similar-content navigation, automatic query alias expansion, `_atlas/` clue-page guardrails, and cross-device index sync for any standard WebDAV storage. It includes everything from v0.9.2 (including the read-only index mode `[index] sync_enabled = false`).

- 🧭 **Read one note, follow the trail to the next**: `kb_read` now attaches a short list of related clues by default — which notes this note links to, which notes link back to it, and other notes or chapters with similar content. The size is capped; pass `include_nav=false` to turn it off.
- 🔤 **Automatic alias expansion**: `aliases` in note frontmatter and an optional `_glossary.md` at the vault root are expanded into extra synonym queries at search time, and the response tells you which terms were expanded.
- 🗂️ **`_atlas/` clue-page guardrails**: summary-style notes that you or an AI keep under `_atlas/` are returned as separate "second-hand clues" and never push out primary-source hits; when read they are labeled "not first-hand fact", and you are told to re-read the original if a source note has changed or been exempted.
- ☁️ **Universal WebDAV cross-device index sync (off by default)**: build the index once on a strong machine and publish it; other devices pull it and search immediately, avoiding repeated indexing and paid embedding. Works with any standard WebDAV service (Nextcloud, Synology, Alist, Jianguoyun, ...). Only the index of `.md` / `.markdown` / `.txt` notes is synced — your source files are never uploaded — and the password can come from an environment variable or a password file.
- 🧊 **Read-only mode still works**: `[index] sync_enabled = false` still means "read the existing index only, no automatic scanning", independent of WebDAV sync.
- ⏳ **Not included yet**: cross-device sync of parsed PDF / Office document content is not provided yet and is planned for a later release.
- 🔧 **No extra upgrade steps**: all new features have defaults, existing indexes and vector caches do not need rebuilding, and `config/app.toml.example` gained matching commented examples.

---

## 🏁 Previous Milestone: v0.9.2 (Paid Request Audit & Billing Safety Patch)

v0.9.2 makes the external paid-endpoint path **auditable, actionable, and never double-billed**: exactly one physical POST per call with no automatic retry, unknown results hold only the affected background batch instead of freezing the whole index, and a new `kb_request_control` tool gives you explicit operator exits. Data layout and existing config stay backward compatible.

- 🔒 **One call = one send, never billed twice**: 429 / 5xx / network errors / invalid JSON are classified and raised, never retried with backoff; paid POSTs **do not follow 3xx**, so `Authorization` is never forwarded to a redirect target and an already-sent request is never misclassified as "not sent" and re-sent.
- 🎛️ **Unknown results hold only the affected batch**: a component-level lease ledger plus a resume table hold only the impacted background inputs instead of freezing an entire profile; `retry` / `release` are explicit operator exits.
- 🧭 **New 17th tool `kb_request_control`**: inspect unknown-result holds, explicitly paused routes, and legacy records awaiting disposition, then act on them (`retry` / `abandon` / `release` / `pause_route` / `resume_route` / `resolve_legacy` / `audit_complete` / `prune_audit`); defaults to `dry_run=true` — no network, no watcher.
- 💰 **`kb_rebuild` previews before it bills**: when either the text or native media path points at a paid endpoint you must pass `confirm_cost=true`; otherwise you get a preview with zero requests and zero side effects.
- 🩺 **Two copy-paste-broken diagnostics fixed**: bare `python -m mortis_rag_mcp --doctor` is no longer rejected with exit 2 by the `--vault` gate; paid embed / rerank probes no longer always fail. `kb_export`'s `overwrite` is now declared in its tool schema.
- 🧩 **Text modality declaration & failure isolation (issue #17)**: `[embedding].input_modality_declaration` accepts `none` / `typed` / `hint` (default `none` stays OpenAI-compatible); text HTTP failures produce bounded summaries and repeated failures back off per source; local zero-cost builds checkpoint every 32 files / 30s, fallback scans pause while busy/pending/offline, and ingest retries only explicitly retryable transient errors.
- 🧊 **Read-only index mode `[index] sync_enabled = false`**: loads existing disk cache only and skips startup/watch/refresh sync; cold vaults report `sync_disabled` / `disabled (sync_enabled=false)` instead of `indexing`, and `kb_stats` exposes `sync_enabled`.
- 🖼️ **Rerank media policy & error split (issue #18)**: `[reranker]` adds `modalities = ["text"]` and `media_policy = "proxy_text"` (`proxy_text` | `vector_only` | `caption` | `placeholder`); declaring `"image"` currently falls back to `vector_only` over text-only HTTP; fanout avoids double-weighting non-reranked chunks; media links replace atomically per source and read errors split `STALE` / `SOURCE_CHANGED` / `STORE_CONFLICT`.
- 🛡️ **Retrieval, reuse & index resilience (issues #21 / #22)**: Route C CJK bigram coverage gate filters noisy long queries; read-only sibling-cache vector reuse in `placement = "home"` checks key/model/dim/space; local zero-cost endpoints fail fast when offline (`embedding_endpoint_offline`); FTS uses WAL + indexed source table with automatic corruption/legacy recovery (`fts_error`); a single plain file read/decode/embed failure no longer flips the whole generation `stale` and disables all vectors. `.gitignore` now ignores `config/*.bak*`.

---

## 🏁 Earlier Milestone: v0.9.1 (Fix & Performance Patch)

- 🛡️ **Zero-cost endpoints are no longer blocked**: an endpoint on a loopback address (e.g. `127.0.0.1`) with no API credential is no longer recorded in the paid ledger; the fail-closed side guarding real billing is untouched.
- 🔓 **Unresolved requests no longer freeze indexing forever**: a failed ledger write gets one compensating retry; a `prepared` intent on a zero-cost endpoint is released after its lease.
- ⚡ **Faster and cheaper**: document reads per search drop from 3 to 1; one `kb_rebuild` now runs a single full sync round (cold 3 → 1, warm 2 → 1).

---

## 🏁 Earlier Milestone: v0.9.0 (Major Feature Release)

v0.9.0 marks a comprehensive architectural leap and officially relicenses under the business-friendly **Apache License 2.0**, bringing the following core advancements:

- 🏢 **New Virtual Doc Store (`doc_store`)**: Structured parse facts from external documents (PDF/Word/PPT/Excel) now store in a decoupled virtual document database by default. **Zero modifications to original source notes and zero workspace pollution (no scattered `.mortis-parsed/` mirror files)**, backed by generational revision control, CAS verification, and section-level atomic checkpoint recovery.
- 🖼️ **Cross-Modal Text-to-Image Retrieval**: Bridges aligned multimodal embedding vector spaces, enabling users to **search and recall illustrations and diagrams directly via natural language text queries**; adds the `kb_read_media` tool to safely read media content under strict byte budgets (`budget_bytes`).
- 🧩 **Adaptive Token-Estimated Chunking (`estimated_tokens`)**: New knowledge bases default to token-aware chunking for superior semantic continuity and boundary precision; supports custom `{text}` prompt templates for both indexing and querying; natively indexes `.markdown` note files.
- 🔄 **Production Ingest Retry & Request Ledger**: `kb_ingest` introduces the `retry` action to resume failed or cancelled parsing tasks with checkpoint accuracy; adds CLI commands `--list-requests` and `--abandon-request` to inspect and abandon local intention records.
- 🧹 **Architectural Decoupling & Cleanup (Breaking Change)**: Completely removes deprecated, heavyweight ffmpeg-based audio transcription and transcoding pipelines. Lingering `[audio]` config sections are safely and silently ignored; all existing text notes, indexes, and vector caches are 100% seamlessly preserved.
- 🪟 **Windows Hardening & Concurrency Deadlock Fix**: Fully fixes UTF-8 BOM silent misparsing that historically caused legitimate configs to be falsely reported as BROKEN by `--doctor`; refactors read-write locks to eliminate self-enqueuing deadlocks during background indexing.

Full release notes and upgrade details can be found in [CHANGELOG_user.md](CHANGELOG_user.md).

---

## 🌟 Key Features

- 🧭 **Link navigation & alias expansion (0.10.0)**: `kb_read` attaches note-link and similar-content clues by default, searches expand `aliases` / `_glossary.md`, and `_atlas/` clue pages arrive as separate second-hand clues.
- ☁️ **Universal WebDAV cross-device index sync (0.10.0, off by default)**: build and publish on one device, pull and use on the others; works with Nextcloud / Synology / Alist / Jianguoyun and other standard WebDAV services.

- 🖼️ **Cross-Modal Text-to-Image & Media Read (0.9.0)**: Direct semantic retrieval of embedded images via natural language queries; `kb_read_media` accurately inspects and returns media chunks bounded by `budget_bytes` to prevent context buffer overflow.
- 🏢 **Non-Invasive Virtual Doc Store (0.9.0)**: Decoupled parsing storage keeps your note directory 100% pristine; provides section-level crash recovery and multi-generational atomic publication.
- 🧩 **Adaptive Token Chunking & Custom Templates (0.9.0)**: Token-aware chunking (`estimated_tokens`) produces natural semantic boundaries; independent `{text}` prompt template injection for embedding and querying.
- 🔄 **Ingest Retry & Request Ledger (0.9.0)**: Resumes document parsing via `kb_ingest(action="retry", job_id=...)`; CLI management for pending intentions with decoupled `index_state` lifecycle reporting.
- ⚡ **Compact Search & Section Read (0.8.1)**: Lightweight `compact=true` structured projection with whole-chunk budgeting cursors; `kb_read` resolves heading sections directly with accurate out-of-bounds line hints.
- 📂 **Zero Hardcoded Paths**: Attach any local folder as a knowledge base using `kb_init`. Persistent user-level registry without locking to fixed directory paths.
- 📖 **In-place Chunk Expansion & Wikilink Read (0.8.0)**: Read context directly via `kb_read(chunk_id=...)` without calculating line ranges; navigate `[[wikilinks]]` by short stem names automatically.
- 🏷️ **Aliases Retrieval & Exact Terms Hard Inclusion (0.8.0)**: Native frontmatter `aliases` search; guaranteed recall for proper nouns via `exact_terms` with multi-route fallback.
- 🛡️ **Search Output Budget & Local Diagnostic Log (0.8.0)**: Hard byte budget limit via `budget_bytes` prevents context overflow; privacy-safe local jsonl diagnostic logging.
- 📚 **Vault Alias & Multi-Vault Scoped Search (0.7.2)**: Query vaults by registered friendly names (e.g. `vault_path="MyNotes"`) without writing long paths. Target multiple vaults at once via `vault_paths`.
- 🔍 **Lightweight Preview & Two-Stage Reading (0.7.2)**: Use `preview=true` to retrieve compact highlighted snippets and line numbers, then pinpoint details with `kb_read`.
- 📄 **Native Multi-Format Support (.md / .txt / .markdown)**: Plain text `.txt` files (novels/docs) and `.markdown` files are indexed alongside `.md` with built-in chapter heading recognition.
- 🔍 **Agent Trust Anchor, No Pre-flight Checks (0.7.1)**: One command (`python -m mortis_rag_mcp --doctor`) writes a local receipt (`STATUS.md`). Agents seeing ✅ skip every repetitive environment / API pre-flight check.
- 🎯 **Intelligent Vault Routing (0.7.0)**: Add a natural-language description to each vault (`kb_describe`) and tune weights (`kb_set_weight`); AI agents pick the most relevant knowledge bases automatically.
- 🔒 **Private Solo Vaults (solo)**: Register isolated vaults (`kb_init_solo`) excluded from global fan-out search and only queried when explicitly targeted.
- ⚡ **Hybrid Search & Millisecond Incremental Sync**: Fuses full-text keyword retrieval (BM25/FTS) with semantic vector recall and reranking; native file watching keeps notes queryable with read priority.
- 📦 **Zero Heavy Runtime Dependencies**: Core features implemented purely with the standard library (`dependencies = []`). Optional extras (`pymupdf`, `sqlite-vec`) plug in on demand.

---

## 🛠️ Complete MCP Tools (17 Tools)

Mortis'RAG MCP provides 17 standardized MCP tools covering the entire lifecycle from vault registration and hybrid retrieval to multimodal media inspection and document maintenance:

### 1. Vault Management & Multi-Vault Routing
| Tool | Description |
|---|---|
| `kb_init` | Register and attach a new knowledge base directory with a friendly name |
| `kb_init_solo` | Register or convert a vault into an isolated private solo vault |
| `kb_list` | List all registered knowledge bases, physical paths, and current status |
| `kb_describe` | Set a natural language description to guide intelligent agent routing |
| `kb_set_weight` | Configure scoring weight multiplier for a vault in cross-vault searches |
| `kb_remove` | Unregister a knowledge base (safe operation, never deletes local notes) |

### 2. Hybrid Retrieval & Precise Reading
| Tool | Description |
|---|---|
| `kb_search` | Hybrid vector & keyword search (supports multi-vault scoping, path filters, pagination, `preview`, `compact`, and `exact_terms`) |
| `kb_read` | Read raw notes (supports line ranges, `chunk_id` in-place expansion, `[[wikilink]]` stems, or `heading` sections; **since 0.10.0** it attaches link / similar-content clues by default, `include_nav=false` turns them off) |
| `kb_read_media` | **(New in 0.9.0)** Read embedded images and media by `revision_id` and `occurrence_id` with strict `budget_bytes` control |

### 3. Document Ingestion & Parsing
| Tool | Description |
|---|---|
| `kb_ingest` | Manage and parse external PDF / Office documents (`submit`, `status`, `pending`, and checkpoint-aware `retry`) |

### 4. Health, Maintenance & Migration
| Tool | Description |
|---|---|
| `kb_stats` | Inspect vault stats, file counts, chunk counts, model profiles, and acceleration status |
| `kb_list_files` | Browse indexed files with pagination and directory prefix filtering |
| `kb_exempt` | Manage ignore rules and per-file exemptions with instant effect |
| `kb_rebuild` | Force a clean rebuild of keyword and vector indexes for a vault; requires `confirm_cost=true` when text or native media points at a paid endpoint (otherwise returns a preview with zero requests) |
| `kb_request_control` | **(New in 0.9.2)** Local ledger for external paid requests: inspect unknown-result holds, paused routes, and legacy dispositions, then act explicitly (`retry`, `abandon`, `release`, `pause_route`, `resume_route`, `resolve_legacy`, `audit_complete`, `prune_audit`); defaults to `dry_run=true` |
| `kb_export` | Export vault metadata, weights, and configuration backup snapshots |
| `kb_import` | Restore metadata and report decoupled index build status (`index_state`) |

---

## 🚀 5-Minute Quick Start

### 1. Installation

Requires Python 3.10+:

```powershell
git clone https://github.com/moton16/Mortis-RAG-MCP.git
cd Mortis-RAG-MCP
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

> **Optional Extras**:
> - Local Office/PDF parsing: `pip install -e ".[docs]"`
> - Disk vector database acceleration: `pip install -e ".[vec]"`

### 2. Configuration

Copy configuration from template:

```powershell
Copy-Item .\config\app.toml.example .\config\app.toml
```

#### (1) Base Setup: Embedding API Key
Recommended free tier: SiliconFlow `BAAI/bge-m3`:
- **Option 1 (Recommended)**: Set environment variable `MORTIS_RAG_API_KEY=your_key` (also backwards-compatible with `VAULT_MCP_API_KEY`).
- **Option 2**: Configure your provider and key in `config/app.toml`.

#### (2) Optional Setup: MinerU Integration (PDF / Office Document Parsing)
To parse PDFs, Word docs, PPTs, or Excel spreadsheets:
1. In `config/app.toml`, set `enabled = true` under `[ingest]`.
2. Configure MinerU Token:
   - **High Precision (Recommended)**: Get a free API Token at [mineru.net](https://mineru.net) (1000 free pages/day with image extraction), and set `MINERU_API_TOKEN=your_token`.
   - **Free Agent Channel**: Leave `api_key` empty for quick evaluation (<20 pages; text-only extraction without images).

### 3. Connect to AI Clients

Runs via standard stdio mode:

#### WorkBuddy / Custom JSON Connector
```json
{
  "mortis-rag-mcp": {
    "command": "python",
    "args": ["-m", "mortis_rag_mcp", "--serve-mcp-stdio", "--app-config", "C:\\path\\to\\config\\app.toml"],
    "env": {
      "MORTIS_RAG_API_KEY": "your_api_key",
      "MINERU_API_TOKEN": "optional_mineru_token"
    }
  }
}
```

#### Codex / Trae / TOML Configuration
```toml
[mcp_servers.mortis_rag_mcp]
command = "mortis-rag-mcp"
args = ["--serve-mcp-stdio", "--app-config", "C:\\path\\to\\config\\app.toml"]
enabled = true
```

### 4. Initialize and Query

Once connected, ask your AI assistant:

> "Help me register my vault using `kb_init`: `D:\MyNotes`"

Indexes build automatically in the background. Then query naturally:
> "Search my notes for how the project architecture is designed"

---

## 📚 Documentation Navigation

- 📖 **User Quick Start & Upgrade Guide**: See [QUICKSTART_user.md](QUICKSTART_user.md).
- 📝 **Release Changelog**: See [CHANGELOG_user.md](CHANGELOG_user.md).
- 🤖 **AI Agent Skill**: See [skills/mortis-rag-mcp/SKILL.md](skills/mortis-rag-mcp/SKILL.md).
- 💻 **Developer Guide**: See [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) and [docs/Quick-start_developer.md](docs/Quick-start_developer.md).

---

## 📄 License

Licensed under the [Apache License 2.0](LICENSE) since v0.9.0 (v0.8.1 and earlier remain under MIT).

Optional dependencies (e.g. PyMuPDF) are installed by users and not covered under the Apache-2.0 license of this project; see [NOTICE](NOTICE).
