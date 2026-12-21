"""Standalone OpenRouter smoke test (not imported by the app).

Usage (PowerShell):
    $env:OPENROUTER_API_KEY = "sk-or-v1-..."   # OpenRouter key, never hardcode it
    python openrouter.py "What is the meaning of life?"

Optional env vars:
    OPENROUTER_MODEL        default "qwen/qwen3-coder-next"
    OPENROUTER_TIMEOUT      seconds, default 60
    OPENROUTER_MAX_TOKENS   default 1024
    OPENROUTER_SITE_URL / OPENROUTER_SITE_NAME  optional ranking headers
"""

import os
import sys

import requests

API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "qwen/qwen3-coder-next"
DEFAULT_QUESTION = "What is the meaning of life?"


def chat(question: str) -> tuple[str, dict]:
    """Send one chat completion; return (assistant_text, usage_dict)."""
    api_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError(
            "OPENROUTER_API_KEY is not set. Get a key at https://openrouter.ai/settings/keys "      
            "and set it in your environment (see module docstring)."
        )
    if not api_key.startswith("sk-or-"):
        raise RuntimeError(
            "OPENROUTER_API_KEY does not look like an OpenRouter key (expected prefix 'sk-or-'). "
            "An NVIDIA 'nvapi-' key will not work against openrouter.ai."
        )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    # Optional ranking headers: only sent when actually configured.
    if site_url := (os.getenv("OPENROUTER_SITE_URL") or "").strip():
        headers["HTTP-Referer"] = site_url
    if site_name := (os.getenv("OPENROUTER_SITE_NAME") or "").strip():
        headers["X-Title"] = site_name

    try:
        timeout = float(os.getenv("OPENROUTER_TIMEOUT", "60"))
        max_tokens = int(os.getenv("OPENROUTER_MAX_TOKENS", "1024"))
    except ValueError as exc:
        raise RuntimeError(f"Invalid OPENROUTER_TIMEOUT/OPENROUTER_MAX_TOKENS value: {exc}") from exc
    payload = {
        "model": (os.getenv("OPENROUTER_MODEL") or DEFAULT_MODEL).strip(),
        "messages": [{"role": "user", "content": question}],
        "max_tokens": max_tokens,
    }

    try:
        response = requests.post(API_URL, headers=headers, json=payload, timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(f"Request to OpenRouter failed (timeout={timeout:g}s): {exc}") from exc

    if response.status_code == 401:
        raise RuntimeError("401 Unauthorized: the API key was rejected. Check OPENROUTER_API_KEY.")
    if response.status_code == 404:
        raise RuntimeError(
            f"404 Not Found: model '{payload['model']}' not found. Check OPENROUTER_MODEL. "
            f"Response: {response.text[:500]}"
        )
    if response.status_code == 429:
        raise RuntimeError("429 Rate Limited: wait a moment and retry (or check your OpenRouter credits).")
    if not response.ok:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:500]}")

    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError(f"Non-JSON response from OpenRouter: {response.text[:500]}") from exc

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"Empty response from OpenRouter: {str(data)[:500]}")
    choice = choices[0]
    text = ((choice.get("message") or {}).get("content") or "").strip()
    if not text:
        reason = choice.get("finish_reason") or "unknown"
        raise RuntimeError(f"Model returned no content (finish_reason={reason}).")
    return text, data.get("usage") or {}


def main(argv: list[str]) -> int:
    question = " ".join(argv[1:]).strip() or DEFAULT_QUESTION
    try:
        text, usage = chat(question)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(text)
    if usage:
        print(f"\n[usage: {usage}]", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
