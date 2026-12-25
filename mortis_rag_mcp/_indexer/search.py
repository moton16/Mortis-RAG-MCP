"""单库检索引擎 / RRF 混合重排 / 词法与向量候选召回（v0.8.0 自 indexer.py 提取）。

模块边界：
- 独立的单库检索核心，接收只读配置与运行时实例引用；
- 运行时零反向依赖 ``mortis_rag_mcp.indexer`` Facade（仅 TYPE_CHECKING 导入）；
- ``rerank_chunks`` 与 ``_to_emb`` 随检索引擎一并迁入，Facade 经 re-export 保持导入兼容；
- numpy 保持惰性按需导入，可选依赖缺失时安全降级为标量余弦。
"""
from __future__ import annotations

from ..embedding_capabilities import embed_with_profile

from array import array
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
import math
import re
from typing import Any, TYPE_CHECKING

from .atlas import partition_atlas_chunks
from .models import Chunk, SearchFilter, _EMB_DTYPE, dedupe_by_content_hash, dedupe_by_occurrence

if TYPE_CHECKING:
    from mortis_rag_mcp.indexer import MarkdownIndexer

_RRF_K = 60

_WORD_RE = re.compile(r"[\w]+", re.UNICODE)
_ASCII_RE = re.compile(r"[A-Za-z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

_SHORT_STOPWORDS = frozenset({
    "a", "an", "at", "be", "by", "do", "go", "he", "if", "in", "is", "it",
    "me", "my", "no", "of", "on", "or", "so", "to", "up", "we", "us", "am"
})


def _to_emb(vectors: Iterable[float]) -> array:
    return array(_EMB_DTYPE, vectors)


def _lexical_haystack(chunk: Chunk) -> str:
    """为词法路检索构建匹配文本：正文 + aliases 别名追加（别名命中权重大于普通词）。"""
    aliases = chunk.metadata.get("aliases")
    if not aliases:
        return chunk.content.lower()
    clean_parts = [
        str(a).lower().strip()
        for a in aliases
        if a is not None and not isinstance(a, bool) and str(a).strip()
    ]
    if not clean_parts:
        return chunk.content.lower()
    return f"{chunk.content.lower()} {' '.join(clean_parts)}"


_MEDIA_FOOTER_RE = re.compile(r"(?:\r?\n)?Media:[^\n]*$")
_BARE_MEDIA_PLACEHOLDER_RE = re.compile(r"^\[(?:图表|音频):\s*无图注(?:\s*\(P\.\d+\))?\]\s*$")
_MEDIA_HEADER_RE = re.compile(r"^\[(?:图表|音频):\s*(?P<title>.*?)(?:\s*\(P\.\d+\))?\]\s*$")
_PLACEHOLDER_TITLES = frozenset({"图表", "音频", "无图注", ""})


def _is_media_native(chunk: Chunk) -> bool:
    return chunk.metadata.get("kind") == "media_native"


def _fragment_sort_key(chunk: Chunk) -> tuple[int, str]:
    raw = chunk.metadata.get("fragment_index", 0)
    try:
        idx = int(raw) if raw is not None and not isinstance(raw, bool) else 0
    except (TypeError, ValueError):
        idx = 0
    return (idx, chunk.id)


def _extract_proxy_rerank_text(proxy_chunks: Sequence[Chunk], policy: str) -> str | None:
    """从同 revision/occurrence 的 media_proxy 片段提取可读文本供 reranker 打分。

    返回 None 表示无可打分文本，调用方应退回 vector_only。
    """
    if not proxy_chunks:
        return None
    ordered = sorted(proxy_chunks, key=_fragment_sort_key)
    joined = "\n".join(c.content for c in ordered if c.content)
    # 剥离尾部 Media: <source> / <rev> / <oid> 元数据行，防止哈希/ID 干扰 cross-encoder
    stripped = _MEDIA_FOOTER_RE.sub("", joined).strip()
    if not stripped:
        return None
    if policy == "proxy_text":
        if _BARE_MEDIA_PLACEHOLDER_RE.match(stripped):
            return None
        return stripped
    if policy == "caption":
        parts: list[str] = []
        lines = stripped.splitlines()
        in_ocr = False
        for i, line in enumerate(lines):
            if i == 0:
                m = _MEDIA_HEADER_RE.match(line.strip())
                if m:
                    title = m.group("title").strip()
                    if title not in _PLACEHOLDER_TITLES:
                        parts.append(title)
                    continue
            if line.startswith("OCR:"):
                in_ocr = True
                ocr_val = line[4:].strip()
                if ocr_val:
                    parts.append(ocr_val)
                continue
            if line.startswith("Context:") or line.startswith("Media:"):
                in_ocr = False
                continue
            if in_ocr and line.strip():
                parts.append(line.strip())
        extracted = "\n".join(parts).strip()
        return extracted or None
    return None


def resolve_rerank_inputs(
    candidates: Sequence[Chunk],
    chunks_by_source: Mapping[str, Sequence[Chunk]],
    reranker_config: Any,
) -> tuple[list[str | None], set[int], dict[int, dict[str, Any]]]:
    """为 candidates[:cap] 解析 rerank 输入文本、跳过下标与元数据注解。

    纯内存、零 SQLite、按 unique source 局部扫描，供单库检索与 fanout 共用。
    """
    if not any(_is_media_native(c) for c in candidates):
        return ([c.content for c in candidates], set(), {})

    raw_modalities = getattr(reranker_config, "modalities", ("text",)) if reranker_config is not None else ("text",)
    modalities = tuple(str(m).strip().lower() for m in (raw_modalities or ("text",)))
    policy = str(getattr(reranker_config, "media_policy", "proxy_text") if reranker_config is not None else "proxy_text").strip().lower()
    has_multimodal_declared = "image" in modalities

    proxy_index: dict[tuple[str, str, str], list[Chunk]] = {}
    if not has_multimodal_declared and policy in {"proxy_text", "caption"}:
        native_sources = {c.source for c in candidates if _is_media_native(c)}
        for src in native_sources:
            for c in chunks_by_source.get(src, ()):
                if c.metadata.get("kind") != "media_proxy":
                    continue
                rev_id = str(c.metadata.get("revision_id") or "")
                occ_id = str(c.metadata.get("occurrence_id") or "")
                if rev_id and occ_id:
                    proxy_index.setdefault((c.source, rev_id, occ_id), []).append(c)

    doc_texts: list[str | None] = []
    skip_indices: set[int] = set()
    annotations: dict[int, dict[str, Any]] = {}

    for idx, chunk in enumerate(candidates):
        if not _is_media_native(chunk):
            doc_texts.append(chunk.content)
            continue
        if has_multimodal_declared:
            doc_texts.append(None)
            skip_indices.add(idx)
            annotations[idx] = {
                "rerank_applied": False,
                "rerank_policy": "vector_only",
                "rerank_reason": "multimodal_transport_unavailable",
            }
            continue
        if policy == "placeholder":
            doc_texts.append(chunk.content)
            annotations[idx] = {"rerank_applied": True, "rerank_policy": "placeholder"}
            continue
        if policy == "vector_only":
            doc_texts.append(None)
            skip_indices.add(idx)
            annotations[idx] = {"rerank_applied": False, "rerank_policy": "vector_only"}
            continue
        if policy in {"proxy_text", "caption"}:
            key = (
                chunk.source,
                str(chunk.metadata.get("revision_id") or ""),
                str(chunk.metadata.get("occurrence_id") or ""),
            )
            extracted = _extract_proxy_rerank_text(proxy_index.get(key, ()), policy)
            if extracted:
                doc_texts.append(extracted)
                annotations[idx] = {"rerank_applied": True, "rerank_policy": policy}
            else:
                doc_texts.append(None)
                skip_indices.add(idx)
                annotations[idx] = {
                    "rerank_applied": False,
                    "rerank_policy": "vector_only",
                    "rerank_reason": "proxy_unavailable",
                }
            continue
        doc_texts.append(None)
        skip_indices.add(idx)
        annotations[idx] = {"rerank_applied": False, "rerank_policy": "vector_only"}

    return doc_texts, skip_indices, annotations


def _apply_rerank_annotation(
    chunk: Chunk,
    idx: int,
    annotations: Mapping[int, Mapping[str, Any]] | None,
) -> Chunk:
    meta_update = annotations.get(idx) if annotations else None
    if meta_update:
        return replace(chunk, metadata={**chunk.metadata, **meta_update})
    return replace(chunk)


def rerank_chunks(
    query: str,
    ranked: list[Chunk],
    reranker_provider: Any,
    cap: int = 60,
    *,
    doc_texts: Sequence[str | None] | None = None,
    skip_indices: Iterable[int] | None = None,
    annotations: Mapping[int, Mapping[str, Any]] | None = None,
) -> list[Chunk]:
    """Reorder `ranked` with the reranker provider (module-level so the server
    can rerank a merged multi-vault candidate pool with a single API call).

    Supports slot-preserving merge when `skip_indices` or `None` entries in
    `doc_texts` exclude candidates (e.g. `vector_only` media chunks): skipped
    chunks stay pinned at their original pre-rerank positions with their
    original scores, and if nothing is rerankable the HTTP call is skipped.
    Returns the reordered list; on provider failure the input order is kept.
    """
    if not ranked:
        return ranked
    candidates = ranked[:cap]  # cap rerank payload; never send the whole corpus
    skipped = (
        {int(i) for i in skip_indices if 0 <= int(i) < len(candidates)}
        if skip_indices is not None
        else set()
    )
    rerank_indices = [
        i
        for i in range(len(candidates))
        if i not in skipped
        and (doc_texts is None or i >= len(doc_texts) or doc_texts[i] is not None)
    ]
    if not rerank_indices:
        return (
            [_apply_rerank_annotation(c, i, annotations) for i, c in enumerate(candidates)]
            + [replace(c) for c in ranked[len(candidates):]]
        )
    payload_docs = [
        doc_texts[i]
        if (doc_texts is not None and i < len(doc_texts) and doc_texts[i] is not None)
        else candidates[i].content
        for i in rerank_indices
    ]
    try:
        if hasattr(reranker_provider, "rerank_or_none"):
            reranked = reranker_provider.rerank_or_none(query, payload_docs)
        else:
            reranked = reranker_provider.rerank(query, payload_docs)
    except Exception:
        return [replace(c) for c in ranked]
    if not reranked:
        return [replace(c) for c in ranked]
    positions = {int(item["index"]): item for item in reranked if "index" in item}
    scored_rerankable: list[Chunk] = []
    for pos_idx, orig_idx in enumerate(rerank_indices):
        base = _apply_rerank_annotation(candidates[orig_idx], orig_idx, annotations)
        item = positions.get(pos_idx)
        if item is not None and "relevance_score" in item:
            scored_rerankable.append(replace(base, score=float(item["relevance_score"])))
        else:
            scored_rerankable.append(base)
    ordered_rerankable = [
        scored_rerankable[pos_idx] for pos_idx in positions if 0 <= pos_idx < len(scored_rerankable)
    ]
    ordered_rerankable += [
        chunk for pos_idx, chunk in enumerate(scored_rerankable) if pos_idx not in positions
    ]
    rerank_set = set(rerank_indices)
    r_iter = iter(ordered_rerankable)
    result_head: list[Chunk] = []
    for orig_idx, chunk in enumerate(candidates):
        if orig_idx in rerank_set:
            result_head.append(next(r_iter))
        else:
            result_head.append(_apply_rerank_annotation(chunk, orig_idx, annotations))
    return result_head + [replace(c) for c in ranked[len(candidates):]]


def cosine(left: Any, right: Any) -> float:
    """计算两个向量的余弦相似度。维度不一致时返回 0.0。"""
    if len(left) != len(right):
        return 0.0
    size = len(left)
    if not size:
        return 0.0
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for index in range(size):
        lv = left[index]
        rv = right[index]
        dot += lv * rv
        left_norm += lv * lv
        right_norm += rv * rv
    return dot / ((left_norm ** 0.5) * (right_norm ** 0.5)) if left_norm and right_norm else 0.0


def query_tokens(query: str) -> list[str]:
    """Tokenize for lexical scoring: ASCII words verbatim, CJK text as bigrams.

    The previous regex grabbed a whole CJK run as one token, which made
    lexical scoring behave like exact-substring matching for Chinese. Bigrams
    keep named entities (卡芙卡 -> 卡芙/芙卡) matchable without any tokenizer
    dependency.
    """
    tokens: list[str] = []
    for piece in _WORD_RE.findall(query):
        for word in _ASCII_RE.findall(piece):
            tokens.append(word.lower())
        for cjk in _CJK_RE.findall(piece):
            chars = list(cjk)
            if len(chars) == 1:
                tokens.append(chars[0])
            else:
                tokens.extend("".join(chars[i:i + 2]) for i in range(len(chars) - 1))
    return tokens


def _cjk_bigram_runs(query: str) -> list[tuple[str, ...]]:
    """Return unique bigrams for each CJK run of length >= 2."""
    runs: list[tuple[str, ...]] = []
    for piece in _WORD_RE.findall(query):
        for cjk in _CJK_RE.findall(piece):
            if len(cjk) >= 2:
                runs.append(tuple(dict.fromkeys(cjk[i:i + 2] for i in range(len(cjk) - 1))))
    return runs


def _fts_single_expr(text: str) -> str | None:
    terms: list[str] = []
    for piece in _WORD_RE.findall(text):
        for word in _ASCII_RE.findall(piece):
            if len(word) >= 3:
                terms.append('"' + word.lower().replace('"', '""') + '"')
        for cjk in _CJK_RE.findall(piece):
            if len(cjk) == 3:
                terms.append('"' + cjk.replace('"', '""') + '"')
            elif len(cjk) >= 4:
                shingles = [
                    cjk[index : index + 3] for index in range(len(cjk) - 2)
                ]
                joined = " OR ".join(
                    '"' + shingle.replace('"', '""') + '"' for shingle in shingles
                )
                terms.append(f"({joined})")
    if not terms:
        return None
    return " AND ".join(terms)


def fts_query(query: str, *, extra_terms: Sequence[str] | None = None) -> str | None:
    """Build an FTS5 MATCH expression from tokens of length >= 3.

    Returns None when no such token survives (e.g. a 2-char CJK query like
    "银狼"), so the caller skips the BM25 route and the bigram lexical route
    covers the query instead. Trigram cannot match <3-char queries.

    中文特判：FTS5 用的是 trigram 分词器（索引的是 3 字滑窗），而查询侧把
    整段连续 CJK 当一个引号短语的话，必须"原样连续出现"才命中。长度 >= 4 的
    CJK 段切成 3 字滑窗、用 OR 连接，让 BM25 按命中滑窗数量给分级召回。

    ``extra_terms``（可选别名扩展）：仅把长度 >= 3 的等价别名拼成 OR 分支；
    留空时输出与历史版本逐字节一致。
    """
    base_sql = _fts_single_expr(query)
    if not extra_terms:
        return base_sql
    branches: list[str] = []
    seen: set[str] = set()
    if base_sql:
        branches.append(base_sql)
        seen.add(base_sql)
    for term in extra_terms:
        t = str(term or "").strip()
        if len(t) < 3:
            continue
        expr = _fts_single_expr(t)
        if expr and expr not in seen:
            branches.append(expr)
            seen.add(expr)
    if not branches:
        return None
    if len(branches) == 1:
        return branches[0]
    return " OR ".join(f"({b})" if " " in b else b for b in branches)


def hybrid_rank(
    query: str,
    all_chunks: list[Chunk],
    lexical: dict[str, float],
    semantic_snapshot: dict[str, float],
    fts: Any,
    rrf_per_route: int,
    path_prefix: str = "",
    *,
    exact_route: list[str] | None = None,
    alias_terms: Sequence[str] | None = None,
) -> list[Chunk]:
    """Three-route RRF fusion: FTS5 BM25 + vector cosine + bigram lexical.

    chunk.score becomes the RRF value (comparable across vaults), then the
    caller sorts and reranks as usual. Any single route failing or empty is
    simply absent — search never throws.
    """
    by_id = {chunk.id: chunk for chunk in all_chunks}
    routes: list[list[str]] = []

    # Route A: FTS5 BM25 (trigram). Skipped when the query has no >=3-char token.
    fts_sql = fts_query(query, extra_terms=alias_terms)
    if fts_sql is not None and fts is not None:
        try:
            routes.append([chunk_id for chunk_id, _score in fts.search(fts_sql, rrf_per_route, path_prefix)])
        except Exception:
            pass

    # Route B: vector cosine, raw and descending.
    if semantic_snapshot:
        ordered = sorted(semantic_snapshot.items(), key=lambda item: -item[1])
        routes.append([chunk_id for chunk_id, _score in ordered[: rrf_per_route]])

    # Route C: bigram lexical soft scores, descending, score > 0 only.
    lexical_ordered = sorted(
        ((chunk_id, score) for chunk_id, score in lexical.items() if score > 0),
        key=lambda item: -item[1],
    )
    if lexical_ordered:
        routes.append([chunk_id for chunk_id, _score in lexical_ordered[: rrf_per_route]])

    # Route D: exact_terms must route
    if exact_route:
        routes.append(exact_route)

    if not routes:
        return []

    fused: dict[str, float] = {}
    for route in routes:
        for rank, chunk_id in enumerate(route, start=1):
            fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (_RRF_K + rank)

    ranked = [replace(by_id[chunk_id], score=fused[chunk_id]) for chunk_id in fused if chunk_id in by_id]
    ranked.sort(key=lambda chunk: (-chunk.score, chunk.source, int(chunk.metadata.get("chunk_index") or 0)))
    return ranked


def semantic_rank(query_vector: Iterable[float], chunks: list[Chunk]) -> list[Chunk]:
    """Batch cosine similarity (read-only: returns copies, never mutates Chunk.score)."""
    embedded = [chunk for chunk in chunks if chunk.embedding is not None and len(chunk.embedding)]
    if not embedded:
        return []
    try:
        import numpy as np
        matrix = np.asarray([chunk.embedding for chunk in embedded], dtype=np.float32)
        vector = np.asarray(query_vector, dtype=np.float32)
        denominator = np.linalg.norm(matrix, axis=1) * np.linalg.norm(vector)
        if denominator.size == 0 or float(np.linalg.norm(vector)) == 0.0:
            return []
        similarities = (matrix @ vector) / (denominator + 1e-9)
        return [replace(chunk, score=float(similarity)) for chunk, similarity in zip(embedded, similarities.tolist())]
    except Exception:
        return [replace(chunk, score=cosine(query_vector, chunk.embedding)) for chunk in embedded]


def _compile_alias_matchers(alias_terms: Sequence[str]) -> list[tuple[str, list[str], list[tuple[str, ...]], re.Pattern | None]]:
    matchers: list[tuple[str, list[str], list[tuple[str, ...]], re.Pattern | None]] = []
    seen: set[str] = set()
    for raw in alias_terms:
        alias = str(raw or "").strip()
        if len(alias) < 2:
            continue
        low = alias.lower()
        if low in seen:
            continue
        seen.add(low)
        if alias.isascii() and alias.replace("_", "").isalnum() and len(alias) < 3:
            try:
                pat = re.compile(rf"\b{re.escape(alias)}\b", re.IGNORECASE)
            except re.error:
                pat = None
            matchers.append((low, [], [], pat))
            continue
        toks = query_tokens(alias)
        runs = [run for run in _cjk_bigram_runs(alias) if len(run) >= 3]
        matchers.append((low, toks, runs, None))
    return matchers


def search_single_vault(
    owner: MarkdownIndexer,
    query: str,
    top_k: int = 10,
    use_rerank: bool = False,
    query_vector: Iterable[float] | None = None,
    filters: SearchFilter | None = None,
    dedupe: bool = True,
    *,
    exact_terms: list[str] | None = None,
    skip_semantic: bool = False,
    alias_expansions: Mapping[str, Sequence[str]] | None = None,
    atlas_hints_out: list[dict[str, Any]] | None = None,
) -> list[Chunk]:
    """单库三路混合检索管线主逻辑。"""
    try:
        top_k = max(1, min(int(top_k), owner.config.max_top_k))
    except (TypeError, ValueError):
        top_k = 10
    query = query.strip()
    all_chunks = owner.all_chunks()

    # 防御归一化 exact_terms：去空去重、单项截断 100 字符、最多 8 条
    clean_terms: list[str] = []
    if exact_terms:
        raw_terms = exact_terms if isinstance(exact_terms, (list, tuple)) else str(exact_terms).split(",")
        seen_terms: set[str] = set()
        for t in raw_terms:
            if t is None or isinstance(t, bool) or not isinstance(t, (str, int, float)):
                continue
            s = str(t).strip()[:100].lower()
            if s and s not in seen_terms:
                seen_terms.add(s)
                clean_terms.append(s)
            if len(clean_terms) >= 8:
                break

    if not query:
        ranked = [replace(c, score=0.0) for c in all_chunks]
        if clean_terms:
            ranked = [chunk for chunk in ranked if all(term in _lexical_haystack(chunk) for term in clean_terms)]
        if dedupe:
            ranked = dedupe_by_content_hash(ranked)
        # 空 query 路径：媒体 occurrence 也只留一条，避免同一媒体重复占位。
        ranked = dedupe_by_occurrence(ranked)
        atlas_cfg = getattr(owner.config, "atlas", None)
        atlas_enabled = atlas_cfg is None or bool(getattr(atlas_cfg, "enabled", True))
        atlas_prefixes = tuple(getattr(atlas_cfg, "prefixes", ("_atlas/",))) if atlas_cfg is not None else ("_atlas/",)
        atlas_max_hints = int(getattr(atlas_cfg, "max_hints", 3)) if atlas_cfg is not None else 3
        prefix = filters.path_prefix if filters is not None else ""
        if filters is None:
            ranked = owner._filter_visible_chunks(ranked)
            if atlas_enabled:
                ranked, hints = partition_atlas_chunks(
                    ranked, prefixes=atlas_prefixes, path_prefix=prefix, max_hints=atlas_max_hints
                )
                if atlas_hints_out is not None and hints:
                    atlas_hints_out.extend(hints)
            return ranked[: max(0, top_k)]
        ranked = [chunk for chunk in ranked if filters.matches(chunk)]
        ranked = owner._filter_visible_chunks(ranked)
        if atlas_enabled:
            ranked, hints = partition_atlas_chunks(
                ranked, prefixes=atlas_prefixes, path_prefix=prefix, max_hints=atlas_max_hints
            )
            if atlas_hints_out is not None and hints:
                atlas_hints_out.extend(hints)
        start, end = filters.page_slice(top_k)
        return ranked[start:end]

    q_tokens = query_tokens(query)

    short_acronym_tokens: list[str] = []
    regular_tokens: list[str] = []
    raw_words = _WORD_RE.findall(query)
    has_substantive_tokens = any(
        t not in _SHORT_STOPWORDS or (t.isascii() and any(w.isupper() and w.lower() == t for w in raw_words))
        for t in q_tokens
    )
    for token in q_tokens:
        if token.isascii() and token.isalnum() and len(token) < 3:
            is_raw_upper = any(w.isupper() and w.lower() == token for w in raw_words)
            if token not in _SHORT_STOPWORDS or is_raw_upper:
                short_acronym_tokens.append(token)
            elif not has_substantive_tokens:
                regular_tokens.append(token)
        else:
            regular_tokens.append(token)

    acronym_regex: re.Pattern | None = None
    if short_acronym_tokens:
        try:
            acronym_regex = re.compile(
                r"\b(?:" + "|".join(re.escape(t) for t in set(short_acronym_tokens)) + r")\b",
                re.IGNORECASE,
            )
        except Exception:
            acronym_regex = None

    gated_cjk_runs = [run for run in _cjk_bigram_runs(query) if len(run) >= 3]
    non_cjk_tokens = [t for t in regular_tokens if not _CJK_RE.fullmatch(t)]

    # 查询期别名扩展：不改写原始 query_tokens / gated_cjk_runs（保持 issue #21 唯一 bigram 数 M 不变）。
    resolved_aliases: Mapping[str, Sequence[str]] = {}
    if alias_expansions is not None:
        resolved_aliases = alias_expansions
    else:
        expander = getattr(owner, "expand_query_aliases", None)
        if callable(expander):
            try:
                try:
                    resolved_aliases = expander(query, visible_chunks=all_chunks) or {}
                except TypeError:
                    resolved_aliases = expander(query) or {}
            except Exception:
                resolved_aliases = {}
    alias_terms_flat: list[str] = []
    seen_alias_cf: set[str] = set()
    for items in resolved_aliases.values():
        for item in items or ():
            s = str(item or "").strip()
            if len(s) >= 2 and s.casefold() not in seen_alias_cf:
                seen_alias_cf.add(s.casefold())
                alias_terms_flat.append(s)
    alias_matchers = _compile_alias_matchers(alias_terms_flat) if alias_terms_flat else []

    lexical: dict[str, float] = {}
    must_candidates: list[tuple[str, int, str, int]] = []
    for chunk in all_chunks:
        haystack = _lexical_haystack(chunk)
        token_hits = sum(haystack.count(token) for token in regular_tokens)
        acronym_hits = len(acronym_regex.findall(chunk.content)) if acronym_regex is not None else 0
        exact_boost = 1 if query.lower() in haystack else 0
        score = float(token_hits + acronym_hits * 5.0 + exact_boost * 10)
        if gated_cjk_runs and not exact_boost and acronym_hits == 0:
            has_ascii_hit = any(t in haystack for t in non_cjk_tokens)
            if not has_ascii_hit:
                run_passed = any(
                    sum(1 for bg in run if bg in haystack) >= math.ceil(len(run) / 2)
                    for run in gated_cjk_runs
                )
                if not run_passed:
                    score = 0.0
        if alias_matchers:
            alias_best = 0.0
            for a_low, a_toks, a_runs, a_pat in alias_matchers:
                if a_pat is not None:
                    hits = len(a_pat.findall(chunk.content))
                    if hits:
                        alias_best = max(alias_best, hits * 5.0)
                    continue
                a_exact = 1 if a_low in haystack else 0
                a_hits = sum(haystack.count(tok) for tok in a_toks)
                a_score = float(a_hits + a_exact * 8)
                if a_runs and not a_exact:
                    a_passed = any(
                        sum(1 for bg in run if bg in haystack) >= math.ceil(len(run) / 2)
                        for run in a_runs
                    )
                    if not a_passed:
                        a_score = 0.0
                if a_score > alias_best:
                    alias_best = a_score
            if alias_best > 0.0:
                score = max(score, alias_best * 0.9)
        lexical[chunk.id] = score
        if clean_terms and all(term in haystack for term in clean_terms):
            hits = sum(haystack.count(term) for term in clean_terms)
            try:
                c_idx = int(chunk.metadata.get("chunk_index") or 0)
            except (TypeError, ValueError):
                c_idx = 0
            must_candidates.append((chunk.id, hits, chunk.source, c_idx))

    # 第 1 层召回保障：全库扫描构造 must 候选集并作为 route D 传入 hybrid_rank
    must: list[tuple[str, int]] = []
    exact_route: list[str] | None = None
    if must_candidates:
        must_candidates.sort(key=lambda x: (-x[1], x[2], x[3]))
        must_cap = max(owner.config.rrf_per_route, top_k)
        must = [(cid, hits) for cid, hits, _, _ in must_candidates[:must_cap]]
        exact_route = [cid for cid, _ in must]

    semantic_chunks: list[Chunk] = []
    semantic_snapshot: dict[str, float] = {}
    if not skip_semantic and owner.config.embedding.mode == "external" and owner._vector_route_allowed():
        try:
            if query_vector is None:
                query_vector = embed_with_profile(owner.embedding_provider, [query],
                                                  owner._embedding_profile, query=True)[0]
            vec_limit = max(top_k, owner.config.rrf_per_route, owner.config.rerank_cap)
            if filters is not None:
                vec_limit = max(vec_limit, min(top_k * 20, vec_limit * 8))
            pairs = owner._vector_backend.query(query_vector, vec_limit)
            semantic_snapshot = dict(pairs)
            for chunk in all_chunks:
                if chunk.id in semantic_snapshot:
                    semantic_chunks.append(replace(chunk, score=semantic_snapshot[chunk.id]))
        except Exception:
            pass

    hybrid = owner.config.use_hybrid and owner._fts is not None and owner._fts.available
    if hybrid:
        prefix = filters.path_prefix if filters is not None else ""
        ranked = hybrid_rank(
            query,
            all_chunks,
            lexical,
            semantic_snapshot,
            owner._fts,
            owner.config.rrf_per_route,
            path_prefix=prefix,
            exact_route=exact_route,
            alias_terms=alias_terms_flat or None,
        )
    else:
        ranked = []
    if not ranked:
        if semantic_chunks:
            lex_max = max(lexical[chunk.id] for chunk in semantic_chunks) or 1.0
            ranked = [
                replace(chunk, score=chunk.score + (lexical[chunk.id] / lex_max) * 0.2)
                for chunk in semantic_chunks
            ]
        else:
            ranked = [
                replace(chunk, score=lexical[chunk.id])
                for chunk in all_chunks
                if lexical[chunk.id] > 0
            ]
        # 第 2 层召回保障：非 hybrid 降级路径下，为 must 中未进入 ranked 的 chunk 追加固定保底分
        if must:
            by_id = {c.id: c for c in all_chunks}
            existing_ids = {c.id for c in ranked}
            floor_score = 1.0 / (_RRF_K + owner.config.rrf_per_route)
            for chunk_id, _ in must:
                if chunk_id not in existing_ids and chunk_id in by_id:
                    ranked.append(replace(by_id[chunk_id], score=floor_score))

    ranked.sort(key=lambda chunk: (-chunk.score, chunk.source, int(chunk.metadata.get("chunk_index") or 0)))

    # 第 3 层召回保障：融合排序后、与 filters.matches 同阶段执行硬过滤；rerank 之后不再过滤
    if clean_terms:
        ranked = [chunk for chunk in ranked if all(term in _lexical_haystack(chunk) for term in clean_terms)]

    if filters is not None:
        ranked = [chunk for chunk in ranked if filters.matches(chunk)]

    if dedupe:
        ranked = dedupe_by_content_hash(ranked)

    # E08-d：媒体候选按 occurrence 归并去双计权（proxy 与 native 只留一条）。
    ranked = dedupe_by_occurrence(ranked)

    # issue #15 根因 3：这里的两次过滤**必须各自重新**读文档库与 `.vaultignore`——
    # `tests/test_virtual_sync.py::test_ignore_final_filter_with_broken_store` 钉住
    # 「rerank 期间新写的 `.vaultignore` 必须被后一次过滤看到」。同理，上面
    # `all_chunks()` 那次也不能与这次合并：`filters.matches` 是调用方可注入的钩子，
    # `test_empty_query_filters_recheck_visibility` 钉住「set_visibility 之后同一次
    # 检索内必须返回空」。所以本卡只做**调用内**的按 source 记忆化。
    ranked = owner._filter_visible_chunks(ranked)
    # Stage 4B: separate _atlas/ clue pages BEFORE reranking and pagination so they
    # never crowd out primary chunks, consume rerank_cap, or get promoted by negative logits.
    atlas_cfg = getattr(owner.config, "atlas", None)
    if atlas_cfg is None or bool(getattr(atlas_cfg, "enabled", True)):
        atlas_prefixes = tuple(getattr(atlas_cfg, "prefixes", ("_atlas/",))) if atlas_cfg is not None else ("_atlas/",)
        atlas_max_hints = int(getattr(atlas_cfg, "max_hints", 3)) if atlas_cfg is not None else 3
        prefix = filters.path_prefix if filters is not None else ""
        ranked, split_hints = partition_atlas_chunks(
            ranked,
            prefixes=atlas_prefixes,
            path_prefix=prefix,
            max_hints=atlas_max_hints,
        )
        if atlas_hints_out is not None and split_hints:
            atlas_hints_out.extend(split_hints)
    if use_rerank and owner.reranker_provider and ranked:
        doc_texts, skip_indices, annotations = resolve_rerank_inputs(
            ranked[: owner.config.rerank_cap],
            owner._chunks,
            getattr(owner.config, "reranker", None),
        )
        ranked = rerank_chunks(
            query,
            ranked,
            owner.reranker_provider,
            cap=owner.config.rerank_cap,
            doc_texts=doc_texts,
            skip_indices=skip_indices,
            annotations=annotations,
        )
    ranked = owner._filter_visible_chunks(ranked)

    if filters is None:
        return ranked[: max(0, top_k)]
    start, end = filters.page_slice(top_k)
    return ranked[start:end]


class SearchEngine:
    """只读单库检索引擎组件。"""

    def __init__(self, owner: MarkdownIndexer) -> None:
        self.owner = owner

    def execute(
        self,
        query: str,
        top_k: int = 10,
        use_rerank: bool = False,
        query_vector: Iterable[float] | None = None,
        filters: SearchFilter | None = None,
        dedupe: bool = True,
        *,
        exact_terms: list[str] | None = None,
        skip_semantic: bool = False,
        alias_expansions: Mapping[str, Sequence[str]] | None = None,
        atlas_hints_out: list[dict[str, Any]] | None = None,
    ) -> list[Chunk]:
        return search_single_vault(
            self.owner,
            query=query,
            top_k=top_k,
            use_rerank=use_rerank,
            query_vector=query_vector,
            filters=filters,
            dedupe=dedupe,
            exact_terms=exact_terms,
            skip_semantic=skip_semantic,
            alias_expansions=alias_expansions,
            atlas_hints_out=atlas_hints_out,
        )

    @classmethod
    def search(
        cls,
        owner: MarkdownIndexer,
        query: str,
        top_k: int = 10,
        use_rerank: bool = False,
        query_vector: Iterable[float] | None = None,
        filters: SearchFilter | None = None,
        dedupe: bool = True,
        *,
        exact_terms: list[str] | None = None,
        skip_semantic: bool = False,
        alias_expansions: Mapping[str, Sequence[str]] | None = None,
        atlas_hints_out: list[dict[str, Any]] | None = None,
    ) -> list[Chunk]:
        return search_single_vault(
            owner,
            query=query,
            top_k=top_k,
            use_rerank=use_rerank,
            query_vector=query_vector,
            filters=filters,
            dedupe=dedupe,
            exact_terms=exact_terms,
            skip_semantic=skip_semantic,
            alias_expansions=alias_expansions,
            atlas_hints_out=atlas_hints_out,
        )
