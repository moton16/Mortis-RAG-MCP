# Mortis'RAG MCP 快速开始（下载后初始化指南）

> 面向拿到本仓库的新用户 / 新设备：从 clone 到知识库检索可用，大约 5 分钟。
> 全程只需要：Python 3.10+、一个 embedding API key（推荐硅基流动免费档 bge-m3）。

## 0. 前置说明

- 你的笔记目录、注册表、API key **全部在你自己的机器上**，仓库里不含任何个人配置（`config/app.toml` 已被 .gitignore 排除）。
- 首次启动后，所有知识库关系由**用户级注册表** `~/.mortis_rag_mcp/vaults.toml`（兼容旧路径 `~/.vault_mcp/vaults.toml`）管理，不写在代码或仓库里。

### 0.1 从旧版本升级上来（0.7.1 变更要点）

0.7.1 把用户数据目录一起更名了，**自动迁移，不需要你动手**。四点需要知道：

1. **目录改名（首次启动自动完成）**：`~/.vault_mcp` → `~/.mortis_rag_mcp`；缓存目录 `~/.vault_mcp_cache` → `~/.mortis_rag_mcp_cache`。旧路径仍被兼容读取，迁移只做一次原子改名，不复制、不删数据。
2. **环境变量改名（旧名永久兼容）**：`VAULT_MCP_API_KEY` → `MORTIS_RAG_API_KEY`；配置与注册表覆盖变量同理：`VAULT_MCP_CONFIG` → `MORTIS_RAG_CONFIG`、`VAULT_MCP_REGISTRY` → `MORTIS_RAG_REGISTRY`。新名优先，旧名继续生效。
3. **一键体检（新增）**：`python -m mortis_rag_mcp --doctor` 会在终端打印体检报告并写入 `~/.mortis_rag_mcp/STATUS.md`。AI 助手读到 ✅ 就不再重复预检环境（不查 venv、不点依赖、不探活 API），直接检索。
4. **若要退回 0.7.1 之前的老版本**：必须把 `~/.mortis_rag_mcp` **和** `~/.mortis_rag_mcp_cache` **两个**目录都手工改回旧名——只改前一个，库列表会回来但缓存全部失效、所有笔记要重新嵌入（用付费 embedding 会重新计费）。完整说明见 [CHANGELOG_user.md](CHANGELOG_user.md) 的「回退须知」。

### 0.2 0.7.2 新用法速查

v0.7.2 带来了更自然便捷的检索与交互体验：

1. **库名直呼**：`kb_search` 的 `vault_path` 支持直接传知识库显示名称（如 `vault_path="我的笔记"`），不用再费力拼装 Windows 漫长路径。
2. **多库定向圈选**：支持通过 `vault_paths=["知识库A", "知识库B"]` 一次性圈选多个目标库联合检索；即使是被设为私密独立库（solo）的知识库，只要在此显式点名即可参与联合召回。
3. **二段式精准精读（省 Token 模式）**：
   - 第一步（找锚点）：调用 `kb_search(..., preview=true)`，检索仅返回高光摘要窗口、行号与字符数，大幅精简上下文占用；
   - 第二步（按需精读）：根据命中结果的 `source`、`start_line` 与 `end_line`，按需调用 `kb_read` 读取切题正文，告别全篇冗余注入。
4. **构建防假死与进度感知**：首次建库或后台构建期间若返回 `status: "indexing"`，会携带构建进度信息，稍候片刻等待后台构建即可，不再发生前台卡死。

### 0.3 0.8.1 新用法速查

v0.8.1 进一步强化了检索初筛、章节直读与后台刷新体验：

1. **紧凑初筛模式（`compact=true`）**：
   - 适合大候选召回（如 `top_k >= 5`）：调用 `kb_search(query, compact=true, budget_bytes=3500)`，仅返回文档路径、行号区间与标题信息，去除大段正文和 chunk_id，极大减轻宿主上下文与缓冲区压力。
   - 回读正文：直接根据返回的 `vault`、`source` 与行号调用 `kb_read(source, start_line, end_line, vault_path)` 精准精读。
2. **物理章节直读与重名消歧**：
   - `kb_read(source="...", heading="## 章节名", vault_path="...")`：直接读取该章节物理范围（含子章节，直到下一个同级或更高级标题）。
   - 若文件中存在多个同名标题，系统会返回所有候选章节的起始物理行号（如报错 `heading '章节名' … 中存在 2 处同名标题 (起始行: 42, 108)；存在歧义…`），此时带上 `start_line` 即可直接消歧读取。
   - 越界安全：若请求行号超出文件末尾，系统会明确报错并附带文件实际总行数（如 `start_line 超出文件行数范围 (requested: 500, actual: 320, …)`，响应字段 `total_lines`），方便调整。
3. **后台刷新与只读优先**：
   - 当知识库后台正在增量同步或嵌入计算时，搜索优先使用当前已就绪的文本索引，不在前台执行全量同步或等待嵌入请求；并发更新时仍可能短暂等待，并非所有请求都能立即返回。
4. **文档自动摄取安全保障**：
   - `[ingest] auto_watch` 默认关闭（`false`），绝不未经用户显式配置擅自向云端上传解析文件。
   - 默认单文件上限 `max_file_size_mb = 20`，超过 20MiB 的文件自动跳过，防误传超大文档。

### 0.4 0.9 升级与恢复

0.9.0 已于 2026-10-09 发布；本地合成升级/备份恢复已测，不代替你的实际旧库、远端 API 或宿主验收。

1. 停止旧服务及摄取 writer，关闭数据库句柄；备份注册表、配置和整个库对应 cache/control，另存 `kb_export` 快照并记录 SHA256。不要让新旧 writer 同时操作同库。
2. 在临时库/缓存副本试升级。新库默认 `[chunking] mode="estimated_tokens"`；已有字符参数/缓存保留旧模式。需要保旧地址时显式设置 `mode="legacy_chars"`。只有 profile 相容才能复用向量；换模型/模板/切块可能重嵌，不承诺任意升级零费用。
3. virtual 是默认解析事实落点，不再新写 `.mortis-parsed/`；旧镜像仍按逐项证据兼容。旧二进制读不到 virtual-only 事实，回退应停新 writer、恢复升级前完整副本，再使用旧版；不要原地降 schema 或覆盖现代解析结果。
4. `kb_import` 的 `index_state` 表示 `empty/rebuilding/unverified/ready`。包内正文/FTS不会自动激活；按返回的 `next_action` 校验源或重解析。只有明确相信包内解析事实时才使用现有 `trust_parsed_documents`，不把导入成功写成 ready。
5. 音频转录与音频转码能力已从本版本移除，配置里的 `[audio]` 段与 `audio_enabled` 开关不再存在。旧配置里若还留着这些键会被忽略（不报错、不影响其它配置），建议删除以免误以为仍生效。

失败/取消任务的显式重试（工具 `kb_ingest` 参数）：
```json
{"action":"retry","job_id":"实际返回的job_id","vault_path":"已注册库名"}
```
unknown 表示请求结果不明，先查原任务，不自动重发。请求记录与 ingest job 是两回事；下列 CLI 的 `--vault` 使用**绝对路径**，不是库名：
```powershell
python -m mortis_rag_mcp --app-config ".\config\app.toml" --list-requests --vault "C:\YourVault"
python -m mortis_rag_mcp --app-config ".\config\app.toml" --abandon-request REQUEST_ID --vault "C:\YourVault"
```
放弃只改本机意图，不取消远端任务、不上传、不自动重试；随后重新提交可能重复处理。

### 0.5 故障结果与旧数据修复

- 显式配置路径写错或文件缺失会失败；没有指定配置时，内置默认仍是合法行为。注册表拒读不是“尚未注册”：先恢复读取权限，不用空表覆盖现有注册项。
- 内存检索可用不代表缓存已写盘。`next_action` 若提示 persistence 失败，会给出层、路径与错误号；恢复空间/权限后重建派生缓存，再验证重开后的结果。活动文档数据库缺失或零长度应从完整备份恢复，不能以新建空库代替旧事实。
- 正文成功、媒体失败会保留正文与已成功的媒体批次。已确认的媒体响应合同失败可在纠正端点/配置后继续恢复；`submission_unknown` 仍须先核实原请求，不自动补发。
- 旧错误坐标可通过“正文已去 BOM/统一换行后，occurrence 区间是否切出对应媒体锚点”识别；旧图片 SHA 应与完整文件 SHA256 比较，而非只比较头部。修复需要在副本中显式重摄取并产生新 revision，旧 committed 事实不被静默改写；仅 `kb_rebuild` 不能改正已提交 occurrence 坐标。
- 旧媒体配置身份漂移或错误 ready/缺 native 的派生数据，纠正配置后可显式 `kb_rebuild` 重新对账。未知受理闸门仍生效；不要把重建成功当成真实端点或宿主展示已验收。
- E20 本地全层中，EG2 `http://127.0.0.1:8000/v1/embeddings` 的两个不同载体合同均通过：真实文本请求配合媒体向量装配、真实图像 transport 往返配合文本查询；不外推其他媒体端点、单独图片摄取或宿主展示。

媒体先通过 `kb_read` 返回的 `media_refs` 选 source/revision/occurrence，再调用 `kb_read_media`；内联用 `representation="inline"`，分页沿返回的 revision/offset 继续。**用文字检索到库里的图片**已在本机验证跑通；当前也支持 `kb_ingest` 显式提交 PNG/JPEG/WebP 独立图片（virtual，可带用户 caption，不做 OCR、不自动扫描全库图片）。具体远端部署的跨模态质量与真实客户端显示仍需分别验证，文本成功或同维向量不证明对齐。

`--doctor` 是显式诊断，可能访问真实端点；STATUS.md 缺失不触发 Agent 自动探活。正常查询直接用已有工具，实际报错再按错误/本地状态排查。

### 0.6 0.10.0 新功能速查

0.10.0 新增线索导航、别名展开、`_atlas/` 线索页和 WebDAV 跨设备索引同步；全部有默认值，升级不需要重建索引，也不会产生额外模型计费。本版本已包含 0.9.2 的全部内容。

1. **读完一篇顺着线索找下一篇**：`kb_read` 默认附带「相关线索」（这篇链接到哪些笔记、哪些笔记链接到它，以及内容相近的笔记/章节）；篇幅受限，不需要时传 `include_nav=false`。`kb_stats` 里的 `links_stats` 会汇总失效的链接。
2. **别名自动展开**：在笔记 frontmatter 写 `aliases: [简称, 代号]`，或在库根目录建一个 `_glossary.md` 词表，检索时会自动把它们补充为同义查询，响应里的 `expanded_aliases` 会告诉你展开了哪些词。词表文件名可在 `[navigation] glossary_filename` 改，`alias_expansion_enabled = false` 可整体关闭。
3. **`_atlas/` 线索页**：把整理类、脉络类的笔记放进库内 `_atlas/` 目录，并在 frontmatter 写 `sources`（来源笔记的库内相对路径列表）与 `updated_at`（日期）。检索时它们单独出现在 `atlas_hints`，不挤占原文命中；读取时带「非一手事实」提示，来源已改动或被豁免会出现警告，请先回读原文再下结论。要查看线索页本身，用 `path_prefix="_atlas/"`。`[atlas] enabled = false` 可关闭。
4. **WebDAV 跨设备索引同步（默认关闭）**：
   - 在 `config/app.toml` 取消注释并填写 `[sync]`（参考 `config/app.toml.example` 的示例，兼容 Nextcloud / 群晖 / Alist / 坚果云等标准 WebDAV）；
   - 绑定：`python -m mortis_rag_mcp --sync bind --vault "库的绝对路径" --remote-id my-notes`；
   - 发布端（`role = "publisher"`）：`--sync push --vault "库的绝对路径"`；其他设备（默认 `consumer`）：`--sync pull --vault "库的绝对路径"`，启动时也会自动拉取已绑定的库；
   - 查看状态：`--sync status`（不带 `--vault` 列出全部已绑定的库）；增量太多时用 `--sync compact --vault ...` 预览，加 `--apply` 才真正压缩；另一台设备仍占着发布权时，确认后可加 `--takeover` 接管；
   - 只同步 `.md` / `.markdown` / `.txt` 的索引，源文件不上传；PDF / Office 文档解析内容的跨设备同步暂未提供；
   - **凭据安全**：密码用 `password = "${MORTIS_WEBDAV_PASSWORD}"` 配合环境变量，或用 `password_file` 指向只有自己能读的文件，不要把明文密码写进配置；默认只接受 `https://`，仅在本机/内网测试时才把 `allow_insecure_http` 改为 `true`；同步要求 `[cache] placement` 保持默认的 `"home"`；
   - 两台设备的嵌入模型、模板和切块设置必须一致，否则会提示配置不一致并保持本地索引不变；`--doctor` 可检查常见的同步配置问题。
5. **只读模式不变**：`[index] sync_enabled = false` 仍表示只读已有索引、不自动扫描，与 WebDAV 同步各管各的。

### 0.7 0.9.2 补丁速查

0.9.2 是付费请求审计与计费安全补丁，不改变数据布局与已有配置项，升级不需要额外步骤（新增第 17 个工具 `kb_request_control` 与 `[embedding].input_modality_declaration` 配置键，均为可选）。

1. **一次调用恰好一个物理 POST**：429 / 5xx / 网络错误 / 非法 JSON 一律分类上抛，不再退避重发；付费 POST 不再跟随 3xx，`Authorization` 不会被转发到重定向目标。此前一次限流抖动就可能把同一批付费请求重发多次。
2. **结果未知只冻结受影响的批次**：改为按组件占用 hold 受影响的后台输入，不再按 profile 整体暂停；跨进程崩溃遗留的 `sending` 批次用 `release` 解锁。HTTP 4xx（远端明确未处理）单独终态化，不再永久挂在未决上。
3. **用 `kb_request_control` 处置待办**：查看未知结果 hold、被明确暂停的路由、旧版本遗留待处置记录，再显式 `retry` / `abandon` / `release` / `pause_route` / `resume_route` / `resolve_legacy` / `audit_complete` / `prune_audit`；默认 `dry_run=true`。CLI 侧仍是 `--list-requests` / `--abandon-request`。
4. **`kb_rebuild` 付费前先预览**：文本或原生媒体任一路径为付费端点时必须传 `confirm_cost=true`，否则只返回预览（零请求、零副作用）。
5. **诊断命令照抄即用**：裸 `python -m mortis_rag_mcp --doctor` 不再被 `--vault` 门禁拦成 exit 2；付费 embed / rerank 探活不再恒失败。
6. **文本模态、失败隔离与建库韧性（issue #17 / #21 / #22）**：需要显式声明文本 input 模态时设 `input_modality_declaration`（`none` / `typed` / `hint`，默认 `none`）；同一来源连续失败会按指数退避隔离跳过，失败信息只给有界摘要。本机零成本端点每 32 个文件或 30 秒自动落盘向量，端点离线时本轮快速熔断（`kb_stats` 显示 `embedding_endpoint_offline`）；同缓存目录下可跨库只读复用空间一致的向量；全文索引改为 WAL 模式并支持损坏自动重建（`fts_error` 可见）；单个 GBK 等解码失败文件不再让整库向量停用。
7. **只读索引模式 `[index] sync_enabled = false`**：设为 `false` 仅加载已有磁盘索引供检索，跳过启动/监听/刷新同步；未建库时返回 `sync_disabled` / `disabled (sync_enabled=false)`，状态在 `kb_stats["sync_enabled"]` 中可见。
8. **重排媒体策略（issue #18）**：`[reranker]` 新增 `modalities = ["text"]` 与 `media_policy = "proxy_text"`（可选 `proxy_text` / `vector_only` / `caption` / `placeholder`）。当前 HTTP 重排仅支持文本，若声明 `"image"` 会自动退回 `vector_only`。`.gitignore` 已忽略 `config/*.bak*`。

### 0.8 0.9.1 补丁速查

0.9.1 是修复与性能补丁，不改变数据布局、配置项与工具签名，升级不需要额外步骤。

1. **零成本端点不再被付费闸门拦下**：回环地址（如 `127.0.0.1`）且未配置 API 凭据的端点被判定为零成本，不再进入付费请求台账，也不会被历史未决请求牵连——此前本机推理后端一次网络抖动就可能让整条索引长时间冻结。面向付费端点的 fail-closed 闸门行为不变。
2. **未决请求不再永久冻死索引路由**：结果落账失败会补位重试一次（救回「请求已成功、只是没记上」的 `prepared`）；指向零成本端点的 `prepared` 超过 5 分钟租约后不再阻塞路由；可能已计费的 `submission_unknown` 永不适用租约，仍需人工对账。
3. **用 `kb_stats` 看真实堵点**：`pending_paid_requests` 现在带 `age_seconds` / `stale` / `endpoint_is_loopback`；确有堵点时会多出 `paid_route_blocked`，指出每个请求类型当前被哪一条真正卡住。`--list-requests` 的脱敏口径不变（仍只给 request_id / kind / state / attempt / next_action）。
4. **性能提升**：单次检索读库次数由 3 次降至 1 次（同步预热后实测 0 次）；一次 `kb_rebuild` 只跑一轮全量同步；索引回填由「每来源一个事务」改为整批单事务。已有索引与向量缓存 100% 继承。这些是结构性计数，不承诺在别的机器/语料上复现同样的墙钟倍率。

## 1. 安装

```powershell
git clone https://github.com/moton16/Mortis-RAG-MCP.git
cd Mortis-RAG-MCP
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
# 若报 Cannot import 'setuptools.build_meta'（Codex/Trae 等捆绑 Python 常见）：
# 这是环境缺/坏 setuptools，不是本包问题。先修构建环境，再重试：
# python -m pip install --upgrade pip setuptools wheel
# 仍失败（如离线/构建隔离异常）再退而求其次：
# python -m pip install -e . --no-build-isolation
# 可选加速（批量余弦用 numpy）：
# python -m pip install numpy   # 等价写法：python -m pip install "mortis-rag-mcp[accel]"
# 可选：磁盘向量后端（向量不占内存，13k 切片约省 55MB RAM）：
# python -m pip install "mortis-rag-mcp[vec]"   # 然后配置里开 [vector] backend = "sqlite_vec"
```

上面两个可选依赖**建议装上**，大库体验更好：

- `numpy` 让检索排序快约一个数量级（批量余弦）；
- `sqlite-vec` 让向量落盘、不占内存（装完在 `config/app.toml` 里把 `[vector]` 的 `backend` 改为 `"sqlite_vec"`）。

**不装也完全能用**：没有 numpy 时自动回退内置标量计算（结果一致，只是慢些）；没有 sqlite-vec 时用默认的内存后端，核心功能不受影响。一次装齐：

```powershell
python -m pip install "mortis-rag-mcp[accel,vec]"
```

## 2. 配置

```powershell
Copy-Item .\config\app.toml.example .\config\app.toml
```

编辑 `config/app.toml`，按需修改：

1. `[embedding]`：`mode` 改 `"external"`、填 endpoint/model/dimension（硅基流动 bge-m3 为 `BAAI/bge-m3`、1024 维、`send_dimensions = false`）
2. API key 二选一：
   - 环境变量（推荐）：设置 `MORTIS_RAG_API_KEY=<你的key>`（亦兼容旧名 `VAULT_MCP_API_KEY`），配置里保持 `${MORTIS_RAG_API_KEY}` 即可
   - 或直接在配置里写死 `${别的环境变量名}`（支持 `${ENV_VAR}` 插值）
3. `[reranker]`：要精排就 `enabled = true`（bge-reranker-v2-m3 免费）
4. `[vector]`：默认 `backend = "memory"`（向量驻内存）；想省内存改成 `"sqlite_vec"`（需先装 `mortis-rag-mcp[vec]`，首次切换自动迁移旧缓存，零重嵌）
5. 分发给别人的库文件夹想连缓存一起带走：`[cache]` 里 `placement = "vault"`
6. （可选）PDF/Office 文档摄取（MinerU）：
   - **默认关闭**，若仅检索 Markdown 笔记无需配置。
   - 如需检索 PDF/Office 文档，在 `config/app.toml` 中将 `[ingest] enabled = true`。
   - **配置 MinerU Token**：
     - **推荐（v4 高精度通道）**：前往 [mineru.net](https://mineru.net) 免费获取 API Token，设置系统环境变量 `MINERU_API_TOKEN=<你的Token>`（或在 `[ingest]` 中填写 `api_key = "你的Token"`），享受每日 1000 页额度与大文件支持。
     - **免登测试**：不填 `api_key` 自动走轻量免登通道（适合单次 20 页内的小文件体验）；该通道**只取回解析出的文字**，不带文档里的图片。
   - 解析结果默认存进本机文档库，不在笔记库里另生成镜像文件，也不会改动或污染原笔记。只有显式选择旧的库内镜像模式，才会在笔记库的 `.mortis-parsed/` 里写出解析出的 Markdown。

## 3. 接入 MCP 客户端

服务以 stdio 运行，由客户端拉起。任选一种：

**WorkBuddy / 通用自定义连接器（JSON）**

```json
{
  "mortis-rag-mcp": {
    "command": "C:\\path\\to\\Mortis-RAG-MCP\\.venv\\Scripts\\python.exe",
    "args": ["-m", "mortis_rag_mcp", "--serve-mcp-stdio", "--app-config", "C:\\path\\to\\Mortis-RAG-MCP\\config\\app.toml"],
    "env": {
      "PYTHONPATH": "C:\\path\\to\\Mortis-RAG-MCP",
      "MORTIS_RAG_API_KEY": "你的key",
      "MINERU_API_TOKEN": "可选，用于PDF解析的MinerU密钥"
    }
  }
}
```

**Codex / TOML 配置**

```toml
[mcp_servers.mortis_rag_mcp]
command = "C:\\path\\to\\Mortis-RAG-MCP\\.venv\\Scripts\\mortis-rag-mcp.exe"
args = ["--serve-mcp-stdio", "--app-config", "C:\\path\\to\\Mortis-RAG-MCP\\config\\app.toml"]
enabled = true
```

> 路径按你的实际 clone 位置替换。装过包的话 `mortis-rag-mcp` 在 PATH 上可直接用。

## 4. 初始化知识库（关键一步）

MCP 连上后，对 AI 说一句（或手动发 tools/call）：

```json
{"name": "kb_init", "arguments": {"path": "D:\\我的笔记", "name": "我的笔记"}}
```

- 这一步会把文件夹**注册进 `~/.mortis_rag_mcp/vaults.toml`**（持久化，重启不丢），后台建立索引并开始监听文件变化。
- 想分库管理（比如"工作"、"世界观"分开搜）：每个文件夹各 `kb_init` 一次。
- 验证：`kb_list` 列注册库，`kb_stats` 看 files/chunks/failed_files。
- 搜索：不传 `vault_path` 时自动跨全部非 solo 注册库检索；结果里的 `vault` 字段标明命中哪个库。想让某个库不参与全局检索（私密库等）：用 `kb_init_solo` 注册或转换，显式传 `vault_path` 才能搜它。

## 5. 安装配套 Skill（可选，推荐 AI 助手用户）

仓库 `skills/mortis-rag-mcp/` 是配套调用技能：`SKILL.md` 保留日常路由要点，`references/` 按需提供检索精读、媒体摄取、管理恢复细节。安装时复制**整个技能目录**，不要只复制入口文件：

- **WorkBuddy**：复制到 `~/.workbuddy/skills/mortis-rag-mcp/`（Windows 即 `C:\Users\<你>\.workbuddy\skills\mortis-rag-mcp\`）
- **Codex / Claude Code / OpenCode 等**：复制到对应平台的 skills 目录，保留 `SKILL.md` 与 `references/` 的相对结构

```powershell
$target = Join-Path $env:USERPROFILE ".workbuddy\skills\mortis-rag-mcp"
New-Item -ItemType Directory -Path $target -Force | Out-Null
Copy-Item .\skills\mortis-rag-mcp\* $target -Recurse -Force
```

装好后，对 AI 说"搜知识库 / 查笔记 / kb_search xxx"即可自动触发。

## 6. 日常使用速查

| 动作 | 工具 |
|---|---|
| 注册新知识库 | `kb_init {path, name?}` |
| 注册独立库（不参与全局检索） | `kb_init_solo {path, name?}`（0.6.0） |
| 看有哪些库 | `kb_list` |
| 设置库描述（引导定向选库） | `kb_describe {vault_path, description}`（0.7.0） |
| 搜索（跨库） | `kb_search {query, preview?, compact?, budget_bytes?}` |
| 搜索（指定库/多库定向） | `kb_search {query, vault_path? vault_paths? preview?, compact?}`（0.7.2/0.8.1） |
| 只搜某目录 / 某标签 / 某时间段 | `kb_search {query, path_prefix? tags? mtime_after? mtime_before?}`（0.5.0） |
| 翻页 / 预算分批 | `kb_search {query, offset, limit, group_offsets?}`（0.5.0/0.8.1） |
| 「这个库更重要」 | `kb_set_weight {vault_path, weight}` + 可选 `kb_search {group_by_vault: true}`（0.5.0） |
| 读原文 / 读章节 | `kb_read {source, vault_path, start_line?, end_line?, heading?}`（0.8.1 支持 heading） |
| 摄取 PDF / Office 文档 | `kb_ingest {action: "pending" / "submit" / "status", vault_path?}`（0.7.0，需配置开启） |
| 排除私密笔记 | `kb_exempt {action: "add_pattern" / "exempt_file"}` |
| 索引出错了 | 看 `kb_stats` 的 `failed_files`（0.5.0 起重启也不丢）；反复调 `kb_stats` 触发增量补齐 |
| 换设备 / 换目录迁移 | 旧机器 `kb_export` → 新机器 `kb_init` + `kb_import`（0.5.0，导入后 0 次重新 embedding） |
| 换 embedding 模型 | `kb_rebuild`（高危：全量重新 embedding，注意 API 限流，见 SKILL.md） |

## 7. 常见问题

- **搜索结果为空**：先 `kb_list` 确认库已注册且 `exists=true`（solo 库不参与全局检索，需显式传 `vault_path`）；再 `kb_stats` 确认 files>0。
- **failed_files 有值**：多为 embedding API 限流/网络错误。0.5.0 起请求自动重试（指数退避、429 遵循 Retry-After）并按批切分，单次限流不再打垮整个索引；仍失败就隔几分钟反复 `kb_stats` 让增量 sync 自动补。
- **换设备**：简单场景 clone → 装包 → 配 key → 对笔记文件夹 `kb_init`（首次全量建索引，花一次 embedding 钱）；想省这笔钱就先在旧机器 `kb_export` 导出索引快照，新机器 `kb_init` 后 `kb_import` 导入——导入后 0 次重嵌。
- **Windows 中文乱码**：服务端已强制 stdio UTF-8；确保客户端也以 UTF-8 收发。

## 8. 升级已有部署（Windows 避坑指南）

当仓库更新代码并重新安装时（例如通过 `git pull` 拉取更新后），Windows 系统常因进程占用导致升级报错，请参考以下指引：

### 8.1 现象与原因
- **安装报错**：若 MCP 客户端（如 Claude Desktop、Codex、WorkBuddy 等）处于开启或连接状态，Windows 操作系统会锁定正在运行的控制台入口文件（`mortis-rag-mcp.exe`），导致重新安装时报 `PermissionError: [WinError 5] 拒绝访问`。
- **更新不生效**：仅执行 `git pull` 只更新了磁盘上的源文件，若后台正在运行的 Python 进程未退出，已加载到内存的模块并不会自动热加载，必须完全重启服务进程。

### 8.2 安全升级步骤
1. **先在客户端关闭或禁用连接器**：
   - 在客户端设置中临时关闭/停用 mortis-rag-mcp 连接；
   - 确认进程已退出（单纯“重启终端”不一定能释放客户端后台托管的子进程）。
2. **（可选）只读定位占用进程**：
   - 打开 PowerShell，运行只读命令查看是否仍有残留实例：
     ```powershell
     Get-CimInstance Win32_Process |
         Where-Object { $_.Name -in @('mortis-rag-mcp.exe', 'vault-mcp.exe') -or $_.CommandLine -like '*mortis_rag_mcp*' } |
         Select-Object ProcessId, Name, ExecutablePath, CommandLine
     ```
   - 若客户端已关闭但仍有残留进程，确认 PID 归属本项目后可执行 `Stop-Process -Id <确认过的PID>` 释放。若客户端有自动重启守护，必须先在客户端停用连接器，避免循环 kill。
3. **使用虚拟环境的 Python 执行安装**：
   ```powershell
   .\.venv\Scripts\python.exe -m pip install -e .
   ```
   *注意：切勿使用 `pip uninstall` 尝试规避锁，锁未释放时卸载同样会失败；系统重启仅作为最后排障手段。*
4. **推荐更稳妥的客户端连接器配置**：
   在客户端中直接使用虚拟环境中的 `python.exe` 配合模块启动参数，可避免 console exe 入口文件被锁：
   - `command`: `C:\path\to\Mortis-RAG-MCP\.venv\Scripts\python.exe`
   - `args`: `["-m", "mortis_rag_mcp", "--serve-mcp-stdio", "--app-config", "C:\path\to\Mortis-RAG-MCP\config\app.toml"]`
5. **验证新版本**：
   重新启用客户端连接器，发起 MCP 连接，确认 initialize 返回的版本号或调用 `kb_list` 正常返回。

