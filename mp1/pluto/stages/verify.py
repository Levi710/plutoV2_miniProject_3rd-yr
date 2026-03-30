"""
pluto/stages/verify.py — S3 VERIFY stage.

Cross-checks merged claims against extracted evidence. The verifier now ranks
candidate evidence first, uses direct support when the match is obvious, and
falls back to an LLM only for ambiguous cases. This improves both speed and
confidence stability.
"""

from __future__ import annotations

import json
import re

from pluto.bus import MessageBus
from pluto.dispatcher import dispatch
from pluto.models import (
    CheckedClaim,
    ClaimStatus,
    Evidence,
    ExtractOutput,
    MergeOutput,
    Verification,
    VerifyOutput,
)
from pluto.tracer import Tracer
from pluto.utils import extract_json_from_response

DIRECT_SUPPORT_THRESHOLD = 0.72
LLM_CHECK_THRESHOLD = 0.18
UNCERTAIN_THRESHOLD = 0.28
MAX_EVIDENCE_CANDIDATES = 6
GAP_RATIO_THRESHOLD = 0.67
MAX_GAP_QUESTIONS = 3
STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "through",
    "into",
    "onto",
    "that",
    "this",
    "these",
    "those",
    "their",
    "there",
    "here",
    "were",
    "was",
    "are",
    "is",
    "its",
    "our",
    "your",
    "over",
    "under",
    "across",
    "between",
    "within",
    "about",
    "after",
    "before",
    "than",
    "then",
}
METRIC_HINTS = {
    "accuracy",
    "rate",
    "score",
    "percent",
    "asr",
    "benchmark",
    "performance",
    "latency",
    "reduction",
    "improvement",
    "improvements",
    "result",
    "results",
    "evaluation",
    "evaluations",
}
METHOD_HINTS = {
    "method",
    "approach",
    "pipeline",
    "architecture",
    "system",
    "framework",
    "coordinator",
    "worker",
}


def run_verify(
    merge_output: MergeOutput,
    extractions: list[ExtractOutput],
    tracer: Tracer,
    bus: MessageBus | None = None,
) -> VerifyOutput:
    """S3 — Verify: cross-check merged claims against extraction evidence."""
    tracer.log("stage_start", {"stage": "verify"})

    claims_to_check = [kc.claim.strip() for kc in merge_output.synthesis.key_claims if kc.claim.strip()]
    evidence_pool = _build_evidence_pool(extractions)

    checked_results: list[CheckedClaim] = []
    gaps: list[str] = []

    for claim in claims_to_check:
        candidates = _rank_evidence_for_claim(claim, evidence_pool)
        final_status = ClaimStatus.UNSUPPORTED
        final_evidence: list[Evidence] = []

        if candidates:
            top = candidates[0]
            if top["score"] >= DIRECT_SUPPORT_THRESHOLD:
                final_status = ClaimStatus.SUPPORTED
                final_evidence = [_candidate_to_evidence(top)]
            else:
                shortlisted = candidates[:MAX_EVIDENCE_CANDIDATES]
                if top["score"] >= LLM_CHECK_THRESHOLD:
                    prompt = _VERIFY_PROMPT.format(
                        claims_json=json.dumps([{"claim": claim}], indent=1),
                        evidence_json=json.dumps([_prompt_evidence(item) for item in shortlisted], indent=1),
                    )

                    verdict = _parse_verify_json(dispatch("MODE_QUICK", prompt, tracer=tracer))
                    status, evidence = _extract_single_verdict(verdict, shortlisted)

                    if status == ClaimStatus.UNCERTAIN and top["score"] >= UNCERTAIN_THRESHOLD:
                        verdict = _parse_verify_json(dispatch("MODE_REASONING", prompt, tracer=tracer))
                        status, evidence = _extract_single_verdict(verdict, shortlisted)

                    if status is not None:
                        final_status = status
                        final_evidence = evidence
                    elif top["score"] >= UNCERTAIN_THRESHOLD:
                        final_status = ClaimStatus.UNCERTAIN
                        final_evidence = [_candidate_to_evidence(top)]
                elif top["score"] >= UNCERTAIN_THRESHOLD:
                    final_status = ClaimStatus.UNCERTAIN
                    final_evidence = [_candidate_to_evidence(top)]

        checked_results.append(
            CheckedClaim(
                claim=claim,
                status=final_status,
                evidence=final_evidence,
            )
        )

    unsupported = [item.claim for item in checked_results if item.status == ClaimStatus.UNSUPPORTED]
    if _should_generate_followups(checked_results):
        gaps = _build_followups(unsupported)
        if bus and gaps:
            bus.post("verifier", "gap_report", {"gaps": gaps})

    result = VerifyOutput(
        verification=Verification(
            checked_claims=checked_results,
            unsupported_claims=[item.claim for item in checked_results if item.status == ClaimStatus.UNSUPPORTED],
            required_followups=gaps,
        )
    )

    tracer.log(
        "stage_complete",
        {
            "stage": "verify",
            "checked": len(checked_results),
            "supported": sum(1 for item in checked_results if item.status == ClaimStatus.SUPPORTED),
            "uncertain": sum(1 for item in checked_results if item.status == ClaimStatus.UNCERTAIN),
        },
    )
    return result


_VERIFY_PROMPT = """You are an evidence verification engine. Check each claim below against the source evidence provided.

For EACH claim, determine if it is:
- "supported": the evidence directly or clearly supports the same factual meaning, even if phrased as a paraphrase
- "uncertain": the evidence is related but not specific enough to fully confirm the claim
- "unsupported": no provided evidence supports the core factual meaning

Be conservative, but prefer "uncertain" over "unsupported" when the evidence is close.

RESPOND ONLY WITH VALID JSON:
{{
  "checked_claims": [
    {{
      "claim": "The claim text",
      "status": "supported|unsupported|uncertain",
      "evidence_doc_id": "D1",
      "evidence_chunk_id": "C0",
      "reason": "Brief explanation"
    }}
  ],
  "unsupported_claims": [],
  "required_followups": []
}}

CLAIMS:
{claims_json}

EVIDENCE:
{evidence_json}
"""


def _build_evidence_pool(extractions: list[ExtractOutput]) -> list[dict]:
    pool: list[dict] = []
    for ext in extractions:
        for claim in ext.extracted.claims:
            if claim.evidence:
                pool.append(
                    {
                        "doc_id": claim.evidence.doc_id,
                        "chunk_id": claim.evidence.chunk_id,
                        "where": claim.evidence.where,
                        "text": claim.text,
                        "quote": claim.evidence.quote,
                    }
                )
    return pool


def _rank_evidence_for_claim(claim: str, evidence_pool: list[dict]) -> list[dict]:
    ranked = []
    for evidence in evidence_pool:
        score = _claim_similarity(claim, evidence["text"], evidence.get("quote", ""))
        if score > 0:
            enriched = dict(evidence)
            enriched["score"] = score
            ranked.append(enriched)
    ranked.sort(key=lambda item: item["score"], reverse=True)
    return ranked


def _claim_similarity(claim: str, evidence_text: str, quote: str) -> float:
    claim_norm = _normalize_text(claim)
    evidence_norm = _normalize_text(f"{evidence_text} {quote}")
    if not claim_norm or not evidence_norm:
        return 0.0

    if claim_norm in evidence_norm or evidence_norm in claim_norm:
        return 1.0

    claim_tokens = set(_tokenize(claim_norm))
    evidence_tokens = set(_tokenize(evidence_norm))
    if not claim_tokens or not evidence_tokens:
        return 0.0

    overlap = claim_tokens & evidence_tokens
    recall = len(overlap) / len(claim_tokens)
    precision = len(overlap) / len(evidence_tokens)
    quote_bonus = 0.08 if quote and overlap else 0.0
    return round((recall * 0.75) + (precision * 0.25) + quote_bonus, 4)


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).lower()).strip()


def _tokenize(text: str) -> list[str]:
    return [
        token
        for token in re.split(r"\W+", text)
        if len(token) > 2 and token not in STOPWORDS
    ]


def _candidate_to_evidence(candidate: dict) -> Evidence:
    return Evidence(
        doc_id=candidate.get("doc_id", ""),
        chunk_id=candidate.get("chunk_id", ""),
        where=candidate.get("where", ""),
        quote=candidate.get("quote", ""),
    )


def _prompt_evidence(candidate: dict) -> dict:
    return {
        "doc_id": candidate.get("doc_id", ""),
        "chunk_id": candidate.get("chunk_id", ""),
        "text": candidate.get("text", ""),
        "quote": candidate.get("quote", ""),
    }


def _extract_single_verdict(v_data: dict, candidates: list[dict]) -> tuple[ClaimStatus | None, list[Evidence]]:
    checked = v_data.get("checked_claims", [])
    if not checked:
        return None, []

    item = checked[0]
    if not isinstance(item, dict):
        return None, []

    status_raw = str(item.get("status", "")).lower()
    try:
        status = ClaimStatus(status_raw)
    except ValueError:
        return None, []

    evidence = []
    doc_id = item.get("evidence_doc_id")
    chunk_id = item.get("evidence_chunk_id")
    if doc_id:
        evidence.append(
            Evidence(
                doc_id=doc_id,
                chunk_id=chunk_id or "",
                quote=item.get("quote", ""),
            )
        )
    elif candidates and status != ClaimStatus.UNSUPPORTED:
        evidence.append(_candidate_to_evidence(candidates[0]))

    return status, evidence


def _parse_verify_json(raw: str) -> dict:
    try:
        return json.loads(extract_json_from_response(raw))
    except Exception:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            try:
                return json.loads(match.group())
            except Exception:
                pass
        return {}


def _parse_verify(raw: str) -> VerifyOutput:
    """Backward-compatible parser for verifier dumps used by local tests/tools."""
    data = _parse_verify_json(raw)

    checked_claims = []
    for item in data.get("checked_claims", []):
        if not isinstance(item, dict):
            continue
        status_raw = str(item.get("status", "unsupported")).lower()
        try:
            status = ClaimStatus(status_raw)
        except ValueError:
            status = ClaimStatus.UNSUPPORTED

        evidence = []
        doc_id = item.get("evidence_doc_id")
        if doc_id:
            evidence.append(
                Evidence(
                    doc_id=doc_id,
                    chunk_id=item.get("evidence_chunk_id", ""),
                    where=item.get("where", ""),
                    quote=item.get("quote", ""),
                )
            )

        checked_claims.append(
            CheckedClaim(
                claim=item.get("claim", ""),
                status=status,
                evidence=evidence,
            )
        )

    unsupported_claims = data.get("unsupported_claims")
    if not isinstance(unsupported_claims, list):
        unsupported_claims = [item.claim for item in checked_claims if item.status == ClaimStatus.UNSUPPORTED]

    required_followups = data.get("required_followups", [])
    if not isinstance(required_followups, list):
        required_followups = []

    return VerifyOutput(
        verification=Verification(
            checked_claims=checked_claims,
            unsupported_claims=unsupported_claims,
            required_followups=required_followups,
        )
    )


def _should_generate_followups(checked_results: list[CheckedClaim]) -> bool:
    unsupported_count = sum(1 for item in checked_results if item.status == ClaimStatus.UNSUPPORTED)
    if unsupported_count == 0:
        return False
    if unsupported_count >= 2:
        return True
    total = max(1, len(checked_results))
    return (unsupported_count / total) >= GAP_RATIO_THRESHOLD


def _build_followups(unsupported_claims: list[str]) -> list[str]:
    followups: list[str] = []
    seen: set[str] = set()
    for claim in unsupported_claims:
        question = _claim_to_followup(claim)
        fingerprint = _normalize_text(question)
        if not question or fingerprint in seen:
            continue
        seen.add(fingerprint)
        followups.append(question)
        if len(followups) >= MAX_GAP_QUESTIONS:
            break
    return followups


def _claim_to_followup(claim: str) -> str:
    text = _compact_claim(claim)
    lowered = text.lower()
    tokens = set(_tokenize(_normalize_text(text)))
    if not text:
        return ""
    if re.search(r"\d", text) or tokens & METRIC_HINTS:
        return f"Which result or metric in the document directly supports: {text}?"
    if tokens & METHOD_HINTS:
        return f"Where does the document explicitly describe: {text}?"
    return f"What passage in the document directly supports: {text}?"


def _compact_claim(claim: str, max_length: int = 140) -> str:
    compact = re.sub(r"\s+", " ", str(claim or "")).strip().rstrip(".")
    if len(compact) <= max_length:
        return compact
    truncated = compact[: max_length - 3].rsplit(" ", 1)[0].strip()
    return f"{truncated}..."
