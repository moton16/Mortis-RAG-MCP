"""跨库检索 Fan-out 编排（v0.8.0 自 server.py 提取）。

核心契约：
- Query Embedding：每个实际参与的相同空间最多一次，失败亦不隐式重发；
- 过滤/去重优先于 rerank：过滤与去重在 rerank 之前执行；
- 库级权重保护：rerank 计算完成后将库级权重乘回 chunk.score；
- 跨库分页：全局模式在整体排序后统一分页；分组模式按库切桶分别分页；
- 活实例规则：接收活的 VaultMcpServer 实例，直读 _indexers 状态。
"""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from typing import Any, TYPE_CHECKING

from .._fs_utils import normalize_source_nfc
from ..registry import VaultEntry, normalize_vault_key
from .._indexer.models import Chunk, SearchFilter, dedupe_by_content_hash
from .._indexer.search import rerank_chunks, resolve_rerank_inputs
from ..embedding_capabilities import embed_with_profile

if TYPE_CHECKING:
    from mortis_rag_mcp.server import VaultMcpServer


def _measure_payload_bytes(result: Any) -> int:
    """计量最终响应字符串的 UTF-8 字节数。

    对齐 server.py::_text_content 包装后的最终序列化口径（引用函数名，勿钉行号）：
    json.dumps({"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}, ensure_ascii=False)
    """
    inner = json.dumps(result, ensure_ascii=False)
    outer = {"content": [{"type": "text", "text": inner}]}
    return len(json.dumps(outer, ensure_ascii=False).encode("utf-8"))


def _build_overflow_response(
    base_meta: dict[str, Any],
    orig_offset: int,
    budget_bytes: int,
    mode: str = "flat",
    group_next_offsets: dict[str, int] | None = None,
) -> dict[str, Any]:
    overflow_res = dict(base_meta)
    if mode == "flat":
        overflow_res["chunks"] = []
        overflow_res["next_offset"] = orig_offset
    else:
        overflow_res["groups"] = []
        overflow_res["next_offset"] = None
        if group_next_offsets is not None:
            overflow_res["group_next_offsets"] = dict(group_next_offsets)
    overflow_res["truncated"] = True
    overflow_res["returned"] = 0
    overflow_res["budget_exceeded"] = True
    overflow_res["budget_hint"] = "narrow vaults or increase budget_bytes"

    # 迭代稳定 minimum_budget_bytes（最多 3 次），避免格式化字符数变化导致假称 <= budget
    est = budget_bytes
    for _ in range(3):
        overflow_res["minimum_budget_bytes"] = est
        actual = _measure_payload_bytes(overflow_res)
        if actual == est:
            break
        est = actual
    overflow_res["minimum_budget_bytes"] = est
    return overflow_res


def apply_budget(
    result: dict[str, Any],
    budget_bytes: int | None,
    orig_offset: int = 0,
    preview: bool = False,
    group_orig_offsets: dict[str, int] | None = None,
) -> dict[str, Any]:
    """根据 budget_bytes 预算对检索结果进行有界截断（完整 chunk 粒度，不切半个 chunk）。"""
    if budget_bytes is None:
        return result

    # 1. 平铺模式 (chunks)
    if "chunks" in result:
        all_chunks = list(result["chunks"])
        N = len(all_chunks)

        base_meta = {
            k: v for k, v in result.items()
            if k not in (
                "chunks", "truncated", "returned", "next_offset",
                "budget_hint", "budget_exceeded", "minimum_budget_bytes",
            )
        }

        # 1. 先测全量 N（truncated=False，无 hint）
        cand_all = dict(base_meta)
        cand_all["chunks"] = all_chunks
        cand_all["truncated"] = False
        cand_all["returned"] = N
        cand_all["next_offset"] = orig_offset + N

        if _measure_payload_bytes(cand_all) <= budget_bytes:
            return cand_all

        # 1b. 优先裁剪 atlas_hints（绝不为了二手线索页牺牲一手 chunks）
        if base_meta.get("atlas_hints"):
            trimmed_hints = list(base_meta["atlas_hints"])
            while trimmed_hints:
                trimmed_hints.pop()
                cand_trimmed = dict(base_meta)
                if trimmed_hints:
                    cand_trimmed["atlas_hints"] = list(trimmed_hints)
                else:
                    cand_trimmed.pop("atlas_hints", None)
                cand_trimmed["chunks"] = all_chunks
                cand_trimmed["truncated"] = False
                cand_trimmed["returned"] = N
                cand_trimmed["next_offset"] = orig_offset + N
                if _measure_payload_bytes(cand_trimmed) <= budget_bytes:
                    return cand_trimmed
            base_meta = {k: v for k, v in base_meta.items() if k != "atlas_hints"}

        # 2. 对正整数前缀 1..N-1 进行二分查找（truncated=True，无 hint）
        best_k = 0
        if N > 1:
            low = 1
            high = N - 1
            while low <= high:
                mid = (low + high) // 2
                cand_mid = dict(base_meta)
                cand_mid["chunks"] = all_chunks[:mid]
                cand_mid["truncated"] = True
                cand_mid["returned"] = mid
                cand_mid["next_offset"] = orig_offset + mid
                if _measure_payload_bytes(cand_mid) <= budget_bytes:
                    best_k = mid
                    low = mid + 1
                else:
                    high = mid - 1

        if best_k >= 1:
            res_kept = dict(base_meta)
            res_kept["chunks"] = all_chunks[:best_k]
            res_kept["truncated"] = True
            res_kept["returned"] = best_k
            res_kept["next_offset"] = orig_offset + best_k
            return res_kept

        # 3. best_k == 0：正前缀一个也不满足（或 N == 0）
        if N == 0:
            cand_zero = dict(base_meta)
            cand_zero["chunks"] = []
            cand_zero["truncated"] = False
            cand_zero["returned"] = 0
            cand_zero["next_offset"] = orig_offset
            if _measure_payload_bytes(cand_zero) <= budget_bytes:
                return cand_zero
            if "expanded_aliases" in base_meta:
                slim_meta = {k: v for k, v in base_meta.items() if k != "expanded_aliases"}
                cand_zero_slim = dict(slim_meta)
                cand_zero_slim["chunks"] = []
                cand_zero_slim["truncated"] = False
                cand_zero_slim["returned"] = 0
                cand_zero_slim["next_offset"] = orig_offset
                if _measure_payload_bytes(cand_zero_slim) <= budget_bytes:
                    return cand_zero_slim
                return _build_overflow_response(slim_meta, orig_offset, budget_bytes, mode="flat")
            return _build_overflow_response(base_meta, orig_offset, budget_bytes, mode="flat")

        # N > 0 且首条放不下：测试带 hint 的空包络
        zero_res = dict(base_meta)
        zero_res["chunks"] = []
        zero_res["truncated"] = True
        zero_res["returned"] = 0
        zero_res["next_offset"] = orig_offset
        zero_res["budget_hint"] = "use compact or increase budget_bytes"

        if _measure_payload_bytes(zero_res) <= budget_bytes:
            return zero_res

        if "expanded_aliases" in base_meta:
            slim_meta = {k: v for k, v in base_meta.items() if k != "expanded_aliases"}
            return apply_budget(
                {**slim_meta, "chunks": all_chunks},
                budget_bytes,
                orig_offset=orig_offset,
                preview=preview,
                group_orig_offsets=group_orig_offsets,
            )

        # 空包络亦超出预算：显式 metadata 溢出声明
        return _build_overflow_response(base_meta, orig_offset, budget_bytes, mode="flat")

    # 2. 分组模式 (groups)
    if "groups" in result:
        all_groups = list(result["groups"])
        base_meta = {
            k: v for k, v in result.items()
            if k not in (
                "groups", "truncated", "returned", "next_offset",
                "budget_hint", "budget_exceeded", "minimum_budget_bytes",
                "group_next_offsets",
            )
        }

        vault_orig_map: dict[str, int] = {}
        if group_orig_offsets is not None:
            vault_orig_map.update(group_orig_offsets)
        for g in all_groups:
            v_path = g.get("vault", "")
            if v_path and v_path not in vault_orig_map:
                vault_orig_map[v_path] = orig_offset

        total_chunks = sum(len(g.get("chunks", [])) for g in all_groups)

        def _construct_grouped_candidate(k: int, truncated: bool) -> dict[str, Any]:
            cand = dict(base_meta)
            cand_groups: list[dict[str, Any]] = []
            cand_next_offsets = dict(vault_orig_map)
            k_rem = k

            for g in all_groups:
                v_path = g.get("vault", "")
                v_orig = vault_orig_map.get(v_path, orig_offset)
                g_chunks = g.get("chunks", [])
                r = min(k_rem, len(g_chunks))
                k_rem -= r
                cand_next_offsets[v_path] = v_orig + r

                if r > 0:
                    cand_g = dict(g)
                    cand_g["chunks"] = list(g_chunks[:r])
                    cand_g["returned"] = r
                    cand_g["truncated"] = (r < len(g_chunks))
                    cand_g["next_offset"] = v_orig + r
                    cand_groups.append(cand_g)

            cand["groups"] = cand_groups
            cand["returned"] = k
            cand["truncated"] = truncated
            cand["next_offset"] = None
            cand["group_next_offsets"] = cand_next_offsets
            return cand

        # 1. 先测全量 total_chunks
        cand_all = _construct_grouped_candidate(total_chunks, truncated=False)
        if _measure_payload_bytes(cand_all) <= budget_bytes:
            return cand_all

        # 1b. 分组模式同样优先裁剪 atlas_hints，避免挤占一手 chunks
        if base_meta.get("atlas_hints"):
            trimmed_hints = list(base_meta["atlas_hints"])
            while trimmed_hints:
                trimmed_hints.pop()
                if trimmed_hints:
                    base_meta["atlas_hints"] = list(trimmed_hints)
                else:
                    base_meta.pop("atlas_hints", None)
                cand_trimmed = _construct_grouped_candidate(total_chunks, truncated=False)
                if _measure_payload_bytes(cand_trimmed) <= budget_bytes:
                    return cand_trimmed

        # 2. 二分查找正整数前缀 1..total_chunks-1
        best_k = 0
        if total_chunks > 1:
            low = 1
            high = total_chunks - 1
            while low <= high:
                mid = (low + high) // 2
                cand_mid = _construct_grouped_candidate(mid, truncated=True)
                if _measure_payload_bytes(cand_mid) <= budget_bytes:
                    best_k = mid
                    low = mid + 1
                else:
                    high = mid - 1

        if best_k >= 1:
            return _construct_grouped_candidate(best_k, truncated=True)

        # 3. best_k == 0
        if total_chunks == 0:
            cand_zero = _construct_grouped_candidate(0, truncated=False)
            if _measure_payload_bytes(cand_zero) <= budget_bytes:
                return cand_zero
            if "expanded_aliases" in base_meta:
                slim_meta = {k: v for k, v in base_meta.items() if k != "expanded_aliases"}
                return apply_budget(
                    {**slim_meta, "groups": all_groups},
                    budget_bytes,
                    orig_offset=orig_offset,
                    preview=preview,
                    group_orig_offsets=group_orig_offsets,
                )
            return _build_overflow_response(
                base_meta, orig_offset, budget_bytes, mode="grouped",
                group_next_offsets=vault_orig_map,
            )

        # total_chunks > 0 且连一条也放不下：测试带 hint 的空包络
        cand_zero_hint = _construct_grouped_candidate(0, truncated=True)
        cand_zero_hint["budget_hint"] = "use compact or increase budget_bytes"
        if _measure_payload_bytes(cand_zero_hint) <= budget_bytes:
            return cand_zero_hint

        if "expanded_aliases" in base_meta:
            slim_meta = {k: v for k, v in base_meta.items() if k != "expanded_aliases"}
            return apply_budget(
                {**slim_meta, "groups": all_groups},
                budget_bytes,
                orig_offset=orig_offset,
                preview=preview,
                group_orig_offsets=group_orig_offsets,
            )

        # 空包络溢出
        return _build_overflow_response(
            base_meta, orig_offset, budget_bytes, mode="grouped",
            group_next_offsets=vault_orig_map,
        )

    return result


def fanout_search(
    server: VaultMcpServer,
    query: str,
    top_k: int,
    use_rerank: bool,
    group_by_vault: bool = False,
    filters: SearchFilter | None = None,
    dedupe: bool = True,
    target_vaults: list[str] | None = None,
    preview: bool = False,
    query_tokens: list[str] | None = None,
    *,
    budget_bytes: int | None = None,
    exact_terms: list[str] | None = None,
    compact: bool = False,
    group_offsets: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Search across registered vaults (either globally or scoped to target_vaults), merge and rerank once.

    group_by_vault=True 时返回按库分组的结果（每组 top_k 条），否则平铺返回。
    filters 的过滤条件对每个库分别生效，分页（offset/limit）只在最后合并
    排序后的全局结果上做一次——否则各库各翻一页，合并出来的顺序没有意义。
    """
    if group_by_vault:
        per_vault_k = min(server.config.max_top_k, max(top_k, 20))
    else:
        req_depth = (filters.offset + (filters.limit or top_k)) if filters is not None else top_k
        per_vault_k = min(server.config.max_top_k, max(top_k, req_depth, 20))
    # 单库检索只吃过滤条件，不吃分页：分页留到全局合并之后。
    per_vault_filters: SearchFilter | None = None
    if filters is not None:
        per_vault_filters = SearchFilter(
            path_prefix=filters.path_prefix,
            tags=filters.tags,
            mtime_after=filters.mtime_after,
            mtime_before=filters.mtime_before,
        )
    all_entries = server.registry.load()
    vault_name_map = {entry.path: entry.name for entry in all_entries}

    target_keys: set[str] | None = None
    if target_vaults is not None and len(target_vaults) > 0:
        target_keys = {normalize_vault_key(server._resolve_vault_path(t)) for t in target_vaults}

    entries: list[VaultEntry] = []
    excluded_solo: list[str] = []

    for entry in all_entries:
        if not Path(entry.path).is_dir():
            continue
        entry_key = normalize_vault_key(entry.path)
        if target_keys is not None:
            # 定向多库检索（Scoped Multi-Vault）：显式包含的 solo 库允许合法参与检索
            if entry_key in target_keys:
                entries.append(entry)
        else:
            # 全局盲搜：跳过所有 solo 库并汇报
            if entry.solo:
                excluded_solo.append(entry.path)
            else:
                entries.append(entry)

    if not entries:
        if target_keys is not None:
            raise ValueError(f"none of the requested vaults could be searched: {target_vaults}")
        if excluded_solo and len(excluded_solo) == len(all_entries):
            raise ValueError(
                "no searchable vaults: all registered vaults are solo (excluded from global search); "
                "pass an explicit vault_path or vault_paths to search"
            )
        raise ValueError("no readable registered vaults; call kb_init first")
    merged: list[tuple[VaultEntry, Chunk]] = []
    searched: list[str] = []
    errors: dict[str, str] = {}
    indexing_vaults: dict[str, Any] = {}
    # E04-b：与单库检索/导入同一口径的 additive 索引状态（只登记非 ready 的库）。
    vault_index_state: dict[str, Any] = {}

    query = query.strip()
    query_by_space: dict[str, Any] = {}
    participating = []
    indexer_by_path: dict[str, Any] = {}
    merged_aliases: dict[str, list[str]] = {}
    merged_alias_seen: set[str] = set()
    nav_cfg = getattr(server.config, "navigation", None)
    max_merged_aliases = int(getattr(nav_cfg, "alias_max_expansions", 5)) if nav_cfg is not None else 5
    atlas_cfg = getattr(server.config, "atlas", None)
    max_atlas_hints = int(getattr(atlas_cfg, "max_hints", 3)) if atlas_cfg is not None else 3
    merged_atlas_hints: list[dict[str, Any]] = []
    merged_atlas_seen: set[tuple[str, str]] = set()

    for entry in entries:
        try:
            indexer = server._indexer_for({"vault_path": entry.path})
            indexer.request_refresh(for_read=True)
            r_status = indexer.refresh_status()
            is_cold = (
                indexer.last_sync is None
                and not getattr(indexer, "_chunks_cache_loaded", False)
                and len(indexer._chunks) == 0
            )
            state = indexer.index_state()
            if state["index_state"] != "ready":
                vault_index_state[entry.path] = state
            if is_cold:
                if not getattr(indexer.config, "sync_enabled", True):
                    errors[entry.path] = "sync_disabled: automatic sync is disabled and no disk index cache is loaded"
                    indexing_vaults[entry.path] = {
                        "indexing_in_progress": False,
                        "status": "sync_disabled",
                        "index_state": state["index_state"],
                        "next_action": state["next_action"],
                    }
                else:
                    errors[entry.path] = "indexing in progress"
                    indexing_vaults[entry.path] = {
                        "indexing_in_progress": True,
                        "indexing_progress": r_status["indexing_progress"],
                        "index_state": state["index_state"],
                        "next_action": state["next_action"],
                    }
                continue
            if r_status["indexing_in_progress"] or r_status.get("refresh_error"):
                v_info: dict[str, Any] = {
                    "indexing_in_progress": r_status["indexing_in_progress"],
                    "indexing_progress": r_status["indexing_progress"],
                }
                if r_status.get("refresh_error"):
                    v_info["indexing_error"] = r_status["refresh_error"]
                indexing_vaults[entry.path] = v_info
            query_vector = None
            skip_semantic = False
            if query and indexer.config.embedding.mode == "external" and indexer._vector_route_allowed():
                profile = indexer._embedding_profile
                space = profile.fingerprint
                if space not in query_by_space:
                    # `query_max_posts`：一次 fan-out 里允许发出的付费查询嵌入上限（按
                    # profile 去重）。此前这个键没有任何消费者，跨库检索可以无上限地
                    # 逐库发付费查询 POST（v0.9.2 复核修正）。
                    # `query_by_space` 的键数 == 已尝试过的 profile 数（含失败的），
                    # 所以用它当计数器既覆盖成功也覆盖"可能已计费"的失败。
                    limit = int(getattr(getattr(indexer.config, "request_control", None),
                                        "query_max_posts", 8) or 8)
                    if len(query_by_space) >= limit:
                        query_by_space[space] = None
                        errors[f"_query_embedding:{space}"] = (
                            f"query_max_posts={limit} reached; semantic search skipped for this vault")
                    else:
                        try:
                            query_by_space[space] = embed_with_profile(
                                indexer.embedding_provider, [query], profile, query=True)[0]
                        except Exception as exc:
                            query_by_space[space] = None
                            errors[f"_query_embedding:{space}"] = str(exc)
                query_vector = query_by_space[space]
                skip_semantic = query_vector is None
            vault_aliases: dict[str, list[str]] = {}
            expander = getattr(indexer, "expand_query_aliases", None)
            if query and callable(expander):
                try:
                    vault_aliases = expander(query) or {}
                except Exception:
                    vault_aliases = {}
            if vault_aliases:
                used = len(merged_alias_seen)
                for term, items in vault_aliases.items():
                    if used >= max_merged_aliases:
                        break
                    bucket = merged_aliases.setdefault(term, [])
                    for item in items:
                        if used >= max_merged_aliases:
                            break
                        cf = str(item).casefold()
                        if cf in merged_alias_seen:
                            continue
                        merged_alias_seen.add(cf)
                        bucket.append(item)
                        used += 1
                    if not bucket:
                        merged_aliases.pop(term, None)
            vault_atlas_hints: list[dict[str, Any]] = []
            chunks = indexer.search(
                query,
                per_vault_k,
                False,
                query_vector=query_vector,
                filters=per_vault_filters,
                dedupe=dedupe,
                exact_terms=exact_terms,
                skip_semantic=skip_semantic,
                alias_expansions=vault_aliases,
                atlas_hints_out=vault_atlas_hints,
            )
            if vault_atlas_hints and len(merged_atlas_hints) < max_atlas_hints:
                for hint in vault_atlas_hints:
                    if len(merged_atlas_hints) >= max_atlas_hints:
                        break
                    src_raw = str(hint.get("source") or "")
                    try:
                        src_nfc = normalize_source_nfc(src_raw)
                    except ValueError:
                        src_nfc = src_raw
                    dedupe_key = (entry.path, src_nfc)
                    if dedupe_key in merged_atlas_seen:
                        continue
                    merged_atlas_seen.add(dedupe_key)
                    item = dict(hint)
                    item["vault"] = entry.path
                    merged_atlas_hints.append(item)
            participating.append(indexer)
            indexer_by_path[entry.path] = indexer
            for chunk in chunks:
                merged.append((entry, chunk))
            searched.append(entry.path)
        except Exception as exc:
            errors[entry.path] = str(exc)

    # 库级权重：分数乘以该库 weight 后再参与全局排序。
    # 使用 replace 生成打分副本，避免污染 indexer 内存常驻对象。
    merged = [
        (entry, replace(chunk, score=chunk.score * entry.weight))
        for entry, chunk in merged
    ]

    merged.sort(key=lambda pair: (-pair[1].score, pair[1].source, int(pair[1].metadata.get("chunk_index") or 0)))
    pairs = merged
    # 跨库再去重一次：同一份内容可能躺在两个库里（比如一个库是另一个的备份）。
    if dedupe:
        pairs = dedupe_by_content_hash(pairs, chunk_of=lambda pair: pair[1])
    if use_rerank and pairs:
        provider = None
        provider_indexer = None
        for candidate_indexer in participating:
            if candidate_indexer.reranker_provider is not None:
                provider = candidate_indexer.reranker_provider
                provider_indexer = candidate_indexer
                break
        if provider is not None and provider_indexer is not None:
            # rerank 的候选池必须来自去重+加权后的 pairs，而不是未去重的
            # merged：否则去重被这条路径整体撤销。
            cap = provider_indexer.config.rerank_cap
            pool = [chunk for _, chunk in pairs]
            head = pairs[:cap]
            doc_texts: list[str | None] = [chunk.content for _, chunk in head]
            skip_indices: set[int] = set()
            annotations: dict[int, dict[str, Any]] = {}
            groups: dict[int, tuple[Any, list[int]]] = {}
            for idx, (entry, _chunk) in enumerate(head):
                owner_idx = indexer_by_path.get(entry.path, provider_indexer)
                group = groups.get(id(owner_idx))
                if group is None:
                    groups[id(owner_idx)] = (owner_idx, [idx])
                else:
                    group[1].append(idx)
            for owner_idx, indices in groups.values():
                group_chunks = [head[idx][1] for idx in indices]
                texts, skips, anns = resolve_rerank_inputs(
                    group_chunks, owner_idx._chunks, provider_indexer.config.reranker
                )
                for local_i, orig_idx in enumerate(indices):
                    doc_texts[orig_idx] = texts[local_i]
                    if local_i in skips:
                        skip_indices.add(orig_idx)
                    if local_i in anns:
                        annotations[orig_idx] = anns[local_i]

            rerank_indices = [
                idx for idx in range(len(head))
                if idx not in skip_indices and doc_texts[idx] is not None
            ]

            class _TrackingReranker:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner
                    self.scored_positions: set[int] = set()
                    self.called_succeeded = False

                def rerank_or_none(self, q: str, documents: list[str]) -> list[dict[str, Any]] | None:
                    if hasattr(self._inner, "rerank_or_none"):
                        res = self._inner.rerank_or_none(q, documents)
                    else:
                        res = self._inner.rerank(q, documents)
                    if res is None:
                        return None
                    items = list(res)
                    if items:
                        self.called_succeeded = True
                        for item in items:
                            if isinstance(item, dict) and "index" in item and "relevance_score" in item:
                                try:
                                    self.scored_positions.add(int(item["index"]))
                                except (TypeError, ValueError):
                                    pass
                    return items

            tracker = _TrackingReranker(provider)
            reranked = rerank_chunks(
                query,
                pool,
                tracker,
                cap=cap,
                doc_texts=doc_texts,
                skip_indices=skip_indices,
                annotations=annotations,
            )
            scored_orig_indices = (
                {
                    rerank_indices[pos]
                    for pos in tracker.scored_positions
                    if 0 <= pos < len(rerank_indices)
                }
                if tracker.called_succeeded
                else set()
            )
            origin_map: dict[str, list[tuple[VaultEntry, bool]]] = {}
            for orig_idx, (entry, chunk) in enumerate(pairs):
                origin_map.setdefault(chunk.id, []).append(
                    (entry, orig_idx in scored_orig_indices)
                )
            new_pairs = []
            for chunk in reranked:
                assigned = origin_map.get(chunk.id)
                if assigned:
                    entry, was_scored = assigned.pop(0)
                    # 仅对本次真正被 reranker 覆写分数的切片乘回库级权重；
                    # 失败回退、超出 cap、跳过(vector_only)及无 relevance_score 的切片
                    # 保留进 rerank 前已加权的分数，避免重复乘权。
                    final_chunk = replace(chunk, score=chunk.score * entry.weight) if was_scored else chunk
                    new_pairs.append((entry, final_chunk))
                elif pairs:
                    new_pairs.append((pairs[0][0], chunk))
            pairs = new_pairs

    if filters is not None:
        start, end = filters.page_slice(top_k)
    else:
        start, end = 0, max(0, top_k)

    if query_tokens is None:
        from ..server import _tokenize_query
        tokens = _tokenize_query(query)
    else:
        tokens = query_tokens

    effective_preview = True if compact else preview

    if group_by_vault:
        # 分组模式：在 pairs 层按库切桶，组顺序取各组最高分降序。
        # 分页在这里是"每组各翻一页"——全局先切一刀会让低分库整组消失。
        # 排序在 pairs/Chunk 层完成，投影后不可依赖 chunk["score"]（compact 无此键）。
        buckets: dict[str, dict[str, Any]] = {}
        for entry, chunk in pairs:
            group = buckets.get(entry.path)
            if group is None:
                group = {
                    "entry": entry,
                    "pairs": [],
                    "max_score": chunk.score,
                }
                buckets[entry.path] = group
            else:
                if chunk.score > group["max_score"]:
                    group["max_score"] = chunk.score
            group["pairs"].append((entry, chunk))

        # group_offsets 与分页切片
        page_size = filters.limit if (filters and filters.limit) else top_k
        group_orig_offsets: dict[str, int] = {}
        for entry in entries:
            v_start = group_offsets.get(entry.path, start) if group_offsets else start
            group_orig_offsets[entry.path] = v_start

        for group in buckets.values():
            e_path = group["entry"].path
            v_start = group_orig_offsets.get(e_path, start)
            v_end = v_start + page_size
            group["pairs"] = group["pairs"][v_start:v_end]

        sorted_buckets = sorted(
            (group for group in buckets.values() if group["pairs"]),
            key=lambda group: -group["max_score"],
        )

        groups = []
        for grp in sorted_buckets:
            entry = grp["entry"]
            grp_chunks = []
            for _, chunk in grp["pairs"]:
                data = chunk.to_dict(preview=effective_preview, query_tokens=tokens, compact=compact)
                if not compact:
                    data["vault"] = entry.path
                    data["vault_name"] = entry.name
                grp_chunks.append(data)
            groups.append({
                "vault": entry.path,
                "vault_name": entry.name,
                "chunks": grp_chunks,
            })
        res: dict[str, Any] = {"groups": groups, "searched": searched, "errors": errors, "excluded_solo": excluded_solo}
        if merged_aliases:
            res["expanded_aliases"] = merged_aliases
        if merged_atlas_hints:
            res["atlas_hints"] = merged_atlas_hints
        if indexing_vaults:
            res["indexing_vaults"] = indexing_vaults
            res["indexing_in_progress"] = True
        if vault_index_state:
            res["vault_index_state"] = vault_index_state
        if len(searched) > 1 and not target_vaults:
            names = [vault_name_map.get(s, Path(s).name) for s in searched]
            res["hint"] = (
                f"本次检索横跨 {len(searched)} 个库：{names}。若用户问题指向特定库或目录，"
                "下次请传 vault_path 或 path_prefix 定向检索，精度更高、噪音更少。"
            )
        if budget_bytes is not None:
            res = apply_budget(
                res,
                budget_bytes,
                orig_offset=start,
                preview=effective_preview,
                group_orig_offsets=group_orig_offsets,
            )
        return res

    pairs = pairs[start:end]

    out_chunks = []
    for entry, chunk in pairs:
        data = chunk.to_dict(preview=effective_preview, query_tokens=tokens, compact=compact)
        data["vault"] = entry.path
        if not compact:
            data["vault_name"] = entry.name
        out_chunks.append(data)
    res = {"chunks": out_chunks, "searched": searched, "errors": errors, "excluded_solo": excluded_solo}
    if merged_aliases:
        res["expanded_aliases"] = merged_aliases
    if merged_atlas_hints:
        res["atlas_hints"] = merged_atlas_hints
    if indexing_vaults:
        res["indexing_vaults"] = indexing_vaults
        res["indexing_in_progress"] = True
    if vault_index_state:
        res["vault_index_state"] = vault_index_state
    if len(searched) > 1 and not target_vaults:
        names = [vault_name_map.get(s, Path(s).name) for s in searched]
        res["hint"] = (
            f"本次检索横跨 {len(searched)} 个库：{names}。若用户问题指向特定库或目录，"
            "下次请传 vault_path 或 path_prefix 定向检索，精度更高、噪音更少。"
        )
    if budget_bytes is not None:
        res = apply_budget(res, budget_bytes, orig_offset=start, preview=effective_preview)
    return res
