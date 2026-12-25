"""User-level vault registry.

0.3.0 起 vault-mcp 不再绑定任何硬编码路径：用户（或 AI 助手）通过 kb_init 把
任意文件夹注册为知识库，注册表持久化在 ~/.vault_mcp/vaults.toml，跨重启、
跨设备可用。分发给他人时，对方只需要跑一次 kb_init 即可锚定自己的文件夹。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._fs_utils import is_cross_platform_reserved_segment
from .config import read_toml_file

_thread_local = threading.local()


@contextlib.contextmanager
def _process_file_lock(lock_path: Path):
    """Advisory cross-process file lock using msvcrt (Windows) or fcntl (POSIX).

    重入按**解析后的锁路径**判定：同一线程对同一把锁的重入直接放行；持有一把
    锁的同时去取**另一把**锁则必须真正取锁。此前实现按线程深度计数判定，导致
    「持 A 锁再取 B 锁」时 B 的跨进程互斥被静默跳过（如 doctor 持 status.lock
    期间触发 registry 的 vaults.lock）。

    注意：嵌套获取两把**不同**的锁存在跨进程死锁风险（A 持锁1等锁2、B 持锁2
    等锁1）。当前调用方不存在此模式；未来若引入，必须约定全局一致的获取顺序。
    """
    try:
        key = os.path.normcase(str(lock_path.resolve()))
    except OSError:
        key = os.path.normcase(str(lock_path.absolute()))

    held: set = getattr(_thread_local, "held_locks", None)
    if held is None:
        held = set()
        _thread_local.held_locks = held

    if key in held:
        yield
        return

    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        f = open(lock_path, "a+b")
    except OSError:
        yield
        return

    locked = False
    try:
        if sys.platform == "win32":
            import msvcrt
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            except OSError:
                pass
        else:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                locked = True
            except OSError:
                pass

        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
            if locked:
                if sys.platform == "win32":
                    import msvcrt
                    try:
                        f.seek(0)
                        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
    finally:
        try:
            f.close()
        except OSError:
            pass

# v5（Stage 3A）：vaults 条目新增可选 remote_id 字段（老文件没有该键 → ""）。
# v4（0.7.0）：vaults 条目新增 description 字段（老文件没有该键 → ""）。
# v3（0.6.0）：vaults 条目新增 solo 布尔字段（老文件没有该键 → False）。
REGISTRY_VERSION = 5

_REMOTE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_remote_id(remote_id: str, *, allow_empty: bool = True) -> str:
    """Validate a WebDAV sync ``remote_id`` against strict URL-safe whitelist.

    Allows ``""`` when ``allow_empty=True`` (meaning unbound). Otherwise accepts
    only ``^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$``, rejecting ``..``, trailing dots,
    separators, percent-encoding, query/fragment chars, whitespace, control
    characters, and Windows reserved device names across all platforms.
    """
    if not isinstance(remote_id, str):
        raise ValueError(f"remote_id must be a string, got {type(remote_id).__name__}")
    if remote_id == "":
        if allow_empty:
            return ""
        raise ValueError("remote_id must not be empty")
    if ".." in remote_id or remote_id.endswith("."):
        raise ValueError(f"invalid remote_id (contains '..' or trailing '.'): {remote_id!r}")
    if not _REMOTE_ID_RE.fullmatch(remote_id):
        raise ValueError(
            "invalid remote_id (must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$): "
            f"{remote_id!r}"
        )
    if is_cross_platform_reserved_segment(remote_id):
        raise ValueError(f"invalid remote_id (reserved device name): {remote_id!r}")
    return remote_id


def user_config_dir() -> Path:
    """配置与注册表根目录：新名 ~/.mortis_rag_mcp 优先；旧名 ~/.vault_mcp 独占时原子迁移。

    仅做原子 os.rename，遇 OSError（被占用、跨卷、权限）直接回退读旧目录，
    绝不调用 shutil.move，严防目录分裂。
    """
    new = Path.home() / ".mortis_rag_mcp"
    old = Path.home() / ".vault_mcp"
    if not new.exists() and old.exists():
        try:
            old.rename(new)
        except OSError:
            if new.exists():
                return new
            return old
    return new


def registry_path() -> Path:
    """注册表路径：环境变量覆盖（指向完整 toml 文件）> 用户目录/vaults.toml。"""
    override = (os.getenv("MORTIS_RAG_REGISTRY", "").strip()
                or os.getenv("VAULT_MCP_REGISTRY", "").strip())
    if override:
        return Path(override).expanduser()
    new_reg = user_config_dir() / "vaults.toml"
    old_reg = Path.home() / ".vault_mcp" / "vaults.toml"
    if not new_reg.exists() and old_reg.is_file():
        try:
            new_reg.parent.mkdir(parents=True, exist_ok=True)
            old_reg.rename(new_reg)
            return new_reg
        except OSError:
            if new_reg.exists():
                return new_reg
            return old_reg
    return new_reg


def user_config_path() -> Path:
    return user_config_dir() / "config.toml"


def normalize_vault_key(path: str | os.PathLike[str]) -> str:
    """Stable registry identity: same normalization as indexer._cache_key
    (resolve symlinks, then normcase so Windows casing can't duplicate)."""
    resolved = os.path.realpath(os.path.normcase(str(Path(path).expanduser())))
    return resolved


@dataclass(slots=True)
class VaultEntry:
    path: str            # resolved absolute path at registration time
    name: str            # display name, defaults to the folder name
    registered_at: float  # time.time()
    weight: float = 1.0  # 跨库检索时该库分数的放大系数：>1 表示更偏好这个库
    solo: bool = False   # solo 库不参与跨库 fan-out，仅在显式指定 vault_path 时被检索
    description: str = ""  # v4（0.7.0）：库的语义说明（如"数电教材+课件"），供模型定向选库
    remote_id: str = ""    # v5：可选 WebDAV 远端同步目录标识（空串表示未绑定）


class VaultRegistry:
    """Persistent list of registered vault folders (atomic TOML file)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else registry_path()
        # Session-only entries used when the registry file can't be written
        # (e.g. read-only home dir): vault keeps working until the process exits.
        self._memory_entries: list[VaultEntry] = []
        self._last_file_entries: list[VaultEntry] = []
        self.read_status = "unread"
        self.read_error = ""
        # add/remove/set_weight 都是 load→改→save 的读改写序列，而后台启动线程
        # 会并发 load()。锁只保证进程内一致（跨进程文件锁不在本轮范围）。
        self._lock = threading.RLock()
        self._lock_path = self.path.with_suffix(".lock")

    # ------------------------------------------------------------------ io

    def load(self) -> list[VaultEntry]:
        with self._lock:
            return self._load_locked()

    def _load_locked(self) -> list[VaultEntry]:
        """Read known entries; unknown IO/parse state never authorizes overwrite.

        A missing file is a legal empty registry. For compatibility a first
        corrupt read still returns [], but read_status distinguishes it from
        known empty; mutations must not replace that unknown file.
        """
        file_entries: list[VaultEntry] = []
        self.read_status, self.read_error = "missing", ""
        try:
            self.path.stat()
            present = True
        except FileNotFoundError:
            present = False
        except OSError as exc:
            present = False
            self.read_status, self.read_error = "unknown", f"{type(exc).__name__}: {exc}"
        if present:
            data: dict[str, Any] | None = None
            for attempt in range(4):
                try:
                    data = read_toml_file(self.path)
                    break
                except OSError as exc:
                    self.read_status, self.read_error = "unknown", f"{type(exc).__name__}: {exc}"
                    if attempt == 3:
                        break
                    time.sleep(0.015 * (attempt + 1))
                except Exception as exc:
                    self.read_status, self.read_error = "unknown", f"{type(exc).__name__}: {exc}"
                    break
            if data is not None and isinstance(data, dict):
                self.read_status, self.read_error = "ok", ""
                for raw in data.get("vaults", []):
                    if not isinstance(raw, dict):
                        continue
                    path_value = str(raw.get("path", "")).strip()
                    if not path_value:
                        continue
                    try:
                        registered_at = float(raw.get("registered_at", 0.0))
                    except (TypeError, ValueError):
                        registered_at = 0.0
                    # weight 是 0.4.2 新增字段：老 toml 里没有，回退默认 1.0（不放大）。
                    try:
                        weight = float(raw.get("weight", 1.0))
                    except (TypeError, ValueError):
                        weight = 1.0
                    # solo 是 v3 新增字段：老 toml 里没有 → False；脏值（字符串）
                    # 按 server 层同款布尔容错解析，解析不出一律 False。
                    solo_raw = raw.get("solo", False)
                    if isinstance(solo_raw, str):
                        solo = solo_raw.strip().lower() in {"1", "true", "yes", "on"}
                    else:
                        solo = bool(solo_raw)
                    # description 是 v4 新增字段：老 toml 里没有 → ""（不参与任何旧逻辑，纯元数据）。
                    description = str(raw.get("description", "") or "")
                    # remote_id 是 v5 新增字段：老 toml 里没有 → ""；脏值安全回退 ""，
                    # 防止单条手误破坏整个注册表加载。
                    remote_id_raw = raw.get("remote_id", "")
                    try:
                        remote_id = validate_remote_id(remote_id_raw, allow_empty=True)
                    except ValueError:
                        remote_id = ""
                    file_entries.append(
                        VaultEntry(
                            path=path_value,
                            name=str(raw.get("name", "")) or Path(path_value).name,
                            registered_at=registered_at,
                            weight=weight,
                            solo=solo,
                            description=description,
                            remote_id=remote_id,
                        )
                    )
            elif self.read_status != "unknown":
                self.read_status, self.read_error = "unknown", "invalid registry root"
        if self.read_status == "unknown":
            file_entries = list(self._last_file_entries)
        else:
            self._last_file_entries = list(file_entries)
        known = {normalize_vault_key(entry.path) for entry in file_entries}
        for entry in self._memory_entries:
            if normalize_vault_key(entry.path) not in known:
                file_entries.append(entry)
        return file_entries

    def save(self, entries: list[VaultEntry]) -> None:
        # Direct save() needs the same read-state serialization as mutations.
        with self._lock, _process_file_lock(self._lock_path):
            self._save_locked(entries)

    def _save_locked(self, entries: list[VaultEntry]) -> None:
        """Atomic write (tmp + replace) so a killed process can't corrupt it."""
        # Also protects a fresh instance's direct save(), not only load→mutate.
        self.load()
        if self.read_status == "unknown":
            raise OSError(f"REGISTRY_READ_UNKNOWN: {self.path}: {self.read_error}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"version = {REGISTRY_VERSION}", ""]
        for entry in entries:
            lines.append("[[vaults]]")
            # 字符串值一律用 json.dumps 序列化（TOML basic string 兼容，能转义
            # 引号/反斜杠/换行）。此前 name 用 f-string 裸拼：name 来自 LLM 可控
            # 的 kb_init 参数，一个 `"` 或换行就让整个 vaults.toml 不可解析，
            # load() 把它当成空表，下一次 save 静默覆盖掉所有其它库的注册。
            # （Windows 反斜杠在 json 转义后仍可被 tomllib 正确解析。）
            lines.append(f"path = {json.dumps(entry.path, ensure_ascii=False)}")
            lines.append(f"name = {json.dumps(entry.name, ensure_ascii=False)}")
            lines.append(f"registered_at = {entry.registered_at!r}")
            lines.append(f"weight = {entry.weight}")
            # TOML 布尔字面量必须小写。
            lines.append(f"solo = {str(entry.solo).lower()}")
            # 空串不写入，保持老文件干净；序列化与 path/name 同款 json.dumps 防注入。
            if entry.description:
                lines.append(f"description = {json.dumps(entry.description, ensure_ascii=False)}")
            if entry.remote_id:
                safe_remote = validate_remote_id(entry.remote_id, allow_empty=False)
                lines.append(f"remote_id = {json.dumps(safe_remote, ensure_ascii=False)}")
            lines.append("")
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text("\n".join(lines), encoding="utf-8")
            tmp.replace(self.path)
            self._last_file_entries = list(entries)
            self.read_status, self.read_error = "ok", ""
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------ mutation

    def add(
        self,
        path: str | os.PathLike[str],
        name: str | None = None,
        *,
        persist: bool = True,
        weight: float = 1.0,
        solo: bool = False,
        description: str = "",
        remote_id: str = "",
    ) -> VaultEntry:
        safe_remote = validate_remote_id(remote_id, allow_empty=True)
        with self._lock, _process_file_lock(self._lock_path):
            resolved = str(Path(path).expanduser().resolve())
            entries = self.load()
            for entry in entries:
                if normalize_vault_key(entry.path) == normalize_vault_key(resolved):
                    raise ValueError(f"vault already registered as '{entry.name}': {entry.path}")
            entry = VaultEntry(
                path=resolved,
                name=name or Path(resolved).name,
                registered_at=time.time(),
                weight=float(weight),
                solo=bool(solo),
                description=str(description or "").strip(),
                remote_id=safe_remote,
            )
            entries.append(entry)
            if persist:
                self.save(entries)
            else:
                self._memory_entries.append(entry)
            return entry

    def remove(self, path: str | os.PathLike[str]) -> VaultEntry:
        with self._lock, _process_file_lock(self._lock_path):
            target = normalize_vault_key(path)
            entries = self.load()
            for index, entry in enumerate(entries):
                if normalize_vault_key(entry.path) == target:
                    entries.pop(index)
                    self.save(entries)
                    return entry
            raise ValueError(f"vault not registered: {path}")

    def set_weight(self, path: str | os.PathLike[str], weight: float) -> VaultEntry:
        """调整单个库的检索权重（跨库 fan-out 时该库分数的放大系数）。"""
        try:
            weight = float(weight)
        except (TypeError, ValueError):
            raise ValueError(f"invalid weight: {weight}")
        if not 0 < weight <= 100:
            raise ValueError(f"weight must be in (0, 100]: {weight}")
        with self._lock, _process_file_lock(self._lock_path):
            target = normalize_vault_key(path)
            entries = self.load()
            for entry in entries:
                if normalize_vault_key(entry.path) == target:
                    entry.weight = weight
                    self.save(entries)
                    return entry
            raise ValueError(f"vault not registered: {path}")

    def set_solo(self, path: str | os.PathLike[str], solo: bool) -> VaultEntry:
        """设置/取消单个库的 solo 标志（不参与跨库 fan-out，仅显式检索）。

        只改注册表布尔位：索引、缓存、watcher 全部不动，调用方无需重建任何东西。
        """
        with self._lock, _process_file_lock(self._lock_path):
            target = normalize_vault_key(path)
            entries = self.load()
            for entry in entries:
                if normalize_vault_key(entry.path) == target:
                    entry.solo = bool(solo)
                    self.save(entries)
                    return entry
            raise ValueError(f"vault not registered: {path}")

    def set_description(self, path: str | os.PathLike[str], description: str) -> VaultEntry:
        """更新库描述。与 set_weight 同款：load→改→save，进程锁+跨进程文件锁。"""
        with self._lock, _process_file_lock(self._lock_path):
            resolved = str(Path(path).expanduser().resolve())
            entries = self.load()
            for entry in entries:
                if normalize_vault_key(entry.path) == normalize_vault_key(resolved):
                    entry.description = description.strip()
                    self.save(entries)
                    return entry
            raise ValueError(f"vault not registered: {resolved}")

    def set_remote_id(self, name_or_path: str | os.PathLike[str], remote_id: str) -> VaultEntry:
        """Bind or clear (``""``) a vault's WebDAV ``remote_id``.

        Accepts either a registered vault display name/folder name or a path;
        ambiguous display names raise ``ValueError``.
        """
        safe_remote = validate_remote_id(remote_id, allow_empty=True)
        raw = os.fspath(name_or_path)
        with self._lock, _process_file_lock(self._lock_path):
            entries = self.load()
            target_entry: VaultEntry | None = None
            raw_str = str(raw or "").strip()
            if not raw_str:
                raise ValueError("vault name or path is required")
            # Try exact registered path match first.
            target_key = normalize_vault_key(raw_str)
            for entry in entries:
                if normalize_vault_key(entry.path) == target_key:
                    target_entry = entry
                    break
            if target_entry is None:
                clean_name = raw_str.strip("\"'").rstrip("/\\").lower()
                matches = [
                    e for e in entries if e.name.strip().rstrip("/\\").lower() == clean_name
                ]
                if not matches:
                    matches = [
                        e
                        for e in entries
                        if Path(e.path).name.strip().rstrip("/\\").lower() == clean_name
                    ]
                if len(matches) == 1:
                    target_entry = matches[0]
                elif len(matches) > 1:
                    options = ", ".join(f"{e.name} ({e.path})" for e in matches)
                    raise ValueError(
                        f"ambiguous vault name '{raw_str}' matches multiple vaults: {options}"
                    )
            if target_entry is None:
                raise ValueError(f"vault not registered: {raw_str}")
            target_entry.remote_id = safe_remote
            self.save(entries)
            return target_entry

    def get(self, path: str | os.PathLike[str]) -> VaultEntry | None:
        target = normalize_vault_key(path)
        for entry in self.load():
            if normalize_vault_key(entry.path) == target:
                return entry
        return None

    def get_by_name(self, name: str) -> list[VaultEntry]:
        """按知识库显示名（name）或文件夹名不区分大小写查找条目。

        可能存在多库重名，故返回列表：
        - 长度为 1：精准匹配
        - 长度 > 1：重名歧义，由上层提示调用方
        - 长度 == 0：未命中
        """
        target = str(name or "").strip().strip("\"'").rstrip("/\\").lower()
        if not target:
            return []
        with self._lock:
            entries = self.load()
            # 优先匹配注册显示名 entry.name
            matches = [e for e in entries if e.name.strip().rstrip("/\\").lower() == target]
            if not matches:
                # 回退匹配实际物理目录名称 Path(e.path).name
                matches = [e for e in entries if Path(e.path).name.strip().rstrip("/\\").lower() == target]
            return matches

