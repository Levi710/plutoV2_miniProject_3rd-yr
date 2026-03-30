from pluto.models import (
    Claim,
    Evidence,
    ExtractOutput,
    ExtractedContent,
    Importance,
    ModeName,
    ChunkType,
    Synthesis,
)
from pluto.stages import merge as merge_stage
from pluto.stages.merge import run_merge
from pluto.tracer import Tracer


def test_merge_synthesizes_outline_when_model_returns_only_key_claims(monkeypatch):
    raw_merge = """
    {
      "answer_outline": [],
      "key_claims": [
        {
          "claim": "The paper introduces a multi-agent defense coordinator for prompt-injection mitigation.",
          "support": "supported",
          "evidence_doc_ids": ["multi_agent"],
          "evidence_chunk_ids": ["C1"]
        },
        {
          "claim": "The evaluation reports 0% ASR across defended scenarios.",
          "support": "supported",
          "evidence_doc_ids": ["multi_agent"],
          "evidence_chunk_ids": ["C2"]
        }
      ],
      "open_gaps": []
    }
    """

    monkeypatch.setattr(merge_stage, "dispatch", lambda *args, **kwargs: raw_merge)

    extraction = ExtractOutput(
        doc_id="multi_agent",
        chunk_id="C1",
        chunk_type=ChunkType.TEXT,
        mode_used=ModeName.MODE_REASONING,
        extracted=ExtractedContent(
            claims=[
                Claim(
                    claim_id="cl1",
                    text="The paper introduces a multi-agent defense coordinator for prompt-injection mitigation.",
                    importance=Importance.HIGH,
                    evidence=Evidence(doc_id="multi_agent", chunk_id="C1", where="overview", quote="multi-agent defense coordinator"),
                ),
                Claim(
                    claim_id="cl2",
                    text="The evaluation reports 0% ASR across defended scenarios.",
                    importance=Importance.HIGH,
                    evidence=Evidence(doc_id="multi_agent", chunk_id="C2", where="results", quote="0% ASR across defended scenarios"),
                ),
            ],
            chunk_summary="Coordinator overview and defended-scenario results.",
        ),
    )

    result = run_merge(
        "Summarize the main contributions of the multi_agent document.",
        [extraction],
        Tracer(),
    )

    assert result.synthesis.answer_outline
    assert result.synthesis.answer_outline[0].section == "Main Contributions"
    assert any(
        "multi-agent defense coordinator" in point
        for point in result.synthesis.answer_outline[0].points
    )
    assert any(
        "0% ASR" in point
        for section in result.synthesis.answer_outline
        for point in section.points
    )
