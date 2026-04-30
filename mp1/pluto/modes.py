"""
pluto/modes.py — Real mode switching engine.

Groq primary:
  - MODE_QUICK:     llama-3.1-8b-instant   (fast, lightweight)
  - MODE_REASONING: llama-3.3-70b-versatile (deep, accurate)
  - MODE_VISION:    llama-3.1-8b-instant   (text/doc understanding)

Mistral fallback (if Groq fails or no key):
  - All modes: mistral-small-latest

Real switching = True because MODE_QUICK uses 8b and MODE_REASONING uses 70b.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class ModeConfig:
    """Concrete model configuration for a single processing mode."""

    mode_name: str
    model_id: str
    temperature: float
    max_tokens: int
    compute_profile: str
    provider: str  # "groq" | "mistral"

    def to_log_dict(self) -> dict:
        return {
            "mode_name": self.mode_name,
            "model_id": self.model_id,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "compute_profile": self.compute_profile,
            "provider": self.provider,
        }


def _build_registry() -> dict[str, ModeConfig]:
    """
    NVIDIA NIM model stack — Pluto v2.

    Roles:
      MODE_QUICK     → Nemotron Nano 8B  (high-volume: extraction workers, critic, judge)
      MODE_REASONING → Nemotron Super 49B (synthesis, strategist audit, debate responder)
      MODE_VISION    → Nemotron Nano VL   (doc parsing: tables, figures, scanned PDFs)
      MODE_ULTRA     → Nemotron Ultra 253B (escalation only: confidence < 0.6)

    Embedding + reranking are handled separately in embedder.py and dispatcher.py
    (they use /v1/embeddings and scoring endpoints, not chat completions).

    Fallback: if NVIDIA_API_KEY absent, fall back to Groq (same model sizes).
    """
    # Check for any NVIDIA key
    nvidia_keys = [
        "NVIDIA_API_KEY", "NVIDIA_API_KEY_NANO", "NVIDIA_API_KEY_SUPER",
        "NVIDIA_API_KEY_VL", "NVIDIA_API_KEY_EMBED", "NVIDIA_API_KEY_RERANK",
        "NVIDIA_API_KEY_ULTRA"
    ]
    nvidia_ready = any(os.getenv(k) for k in nvidia_keys)
    groq_key = os.getenv("GROQ_API_KEY", "").strip()

    if nvidia_ready:
        return {
            "MODE_QUICK": ModeConfig(
                mode_name="MODE_QUICK",
                model_id="meta/llama-3.2-3b-instruct",
                temperature=0.1,
                max_tokens=1024,
                compute_profile="low-latency",
                provider="nvidia",
            ),
            "MODE_REASONING": ModeConfig(
                mode_name="MODE_REASONING",
                model_id="nvidia/llama-3.3-nemotron-super-49b-v1",
                temperature=0.3,
                max_tokens=4096,
                compute_profile="high-reasoning",
                provider="nvidia",
            ),
            "MODE_VISION": ModeConfig(
                mode_name="MODE_VISION",
                model_id="nvidia/llama-3.1-nemotron-nano-vl-8b-v1",
                temperature=0.1,
                max_tokens=4096,
                compute_profile="vision-capable",
                provider="nvidia",
            ),
            "MODE_ULTRA": ModeConfig(
                mode_name="MODE_ULTRA",
                model_id="nvidia/llama-3.1-nemotron-ultra-253b-v1",
                temperature=0.2,
                max_tokens=4096,
                compute_profile="deep-reasoning",
                provider="nvidia",
            ),
            # Keep MODE_GEMINI name for backward compat — maps to Super
            "MODE_GEMINI": ModeConfig(
                mode_name="MODE_GEMINI",
                model_id="nvidia/llama-3.3-nemotron-super-49b-v1",
                temperature=0.0,
                max_tokens=4096,
                compute_profile="high-throughput",
                provider="nvidia",
            ),
        }
    elif groq_key:
        # Groq fallback — same size tiers
        return {
            "MODE_QUICK": ModeConfig(
                mode_name="MODE_QUICK",
                model_id="llama-3.1-8b-instant",
                temperature=0.1,
                max_tokens=1024,
                compute_profile="low-latency",
                provider="groq",
            ),
            "MODE_REASONING": ModeConfig(
                mode_name="MODE_REASONING",
                model_id="llama-3.3-70b-versatile",
                temperature=0.3,
                max_tokens=4096,
                compute_profile="high-reasoning",
                provider="groq",
            ),
            "MODE_VISION": ModeConfig(
                mode_name="MODE_VISION",
                model_id="llama-3.1-8b-instant",
                temperature=0.1,
                max_tokens=4096,
                compute_profile="vision-capable",
                provider="groq",
            ),
            "MODE_ULTRA": ModeConfig(
                mode_name="MODE_ULTRA",
                model_id="llama-3.3-70b-versatile",
                temperature=0.2,
                max_tokens=4096,
                compute_profile="deep-reasoning",
                provider="groq",
            ),
            "MODE_GEMINI": ModeConfig(
                mode_name="MODE_GEMINI",
                model_id="llama-3.3-70b-versatile",
                temperature=0.0,
                max_tokens=4096,
                compute_profile="high-throughput",
                provider="groq",
            ),
        }
    else:
        raise EnvironmentError("Neither NVIDIA_API_KEY nor GROQ_API_KEY is set.")


_MODE_REGISTRY: dict[str, ModeConfig] | None = None


def _get_registry() -> dict[str, ModeConfig]:
    """Return the mode registry, building it lazily on first call."""
    global _MODE_REGISTRY
    if _MODE_REGISTRY is None:
        _MODE_REGISTRY = _build_registry()
    return _MODE_REGISTRY


def is_real_switching() -> bool:
    """True if MODE_QUICK and MODE_REASONING use DIFFERENT model_ids."""
    registry = _get_registry()
    quick = registry["MODE_QUICK"].model_id
    reasoning = registry["MODE_REASONING"].model_id
    return quick != reasoning


def get_mode(mode_name: str) -> ModeConfig:
    """Look up a mode config by name."""
    registry = _get_registry()
    if mode_name not in registry:
        raise ValueError(f"Unknown mode: {mode_name}. Valid: {list(registry)}")
    return registry[mode_name]
