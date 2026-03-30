"""
pluto/dispatcher.py — Provider dispatch + NVIDIA helper utilities.

Routes prompt calls across NVIDIA, Groq, and Mistral, and exposes the
retrieval reranker used by corpus search.
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

import requests
from dotenv import load_dotenv

from pluto.modes import ModeConfig, get_mode
from pluto.tracer import Tracer

load_dotenv()

NVIDIA_CHAT_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_RERANK_URLS = (
    "https://ai.api.nvidia.com/v1/retrieval/nvidia/llama-nemotron-rerank-1b-v2/reranking",
    "https://ai.api.nvidia.com/v1/retrieval/nvidia/reranking",
    "https://integrate.api.nvidia.com/v1/ranking",
)

# Groq has strict RPM limits; semaphore prevents parallel-call overflow.
_groq_semaphore = threading.BoundedSemaphore(2)
_groq_client: Any = None


def _get_groq_client():
    global _groq_client
    if _groq_client is None:
        from groq import Groq

        _groq_client = Groq(api_key=os.getenv("GROQ_API_KEY", ""))
    return _groq_client


def _select_nvidia_env_var(model_id: str) -> str:
    """Pick the most specific NVIDIA API key env var for a model id."""
    exact_map = {
        "meta/llama-3.2-3b-instruct": "NVIDIA_API_KEY_NANO",
        "meta/llama-3.1-8b-instruct": "NVIDIA_API_KEY_NANO",
    }
    if model_id in exact_map:
        return exact_map[model_id]

    key_map = {
        "vl": "NVIDIA_API_KEY_VL",
        "nano": "NVIDIA_API_KEY_NANO",
        "super": "NVIDIA_API_KEY_SUPER",
        "ultra": "NVIDIA_API_KEY_ULTRA",
    }
    lowered = model_id.lower()
    for marker, env_var in key_map.items():
        if marker in lowered:
            return env_var
    return "NVIDIA_API_KEY"


def _resolve_nvidia_api_key(model_id: str) -> tuple[str, str]:
    """Resolve model-specific NVIDIA credentials with a global fallback."""
    env_var = _select_nvidia_env_var(model_id)
    api_key = os.getenv(env_var) or os.getenv("NVIDIA_API_KEY", "")
    return env_var, api_key


def dispatch(
    mode_name: str,
    prompt: str,
    tracer: Tracer | None = None,
    images: list[bytes] | None = None,
) -> str:
    """Route prompt to the configured provider for the selected mode."""
    cfg = get_mode(mode_name)

    if tracer:
        tracer.log(
            "dispatch",
            {
                "mode": cfg.mode_name,
                "model_id": cfg.model_id,
                "provider": cfg.provider,
                "prompt_length": len(prompt),
            },
        )

    print(f"  [DISPATCH] {cfg.provider} / {cfg.model_id} ({len(prompt)} chars)")
    t0 = time.perf_counter()

    try:
        if cfg.provider == "nvidia":
            text = _call_nvidia(cfg, prompt)
        elif cfg.provider == "groq":
            text = _call_groq(cfg, prompt)
        elif cfg.provider == "mistral":
            text = _call_mistral(cfg, prompt)
        else:
            raise ValueError(f"Unknown provider: {cfg.provider}")

    except Exception as e:
        print(f"  [WARNING] {cfg.provider} failed: {e}")

        if cfg.provider == "groq":
            print("  [FALLBACK] Trying Mistral...")
            fb = ModeConfig(
                mode_name=cfg.mode_name,
                model_id="mistral-small-latest",
                temperature=cfg.temperature,
                max_tokens=cfg.max_tokens,
                compute_profile="fallback",
                provider="mistral",
            )
            text = _call_mistral(fb, prompt)
        else:
            groq_key = os.getenv("GROQ_API_KEY", "")
            if groq_key:
                print("  [FALLBACK] Trying Groq...")
                fb = ModeConfig(
                    mode_name=cfg.mode_name,
                    model_id="llama-3.1-8b-instant",
                    temperature=cfg.temperature,
                    max_tokens=cfg.max_tokens,
                    compute_profile="fallback",
                    provider="groq",
                )
                text = _call_groq(fb, prompt)
            else:
                raise

    elapsed = time.perf_counter() - t0
    if tracer:
        tracer.log(
            "dispatch_complete",
            {
                "mode": cfg.mode_name,
                "elapsed_s": float(f"{elapsed:.3f}"),
                "response_length": len(text),
            },
        )
    return text


def _call_groq(cfg: ModeConfig, prompt: str) -> str:
    """Call Groq with smart retry and rate-limit backoff."""
    groq_max_retries = 8

    with _groq_semaphore:
        client = _get_groq_client()

        for attempt in range(groq_max_retries + 1):
            try:
                resp = client.chat.completions.create(
                    model=cfg.model_id,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=cfg.temperature,
                    max_tokens=cfg.max_tokens,
                )
                return resp.choices[0].message.content or ""

            except Exception as e:
                err = str(e).lower()
                is_rate = "429" in err or "rate limit" in err or "quota" in err
                if is_rate and attempt < groq_max_retries:
                    match = re.search(r"try again in ([\d\.]+)s", err)
                    delay = float(match.group(1)) + 0.5 if match else min(60.0, 5.0 * (1.5**attempt))
                    print(f"  [RETRY] Groq rate-limit — waiting {delay:.1f}s (attempt {attempt + 1})")
                    time.sleep(delay)
                else:
                    raise


def _call_mistral(cfg: ModeConfig, prompt: str) -> str:
    """Call Mistral AI REST API with retry on rate-limit."""
    api_key = os.getenv("MISTRAL_API_KEY", "")
    if not api_key:
        raise ValueError("MISTRAL_API_KEY not set")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": cfg.model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
    }

    for attempt in range(6):
        try:
            response = requests.post(
                "https://api.mistral.ai/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=60,
            )
            if response.status_code == 200:
                return response.json()["choices"][0]["message"]["content"]
            if response.status_code == 429:
                delay = 10 * (attempt + 1)
                print(f"  [RETRY] Mistral rate-limit — waiting {delay}s (attempt {attempt + 1})")
                time.sleep(delay)
            else:
                raise Exception(f"Mistral {response.status_code}: {response.text[:200]}")
        except Exception:
            if attempt == 5:
                raise
            time.sleep(5)

    return ""


def _call_nvidia(cfg: ModeConfig, prompt: str) -> str:
    """Call NVIDIA hosted NIM chat completions."""
    env_var, api_key = _resolve_nvidia_api_key(cfg.model_id)
    if not api_key:
        raise ValueError(f"{env_var} or NVIDIA_API_KEY not set")

    prefix = str(prompt)[:120]
    use_reasoning = any(
        kw in prefix
        for kw in ["CRITIC:", "JUDGE:", "You are an evidence verification", "challenge each"]
    )

    payload = {
        "model": cfg.model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
    }
    if "nano" in cfg.model_id and use_reasoning:
        payload["nvidia"] = {"reasoning": True}

    for attempt in range(6):
        try:
            response = requests.post(
                NVIDIA_CHAT_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=(20, 120),
            )
            if response.status_code == 200:
                data = response.json()
                return data["choices"][0]["message"]["content"]
            raise Exception(f"NVIDIA {response.status_code}: {response.text[:300]}")
        except Exception as e:
            err = str(e).lower()

            if ("401" in err or "api key" in err) and env_var != "NVIDIA_API_KEY":
                print(f"  [WARNING] model-specific key {env_var} failed (401), falling back to global key...")
                global_key = os.getenv("NVIDIA_API_KEY", "")
                if global_key:
                    api_key = global_key
                    env_var = "NVIDIA_API_KEY"
                    continue

            is_rate = "429" in err or "rate limit" in err
            is_transient = any(
                token in err
                for token in [
                    "timed out",
                    "read timeout",
                    "connection reset",
                    "temporarily unavailable",
                    "502",
                    "503",
                    "504",
                ]
            )
            if (is_rate or is_transient) and attempt < 5:
                delay = min(60.0, 5.0 * (1.5**attempt))
                reason = "rate-limit" if is_rate else "transient error"
                print(f"  [RETRY] NVIDIA {reason} — waiting {delay:.1f}s (attempt {attempt + 1})")
                time.sleep(delay)
            else:
                raise
    return ""


def rerank(query: str, passages: list[str]) -> list[float]:
    """
    Score each passage for relevance to the query using the NVIDIA reranker.

    Returns scores in the same order as the input passages and falls back to
    uniform scores if the reranker is unavailable.
    """
    api_key = os.getenv("NVIDIA_API_KEY_RERANK") or os.getenv("NVIDIA_API_KEY", "")
    if not api_key or not passages:
        return [1.0] * len(passages)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "nvidia/llama-nemotron-rerank-1b-v2",
        "query": {"text": query},
        "passages": [{"text": p[:2000]} for p in passages],
    }

    try:
        override_url = os.getenv("NVIDIA_RERANK_URL", "").strip()
        urls = (override_url,) if override_url else NVIDIA_RERANK_URLS

        for url in urls:
            response = requests.post(url, headers=headers, json=payload, timeout=30)
            if response.status_code == 404:
                continue
            if response.status_code == 200:
                data = response.json()
                rankings = data.get("rankings", [])
                scores = [0.0] * len(passages)
                for item in rankings:
                    idx = item.get("index", 0)
                    score = item.get("logit", 0.0)
                    if 0 <= idx < len(scores):
                        scores[idx] = score
                return scores
            print(f"  [RERANK] NVIDIA rerank failed {response.status_code} via {url} — trying fallback")
        return [1.0] * len(passages)
    except Exception as e:
        print(f"  [RERANK] Exception: {e} — falling back to uniform")
        return [1.0] * len(passages)
