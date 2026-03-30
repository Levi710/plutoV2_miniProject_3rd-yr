"""
pluto/stages/merge.py — S2 MERGE stage.

Two-pass merge for large documents:
  Pass 1: Batch-merge extractions in groups of 20
  Pass 2: Final merge of batch summaries into one coherent answer.

If the LLM returns an empty or malformed merge, the stage falls back to a
deterministic synthesis built from extracted claims so the pipeline never
finishes with an empty answer despite having evidence.
"""

from __future__ import annotations

import json
import re

from pluto.bus import MessageBus
from pluto.dispatcher import dispatch
from pluto.models import (
    ClaimStatus,
    Evidence,
    ExtractOutput,
    KeyClaim,
    MergeOutput,
    SectionPoint,
    Synthesis,
)
from pluto.tracer import Tracer


_BATCH_PROMPT = """You are synthesizing extracted facts from a document chunk batch. Produce a focused sub-summary for the user's question.

RESPOND ONLY WITH VALID JSON:
{{
  "batch_summary": "2-4 sentences covering facts relevant to the question",
  "key_claims": [
    {{
      "claim": "One atomic factual claim",
      "support": "supported|unsupported|uncertain",
      "evidence_doc_ids": ["doc_id"],
      "evidence_chunk_ids": ["chunk_id"]
    }}
  ]
}}

RULES:
- Only include claims RELEVANT to the question
- Be concise — this output will be merged with other batches
- Do NOT invent new facts

USER QUERY: {query}

EXTRACTED FACTS (batch {batch_num}/{total_batches}):
{extractions_json}
"""

_FINAL_MERGE_PROMPT = """You are a structured synthesis engine. Combine these batch summaries into ONE comprehensive answer for the user's question.

RESPOND ONLY WITH VALID JSON:
{{
  "answer_outline": [
    {{"section": "Overview", "points": ["point1", "point2"]}},
    {{"section": "Method", "points": [...]}}
  ],
  "key_claims": [
    {{
      "claim": "Merged atomic claim",
      "support": "supported|unsupported|uncertain",
      "evidence_doc_ids": ["D1"],
      "evidence_chunk_ids": ["C0"]
    }}
  ],
  "open_gaps": ["Information that is missing or unclear"]
}}

RULES:
- Focus the answer on the user's specific question — do NOT produce a generic overview
- Only combine facts from the provided summaries — NO new information
- Deduplicate overlapping claims
- Only include sections relevant to the question
{detail_guidance}

USER QUERY: {query}

{overview_context}BATCH SUMMARIES:
{batch_summaries_json}
"""

BATCH_SIZE = 20


def run_merge(
    query: str,
    extractions: list[ExtractOutput],
    tracer: Tracer,
    bus: MessageBus | None = None,
    overview: str = "",
    detail_level: str = "standard",
) -> MergeOutput:
    """S2 — Merge: two-pass batch merge so all extractions are included."""
    tracer.log("stage_start", {"stage": "merge", "extraction_count": len(extractions)})
    detail_level = _normalize_detail_level(detail_level)

    if not extractions:
        return MergeOutput(
            synthesis=Synthesis(
                answer_outline=[SectionPoint(section="Summary", points=["No content available."])]
            )
        )

    importance_rank = {"high": 3, "medium": 2, "low": 1}
    compact = []
    for ext in extractions:
        claims_data = [
            {
                "id": c.claim_id,
                "text": c.text[:200],
                "importance": c.importance.value,
                "doc": ext.doc_id,
                "chunk": ext.chunk_id,
                "quote": (c.evidence.quote if c.evidence else "")[:100],
            }
            for c in ext.extracted.claims
        ]
        compact.append(
            {
                "doc_id": ext.doc_id,
                "chunk_id": ext.chunk_id,
                "summary": ext.extracted.chunk_summary[:200] if ext.extracted.chunk_summary else "",
                "claims": claims_data,
                "_score": sum(importance_rank.get(c.get("importance", "low"), 1) for c in claims_data),
            }
        )

    compact.sort(key=lambda x: x["_score"], reverse=True)
    batches = [compact[i : i + BATCH_SIZE] for i in range(0, len(compact), BATCH_SIZE)]
    tracer.log(
        "merge_batches",
        {
            "total_extractions": len(compact),
            "batch_count": len(batches),
            "batch_size": BATCH_SIZE,
        },
    )

    batch_summaries: list[dict] = []
    for batch_index, batch in enumerate(batches):
        clean_batch = [{k: v for k, v in item.items() if k != "_score"} for item in batch]
        batch_json = json.dumps(clean_batch, indent=1, ensure_ascii=False)
        if len(batch_json) > 12000:
            batch_json = batch_json[:12000] + "\n... (truncated)"

        if len(batches) == 1:
            batch_summaries.append({"batch": 1, "content": clean_batch})
            break

        prompt = _BATCH_PROMPT.format(
            query=query,
            batch_num=batch_index + 1,
            total_batches=len(batches),
            extractions_json=batch_json,
        )

        try:
            raw = dispatch("MODE_QUICK", prompt, tracer=tracer)
            parsed = _parse_batch(raw)
            batch_summaries.append(
                {
                    "batch": batch_index + 1,
                    "batch_summary": parsed.get("batch_summary", ""),
                    "key_claims": parsed.get("key_claims", []),
                }
            )
            tracer.log(
                "merge_batch_done",
                {"batch": batch_index + 1, "claims": len(parsed.get("key_claims", []))},
            )
        except Exception as e:
            print(f"  [WARNING] Merge batch {batch_index + 1} failed: {e}")
            batch_summaries.append(
                {
                    "batch": batch_index + 1,
                    "batch_summary": " ".join(item.get("summary", "") for item in clean_batch[:5]),
                    "key_claims": [],
                }
            )

    if len(batches) == 1:
        clean_batch = [{k: v for k, v in item.items() if k != "_score"} for item in compact]
        summaries_json = json.dumps(clean_batch, indent=1, ensure_ascii=False)
    else:
        summaries_json = json.dumps(batch_summaries, indent=1, ensure_ascii=False)

    if len(summaries_json) > 14000:
        summaries_json = summaries_json[:14000] + "\n... (truncated)"

    overview_context = ""
    if overview:
        overview_context = (
            "YOUR UNDERSTANDING OF THE DOCUMENT (background context only — "
            "use only EXTRACTED FACTS below for claims):\n"
            f"{overview[:1500]}\n\n"
        )

    final_prompt = _FINAL_MERGE_PROMPT.format(
        query=query,
        detail_guidance=_detail_guidance(detail_level),
        overview_context=overview_context,
        batch_summaries_json=summaries_json,
    )

    raw_final = dispatch("MODE_REASONING", final_prompt, tracer=tracer)
    result = _parse_merge(raw_final)
    if not _has_substantive_merge(result):
        result = _fallback_merge(extractions)
    result = _stabilize_merge(result, query=query, detail_level=detail_level)

    if bus:
        bus.post("synthesizer", "draft", {"synthesis": final_prompt[:500] + "..."})

        critic_prompt = f"""
You are the CRITIC. Challenge the following synthesis for the query: "{query}"
Look for:
1. Over-generalization without specific evidence.
2. Missing nuances mentioned in the sources.

SYNTHESIS OUTLINE:
{json.dumps([section.model_dump() for section in result.synthesis.answer_outline], indent=1)}

Identify at most 2 critical flaws. If perfect, say "NO_FLAWS".
Reply in JSON: {{"flaws": ["..."]}}
"""
        try:
            critic_raw = dispatch("MODE_QUICK", critic_prompt)
            critic_data = _parse_json_object(critic_raw)
            bus.post("critic", "challenge", critic_data)

            flaws = critic_data.get("flaws", [])
            if flaws and "NO_FLAWS" not in (str(f).upper() for f in flaws):
                refine_prompt = f"""
The CRITIC identified these flaws in your draft:
{flaws}

Query: {query}
Summaries Context:
{summaries_json[:5000]}

Produce the FINAL corrected answer in JSON with keys:
- answer_outline
- key_claims
- open_gaps
"""
                refined_raw = dispatch("MODE_REASONING", refine_prompt)
                refined = _stabilize_merge(
                    _parse_merge(refined_raw),
                    query=query,
                    detail_level=detail_level,
                )
                if _has_substantive_merge(refined):
                    result = refined
                bus.post("synthesizer", "final", {"synthesis": "Corrected based on critic feedback"})
        except Exception as e:
            print(f"  [MERGE] Debate round failed: {e}")

    tracer.log(
        "stage_complete",
        {
            "stage": "merge",
            "batches_processed": len(batches),
            "total_extractions_included": len(compact),
            "sections": len(result.synthesis.answer_outline),
            "key_claims": len(result.synthesis.key_claims),
            "open_gaps": len(result.synthesis.open_gaps),
        },
    )

    return result


def _parse_json_object(raw: str) -> dict:
    """Parse JSON from an LLM response using the shared extractor first."""
    from pluto.utils import extract_json_from_response

    json_candidate = extract_json_from_response(raw)
    try:
        return json.loads(json_candidate)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass
    return {}


def _parse_batch(raw: str) -> dict:
    """Parse a batch merge response."""
    data = _parse_json_object(raw)
    if data:
        return data
    return {"batch_summary": raw[:300], "key_claims": []}


def _parse_merge(raw: str) -> MergeOutput:
    """Parse the final LLM merge response into MergeOutput."""
    data = _parse_json_object(raw)
    if not data:
        return MergeOutput(synthesis=Synthesis())

    outline = [
        SectionPoint(
            section=sec.get("section", ""),
            points=sec.get("points", []),
        )
        for sec in data.get("answer_outline", [])
        if isinstance(sec, dict)
        if sec.get("section") or sec.get("points")
    ]

    key_claims: list[KeyClaim] = []
    for kc in data.get("key_claims", []):
        if not isinstance(kc, dict):
            continue
        evidence_refs = []
        for doc_id, chunk_id in zip(kc.get("evidence_doc_ids") or [], kc.get("evidence_chunk_ids") or []):
            evidence_refs.append(Evidence(doc_id=doc_id or "", chunk_id=chunk_id or ""))

        support_str = str(kc.get("support", "supported")).lower()
        try:
            support = ClaimStatus(support_str)
        except ValueError:
            support = ClaimStatus.SUPPORTED

        key_claims.append(
            KeyClaim(
                claim=kc.get("claim", ""),
                support=support,
                evidence_refs=evidence_refs,
            )
        )

    return MergeOutput(
        synthesis=Synthesis(
            answer_outline=outline,
            key_claims=key_claims,
            open_gaps=_normalize_open_gaps(data.get("open_gaps", [])),
        )
    )


def _has_substantive_merge(result: MergeOutput) -> bool:
    """True when merge produced usable structure or claims."""
    return bool(result.synthesis.answer_outline or result.synthesis.key_claims)


def _stabilize_merge(result: MergeOutput, query: str = "", detail_level: str = "standard") -> MergeOutput:
    """Normalize merge output so later stages always get usable structure."""
    detail_level = _normalize_detail_level(detail_level)
    key_claims = _dedupe_key_claims(result.synthesis.key_claims)
    outline = _normalize_outline(
        result.synthesis.answer_outline,
        key_claims,
        query=query,
        detail_level=detail_level,
    )
    if not outline and key_claims:
        outline = _synthesize_outline_from_claims(key_claims, query=query, detail_level=detail_level)
    elif outline:
        outline = _top_up_outline(outline, key_claims, detail_level=detail_level)

    return MergeOutput(
        synthesis=Synthesis(
            answer_outline=outline,
            key_claims=key_claims,
            open_gaps=_normalize_open_gaps(result.synthesis.open_gaps),
        )
    )


def _fallback_merge(extractions: list[ExtractOutput]) -> MergeOutput:
    """Deterministic merge fallback when the LLM returns empty structure."""
    importance_rank = {"high": 3, "medium": 2, "low": 1}
    seen: set[str] = set()
    ranked_claims: list[tuple[int, KeyClaim]] = []

    for ext in extractions:
        for claim in ext.extracted.claims:
            text = (claim.text or "").strip()
            normalized = text.lower()
            if not text or normalized.startswith("no ") or normalized in seen:
                continue
            seen.add(normalized)
            evidence_refs = []
            if claim.evidence:
                evidence_refs.append(
                    Evidence(
                        doc_id=claim.evidence.doc_id,
                        chunk_id=claim.evidence.chunk_id,
                        where=claim.evidence.where,
                        quote=claim.evidence.quote,
                    )
                )
            ranked_claims.append(
                (
                    importance_rank.get(claim.importance.value, 1),
                    KeyClaim(
                        claim=text,
                        support=ClaimStatus.SUPPORTED if evidence_refs else ClaimStatus.UNCERTAIN,
                        evidence_refs=evidence_refs,
                    ),
                )
            )

    ranked_claims.sort(key=lambda item: item[0], reverse=True)
    top_claims = [claim for _, claim in ranked_claims[:8]]
    summary_points = [claim.claim for claim in top_claims[:5]]

    sections = []
    if summary_points:
        sections.append(SectionPoint(section="Summary", points=summary_points))

    return MergeOutput(
        synthesis=Synthesis(
            answer_outline=sections,
            key_claims=top_claims,
            open_gaps=[],
        )
    )


def _dedupe_key_claims(key_claims: list[KeyClaim]) -> list[KeyClaim]:
    """Collapse duplicate claim texts while preserving evidence."""
    seen: set[str] = set()
    normalized_claims: list[KeyClaim] = []

    for key_claim in key_claims:
        text = _clean_text(key_claim.claim)
        fingerprint = _fingerprint(text)
        if not text or fingerprint in seen:
            continue
        seen.add(fingerprint)
        normalized_claims.append(
            KeyClaim(
                claim=text,
                support=key_claim.support,
                evidence_refs=_dedupe_evidence_refs(key_claim.evidence_refs),
            )
        )

    return normalized_claims


def _normalize_outline(
    outline: list[SectionPoint],
    key_claims: list[KeyClaim],
    query: str = "",
    detail_level: str = "standard",
) -> list[SectionPoint]:
    """Clean sections and discard empty/duplicate points."""
    detail_level = _normalize_detail_level(detail_level)
    point_cap = 7 if detail_level == "detailed" else 5
    normalized: list[SectionPoint] = []
    seen_points: set[str] = set()

    for section in outline:
        title = _clean_text(section.section) or _infer_section_title(query)
        points: list[str] = []
        for point in section.points:
            text = _clean_text(point)
            fingerprint = _fingerprint(text)
            if not text or fingerprint in seen_points:
                continue
            seen_points.add(fingerprint)
            points.append(text)
        if points:
            normalized.append(SectionPoint(section=title, points=points[:point_cap]))

    if not normalized and key_claims:
        return _synthesize_outline_from_claims(key_claims, query=query, detail_level=detail_level)

    return normalized


def _synthesize_outline_from_claims(
    key_claims: list[KeyClaim],
    query: str = "",
    detail_level: str = "standard",
) -> list[SectionPoint]:
    """Build deterministic sections when the LLM only returns flat claims."""
    detail_level = _normalize_detail_level(detail_level)
    claim_cap = 10 if detail_level == "detailed" else 6
    point_cap = 4 if detail_level == "detailed" else 3
    primary_title = _infer_section_title(query)
    grouped: list[tuple[str, list[str]]] = [
        (primary_title, []),
        ("Evidence Highlights", []),
        ("Caveats", []),
    ]

    for key_claim in key_claims[:claim_cap]:
        text = _clean_text(key_claim.claim)
        if not text:
            continue
        lowered = text.lower()
        target_index = 0
        if any(term in lowered for term in ("limitation", "limitations", "caveat", "future work", "trade-off", "weakness")):
            target_index = 2
        elif re.search(r"\d", lowered) or any(
            term in lowered for term in ("result", "results", "accuracy", "asr", "performance", "benchmark", "improve", "reduction")
        ):
            target_index = 1 if primary_title != "Results" else 0
        grouped[target_index][1].append(text)

    sections = [
        SectionPoint(section=title, points=points[:point_cap])
        for title, points in grouped
        if points
    ]
    if sections:
        return sections

    fallback_cap = 6 if detail_level == "detailed" else 4
    fallback_points = [_clean_text(item.claim) for item in key_claims[:fallback_cap] if _clean_text(item.claim)]
    if fallback_points:
        return [SectionPoint(section=primary_title, points=fallback_points)]
    return []


def _top_up_outline(
    outline: list[SectionPoint],
    key_claims: list[KeyClaim],
    detail_level: str = "standard",
) -> list[SectionPoint]:
    """Backfill thin outlines with top claims so the final answer stays readable."""
    detail_level = _normalize_detail_level(detail_level)
    minimum_points = 6 if detail_level == "detailed" else 3
    target_points = 8 if detail_level == "detailed" else 4
    total_points = sum(len(section.points) for section in outline)
    if total_points >= minimum_points or not key_claims:
        return outline

    seen = {_fingerprint(point) for section in outline for point in section.points}
    extras: list[str] = []
    for key_claim in key_claims:
        text = _clean_text(key_claim.claim)
        fingerprint = _fingerprint(text)
        if not text or fingerprint in seen:
            continue
        seen.add(fingerprint)
        extras.append(text)
        if total_points + len(extras) >= target_points:
            break

    if extras:
        outline[0].points.extend(extras)
    return outline


def _normalize_detail_level(detail_level: str | None) -> str:
    return "detailed" if str(detail_level or "").strip().lower() == "detailed" else "standard"


def _detail_guidance(detail_level: str) -> str:
    if _normalize_detail_level(detail_level) == "detailed":
        return (
            "- Provide a thorough answer with richer coverage when the evidence supports it\n"
            "- Prefer 3-5 sections with 3-5 concrete points per section\n"
            "- Include methodology, findings, limitations, and implications when they are present in the summaries"
        )
    return (
        "- Keep the answer focused and concise\n"
        "- Prefer 2-4 sections with 2-3 concrete points per section"
    )


def _dedupe_evidence_refs(evidence_refs: list[Evidence]) -> list[Evidence]:
    seen: set[tuple[str, str, str, str]] = set()
    deduped: list[Evidence] = []
    for evidence in evidence_refs:
        key = (
            evidence.doc_id,
            evidence.chunk_id,
            evidence.where,
            evidence.quote,
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(evidence)
    return deduped


def _infer_section_title(query: str) -> str:
    query_norm = _fingerprint(query)
    if any(term in query_norm for term in ("contribution", "contributions", "main contribution", "main contributions")):
        return "Main Contributions"
    if any(term in query_norm for term in ("result", "results", "performance", "accuracy", "benchmark")):
        return "Results"
    if any(term in query_norm for term in ("method", "approach", "architecture", "pipeline", "system design")):
        return "Method Highlights"
    return "Summary"


def _clean_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = re.sub(r"^[\-\*\u2022\d\.\)\(:\s]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _fingerprint(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _normalize_open_gaps(raw_open_gaps) -> list[str]:
    """Normalize LLM open-gap outputs into simple strings."""
    if not isinstance(raw_open_gaps, list):
        return []

    normalized = []
    seen: set[str] = set()
    for item in raw_open_gaps:
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = str(item.get("description") or item.get("gap") or item.get("title") or "").strip()
        else:
            text = str(item).strip()
        text = _clean_text(text)
        fingerprint = _fingerprint(text)
        if not text or fingerprint in seen:
            continue
        if fingerprint in {"information that is missing or unclear", "missing information", "unclear information", "n a"}:
            continue
        seen.add(fingerprint)
        if text:
            normalized.append(text)
    return normalized
