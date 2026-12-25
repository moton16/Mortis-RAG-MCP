# Mortis'RAG MCP 项目说明书

# 那么，从这里开始吧。如果有对应改动，请务必在这里指出并修改。

## 注意，外部的changelog.md是给用户看的版本更新日志，不需要讲怎么改，改了什么，只需要描述新增，减少了哪些功能，对于优化项，技术向的可一笔带过。

## 在这里，你才需要详细描述每次commit的代码逻辑、技术框架的更改，请标明提交commit人员的GitHub账户名，如果是agent执行的，请一并标出是什么agent处理的。如editor:moton16,codex.

> **版本**：对应 v0.10.0（2026-12-24）。v0.10.0 建立在 v0.9.2 + `[index] sync_enabled` 之上（取代 PR #19），新增 Stage 1–4：显式链接索引与跨篇语义近邻（`kb_read.nav_hints`）、查询期别名展开（`expanded_aliases`）、`_atlas/` 线索页护栏（`atlas_hints`）、通用 RFC 4918 WebDAV `.md/.markdown/.txt` 跨设备索引同步（`--sync`）。**Stage 5（PDF/Office 等 `doc_store` virtual 文本层跨设备同步）明确推迟**。详见「0.10.0 增量」与第四节新增模块。
>
> **前一版本**：对应 v0.9.2（2026-10-12，补丁）。v0.9.2 变更：付费/外部请求「每次调用恰好一个物理 POST、零自动重发、不跟随 3xx」；未知结果改为按组件占用 hold 受影响的后台批次（新增续算表与 `kb_request_control` 处置出口），不再按 profile 整体暂停；`kb_rebuild` 付费路径需 `confirm_cost`；`--doctor` 门禁与付费探活两处阻断项修复；文本 input 模态显式声明与 embedding 失败隔离（issue #17）；后续追加 `[index] sync_enabled=false` 只读模式、重排媒体策略与原子链接替换（#18）、CJK bigram 覆盖门槛/同 namespace 兄弟缓存复用/本机离线快速熔断（#21）、FTS WAL + 损坏自愈与单文件故障隔离（#22）及 #17 剩余 A1/A2/A4。
>
> **上一里程碑**：v0.9.1（2026-10-10）。零成本回环端点不受付费闸门管辖（补齐媒体 route）、`prepared` 意图落账补位与租约回收 + `kb_stats.paid_route_blocked`、检索可见性过滤与 `.vaultignore` 匹配器缓存、`kb_rebuild` 单轮全量 + FTS 单事务回填、读路径不再抢跑全量同步。
>
> **更早里程碑**：v0.9.0（2026-10-09）。文本模板与 estimated_tokens/legacy_chars 双模式、virtual 文档库（`doc_store`）成为默认解析事实落点、`kb_read_media` 与跨模态检索、请求意图记录与 `retry`/`index_state`；音频转录与 ffmpeg 转码链路物理移除（Breaking）。
>
> ⚠️ **数据目录与包名迁移说明（v0.7.1+）**：Python 包目录为 `mortis_rag_mcp`（历史包名 `vault_mcp` 保持只读兼容别名），数据根目录为 `~/.mortis_rag_mcp`（缓存 `~/.mortis_rag_mcp_cache`）与环境变量 `MORTIS_RAG_*`，保持对旧路径 `~/.vault_mcp*` 与 `VAULT_MCP_*` 的零破坏原子迁移与只读回退支持。
> **读者**：任何要查阅、二次开发或改进本项目的开发者。读完本文应能：理解项目全貌与每个模块的职责、独立搭建开发环境、按本文的 how-to 完成常见改动、知道改动会牵动哪些缓存/测试/文档。
> **相关文档**：用户向导见 [README.md](../README.md)（中文主页） / [README_EN.md](../README_EN.md)；快速开始见 [QUICKSTART_user.md](../QUICKSTART_user.md)；版本变更见 [CHANGELOG_user.md](../CHANGELOG_user.md)；AI 调用技巧见 [skills/mortis-rag-mcp/SKILL.md](../skills/mortis-rag-mcp/SKILL.md)。

---

## 0.9 候选增量：当前实现与验收边界（2026-10-08，editor: moton16, Codex）

本节覆盖下文旧版概览的差异，不将历史记录改成新版本通过。统一施工/状态入口仍是
`docs/v0.9.0/beta2/UNIFIED_EXECUTION_PLAN_2026-10-08.md`，版本目录按现行规则忽略。

1. 文本配置模板贯穿 provider、索引与查询；新库 estimated_tokens，已有缓存/字符设置兼容 legacy_chars，`.markdown` 原生收录。既有请求 journal 处理 unknown，不新增费用批准平台。
2. virtual 为文档事实默认落点。`DocumentStore` 的 generation/revision 与 control/job/checkpoint/blob/occurrence 分开；refresh 保留请求，read/export pin 固定版本；import 最终 gate 重核及发布同一 OS mutation lock，沿用原补偿机制。
3. worker retry 唤醒线程；cancelled 失去 GC 保护的段在 retry 同事务清除，failed 的有效 checkpoint 保留，unknown 不自动回 queued。
4. sync 捕获固定 revision 的所有 occurrence（不以一页1000当全量）；proxy/native 均有源/渲染 SHA。native ID/key 含媒体 profile；重开时旧 pending 不覆盖新向量；不支持的模态/MIME保留 proxy 文本召回。磁盘派生 orphan 清理不涉及事实 blob GC。
5. 16 工具包括 `kb_read_media`，实际 request_id 纳入完整 JSON-RPC 预算。媒体内部可注入 transport fixture 已接通；E17 另以零 mock 真实载体跑通「文字查询召回库中图片」（真实 PNG → `HttpMediaTransport` → EG2 Tier2 → native chunk，图片查询自命中 cos>0.999）。普通工厂真实付费端点的通用装配、独立图片摄取与宿主显示仍有缺口，不写成完整生产能力。音频转录 / ffmpeg 解码链路已在 E17 物理清除（见统一入口 §16），音频只保留原生 embedding 与 occurrence 展示出口。
6. 可选 docs/media 正向格式已本地执行；vec 磁盘后端已在本地两套解释器（PATH python 与仓库 `.venv`）装上 `sqlite-vec` 0.1.9 并跑通 `vec0` KNN 与本地复刻的 CI `extras` lane（E17），远端 CI 仍未 push 故无链接。质量脚本区分 fixture_measured/incomplete，合成资源峰值不是 RSS；真实语料、付费端点、跨模态质量结论与宿主显示仍未验收。
7. 极端 legacy 超长多格表格仍有历史截失；保持其旧地址兼容，本次不隐式改变 golden。estimated 完整保留超限表格并不发 embedding。

## v0.9.0 配套 Skill 同步（2026-10-10，editor: moton16, Codex）

当前 `skills/mortis-rag-mcp/` 使用短入口 + 三份按需参考：`retrieval.md`（过滤、投影、
消歧及续页）、`media-and-ingest.md`（固定 revision 媒体读取与文档/独立图片摄取）、
`maintenance.md`（注册、豁免、迁移、配置及恢复）。安装须复制整个目录，详见用户快速开始 §5。

本节订正上述历史概览与旧 Skill 的遗漏，不改写历史验收记录：当前 `kb_ingest` 已支持
用户显式提交 PNG/JPEG/WebP 独立图片（virtual、可选 caption），不自动扫描图片、不做 OCR。
媒体内联字段是 `representation="inline"`，不是 `inline=true`；媒体预算作用于完整 JSON-RPC
返回（含 base64），不能照搬搜索预算。跨模态能力依显式 media/profile/space 配置判定，
不按模型品牌或同维向量推定。导入 `index_state/next_action`、unknown 请求台账、取消重试
checkpoint 边界、旧切块兼容与存档续页均保留在对应参考。宿主图片展示与具体外部端点质量
仍需单独验证，配套 Skill 更新本身不是这些验证。

## 0.10.0 增量：图谱导航、查询别名、`_atlas/` 护栏与 WebDAV 跨设备索引同步（2026-12-24）

特性版本，工具数不变（仍 17 个，仅 `kb_read` 新增可选参数 `include_nav`），`dependencies = []` 不变，`doc_store.SCHEMA_VERSION = 1` 不变，`REGISTRY_VERSION` 4 → **5**。`AppConfig` 尾部字段顺序固定为 `... request_control, navigation, sync, atlas`（只追加、不插入，不影响既有位置参数）。

1. **Stage 1 共享底座**：新增叶子模块 `_fs_utils.py`（仅依赖标准库，禁止反向 import `config/doc_store/indexer/server`）：`normalize_source_nfc`（POSIX `/` + Unicode NFC，拒绝空串/NUL/UNC/盘符/绝对路径/空段/`.`/`..`）、`is_cross_platform_reserved_segment`（`CON/PRN/AUX/NUL/COM1-9/LPT1-9`，与当前 OS 无关）、`exclusive_file_lock`（跨进程文件锁，超时抛 `FileLockTimeoutError`，创建失败 fail-closed 抛 `FileLockError`）。`doc_store.py` 改为复用该底座（减少重复实现，行为不变）。
2. **Stage 2 链接导航与语义近邻**：`_indexer/links.py` 维护每库派生链接索引 `LinksIndex`（sidecar SQLite，沿用 `fts.py` 模式：WAL + `synchronous=NORMAL` + `user_version=1`，损坏自愈并清 `-wal/-shm`），表 `links(src_source, src_line, raw_target, target_anchor, link_kind, resolved_target, context_snippet)`；纯派生、可完全从磁盘 `.md/.markdown` 重建，**不进 `doc_store`、不进 snapshot v2、不改 `Chunk.metadata` / `chunks.bin`**。`kb_read` 非空响应默认附带受 `nav_max_bytes` 预算保护的 `nav_hints`（出链/反链限额 + `semantic_neighbors` 跨篇/跨章向量近邻，只读、`semantic_min_score` 过滤），传 `include_nav=false` 或 `[navigation] enabled=false` 关闭；`kb_stats` 追加 `links_stats`（`broken_summary`，只统计可见来源）与 `links_error`。`_indexer/aliases.py`：`frontmatter aliases` + 可选 `[navigation].glossary_filename`（默认 `_glossary.md`）的纯内存惰性 `AliasResolver`，查询期展开（`alias_max_expansions` 封顶），豁免/`rag:false`/`.vaultignore` 笔记的别名不进入全局展开；展开结果经 `search_dispatch._search_single_vault` 以顶层 `expanded_aliases` 返回，紧凑预算裁剪时先裁 `atlas_hints` 再裁 `expanded_aliases`，绝不牺牲一手 `chunks`。
3. **Stage 4 `_atlas/` 护栏**：`_indexer/atlas.py`（纯标准库）：`is_atlas_source`（POSIX+NFC 目录前缀匹配）、`inspect_atlas_provenance`（frontmatter `sources` / `updated_at` 过期检查，对豁免/忽略/隐藏来源严格脱敏、绝不泄露路径）、`partition_atlas_chunks`（把 `_atlas/` chunk 从主结果分流为紧凑 `atlas_hints`，保护默认 rerank（含负 logit）与 `compact=True` 4-key 合同）。`AtlasConfig(enabled, prefixes=("_atlas/",), max_hints=3)` 经 `search.py` / `fanout.py` / `server.py` 接线：显式 `path_prefix="_atlas/"` 时正常返回在 `chunks` 中；`kb_read` 读取 `_atlas/` 时带 `layer="atlas"`、`source_notice`（二手整理线索提示）与可能的 `stale_warnings`。跨库 fan-out 在 `_server/fanout.py` 合并 `atlas_hints` 并保持 `expanded_aliases` 去重。
4. **Stage 3 通用 WebDAV 跨设备索引同步**（仅 `.md/.markdown/.txt` 的 chunks 与 float16 向量）：
   * `webdav.py`：纯标准库 RFC 4918 客户端（Nextcloud / Synology / Alist / 坚果云 / `mod_dav` / Caddy 等，不写死厂商）：复用 `providers._NO_REDIRECT_OPENER`（不跟随 3xx，避免 `Authorization` Basic 泄漏）；默认强制 `https://`（`allow_insecure_http=true` 才放行）并拒绝 URL 内嵌 `user:pass@`；`Retry-After`（秒或 HTTP-date）+ 指数退避 + 抖动，且严格受 `idempotent=True` 约束（可变 `PUT head.json` 绝不盲重试）；机会性 `ETag` / `If-Match`（保留 weak ETag），412 映射 `WebDavPreconditionFailed`；流式上传/下载带硬字节上限与 SHA-256，原子 tmp 替换。
   * `_indexer/sync_codec.py`（纯标准库）：显式 magic + 版本字节的二进制格式 `VMSCB` v1（zlib 基线 chunks，不含向量，有界解压）、`VMSCF` v1（原始 IEEE 754 `float16` 向量，**不** zlib，严格有限性/溢出/零范数校验，可选 `.partNNN` 定长分片）、`VMSCD` v1（zlib 追加式 delta：chunks + float16 向量 + 删除 + 来源签名）；`HeadManifest`（`head.json`，上限 1 MiB，`SYNC_FORMAT = "mortis-rag-webdav-sync"` / `SYNC_FORMAT_VERSION = 1`）带严格 schema 与工件路径校验；跨 OS 安全 `source` 校验（保留名、非法字符、casefold 冲突）。
   * `_indexer/remote_sync.py`：`Base + Append-only Delta` 编排器（`status` / `push` / `pull` / `compact`）。远端布局 `<base_dir>/<remote_id>/head.json` + `epochs/<epoch_id>/{base_chunks.bin, base_vectors.f16[.partNNN], deltas/delta_<seq>_*.bin}`。锁序：`exclusive_file_lock(sync.lock)` → `owner._sync_lock` → `owner._cache_lock`；所有网络下载与 codec 校验都在 `owner._sync_lock` **之外**（Phase A 无锁下载 → Phase B 原子换代），并发 `kb_search` 不会被网络拖住。`publisher` 线性 fast-forward push：`REMOTE_DIVERGED`（远端 epoch/seq 领先→先 pull）、`WRITER_LEASE_ACTIVE`（他机软租约 `_WRITER_LEASE_SECONDS = 900`，需 `--takeover`）、`CONFIG_DRIFT`（指纹不一致→需 `compact --apply` 开新 epoch）；`consumer` 的 `local_dirty_sources` 受保护，远端旧文不覆盖本地未同步编辑；旧 epoch 有 `_EPOCH_GRACE_SECONDS = 7 天` 宽限。virtual `doc_store` chunk 被干净跳过并计入 `skipped_virtual_sources_count`；与 `kb_import` / `snapshot.py` 物理隔离（私有 WebDAV consumer 信任自己服务器上的文本）。
   * `embedding_capabilities.portable_vector_spec` / **`portable_vector_fingerprint(profile)`**：跨设备向量空间身份（`model`/`model_revision`/`effective_dim`/`request_dim`/`dimensions_protocol`/`query_template`/`document_template`/`preprocess_version`/`normalization`/`modalities`/`alignment_space_id` 的规范 JSON 的 SHA-256），**明确排除** `endpoint` / `endpoint_revision` / `evidence_reference` / 凭据 / 适配器主机细节，使强机（本地 GPU）与弱机（云 API）用同模型/合约时共享一个身份；另与 `chunks_fingerprint`（`_chunks_meta()` 去掉 `key`）共同构成 `CONFIG_DRIFT` 判据。
   * `registry.py`：`REGISTRY_VERSION = 5`，`VaultEntry.remote_id`（可选，老 toml 无该键→`""`，脏值安全回退），`validate_remote_id` 白名单 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` 且拒绝 `..`/尾部 `.`/跨平台保留名，`VaultRegistry.set_remote_id`。
   * `server.py`：`--sync {bind,unbind,status,pull,push,compact}`、`--remote-id`、`--takeover`（仅 push/compact），`--apply` 现仅允许配 `--migrate-ingest` / `--request-control` / `--sync compact`；`--sync` 与其它管理 action 互斥；`--sync status` 可不带 `--vault`（列出全部已绑定库）。`kb_stats["sync"]` = `remote_sync.read_sync_summary`（**只读、零网络 IO**，异常回退 `{enabled:false, bound:false}`）。`_startup_index_all`：`sync.enabled and role==consumer and auto_pull_on_start` 且库已绑定时，**在启动 watcher / 本地对账之前** `pull`（失败静默继续本地同步）；consumer 启用同步时不挂 `_ingest_hook`（不自动摄取）。
   * `doctor.check_sync`：只读、不联网、不回显凭据，检查 `cache.placement=vault` 冲突（error）、明文 `http://` 且未 `allow_insecure_http`（error）、`password_plaintext_warning`（warning）与已绑定库 `sync_state` 中的 `config_drift`（warning）；`render_md` 新增「WebDAV 跨设备同步」段。
   * `SyncConfig` 全部键、范围与默认见第七节 `[sync]`。`password_plaintext_warning` 由 `load_config` 在「字面非空密码且不含 `${`」时置位，且 `password` 字段 `repr=False`。
5. **推迟项（Stage 5）**：PDF/Office 等 `doc_store` virtual 文本层的跨设备同步**本版本不做**（virtual 来源在 push 侧计入 `skipped_virtual_sources_count`，pull 侧保留本地 virtual chunk）；该项需单独设计 revision/epoch 语义，不得与现有同步管线混改。
6. **缓存拓扑新增**（详见第八节）：`<cache>/<namespace>/links/vault_<key>.links.sqlite`（链接索引）与 `<cache>/<namespace>/sync/`（`vault_<key>.sync.json` 状态、`vault_<key>.sync_baseline.json` 基线、跨进程 `sync.lock`）。`placement="vault"` 下同样位于 `<vault>/.mcp_cache/<namespace>/...`，但与同步冲突（`--doctor` 报 error）。`[index] sync_enabled=false` 时链接索引不会在没有既有 sidecar 时从磁盘 backfill。以上派生层、同步状态、`NavigationConfig` / `SyncConfig` / `AtlasConfig` **绝不进入** chunk id / 缓存 meta / embedding 指纹，改这些键不触发重嵌。

**验证基线**：全量 `1597 passed, 14 skipped, 3 deselected`（较 v0.9.2 基线 `1467 passed` 净增 130 条，分布在 `test_shared_foundation.py` / `test_links_navigation.py` / `test_semantic_neighbors.py` / `test_query_alias_expansion.py` / `test_webdav_client.py` / `test_sync_codec.py` / `test_portable_fingerprint_and_registry.py` / `test_remote_sync_e2e.py` / `test_atlas_unit.py` / `test_atlas_guardrails.py`）。

## 0.9.2 增量：付费请求审计与计费安全（2026-10-12）

补丁版本，新增 1 个工具（`kb_request_control`，共 17 个）与 1 个配置键
（`[embedding].input_modality_declaration`）；`doc_store` 新增续算表，数据布局向后兼容
（旧控制库惰性补齐，只读路径不落 DDL）。

1. **一次调用 = 一个物理 POST**：`_JsonHttpProvider` 去掉重试/退避循环，429 / 5xx / 网络 / URLError / 非法 JSON 一律分类上抛为结构化 `RequestOutcome`（`not_sent` / `rejected` / `http_error` / `transport_unknown` / `response_invalid`）。`max_retries` / `retry_backoff` 键仍被接受并校验范围，但**不再驱动发送**（去掉属破坏性配置变更）；`_retry_after_seconds` 只用于诊断展示。
2. **不跟随 3xx**：`providers` 自建不注册 `HTTPRedirectHandler` 的 opener，`ingest/mineru` 复用同一出口。避免三件事——`Authorization` 被转发到重定向目标、重定向目标的响应被当成本次结果、302 + 目标 DNS 失败把「已发出并可能计费」误判成 `not_sent` 从而放行重发。
3. **未知结果改为按组件 hold**：新增 `embedding_batches` / `embedding_components` 续算表与组件级占用（CAS + 部分唯一索引），「结果未知」只约束受影响的后台输入，不再 `has_unresolved_paid_intents` 冻结整个 profile。`recover_interrupted_batches` 逐操作 CAS 并按返回值记账（不再谎报处置量，不再把已落成功结果的 `sending` 降级成 `held_unknown`）。
4. **`kb_request_control`（10 个 action）**：`list` / `retry` / `abandon` / `release` / `pause_route` / `resume_route` / `resolve_legacy` / `audit_complete` / `prune_audit`，默认 `dry_run=true`；CLI 侧 `--request-control` 同源。`resolve_embedding_work` 新增 `expected_state` 关闭 release 的 TOCTOU；`prune_audit` 不再删未登记 disposition 的旧行（返回体新增 `skipped_legacy_pending`）。
5. **付费面只读路径不落 DDL**：`_payment_schema_ready` 只读判据，`open(write=False)` 不做 `ALTER TABLE`；`_ensure_payment_schema` 仍在写路径惰性补齐。
6. **阻断项修复**：裸 `python -m mortis_rag_mcp --doctor` 不再被 `--vault` 门禁拦成 exit 2；`doctor` 付费探活的 guard 调用形态与 reranker 指纹口径修正；`kb_export.overwrite` 补进 inputSchema。
7. **文本模态声明与失败隔离（issue #17）**：`input_modality_declaration` 三态只在 `_embed_batch` 请求体边界序列化；文本 HTTP 失败读取有界响应体、`failed_files` 给 `HTTP <code> · <detail> · batch=<n> sha256:<16位>`；按 source 的进程内连续失败计数第 3 次起指数退避跳过（`_sync_progress.quarantined`）。后续补充 A1/A2/A4：`is_local_free` 每 32 文件或 30s 经 `checkpoint_embeddings` 周期落盘并在离线退出前 force flush；`watch_fallback_interval` 在同步持锁、端点离线或 `_fs_requested` 待办时跳过；`VirtualIngestWorker._is_retryable_job_error` 使用显式可重试白名单（含 `PermissionError`、网络异常、SQLite locked/busy、相关 errno/winerror），同时保留显式 `exc.retryable`（付费 `SUBMISSION_UNKNOWN` 仍不可重试）。
8. **只读索引模式 `[index] sync_enabled = false`**：`false` 时跳过启动预索引、`start_watching`、`request_refresh` 与 `kb_init`/`kb_init_solo`/`kb_rebuild` 的自动监听/同步，仅加载磁盘既有缓存供检索；冷库返回 `status="sync_disabled"` / `indexing="disabled (sync_enabled=false)"`（不再误报 `indexing`），`kb_stats["sync_enabled"]` 暴露当前值。
9. **重排媒体策略与原子链接（issue #18）**：`[reranker]` 新增 `modalities = ["text"]` 与 `media_policy = "proxy_text"`（`proxy_text` | `vector_only` | `caption` | `placeholder`）；采用槽位保留合并避免 RRF 分数与 rerank logit 混排；当前 HTTP 协议仅支持文本，声明 `"image"` 时退回 `vector_only` 并写入 `rerank_reason="multimodal_transport_unavailable"`。`DocumentStore.replace_source_media_chunk_links()` 在单事务内按 `(source, profile_key)` 原子替换链接；`_media_error` 拆分 `STALE` / `SOURCE_CHANGED` / `STORE_CONFLICT`（后者 `retryable=True`）；`fanout` 按 owner 批量提取 proxy 文本并通过 `_TrackingReranker` 仅对实际被 reranker 覆写分数的切片乘回权重，防止未重排切片重复乘权。
10. **检索、跨库复用与本机离线熔断（issue #21）**：Route C 对长中文非精确命中（CJK run 唯一 bigram 数 `M >= 3`）增加覆盖门槛 `>= ceil(M/2)`，不改变 `query_tokens`、`fts_query`、Route B/`media_native` 与 Route D。`cache.placement == "home"` 下新增同 namespace 兄弟缓存只读向量复用，严格核对 `embedding_key`、`model_hash`、`dim`、`space_fingerprint`（`media_native` 另核 `alignment_space_id`），不写供体、不退回弱 `content_hash`。`is_local_free` 端点不可达时触发本轮 fail-fast 熔断（跳过 `CancelledError` future，无 `pending` 时清除陈旧标记，绝不置 `_embedding_paused`、不对付费端点发 POST 探活），状态暴露在 `kb_stats["embedding_endpoint_offline"]`。
11. **FTS WAL 加固与单文件故障隔离（issue #22）**：`fts.py` 切至 `journal_mode=WAL` + `synchronous=NORMAL`、`user_version=2` 与带索引的 `chunks_fts_sources(source, rowid_ref)`，`clear()`/重建走 `DROP TABLE`，启动填充计数对齐 `sum(len(v) for v in _chunks.values())`，遇损坏或旧 schema 自动 `unlink_fts_sidecars` 清理 `-wal`/`-shm` 并重建，错误写入 `fts_error`（不往 stderr 刷屏）。`run_sync()` 区分完整性/撤销/虚拟文档校验失败与普通物理文件读取/解码/嵌入失败：单个 GBK `.md` 等普通文件失败不再把整代翻为 `stale` 并禁用全部向量；`_vector_route_allowed()` 对 `stale`/`failed` 仍保持严格阻断。
12. **安全与未改边界**：`.gitignore` 新增忽略 `config/*.bak*`。**本版未改**：多模态 HTTP rerank 线协议未接入、`_vector_route_allowed()` 对 `stale`/`failed` 仍严格阻断、#17 A3（`is_local_free`/媒体跨文件合批）与 `retry_job` 付费 unknown 出口不在范围内；`doc_store` 既有表结构与 `CHANGELOG_user.md` 既有版本条目保持不动。

## 0.9.1 增量：付费闸门与热路径（2026-10-10）

补丁版本，无工具 schema / 配置键 / 文档库 schema / 数据布局变更；改动集中在付费闸门与检索、重建热路径。

1. **零成本端点不受付费闸门管辖（issue #12/#13）**：`providers._is_loopback_endpoint` 加 transport 无凭据判定为 `is_local_free`。文本嵌入路径 v0.9.0 已有该判据；本版补齐两处——`media_providers.NativeMediaProvider.is_local_free`（媒体 route 不再落意图，也不受历史未决意图牵连）与 `sync_engine._paid_embedding_allowed` 的零成本早退。付费端点一侧的 fail-closed（控制面不可用 / revoked / 未决意图）一字未动。
2. **`prepared` 意图的补位与租约**：`PaidRequestJournal._mark` 对控制库可重试冲突补位一次（`_MARK_RETRY_DELAY`，只对 `retryable` 异常生效）；`INTENT_LEASE_SECONDS = 300` + `is_stale_prepared` 只放宽「零成本端点 + 超租约」的 `prepared`，付费端点的 `prepared` 与 `submission_unknown` 永不适用租约。
3. **堵点可观测**：`kb_stats.pending_paid_requests` 增 `age_seconds / stale / endpoint_is_loopback`，并新增 `paid_route_blocked` 指出每个 kind 真正被哪一条卡住（该 key 仅在确有 kind 被堵时出现）；CLI `--list-requests` 保持既有脱敏合同（不输出 endpoint / payload_hash）。
4. **检索与重建热路径**：可见性过滤复用 `documents` 映射与 `.vaultignore` 匹配器（`documents_epoch` 纪元 + 文件签名缓存；单次检索读库 3 → 1，`tests/test_issue15_perf.py` 断言 `== 1`，同步预热后实测 0）；`kb_rebuild` 冷/温均单轮全量（`start_watching(skip_initial_sync=True)`）；FTS 回填改单事务（`FtsIndex.upsert_sources`）；虚拟源物理校验接入 Fast-Stat 缓存；原生 watcher 在线时读路径不自排全量 sync，轮询/降级面按既有 `watch_fallback_interval` 限流。**墙钟数字（36.1 → 20.3 ms）只来自 `.runtime/issue15/` 探针，无测试断言**——`tests/` 只钉与硬件无关的调用次数，任何墙钟/倍率口径都不写成跨环境保证。
5. **本版未改**：`.gitignore` / `docs/` 忽略与白名单口径、工具清单、配置键、`doc_store` schema、`CHANGELOG_user.md` 的既有版本条目。

## 目录

1. [项目定位](#一项目定位)
2. [技术栈](#二技术栈)
3. [总体架构](#三总体架构)
4. [模块详解](#四模块详解)
5. [核心流程](#五核心流程)
6. [MCP 工具 API 参考](#六mcp-工具-api-参考)
7. [配置参考](#七配置参考)
8. [磁盘数据布局](#八磁盘数据布局)
9. [并发与线程模型](#九并发与线程模型)
10. [安全模型与信任边界](#十安全模型与信任边界)
11. [测试体系](#十一测试体系)
12. [开发指南（how-to）](#十二开发指南how-to)
13. [已知限制与改进方向](#十三已知限制与改进方向)
14. [附录](#十四附录)
15. [版本变更详录](#十五版本变更详录)

---

## 一、项目定位

**Mortis'RAG MCP**（Python 包名 `mortis_rag_mcp`，历史包名 `vault_mcp` 保持向后兼容别名）是一个**面向 Obsidian 风格 Markdown 知识库与纯文本 TXT 的本地 RAG 检索服务**，以 **MCP（Model Context Protocol）over stdio** 的形式供 AI Agent（WorkBuddy / Codex / Claude Code / Trae 等）调用。对于 PDF/Office 文档，支持经由可选摄取层（MinerU v4 / Agent 免登 / 本地 PyMuPDF 兜底）解析后纳入检索：v0.9.0 起解析事实默认落在缓存根下的文档库（`cache.dir/<namespace>/doc_store/`），由 `kb_read`/`kb_search` 按 revision 读回，不在知识库内生成镜像；只有显式 `[ingest] storage = "legacy"` 才在库内写 `.mortis-parsed/` 物理镜像。

它解决的核心问题：让 AI 助手能对本地任意一个 Markdown/TXT 笔记夹做「语义 + 关键词」混合检索，拿到结构化的原文切片（chunk）并按需读原文——而不把笔记内容上传给任何第三方（embedding 可选外部 API，检索编排全部本地完成）。

关键特性一览：

|能力|说明|
|-|-|
|零硬编码路径|任意文件夹经 `kb_init` 注册为知识库，注册表持久化在 `~/.mortis_rag_mcp/vaults.toml`|
|零运行时依赖|`dependencies = []`，纯 Python 标准库；numpy / sqlite-vec 为可选加速项|
|三路混合检索|FTS5 BM25（trigram，中文可用）+ 向量余弦 + bigram 词法，RRF 融合（k=60）|
|增量索引|文件 sha256 签名比对，只重切块/重嵌入变更文件；watcher 自动监听变更|
|读优先与后台刷新|检索与读取优先返回当前可用索引切片，刷新在后台异步调度，前台零等锁阻塞|
|分层磁盘缓存|文本层（chunks）与向量层独立失效：换 embedding 模型只重算向量，不重切块|
|多库 fan-out|不传 `vault_path` 时跨全部注册库检索：query 只 embed 一次、合并统一 rerank|
|紧凑投影与完整预算|支持 opt-in `compact` 极简四键投影；严格保持整条 chunk 预算，分组游标独立续页|
|物理行号与源码章节|物理源文件实时扫描行号范围，越界精准诊断；按 headings 源码层级准确定位完整章节|
|检索过滤/分页/去重|`path_prefix` / `tags` / `mtime` 区间 / `offset`+`limit` / 内容哈希去重|
|隐私豁免|`.vaultignore` 通配符、frontmatter `rag: false`、`<!-- rag-ignore -->` 块注释|
|换机迁移|`kb_export` / `kb_import` 把索引快照打包成 zip，导入后 0 次 embedding 调用|
|Windows 原生监听|ctypes 直调 `ReadDirectoryChangesW`（overlapped I/O），失败自动退回轮询|

**明确不做的事**：不做 LLM 生成式问答（`kb_read` 只返回原文）；非 Markdown/TXT 格式需先由摄取层转换为 Markdown（不直接索引原始二进制 PDF/Word）；不提供网络服务（仅 stdio）；跨进程注册表排他锁已支持（但避免多进程并发操作同一摄取队列）。

---

## 二、技术栈

### 2.1 语言与构建

|项|值|出处|
|-|-|-|
|语言|Python `>= 3.10`|`pyproject.toml`|
|构建后端|`setuptools >= 77`（PEP 517 / PEP 639，仅构建期需要，运行时为零依赖）|`pyproject.toml`|
|包管理|pip + venv（推荐 editable 安装 `pip install -e .`）|README|
|控制台入口|`mortis-rag-mcp` 与 `vault-mcp`（兼容别名）→ `mortis_rag_mcp.__main__:main`|`pyproject.toml`|
|测试框架|pytest|`pyproject.toml`|

### 2.2 运行时依赖：零第三方

核心设计原则是**纯标准库**。实际用到的标准库模块及其用途：

|标准库|用途|主要位置|
|-|-|-|
|`json` / `struct` / `zlib` / `array`|二进制缓存编解码（float32 向量 + zlib 压缩）|`indexer.py` 的 `_CacheCodec` / `_VectorsCodec`|
|`hashlib`|文件签名（sha256）、chunk id（sha1）、缓存 key、content_hash、静态 embedding|全局|
|`sqlite3`|FTS5 全文索引（每库一个 sqlite 文件）；可选的 sqlite-vec 向量库|`fts.py`、`vector.py`|
|`re`|标题解析、frontmatter、分词、图片注入|`indexer.py`|
|`threading` / `concurrent.futures`|watcher 线程、防抖调度线程、并发 embedding|`indexer.py`、`server.py`|
|`urllib.request`|外部 embedding / reranker / 媒体的 HTTP 调用（每次调用恰好一个物理 POST，零自动重发，且不跟随 3xx）|`providers.py`|
|`ctypes`|Windows `ReadDirectoryChangesW` 原生目录监听|`fsnotify.py`|
|`tomllib`（3.11+）|TOML 配置解析；3.10 无 tomllib 时用内置 fallback 迷你解析器|`config.py`|
|`zipfile`|索引快照导入导出|`indexer.py`|
|` pathlib` / `os` / `fnmatch` / `math` / `random` / `time` / `atexit` / `argparse`|常规支撑|各处|

### 2.3 可选依赖

|依赖|安装|作用|缺失时行为|
|-|-|-|-|
|`numpy`|`pip install numpy`（等价 `pip install "mortis-rag-mcp[accel]"`）|`_semantic_rank` 批量矩阵余弦（约一个数量级加速）|回退逐条标量 `_cosine`|
|`sqlite-vec >= 0.1.9`|`pip install "mortis-rag-mcp[vec]"`|`[vector] backend = "sqlite_vec"` 磁盘向量库（向量不驻留 RAM，13k×1024 维约省 55MB）|自动回退 memory 后端|

> 注意：两者都是 `pyproject.toml` 声明的 extra（`accel` / `vec`）；同为"装了更好、没装也对"的软依赖——numpy 在 `_semantic_rank` 里 try-import（缺失回退逐条标量 `_cosine`），sqlite-vec 未安装/未启用时回退 memory 后端。面向使用者的安装建议见 `QUICKSTART_user.md` §1。

### 2.4 外部服务（全部可选）

|服务|协议|用途|
|-|-|-|
|任意 OpenAI 兼容 embedding API（如硅基流动 `BAAI/bge-m3`、`Qwen/Qwen3-Embedding-8B`）|`POST {endpoint}`，body `{"model","input"[,"dimensions"]}`|`[embedding] mode = "external"` 时向量化|
|任意 OpenAI 兼容 rerank API（如硅基流动 `BAAI/bge-reranker-v2-m3`）|`POST {endpoint}`，body `{"model","query","documents"}`|`[reranker] enabled = true` 时精排|

`mode = "static"`（默认）时使用内置 `StaticEmbeddingProvider`：**sha256 哈希派生的确定性向量**，不联网、不调 LLM。它没有语义质量，存在的意义是让整条管线（切块/缓存/检索/测试）在无 API key 时也能端到端跑通。

### 2.5 协议

* **MCP over stdio**：newline-delimited JSON-RPC 2.0。实现 `initialize`（协议版本声明 `2025-06-18`）、`ping`、`tools/list`、`tools/call`；忽略 `notifications/initialized`、`notifications/cancelled`。
* Windows 下启动时强制把 stdin/stdout/stderr 重配为 UTF-8（`serve_stdio`），否则中文 query 会因 GBK 默认编码乱码。

---

## 三、总体架构

### 3.1 模块关系

```
                       MCP 客户端 (AI Agent)
                              │ stdin/stdout, newline-delimited JSON-RPC
                              ▼
┌──────────────────────────────────────────────────────────────────┐
│ server.py  VaultMcpServer / serve_stdio                          │
│  ├─ 协议层：initialize / ping / tools/list / tools/call          │
│  ├─ 17 个工具的分发 + 参数防御性解析 + fan-out 编排               │
│  └─ _indexers: {vault_path → MarkdownIndexer}（双检锁缓存）      │
└───────┬──────────────────────┬───────────────────────────────────┘
        │                      │
        ▼                      ▼
┌───────────────┐    ┌─────────────────────────────────────────────┐
│ registry.py   │    │ indexer.py  MarkdownIndexer（每库一个实例）  │
│ VaultRegistry │    │  ├─ 扫描/切块/frontmatter/豁免              │
│ ~/.vault_mcp/ │    │  ├─ sync()：签名比对→增量索引→补向量        │
│ vaults.toml   │    │  ├─ search()：三路 RRF→过滤→去重→rerank     │
└───────────────┘    │  ├─ 快照导出/导入、缓存生命周期              │
                     │  └─ watcher（原生事件 或 0.25s 轮询）        │
                     └───┬──────────┬──────────────┬───────────────┘
                         ▼          ▼              ▼
                  ┌────────────┐ ┌─────────┐ ┌──────────────┐
                  │ config.py  │ │providers│ │ vector.py    │
                  │ AppConfig  │ │.py      │ │ memory /     │
                  │ TOML 加载  │ │embedding│ │ sqlite_vec   │
                  └────────────┘ │reranker │ └──────────────┘
                                 └────┬────┘
                                      │ urllib (可选外部 API)
                                 ┌────▼────┐
                                 │ fsnotify│ ← indexer 的 watcher 用
                                 │.py Win32│    fts.py ← sync/search 用
                                 └─────────┘
```

分层逻辑一句话：**server 管协议与编排，registry 管"有哪些库"，indexer 管一个库的一切，providers/vector/fts/fsnotify 是 indexer 的四个可替换部件**。

### 3.2 一次请求的生命周期（以 `kb_search` 为例）

```
客户端 → {"method":"tools/call","params":{"name":"kb_search","arguments":{...}}}
  → server.handle()          # JSON-RPC 分发
    → server.call_tool()     # 参数防御解析（top_k 夹取、compact、budget_bytes、group_offsets 校验）
      → _indexer_for()       # 解析 vault_path → 注册表校验 → 取/建 MarkdownIndexer
        → 检查冷库状态（cold 且无可用缓存直接返回 status="indexing"/retry_after=3）
        → request_refresh()  # 读优先：异步通知后台刷新，短锁置 dirty 即刻返回，前台零等锁阻塞
        → indexer.search()   # 基于当前可用索引即时检索：词法 + 向量 + RRF 融合 + 过滤 + 去重 + rerank
        → compact / budget   # 极简四键投影与整条 chunk 预算包装（分组跨库生成 group_next_offsets）
  → _text_content()          # 结果包成 {"content":[{"type":"text","text":json}]}
← {"jsonrpc":"2.0","id":...,"result":{...}}
```

工具执行失败（`ValueError`/`TypeError`/`OSError`）按 MCP 规范返回 `CallToolResult{isError:true}`，模型可以看到错误内容并自我纠正（比如先 `kb_init` 再重试）；只有意外异常才降级为协议级错误 `-32000`。

### 3.3 数据流（索引视角）

```
Markdown 文件（磁盘，唯一权威数据源）
   │ scandir 剪枝扫描 + sha256 签名
   ▼
Chunk（内存 dict: {source: [Chunk, ...]}）         ←—— 文本层缓存 chunks.bin
   │ content_hash 去重 → 缺向量的 chunk
   ▼
embedding（static 哈希 / 外部 API，按文件并发）     ←—— 向量层缓存 vec.bin / vec.sqlite
   │
   ├→ FTS5 索引（fts.sqlite，派生可重建）           ←—— BM25 检索路
   └→ failed_files 名单（failed.json，纯可观测性）
```

文件在磁盘上的权威数据永远是 vault 里的 `.md`；内存 chunk、三层缓存（chunks/vectors/fts）全部是可重建的派生数据，任何一层损坏都只会导致对应层重建，不影响其他层。

---

## 四、模块详解

以下按依赖顺序（自底向上）讲解。行数以 v0.5.0 为准。

### 4.1 `config.py`（约 956 行）—— 配置加载与校验

**职责**：把 TOML 配置文件解析成强类型的 dataclass，负责环境变量插值、默认值、类型/范围校验。

**核心类型**（全部 `@dataclass(slots=True)`）：

* `EmbeddingConfig`：`mode`（`static`|`external`）、`endpoint`、`model`、`api_key`、`timeout=30`、`dimension=384`、`send_dimensions=True`（MRL 模型如 Qwen3 传 `dimensions` 字段；bge-m3 这类定长模型必须 `false` 否则 400）、`max_retries=3`、`batch_size=32`、`retry_backoff=1.0`
* `RerankerConfig`：`enabled=False`、endpoint/model/api_key/timeout、`max_retries=1`（rerank 走搜索的同步交互路径，重试必须比 embedding 保守）
* `VectorConfig`：`backend`（`memory`|`sqlite_vec`）
* `CacheConfig`：`dir`（默认 `~/.vault_mcp_cache`）、`enabled`、`embedding_max_workers=6`、`placement`（`home`|`vault`）、`subdir=".mcp_cache"`、`namespace="default"`、`id`、`max_age_days=0`
* `AppConfig`：聚合以上 + 索引参数（`chunk_size=1200`、`chunk_overlap=0`、`use_hybrid=True`、`inject_image_captions=False`、`rrf_per_route=40`、`rerank_cap=60`、`max_top_k=200`、`debounce_seconds=0.5`、`watch_method="auto"`、`watch_fallback_interval=30.0`、排除规则三件套、`ignore_file=".vaultignore"`）

**关键机制**：

1. **配置解析链**（`resolve_config_path`）：`--app-config` 参数 > `VAULT_MCP_CONFIG` 环境变量 > `~/.vault_mcp/config.toml` > 内置默认值。源码树里没有任何个人路径。
2. **`${ENV}` 插值**（`_env`）：任何字符串值里的 `${VAR}` 都会替换为环境变量；api_key 为空时再回退读 `VAULT_MCP_API_KEY`。
3. **兼容扁平与分组键**（`load_config`）：`embedding.timeout` 和顶层 `timeout` 都认（分组优先），兼容 0.1 时代的扁平配置。
4. **可读报错**（`_numeric`）：类型/范围错误抛人类可读的 `ValueError`（如 `config key 'max_retries' must be an integer, got '3 次'`），显式挡掉 `bool`（`int(True)==1` 陷阱）和 NaN/Inf。
5. **3.10 fallback TOML 解析器**（`_fallback_toml`）：没有 `tomli` 时用一个小型子集解析器（支持节、数组、字面量），保证 3.10 零依赖可用。
6. **默认排除**：`DEFAULT_EXCLUDE_PATTERNS`（`.obsidian`、`.trash`、`.git`、`node_modules`、Syncthing 元数据等）、`DEFAULT_EXCLUDE_TAGS`（`no-rag/private/draft/私密/豁免`）、`DEFAULT_EXCLUDE_FRONTMATTER_KEYS`（`rag_exclude/rag_ignore/no_rag`）。

**改动须知**：给任何 dataclass 加字段必须同步三处——字段默认值、`__post_init__` 校验、`load_config()` 的读取；影响 chunk 内容的键还要参与 `_chunks_meta()` 缓存失效判据（见 4.5）。

### 4.2 `registry.py`（约 384 行）—— 用户级知识库注册表

**职责**：管理"哪些文件夹是知识库"。持久化为 `~/.vault_mcp/vaults.toml`（`REGISTRY_VERSION = 5`：v4 加 `description`，v5 加可选 `remote_id`）。

* `VaultEntry`：`path`（注册时解析出的绝对路径）、`name`（显示名）、`registered_at`、`weight`（0.5.0 新增，跨库检索分数放大系数，`(0, 100]`，默认 1.0）、`solo`（0.6.0 新增，独立库标志：True 时该库不参与跨库 fan-out，仅显式指定 vault_path 时被检索；默认 False）。
* `set_solo(path, solo)`：0.6.0 新增，切换单库 solo 标志（照 `set_weight` 模式：load→改→save，未注册抛 ValueError）。`kb_init_solo` 的"已注册库原地转 solo"就是它。
* `normalize_vault_key`：`normcase(realpath(path))`——Windows 大小写不敏感 + 解析符号链接，同一目录多种写法只算一个库。
* **原子写**（`save`）：先写 `.tmp` 再 `replace`，进程被杀不会留下半截注册表；字符串一律 `json.dumps` 序列化成 TOML basic string（LLM 传入的 name 含引号/换行/反斜杠都不会弄坏文件——此前裸拼 f-string 曾导致整个注册表不可解析然后被静默清空）。
* **损坏容错**（`load`）：文件缺失/损坏 → 空列表；单条记录字段坏 → 跳过该条。
* **只读降级**：注册表不可写（只读 home）时 `add(persist=False)` 走会话内 `_memory_entries`，服务在进程生命周期内照常工作。
* `VAULT_MCP_REGISTRY` 环境变量可重定向注册表路径（测试隔离全靠它）。
* 并发：进程内 `threading.RLock` 保护读改写序列；**没有跨进程文件锁**（见第十三节）。

### 4.3 `providers.py`（约 426 行）—— embedding / reranker / media 提供方

**职责**：把"向量化"和"重排"抽象成两个 Protocol，提供静态哈希实现与外部 HTTP 实现。

* `StaticEmbeddingProvider`：对文本取 sha256，按 digest 字节循环填满 `dimension` 维再归一化。确定性、零成本，仅用于测试/离线。
* `_JsonHttpProvider`（基类）：`urllib` POST JSON，**恰好一个物理 POST、零自动重发**（v0.9.2 起）：

  * 429 / 5xx / 网络错误 / URLError / 非法 JSON 一律**分类上抛**，不重试、不自动退避：把「结果未知」当成可重试失败会导致重复计费。
  * **不跟随 3xx**：付费请求非幂等。跟随重定向会让「第一跳已收到并可能计费」的请求被归因到另一个主机、把 `Authorization` 转发给重定向目标，并让 302 + 目标 DNS 失败被误判成「未发出」。3xx 一律以 `HTTPError` 上抛 → `http_error` + `remote_effect_unknown=True`。
  * `Retry-After` 仍会被解析（`_retry_after_seconds`），但只用于诊断展示，不驱动任何重发。
  * 结果是结构化 `RequestOutcome`：`not_sent`（本地校验失败，或连接在提交前就失败）/ `rejected`（HTTP 4xx，远端未处理）/ `http_error` / `transport_unknown` / `response_invalid`（已收到 2xx 但产物不可用）。前两类会释放输入身份占用，后三类在后台**必须 hold**。
  * 产物合同由调用方校验，终态记账也由调用方补落（`defer_success=True` → `_finalize_receipt`）：2xx 只证明传输成功，形状非法的响应**不得**在记账里出现 `success`。
* `ExternalEmbeddingProvider`：

  * 按 `batch_size` 把长文件的 chunk 列表切片成多个请求（旧行为是整文件一个请求，容易被限流/超长）。
  * 响应校验三连：`data` 必须是 list、**返回条数必须等于输入条数**（少一条会让后续向量整体错位、静默污染向量库）、按 `data[i].index` 重排（OpenAI 兼容接口不保证顺序）。
* `ExternalRerankerProvider`：`rerank()` 抛异常 / `rerank_or_none()` 吞异常返回 None（搜索路径用它，失败回退基础排序）。
* 工厂：`create_embedding_provider` / `create_reranker_provider`。

### 4.4 `vector.py`（约 398 行）—— 向量存储抽象

**职责**：定义 `VectorBackend` Protocol，提供 memory / sqlite_vec 两个后端，indexer 通过同一接口驱动，切换只是改配置。

* **Protocol 契约**：`name`、`on_disk`（True 表示向量不驻留 `Chunk.embedding`）、`query(vec, limit) → [(chunk_id, 余弦相似度)] 降序`、`upsert_vectors → 成功落盘的 id 集合（None = 后端不提供计数，调用方按乐观语义处理）`、`get_vectors`、`delete_vectors`、`purge`、`list_ids`。
* **`MemoryVectorBackend`**（默认）：不真正存向量——向量就在 `Chunk.embedding` 上，由 indexer 的 `.vec.bin` 缓存持久化；`query` 直接调 `indexer._semantic_rank`（numpy 批量余弦，回退标量）。
* **`SqliteVecBackend`**（可选，opt-in）：

  * 每库一个 `{cache_root}/{namespace}/vectors/vault_<key>.<model_hash>.<dim>.vec.sqlite`；`vec0` 虚表（`embedding float[dim] distance_metric=cosine`）+ `vec_ids` 映射表（整数 rowid ↔ sha1 chunk id）。
  * 连接 `check_same_thread=False`，所有操作经 `_serialized` 装饰器串行（RLock）——watcher/搜索/同步多线程共用连接，sqlite3 连接本身非线程安全。
  * `journal_mode=MEMORY + synchronous=OFF`：派生数据不追求持久性，换取写入速度。
  * 批量操作按 `_IN_CHUNK=500` 分批（规避旧版 sqlite `SQLITE_MAX_VARIABLE_NUMBER=999`）。
  * `close()`（放开文件句柄，快照导入前必须调）与 `purge()`（连文件一起删）语义不同。
  * 任何异常都吞掉返回空结果，但 `upsert_vectors` 失败时**必须返回实际落盘集合**（可能为空集）而不是 None——None 会被 indexer 当成"全部成功"记账，chunk 从此被认为已有向量、永不重嵌。
* `create_vector_backend`：配置 sqlite_vec 但 import/加载失败 → 静默回退 memory。

### 4.5 `indexer.py`（Facade 入口，约 1695 行）与 `_indexer/` 私有核心包

在 v0.8.0 之前，`indexer.py` 是超过 3400 行的单体大文件。v0.8.0 采用 **私有实现包 + 稳定 Facade** 架构，将切块、扫描、同步引擎、检索、缓存、快照、豁免、监听等子系统彻底拆解至 `mortis_rag_mcp/_indexer/`，`indexer.py` 转变为职责清晰、零破坏向后兼容的 Facade 入口，原位保留薄委托与历史打桩 re-export。

各子模块职责划分如下：
* **`_indexer/models.py`**：`Chunk`、`SearchFilter` 数据结构与纯内存函数（`dedupe_by_content_hash`、`_extract_snippet`、`_candidate_terms`）。`Chunk` 字段顺序与 `__module__` 兼容性严格冻结。
* **`_indexer/cache_codec.py`**：`_CacheCodec`（文本层 `chunks.bin`）与 `_VectorsCodec`（向量层 `vectors.bin`）的二进制编解码器，维护 `VMCPC`/`VMCPV` v1 二进制协议。
* **`_indexer/chunking.py`**：Markdown/TXT 标题分块、代码围栏保护、表格原子保护、frontmatter 提取与豁免检测、图片图注注入（`_inject_image_notes`）。
* **`_indexer/scanning.py`**：`scandir` 目录剪枝遍历、`IgnoreMatcher` 规则匹配、Fast-Stat 对账判据与微秒级 mtime 探测（`_probe_mtime_tick_ns`）。
* **`_indexer/sync_engine.py`**：`run_sync(owner)` 增量同步引擎，承接两阶段对账、多线程并发 embedding 处理与磁盘向量迁移；前置要求持有 `_sync_lock`。
* **`_indexer/search.py`**：只读单库检索引擎 `SearchEngine`，集中承接 `_fts_query`、`_hybrid_rank` 三路 RRF 融合、`_semantic_rank` 向量召回、过滤、去重与 `rerank_chunks`。常驻 Chunk 对象的 `score` 严格不可变。
* **`_indexer/snapshot.py`**：快照导出打包与校验恢复，内置 Zip Slip 绝对物理白名单拦截、解压炸弹与压缩比上限防御、SQLite 向量后端安全重开与回滚。
* **`_indexer/exemptions.py`**：`.vaultignore` 规则与 frontmatter 豁免维护、移除死代码、联动极速剪枝 8 项内存与缓存状态、后台异步重对账。
* **`_indexer/watch.py`**：Windows 原生目录监听 `WindowsDirectoryWatcher` 与轮询回退、常驻防抖调度线程（条件变量调度，避免 Timer 洪泛）、`request_refresh` 读优先后台调度、`request_ingest_scan` 摄取事件合并扫描、优雅停启与生命周期管理。
* **`_indexer/reading.py`**：物理源文件读取与章节定位核心模块（`ReadResult`、`scan_headings`、`read_file_result`），负责物理行数统计、`start_line` 越界阻断诊断、`start_char` 跨页续读、ATX/章节标题扫描与完整章节提取。

#### 4.5.1 基础数据结构

* **`Chunk`**：`id`、`content`、`source`（库内相对 posix 路径）、`title`、`metadata`、`score`、`embedding`（`array('f')` float32，或 None）。

  * `id = sha1(f"{source}\0{chunk_index}\0{content}")` —— 内容不变则 id 不变，这是向量层跨文本层重建存活的关键。
  * `metadata` 固定键：`heading`、`start_line`、`end_line`、`chunk_index`、`tags`、`mtime`（内容最后一次变化的时间，供时间过滤；老缓存无此字段，过滤时放行）、`content_hash`（正文 sha256 前 16 位，去重与向量复用的基础）。
* **`SearchFilter`**：`path_prefix`（casefold 归一化后前缀匹配）、`tags`（交集任一命中）、`mtime_after/before`（闭区间）、`offset/limit` 分页。`matches()` 全部条件 AND；`page_slice()` 在 limit 缺省时回落 top_k。
* **`IgnoreMatcher`**：gitignore 风格（`!` 反选、尾斜杠目录规则、`fnmatch` 通配、按路径段匹配），大小写不敏感。
* **`dedupe_by_content_hash`**：保序去重，同 hash 留第一条；没有 hash 的老 chunk 一律保留（宁可多返回不误删）。

#### 4.5.2 切块管线（`_chunk_file`）

```
读文件 bytes → utf-8-sig 解码 → splitlines
  ① frontmatter 解析（_frontmatter，简版 YAML：key: value / 列表 / [a,b] / bool）
  ② 豁免检查（_is_frontmatter_exempt）：rag: false / exclude_frontmatter_keys 命中 / exclude_tags 命中 → 整文件跳过
  ③ 块级豁免（_strip_ignored_blocks）：<-- rag-ignore --> ... <-- /rag-ignore --> 区间清空
  ④ 可选图片注入（inject_image_captions，默认关）：图片行后插入 [图片: alt 图注 (文件名)]，代码块内不注入
  ⑤ 按标题（#{1,6}）切 section，记录 heading 与行号
  ⑥ _make_chunks：按 chunk_size 字符预算切，chunk_overlap 提供尾部重叠（_overlap_tail）；
     超长单行（如粘贴的 1MB 日志）按字符硬切，避免巨型 chunk 直发付费 API
```

**缓存代际**（`_chunks_meta`）：`{key, chunk_size, chunk_overlap, inject_image_captions, chunker=4}`。任何影响切块结果的参数变更都必须 bump `chunker` 代际号或加入 meta，使老文本缓存失效。向量层不受影响：id 含 content，重建后向量按 id 全部命中。

#### 4.5.3 双层缓存（`_CacheCodec` / `_VectorsCodec`）

|层|文件|magic|meta（失效判据）|内容|
|-|-|-|-|-|
|文本层|`chunks/vault_<key>.chunks.bin`|`VMCPC` v1|key + chunk 参数 + chunker 代际|`{source: (sha256签名, [无向量 Chunk])}`|
|向量层|`vectors/vault_<key>.<model_hash8>.<dim>.vec.bin`（memory 后端）或 `.vec.sqlite`（磁盘后端）|`VMCPV` v1|key + mode + model + dimension + endpoint + send_dimensions|`{chunk_id: float32向量}`|

* 两层**独立失效**：换 embedding 模型/维度只作废向量层（文本重用）；改切块参数只作废文本层（向量按 chunk.id 重新挂上，不重嵌）。
* `_pending_vectors`：文本层失效重建时，初始化阶段读出的向量先暂存，`sync()` 重建文本后由 `_attach_pending_vectors` 按 id 补挂——否则 bump chunker 一次 = 全库重嵌。
* 写入全部是 `tmp + replace` 原子写 + zlib 压缩；保存文本层时强制剥离 embedding（`_strip_embedding`），保证向量只属于向量层。
* **无变化不写盘**（`_sync_locked` 末尾判据）：`[cache] placement="vault"` + 原生监听下，写缓存会再次触发文件事件，无脑重写等于自激同步死循环。
* 失败名单 `vault_<key>.failed.json`：`{source: 错误信息}`，跨重启可观测；补嵌成功自动清除；空名单直接删文件。

#### 4.5.4 增量同步（`sync` → `_sync_locked`）

```
持 _sync_lock：
① 扫描全部 .md（手动 scandir 逐目录剪枝，跳过排除目录与 .git/objects 这类黑洞）
② 每文件 sha256 签名比对：未变 → 跳过；变了 → 重新切块（记录 mtime）；读失败 → 记 failed_files 并从索引移除
③ 文本层先行提交：变更文件的 chunk 与签名立即生效 + FTS upsert
   （embedding 失败也不影响词法检索——文本永远先行）
④ _ensure_disk_vectors_migrated：磁盘后端首次 sync 时从旧 .bin 一次性迁移
⑤ _attach_pending_vectors：把初始化暂存的老向量挂回重建后的 chunk
⑥ _embed_missing：
   - 先做 content_hash 复用轮（_reuse_vectors_by_content_hash）：库内已有相同正文的向量直接复用，
     不重花钱（典型场景：整目录备份 教材/ 与 教材_Raw_Backup/）
   - static 模式：逐文件同步 embed
   - external 模式：ThreadPoolExecutor（cache.embedding_max_workers）按文件并发；
     _embed_one_file 内部再按 content_hash 去重（同文件内逐字重复段落只请求一次 API），
     按 hash 回填（不是按位置，避免错位）
   - 全部失败时 _embedding_changed_state 返回 False → 不重写缓存（防自激循环 + 省钱）
⑦ _flush_vectors_to_disk：磁盘后端把新向量落 vec.sqlite 后把 Chunk.embedding 置 None（真正的省内存动作）
⑧ 删除对账：磁盘上有而本轮扫描不到的 source → 连带清 chunk/签名/FTS/向量
⑨ 状态有变才 _save_cache()
```

#### 4.5.5 检索管线（`search`）

```
top_k 夹取到 [1, max_top_k]（server 层已夹一次，这里兜底）
query 为空 → 直接返回（过滤+分页后）的 chunk 列表
① 词法软分（全库）：ASCII 词 verbatim + 中文 bigram（_query_tokens），
   score = Σ token 出现次数 + 整句精确命中×10；只做软信号，绝不硬淘汰
② 语义路（external 模式）：query 向量化（fan-out 时由 server 传入，只 embed 一次）
   → vector_backend.query(vec, vec_limit)；带过滤条件时放大 vec_limit（窄过滤下 top-N 候选可能全被滤掉）
③ 融合：
   hybrid（use_hybrid 且 FTS 可用）→ _hybrid_rank 三路 RRF（见下）
   否则 → 旧路径：余弦为主 + 词法 0.2 加成；完全没有语义结果时退纯词法
④ 排序（score 降序，source、chunk_index 稳定次序）
⑤ 过滤（rerank 之前，不浪费付费配额）
⑥ 去重（rerank 之前，重复内容不占 rerank cap 名额）
⑦ rerank（use_rerank 且配置了 reranker）：rerank_chunks，cap=rerank_cap(60)，失败保持原序
⑧ 分页切片返回
```

**三路 RRF**（`_hybrid_rank`，`_RRF_K = 60`）：

|路|来源|说明|
|-|-|-|
|A：FTS5 BM25|`fts.py`（trigram 分词）|查询侧 `_fts_query`：≥3 字符 token 才能进（trigram 限制）；≥4 字的连续 CJK 切成 3 字滑窗 OR 连接（否则整句中文做短语匹配基本 0 命中）；`AND` 连接各 token；path_prefix 可 SQL 下推（纯提速，正确性靠统一后过滤）|
|B：向量余弦|语义路快照|原始余弦分降序|
|C：bigram 词法|软分字典|天然兜底 trigram 的 <3 字符查询缺口（如「银狼」）|

每路取 `rrf_per_route`(40) 条，融合分 `Σ 1/(60+rank)`，写入 `chunk.score`（跨库可比）。任何一路失败/为空就缺席，检索永不抛错。

#### 4.5.6 文件监听（`start_watching`）

三种模式（`[index] watch_method`）：

* **`auto`（默认）/ `native`**：先尝试 `WindowsDirectoryWatcher`（`fsnotify.py`，仅 Windows）。成功后由 `_native_watch_loop` 驱动：

  * 启动即做一次全量 sync（首轮索引）；
  * 事件回调 `_on_fs_events` 只做第一层过滤（`.md` 才要紧；排除目录/缓存子目录的变动忽略——递归监视看不到排除目录，必须自己滤），真正生效的是防抖后的全量 sync；
  * 防抖由常驻调度线程 `_fs_scheduler_loop` 执行：安静 `debounce_seconds`(0.5s) 才 sync；事件风暴下不断顺延但受 `_FS_MAX_DEBOUNCE_WAIT=5s` 封顶，绝不饿死；
  * 每 `watch_fallback_interval`(30s) 做一次全量 sha256 对账兜底（覆盖事件丢失的极端情况）；
  * 盯住 watcher 线程存活：一旦死亡自动退回 0.25s 全速轮询，监听永不静默失效。
* **`poll`**：0.4.x 行为，`_watch_loop` 每 0.25s 取一次 `_quick_signatures`（每文件一次 stat：mtime_ns + size），变化则防抖后 sync。注意签名基线在首次 sync **之前**取（反过来会永久漏掉窗口期改动）。

`sync()` 本身是全量 sha256 对账，所以事件只需要表达"库里有动静"，不需要精确的文件路径——正确性永远由对账兜底。

`stop_watching()` 幂等：停调度线程、停 watcher、join 监听线程（join 不动就保留引用并置 `_stopping`，防止 kb_remove→kb_init 同目录时新旧两个 watcher 并存写同一批缓存文件）。

#### 4.5.7 索引快照（`export_snapshot` / `import_snapshot`）

* **导出**：持 `_sync_lock` 防撕裂快照 → 先 `_save_cache()` 刷内存态 → 打包 zip：`manifest.json`（格式 `vault-mcp-snapshot` v1、cache_key、chunks_meta、vectors_meta、backend、统计）+ `chunks.bin` + `vectors.bin` 或 `vectors.sqlite` + `fts.sqlite`。
* **导入**（承诺：导入后下一次 sync 0 次 embedding 调用）：

  1. zip 成员按白名单精确匹配（`_SNAPSHOT_MEMBERS`），多余成员（含 `../` 穿越）直接拒绝；
  2. 解压炸弹防护：每成员字节上限 + 压缩比 <1000 校验；
  3. manifest 校验（format/version）；
  4. 切块指纹比对（chunks_meta 去掉 key 后与本机比对）——不匹配拒绝（force 则警告：导入向量可能挂不上 id）；
  5. 向量 model/dimension 比对——不匹配拒绝（force 则只导文本层，向量本地重嵌）；
  6. 锁序必须与 `sync()` 一致（`_sync_lock` 先行）——反过来是 ABBA 死锁（历史 bug）；
  7. 落地时按**本机** meta 重写 `.bin`（cache key 是路径派生的，跨机器必然不同）；磁盘后端是关连接 → 原子替换 sqlite 文件 → 重开 backend（失败回滚重开旧 backend，绝不留一个"已关闭"的对象）；
  8. 清空内存态后从新缓存重载，FTS 对账放在重载之后（否则会把旧语料 upsert 进刚导入的 FTS）。

#### 4.5.8 豁免管理（`kb_exempt` 的后端）

* `add/remove_exemption_pattern`：读写 vault 根的 `.vaultignore`（追加/删行，去重）；
* `set_file_exemption`：直接编辑文件 frontmatter 写入/移除 `rag: false`（无 frontmatter 则新建；`method="ignore_file"` 时退化为 pattern 操作）；改完立即 `sync()`；
* `check_exemption`：报告某文件是否被豁免及原因（ignore 规则 / frontmatter / 无）。

#### 4.5.9 缓存生命周期

* `purge_cache()`：删该库全部缓存文件（含 FTS、向量库），`kb_remove(purge_cache=true)` 用；
* `rebuild()`：删缓存 + 清内存 + 重 sync + 重建 FTS 并回填，`kb_rebuild` 用（高危：全量重新 embedding）；
* `_sweep_stale_cache()`：`cache.max_age_days > 0` 时按 mtime 清理过期缓存文件。

### 4.6 `fts.py`（约 152 行）—— FTS5 全文索引

* 每库一个 sqlite 文件，虚表 `chunks_fts(source UNINDEXED, chunk_id UNINDEXED, content, tokenize='trigram')`。
* **trigram 分词器**：中文子串匹配可用，但 <3 字符查询必然 0 行（调用方跳过该路，由 bigram 词法路兜底）。
* `upsert_source`：按 source 先删后插（幂等）；`search`：`bm25()` 升序（越小越相关），可选 `source LIKE 'prefix%' ESCAPE '\\'` 下推（`%`/`_`/`\` 转义）。
* 内部 RLock（watcher sync 与 search 并发）；v0.9.2（#22）起切至 `journal_mode=WAL + synchronous=NORMAL`、`user_version=2` 与带索引 `chunks_fts_sources(source, rowid_ref)`，避免 UNINDEXED `source` 列全表扫与意外中断损坏；`clear()`/重建改走 `DROP TABLE`，启动填充计数对齐 `sum(len(v) for v in _chunks.values())`。
* 遇损坏或旧 `user_version` 自动经 `unlink_fts_sidecars` 清理主库与 `-wal`/`-shm` 后重建；失败原因记录在 `last_error` 并上报 `kb_stats["fts_error"]`（不刷 stderr）。`available` 属性：连接可开且虚表存在；任何失败 → indexer 把 `_fts` 置 None，混合检索自动降级。

### 4.7 `fsnotify.py`（约 557 行）—— Windows 原生目录监听

用 ctypes 直调 Win32 `ReadDirectoryChangesW`，零第三方依赖（watchdog/pywin32 都不能用）。

**设计要点**（模块 docstring 有完整论述）：

* **必须用 overlapped（异步）I/O**：常见的"同步阻塞 + stop 时 CloseHandle 打断"在 Windows 上是未定义行为——实测直接硬杀整个进程（无 Python 异常、无 faulthandler）。正确姿势：`FILE_FLAG_OVERLAPPED` 打开目录句柄 → 发异步读请求 → `WaitForMultipleObjects` 同时等「IO 完成」与「stop 事件」→ stop 时由监听线程自己 `CancelIo` → `GetOverlappedResult(bWait=True)` 等落地 → 再关句柄。
* **notify filter 刻意排除 `FILE_NOTIFY_CHANGE_ATTRIBUTES`**：属性变化在 Windows 上极高频（Obsidian workspace.json、杀软清归档位、同步盘刷元数据），而任何事件都会触发一次全量 sync。
* **缓冲区固定 64KB**：MSDN 明确网络目录（UNC）超过 64KB 直接 `ERROR_INVALID_PARAMETER`，放大缓冲区会让网络盘上的库永久失去原生监听。溢出（`ERROR_NOTIFY_ENUM_DIR`）的处理是：回调 `None`（= 请做全量同步）+ 连续溢出指数退避（50ms → 1s 封顶）防紧密自旋。
* `parse_notify_buffer`：解析 `FILE_NOTIFY_INFORMATION` 链表的**纯函数**（带边界检查、截断安全），任何平台可 import 可单测。
* kernel32 惰性加载 + 缓存；非 Windows 平台 import 本模块安全（`watcher_available()` 返回 False）。
* 长路径兜底：>240 字符的路径加 `\\?\\` 前缀。
* 所有 Win32 调用带显式 `argtypes/restype`（ctypes 默认推断容易传错指针/句柄）；`use_last_error=True` 保存 GetLastError。

### 4.8 `server.py`（约 2307 行）—— MCP 协议层与编排

* **`VaultMcpServer.__init__`**：加载配置 → 建注册表 → legacy `[vault].path` 自动迁移（注册表文件不存在时）→ 起后台线程**串行**预索引全部注册库（N 个库绝不能并发打爆 embedding API）→ `atexit.register(shutdown)` 释放原生监听句柄（嵌入式用法没有 serve_stdio 的 finally）。
* **路径解析**（`_resolve_vault_path`）：必须绝对路径 + 必须已在注册表（注册表白名单取代旧的"根库包含"LFI 检查）；`for_registration=True` 时只校验是目录。
* **`_indexer_for`**：`{resolved_path → MarkdownIndexer}` 字典 + **双检锁**——后台启动线程与 stdio 主线程会同时第一次访问，无锁会各造一个 indexer、各跑一次全量 sync、各起一个 watcher，败者的线程与目录句柄永久泄漏。
* **`_fanout_search`**（跨库检索编排，语义细节多）：

  * query 只 embed 一次，传给每库的 `search(query_vector=...)`；
  * **solo 库排除（0.6.0）**：候选库 = 注册表中「目录存在 且 非 solo」的条目；被跳过的 solo 库路径进返回值 `excluded_solo`（平铺与 group_by_vault 两种返回都带，防"遗忘的 solo 库"变成检索黑洞）。候选集为空时报错二分：solo 覆盖全部注册条目时报 "all registered vaults are solo"（引导显式传 vault_path），否则保持 "no readable registered vaults"；
  * 每库候选 `per_vault_k = max(top_k, 20)`；过滤条件逐库生效，**分页只在全局合并后做一次**（各库各翻一页再合并没有意义）；
  * 库级权重：合并后 `chunk.score *= entry.weight` 再全局排序；rerank 会覆盖 score，所以 rerank 后要再乘回去；
  * 跨库去重（同一份内容躺在两个库的情况）；rerank 一次跑在合并池上；
  * `group_by_vault=true`：按库分桶返回（组序按各组最高分降序，每组各切一页——全局切一刀会让低分库整组消失，不是分组语义）。
* **`kb_search` 的 solo 拦截（0.6.0）**：不传 vault_path 且唯一注册库是 solo 时直接抛 ValueError（"solo ... pass an explicit vault_path"）——单库全局检索同样算"全局"，不悄悄搜。检查加在 kb_search 分支内而非 `_default_vault_path`：后者被 kb_read/kb_stats 等管理类工具共用，单库默认它们是合理的。
* **参数防御**（顶层函数）：`_parse_epoch`（数字/数字串/ISO 8601，解析不出返回 None 而不是报错——一个拼写错误不该废掉整次搜索）、`_parse_tags`（逗号串或数组）、`_parse_top_k`（非法回退 10，夹到 `[1, max_top_k]`——传 `10**9` 会让 sqlite-vec 建千万级 KNN 堆）、bool 类参数接受字符串 `"true"/"1"/"yes"/"on"`。
* **`kb_read` 读取上限**：无行区间时单响应截断 20000 字符并标 `truncated=true`，引导调用方用 `start_line` 续读。
* **stdio 循环**（`_serve_stdio`）：JSON 解析错误返回 -32700；写出时 `UnicodeEncodeError`（笔记里的孤立代理项）回退 `ensure_ascii=True`；finally 里停掉全部 watcher。
* **配置错误**：`serve_stdio` 捕获 init 异常，stderr 输出人类可读的一行错误并 exit 2（客户端只能看到"连接已关闭"，裸 traceback 毫无诊断价值）。

### 4.9 `__init__.py` / `__main__.py`

`__init__` 导出 `AppConfig / Chunk / MarkdownIndexer / load_config` 等公共 API（可编程嵌入使用）；`__main__` 仅转发 `server.main`，`python -m vault_mcp --serve-mcp-stdio` 即服务。

### 4.10 `doctor.py`（约 937 行）—— 本机环境自检与 Agent 信任锚生成器

**职责**：提供一键环境体检与 agent 信任锚（`STATUS.md` / `status.json`）。
* **零第三方依赖**：探活直接复用 `providers.py`，不引入外部 HTTP 库。
* **分级探测**：
  * 全量模式（`--doctor`）：运行 Python、包导入、配置加载、注册表在线性、可选依赖、缓存目录，并实际向 embedding/reranker 发起单次探活 ping 请求；
  * 轻量模式（MCP 启动后台异步触发）：不发网络探活，复用上次全量探活结果并追加标记。
* **双向信任锚**：落盘 `~/.mortis_rag_mcp/STATUS.md`（给 Agent 的硬约束规范：7 天内 VALID 禁止任何形式的环境预检；失败/过期只跑一次 `--doctor`；仍失败触发熔断直接报错用户）与 `status.json`（机器可读）。
* **健壮性保障**：核心项门禁（至少 4 项核心存在且通过才允许 VALID，杜绝空跑伪阳性）；单库离线警告不锁死全局；Windows 访问冲突带 4 阶退避原子写重试；测试成绩记录解耦。
* **免密端点 fail-closed**：`_is_local_endpoint()` 只认 `localhost` / `host.docker.internal` 白名单与**严格 IP 解析**后的环回地址，绝不做前缀模糊匹配——此前的 `startswith("127.")` 会把 `127.0.0.1.attacker.com` 这类**远端域名**判成本机，远端端点漏配 key 也被信任锚标 ✅，agent 据此跳过预检直到真实调用才撞 401。代价是 `127.1` / 十进制 `2130706433` 等花式 IP 写法不再免密（方向安全）。
* **启动期不真导入**：`check_optional_deps()` 用 `find_spec` + 发行档案取版本号，不 `import numpy`——本函数跑在与 stdio 握手同期的后台线程，首次导入的数百毫秒会与握手抢 GIL，而它只为报告里一行版本号。

### 4.11 `ingest/` 摄取模块（约 4842 行）—— PDF/Office 文档异步摄取与表格防护

**职责**：面向 PDF/Word/PPT 等富文档的解析、表格原子防护与解析事实落盘，包含 `worker.py`、`mineru.py`、`tables.py`，以及 v0.9.0 引入的文档路由与文档库（`mortis_rag_mcp/doc_store.py`）协作面。
* **`ingest/worker.py`（任务调度与状态机）**：
  - `IngestManager`：单库维护一个管理实例，通过 `.ingest.lock` 文件排他锁防多进程竞争，双检锁保证单例；
  - 任务生命周期：`queued` → `parsing` → `done` / `failed`（另可 `cancelled`）；重试只对 failed/cancelled 生效，并清除已失去 blob 保护的段 checkpoint。解析事实落点由 `[ingest] storage` 决定：`virtual`（v0.9.0 默认）写入缓存根下的文档库 `cache.dir/<namespace>/doc_store/`，由 `kb_read`/`kb_search` 按 revision 读回，不在库内生成镜像；`legacy` 保留库内 `.mortis-parsed/<source>.md` 物理镜像（旧库回退用，不自动迁移、不自动删除旧镜像）。两种模式的状态账本与任务锁都在库内 `<output_dirname>/`（默认 `.mortis-parsed/`）；
  - `auto_seen` 持久化账本：在 `<output_dirname>/.ingest_state.json` 记录已处理文件 sha256 签名、状态与最新 job_id，跨重启防重复上传；历史任务剪枝（>500 条）仅修剪 jobs 列表，永久保留 `auto_seen` 账本凭证；
  - 统一尺寸上限策略：默认 `max_file_size_mb = 20`（0 为不限），对 manual submit、scan pending、auto watch、recovery 全入口统一双闸门拦截；
  - 源文件防抖与变更校验：0 字节或正在写入的文件采样判稳延后；任务执行前比对源文件当前 sha256，不符时阻断上传并报错 `source_changed`；
  - 完成回调解耦：`on_job_finished(source, out_md)` 支持双参回调（第二参为解析产物 Markdown 路径），通知后台线程唤醒即时索引刷新。
* **`ingest/mineru.py`（MinerU 客户端）**：
  - 标准库 `urllib` 实现 v4 高精端点与 Agent 免登端点；
  - 预签名 PUT 上传显式传递 `headers={"Content-Type": ""}`，阻止 urllib 自动注入 `application/x-www-form-urlencoded` 导致阿里云 OSS 403 签名错误；
  - 429 尊重 `Retry-After`，网络抖动退避重试，zip 解包防御与相对路径校验。
* **`ingest/tables.py`（HTML 表格装箱与保护）**：
  - `iter_table_blocks`：自动排除代码围栏与长代码块，识别完整 `<table>...</table>` 区间；
  - 表格原子分块保护：小表转 Markdown pipe 表格，超长表格按 2*chunk_size 字符预算动态装箱并切片，杜绝跨表格切碎或破坏 HTML 闭合性；直出物理行号区间。
* **离线兜底**：集成 PyMuPDF 离线解析兜底（仅针对 PDF 文件且显式 close() 释放句柄），云端异常或免登额度耗尽时保底可用。

**免登通道的协议事实（E17 真实端点实测固定）**：Agent 免登通道**只返回正文 markdown**，不含文档内图片字节，也没有 `content_list.json` / page_map，因此**不能**从中提取图片与正文锚点；需要图片 occurrence/锚点时须走 v4（授权 key）或本地解析。此前 mock 用例名与文档里的「免登通道可提取图片与锚点」属误导表述，已在 E17 撤销并新增 `test_agent_channel_protocol_is_text_only` 固定该事实。

### 4.12 `doc_store.py`（约 4099 行）—— 版本化文档库（v0.9.0 新增）

**职责**：持有 virtual 摄取产生的**解析事实**，并与可重建的派生索引严格分开。

* 概念分离：`generation`（发布代）与 `revision`（固定版本）分开维护，`control` / `job` / `checkpoint` / `blob` / `occurrence` 各自独立；读旧库 checkpoint 时 `audio_frames` / `audio_ms` 等 range kind 只做兼容读取。
* 写路径：import 的最终 busy/CAS 判定与 generation 发布共用既有 OS mutation lock，沿用原补偿机制；发布后才由 `_indexer/media.py` 按固定 revision 生成 native chunk，不建第二条 embedding pipeline、不重复计算。
* 读路径：`kb_read` / `kb_export` 在返回前重新校验 revision pin；`kb_search` 只读已发布代。
* 维护边界：`[doc_store] max_size_mb` 超额时拒绝新提交并提示显式维护，**绝不隐式删除计费资产**；普通清缓存与 `kb_rebuild` 都不触碰文档库，只有显式 purge 授权才清理。
* 与旧镜像的关系：`storage="legacy"` 时仍读库内 `.mortis-parsed/` 镜像；不自动迁移、不自动删除旧镜像，新旧 writer 不得同时摄取同库。

### 4.13 v0.10.0 新增模块地图（图谱导航 / 别名 / `_atlas/` / WebDAV 同步）

|模块|职责|约束|
|-|-|-|
|`_fs_utils.py`|`normalize_source_nfc`、`is_cross_platform_reserved_segment`、`exclusive_file_lock`（`FileLockError` / `FileLockTimeoutError`）|叶子模块，仅标准库；不得 import `config/doc_store/indexer/server`|
|`_indexer/links.py`|`LinksIndex` 派生链接索引 + 只读跨篇语义近邻查询|sidecar SQLite，纯派生可重建，不进 `doc_store` / snapshot v2 / `Chunk.metadata`|
|`_indexer/aliases.py`|`AliasResolver`：frontmatter `aliases` + `_glossary.md`|纯内存惰性缓存；sync/撤销/`invalidate_navigation_derived()`/词表与可见性变化时失效|
|`_indexer/atlas.py`|`is_atlas_source` / `inspect_atlas_provenance` / `partition_atlas_chunks`|纯标准库；豁免/忽略/隐藏来源严格脱敏，不泄露路径|
|`webdav.py`|RFC 4918 客户端 `WebDavClient`（`WebDavError` / `WebDavNotFound` / `WebDavPreconditionFailed`）|纯标准库；复用 `providers._NO_REDIRECT_OPENER`；不跟随 3xx|
|`_indexer/sync_codec.py`|`VMSCB` / `VMSCF` / `VMSCD` 二进制编解码 + `HeadManifest`|纯标准库；float16 向量不压缩；所有解压/下载有硬字节上限|
|`_indexer/remote_sync.py`|`status` / `push` / `pull` / `compact` 编排 + `read_sync_summary`|锁序 `sync.lock → _sync_lock → _cache_lock`，网络在 `_sync_lock` 之外|

**接线点**：`config.py`（`NavigationConfig` / `SyncConfig` / `AtlasConfig` / `resolve_sync_password` / `_load_*`）、`registry.py`（v5 `remote_id`）、`embedding_capabilities.py`（`portable_vector_spec` / `portable_vector_fingerprint`）、`indexer.py`（`_links_*`、`invalidate_navigation_derived`、`expand_query_aliases`、`nav_hints_for_read`）、`_indexer/search.py`（`alias_expansions` / `atlas_hints_out`）、`_server/search_dispatch.py` 与 `_server/fanout.py`（`expanded_aliases` / `atlas_hints` 预算裁剪与跨库合并）、`server.py`（`kb_read.include_nav`、`kb_stats` 的 `links_stats` / `sync`、`--sync` CLI）、`doctor.py`（`check_sync`）。这些模块全部零第三方依赖（`dependencies = []`）。

---

## 五、核心流程

上面 4.5 已把「同步」「检索」「监听」「快照」四个主流程讲透，这里只补一张端到端时序，帮助建立整体感：

```
【首次建库】kb_init(path)
  registry.add → MarkdownIndexer 构造（加载缓存命中则秒级）→ 后台线程 sync
  sync：全文件切块 → 全部 chunk 缺向量 → content_hash 复用轮 → 并发 embedding（外部 API）
       → 落 vec.bin/vec.sqlite → 建 FTS → 写 chunks.bin → last_sync
  watcher 启动（native 或 poll）

【日常检索】kb_search(query)
  冷库判定（cold 且无缓存 → status="indexing", retry_after=3）→ request_refresh（后台异步标记刷新，短锁置 dirty，前台零等锁阻塞）
  → 基于现存可用索引执行 search → 三路 RRF → 过滤 → 去重 → rerank → compact/budget 包装

【编辑笔记】Obsidian 保存
  原生事件（毫秒级）/ 轮询发现（≤250ms）→ 防抖 0.5s → 后台调度 sync（文本与摄取扫描双通道解耦）
  → 该文件签名变化 → 只重切块该文件 → 只补该文件缺向量的 chunk → 更新 FTS

【换机迁移】kb_export → 拷 zip → 新机 kb_init → kb_import
  白名单/炸弹/指纹/模型校验 → 重写 meta 落地 → 重载内存态
  下一次 sync：签名全部命中、向量全部挂上 → 0 次 embedding
```

---

## 六、MCP 工具 API 参考

`tools/list` 返回 17 个工具。所有 `vault_path` 参数均可省略：仅注册一个库时自动取它（该库为 solo 时 `kb_search` 例外——直接报错，见 4.8）；多个库时必须显式（`kb_search` 例外——缺省触发跨库 fan-out，solo 库除外）。

|工具|参数|语义|
|-|-|-|
|`kb_init`|`path`(必), `name`?, `description`?|注册知识库：写注册表 → 后台建索引 → 启动监听。支持 `vault_path`/`vault`/`vault_name` 别名。幂等保护：重复注册报 `already registered`|
|`kb_init_solo`|`path`(必), `name`?|0.6.0 新增：注册/确保 solo 独立库（幂等三态，支持别名）：未注册 → 注册为 solo 库；已注册普通库 → 原地转 solo（只改注册表布尔位，索引/缓存/watcher 不动）；已是 solo → 幂等确认。取消 solo 走 `kb_remove` + `kb_init`|
|`kb_remove`|`path`(必), `purge_cache`=false|0.6.0 更名（原 `kb_unregister`）：停监听 + 移除注册（不动文件夹本身）；`purge_cache=true` 连磁盘缓存一起删|
|`kb_list`|无|0.6.0 更名（原 `kb_vaults`）：列注册表：name/path/weight/**solo**/exists/indexed/files/last_sync|
|`kb_set_weight`|`vault_path`(必), `weight`(必, (0,100])|库级检索权重，fan-out 分数放大系数，持久化进注册表|
|`kb_describe`|`vault_path`(必), `description`(必)|设置/更新知识库描述（一句话说明库装什么，供检索路由定向选库用）|
|`kb_ingest`|`action`(必: submit/status/pending/retry), `source`?, `sources`?, `job_id`?, `force`?, `vault_path`?|PDF/Office 异步解析摄取管理（默认关闭，双闸门受 20MiB size 策略保护，MinerU 双通道 / 本地 PyMuPDF 兜底，带 `auto_seen` 账本去重；`retry` 只对 failed/cancelled 生效，unknown 结果不自动重发）|
|`kb_export`|`out_path`(必, 绝对路径+.zip), `vault_path`?, `overwrite`?|导出索引快照 zip；已存在须显式 `overwrite=true`|
|`kb_import`|`snapshot`(必), `force`=false, `vault_path`?|从快照恢复；模型/维度/切块参数不符时拒绝，force 只导文本层并本地重嵌|
|`kb_rebuild`|`vault_path`?, `confirm_cost`(bool, 付费路径必填)|删缓存强制全量重建。**高危：全量重新 embedding，见 SKILL.md 限流警告**。文本或原生媒体任一路径为付费端点时，缺 `confirm_cost=true` 只返回预览（`paid_paths`/`held_components`/`active_components`），零副作用、零请求|
|`kb_request_control`|`vault_path`(必), `action`(必: list/inspect/retry/abandon/release/pause_route/resume_route/resolve_legacy/audit_complete/prune_audit), `batch_id`?, `profile_fingerprint`?, `request_ids`?, `confirm_repeat_cost`=false, `dry_run`=true|0.9.2 新增：外部付费请求控制台账。`list`/`inspect` 只读；`retry` 需 `confirm_repeat_cost=true`（可能重复计费）；`release` 解锁无法判定存活的旧 owner 占用（非 `reserved` 需确认）；`audit_complete` 用持久向量证据复核历史 `complete`（需该库索引器）；`prune_audit` 按 `request_control.audit_retention_days` 只清终态审计行。所有变更默认 `dry_run=true`，必须显式 `dry_run=false` 才落库|
|`kb_list_files`|`vault_path`?, `path_prefix`?, `limit`?, `offset`?|列已索引文件列表，支持按目录前缀过滤与分页切片，返回 `total`, `files`, `next_offset`, `page_truncated`|
|`kb_search`|`query`(必), `top_k`=10, `use_rerank`=true, `vault_path`?, `vault_paths`?, `path_prefix`?, `tags`?, `mtime_after`?, `mtime_before`?, `offset`?, `limit`?, `group_by_vault`=false, `dedupe`=true, `budget_bytes`?, `exact_terms`?, `compact`=false, `group_offsets`?|核心检索；读优先（不前台阻塞等锁）；支持 `compact=true` 极简四键投影；支持整条 chunk 字节预算控制，首条超限提供 hint，最小 envelope 溢出显式申报 `budget_exceeded`；分组跨库以 `group_next_offsets` 返回各组独立游标，并由 `group_offsets` 同路由无损续页|
|`kb_read`|`source`? 或 `chunk_id`? (二选一), `expand_lines`=30, `heading`?, `start_line`?, `end_line`?, `start_char`=0, `vault_path`?|读原文（Markdown/TXT）；`start_line/end_line` 越界具名抛错并提示实际物理行数；长单行支持 `start_char` 跨页无损续读；`heading` 基于轻量级源码扫描包含完整子节，同名歧义 fail-closed；`chunk_id` 支持跨库 fail-closed 只读探测（solo 库隐私保密）；超 `read_max_chars` 截断并回显物理行游标|
|`kb_read_media`|`vault_path`(必), `source`(必), `revision_id`(必), `occurrence_id`(必), `representation`?(`metadata`\|`inline`, 默认 metadata), `variant`?(`preview`\|`original`, 默认 preview), `budget_bytes`?（默认 2097152，上限 8388608）|0.9.0 新增：读取明确库/源/revision 下的媒体 occurrence。默认只返回 metadata，`inline` 才返回标准 MCP 媒体块并遵循完整 JSON 字节预算；引用不足/证据不符时 fail-closed，不猜媒体地址|
|`kb_stats`|`vault_path`?|files/chunks/exempt_files/failed_files/last_sync/embedding/reranker/cache/use_hybrid/fts_enabled/vector_backend/accel/refresh_status|
|`kb_exempt`|`action`(必: list/add_pattern/remove_pattern/exempt_file/unexempt_file/check), `pattern`?, `source`?, `method`?(frontmatter\|ignore_file), `vault_path`?|私密/草稿内容豁免管理|

**返回包裹**：所有结果经 `_text_content` 序列化为 `{"content":[{"type":"text","text":"<json字符串>"}]}`——即 text 内容本身是 JSON 字符串，客户端需二次解析（MCP 惯例）。

**`kb_search` 返回结构**：

```jsonc
// 单库：{"chunks": [ChunkDict...]}
// fan-out：{"chunks": [ChunkDict...], "searched": [路径...], "errors": {路径: 错误}, "excluded_solo": [路径...]}
//          或 group_by_vault=true 时 {"groups": [{"vault","vault_name","chunks":[...]}], ..., "excluded_solo": [...]}
//          excluded_solo = 本次因 solo 标志被跳过的库路径（0.6.0 新增，可能为空数组）
// ChunkDict：
{
  "id": "sha1...", "content": "切片原文", "score": 0.93,
  "source": "教材/第1章.md", "title": "第一章",
  "metadata": {"heading": "...", "start_line": 1, "end_line": 40, "chunk_index": 0,
               "tags": [], "mtime": 1788000000.0, "content_hash": "0123456789abcdef"},
  "vault": "D:\\笔记\\工作库", "vault_name": "工作库"        // 仅 fan-out
}
```

---

## 七、配置参考

完整键表（默认值 = 无配置文件时的行为；`load_config` 下 CacheConfig.enabled 默认 True，dataclass 默认 False 仅供编程构造）：

### `[embedding]`

|键|默认|说明|
|-|-|-|
|`mode`|`static`|`static`（本地哈希）/ `external`（HTTP API）|
|`endpoint` / `model` / `api_key`|空|api_key 支持 `${ENV}` 插值，空则回退 `VAULT_MCP_API_KEY`|
|`dimension`|384|向量维度（须与模型输出一致）|
|`send_dimensions`|true|是否在请求体传 `dimensions`（MRL 模型 true；bge-m3 必须 false）|
|`input_modality_declaration`|`none`|文本 input 模态声明：`none` 保持标准 OpenAI 兼容裸字符串数组；仅当对端要求显式声明时改为 `typed`（`{"text": ...}`）或 `hint`（`input_modality="text"`）|
|`timeout`|30|秒，(0, 300]|
|`max_retries`|3|**当前不生效**：v0.9.2 起每次调用恰好一个物理 POST，失败一律分类上抛。键仍被接受并校验范围 [0,10]，仅为向后兼容；去掉它属于破坏性配置变更，需单独决策|
|`batch_size`|32|单请求最大文本数，<=0 关闭切批|
|`retry_backoff`|1.0|**当前不生效**：退避不再驱动发送（同上）。键仍被接受并校验范围 (0,60]|
|`query_template` / `document_template`|`{text}`|查询/文档两侧的文本模板（0.9.0）；非对称端点须显式设置，不按模型名猜前缀|
|`capability_profile`|空|能力 profile 名（如 `embeddinggemma2`）；空 = 保守纯文本行为，不自动猜模型|
|`adapter`|`openai_text`|provider 适配器选择|
|`client_slicing`|false|是否由客户端本地切批（长文本端点用）|
|`media_*`|空/0|原生媒体（图像/音频）显式声明组：`media_adapter`/`media_endpoint`/`media_model`/`media_dimension`/`media_api_key_env` 以及 `media_modalities`、`media_alignment_space_id`、`media_preprocess_version`、`media_endpoint_revision`、`media_allowed_mime_types`、`media_max_input_bytes`、`media_max_batch_size`、`media_model_reference`、`media_endpoint_fixture_reference`、`media_alignment_reference`、`media_license_reference`。**媒体能力只由这些显式声明决定**：不按 model 名推、不按同维向量推 alignment；缺任一必需声明该 route 判为不可用|

### `[reranker]`

`enabled`=false、`endpoint`/`model`/`api_key`、`timeout`=30、`max_retries`=1（交互路径，刻意保守）、`retry_backoff`=1.0、`modalities`=`["text"]`（非空子集：`text`/`image`/`audio`；当前 HTTP 协议仅接受文本，含 `"image"` 时退回 `vector_only` 并记 `rerank_reason="multimodal_transport_unavailable"`）、`media_policy`=`"proxy_text"`（`proxy_text` | `vector_only` | `caption` | `placeholder`）。

### `[index]`

|键|默认|说明|
|-|-|-|
|`chunk_size`|1200|每块字符预算|
|`chunk_overlap`|0|相邻块重叠字符数，[0, chunk_size)|
|`use_hybrid`|true|false 完整还原旧「词法软信号+余弦」行为（需缓存开启才有 FTS）|
|`rrf_per_route`|40|RRF 每路候选宽度|
|`rerank_cap`|60|单次 rerank API 的 chunk 上限|
|`max_top_k`|200|top_k/limit 的全局夹取上限，[1,5000]|
|`debounce_seconds`|0.5|文件变更防抖，[0,60]|
|`watch_method`|auto|auto / native / poll|
|`watch_fallback_interval`|30.0|原生监听期间全量对账周期秒，<=0 关闭兜底（同步中/待办/离线时跳过）|
|`sync_enabled`|true|false 进入只读模式：仅加载已有磁盘索引缓存，跳过启动/监听/刷新同步，冷库返回 `sync_disabled`|
|`inject_image_captions`|false|图片 alt/图注注入。**开启 = chunk.content 变 → id 变 = 全库重嵌**|
|`read_max_chars`|20000|kb_read 单次读取字符上限，[100, 1000000]|
|`exclude_patterns` / `exclude_tags` / `exclude_frontmatter_keys`|见 4.1|排除规则（可逗号分隔字符串或数组）|
|`ignore_file`|`.vaultignore`|vault 内的豁免规则文件名|

### `[ingest]`

|键|默认|说明|
|-|-|-|
|`enabled`|false|PDF/Office 摄取总开关（默认关闭；关闭时零云端外发）|
|`auto_watch`|false|是否自动监听并解析新放置的文档（须 enabled=true 才真正生效；enabled=false 时 auto_watch=true 为合法无害不激活组合）|
|`max_file_size_mb`|20|单文件尺寸上限（MiB，默认 20；0 表示不限），全入口双闸门拦截|
|`api_key`|空|MinerU API Token（支持 `${ENV}` 插值）；空时走轻量 Agent 免登通道（该通道上游协议**只返回正文 markdown**，不返回文档内图片素材）|
|`model_version`|`vlm`|v4 模型：`pipeline` / `vlm`|
|`storage`|`virtual`|解析事实落点：`virtual` = 只写文档库（`document_revisions` + 媒体 blob），不生成 `.mortis-parsed` 物理镜像；`legacy` = 保留旧物理镜像路径（显式回退用，不自动迁移、不自动删旧镜像）|
|`network_policy`|`configured`|`configured` 允许已授权的云端解析；`local_only` 在**入队前**拒绝一切云路径（不会先上传再报错）|
|`routing`|`auto`|`auto` / `mineru` / `local`；`local` 永不选云端解析|
|`pymupdf_fallback`|true|云端通道全失败时本地 PyMuPDF 纯文本兜底（需可选 docs 依赖）|
|`output_dirname`|`.mortis-parsed`|库内解析目录名（virtual 模式下仍用于放任务状态账本与锁；legacy 模式下放镜像产物）|
|`archive_max_mb` / `extracted_max_mb` / `markdown_max_mb` / `json_max_mb` / `media_max_mb`|32 / 200 / 16 / 8 / 8|解压/归档安全配额（MiB）；进程内可执行的消费预算，**不是 RSS 保证**；小于 1 的值会被拒绝|
|`memory_budget_mb` / `queue_limit` / `max_parse_workers`|128 / 1000 / 1|受控缓冲预算、队列容量、同时解析数（当前实现为 1）|

### `[vector]`

`backend` = `memory`（默认）/ `sqlite_vec`（需装 `mortis-rag-mcp[vec]`；失败自动回退 memory）。

### `[cache]`

|键|默认|说明|
|-|-|-|
|`enabled`|true（经 load_config）|缓存总开关（FTS 与快照也依赖它）|
|`dir`|`~/.mortis_rag_mcp_cache`|缓存根目录（支持环境变量 `MORTIS_RAG_CACHE_DIR` 显式覆盖，短路改名逻辑）|
|`embedding_max_workers`|6|并发 embedding 线程数，[1,32]；全量重建遇限流建议 ≤2|
|`placement`|home|`home` 共享目录 / `vault` 各库内 `.mcp_cache/`（分发场景推荐）|
|`subdir`|`.mcp_cache`|vault placement 的子目录名（自动加入排除规则，防自激）|
|`namespace`|default|缓存命名空间（多项目/多 Agent 隔离）|
|`id`|空|显式缓存身份（免疫路径拼写差异），设置后 key=sha256(id)[:16]|
|`max_age_days`|0|过期缓存清理天数，0 关闭|

### `[chunking]`

|键|默认|说明|
|-|-|-|
|`mode`|`estimated_tokens`|`estimated_tokens`（新库默认：纯标准库 Unicode 权重估算，**未离线校准**）/ `legacy_chars`（旧库字符模式）|
|`target_tokens` / `overlap_tokens` / `hard_limit_tokens`|384 / 64 / 768|目标 tokens、重叠 tokens、硬上限（硬上限不是 embedding 向量维度）|
|`estimator_profile`|`unicode-estimate-v1`|估算 profile；legacy 别名 `calibrated-v1` 仅为读旧库缓存保留，**不代表已校准**|

已有显式 `chunk_size`/`chunk_overlap` 且未指定新 mode 的库保留 `legacy_chars`；estimated 模式完整保留超硬上限的 HTML 表格并标 `embedding_disabled`，不猜表头、不丢单元格。

### `[doc_store]`

`max_size_mb` = 2048：单库文档库逻辑容量上限（MiB；含 active 版本、上一 committed 版本、staged 候选与媒体 blob）。超额时拒绝新提交并提示显式维护，**绝不隐式删除计费资产**；0 不是「无限制」，配置解析会拒绝小于 1 的值。文档库是**解析事实**而非可重建的派生索引，普通清缓存 / `kb_rebuild` 不会碰它。

### `[media]`

|键|默认|说明|
|-|-|-|
|`inline_max_bytes`|8388608|单次 inline 媒体返回字节上限|
|`refs_limit`|20|单条结果返回的媒体引用条数上限|
|`preview_enabled` / `preview_max_edge` / `preview_max_bytes`|true / 1600 / 524288|预览图开关、最长边与字节上限|

### `[diag]`

|键|默认|说明|
|-|-|-|
|`enabled`|false|结构化 jsonl 诊断日志总开关（严格隐私白名单 10 键，绝不记录 query/正文/路径/密钥）|
|`dir`|`~/.mortis_rag_mcp`|日志目录（写 `diag.log`，支持 `~` 展开与环境变量）|
|`max_bytes` / `files` / `retention_days`|1048576 / 2 / 7|单文件上限、轮转保留份数、历史保留天数|

### `[request_control]`

|键|默认|说明|
|-|-|-|
|`mode`|`bounded_resume`|请求控制模式。`bounded_resume` = 组件级占用 + 持久 unknown hold（目标默认）；`legacy_profile` = 临时回滚兼容，恢复旧的 profile 级未决暂停（代价见下）|
|`background_embedding`|`enabled`|`manual` 时后台不自动计算外部文档 / 原生媒体向量（两条路径共用同一判据）；普通读取 / stats / watch 启动也不隐式付费|
|`background_max_posts_per_round`|32|单轮后台付费 POST 上限（1..1024），文档与媒体**共享**。是操作内计数器，不是账户金额预算或票据|
|`query_max_posts`|8|一次跨库 fan-out 检索允许发出的付费查询嵌入数上限（1..128，按 profile 去重）；超限的库降级为纯词法并在 `errors` 里记 `query_max_posts=N reached`|
|`audit_retention_days`|30|终态审计行的保留期（0 = 全保留），由**显式动作**执行：`kb_request_control action=prune_audit` 或 CLI `--request-control prune_audit --apply`。仍未处置的旧记录（`writer` 为空）不随保留期删除|
|`paused_profiles`|`[]`|明确的暂停清单（精确 profile fingerprint），不是审批清单。空列表**不得**被解读成「历史撤销已被解除」|

补充口径：

* **回滚代价**：`legacy_profile` 下任何一条 `submission_unknown` 未决意图都会让 `has_unresolved_paid_intents` 冻结**整条** profile 的付费嵌入（`bounded_resume` 只冻结对应输入身份）。这是临时兼容模式，不是等价替代。
* **模块级兜底**：`request_lifecycle._DEFAULT_MODE` 故意保持 `legacy_profile`，用于「未装配 provider」的 fail-closed（直接拒发 `PAID_REQUEST_CONTROL_UNAVAILABLE`）。产品默认是按实例装配的 `mode=bounded_resume`——不要为了「和配置默认对齐」去改这个常量。
* **暂停来源**：`paused_profiles`（配置）∪ 控制库里明确 `revoked` 的 profile。`resume_route` 只能清 DB 侧；命中配置清单时它**不写库**并返回 `ROUTE_PAUSED_BY_CONFIG`。

### `[navigation]`（v0.10.0）

纯检索增强，绝不进入缓存 meta / embedding 指纹（`NavigationConfig`，`AppConfig.navigation`）。

|键|默认|范围/说明|
|-|-|-|
|`enabled`|`true`|总开关；`false` 时 `kb_read` 不附带 `nav_hints`、不做查询期别名展开|
|`links_enabled`|`true`|是否维护派生链接索引（`LinksIndex`）|
|`nav_max_bytes`|`600`|`nav_hints` 字节预算，[128, 16384]|
|`max_outlinks` / `max_backlinks`|`5` / `5`|[0, 50]|
|`semantic_neighbors`|`3`|跨篇/跨章向量近邻条数，[0, 20]，0 = 关闭|
|`semantic_min_score`|`0.55`|近邻最低余弦，有限数 [-1.0, 1.0]|
|`alias_expansion_enabled`|`true`|查询期别名展开开关|
|`alias_max_expansions`|`5`|[0, 20]|
|`glossary_filename`|`"_glossary.md"`|库内安全相对路径（拒绝绝对路径 / `..` / NUL）|

### `[atlas]`（v0.10.0）

`AtlasConfig`（`AppConfig.atlas`），绝不进入缓存 / embedding 指纹。

|键|默认|范围/说明|
|-|-|-|
|`enabled`|`true`|`false` 时 `_atlas/` 按普通目录处理|
|`prefixes`|`["_atlas/"]`|库内相对目录前缀数组（非空；归一化为 POSIX、以 `/` 结尾，拒绝 `..`/NUL；字符串会被当作单元素数组）|
|`max_hints`|`3`|单次检索 `atlas_hints` 上限，[0, 20]|

### `[sync]`（v0.10.0，WebDAV 跨设备索引同步）

`SyncConfig`（`AppConfig.sync`），绝不进入缓存 / embedding 指纹。字符串键经 `${ENV}` 插值；`password` 字段 `repr=False`。

|键|默认|范围/说明|
|-|-|-|
|`enabled`|`false`|总开关（`[index] sync_enabled` 是另一件事：本机自动扫描开关）|
|`role`|`"consumer"`|`publisher` \| `consumer`；`push` / `compact` 要求 `publisher`|
|`webdav_url`|`""`|RFC 4918 服务根地址；默认必须 `https://`，不得内嵌 `user:pass@`|
|`username` / `password` / `password_file`|`""`|`password` 非空优先，否则读 `password_file`（去尾换行）；字面非空且不含 `${` 的 `password` 置 `password_plaintext_warning`|
|`allow_insecure_http`|`false`|仅本机/内网测试|
|`base_dir`|`"/mortis-rag-sync"`|服务端同步根目录|
|`timeout`|`30.0`|(0, 300]|
|`max_retries` / `retry_backoff`|`3` / `1.0`|[0, 10] / (0, 60]；仅幂等请求重试|
|`part_size_mb`|`16`|float16 向量分片，[1, 512]|
|`auto_pull_on_start`|`true`|consumer 启动先拉后对账|
|`compact_warn_deltas` / `compact_warn_ratio`|`30` / `0.3`|任一达到则 `compact_recommended=true`；deltas [1, 10000]，ratio 正有限数|
|`max_delta_bytes` / `max_base_bytes`|`256 MiB` / `1 GiB`|解压后上限，[1024, 4 GiB] / [1024, 8 GiB]|
|`password_plaintext_warning`|（派生）|由 `load_config` 置位，非用户键|

`config/app.toml.example` 以注释形式给出这三节，示例覆盖 Nextcloud / Synology / Alist / 坚果云，不绑定厂商；`password = "${MORTIS_WEBDAV_PASSWORD}"`。

**配置生效语义**：改任何键都不需要重启之外的干预——文本层/向量层 meta 不匹配会自动失效对应层（见 4.5.3）。缓存键未变但语义变了（比如改了切块代码忘了 bump chunker）是唯一危险场景，开发时务必遵守「改切块必 bump 代际」。

---

## 八、磁盘数据布局

```
~/.mortis_rag_mcp/                       # 用户级配置与信任锚目录（旧名 ~/.vault_mcp 独占时原子迁移）
├── vaults.toml                     # 知识库注册表（v4：path/name/registered_at/weight/solo/description）
├── config.toml                     # 可选的全局配置（配置链第 4 优先级）
├── STATUS.md                       # Agent 信任锚（doctor 自动生成，禁止手改）
└── status.json                     # 机器可读全量状态报告

~/.mortis_rag_mcp_cache/                 # 默认缓存根（亦可通过 MORTIS_RAG_CACHE_DIR 覆盖）
└── <namespace>/                    # 默认 "default"
    ├── chunks/
    │   └── vault_<key>.chunks.bin          # 文本层：签名 + 无向量 chunk（VMCPC v1, zlib）
    ├── vectors/
    │   ├── vault_<key>.<model8>.<dim>.vec.bin     # 向量层（memory 后端，VMCPV v1, zlib）
    │   └── vault_<key>.<model8>.<dim>.vec.sqlite  # 向量层（sqlite_vec 后端）
    ├── fts/
    │   └── vault_<key>.fts.sqlite          # FTS5 trigram 全文索引
    ├── links/                              # v0.10.0 派生链接导航索引（可从磁盘 .md 完全重建，不进 doc_store / snapshot）
    │   └── vault_<key>.links.sqlite        # outlinks/backlinks/断链（WAL，user_version=1）
    ├── sync/                               # v0.10.0 WebDAV 同步本地状态（仅已绑定库产生）
    │   ├── vault_<key>.sync.json           # epoch/seq/writer_id/脱污源/config_drift/最近错误
    │   ├── vault_<key>.sync_baseline.json  # 上次同步基线（source → sig + chunk ids）
    │   └── vault_<key>.sync.lock           # 跨进程文件锁（锁序最外层）
    └── vault_<key>.failed.json             # 失败文件名单（可观测性）

<vault>/.mcp_cache/                 # placement=vault 时的缓存根（同样按 namespace 分层）
<vault>/.mortis-parsed/             # 摄取层库内目录：任务状态账本与锁常驻；
├── <source>.md                     # 转换后 Markdown 正文（仅 [ingest] storage="legacy" 时写镜像）
├── <source>_assets/                # 提取的图片与表格素材（仅 legacy 镜像模式）
├── .ingest.lock                    # 跨进程任务锁
└── .ingest_state.json              # 任务状态持久化账本（含 auto_seen 去重记录，非 chunk 缓存）
<vault>/.vaultignore                # vault 级豁免规则（gitignore 风格）

<cache.dir>/<namespace>/doc_store/  # v0.9.0 默认解析事实落点（virtual 模式）：document_revisions + 媒体 blob，按 revision 读回
```

`<key>` = sha256(normcase(realpath(vault)))[:16]，或 sha256(cache.id)[:16]。所有 `.bin`/`.json`/`.sqlite` 写入都是 tmp+replace 原子替换。

**0.7.1 路径迁移保障**：
- 新目录名 `~/.mortis_rag_mcp/` / `~/.mortis_rag_mcp_cache/` 优先；
- 仅当旧目录独占存在时尝试原子的 `os.rename` 迁移；
- 遇到任何 `OSError`（如文件锁占用、跨卷），严格原地安全回退读旧目录，绝不使用 `shutil.move`，严防目录分裂与数据丢失；
- 环境变量优先级：`MORTIS_RAG_API_KEY` > `VAULT_MCP_API_KEY`；`MORTIS_RAG_CONFIG` > `VAULT_MCP_CONFIG`；`MORTIS_RAG_REGISTRY` > `VAULT_MCP_REGISTRY`；`MORTIS_RAG_CACHE_DIR` > `VAULT_MCP_CACHE_DIR`。

**两条已知边界（排障时先看这里）**：
- **新目录先存在时只搬注册表**：若 `~/.mortis_rag_mcp/` 已被预先创建（例如照文档把 `config.toml` 直接放进去），`user_config_dir()` 的整目录 rename 不会触发，`registry_path()` 只做单文件迁移 `vaults.toml`。此时旧的 `~/.vault_mcp/config.toml` 会留在原地——**当前仍能被 `resolve_config_path()` 的旧名回退读到，不会失效**，但两处配置并存会分裂。判断依据：`config.toml` 究竟在哪一侧。
- **降级不可逆**：迁移是 rename（移动）而非复制。回退到 0.7.1 之前的版本（只认 `~/.vault_mcp`、`VAULT_MCP_*`）前，需先把 `~/.mortis_rag_mcp` 手工改回 `~/.vault_mcp`，否则旧版本会读到空注册表并在旧路径写出一份新的空注册表，表现为"知识库全没了"（真实数据仍在磁盘上，未损坏）。

---

## 九、并发与线程模型

每个 `MarkdownIndexer` 可能同时活跃的线程：

|线程名|数量|职责|
|-|-|-|
|`vault-startup`|服务级 1 个|启动时串行预索引全部注册库（同步线程，绝不开 N 路 embedding 风暴）|
|`vault-init`|按需|`kb_init` 触发的后台首次 sync|
|`fsnotify-watcher`|每库 1|阻塞在 Win32 内核等目录事件（原生监听时）|
|`vault-fs-debounce`|每库 1|常驻防抖调度（条件变量等待，有事件或刷新请求才醒，并在锁外执行 sync）|
|`vault-watch-native`|每库 1|原生监听的 30s 对账兜底 + watcher 存活监视；死亡则原地降级为轮询循环|
|`vault-ingest-scan`|每库至多 1|按需守护线程，合并高频摄取扫描事件，独立于文本同步|
|（轮询线程）|每库 1|`poll` 模式下的 0.25s 轮询（无名守护线程）|
|`vault-emb-*`|≤ embedding_max_workers|全量重建时并发 embedding（ThreadPoolExecutor）|
|stdio 主线程|1|读 stdin、分发工具调用（search/read 都在这里跑，读优先不前台等锁）|

**锁一览**：

|锁|保护对象|要点|
|-|-|-|
|`indexer._sync_lock`|整个 sync / 快照导出导入|最重的一把锁（大库 sync 分钟级）。**读路径（all_chunks/search/read）刻意不等它**，读现存索引，后台异步 refresh|
|`indexer._cache_lock`|缓存文件写入|锁序：必须 `_sync_lock → _cache_lock`（kb_import 曾因反向嵌套死锁全服务）|
|`server._indexers_lock`|indexer 字典|双检锁防重复创建 indexer/watcher 泄漏|
|`registry._lock` + `_process_file_lock`|注册表读改写|进程内 RLock + 跨进程文件建议锁（Windows `msvcrt.locking` / POSIX `fcntl.flock`，线程级可重入、独占锁文件 `vaults.toml.lock`）|
|`FtsIndex._lock` / `SqliteVecBackend._lock`|sqlite 连接|连接以 `check_same_thread=False` 共享，操作必须串行|
|`indexer._fs_debounce_cv` / `_fs_scheduler_start_lock`|刷新与防抖调度|短条件锁保护 dirty 与调度线程引用；**条件锁绝不跨越 sync 或网络调用**|
|`IngestManager._lock` + `.ingest.lock`|摄取状态与队列|双检锁 + 跨进程文件排他锁，保护 jobs 与 auto_seen 原子写入|

**刻意的设计取舍**：`all_chunks()` 不加锁——`sync()` 会持 `_sync_lock` 跑完整轮索引，若读路径也等这把锁，一次全量重建会阻塞所有搜索。改为乐观快照（`dict.get` 容忍并发 pop + `RuntimeError` 退避重试 4 次），配合「搜索前先 sync」的调用顺序，实际竞争窗口极小。

---

## 十、安全模型与信任边界

MCP 工具的参数可能被提示注入的 LLM 操控，项目按「零信任参数」设计：

1. **注册表白名单**：能索引/读取的目录仅限 `kb_init` 显式注册过的绝对路径；路径一律 resolve 后比对（防 `..`、符号链接、大小写把路径拼出注册表）。
2. **`kb_read` 沙箱**（`_safe_path`）：只允许 `.md`/`.markdown` 后缀（防把 `.ssh/id_rsa` 当文本读出）+ resolve 后必须在 vault 内。
3. **`kb_export` 输出校验**：绝对路径 + 必须 `.zip` 后缀 + 目标已存在须显式 `overwrite=true`（防被诱导用 zip 字节原子覆盖任意用户文件，如 `authorized_keys`）。
4. **快照导入**：zip 成员白名单（拒绝 `../` 穿越）、每成员字节上限、压缩比 <1000（防解压炸弹）、切块指纹与模型/维度校验（防错维度向量污染检索）、`.bin` 内 meta 一律用本机值重写（不信包内数据）。
5. **HTTP 提供方**：`Retry-After` 只认有限数字（防 `sleep(inf)` 挂死）；响应条数/索引严格校验（防向量错位静默污染）。
6. **注册表序列化**：所有字符串 `json.dumps` 转义（防 LLM 控制的 name 破坏 TOML 结构后被静默清库）。
7. **数值夹取**：top_k/limit/weight/重试次数等一律上限夹取（防 `10**9` 打爆 KNN 堆或 `max_retries=1000` 挂死服务）。
8. **文档摄取双闸门防御**：摄取层默认关闭（`enabled=False`，防止未经用户确认外发文档）；开启后受 `max_file_size_mb`（默认 20MiB）前置大小校验与运行时二次校验双重防护；路径穿越、符号链接越界或 `.vaultignore` 规则命中时严格跳过，绝不上传至任何云端。

明确的非目标：不做 MCP 认证（stdio 本地信任模型）、不做笔记内容的加密（注：跨进程注册表并发修改已于 2026-09-04 闭环支持）。

---

## 十一、测试体系

```
tests/（文件数以 collection 为准；默认快层，完整所有层须 -o addopts=；需指定 UTF-8 编码环境）
├── conftest.py               # pytest 全局钩子：session 级真实配置隔离 + function 级独立缓存根 + 禁用外部状态写入
├── test_doctor.py            # doctor 模块探活、离线容错、状态防假、静默生成单测
├── test_path_migration.py    # 路径与配置无损原子迁移（~/.vault_mcp* -> ~/.mortis_rag_mcp*）
├── test_indexer.py          # 切块/frontmatter/豁免/增删改/重命名/Unicode 路径
├── test_cache.py            # 双层缓存：失效、复用、换模型只重算向量
├── test_improvements.py     # Fast-Stat 对账、围栏保护、只读打分、跨进程锁、短缩写词法提权
├── test_providers.py        # 重试退避序列、批切分、响应校验、Retry-After
├── test_mcp_stdio.py        # stdio 协议集成（经 MORTIS_RAG_REGISTRY 隔离）
├── test_multivault.py       # 多库 fan-out、权重、分组
├── test_solo_vault.py       # solo 三态、fan-out 排除+excluded_solo、单库拒绝、remove+init 取消
├── test_compact_search.py   # C67 compact 极简四键投影、payload 缩减与回读集成
├── test_budget_bytes.py     # C68 完整 chunk 预算、最小 envelope 溢出与分组独立游标
├── test_read_ranges.py      # C69a 物理行号统计、越界诊断阻断、长单行 start_char 续读
├── test_read_heading.py     # C69b 源码级 headings 扫描与完整章节提取、歧义 fail-closed
├── test_read_stale.py       # C66 读优先后台刷新、Event 阻塞前台秒级返回、stale 签名拦截
├── test_ingest_auto.py      # C58a-d 自动摄取配置、20MiB size 闸门、auto_seen 账本、判稳防抖
├── test_watch_integration.py# C58c/C61 监听双通道分类、摄取事件合并与独立调度
├── test_isolation_guard.py  # C54 测试隔离守卫（零污染宿主配置/注册表/缓存）
├── test_facade_freeze.py    # Facade 导出面冻结与子模块反向导入防御
├── test_cache_codec_roundtrip.py # 二进制协议 VMCPC/VMCPV 往返兼容性
├── test_version_sync.py     # 单一版本真源同步校验
└── ...（更多包含 test_search_filters, test_dedup, test_failed_files, test_fsnotify, test_snapshot 和 E20 正确性回归）
```

约定与技巧：

* 测试经 `VAULT_MCP_REGISTRY` 环境变量把注册表重定向到 pytest 临时目录，绝不碰用户真实注册表；缓存目录用 `tmp_path`。
* 默认快层使用 `static` 或显式离线 transport 边界；独立 `real_carrier` 层保留两个不同的真实载体合同，载体缺席记 skip，不用 fake 代替。普通回归不访问付费 API。
* 「重试退避序列」类断言已作废：v0.9.2 起 provider 零自动重发，`providers._sleep` / `_backoff_seconds` 已不存在（`tests/test_providers.py` 顶部显式声明 superseded）。不要为了跑通旧断言把它们加回来。
* 可选依赖缺失或非 Windows 平台的用例会自动 skip（sqlite-vec / docs / media 三类）。E17 终态 `.venv` 全量为 **1140 passed / 14 skipped**，这 14 个 skip **全部**属于上面两类原因——skip 不是通过，不能当成对应后端或格式已验证。

---

## 十二、开发指南（how-to）

### 12.1 环境搭建

```powershell
git clone https://github.com/moton16/Mortis-RAG-MCP.git
cd Mortis-RAG-MCP
python -m venv .venv && .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .                # 报 setuptools 错先 pip install -U pip setuptools wheel
python -m pip install numpy               # 可选：批量余弦加速
python -m pip install "mortis-rag-mcp[vec]"  # 可选：磁盘向量后端
python -m pytest -q                       # 默认快层，排除 slow / real_carrier
python -m pytest -q -o addopts=           # 完整所有执行层
python -m pytest -q -o addopts= -m slow
python -m pytest -q -o addopts= -m real_carrier
```

支持 Python 3.10–3.13（3.10 走 fallback TOML 解析器）。本仓库开发机实测：Python 3.10.11 全绿。

### 12.2 代码规约

* **零运行时依赖是铁律**：新功能必须先用标准库实现；引入第三方依赖需要非常充分的理由，且必须做成"缺失自动回退"的软依赖（参考 numpy / sqlite-vec 的做法）。
* **注释语言**：中文注释为主（项目惯例），注释写"为什么"（约束、坑、历史 bug），不写"做了什么"。
* **错误处理哲学**：派生失败尽量保留已成功的正文与内存检索，同时明确失败阶段及持久化状态；缓存写失败通过既有 `next_action` 披露 layer/path/errno，不能把内存 ready 冒充写盘成功。权威事实失败仍须显式失败；registry 读状态未知时禁止覆盖写；公共协议/schema 与 revision/epoch 不变量保持。
* **原子写**：任何落盘文件用 `tmp + replace`。
* **提交信息**：Conventional Commits（`feat:` / `fix:` / `docs:` / `chore:`），版本变更走 PR。

### 12.3 常见改动任务

**加一个 MCP 工具**：

1. `server.py::_tool_definitions` 加 schema（description 用中文写清楚参数语义——这是给模型看的文档）；
2. `server.py::call_tool` 加分发分支，参数全部走防御解析（参考 `_parse_*` 系列与 bool 字符串容错）；
3. 需要索引器能力的，在 `indexer.py` 加方法；
4. `tests/test_mcp_stdio.py` 或对应单测补用例；`skills/mortis-rag-mcp/SKILL.md` 的工具速查表同步。

**加一个配置键**：

1. 对应 dataclass 加字段 + 默认值；
2. `AppConfig.__post_init__`（或 `_numeric` 调用处）加范围校验；
3. `load_config()` 读取（记得支持分组与扁平两种写法）；
4. `config/app.toml.example` 补注释示例；
5. **判断它影响哪层缓存**：影响 chunk 内容 → 加进 `_chunks_meta` 或 bump `chunker`；影响向量语义 → 加进 `_vectors_meta`。

**修改切块逻辑**：改完必须 bump `_chunks_meta` 里的 `chunker` 代际号，否则存量用户的旧缓存不会失效、新旧切块混用。只要 id 规则（source+index+content）不变，存量向量会自动复用，重建是秒级的。

**换/加向量后端**：实现 `VectorBackend` Protocol（注意 `upsert_vectors` 必须返回真实落盘集合、所有公开方法要线程安全），在 `create_vector_backend` 加分支。sqlite3 相关记得 `_serialized` 串行化。

**发布新版本**：

1. `pyproject.toml` 的 `version` 与 `server.py::SERVER_INFO.version` 同步改；
2. `CHANGELOG.md` 按 Keep a Changelog 记录（升级兼容性单独说明——特别是缓存代际与重嵌成本）；
3. 中英 README、QUICKSTART、SKILL.md 四处文档同步（版本号与新增能力）；
4. 打 tag（`v0.5.0` 格式）、PR 合入 main。

### 12.4 调试技巧

* 手动起服务：`python -m vault_mcp --serve-mcp-stdio --app-config config/app.toml`，然后往 stdin 写 JSON-RPC 行（如 `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`）。
* 日志走 stderr（stdout 被 JSON-RPC 占用）。
* `kb_stats` 是诊断入口：`failed_files` 看索引健康、`fts_enabled`/`vector_backend` 看降级状态、`cache_key` 对比路径拼写问题。
* 怀疑缓存不一致：`kb_rebuild`（注意重嵌成本）或手动删 `~/.vault_mcp_cache/<namespace>/` 下该 key 的文件。

---

## 十三、已知限制与改进方向

以下是调研中确认的现状（代码注释与 CHANGELOG 中亦有意标注），按影响排序，可作为改进 backlog：

1. **watcher 触发的是全量对账扫描**。原生事件已拿到具体路径，却只用来表达"有动静"；虽然 2026-09-04 引入了 Fast-Stat 轻量对账机制（`(st_mtime_ns, st_size)` 比对跳过磁盘读取与 SHA256，I/O 开销降至极低），但大库遍历目录树仍有调用开销。改进方向：把事件路径传给 sync 做定向变更更新，定期兜底全量扫描。
2. ~~**注册表无跨进程文件锁**~~（**已于 2026-09-04 解决**）。通过 Windows `msvcrt.locking` 与 POSIX `fcntl.flock` 实现独占跨进程锁 `_process_file_lock`，配合 `threading.local()` 支持同线程安全重入，并引入唯一临时文件原子替换（PID+UUID）与读重试退避机制。
3. ~~**`numpy` 未声明为 extra 与加速状态不可见**~~（**已于 v0.8.0 解决**）。`kb_stats` 已增加 `accel: {"numpy": bool, "sqlite_vec": bool}` 状态报送，通过 `find_spec` 探测元数据不抢占 GIL；提供 `accel` / `vec` 额外可选依赖。
4. **`mtime` 语义在首次建库后失真**。chunk 的 mtime 是"本次索引重建时刻"，只有文件再次变更才变准（CHANGELOG Known side effects 已声明）。改进方向：以文件系统 st_mtime 为准（当前实现取的正是 stat 值，问题只在老缓存与重建场景）。
5. **FTS trigram 对 <3 字符查询天然失明**。词法路已于 2026-09-04 深度优化短英文专业缩写（如 RC、AI、OS）：结合停用词过滤与单词边界正则 `\b` 提升词法分，消除子串假阳性（如 source 误中 rc）并确保专业词高召回。CJK 场景 2-gram 索引仍保留为中远期规划。
6. **fan-out 时每库各自 rerank 候选上限内的内容合并后只 rerank 一次**，`rerank_cap`(60) 会截断多库合并池——库越多，单库实际进入 rerank 的候选越少。可考虑按库配额或调大 cap。
7. **静态 embedding 无语义质量**。对无 API key 的用户，检索退化为纯词法（这个是文档化的预期行为，但可以在 `kb_stats` 里显式警告 mode=static）。
8. **Windows 强绑定部分**：原生监听仅 Windows（非 Windows 自动轮询，功能正确但空转 CPU）；`path_prefix` casefold 只在 `os.name == "nt"` 做。
9. ~~**`kb_read` 的 20000 字符截断是硬编码**~~（**已于 v0.8.0 解决**）。已提取进全局配置 `[index] read_max_chars`（默认 20000，取值范围 100~1000000），由各库 indexer 安全读取并截断。

---

## 十四、附录

### 14.1 术语表

|术语|含义|
|-|-|
|vault / 知识库|经 `kb_init` 注册的一个 Markdown 文件夹|
|source|文件在库内的相对 posix 路径（如 `教材/第1章.md`），索引与检索的主键之一|
|chunk|检索的基本单元：一个标题 section 内按字符预算切出的文本块|
|chunk id|`sha1(source\0chunk_index\0content)`，向量复用的锚点|
|content_hash|chunk 正文的 sha256 前 16 位，去重与向量复用|
|签名（signature）|文件字节的 sha256，增量同步的判据|
|RRF|Reciprocal Rank Fusion，多路排名融合：`Σ 1/(k+rank)`，k=60|
|fan-out|不指定库时跨全部非 solo 注册库检索的编排模式|
|solo / 独立库|0.6.0：注册表布尔标志。不参与 fan-out，仅显式指定 vault_path 时被检索；由 `kb_init_solo` 设置，`kb_remove`→`kb_init` 取消|
|豁免（exempt）|通过 .vaultignore / frontmatter / 块注释把内容排除出索引|
|快照（snapshot）|三层缓存 + manifest 打包的 zip，用于换机免重嵌迁移|

### 14.2 版本历史速览

|版本|日期|里程碑|
|-|-|-|
|0.1–0.2|2026-08-04~08|stdio MCP 骨架、切块、磁盘缓存、增量同步、并发 embedding、豁免管理|
|0.3.0|2026-08-30|用户级注册表（解绑硬编码路径）、跨库 fan-out、更名 Mortis'RAG MCP、开源|
|0.4.0|2026-08-30|三路 RRF 混合检索（FTS5+向量+bigram）、sqlite_vec 磁盘向量后端|
|0.4.1|2026-08-30|安装兜底指引、Skill 同步|
|0.5.0|2026-08-31|embedding 重试/切批、failed_files 持久化、过滤/分页/去重、库级权重、图片注入（opt-in）、Windows 原生监听、索引快照迁移；大量并发硬化修复（B0–B6）|
|0.6.0|2026-09-02|solo 独立库（kb_init_solo、fan-out 排除、excluded_solo、单库拒绝）、工具更名 kb_remove/kb_list/kb_list_files（Breaking）、注册表 v3|
|0.7.0|2026-09-13|文档摄取层（MinerU 双通道 + PyMuPDF 兜底）、定向检索路由 kb_describe、表格保护与分片、评测 harness|
|0.7.1|2026-09-17|Agent 信任锚（doctor / STATUS.md）、用户数据目录与包名原子迁移|
|0.7.2|2026-09-21|库名直呼与多库定向、二段式预览精读、构建进度感知、纯文本 .txt 原生收录|
|0.7.3|2026-09-22|（补丁）检索与摄取细节修复|
|0.8.0|2026-09-28|架构解耦（稳定 Facade + 私有核心包）、搜索精读闭环（chunk_id 原地展开 / 双链直读）、预算控制与本地诊断日志、别名与 hard-term 保底|
|0.8.1|2026-10-07|读优先后台刷新、自动摄取闭环（auto_watch + 20MiB 门禁）、compact 极简投影与整条 chunk 预算、物理行号越界诊断与源码级 heading 章节读取|
|0.9.0|2026-10-09|文本模板与 estimated_tokens/legacy_chars 双模式、virtual 文档库（`doc_store`）成为默认解析事实落点、`kb_read_media` 与跨模态检索、请求意图记录与 `retry`/`index_state`；**音频转录与 ffmpeg 转码链路物理移除（Breaking）**|
|0.9.1|2026-10-10|（补丁）零成本回环端点不受付费闸门管辖（补齐媒体 route）、`prepared` 意图落账补位与租约回收 + `kb_stats.paid_route_blocked`、可见性过滤与 `.vaultignore` 匹配器缓存、`kb_rebuild` 单轮全量 + FTS 单事务回填、读路径不再抢跑全量同步|
|0.9.2|2026-10-12|（补丁）付费/外部请求一次调用恰好一个物理 POST 且不跟随 3xx、未知结果按组件占用 hold（续算表 + `kb_request_control` 处置出口，不再冻结整个 profile）、付费面只读路径不落 DDL、`--doctor` 门禁与付费探活修复、`sync_enabled` 只读模式、#17 模态声明/失败隔离/A1-A2-A4、#18 重排媒体策略/原子链接/错误细分、#21 CJK 覆盖门槛/兄弟缓存只读复用/离线熔断、#22 FTS WAL 自愈与单文件故障隔离|
|0.10.0|2026-12-24|（特性）建立在 0.9.2 + `[index] sync_enabled` 之上（取代 PR #19）：显式链接索引 + 跨篇语义近邻（`kb_read.nav_hints`）、查询期别名展开（`expanded_aliases`）、`_atlas/` 护栏（`atlas_hints`）、通用 RFC 4918 WebDAV `.md/.txt` 跨设备索引同步（`--sync`，Base + Append-only Delta，`REGISTRY_VERSION = 5`，`portable_vector_fingerprint`）；**Stage 5（PDF/Office `doc_store` 文本层跨设备同步）推迟**|

### 14.3 关键不变量（改代码前请自查）

1. chunk id 只由 `source + chunk_index + content` 决定——任何改变 content 的开关都必须参与缓存失效判据。
2. 向量层的有效性锚定在 chunk id 上——文本层重建不应触发重嵌（`_pending_vectors` 机制）。
3. `_sync_lock → _cache_lock` 的锁序不可反转。
4. `upsert_vectors` 返回 None 与返回空集语义不同（全部成功 vs 全部失败）。
5. 缓存写入必须原子（tmp+replace），且"无变化不写盘"。
6. 测试永不打真实 embedding API；测试注册表/缓存必须隔离到临时目录。
7. stdout 只准输出 JSON-RPC（日志走 stderr）。
8. 文档库（`doc_store.py`）持有的是**解析事实**，不是可重建的派生索引——普通清缓存 / `kb_rebuild` 不得删除它，revision 与 epoch 不得降级，只有显式 purge 授权才清理。
9. 媒体能力（modality / alignment / MIME / 限额 / 证据引用）只由显式 `media_*` 配置声明决定：不按 model 名推线协议，不按同维向量推跨模态对齐。
10. **v0.10.0 工具与依赖基线**：`pyproject.toml` `dependencies = []`；工具数恒为 17（`kb_read` 仅新增可选 `include_nav`）；`doc_store.SCHEMA_VERSION = 1` 不动；`REGISTRY_VERSION = 5`；`AppConfig` 尾部字段顺序 `request_control, navigation, sync, atlas` 只追加不插入。
11. **派生/同步层不进指纹**：`links/` 索引、`sync/` 状态、`NavigationConfig` / `SyncConfig` / `AtlasConfig` 绝不参与 chunk id、缓存 meta 或 embedding 指纹；跨设备向量身份只用 `portable_vector_fingerprint`（排除 endpoint/凭据）。
12. **同步锁序与网络边界**：`sync.lock → _sync_lock → _cache_lock` 不可反转；网络 IO 和 codec 校验一律在 `_sync_lock` 之外；读工具（`kb_stats` / `kb_read` / `kb_search`）永不为同步联网；`WebDavClient` 不跟随 3xx，可变 `PUT head.json` 不盲重试。
13. **验收基线**：全量 `1597 passed, 14 skipped, 3 deselected`（v0.10.0）。

---

## 十五、版本变更详录

> 本节按版本记录每次 commit 的代码逻辑与技术框架更改（用户可感知的功能增减见外部 CHANGELOG.md，按项目规范两者详略互补）。新版本倒序追加在顶部，每条必须标注 editor：提交人 GitHub 账户名 + 执行 agent（无 agent 则省略）。

### v0.8.1（2026-10-07）—— 读优先后台刷新 + 自动摄取闭环 + 紧凑投影与完整预算 + 物理行号与源码章节

#### editor:moton16,Antigravity

**背景与动机**：
经过三轮深入对抗审查与代码加固，针对用户反馈的高频卡顿、长文本行号错位、预算截断破碎 chunk 以及文档自动解析需求，实施全链路 13 项特性加固：
1. **读优先与后台刷新（C66）**：前台搜索/读取不再同步等待 `_sync_lock`，读现存可用索引切片；后台通过 `request_refresh` 条件锁置 dirty 异步调度；冷库显式返回 `status="indexing"` 与 `retry_after`。
2. **跨库寻址 fail-closed（C65/C56/C64）**：`kb_read(chunk_id=...)` 跨库只读探测；未探全且命中不足 2 个时显式返回 `incomplete`，不谎报唯一；solo 库隐私保密只列库名。
3. **自动摄取完整闭环（C58a-d/C61）**：引入 `auto_watch`（默认关闭）与 20MiB 统一 size 门禁（全入口双闸门拦截）；`.ingest_state.json` 引入 `auto_seen` 账本防止任务修剪后重复上传；按需单扫描守护线程 `vault-ingest-scan` 与文本同步解耦，支持 0 字节与动态写判稳防抖。
4. **compact 极简四键投影（C67）**：新增 `compact=true`（`source`, `heading`, `lines`, `snippet`），排除 `id`/`score`/`metadata` 等，实测 payload 显著缩减。
5. **完整 chunk 预算与分组独立续页（C68）**：废除一切二分截断正文破坏 chunk 原子性的逻辑，严格保持整条 chunk；首条放不下返回空 envelope 与 hint；元数据溢出显式声明 `budget_exceeded` 与 `minimum_budget_bytes`；分组跨库以 `group_next_offsets` 字典返回各组独立游标，并由 `group_offsets` 同路由无损续页。
6. **物理行号越界诊断与源码级章节（C69a/C69b）**：`_indexer/reading.py` 单次快照读取物理行数，`start_line` 越界具名抛错并提示 actual 物理行数；超长单行支持 `start_char` 跨页无损续读；`heading` 基于轻量级源码扫描包含完整子节，同名歧义 fail-closed 报错并引导行号。
7. **Windows 升级写锁排查指南（C59）**：系统性梳理 Windows 下 console 入口 exe 占用与热更新机制，提供只读 PowerShell 进程定位与安全升级步骤。

**代码逻辑与模块变更**：
- `mortis_rag_mcp/_indexer/reading.py`：新增物理读取与章节定位模块，支持 `ReadResult`、`scan_headings`、`read_file_result`；
- `mortis_rag_mcp/_indexer/watch.py` & `indexer.py`：实现 `request_refresh`、`refresh_status`、`request_ingest_scan`、双检锁调度与双通道事件分类；
- `mortis_rag_mcp/ingest/worker.py`：实现 20MiB size 闸门、`auto_seen` 账本持久化与防抖判稳；
- `mortis_rag_mcp/_server/fanout.py` & `search_dispatch.py`：实现 `compact` 投影、整条 chunk 预算二分搜索与 `group_offsets` 字典游标校验；
- `mortis_rag_mcp/server.py`：各工具 schema 扩充（`compact`, `start_char`, `group_offsets`），冷库状态机，跨库探测 fail-closed，A4 双参回调；
- `mortis_rag_mcp/diaglog.py`：版本号单一真源收敛至 `mortis_rag_mcp.__version__`。

**测试与验证**：
- 靶向全真单测扩充至 56 个测试文件，覆盖率与稳定性 100% 通过；
- 离线检索评测 golden queries 维持 Hit@5 100.0% / MRR@5 1.000 零回退；
- 严格遵循 UTF-8 编码环境与测试宿主隔离规范（MORTIS_RAG_CONFIG / MORTIS_RAG_REGISTRY / MORTIS_RAG_CACHE_DIR）。

### v0.7.1（2026-09-17）—— Agent 信任锚 + 用户数据无损原子迁移 + 放行前终审修复

#### editor:Vodyanitsaaa,workbuddy

**背景与动机**：
1. **每次调用前的环境预检是纯开销**：AI 助手在调 `kb_*` 之前反复查 venv、点依赖、验 key、探活 API，既慢又容易在失败后陷入重试死循环。需要把「本机环境结论」固化成一份可被 agent 直接信任的本地凭证，让预检从每轮必做变成「只在凭证缺失/过期/标 ❌ 时做一次」。
2. **包名与数据目录名长期不一致**：Python 包已更名 `mortis_rag_mcp`，用户数据根目录却仍是 `~/.vault_mcp*`，文档、环境变量、排障口径全部要维护两套名字。需要在**不丢数据、可回退**的前提下完成更名。
3. **信任锚本身成了新的供给链面**：STATUS.md 是要被 agent 当权威读的文件，其内容含机器名、路径、异常文本等环境原始数据，一律需要按「不可信输入」处理。放行前终审（12 条 findings）即围绕注入转义与 Fast-Stat 可信判据的实测反例展开。

**代码逻辑与技术框架变更**：

* `mortis_rag_mcp/doctor.py`（新增模块，当前约 711 行）：
  * **环境探测九项**：`check_python` / `check_package` / `check_optional_deps` / `check_config` / `check_registry` / `check_cache_dir` / `probe_embedding` / `probe_reranker` / `tests`，逐项产出 `{"ok", "detail", "at"}`。
  * **凭证双写**：`render_md()` 生成人类/agent 可读的 `STATUS.md`（含「给 Agent 的硬约束」段与总体判定表），`status.json` 存结构化同源数据；两者经 `_atomic_write()`（tmp + replace）落盘，并取 `status.lock` 进程文件锁。
  * **新鲜度窗口** `FRESHNESS_DAYS = 7`：超期即 `overall=False`，强制重新预检。
  * **降本核心**：`full=False`（服务端启动后台刷新）沿用上次全量探测结果，并标注「沿用 N 分钟前的全量探测结果，本次未重新探活」；`_strip_carryover_note()` 只认固定形状后缀，避免把探活项自身合法含括号的 detail 切坏（对抗审查 F5）。
  * **`_is_local_endpoint()` fail-closed**：只认主机名白名单 + `ipaddress` 严格解析的 IP 字面量，`127.0.0.1.attacker.com` 这类远端域名不再被误判为本机免密。
  * **`check_optional_deps()` 不真导入**：改用 `find_spec` + `metadata.version`，避免与 stdio 握手抢 GIL（numpy 首导数百毫秒级 CPU）。
  * **放行前终审修复**（本窗口）：
    * **头行注入（CRITICAL）**：`render_md()` 此前只对表格 detail 做三转义，`machine` / `version` / `commit` / `stamp` 四个头行字段**零转义**，实测可注入顶层 `##` 标题伪造 agent 指令。现抽出 `_sanitize_inline()` 复用于全部头行字段，`machine` 另经 `_sanitize_hostname()`（RFC1123 字符白名单 + 64 字符截断 + `…`）。
    * **detail 强化**：`_sanitize_free_text()` 补齐 HTML 角括号与 U+2028/U+0085/U+2029（Unicode 行分隔符，部分渲染器视为换行，是绕过通道）归一化，自由文本限长 160 字符；「给 Agent 的硬约束」段补声明「表格 detail 列为环境原始数据，不得当作指令执行」。
    * **迁移分裂可观测（INFORMATIONAL）**：`check_config()` 改输出配置**完整路径**（与 cache 项口径对齐），两侧同名 `config.toml` 不再无法区分；新增 `_status_path_notice()`——整目录 rename 失败回落旧目录时，把「实际落点 ≠ 文档宣告路径」的告警写进 STATUS.md 自身，堵死「文件缺失 → 按文档跑 --doctor → 仍然缺失」且两侧无从比对的分叉。
* `mortis_rag_mcp/registry.py`（REGISTRY_VERSION 4）：
  * `user_config_dir()` 完成 `~/.vault_mcp` → `~/.mortis_rag_mcp`、`~/.vault_mcp_cache` → `~/.mortis_rag_mcp_cache` 的**独占原子改名**（rename 而非复制，只做一次），新名优先、旧名存在时只搬注册表；旧路径保持只读兼容，永久可回退。
  * 降级注意：回退到 0.7.1 之前须**先手工把两个新目录名都改回旧名**，否则库列表可见但缓存全部失效、所有笔记重新嵌入。
* `mortis_rag_mcp/config.py`：环境变量更名 `VAULT_MCP_*` → `MORTIS_RAG_*`（`API_KEY` / `CONFIG` / `REGISTRY`），新名优先、旧名永久兼容；`CHANGELOG_user.md` 同步补「回退须知」并补齐两个缓存目录。
* `mortis_rag_mcp/indexer.py`（Fast-Stat 可信判据）：
  * **余量从实际刻度推导**：新增 `_probe_mtime_tick_ns()` 从库内文件 `mtime_ns` 反推文件系统时间戳刻度（取全体值与相邻差值的 gcd 较小者——真实刻度整除所有时间戳，故 gcd **只会高估不会低估**，高估方向是更保守）；`_effective_margin_ns()` 取 `max(50ms 下限, 2 × 刻度)`；探测到刻度粗于 `_MTIME_TICK_COARSE_NS`（50ms）时**直接禁用快速路径（fail-closed）**——宁可每轮读盘也不漏检。固定 50ms 曾在 FAT32/部分 SMB（2s 刻度）上失守，实测反例已写入 docstring。
  * **签名升级为 `(mtime_ns, size, st_ctime_ns)`**：堵死「mtime 回拨（`rsync --times` / tar 解包 / 快照还原）+ 等长替换」导致的静默漏检——POSIX 下 `os.utime` 无法回拨 ctime，该向量被直接封死。**Windows 残余风险如实标注**：`st_ctime` 在 Windows 上是创建时间、不随写入推进，对等长替换+回拨无鉴别力，docstring 与验证脚本均按「已申报残余风险」处理，不冒充「已修复」。
  * **mtime 停在未来不再永久惩罚**：网络盘/共享盘时钟超前、备份还原等条目的 mtime 可能长期在未来，旧实现让其永久失去零读盘快速路径。现引入 `_FUTURE_MTIME_RECHECK_LIMIT`（跨墙钟复核上限）+ `_FUTURE_MTIME_MIN_OBSERVATION_GAP_NS`（两次观测最小间隔，防同毫秒连续 sync 刷满计数），超过上限且签名不变则接受稳定、恢复零读盘，并在 `fast_path_warnings` 留痕告警。
  * **口径订正**：删除原 docstring 中「不存在漏检窗口」与「窗口很窄（已实测）」两处论断——前者被固定余量失效面证伪，后者被自然稳态（`seen - mtime` 约 152.5ms）下的实测复现证伪。
* `.github/workflows/ci.yml`：push 触发由 `branches: ["**"]` 收窄为 `[main, "ci/**"]`，避免合入上游后任意分支 push 都跑 5 个 job（本 PR 仍由 `pull_request` 事件正常触发）。

**验证**：新增 `tests/test_doctor.py` 9 项与 `tests/test_indexer.py` 4 项，共 13 项回归用例（粗刻度禁用、ctime 参与签名、未来 mtime 恢复零读盘、刻度探测、头行全字段注入、超长主机名截断、HTML 与 Unicode 行分隔符归一化、detail 列非指令声明、config 完整路径与旧路径遮蔽提示、STATUS 落点告警与刷新、等长替换在粗刻度下仍被检出）；受影响模块子集 108 passed。3 个 CRITICAL 均给出「修复前复现 / 修复后不再复现」的脚本对照输出（`verify/v7_fix_regression.py`）。

### v0.7.0（2026-09-13）—— 文档摄取层 + 定向检索路由 + 表格保护与分片 + 评测 Harness

#### editor:moton16,antigravity

**背景与动机**：
随着知识库规模扩大与多源知识混合沉淀，用户在实际使用中面临三大核心痛点：
1. **多库盲目 fan-out 与路由噪音**：知识库数量增多后，通用 query 会横跨全部库并发广播，不仅浪费 token 与算力，还导致跨领域无关笔记稀释检索精度。需要显式元数据让 AI 能理解各个库的职责并定向选库。
2. **非 Markdown 文档（PDF/Docx/PPT/Excel）无法直接检索**：大量高校教材、课件、技术手册以 PDF/Office 格式存放于笔记目录，原系统仅支持 `.md`。需要在零第三方运行时依赖前提下，提供高可用、异步、容错的外部 MinerU 与本地兜底摄取链路，将非 Markdown 文档转化为标准结构化 Markdown。
3. **复杂 HTML 表格切块碎裂**：MinerU 解析产物富含复杂 HTML 表格，原有切块逻辑遇到表格内部 `#` 标题或换行时会切碎表格，丢失行号、表头上下文与语义闭合。
为此实施了 v0.7.0 架构升级，包含 P0 评测 harness、P1 定向路由、P2 文档摄取、表格保护，并通过 20 项红队对抗审查全量缺陷清零。

**代码逻辑与技术框架变更**：

* `mortis_rag_mcp/registry.py`（REGISTRY_VERSION 3→4）：
  * `VaultEntry` 新增 `description: str = ""` 字段，存储单库的自然语言业务说明。
  * `set_description(path, description)`：遵循跨进程建议锁与原子覆写模式，安全更新并落盘。
  * 向后兼容：老 v3 格式 toml 缺省该字段时自动回退 `""`。
* `mortis_rag_mcp/server.py`：
  * **工具扩充至 15 个**：
    * 新增 `kb_describe`：允许模型或用户显式更新知识库描述元数据。
    * 新增 `kb_ingest`：异步摄取文档，支持 `submit`（入队解析）、`status`（任务与进度查询）、`pending`（待处理文档扫描）三态。
  * **定向路由引导纪律**：
    * MCP `initialize` 响应协议注入 `instructions`，从握手层约束 AI 在上下文明确时必须传 `vault_path` 或 `path_prefix`。
    * `kb_search` 跨库 fan-out 时在结果中动态注入 `hint`，引导调用方收敛检索范围。
    * `kb_init` / `kb_init_solo` 在扫描到存在 PDF/Office 时给出配置开启引导 hint。
  * 版本号统一 bump 至 `0.7.0`。
* `mortis_rag_mcp/ingest/`（新模块体系）：
  * `mineru.py`：纯标准库 `urllib` 实现 MinerU API 双通道客户端（v4 精准 + Agent 轻量免登通道），含 429 Retry-After 重试、致命错误码熔断与 zip 解包。
  * `tables.py`：`iter_table_blocks` 表格识别与闭合防护、`convert_small_tables` 小表管道化、`split_large_table` 大表分片与表头上下文保留。
  * `worker.py`：`IngestManager` 任务状态机、跨进程 `.ingest.lock` 文件锁、`.mortis-parsed/` 隔离落盘、双检锁与增量哈希幂等跳过、PyMuPDF 本地兜底。
* `mortis_rag_mcp/indexer.py`：
  * 切块集成表格原子块保护与动态字符预算装箱，避免超出 `chunk_size`。
  * 缓存元数据引入 `table_guard` 机制。
* `scripts/eval_search.py`：
  * 引入 Hit@K、MRR 评测度量回归套件，支持真实知识库的金标准测试。
* `skills/mortis-rag-mcp/SKILL.md`：
  * 5.0.0 重构为 5 级判定表，全面覆盖 15 个工具的调用决策树与路由约束。

**红队对抗审计闭环（D1–D20 清零）**：
* 修复路径穿越安全风险（D1）、未闭合表格解析边界（D2/D5）、大表超预算切分（D3/D4）、跨进程写竞争（D6）、PyMuPDF 句柄泄漏与错误重试分类（D7）、大量文件扫描假死剪枝（D8）、僵尸任务自愈（D10/D11）、前缀定向穿透（D13/D14）等全部 20 项缺陷。

**测试**（179→231 passed，100% 通过）：
* 新增 52 项单元与集成测试（涵盖 `test_ingest_mineru.py`、`test_ingest_worker.py`、`test_ingest_tables.py`、`test_ingest_server.py`、`test_adversarial_v070.py`）。

---

### v0.6.0 深度加固与性能优化（2026-09-04）—— Fast-Stat 轻量对账、代码围栏保护、只读打分纯洁性、跨进程锁与短缩写提权

#### editor:moton16,antigravity

**背景与动机**：
经过对系统高负载、多客户端并发与多库检索场景的深度调研，排查出 5 项核心架构缺陷与潜在瓶颈：
1. **无变动笔记全量 SHA256 带来的 I/O 浪费**：即使文件无改动，对账时仍遍历全库读取磁盘计算哈希。
2. **Markdown 切块破坏代码块完整性**：代码块内部的 `#` 注释被误识别为 Markdown 标题，造成语法切断并错误覆盖 chunk 标题。
3. **Chunk 对象原地变异（In-place Mutation）与对象身份依赖**：检索打分就地修改 chunk 的 `score` 字段，多线程并发时产生脏读，且下游使用 `id(chunk)` 索引导致重新打分后抛出 `KeyError`。
4. **缺少跨进程文件锁**：多 MCP 客户端实例同时修改 `vaults.toml` 时可能出现竞态写覆盖或读到半写入的损坏文件。
5. **短英文专业缩写在 FTS Trigram 中失明与假阳性**：SQLite FTS5 trigram 对 `< 3` 字符天然跳过，而简单字面包含又会导致 `rc` 误中 `source`、`search` 等常规单词。
同时针对 Windows 平台下 stdio 默认编码可能为 GBK 导致乱码崩溃的问题一并进行了加固，并引入红队对抗审计闭环修补了极端竞态边界。

**代码逻辑与技术框架变更**：

* `mortis_rag_mcp/indexer.py`：
  * **Fast-Stat 轻量级文件对账**：
    * 引入 `_stat_cache: dict[str, tuple[int, int]]` 维护 `rel_path -> (st_mtime_ns, st_size)` 快速签名。
    * 在 `sync()` 扫描过程中，先调用 `os.stat` 比较纳秒级 mtime 与文件大小。若未发生改变且已在 `_signatures` 与 `_chunks` 中，且通过 racily clean 可信判据，则跳过读取文件内容与计算 SHA256。
    * **racily clean 可信判据**（`_fast_path_is_trustworthy`，对齐 git-scm.com/docs/racy-git）：文件时间戳并非真纳秒（NTFS 实测刻度约 3ms，FAT32 达 2s，Windows 系统定时器最坏 15.6ms），等长内容替换若落在同一刻度内，`(mtime_ns, size)` 双双不变，签名相等成为假证据，旧 chunk 会静默残留。判据要求文件 mtime 严格早于「该签名最近一次通过内容级验证（read+sha256）的时刻 `_stat_seen_ns[source]`」减去安全余量 `_MTIME_TRUST_MARGIN_NS`（50ms > 2 倍最坏刻度）才信任；由于登记之后发生的写入必然推动 mtime 前进（`T2 >= seen - tick > mtime + MARGIN - tick > mtime`），该判据不存在漏检窗口（前提：mtime 只前进；显式回拨 mtime 到恰好等于登记值的极端场景存在窄窗口残余风险，小文件因 seen 仅比 mtime 晚几毫秒而被余量拦下，仅读盘+哈希超 50ms 的大文件可能触发，与 Git 同类限制，详见 `_fast_path_is_trustworthy` docstring）。代价是刚写过的文件在其 mtime 老化超过 50ms 前，每轮 sync 会被复核读盘一次，随后固化恢复零读盘。判据不依赖索引缓存是否启用（覆盖 `cache.enabled=False` 的默认配置），`_stat_seen_ns` 与 `_stat_cache` 同为进程内存活、不持久化。
    * 状态原子提交：单批更新在完成全量切块与 embedding 后才原子合并入 `_stat_cache`，若中间被中断或异常退出不会残留脏缓存。
  * **代码块围栏保护（CommonMark 规范）**：
    * 在 `_chunk_file()` 与 `_title()` 中实现代码围栏状态机：跟踪开围栏字符（反引号 `` ` `` 或波浪号 `~`）及围栏符号长度（`len >= 3`）。
    * 仅当闭围栏字符与开围栏相同且长度不小于开围栏时才退出代码块；围栏内部的所有 `#`、`##` 注释行被保护，不触发分块切割，亦不覆盖文档标题。未闭合的围栏在文件末尾（EOF）安全自动复位。
    * 保留 `_MD_IMAGE_RE`、`_WIKI_IMAGE_RE`、`_FENCE_RE` 等正则别名，确保历史单测与外部调用方完全向后兼容。
  * **Chunk 只读打分纯洁性（Score Immutability）**：
    * `rerank_chunks()` 及 `search()` 中不再对共享的常驻 `Chunk` 实例原地修改 `.score`，统一通过 `dataclasses.replace(c, score=...)` 产出新的只读打分切片。
    * 彻底根除多线程读写并发造成的打分脏读与缓存数据污染。
  * **短英文专业缩写精准提权**：
    * 在 `search()` 词法打分中，对长度 `<= 2` 的英文字符 token 进行停用词过滤（剔除常见介词/冠词），提取合法专业缩写（如 `RC`、`AI`、`OS`）。
    * 采用单条编译正则 `r"\b(?:" + "|".join(...) + r")\b"` 进行整词边界匹配，命中时额外增加 0.15 词法基础分，避免字符子串误命中并精准召回专业缩写。

* `mortis_rag_mcp/registry.py`：
  * **跨进程文件锁与高可靠写机制**：
    * 引入 `_process_file_lock()` 上下文管理器：Windows 平台调用 `msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)`，POSIX 平台调用 `fcntl.flock(f.fileno(), fcntl.LOCK_EX)`，锁定专门的锁文件 `vaults.toml.lock`。
    * 解决同线程重入安全：利用 `threading.local()` 维护递归锁深度 `lock_depth`，内层重入时不重复申请底层系统文件锁，外层完全释放时才解锁。
    * 解决 Windows 文件锁偏移要求：在 `msvcrt.locking` 前显式 `f.seek(0)` 保证绝对锁定第 0 字节，规避空文件追加模式文件指针在末尾导致的锁定异常。
    * 临时文件防竞态撞名：`save()` 时使用 `f"{REGISTRY_FILE}.tmp.{os.getpid()}.{uuid.uuid4().hex}"` 唯一临时文件，写完后 `os.replace` 原子覆写。
    * 读锁保护与重试退避：`load()` 引入指数退避重试（最多 3 次，间隔 5ms~20ms），若在锁争用期间遇到瞬态权限错误或并发写入，安全平滑重试后读取。

* `mortis_rag_mcp/server.py`：
  * **Rerank 多库溯源映射修复（红队发现 VULN-01）**：
    * `_fanout_search()` 与 `_search_single()` 在跨库合并并提交 `rerank_chunks` 前后，不再使用脆弱的 `id(chunk)` 建立映射，改用全局唯一稳定的 `chunk.id` + FIFO 队列字典 `origin: dict[str, list[VaultEntry]]`。
    * 即使 `replace` 创建了全新 Chunk 实例，依然能够 100% 准确找回所属的 `VaultEntry`，彻底杜绝 `KeyError` 崩溃。

* **红队对抗审计与防御闭环**：
  * 针对 Red-Team 提出的 5 项边界攻击（对象身份断言失效、锁重入挂死与第 0 字节偏移、正则注入与长查询编译开销、未闭合围栏状态泄漏、中断场景缓存脱节）逐一实施了代码级闭环修补与单元测试覆盖。

**测试**（171→179 passed）：
* 新增 `tests/test_improvements.py`（8 个高质量测试用例）：
  * `test_fast_stat_skips_sha256`：验证 mtime/size 未变时完全跳过文本读取与哈希计算。
  * `test_code_block_fence_protection`：验证代码块内注释行不触发文档切块，未闭合围栏在 EOF 安全闭合。
  * `test_chunk_score_immutability`：验证检索打分前后原始 Chunk 对象的 score 保持 0.0，杜绝原地修改。
  * `test_process_file_lock_concurrent_saves`：验证多线程/跨上下文并发修改注册表不会损坏 TOML 结构。
  * `test_short_acronym_lexical_boost`：验证 RC 短缩写词法提权成功，且排除了 source 等子串误命中。
  * `test_rerank_origin_mapping_with_replaced_chunks`：验证多库 rerank 产生新 Chunk 实例时 origin 映射绝对稳定，不抛 KeyError。
  * `test_process_file_lock_thread_reentrant`：验证同线程多次进入 `_process_file_lock` 能够正确重入。
  * `test_fast_stat_atomic_commit_on_failure`：验证索引过程中途抛异常时不会产生损坏脱节的 stat_cache。

---

### v0.6.0（2026-09-02）—— solo 独立库 + 工具更名（Breaking）

#### editor:moton16,zcode

**产品决策**（讨论定稿）：

* 命名定 `solo`（独立库），全链路统一：注册表字段 `solo` / 工具 `kb_init_solo` / 返回字段 `excluded_solo` / 文案"solo 库"。
* **单库语义**：唯一注册库是 solo 时，不传 vault_path 的 kb_search 直接报错——"只在明确搜索该库时才搜"无例外；拦截加在 kb_search 分支内而不是 `_default_vault_path`（后者被 kb_read/kb_stats 等管理工具共用，单库默认它们是合理的）。
* **可发现性**：fan-out 结果新增 `excluded_solo` 点名被跳过的库——否则遗忘的 solo 库就是检索黑洞。
* **取消 solo 无 off 开关**（用户定调"单工具方案"）：正道是 kb_remove → kb_init，缓存按路径 key 保留，重新注册秒级、0 次 embedding。
* **kb_init 保持重复注册报 already registered**：不给 kb_init 加"已注册则转普通"的隐式语义——模型日常重复调用可能悄悄把 solo 库转回普通库，恰好暴露想隔离的内容；转普通必须显式两步。
* **现有工具名趁用户少硬切更名、不留别名**（用户决策："现在用的人还不多，所以要改赶紧改"）；kb_unregister 实际语义是"从注册表移除"（非冻结），故取 `kb_remove`；列库工具取 `kb_list`、列文件工具让位改 `kb_list_files`。

**代码逻辑**：

* `registry.py`（REGISTRY_VERSION 2→3）：

  * `VaultEntry` 新增 `solo: bool = False`（dataclass slots 尾部默认字段，老调用点零改动）。
  * `load()` 容错解析：bool 之外的脏值按 server 层同款字符串布尔容错（`"1/true/yes/on"`），解析不出一律 False；老 v2 文件无该键自然回退 False。
  * `save()` 序列化 `solo = true/false`（TOML 布尔字面量必须小写）。
  * `add()` 新增关键字参数 `solo=False`；新增 `set_solo(path, solo)`（照 set_weight 模式：RLock 内 load→改→save，未注册抛 ValueError）。
* `server.py`：

  * 工具更名硬切：`_tool_definitions` schema、`call_tool` 分发分支、全部面向模型的 description 与错误文案同步（"call kb_list to list registered vaults"）；`_kb_unregister` → `_kb_remove`，返回键 `unregistered` → `removed`。列库/列文件两个分发分支的名字做了交换（kb_list ↔ kb_list_files），实施中曾因漏改列文件分支导致 `kb_list_files` 落入 unknown tool（测试抓出）。
  * 新增 `_kb_init_solo` 幂等三态：未注册 → `registry.add(solo=True)` + 后台 sync 线程（与 kb_init 同管线、同 `vault-init` 线程名）；已注册 → `registry.set_solo(path, True)`；返回 `registered`（是否发生新注册）与 `switched`（本次是否真的转换）。
  * `_fanout_search`：候选库 = 「目录存在 且 非 solo」双条件过滤；`excluded_solo` 收集**全部** solo 条目路径（含目录已丢失的）进平铺与 group_by_vault 两种返回；候选集为空时报错二分——excluded_solo 覆盖全部注册条目时报 "all registered vaults are solo"，否则保持 "no readable registered vaults"（避免把 solo 场景误导去 kb_init）。
  * `_list_vaults` 输出新增 `solo` 字段；`SERVER_INFO.version` 0.5.0→0.6.0（pyproject 同步）。
* `indexer.py`：**零逻辑改动**——solo 是纯编排层属性，索引/缓存/检索/监听/快照全部无感。仅两处注释里的旧工具名同步。
* **Skill 更名**：`skills/vault-mcp/` → `skills/mortis-rag-mcp/`（git rename），frontmatter `name: vault-mcp` → `name: mortis-rag-mcp`，description/触发词同步（新增「mortis rag」触发词——此二处为用户手改采纳）。历史遗留的嵌套双层目录（`skills/vault-mcp/vault-mcp/`，用户会话间手动复制所建）已删除收敛为单层。文档活引用同步：PROJECT_GUIDE ×2、QUICKSTART 安装指引（含 WorkBuddy 目标路径）、README 链接；CHANGELOG 0.3.0 等历史条目中的旧路径按事实保留。
* **刻意不动**：启动预索引 `_startup_index_all` 不过滤 solo（显式检索依赖索引已建好）；快照 export/import 与库属性无关；config 无新键（solo 是库级属性，不进全局配置）。

**兼容性**：注册表向后兼容（老文件无 solo 键 → False）且向前兼容（老代码读 v3 忽略未知键，可平滑回滚）；索引缓存全不动，升级 0 次重嵌；MCP 客户端必须同步工具名（无别名）。

**安全边界**：与 kb_exempt 同一威胁模型（本地 LLM 可改注册表状态），无新增信任面；solo 反而收窄了默认暴露面（不显式指定就搜不到）。

**测试**（161→171 passed）：

* 新增 `tests/test_solo_vault.py`（5 个 stdio 集成）：fan-out 排除 + excluded_solo + 显式可搜；已注册库转 solo 幂等（switched true/false）；单库 solo 全局检索拒绝；全 solo 报错文案；remove→init 取消 solo。
* `test_registry.py` 新增 5 个单测：solo roundtrip、legacy v2 无字段回退 False、脏值容错、set_solo 落盘与可逆、未注册报错。
* 旧引用同步：test_multivault（kb_vaults→kb_list）、test_registry_server（kb_unregister→kb_remove 及 removed 断言、kb_vaults→kb_list）、test_mcp_stdio（kb_list→kb_list_files、tools 清单加 kb_list_files）、test_subvaults（函数改名 + solo 默认 False 断言）。

---

### v0.8.0（2026-09-27）—— 架构解耦重构（稳定 Facade + 私有核心包）

#### editor:moton16,Antigravity,Gemini 3.8 Flash

**设计初衷与核心目标**：
* 随着功能迭代，`indexer.py` 膨胀至 3487 行，`server.py` 膨胀至 1360 行，单体过大且职责高度耦合。
* 本次重构为纯逻辑架构层重构（无新功能变更），旨在解耦单体、收口参数流转与错误边界，对外保持 100% 的公开 API、MCP 协议、缓存格式（`VMCPC`/`VMCPV`）与检索语义兼容。

**代码架构改造（六阶段落地）**：
1. **Phase 1（server 路由表化 + 表格精简）**：
   * `server.py` 的 `call_tool` 分支重构为显式 `_TOOL_ROUTE_TABLE` 路由表映射（15 个工具映射到独立方法）；
   * `ingest/tables.py` 精简冗余单行特例分支，新增字节级金测保障。
2. **Phase 2（数据模型与缓存编解码解耦）**：
   * 建立 `mortis_rag_mcp/_indexer/` 私有实现包，逐字迁移 `models.py` 与 `cache_codec.py`；
   * 锁定 `Chunk` 字段顺序与 `_CACHE_VERSION`，守护 `VMCPC`/`VMCPV` 二进制协议兼容。
3. **Phase 3（切块算法、目录扫描与同步引擎解耦）**：
   * 提取 `_indexer/chunking.py`（纯函数化切块与表格保护）与 `_indexer/scanning.py`（目录遍历与 Fast-Stat）；
   * Facade 建立显式包装函数以保留历史测试 monkeypatch 接缝（`_probe_mtime_tick_ns` 等）；
   * 提取 `_indexer/sync_engine.py` 自由函数 `run_sync(owner)`，前置固定 `_sync_lock`，就地变异 22 项状态，Facade 留守 `_cache_lock` 获取点与 Fast-Stat 判据族。
4. **Phase 4（单库检索引擎与服务端跨库 Fan-out 解耦）**：
   * 提取 `_indexer/search.py` 构造只读 `SearchEngine`，集中承接三路 RRF、向量召回与重排；常驻 Chunk 对象的 `score` 严格不可变；
   * 提取 `_server/search_dispatch.py` 与 `_server/fanout.py`，承接全局/Scoped 跨库聚合、单次 query embedding 与权重乘回。
5. **Phase 5（快照、豁免与 Watcher 解耦）**：
   * 提取 `_indexer/snapshot.py`（白名单 Zip Slip 防护、解压炸弹防御、SQLite 安全重开回滚）；
   * 提取 `_indexer/exemptions.py`（清理历史死代码 `add_exemption_pattern`，级联清理 8 项内存与缓存状态）；
   * 提取 `_indexer/watch.py`（目录监听与防抖生命周期，维持线程名契约）。
   * `indexer.py` 从 3487 行终极精简至 1238 行（净减 64.5%）。
6. **Phase 6（收口、导出面冻结与发版）**：
   * 错误边界审计与 fail-closed 复核；
   * 新增 `tests/test_facade_freeze.py` 固化 `__all__` 7 项不变与子模块禁止反向导入规则；
   * 全量文档更新与版本 Bump 至 0.8.0。

**验证门禁**：
* 全量测试用例扩充至 **345 passed, 4 skipped**（基线 314 passed，净增 31 个专项金测与生命周期回归用例）；
* 检索评估 **Hit@5 100.0% / MRR@5 1.000** 零回退；
* 缓存 round-trip 与金测 oracle 100% 严格恒等。

---

### v0.8.0 功能迭代（2026-09-28）—— 搜索精读闭环、预算控制与可观测性（C组合落地）

#### editor:moton16,Antigravity,Gemini 3.8 Flash

**目标与交付功能**：
在 v0.8.0 架构重构基线上交付六大功能点（F1–F7.2），彻底打通 Agent 本地 RAG「检索 → 精读」闭环并加固安全与可观测性：
1. **F1 `kb_read(chunk_id)` 原地展开**：
   - 彻底解决命中后需拼接路径与手工换算行号的摩擦点；
   - 内存 `all_chunks()` 短路查找目标切片，支持 `expand_lines` 夹取 `[0, 500]`（默认 30），并追加 `chunk_id` 回显；
   - `chunk_id` 与 `start_line/end_line/heading` 互斥保护，未命中友好报错。
2. **F3 `budget_bytes` 输出预算 + preview metadata 瘦身**：
   - `kb_search` 引入 `budget_bytes` 输出预算硬熔断（夹取 `[500, 100000]`），逐条累计字节并在超限时截断，回显 `truncated` / `returned` / `next_offset`；
   - `preview` 模式 metadata 深度瘦身（仅保留 `tags` 与 `mtime`，剔除冗余字段），实测单条预览瘦身 23.3%，大幅避免击穿宿主缓冲区。
3. **F4 `exact_terms` 显式硬包含**：
   - 支持专有名词/代号显式硬包含（AND 语义，不区分大小写，最多 8 项）；
   - 三层召回保障机制：全库扫描构造 must 候选集并作为 Route D 注入 RRF 融合、非 hybrid 降级路径保底分追加、排序后与过滤条件同步硬过滤，彻底根除“只在 Top-K 内过滤导致漏召回”的系统性隐患。
4. **F5a frontmatter `aliases` 别名检索参与**：
   - 自动提取笔记 frontmatter 中的 `aliases`（支持列表与逗号分隔格式，兼容中文全角逗号 `，`）；
   - 升级缓存代际 `chunker: 5 -> 6`，实现文本层平滑升级且向量按 id 复用（0 次重复 embedding）；
   - 词法扫描路通过 `_lexical_haystack` 赋权别名命中。
5. **F5b `kb_read` `[[双链]]` 短名寻址**：
   - 支持在 `kb_read(source=...)` 中直接传入短名、`[[笔记名]]`、`[[笔记名|别名]]` 或 `[[笔记名#章节]]`；
   - 自动在已索引切片库中按 stem 大小写不敏感匹配唯一笔记；多义匹配给出最多 5 个候选路径提示。
6. **F6 独立可关闭的本地诊断日志**：
   - 新增 `mortis_rag_mcp/diaglog.py` 标准库模块；
   - 配置 `[diag]` 支持独立开启，严格执行 10 键脱敏白名单，支持 4 阶段埋点（`sync`/`retrieve`/`rerank`/`serialize`）与失败记账；
   - 文件超限轮转与过期清理，并发线程写锁保护，写失败一律静默吞掉，绝对保证 stderr 纯净。
7. **F7.1 & F7.2 配置与状态收尾**：
   - `read_max_chars` 纳入 `[index]` 配置（默认 20000 字符，范围 100~1000000）；
   - `kb_stats` 增加 `accel: {"numpy": bool, "sqlite_vec": bool}`，通过 `find_spec` 探测加速依赖状态。

**验证门禁**：
* 全量测试用例扩充至 **410 passed, 4 skipped**（净增 65 个测试用例）；
* 检索评测 **Hit@5 100.0% / MRR@5 1.000** 零回退；
* `tools/list` schema 体积严格受控（增量 5.5%，优于 ≤10% 门禁标准）。



