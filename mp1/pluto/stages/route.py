"""
pluto/stages/route.py — S0 ROUTE stage (Phase B).

Scores all chunks but extracts only a targeted subset. The planner now keeps
good relevance coverage without sending the entire corpus through extraction.
"""

from __future__ import annotations

import math
import re

from pluto.bus import MessageBus
from pluto.chunker import classify_chunk
from pluto.dispatcher import dispatch
from pluto.models import (
    Budgets,
    CHUNK_TYPE_TO_MODE,
    ChunkPlan,
    ChunkType,
    DocScope,
    Priority,
    RouteOutput,
)
from pluto.tools import CorpusTools
from pluto.tracer import Tracer
from pluto.utils import extract_json_from_response

TARGET_DOC_LIMIT = 5
MIN_CHUNKS_PER_DOC = 2
MAX_CHUNKS_PER_DOC = 6
GLOBAL_BASE_EXTRACTIONS = 8
GLOBAL_GROWTH_PER_DOC = 4
GLOBAL_MAX_EXTRACTIONS = 18
PRIMARY_RELEVANCE_FLOOR = 0.18
SECONDARY_RELEVANCE_FLOOR = 0.05


def run_route(
    query: str,
    tools: CorpusTools,
    tracer: Tracer,
    bus: MessageBus | None = None,
    selected_doc_ids: list[str] | None = None,
    detail_level: str = "standard",
) -> RouteOutput:
    """S0 — Route: score all chunks and build a focused chunk plan."""
    tracer.log("stage_start", {"stage": "route", "query": query})

    selected_doc_ids = [doc_id for doc_id in (selected_doc_ids or []) if str(doc_id).strip()]
    selected_doc_set = set(selected_doc_ids)
    docs = tools.list_docs()
    if selected_doc_set:
        docs = [doc for doc in docs if doc.get("doc_id") in selected_doc_set]

    search_results = tools.search(
        query,
        filters={"doc_ids": selected_doc_ids} if selected_doc_ids else None,
    )

    doc_scope: list[DocScope] = []
    target_doc_ids: list[str] = []
    directly_mentioned = _direct_doc_matches(query, docs)

    if selected_doc_ids:
        valid_selected = [doc["doc_id"] for doc in docs if doc.get("doc_id")]
        if not valid_selected:
            tracer.log("route_empty", {"reason": "selected documents not found in corpus"})
            return RouteOutput(user_query=query, doc_scope=[], chunk_plan=[], budgets=Budgets())

        doc_reason_map = {
            doc_id: "Selected from corpus"
            for doc_id in valid_selected
        }
        for doc_id in directly_mentioned:
            if doc_id in doc_reason_map:
                doc_reason_map[doc_id] = "Selected from corpus and referenced directly in the query"

        for doc_id in valid_selected:
            doc_scope.append(DocScope(doc_id=doc_id, reason=doc_reason_map[doc_id]))
            target_doc_ids.append(doc_id)
    elif directly_mentioned:
        for doc_id in directly_mentioned[:TARGET_DOC_LIMIT]:
            if doc_id not in target_doc_ids:
                doc_scope.append(DocScope(doc_id=doc_id, reason="Referenced directly in the query"))
                target_doc_ids.append(doc_id)
    elif search_results:
        for sr in search_results[:TARGET_DOC_LIMIT]:
            doc_id = sr["doc_id"]
            if doc_id not in target_doc_ids:
                doc_scope.append(DocScope(doc_id=doc_id, reason=f"Matched query with score {sr['score']}"))
                target_doc_ids.append(doc_id)
    else:
        for doc in docs[:TARGET_DOC_LIMIT]:
            doc_id = doc["doc_id"]
            if doc_id not in target_doc_ids:
                doc_scope.append(DocScope(doc_id=doc_id, reason="No search hits — including for broad coverage"))
                target_doc_ids.append(doc_id)

    if not target_doc_ids:
        tracer.log("route_empty", {"reason": "no documents in corpus"})
        return RouteOutput(user_query=query, doc_scope=[], chunk_plan=[], budgets=Budgets())

    budgets = Budgets()
    all_scored: list[dict] = []

    for doc_id in target_doc_ids:
        chunks = tools.get_all_chunks(doc_id)
        chunk_topic_map = tools.doc_index.get_chunk_topics(doc_id) if tools.doc_index else {}

        for chunk_index, chunk_text in enumerate(chunks):
            if not chunk_text.strip():
                continue

            chunk_type = classify_chunk(chunk_text)
            if chunk_type == ChunkType.NOISE:
                continue

            chunk_id = f"C{chunk_index}"
            chunk_topics = chunk_topic_map.get(chunk_id, [])
            score = _score_relevance(query, chunk_text, chunk_index, chunk_topics)

            all_scored.append(
                {
                    "doc_id": doc_id,
                    "chunk_index": chunk_index,
                    "chunk_id": chunk_id,
                    "chunk_text": chunk_text,
                    "chunk_topics": chunk_topics,
                    "chunk_type": chunk_type,
                    "relevance_score": score,
                }
            )

    all_scored.sort(key=lambda item: item["relevance_score"], reverse=True)
    selected_chunks = _select_chunks_for_extraction(all_scored, target_doc_ids, detail_level=detail_level)

    budgets.max_chunks_to_read = len(selected_chunks)
    budgets.max_extractions = len(selected_chunks)

    tracer.log(
        "route_scoring",
        {
            "total_chunks_scanned": len(all_scored),
            "top_chunks_selected": len(selected_chunks),
            "top_scores": [round(c["relevance_score"], 3) for c in selected_chunks[:5]],
            "selected_doc_scope": selected_doc_ids,
            "detail_level": detail_level,
        },
    )

    chunk_plan: list[ChunkPlan] = []
    for item in selected_chunks:
        priority = _priority_from_score(item["relevance_score"])
        chunk_plan.append(
            ChunkPlan(
                doc_id=item["doc_id"],
                chunk_id=item["chunk_id"],
                where=f"chunk {item['chunk_index']}",
                chunk_type=item["chunk_type"],
                mode=CHUNK_TYPE_TO_MODE[item["chunk_type"]],
                priority=priority,
                task=f"Extract from {item['chunk_type'].value} chunk (relevance: {item['relevance_score']:.2f})",
            )
        )

    if bus:
        bus.post("planner", "chunk_plan", {"plan": chunk_plan})

        audit_prompt = f"""
You are the STRATEGIST. Audit the following retrieval plan for the query: "{query}"

PLAN:
{chunk_plan}

Identify if any critical document sections or topics are missing.
If the plan is good, say "APPROVED".
If missing something, provide a SUPPLEMENTARY LIST of chunk_ids or topics.
Reply in valid JSON: {{"status": "APPROVED" | "REVISED", "supplement": []}}
"""
        try:
            audit_raw = dispatch("MODE_REASONING", audit_prompt)
            audit_data = __import__("json").loads(extract_json_from_response(audit_raw))
            bus.post("strategist", "audit", audit_data)
        except Exception as e:
            print(f"  [ROUTE] Strategist audit failed: {e}")

    priority_order = {Priority.HIGH: 0, Priority.MEDIUM: 1, Priority.LOW: 2}
    chunk_plan.sort(key=lambda cp: (priority_order[cp.priority], cp.doc_id, cp.chunk_id))

    result = RouteOutput(
        user_query=query,
        doc_scope=doc_scope,
        chunk_plan=chunk_plan,
        budgets=budgets,
    )

    tracer.log(
        "stage_complete",
        {
            "stage": "route",
            "docs_found": len(doc_scope),
            "chunks_planned": len(chunk_plan),
            "total_scanned": len(all_scored),
        },
    )
    return result


def _select_chunks_for_extraction(
    all_scored: list[dict],
    target_doc_ids: list[str],
    detail_level: str = "standard",
) -> list[dict]:
    """Select a relevance-focused but diverse chunk subset."""
    if not all_scored:
        return []

    global_cap = min(
        len(all_scored),
        _selection_limits(
            detail_level=detail_level,
            total_scored=len(all_scored),
            target_doc_count=len(target_doc_ids),
        )[0],
    )
    per_doc_cap = _selection_limits(
        detail_level=detail_level,
        total_scored=len(all_scored),
        target_doc_count=len(target_doc_ids),
    )[1]

    grouped: dict[str, list[dict]] = {doc_id: [] for doc_id in target_doc_ids}
    for item in all_scored:
        grouped.setdefault(item["doc_id"], []).append(item)
    for items in grouped.values():
        items.sort(key=lambda item: item["relevance_score"], reverse=True)

    selected: list[dict] = []
    selected_keys: set[tuple[str, str]] = set()

    def add_item(item: dict) -> bool:
        key = (item["doc_id"], item["chunk_id"])
        if key in selected_keys or len(selected) >= global_cap:
            return False
        selected.append(item)
        selected_keys.add(key)
        return True

    for doc_id in target_doc_ids:
        doc_items = grouped.get(doc_id, [])
        if not doc_items:
            continue

        chosen_for_doc = 0
        for anchor in _anchor_candidates(doc_items):
            if chosen_for_doc >= per_doc_cap:
                break
            if add_item(anchor):
                chosen_for_doc += 1

        for item in doc_items:
            if chosen_for_doc >= per_doc_cap:
                break
            if item["relevance_score"] >= PRIMARY_RELEVANCE_FLOOR and add_item(item):
                chosen_for_doc += 1

        for item in doc_items:
            if chosen_for_doc >= MIN_CHUNKS_PER_DOC or chosen_for_doc >= per_doc_cap:
                break
            if add_item(item):
                chosen_for_doc += 1

    for item in all_scored:
        if len(selected) >= global_cap:
            break
        if item["relevance_score"] >= SECONDARY_RELEVANCE_FLOOR:
            add_item(item)

    minimum_target = min(len(all_scored), max(4, len(target_doc_ids) * MIN_CHUNKS_PER_DOC))
    if detail_level == "detailed":
        minimum_target = min(len(all_scored), max(minimum_target, len(target_doc_ids) * (MIN_CHUNKS_PER_DOC + 1)))

    if len(selected) < minimum_target:
        for item in all_scored:
            if len(selected) >= minimum_target:
                break
            add_item(item)

    selected.sort(key=lambda item: item["relevance_score"], reverse=True)
    return selected


def _selection_limits(detail_level: str, total_scored: int, target_doc_count: int) -> tuple[int, int]:
    """Return global and per-doc extraction caps for the chosen answer depth."""
    doc_count = max(1, target_doc_count)
    base = GLOBAL_BASE_EXTRACTIONS
    growth = GLOBAL_GROWTH_PER_DOC
    global_max = GLOBAL_MAX_EXTRACTIONS
    per_doc_max = MAX_CHUNKS_PER_DOC

    if detail_level == "detailed":
        base += 4
        growth += 2
        global_max += 10
        per_doc_max += 2

    global_cap = max(
        base,
        min(global_max, base + (doc_count - 1) * growth),
    )
    global_cap = min(total_scored, global_cap)
    per_doc_cap = max(MIN_CHUNKS_PER_DOC, min(per_doc_max, math.ceil(global_cap / doc_count)))
    return global_cap, per_doc_cap


def _anchor_candidates(doc_items: list[dict]) -> list[dict]:
    """Always keep a small amount of structural context per document."""
    anchors: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def maybe_add(item: dict | None):
        if not item:
            return
        key = (item["doc_id"], item["chunk_id"])
        if key not in seen:
            anchors.append(item)
            seen.add(key)

    maybe_add(doc_items[0])

    intro = min(doc_items, key=lambda item: item["chunk_index"])
    maybe_add(intro)

    conclusion_like = _best_conclusion_like(doc_items)
    maybe_add(conclusion_like)

    return anchors


def _best_conclusion_like(doc_items: list[dict]) -> dict | None:
    """Pick a likely summary/conclusion chunk when one is visible."""
    if not doc_items:
        return None

    max_index = max(item["chunk_index"] for item in doc_items)
    candidates = []
    for item in doc_items:
        text = item["chunk_text"].lower()
        topics = [str(topic).lower() for topic in item.get("chunk_topics", [])]
        is_summaryish = any(
            marker in text
            for marker in ["conclusion", "summary", "limitations", "future work", "discussion"]
        ) or any(topic in topics for topic in ["conclusion", "summary", "limitations", "discussion", "results"])
        if is_summaryish or item["chunk_index"] >= max_index - 1:
            candidates.append(item)

    if not candidates:
        return None
    return max(candidates, key=lambda item: item["relevance_score"])


def _priority_from_score(score: float) -> Priority:
    if score >= 0.55:
        return Priority.HIGH
    if score >= 0.22:
        return Priority.MEDIUM
    return Priority.LOW


def _direct_doc_matches(query: str, docs: list[dict[str, str]]) -> list[str]:
    """Prefer explicitly named docs when the query clearly references one."""
    normalized_query = _normalize_for_match(query)
    matches = []
    for doc in docs:
        doc_id = doc.get("doc_id", "")
        filename = doc.get("filename", "")
        candidates = [_normalize_for_match(doc_id), _normalize_for_match(filename.replace(".md", "").replace(".txt", ""))]
        if any(candidate and candidate in normalized_query for candidate in candidates):
            matches.append(doc_id)
    return matches


def _normalize_for_match(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


_SYNONYMS: dict[str, list[str]] = {
    "architecture": ["model", "network", "structure", "framework", "design"],
    "model": ["architecture", "network", "method"],
    "accuracy": ["precision", "performance", "miou", "result"],
    "performance": ["accuracy", "speed", "fps", "result", "efficiency"],
    "dataset": ["data", "benchmark", "corpus", "training"],
    "method": ["approach", "technique", "algorithm", "procedure"],
    "result": ["finding", "outcome", "performance", "accuracy"],
    "limitation": ["weakness", "drawback", "constraint", "challenge"],
    "conclusion": ["summary", "finding", "result"],
    "training": ["learning", "optimization", "fitting"],
    "encoder": ["backbone", "feature extractor"],
    "decoder": ["segmentation head", "output"],
    "loss": ["objective", "cost function", "criterion"],
    "speed": ["fps", "latency", "inference time", "real-time"],
    "comparison": ["benchmark", "versus", "baseline"],
}


def _score_relevance(
    query: str,
    chunk_text: str,
    chunk_index: int,
    chunk_topics: list[str] | None = None,
) -> float:
    """Score a chunk by keyword and topic overlap."""
    query_lower = query.lower()
    chunk_lower = chunk_text.lower()

    query_words = [w for w in re.split(r"\W+", query_lower) if len(w) > 2]
    if not query_words:
        return 0.1

    expanded = set(query_words)
    for word in query_words:
        expanded.update(_SYNONYMS.get(word, []))
    expanded_words = list(expanded)

    word_hits = sum(1 for word in expanded_words if word in chunk_lower)
    score = word_hits / len(query_words)

    if query_lower in chunk_lower:
        score += 0.5
    if word_hits >= 2:
        score += 0.1 * (word_hits - 1)
    if chunk_index < 3:
        score += 0.05

    if chunk_topics:
        topic_hits = sum(1 for word in query_words if any(word in topic for topic in chunk_topics))
        if topic_hits > 0:
            score += 0.3 * (topic_hits / len(query_words))

        query_str = " ".join(query_words)
        if any(role in chunk_topics for role in ["results", "discussion"]):
            if any(kw in query_str for kw in ["result", "accuracy", "performance", "dataset", "test", "experiment", "achieve"]):
                score += 0.25
        if any(role in chunk_topics for role in ["method", "methodology"]):
            if any(kw in query_str for kw in ["method", "architecture", "model", "approach", "design", "how", "technique"]):
                score += 0.25

    return score
