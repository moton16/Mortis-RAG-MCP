from __future__ import annotations

import math
import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

try:
    import tomllib
except ImportError:  # Python 3.10 without the optional tomli backport.
    tomllib = None


API_KEY_ENV_VARS = ("MORTIS_RAG_API_KEY", "VAULT_MCP_API_KEY")  # 新名优先，旧名永久回退


def resolve_api_key(explicit: str = "") -> str:
    if explicit:
        return explicit
    for var in API_KEY_ENV_VARS:
        value = os.environ.get(var, "")
        if value:
            return value
    return ""


def resolve_media_auth(explicit_media: str = "", explicit_generic: str = "", env_name: str = "") -> str:
    """Media precedence shared by the TOML loader and programmatic factory.

    Text keeps its historical global fallback; media must compare the raw explicit
    generic value before choosing the dedicated environment or global fallback.
    """
    return (explicit_media or explicit_generic or os.environ.get(env_name, "")
            or resolve_api_key())


_INPUT_MODALITY_DECLARATION_VALUES = {"none", "typed", "hint"}


@dataclass(slots=True)
class EmbeddingConfig:
    mode: str = "static"
    endpoint: str = ""
    model: str = ""
    api_key: str = ""
    timeout: float = 30.0
    dimension: int = 384
    # Send the "dimensions" field in the request body. MRL-capable models
    # (Qwen3-Embedding series) accept it; fixed-dimension models (bge-m3) reject
    # it with HTTP 400, so set this to false for those.
    send_dimensions: bool = True
    # Endpoint-specific opt-in; "none" preserves the OpenAI-compatible contract.
    input_modality_declaration: str = "none"
    # Extra attempts after the first failure (0 keeps the old fail-fast behavior).
    max_retries: int = 3
    # Max texts per embedding HTTP request. <=0 disables batching and sends
    # every chunk of a file in one request (old behavior).
    batch_size: int = 32
    # Base seconds for the exponential backoff between retries.
    retry_backoff: float = 1.0
    capability_profile: str = ""
    adapter: str = "openai_text"
    client_slicing: bool = False
    query_template: str = "{text}"
    document_template: str = "{text}"
    model_revision: str = ""
    endpoint_revision: str = ""
    preprocess_version: str = "text-v1"
    # ---- Native media declarations (E07)。全部留空 = 本配置不声明任何原生媒体能力。
    # 媒体能力只由这些**显式字段**决定：不按 model 名推、不按维度推 alignment。
    media_modalities: tuple[str, ...] = ()
    media_alignment_space_id: str = ""
    media_preprocess_version: str = ""
    media_endpoint_revision: str = ""
    media_allowed_mime_types: tuple[str, ...] = ()
    media_max_input_bytes: int = 0
    media_max_batch_size: int = 0
    media_model_reference: str = ""
    media_endpoint_fixture_reference: str = ""
    media_alignment_reference: str = ""
    media_license_reference: str = ""
    # ---- Media provider connection keys (E16)
    media_adapter: str = ""
    media_endpoint: str = ""
    media_model: str = ""
    media_dimension: int | None = None
    media_api_key_env: str = ""
    media_api_key: str = ""

    def __post_init__(self) -> None:
        from .embedding_capabilities import validate_media_modalities, validate_text_template
        validate_text_template(self.query_template)
        validate_text_template(self.document_template)
        if self.input_modality_declaration not in _INPUT_MODALITY_DECLARATION_VALUES:
            raise ValueError(
                "embedding.input_modality_declaration must be one of "
                f"{sorted(_INPUT_MODALITY_DECLARATION_VALUES)}, got "
                f"{self.input_modality_declaration!r}"
            )
        for name in ("model_revision", "endpoint_revision", "preprocess_version",
                     "media_alignment_space_id", "media_preprocess_version", "media_endpoint_revision",
                     "media_model_reference", "media_endpoint_fixture_reference",
                     "media_alignment_reference", "media_license_reference",
                     "media_adapter", "media_endpoint", "media_model",
                     "media_api_key_env", "media_api_key"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"embedding.{name} must be a string")
        if self.media_dimension is not None:
            if isinstance(self.media_dimension, bool) or not isinstance(self.media_dimension, int) or self.media_dimension < 1:
                raise ValueError("embedding.media_dimension must be an integer >= 1 or None")
        for name in ("media_modalities", "media_allowed_mime_types"):
            value = getattr(self, name)
            if isinstance(value, str) or not isinstance(value, tuple):
                raise ValueError(f"embedding.{name} must be a tuple of strings")
            if any(not isinstance(item, str) or not item for item in value):
                raise ValueError(f"embedding.{name} must contain non-empty strings")
        if self.media_modalities:
            validate_media_modalities(("text", *self.media_modalities))
        for name in ("media_max_input_bytes", "media_max_batch_size"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"embedding.{name} must be a non-negative integer")
        if not isinstance(self.client_slicing, bool):
            raise ValueError("embedding.client_slicing must be a boolean")
        if not isinstance(self.capability_profile, str) or not isinstance(self.adapter, str) or not self.adapter:
            raise ValueError("embedding profile and adapter must be strings; adapter must not be empty")


def _positive_fields(config: Any, prefix: str, names: tuple[str, ...]) -> None:
    for name in names:
        value = getattr(config, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{prefix}.{name} must be an integer >= 1")


@dataclass(slots=True)
class ChunkingConfig:
    mode: str = "estimated_tokens"
    target_tokens: int = 384
    overlap_tokens: int = 64
    hard_limit_tokens: int = 768
    #: 估算器真实名称。`unicode-estimate-v1` 是当前实现（纯标准库 Unicode 权重估算，
    #: **未离线校准**）；`calibrated-v1` 只是旧库缓存里遗留的别名，读旧库时原样保留、
    #: 不触发重嵌，也不据此宣称「已校准」。
    estimator_profile: str = "unicode-estimate-v1"
    mode_explicit: bool = False
    legacy_explicit: bool = False
    #: 实际驱动 legacy 字符切块的参数（由 Facade 从 config.chunk_size/overlap 注入），
    #: 只参与切块身份指纹，不进缓存 meta，避免既有库被判失效。
    legacy_chunk_size: int = 0
    legacy_chunk_overlap: int = 0

    def __post_init__(self) -> None:
        if self.mode == "legacy":
            self.mode = "legacy_chars"
        if self.mode not in {"legacy_chars", "estimated_tokens"}:
            raise ValueError("chunking.mode must be legacy_chars or estimated_tokens")
        _positive_fields(self, "chunking", ("target_tokens", "hard_limit_tokens"))
        if isinstance(self.overlap_tokens, bool) or not isinstance(self.overlap_tokens, int):
            raise ValueError("chunking.overlap_tokens must be an integer")
        if not 0 <= self.overlap_tokens < self.target_tokens <= self.hard_limit_tokens:
            raise ValueError("chunking requires 0 <= overlap_tokens < target_tokens <= hard_limit_tokens")
        if self.estimator_profile not in {"unicode-estimate-v1", "calibrated-v1"}:
            raise ValueError("chunking.estimator_profile must be unicode-estimate-v1")
        if not isinstance(self.mode_explicit, bool):
            raise ValueError("chunking.mode_explicit must be a boolean")
        if not isinstance(self.legacy_explicit, bool):
            raise ValueError("chunking.legacy_explicit must be a boolean")
        for name in ("legacy_chunk_size", "legacy_chunk_overlap"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"chunking.{name} must be a non-negative integer")


@dataclass(slots=True)
class MediaConfig:
    inline_max_bytes: int = 8 * 1024 * 1024
    refs_limit: int = 20
    preview_enabled: bool = True
    preview_max_edge: int = 1600
    preview_max_bytes: int = 524288

    def __post_init__(self) -> None:
        _positive_fields(self, "media", ("inline_max_bytes", "refs_limit", "preview_max_edge", "preview_max_bytes"))
        if self.refs_limit > 100:
            raise ValueError("media.refs_limit must be in [1, 100]")
        if not isinstance(self.preview_enabled, bool):
            raise ValueError("media.preview_enabled must be a boolean")


_RERANKER_MODALITIES = frozenset({"text", "image", "audio"})
_RERANKER_MEDIA_POLICIES = frozenset({"proxy_text", "vector_only", "caption", "placeholder"})


@dataclass(slots=True)
class RerankerConfig:
    enabled: bool = False
    endpoint: str = ""
    model: str = ""
    api_key: str = ""
    timeout: float = 30.0
    # rerank 走的是 kb_search 的同步交互路径，重试次数必须能单独控制：
    # 此前 create_reranker_provider 从不透传，永远硬编码 3 次 × timeout，
    # 端点不可达时一次搜索卡 4×timeout（timeout=30 约 126 秒），且异常被
    # rerank_chunks 吞成"搜索卡死"。默认 1 次重试是交互路径的合理折中。
    max_retries: int = 1
    retry_backoff: float = 1.0
    modalities: tuple[str, ...] = ("text",)
    media_policy: str = "proxy_text"

    def __post_init__(self) -> None:
        if isinstance(self.modalities, str) or not isinstance(self.modalities, (tuple, list)):
            raise ValueError(
                f"reranker.modalities must be a non-empty tuple of strings, got {self.modalities!r}"
            )
        normalized = tuple(
            item.strip().lower() if isinstance(item, str) else item
            for item in self.modalities
        )
        if not normalized or any(
            not isinstance(item, str) or item not in _RERANKER_MODALITIES for item in normalized
        ):
            raise ValueError(
                f"reranker.modalities must be a non-empty subset of {sorted(_RERANKER_MODALITIES)}, "
                f"got {self.modalities!r}"
            )
        self.modalities = normalized
        if not isinstance(self.media_policy, str):
            raise ValueError(f"reranker.media_policy must be a string, got {self.media_policy!r}")
        policy = self.media_policy.strip().lower()
        if policy not in _RERANKER_MEDIA_POLICIES:
            raise ValueError(
                f"reranker.media_policy must be one of {sorted(_RERANKER_MEDIA_POLICIES)}, "
                f"got {self.media_policy!r}"
            )
        self.media_policy = policy


@dataclass(slots=True)
class VectorConfig:
    # 向量存储后端："memory"（默认，numpy 暴力扫描 + 现有 .bin 缓存）或
    # "sqlite_vec"（可选依赖 sqlite-vec，未安装时自动回退 memory）。
    backend: str = "memory"


def resolve_default_cache_dir() -> str:
    """默认缓存根：env 覆盖 > 新名 ~/.mortis_rag_mcp_cache >（旧名独占时）原子搬迁。
    延迟至运行时调用，严禁在模块顶层 import 时产生文件系统副作用。

    env 覆盖（MORTIS_RAG_CACHE_DIR 新名优先 / VAULT_MCP_CACHE_DIR 旧名兼容）**必须短路在
    改名逻辑之前**：下面的 os.rename 是真实副作用，用 env 显式指定缓存根的会话（测试隔离、
    多实例并行）不该顺带搬动宿主的 ~/.vault_mcp_cache。只作用于「未显式配置 [cache] dir」
    的场景——配置文件里写了 dir 时以配置为准（load_config 的口径）。
    """
    override = (os.getenv("MORTIS_RAG_CACHE_DIR", "").strip()
                or os.getenv("VAULT_MCP_CACHE_DIR", "").strip())
    if override:
        return str(Path(override).expanduser())
    new = Path.home() / ".mortis_rag_mcp_cache"
    old = Path.home() / ".vault_mcp_cache"
    if not new.exists() and old.exists():
        try:
            old.rename(new)
        except OSError:
            if new.exists():
                return str(new)
            return str(old)
    return str(new)


DEFAULT_CACHE_DIR = os.path.join(os.path.expanduser("~"), ".mortis_rag_mcp_cache")


_WINDOWS_RESERVED_NAMES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


def is_windows_reserved_segment(segment: str) -> bool:
    """路径段是否为 Windows 设备名（`NUL`、`CON`、`aux.txt`…）。

    Win32 下这些名字不能作为普通文件/目录名：`vault/NUL` 之类会解析到设备而不是
    库内文件，让「库内相对路径」的沙箱归属判断失去意义。POSIX 上 `aux.pdf` 是
    合法文件名，因此只在 Windows 生效。
    """
    if os.name != "nt":
        return False
    stem = segment.split(".", 1)[0].rstrip(" ").upper()
    return stem in _WINDOWS_RESERVED_NAMES


def unsafe_cache_subdir(value: str) -> bool:
    """`cache.subdir` 违反「安全相对子树」约束（§11.2，C91）。

    绝对路径、盘符、UNC、NUL、`.`/`..`、Windows 设备名会让「显式 vault 的库内
    缓存」逃出库根或落到与笔记同层：此时 cache 子树的 ignore/exempt 豁免、watch
    的跳过判断全部失准——等于把库内持久缓存写进未声明的目录。校验必须发生在
    配置加载期，而不是等到写盘时。
    """
    text = str(value).replace("\\", "/")
    if not text or "\x00" in text:
        return True
    if text.startswith("/"):              # POSIX 绝对路径，以及 UNC 的 //host/share
        return True
    if ":" in text.split("/", 1)[0]:      # Windows 盘符（C:\ 与 C:\x 均含冒号）
        return True
    parts = [part for part in text.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        return True
    if any(is_windows_reserved_segment(part) for part in parts):
        return True
    return False


@dataclass(slots=True)
class CacheConfig:
    # Programmatically constructed configs (e.g. unit tests) default to disabled;
    # load_config() enables it by default unless the TOML explicitly disables it.
    dir: str = DEFAULT_CACHE_DIR
    enabled: bool = False
    embedding_max_workers: int = 6
    # "home": cache files under `dir` (default ~/.vault_mcp_cache).
    # "vault": cache files under a hidden `.mcp_cache/` subfolder of each vault,
    # which keeps every sub-library's vectors next to its own notes.
    placement: str = "home"
    subdir: str = ".mcp_cache"
    # Cache namespace: a stable subfolder under the cache root so different
    # projects / agents never collide with each other's entries. Keep "default"
    # for personal single-tenant use; change it only when sharing a machine.
    namespace: str = "default"
    # Optional explicit cache identity. When set, the cache file name is derived
    # from this value instead of the vault path, making the cache immune to path
    # spelling differences (case, symlinks, trailing separators) across agents.
    id: str = ""
    # Optional cleanup: delete stale cache files older than this many days.
    # 0 disables the sweep.
    max_age_days: int = 0

    def __post_init__(self) -> None:
        # 库内缓存的子目录必须是**安全相对子树**（§11.2）。AppConfig 也会校验一次
        # （唯一被 load_config/服务消费的入口），这里让 dataclass 自身也不可被塞进
        # 逃逸值：否则 `vault/.mcp_cache` 的子树豁免、watch 跳过判断会全部失准。
        if self.placement == "vault" and unsafe_cache_subdir(self.subdir):
            raise ValueError(
                "cache.subdir must be a safe relative sub-tree "
                f"(no absolute path, drive letter, NUL or '..'): {self.subdir!r}"
            )


@dataclass(slots=True)
class DocStoreConfig:
    """版本化文档库（解析事实）的容量策略（v0.9.0 C92，§12.3 / §17.4）。

    文档库不是可随时重建的派生索引：删掉它等于丢弃已付费的解析全文与媒体
    （§11.2「删除它可能重新产生解析费用」）。因此这里只表达**逻辑容量上限**，
    超额时拒绝新的提交；隐式清理被明确禁止，真正的资产清除必须走显式
    `purge_documents` 授权（C97 落地）。
    """

    # 单库文档库逻辑容量上限（MiB）：含 active revision、上一 committed 版本、
    # staged 候选与媒体 blob。0 **不是**「无限制」——关闭限额等于让计费资产无声
    # 撑爆磁盘，所以配置解析直接拒绝 <1（§17.4「0不得关闭安全限制」同口径）。
    max_size_mb: int = 2048

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_size_mb, bool)
            or not isinstance(self.max_size_mb, int)
            or self.max_size_mb < 1
        ):
            raise ValueError(
                f"doc_store.max_size_mb must be an integer >= 1, got {self.max_size_mb!r}"
            )

    @property
    def max_size_bytes(self) -> int:
        return self.max_size_mb * 1024 * 1024


_INGEST_STORAGE_VALUES = {"legacy", "virtual"}
_INGEST_NETWORK_POLICY_VALUES = {"configured", "local_only"}


@dataclass(slots=True)
class IngestConfig:
    enabled: bool = False                # 默认关闭：PDF 摄取层opt-in，README/QUICKSTART 必须明确
    api_key: str = ""                    # MinerU v4 token（支持 ${ENV_VAR} 插值）；空串 → Agent 免登通道
    model_version: str = "vlm"           # v4 模型：pipeline / vlm（官方推荐 vlm）
    language: str = "ch"
    is_ocr: bool = False
    enable_formula: bool = True
    enable_table: bool = True
    poll_interval: float = 3.0           # 轮询间隔（秒）
    poll_timeout: float = 600.0          # 单文件解析最长等待（秒）
    output_dirname: str = ".mortis-parsed"  # 产物子目录（vault 根下，镜像源结构）
    pymupdf_fallback: bool = True        # 云端通道全失败时本地兜底（需可选依赖 pymupdf）
    convert_small_tables: bool = True    # 小表格 HTML→markdown pipe；含跨行跨列的保留 HTML
    table_convert_max_cells: int = 60
    auto_watch: bool = False             # 自动摄取（默认关闭：需显式授权）
    max_file_size_mb: int = 20           # 单文件尺寸上限（MiB，默认20；0表示不限）
    # --- v0.9.0 C93/C94 新增（§17.4）------------------------------------------------
    # storage：解析事实落点。C96 落地后默认改为 **virtual**：虚拟文档已通过
    # server/indexer 读取适配器按 revision/SHA 可读，不再依赖物理镜像；仍保留
    # `storage = "legacy"` 作为回退（旧物理镜像路径继续工作，不自动迁移/删除）。
    storage: str = "virtual"             # legacy | virtual
    network_policy: str = "configured"   # configured | local_only（local_only 在入队前拒云路径）
    archive_max_mb: int = 32             # 压缩响应上限（安全配额，0 不关闭限制）
    extracted_max_mb: int = 200          # 累计解压上限
    markdown_max_mb: int = 16            # 单 markdown 上限
    json_max_mb: int = 8                 # 单 JSON 上限
    media_max_mb: int = 8                # 单媒体上限
    memory_budget_mb: int = 128          # 全局受控缓冲预算（不是 RSS 承诺）
    queue_limit: int = 1000              # 队列容量上限
    max_parse_workers: int = 1           # 同时解析数（本 Lane 只实现 1）
    routing: str = "auto"

    def __post_init__(self) -> None:
        if self.routing == "cloud":
            self.routing = "mineru"
        if self.routing not in {"auto", "mineru", "local"}:
            raise ValueError("ingest.routing must be auto, mineru or local")
        for name in ("enabled", "auto_watch", "is_ocr", "enable_formula", "enable_table", "pymupdf_fallback", "convert_small_tables"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"ingest.{name} must be a boolean")
        if not isinstance(self.auto_watch, bool):
            raise ValueError(f"ingest.auto_watch must be a boolean, got {self.auto_watch!r}")
        if (
            isinstance(self.max_file_size_mb, bool)
            or not isinstance(self.max_file_size_mb, int)
            or self.max_file_size_mb < 0
        ):
            raise ValueError(f"ingest.max_file_size_mb must be an integer >= 0, got {self.max_file_size_mb!r}")
        if self.storage not in _INGEST_STORAGE_VALUES:
            raise ValueError(
                f"ingest.storage must be one of {sorted(_INGEST_STORAGE_VALUES)}, got {self.storage!r}"
            )
        if self.network_policy not in _INGEST_NETWORK_POLICY_VALUES:
            raise ValueError(
                "ingest.network_policy must be one of "
                f"{sorted(_INGEST_NETWORK_POLICY_VALUES)}, got {self.network_policy!r}"
            )

    @property
    def max_file_size_bytes(self) -> int:
        """Max file size in bytes (1024*1024 per MiB). 0 means unlimited."""
        return self.max_file_size_mb * 1024 * 1024


DEFAULT_EXCLUDE_PATTERNS = [
    ".obsidian",
    # Obsidian 的默认回收站：里面的"已删除"笔记不该再被检索（隐私）。
    ".trash",
    # git / 同步盘元数据目录：rglob 无法剪枝时只做事后过滤，会在每次
    # 轮询里遍历 .git/objects 下数十万对象。
    ".git",
    ".stversions",
    ".stfolder",
    "node_modules",
    ".DS_Store",
]
DEFAULT_EXCLUDE_TAGS = ["no-rag", "private", "draft", "私密", "豁免"]
DEFAULT_EXCLUDE_FRONTMATTER_KEYS = ["rag_exclude", "rag_ignore", "no_rag"]


@dataclass(slots=True)
class IndexConfig:
    # kb_read 单次读取最大字符数截断阈值，防止整篇大文件撑爆模型上下文或击穿宿主缓冲区。
    # 默认 20000 字符；可在 [index] 节中配置 read_max_chars。
    read_max_chars: int = 20000

    def __post_init__(self) -> None:
        # 防御正整数：下限 100，上限 1000000，非法值退回默认 20000
        # 避免配置手误（负数、非法类型、超大值）导致服务抛异常无法启动
        try:
            val = int(self.read_max_chars)
            if isinstance(self.read_max_chars, bool) or val < 100 or val > 1_000_000:
                self.read_max_chars = 20000
            else:
                self.read_max_chars = val
        except (TypeError, ValueError, OverflowError):
            self.read_max_chars = 20000


@dataclass(slots=True)
class DiagConfig:
    enabled: bool = False
    dir: str = "~/.mortis_rag_mcp"
    max_bytes: int = 1048576  # 1MB
    files: int = 2
    retention_days: int = 7


REQUEST_CONTROL_MODES = ("bounded_resume", "legacy_profile")
BACKGROUND_EMBEDDING_MODES = ("enabled", "manual")


@dataclass(slots=True)
class RequestControlConfig:
    """外部请求控制（v0.9.2 §8）。

    只描述**策略与预算**，绝不进入 `ResolvedEmbeddingProfile` / 媒体 profile /
    derived fingerprint，也不加入会触发重嵌的 embedding repr——否则改一个预算数字
    就会让整个库重新付费重算。

    * `mode`：`bounded_resume` = 组件级占用 + 持久 unknown hold（目标默认）；
      `legacy_profile` = 临时回滚兼容模式，恢复旧 profile 级未决暂停。
    * `background_embedding`：`manual` 时后台不自动计算外部文档/媒体向量，
      普通读取 / stats / watch 启动也不隐式付费（文档与原生媒体两条路径共用判据）。
    * 预算是**操作内计数器**，不是账户金额预算/票据；`background_max_posts_per_round`
      对文档与媒体 POST **共享**，`query_max_posts` 限制一次 fan-out 检索里的付费查询嵌入数。
    * `paused_profiles` 是明确的暂停清单（精确 fingerprint），不是审批清单。
    * `audit_retention_days` 由显式动作执行（`kb_request_control action=prune_audit`
      / CLI `--request-control prune_audit --apply`），只清终态审计行；0 = 全保留。
    """

    #: P4 联合验收通过后切换为目标默认：组件级占用 + 持久 unknown hold。
    #: `legacy_profile` 只作为临时回滚兼容模式保留。
    mode: str = "bounded_resume"
    background_embedding: str = "enabled"
    background_max_posts_per_round: int = 32
    query_max_posts: int = 8
    audit_retention_days: int = 30
    paused_profiles: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in REQUEST_CONTROL_MODES:
            raise ValueError(
                f"request_control.mode must be one of {list(REQUEST_CONTROL_MODES)}, got {self.mode!r}")
        if self.background_embedding not in BACKGROUND_EMBEDDING_MODES:
            raise ValueError(
                "request_control.background_embedding must be one of "
                f"{list(BACKGROUND_EMBEDDING_MODES)}, got {self.background_embedding!r}")
        for name, value, low, high in (
            ("background_max_posts_per_round", self.background_max_posts_per_round, 1, 1024),
            ("query_max_posts", self.query_max_posts, 1, 128),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"request_control.{name} must be an integer in [{low}, {high}], got {value!r}")
        if isinstance(self.audit_retention_days, bool) or not isinstance(self.audit_retention_days, int) \
                or self.audit_retention_days < 0:
            raise ValueError(
                f"request_control.audit_retention_days must be a non-negative integer, "
                f"got {self.audit_retention_days!r}")
        if isinstance(self.paused_profiles, str):
            object.__setattr__(self, "paused_profiles", (self.paused_profiles,))
        cleaned: list[str] = []
        for item in self.paused_profiles or ():
            if not isinstance(item, str) or not item:
                raise ValueError(f"request_control.paused_profiles entries must be non-empty strings, got {item!r}")
            cleaned.append(item)
        object.__setattr__(self, "paused_profiles", tuple(cleaned))


@dataclass(slots=True)
class NavigationConfig:
    """派生链接导航、跨篇向量近邻与查询期别名扩展配置（纯检索增强，不入缓存/embedding指纹）。"""

    enabled: bool = True
    links_enabled: bool = True
    nav_max_bytes: int = 600
    max_outlinks: int = 5
    max_backlinks: int = 5
    semantic_neighbors: int = 3
    semantic_min_score: float = 0.55
    alias_expansion_enabled: bool = True
    alias_max_expansions: int = 5
    glossary_filename: str = "_glossary.md"

    def __post_init__(self) -> None:
        for name in ("enabled", "links_enabled", "alias_expansion_enabled"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"navigation.{name} must be a boolean")
        for name, low, high in (
            ("nav_max_bytes", 128, 16384),
            ("max_outlinks", 0, 50),
            ("max_backlinks", 0, 50),
            ("semantic_neighbors", 0, 20),
            ("alias_max_expansions", 0, 20),
        ):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or not low <= val <= high:
                raise ValueError(f"navigation.{name} must be an integer in [{low}, {high}], got {val!r}")
        if (
            isinstance(self.semantic_min_score, bool)
            or not isinstance(self.semantic_min_score, (int, float))
            or not math.isfinite(float(self.semantic_min_score))
            or not -1.0 <= float(self.semantic_min_score) <= 1.0
        ):
            raise ValueError(
                f"navigation.semantic_min_score must be a finite number in [-1.0, 1.0], "
                f"got {self.semantic_min_score!r}"
            )
        self.semantic_min_score = float(self.semantic_min_score)
        if not isinstance(self.glossary_filename, str):
            raise ValueError("navigation.glossary_filename must be a string")
        gf = self.glossary_filename.strip().replace("\\", "/")
        if gf and (gf.startswith("/") or ".." in gf.split("/") or "\x00" in gf):
            raise ValueError(f"navigation.glossary_filename must be a safe relative path: {gf!r}")
        self.glossary_filename = gf


SYNC_ROLES = ("publisher", "consumer")


@dataclass(slots=True)
class SyncConfig:
    """WebDAV cross-device index sync configuration (never enters cache/embedding fingerprints)."""

    enabled: bool = False
    role: str = "consumer"
    webdav_url: str = ""
    username: str = ""
    password: str = field(default="", repr=False)
    password_file: str = ""
    allow_insecure_http: bool = False
    base_dir: str = "/mortis-rag-sync"
    timeout: float = 30.0
    max_retries: int = 3
    retry_backoff: float = 1.0
    part_size_mb: int = 16
    auto_pull_on_start: bool = True
    compact_warn_deltas: int = 30
    compact_warn_ratio: float = 0.3
    max_delta_bytes: int = 256 * 1024 * 1024
    max_base_bytes: int = 1024 * 1024 * 1024
    password_plaintext_warning: bool = False

    def __post_init__(self) -> None:
        if self.role not in SYNC_ROLES:
            raise ValueError(f"sync.role must be one of {list(SYNC_ROLES)}, got {self.role!r}")
        for name in ("enabled", "allow_insecure_http", "auto_pull_on_start", "password_plaintext_warning"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"sync.{name} must be a boolean")
        for name in ("webdav_url", "username", "password", "password_file", "base_dir"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"sync.{name} must be a string")
        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, (int, float))
            or not math.isfinite(float(self.timeout))
            or float(self.timeout) <= 0
            or float(self.timeout) > 300
        ):
            raise ValueError(f"sync.timeout must be in (0, 300], got {self.timeout!r}")
        self.timeout = float(self.timeout)
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int) or not 0 <= self.max_retries <= 10:
            raise ValueError(f"sync.max_retries must be an integer in [0, 10], got {self.max_retries!r}")
        if (
            isinstance(self.retry_backoff, bool)
            or not isinstance(self.retry_backoff, (int, float))
            or not math.isfinite(float(self.retry_backoff))
            or float(self.retry_backoff) <= 0
            or float(self.retry_backoff) > 60
        ):
            raise ValueError(f"sync.retry_backoff must be in (0, 60], got {self.retry_backoff!r}")
        self.retry_backoff = float(self.retry_backoff)
        for name, low, high in (
            ("part_size_mb", 1, 512),
            ("compact_warn_deltas", 1, 10000),
            ("max_delta_bytes", 1024, 4 * 1024 * 1024 * 1024),
            ("max_base_bytes", 1024, 8 * 1024 * 1024 * 1024),
        ):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or not low <= val <= high:
                raise ValueError(f"sync.{name} must be an integer in [{low}, {high}], got {val!r}")
        if (
            isinstance(self.compact_warn_ratio, bool)
            or not isinstance(self.compact_warn_ratio, (int, float))
            or not math.isfinite(float(self.compact_warn_ratio))
            or float(self.compact_warn_ratio) <= 0
        ):
            raise ValueError(
                f"sync.compact_warn_ratio must be a positive finite number, got {self.compact_warn_ratio!r}"
            )
        self.compact_warn_ratio = float(self.compact_warn_ratio)


def resolve_sync_password(sync_cfg: SyncConfig) -> str:
    """Resolve WebDAV password from ``sync_cfg.password`` or ``sync_cfg.password_file``."""
    if sync_cfg.password:
        return sync_cfg.password
    if sync_cfg.password_file:
        path = Path(sync_cfg.password_file).expanduser()
        return path.read_text(encoding="utf-8").rstrip("\r\n")
    return ""


@dataclass(slots=True)
class AtlasConfig:
    """透明 ``_atlas/`` Markdown 线索页护栏配置（Stage 4B；绝不进入缓存/embedding指纹）。"""

    enabled: bool = True
    prefixes: tuple[str, ...] = ("_atlas/",)
    max_hints: int = 3

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("atlas.enabled must be a boolean")
        if isinstance(self.prefixes, str):
            raw_prefixes: tuple[Any, ...] = (self.prefixes,)
        elif isinstance(self.prefixes, (tuple, list)):
            raw_prefixes = tuple(self.prefixes)
        else:
            raise ValueError(f"atlas.prefixes must be an array of strings, got {self.prefixes!r}")
        cleaned: list[str] = []
        for item in raw_prefixes:
            if not isinstance(item, str):
                raise ValueError(f"atlas.prefixes entries must be strings, got {item!r}")
            p = item.replace("\\", "/").strip().strip("/")
            if not p or "\x00" in p or ".." in p.split("/"):
                raise ValueError(f"atlas.prefixes entry must be a safe relative prefix: {item!r}")
            cleaned.append(p + "/")
        if not cleaned:
            raise ValueError("atlas.prefixes must not be empty")
        self.prefixes = tuple(dict.fromkeys(cleaned))
        if isinstance(self.max_hints, bool) or not isinstance(self.max_hints, int) or not 0 <= self.max_hints <= 20:
            raise ValueError(f"atlas.max_hints must be an integer in [0, 20], got {self.max_hints!r}")


@dataclass(slots=True)
class AppConfig:
    # 空串 = 未配置默认库（0.3.0 起 vault 选择完全由用户级注册表接管，
    # 该字段仅作为 legacy [vault].path 的读取出口供自动迁移使用）。
    vault_path: str = ""
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    reranker: RerankerConfig = field(default_factory=RerankerConfig)
    vector: VectorConfig = field(default_factory=VectorConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    doc_store: DocStoreConfig = field(default_factory=DocStoreConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    index: IndexConfig = field(default_factory=IndexConfig)
    diag: DiagConfig = field(default_factory=DiagConfig)
    chunking: ChunkingConfig = field(default_factory=ChunkingConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    # 混合检索开关：true（默认）用 FTS5 BM25 + 向量余弦 + bigram 词法三路 RRF
    # 融合；false 完整还原旧的「词法软信号 + 余弦」行为。
    use_hybrid: bool = True
    chunk_size: int = 1200
    chunk_overlap: int = 0
    # 图片 alt/图注注入（opt-in，默认关）：开启后在每张图片所在行后插入一行
    # `[图片: alt 图注 (文件名)]`，让图片的 alt/图注变得可检索。注意这会改变
    # chunk content → chunk.id，等价于全库重新 embedding——所以默认必须关闭。
    inject_image_captions: bool = False
    # Hybrid search tuning: how many candidates each RRF route (FTS5 BM25 /
    # vector cosine / bigram lexical) contributes to the fused pool, and the
    # cap on how many chunks a single rerank API call may carry.
    rrf_per_route: int = 40
    rerank_cap: int = 60
    # 单次 kb_search 允许返回的最大条数。客户端（或被提示注入的 LLM）传来的
    # top_k / limit 一律夹到这个范围内，避免 10**9 这类值让 sqlite-vec 去建
    # 千万级 KNN 堆，或让单次响应变成几 MB。
    max_top_k: int = 200
    debounce_seconds: float = 0.5
    # 文件监听方式："auto"（默认）= Windows 原生 ReadDirectoryChangesW 可用就用，
    # 否则退回轮询；"native" = 优先原生，启动失败退回轮询；"poll" = 始终轮询
    #（0.4.1 及以前的行为）。
    watch_method: str = "auto"
    # 原生监听生效期间的低频兜底：每隔这么多秒做一次全量 sha256 对账，覆盖
    # 原生事件可能丢失的极端情况。<=0 关闭兜底同步（只保留事件驱动）。
    watch_fallback_interval: float = 30.0
    # 是否启用自动增量同步与文件监听：false 时仅加载已有磁盘索引供检索，
    # 不在启动、监听或检索路径中触发后台 sync()。
    sync_enabled: bool = True
    exclude_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_PATTERNS))
    exclude_tags: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_TAGS))
    exclude_frontmatter_keys: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_FRONTMATTER_KEYS))
    ignore_file: str = ".vaultignore"
    #: 外部请求控制策略与预算（v0.9.2）。追加在字段尾部，不影响既有位置参数。
    request_control: RequestControlConfig = field(default_factory=RequestControlConfig)
    #: 轻路标导航与查询期别名扩展（Stage 2）。追加在尾部，绝不进入缓存或 embedding 指纹。
    navigation: NavigationConfig = field(default_factory=NavigationConfig)
    #: WebDAV 跨设备索引同步（Stage 3B）。追加在尾部，绝不进入缓存或 embedding 指纹。
    sync: SyncConfig = field(default_factory=SyncConfig)
    #: 透明 _atlas/ 线索页防呆护栏（Stage 4B）。追加在尾部，绝不进入缓存或 embedding 指纹。
    atlas: AtlasConfig = field(default_factory=AtlasConfig)

    def __post_init__(self) -> None:
        self.vault_path = os.fspath(self.vault_path)
        if (not self.chunking.mode_explicit and not self.chunking.legacy_explicit
                and (self.chunk_size, self.chunk_overlap) != (1200, 0)):
            self.chunking = replace(self.chunking, mode="legacy_chars", legacy_explicit=True)
        if self.embedding.mode not in {"static", "external"}:
            raise ValueError("embedding.mode must be 'static' or 'external'")
        if self.embedding.dimension < 1:
            raise ValueError("embedding.dimension must be positive")
        # 重试次数必须封顶：每次尝试都吃满一个 timeout，而调用链一直握着
        # _sync_lock，max_retries=1000 会把整个服务挂死数小时。
        if not 0 <= self.embedding.max_retries <= 10:
            raise ValueError("embedding.max_retries must be in [0, 10]")
        if self.embedding.batch_size < 0:
            raise ValueError("embedding.batch_size must be >= 0")
        if self.embedding.retry_backoff <= 0:
            raise ValueError("embedding.retry_backoff must be positive")
        if not 0 < self.embedding.timeout <= 300:
            raise ValueError("embedding.timeout must be in (0, 300]")
        if self.cache.embedding_max_workers < 1:
            raise ValueError("cache.embedding_max_workers must be positive")
        if self.cache.placement not in {"home", "vault"}:
            raise ValueError("cache.placement must be 'home' or 'vault'")
        if not self.cache.subdir:
            raise ValueError("cache.subdir must not be empty")
        if self.cache.placement == "vault" and unsafe_cache_subdir(self.cache.subdir):
            raise ValueError(
                "cache.subdir must be a safe relative sub-tree "
                f"(no absolute path, drive letter, NUL or '..'): {self.cache.subdir!r}"
            )
        if not self.cache.namespace:
            raise ValueError("cache.namespace must not be empty")
        if self.cache.max_age_days < 0:
            raise ValueError("cache.max_age_days must be >= 0")
        if self.vector.backend not in {"memory", "sqlite_vec"}:
            raise ValueError("vector.backend must be 'memory' or 'sqlite_vec'")
        if self.chunk_size < 1:
            raise ValueError("chunk_size must be positive")
        if self.chunk_overlap < 0 or self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be in [0, chunk_size)")
        if self.rrf_per_route < 1:
            raise ValueError("rrf_per_route must be >= 1")
        if self.rerank_cap < 1:
            raise ValueError("rerank_cap must be >= 1")
        if not 1 <= self.max_top_k <= 5000:
            raise ValueError("max_top_k must be in [1, 5000]")
        if self.watch_method not in {"auto", "native", "poll"}:
            raise ValueError("watch_method must be 'auto', 'native' or 'poll'")
        if self.watch_fallback_interval < 0:
            raise ValueError("watch_fallback_interval must be >= 0")
        if not isinstance(self.sync_enabled, bool):
            raise ValueError("sync_enabled must be a boolean")
        if not isinstance(self.request_control, RequestControlConfig):
            raise ValueError("request_control must be a RequestControlConfig")
        if not isinstance(self.navigation, NavigationConfig):
            raise ValueError("navigation must be a NavigationConfig")
        if not isinstance(self.sync, SyncConfig):
            raise ValueError("sync must be a SyncConfig")
        if not isinstance(self.atlas, AtlasConfig):
            raise ValueError("atlas must be an AtlasConfig")
        out_dir = (self.ingest.output_dirname or "").strip("/\\ ")
        if not out_dir or ".." in Path(out_dir).parts or out_dir in (".", "/"):
            self.ingest.output_dirname = ".mortis-parsed"
        else:
            self.ingest.output_dirname = out_dir
        if not isinstance(self.ingest.auto_watch, bool):
            raise ValueError(f"ingest.auto_watch must be a boolean, got {self.ingest.auto_watch!r}")
        if (
            isinstance(self.ingest.max_file_size_mb, bool)
            or not isinstance(self.ingest.max_file_size_mb, int)
            or self.ingest.max_file_size_mb < 0
        ):
            raise ValueError(f"ingest.max_file_size_mb must be an integer >= 0, got {self.ingest.max_file_size_mb!r}")
        if self.ingest.storage not in _INGEST_STORAGE_VALUES:
            raise ValueError(
                f"ingest.storage must be one of {sorted(_INGEST_STORAGE_VALUES)}, got {self.ingest.storage!r}"
            )
        if self.ingest.network_policy not in _INGEST_NETWORK_POLICY_VALUES:
            raise ValueError(
                "ingest.network_policy must be one of "
                f"{sorted(_INGEST_NETWORK_POLICY_VALUES)}, got {self.ingest.network_policy!r}"
            )
        for _key in (
            "archive_max_mb",
            "extracted_max_mb",
            "markdown_max_mb",
            "json_max_mb",
            "media_max_mb",
            "memory_budget_mb",
            "queue_limit",
            "max_parse_workers",
        ):
            _value = getattr(self.ingest, _key, None)
            if isinstance(_value, bool) or not isinstance(_value, int) or _value < 1:
                raise ValueError(
                    f"ingest.{_key} must be an integer >= 1, got {_value!r}"
                )
        if self.ingest.max_parse_workers != 1:
            raise ValueError(
                "ingest.max_parse_workers 目前只支持 1（进程级资源池在 C100 才引入多并发）"
            )
        if self.diag.max_bytes < 1:
            raise ValueError("diag.max_bytes must be positive")
        if self.diag.files < 1:
            raise ValueError("diag.files must be >= 1")
        if self.diag.retention_days < 0:
            raise ValueError("diag.retention_days must be >= 0")
        if not self.diag.dir:
            raise ValueError("diag.dir must not be empty")


def _env(value: Any) -> Any:
    if isinstance(value, str):
        def _replace_var(m: re.Match) -> str:
            var_name = m.group(1)
            val = os.getenv(var_name)
            if val is None:
                sys.stderr.write(f"[Mortis'RAG Config WARNING] Environment variable ${{{var_name}}} is not set.\n")
                return ""
            return val
        return re.sub(r"\$\{([^}]+)\}", _replace_var, value)
    return value


def _without_toml_comment(line: str) -> str:
    """Strip comments only outside TOML basic/literal strings (Python 3.10)."""
    quote = ""
    escaped = False
    for index, char in enumerate(line):
        if quote:
            if escaped:
                escaped = False
            elif quote == '"' and char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#":
            return line[:index].rstrip()
    return line


def _fallback_toml(text: str) -> dict[str, Any]:
    """Small TOML subset for Python 3.10 when tomli is not installed."""
    import ast

    result: dict[str, Any] = {}
    section: dict[str, Any] = result
    for raw in text.splitlines():
        line = _without_toml_comment(raw).strip()
        if not line or line.startswith("#"):
            continue
        # [[array-of-table]]: append a fresh dict to the named list.
        if line.startswith("[[") and line.endswith("]]"):
            name = line[2:-2].strip()
            lst = result.setdefault(name, [])
            if not isinstance(lst, list):
                raise ValueError(f"TOML conflict: [[{name}]] over a non-list key")
            section = {}
            lst.append(section)
            continue
        if line.startswith("[") and line.endswith("]"):
            section = result
            for part in line[1:-1].strip().split("."):
                section = section.setdefault(part, {})
            continue
        if "=" not in line:
            continue
        key, raw_value = (part.strip() for part in line.split("=", 1))
        if raw_value.lower() in {"true", "false"}:
            value: Any = raw_value.lower() == "true"
        elif raw_value.startswith("[") and raw_value.endswith("]"):
            value = [item.strip().strip('"\'') for item in raw_value[1:-1].split(",") if item.strip()]
        else:
            try:
                value = ast.literal_eval(raw_value)
            except (SyntaxError, ValueError):
                value = raw_value.strip('"\'')
        section[key] = value
    return result


def _read_toml(path: Path) -> dict[str, Any]:
    # Windows 编辑器（记事本 / PowerShell `Set-Content -Encoding utf8`）默认写 UTF-8 BOM。
    # 带 BOM 时首个 `[section]` 头不再被识别为段：该段整体丢失，段内键泄漏到顶层，随后
    # 被 flat-legacy 别名读成**另一套配置**（实测：`[cache] enabled = true` 的顶层 `enabled`
    # 被当成 `reranker.enabled`，doctor 直接判 ❌ BROKEN）。这是静默错误配置，比解析失败更危险，
    # 因此统一按 `utf-8-sig` 解码剥掉 BOM。
    text = path.read_bytes().decode("utf-8-sig")
    if tomllib is not None:
        return tomllib.loads(text)
    return _fallback_toml(text)


def read_toml_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Public TOML entry point (registry.py and config share the same parser)."""
    return _read_toml(Path(path))


def resolve_config_path(explicit: str | os.PathLike[str] | None = None) -> Path | None:
    """Configuration resolution chain: --app-config > MORTIS_RAG_CONFIG > VAULT_MCP_CONFIG
    > ~/.mortis_rag_mcp/config.toml > ~/.vault_mcp/config.toml > None (built-in defaults).
    """
    if explicit is not None:
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"Explicit configuration file not found: {candidate}")
        return candidate
    env_path = (os.getenv("MORTIS_RAG_CONFIG", "").strip()
                or os.getenv("VAULT_MCP_CONFIG", "").strip())
    if env_path:
        candidate = Path(env_path).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"Environment configuration file not found: {candidate}")
        return candidate
    candidates = [
        Path.home() / ".mortis_rag_mcp" / "config.toml",
        Path.home() / ".vault_mcp" / "config.toml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _section(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name, {})
    return value if isinstance(value, Mapping) else {}


def _numeric(
    section: dict[str, Any],
    flat: dict[str, Any],
    key: str,
    kind: type,
    default: Any,
    minimum: float | None = None,
    maximum: float | None = None,
) -> Any:
    """读取数值型配置键（分组优先，其次扁平），类型/范围错误给出可读报错。

    此前一律裸写 int()/float()：TOML 里把 max_retries 写成 "3 次" 会抛一段原始
    traceback，把 rrf_per_route 写成 40.5 会被静默截断成 40。
    """
    raw = section.get(key, flat.get(key, default))
    # bool 是 int 的子类：int(True) == 1 会让 `timeout = true` 悄悄变成 1 秒。
    if isinstance(raw, bool):
        raise ValueError(f"config key '{key}' must be a {kind.__name__}, got a boolean")
    try:
        value = kind(raw)
    except (TypeError, ValueError):
        raise ValueError(f"config key '{key}' must be a {kind.__name__}, got {raw!r}") from None
    if kind is int and isinstance(raw, float) and raw != int(raw):
        raise ValueError(f"config key '{key}' must be an integer, got {raw!r}")
    # NaN 与任何值的比较都是 False，min/max 校验会全部放行，必须显式挡掉。
    if kind is float and not math.isfinite(value):
        raise ValueError(f"config key '{key}' must be a finite number, got {raw!r}")
    if minimum is not None and value < minimum:
        raise ValueError(f"config key '{key}' must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"config key '{key}' must be <= {maximum}, got {value}")
    return value


def _boolean(section: Mapping[str, Any], key: str, default: bool) -> bool:
    value = section.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"config key '{key}' must be a boolean, got {value!r}")
    return value


def _string_tuple(section: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """读取字符串数组配置（TOML array），单项字符串按单元素处理；其余类型报错。"""
    if key not in section or section[key] is None:
        return ()
    value = section[key]
    if isinstance(value, str):
        value = (value,)
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"config key '{key}' must be an array of strings, got {value!r}")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"config key '{key}' must contain non-empty strings, got {item!r}")
        result.append(item)
    return tuple(result)


def _string(section: Mapping[str, Any], key: str, default: str = "") -> str:
    value = section.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"config key '{key}' must be a string, got {value!r}")
    return value


def _nonnegative(section: Mapping[str, Any], key: str, default: int = 0) -> int:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"config key '{key}' must be a non-negative integer, got {value!r}")
    return value


def _load_chunking(data: Mapping[str, Any], index: Mapping[str, Any]) -> ChunkingConfig:
    section = _section(data, "chunking")
    alias_present = "legacy_chunking" in section or "legacy_chunking" in index or "legacy_chunking" in data
    alias_data = {**data, **index, **section}
    alias = _boolean(alias_data, "legacy_chunking", False)
    mode = str(section.get("mode", "legacy_chars" if alias or any(key in index or key in data for key in ("chunk_size", "chunk_overlap")) else "estimated_tokens"))
    if alias_present and "mode" in section and ((mode in {"legacy", "legacy_chars"}) != alias):
        raise ValueError("chunking.mode conflicts with legacy_chunking")
    return ChunkingConfig(
        mode=mode,
        target_tokens=_numeric(section, {}, "target_tokens", int, 384, 1),
        overlap_tokens=_numeric(section, {}, "overlap_tokens", int, 64, 0),
        hard_limit_tokens=_numeric(section, {}, "hard_limit_tokens", int, 768, 1),
        estimator_profile=str(section.get("estimator_profile", "unicode-estimate-v1")),
        mode_explicit=("mode" in section or alias_present),
        legacy_explicit=alias_present or any(key in index or key in data for key in ("chunk_size", "chunk_overlap")),
    )


def load_config(path: str | os.PathLike[str] | None = None) -> AppConfig:
    """Load app.toml while accepting both flat and grouped configuration keys."""
    data = _read_toml(Path(path)) if path is not None else {}
    vault = _section(data, "vault")
    embedding = {**data, **_section(data, "embedding")}
    reranker = {**data, **_section(data, "reranker")}
    vector = {**data, **_section(data, "vector")}
    cache = {**data, **_section(data, "cache")}
    doc_store = {**data, **_section(data, "doc_store")}
    index = _section(data, "index")

    vault_path = _env(data.get("vault_path", vault.get("path", "")))
    explicit_api_key = str(_env(embedding.get("api_key", "")))
    explicit_media_api_key = str(_env(embedding.get("media_api_key", "")))
    media_api_key_env = _string(embedding, "media_api_key_env")
    emb = EmbeddingConfig(
        mode=str(embedding.get("mode", "static")).lower(),
        endpoint=str(_env(embedding.get("endpoint", ""))),
        model=str(_env(embedding.get("model", ""))),
        api_key=resolve_api_key(explicit_api_key),
        timeout=_numeric(embedding, data, "timeout", float, 30.0, 0.0, 300.0),
        dimension=_numeric(embedding, data, "dimension", int, 384, 1),
        send_dimensions=bool(embedding.get("send_dimensions", True)),
        input_modality_declaration=str(
            embedding.get("input_modality_declaration", "none")
        ).lower(),
        max_retries=_numeric(embedding, data, "max_retries", int, 3, 0, 10),
        batch_size=_numeric(embedding, data, "batch_size", int, 32, 0),
        retry_backoff=_numeric(embedding, data, "retry_backoff", float, 1.0, 0.0, 60.0),
        capability_profile=str(embedding.get("capability_profile", "")),
        adapter=str(embedding.get("adapter", "openai_text")),
        client_slicing=_boolean(embedding, "client_slicing", False),
        query_template=embedding.get("query_template", "{text}"),
        document_template=embedding.get("document_template", "{text}"),
        model_revision=embedding.get("model_revision", ""),
        endpoint_revision=embedding.get("endpoint_revision", ""),
        preprocess_version=embedding.get("preprocess_version", "text-v1"),
        media_modalities=_string_tuple(embedding, "media_modalities"),
        media_alignment_space_id=_string(embedding, "media_alignment_space_id"),
        media_preprocess_version=_string(embedding, "media_preprocess_version"),
        media_endpoint_revision=_string(embedding, "media_endpoint_revision"),
        media_allowed_mime_types=_string_tuple(embedding, "media_allowed_mime_types"),
        media_max_input_bytes=_nonnegative(embedding, "media_max_input_bytes"),
        media_max_batch_size=_nonnegative(embedding, "media_max_batch_size"),
        media_model_reference=_string(embedding, "media_model_reference"),
        media_endpoint_fixture_reference=_string(embedding, "media_endpoint_fixture_reference"),
        media_alignment_reference=_string(embedding, "media_alignment_reference"),
        media_license_reference=_string(embedding, "media_license_reference"),
        media_adapter=_string(embedding, "media_adapter") if "media_adapter" in embedding else _string(embedding, "media_provider"),
        media_endpoint=str(_env(embedding.get("media_endpoint", ""))),
        media_model=str(_env(embedding.get("media_model", ""))),
        media_dimension=_numeric(embedding, data, "media_dimension", int, 0, 1) if ("media_dimension" in embedding and embedding["media_dimension"] is not None) else None,
        media_api_key_env=media_api_key_env,
        media_api_key=resolve_media_auth(explicit_media_api_key, explicit_api_key, media_api_key_env),
    )
    if "modalities" in reranker:
        raw_modalities = reranker["modalities"]
        if isinstance(raw_modalities, str) or not isinstance(raw_modalities, (list, tuple)):
            raise ValueError(
                f"config key 'modalities' must be a non-empty array of strings, got {raw_modalities!r}"
            )
        rer_modalities: tuple[str, ...] = tuple(raw_modalities)
    else:
        rer_modalities = ("text",)
    rer = RerankerConfig(
        enabled=bool(reranker.get("enabled", False)),
        endpoint=str(_env(reranker.get("endpoint", ""))),
        model=str(_env(reranker.get("model", ""))),
        api_key=resolve_api_key(str(_env(reranker.get("api_key", "")))),
        timeout=_numeric(reranker, data, "timeout", float, 30.0, 0.0, 300.0),
        max_retries=_numeric(reranker, data, "max_retries", int, 1, 0, 10),
        retry_backoff=_numeric(reranker, data, "retry_backoff", float, 1.0, 0.0, 60.0),
        modalities=rer_modalities,
        media_policy=_string(reranker, "media_policy", "proxy_text").strip().lower(),
    )
    cch = CacheConfig(
        dir=str(_env(cache.get("dir", "")) or resolve_default_cache_dir()),
        enabled=bool(cache.get("enabled", True)),
        embedding_max_workers=_numeric(cache, data, "embedding_max_workers", int, 6, 1, 32),
        placement=str(cache.get("placement", "home")).lower(),
        subdir=str(cache.get("subdir", ".mcp_cache")),
        namespace=str(cache.get("namespace", "default")).lower(),
        id=str(_env(cache.get("id", ""))),
        max_age_days=_numeric(cache, data, "max_age_days", int, 0, 0),
    )
    ingest = _section(data, "ingest")
    raw_auto_watch = ingest.get("auto_watch", data.get("auto_watch", False))
    if not isinstance(raw_auto_watch, bool):
        raise ValueError(f"config key 'auto_watch' must be a boolean, got {raw_auto_watch!r}")
    ing = IngestConfig(
        enabled=_boolean(ingest, "enabled", False),
        routing=str(ingest.get("routing", "auto")),
        api_key=str(_env(ingest.get("api_key", ""))),
        model_version=str(_env(ingest.get("model_version", "vlm"))),
        language=str(_env(ingest.get("language", "ch"))),
        is_ocr=_boolean(ingest, "is_ocr", False),
        enable_formula=_boolean(ingest, "enable_formula", True),
        enable_table=_boolean(ingest, "enable_table", True),
        poll_interval=_numeric(ingest, data, "poll_interval", float, 3.0, 0.1, 60.0),
        poll_timeout=_numeric(ingest, data, "poll_timeout", float, 600.0, 1.0, 7200.0),
        output_dirname=str(_env(ingest.get("output_dirname", ".mortis-parsed"))),
        pymupdf_fallback=_boolean(ingest, "pymupdf_fallback", True),
        convert_small_tables=_boolean(ingest, "convert_small_tables", True),
        table_convert_max_cells=_numeric(ingest, data, "table_convert_max_cells", int, 60, 1),
        auto_watch=raw_auto_watch,
        max_file_size_mb=_numeric(ingest, data, "max_file_size_mb", int, 20, 0),
        storage=str(ingest.get("storage", "virtual")).strip().lower() or "virtual",
        network_policy=str(ingest.get("network_policy", "configured")).strip().lower() or "configured",
        archive_max_mb=_numeric(ingest, data, "archive_max_mb", int, 32, 1),
        extracted_max_mb=_numeric(ingest, data, "extracted_max_mb", int, 200, 1),
        markdown_max_mb=_numeric(ingest, data, "markdown_max_mb", int, 16, 1),
        json_max_mb=_numeric(ingest, data, "json_max_mb", int, 8, 1),
        media_max_mb=_numeric(ingest, data, "media_max_mb", int, 8, 1),
        memory_budget_mb=_numeric(ingest, data, "memory_budget_mb", int, 128, 1),
        queue_limit=_numeric(ingest, data, "queue_limit", int, 1000, 1),
        max_parse_workers=_numeric(ingest, data, "max_parse_workers", int, 1, 1),
    )
    raw_exclude_patterns = index.get("exclude_patterns", data.get("exclude_patterns", DEFAULT_EXCLUDE_PATTERNS))
    if isinstance(raw_exclude_patterns, str):
        exclude_patterns = [p.strip() for p in raw_exclude_patterns.split(",") if p.strip()]
    else:
        exclude_patterns = list(raw_exclude_patterns)

    raw_exclude_tags = index.get("exclude_tags", data.get("exclude_tags", DEFAULT_EXCLUDE_TAGS))
    if isinstance(raw_exclude_tags, str):
        exclude_tags = [t.strip() for t in raw_exclude_tags.split(",") if t.strip()]
    else:
        exclude_tags = list(raw_exclude_tags)

    raw_exclude_fm = index.get("exclude_frontmatter_keys", data.get("exclude_frontmatter_keys", DEFAULT_EXCLUDE_FRONTMATTER_KEYS))
    if isinstance(raw_exclude_fm, str):
        exclude_fm = [k.strip() for k in raw_exclude_fm.split(",") if k.strip()]
    else:
        exclude_fm = list(raw_exclude_fm)

    ignore_file = str(index.get("ignore_file", data.get("ignore_file", ".vaultignore")))

    raw_read_max_chars = index.get("read_max_chars", data.get("read_max_chars", 20000))
    # 防御正整数：下限 100，上限 1000000，非法值退回默认 20000
    # 避免因用户手误（如负数、非法字符串）导致服务启动失败
    read_max_chars = 20000
    if not isinstance(raw_read_max_chars, bool):
        try:
            parsed_chars = int(raw_read_max_chars)
            if 100 <= parsed_chars <= 1_000_000:
                read_max_chars = parsed_chars
        except (TypeError, ValueError, OverflowError):
            pass

    diag = _section(data, "diag")
    dg = DiagConfig(
        enabled=bool(diag.get("enabled", False)),
        dir=str(_env(diag.get("dir", "~/.mortis_rag_mcp"))),
        max_bytes=_numeric(diag, data, "max_bytes", int, 1048576, 1),
        files=_numeric(diag, data, "files", int, 2, 1),
        retention_days=_numeric(diag, data, "retention_days", int, 7, 0),
    )

    return AppConfig(
        vault_path=str(vault_path),
        embedding=emb,
        reranker=rer,
        vector=VectorConfig(backend=str(vector.get("backend", "memory")).lower()),
        cache=cch,
        doc_store=DocStoreConfig(
            max_size_mb=_numeric(doc_store, data, "max_size_mb", int, 2048, 1)
        ),
        ingest=ing,
        index=IndexConfig(read_max_chars=read_max_chars),
        diag=dg,
        chunking=_load_chunking(data, index),
        media=MediaConfig(
            inline_max_bytes=_numeric(_section(data, "media"), {}, "inline_max_bytes", int, 8388608, 1),
            refs_limit=_numeric(_section(data, "media"), {}, "refs_limit", int, 20, 1, 100),
            preview_enabled=_boolean(_section(data, "media"), "preview_enabled", True),
            preview_max_edge=_numeric(_section(data, "media"), {}, "preview_max_edge", int, 1600, 1),
            preview_max_bytes=_numeric(_section(data, "media"), {}, "preview_max_bytes", int, 524288, 1),
        ),
        use_hybrid=bool(index.get("use_hybrid", data.get("use_hybrid", True))),
        chunk_size=_numeric(index, data, "chunk_size", int, 1200, 1),
        chunk_overlap=_numeric(index, data, "chunk_overlap", int, 0, 0),
        inject_image_captions=bool(index.get("inject_image_captions", data.get("inject_image_captions", False))),
        rrf_per_route=_numeric(index, data, "rrf_per_route", int, 40, 1),
        rerank_cap=_numeric(index, data, "rerank_cap", int, 60, 1),
        max_top_k=_numeric(index, data, "max_top_k", int, 200, 1, 5000),
        debounce_seconds=_numeric(index, data, "debounce_seconds", float, 0.5, 0.0, 60.0),
        watch_method=str(index.get("watch_method", data.get("watch_method", "auto"))).strip().lower(),
        watch_fallback_interval=_numeric(index, data, "watch_fallback_interval", float, 30.0, 0.0, 3600.0),
        sync_enabled=_boolean(index, "sync_enabled", True) if "sync_enabled" in index else _boolean(data, "sync_enabled", True),
        exclude_patterns=exclude_patterns,
        exclude_tags=exclude_tags,
        exclude_frontmatter_keys=exclude_fm,
        ignore_file=ignore_file,
        request_control=_load_request_control(data),
        navigation=_load_navigation(data),
        sync=_load_sync(data),
        atlas=_load_atlas(data),
    )


def _load_atlas(data: Mapping[str, Any]) -> AtlasConfig:
    section = _section(data, "atlas")
    raw_prefixes = section.get("prefixes", ("_atlas/",))
    if isinstance(raw_prefixes, str):
        prefixes: tuple[str, ...] = (raw_prefixes,)
    elif isinstance(raw_prefixes, (list, tuple)):
        prefixes = tuple(raw_prefixes)
    else:
        raise ValueError(f"config key 'prefixes' must be an array of strings, got {raw_prefixes!r}")
    return AtlasConfig(
        enabled=_boolean(section, "enabled", True),
        prefixes=prefixes,
        max_hints=_numeric(section, {}, "max_hints", int, 3, 0, 20),
    )


def _load_sync(data: Mapping[str, Any]) -> SyncConfig:
    section = _section(data, "sync")
    raw_password = section.get("password", "")
    if not isinstance(raw_password, str):
        raise ValueError(f"config key 'password' must be a string, got {raw_password!r}")
    # Flag non-empty literal passwords (no ${ENV} placeholder) without echoing the secret.
    plaintext_warning = bool(raw_password.strip()) and "${" not in raw_password
    return SyncConfig(
        enabled=_boolean(section, "enabled", False),
        role=str(_string(section, "role", "consumer")).strip().lower(),
        webdav_url=str(_env(_string(section, "webdav_url", ""))),
        username=str(_env(_string(section, "username", ""))),
        password=str(_env(raw_password)),
        password_file=str(_env(_string(section, "password_file", ""))),
        allow_insecure_http=_boolean(section, "allow_insecure_http", False),
        base_dir=str(_env(_string(section, "base_dir", "/mortis-rag-sync"))),
        timeout=_numeric(section, {}, "timeout", float, 30.0, 0.0, 300.0),
        max_retries=_numeric(section, {}, "max_retries", int, 3, 0, 10),
        retry_backoff=_numeric(section, {}, "retry_backoff", float, 1.0, 0.0, 60.0),
        part_size_mb=_numeric(section, {}, "part_size_mb", int, 16, 1, 512),
        auto_pull_on_start=_boolean(section, "auto_pull_on_start", True),
        compact_warn_deltas=_numeric(section, {}, "compact_warn_deltas", int, 30, 1, 10000),
        compact_warn_ratio=_numeric(section, {}, "compact_warn_ratio", float, 0.3, 1e-6),
        max_delta_bytes=_numeric(section, {}, "max_delta_bytes", int, 256 * 1024 * 1024, 1024),
        max_base_bytes=_numeric(section, {}, "max_base_bytes", int, 1024 * 1024 * 1024, 1024),
        password_plaintext_warning=plaintext_warning,
    )


def _load_navigation(data: Mapping[str, Any]) -> NavigationConfig:
    section = _section(data, "navigation")
    return NavigationConfig(
        enabled=_boolean(section, "enabled", True),
        links_enabled=_boolean(section, "links_enabled", True),
        nav_max_bytes=_numeric(section, {}, "nav_max_bytes", int, 600, 128, 16384),
        max_outlinks=_numeric(section, {}, "max_outlinks", int, 5, 0, 50),
        max_backlinks=_numeric(section, {}, "max_backlinks", int, 5, 0, 50),
        semantic_neighbors=_numeric(section, {}, "semantic_neighbors", int, 3, 0, 20),
        semantic_min_score=_numeric(section, {}, "semantic_min_score", float, 0.55, -1.0, 1.0),
        alias_expansion_enabled=_boolean(section, "alias_expansion_enabled", True),
        alias_max_expansions=_numeric(section, {}, "alias_max_expansions", int, 5, 0, 20),
        glossary_filename=_string(section, "glossary_filename", "_glossary.md"),
    )


def _load_request_control(data: Mapping[str, Any]) -> RequestControlConfig:
    section = _section(data, "request_control")
    raw_mode = str(section.get("mode", "bounded_resume")).strip().lower()
    raw_background = str(section.get("background_embedding", "enabled")).strip().lower()
    raw_paused = section.get("paused_profiles", ())
    if isinstance(raw_paused, str):
        raw_paused = (raw_paused,)
    if not isinstance(raw_paused, (list, tuple)):
        raise ValueError(f"config key 'paused_profiles' must be an array of strings, got {raw_paused!r}")
    return RequestControlConfig(
        mode=raw_mode,
        background_embedding=raw_background,
        background_max_posts_per_round=_numeric(section, {}, "background_max_posts_per_round", int, 32, 1, 1024),
        query_max_posts=_numeric(section, {}, "query_max_posts", int, 8, 1, 128),
        # 0 = 保留全部（不清 held/resume，只清终态审计）。
        audit_retention_days=_numeric(section, {}, "audit_retention_days", int, 30, 0, 36500),
        paused_profiles=tuple(str(item) for item in raw_paused),
    )
