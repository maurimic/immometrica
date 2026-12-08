"""
Shared LLM utilities for ImmoMetrica:
- Robust JSON response parser across Gemini, OneProvider and OpenAI models
- Unified API key resolution honoring active provider settings and env fallbacks
"""

import json
import os
import re
from typing import Any, Dict, List, Optional

from app.database import get_system_setting


_MODEL_CHAINS: Dict[str, Dict[bool, Dict[str, List[str]]]] = {
    "text": {
        False: {
            "oneprovider": ["deepseek-v4-flash-vision-exp", "deepseek-v4.1-flash", "qwen3.8-flash", "claude-haiku-5-5", "gpt-6-luna"],
            "gemini": ["gemini-flash-lite-latest", "gemini-3.5-flash-lite", "gemini-flash-latest"],
            "openai": ["gpt-4o-mini"],
        },
        True: {
            "oneprovider": [
                "claude-sonnet-5-5",
                "deepseek-v4-flash-vision-exp",
                "deepseek-v4.1-flash",
                "qwen3.8-max",
                "gemini-3.8-flash",
                "gpt-6.1-terra",
                "gemini-4-hydrogen",
            ],
            "gemini": ["gemini-3.8-flash", "gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"],
            "openai": ["gpt-4o", "gpt-4o-mini"],
        },
    },
    "vision": {
        False: {
            "oneprovider": ["deepseek-v4-flash-vision-exp", "qwen3.8-flash", "deepseek-v4.1-flash", "claude-haiku-5-5", "gpt-6-luna"],
            "gemini": ["gemini-flash-latest", "gemini-flash-lite-latest", "gemini-3.5-flash-lite"],
        },
        True: {
            "oneprovider": [
                "claude-sonnet-5-5",
                "deepseek-v4-flash-vision-exp",
                "qwen3.8-max",
                "qwen3.8-flash",
                "gemini-3.8-flash",
                "gpt-6.1-terra",
                "gemini-4-hydrogen",
            ],
            "gemini": ["gemini-3.8-flash", "gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"],
        },
    },
}

_COMPLEX_LISTING_KEYWORDS = (
    "paket",
    "wohnungspaket",
    "mehrfamilienhaus",
    "mfh",
    "wgh",
    "wohn- und geschäftshaus",
    "wohn- und geschaeftshaus",
    "wohn-/geschäftshaus",
    "wohn- & geschäftshaus",
    "gewerbeeinheit",
    "wohneinheiten",
    "aufteiler",
    "erbbaurecht",
    "erbpacht",
    "nießbrauch",
    "niessbrauch",
    "wohnrecht",
    "sonderumlage",
    "zwangsversteigerung",
    "mieterliste",
    "ist-miete",
    "soll-miete",
    "per anno",
    "renditeobjekt",
    "zinshaus",
)


def get_model_chain(task: str, provider: str, deep: bool = False) -> List[str]:
    """Return ordered model fallback chain for task ('text'|'vision') and provider."""
    task_map = _MODEL_CHAINS.get(task, _MODEL_CHAINS["text"])
    tier_map = task_map.get(bool(deep), task_map[False])
    return list(tier_map.get(provider, []))


def is_complex_listing_text(title: str = "", description: str = "") -> bool:
    """Detect complex listings (MFH, Erbbaurecht, Paket-Deals, etc.) that benefit from deep text reasoning."""
    haystack = f"{title or ''} {description or ''}".lower()
    return any(kw in haystack for kw in _COMPLEX_LISTING_KEYWORDS)


_SEARCH_CARD_MARKERS = (
    "eckdaten des objekts:",
    "portal: immowelt (exposé-id:",
    "portal: immowelt (expose-id:",
    "portal: kleinanzeigen",
    "portal: immoscout",
)

_GENERIC_TITLE_PATTERNS = {
    "importiertes inserat",
    "inserat",
    "beschreibung",
    "expose",
    "exposé",
    "immowelt angebot",
    "kleinanzeigen inserat",
    "immoscout inserat",
    "wohnung zum kauf",
    "eigentumswohnung",
    "etagenwohnung",
    "maisonette zum kauf",
    "penthouse zum kauf",
    "haus zum kauf",
}


def is_search_card_summary(description: Optional[str]) -> bool:
    """Return True if description is missing, very short, truncated teaser, or a synthetic search-card stub."""
    text = (description or "").strip()
    if len(text) < 80:
        return True
    if len(text) < 220 and (text.endswith("...") or text.endswith("…")):
        return True
    low = text.lower()
    return any(marker in low for marker in _SEARCH_CARD_MARKERS)


def is_synthetic_or_truncated_title(title: Optional[str]) -> bool:
    """Return True if title is a placeholder, synthetic card fallback, or truncated teaser."""
    t = (title or "").strip()
    if not t or len(t) < 6:
        return True
    low = t.lower()
    if low in _GENERIC_TITLE_PATTERNS:
        return True
    if t.endswith("...") or t.endswith("…"):
        return True
    if re.match(r"^gepflegte\s+\d+(?:[.,]\d+)?-zimmer-", low):
        return True
    return False


def post_oneprovider_chat(
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int = 8192,
    timeout: float = 75.0,
    json_mode: bool = True,
):
    """Post to OneProvider chat completions, retrying without response_format if a model rejects HTTP 400."""
    import requests

    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    lower_m = model.lower()
    if json_mode and model not in ("gpt-6-luna",) and "claude" not in lower_m and "gemini" not in lower_m:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    resp = requests.post(
        "https://api.oneprovider.dev/v1/chat/completions",
        json=payload,
        headers=headers,
        timeout=timeout,
    )
    if resp.status_code == 400 and "response_format" in payload:
        payload.pop("response_format", None)
        resp = requests.post(
            "https://api.oneprovider.dev/v1/chat/completions",
            json=payload,
            headers=headers,
            timeout=timeout,
        )
    return resp


def _looks_masked_or_empty(val: Optional[str]) -> bool:
    if not val:
        return True
    s = val.strip()
    return not s or "..." in s or "***" in s or len(s) < 15


def resolve_primary_llm_key(explicit_api_key: Optional[str] = None) -> Optional[str]:
    """
    Resolves the active LLM API key (OneProvider or Google Gemini) from explicit
    override, SQLite system_settings, or environment variables.
    """
    if not _looks_masked_or_empty(explicit_api_key):
        return explicit_api_key.strip()  # type: ignore[union-attr]

    try:
        active_prov = get_system_setting("active_ai_provider")
        if active_prov == "gemini":
            key = (
                get_system_setting("google_gemini_api_key")
                or get_system_setting("gemini_api_key")
                or os.getenv("GEMINI_API_KEY")
            )
            if key and key.strip():
                return key.strip()
        elif active_prov == "oneprovider":
            key = (
                get_system_setting("oneprovider_api_key")
                or get_system_setting("gemini_api_key")
                or os.getenv("ONEPROVIDER_API_KEY")
                or os.getenv("GEMINI_API_KEY")
            )
            if key and key.strip():
                return key.strip()
        else:
            for s_key in ("gemini_api_key", "oneprovider_api_key", "google_gemini_api_key"):
                db_key = get_system_setting(s_key)
                if db_key and db_key.strip():
                    return db_key.strip()
    except Exception:
        pass

    for env_name in ("ONEPROVIDER_API_KEY", "GEMINI_API_KEY"):
        env_key = os.getenv(env_name)
        if env_key and env_key.strip():
            return env_key.strip()
    return None


def clean_and_parse_llm_json(raw_text: str) -> Dict[str, Any]:
    """
    Robuster JSON-Parser für LLM-Ausgaben (Google Gemini, OpenAI, OneProvider/Claude/Qwen).
    Bereinigt Markdown-Codeblöcke (```json ... ```), führende/nachfolgende Freitexte,
    trailing commas und Token-Truncations am Textende.
    """
    cleaned = raw_text.strip()
    if "```" in cleaned:
        m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
        if m:
            cleaned = m.group(1).strip()
        else:
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    try:
        return json.loads(cleaned)
    except Exception:
        pass

    cleaned_no_trailing = re.sub(r",\s*([\]}])", r"\1", cleaned)
    try:
        return json.loads(cleaned_no_trailing)
    except Exception:
        pass

    for base in (cleaned, cleaned_no_trailing):
        for suffix in ('"}', '"]}', '"}}', '"}]}', "}\n}", '"]}\n}', "}", '"]'):
            try:
                return json.loads(base + suffix)
            except Exception:
                pass

    m_outer = re.search(r"(\{[\s\S]*\})", cleaned)
    if m_outer:
        cand = m_outer.group(1).strip()
        try:
            return json.loads(cand)
        except Exception:
            cand_no_trailing = re.sub(r",\s*([\]}])", r"\1", cand)
            try:
                return json.loads(cand_no_trailing)
            except Exception:
                for suffix in ('"}', '"]}', '"}}', "}\n}"):
                    try:
                        return json.loads(cand_no_trailing + suffix)
                    except Exception:
                        pass

    raise ValueError("Kein valides JSON in LLM-Antwort gefunden")


_MODEL_PRICING_USD_PER_1M: Dict[str, tuple] = {
    "deepseek-v4-flash-vision-exp": (0.30, 1.20),
    "deepseek-v4.1-flash": (0.30, 1.20),
    "deepseek-v4-flash": (0.30, 1.20),
    "qwen3.8-flash": (0.20, 0.80),
    "qwen3.8-max": (1.20, 4.80),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "gpt-6-luna": (0.25, 1.00),
    "gpt-6.1-terra": (2.00, 10.00),
    "gemini-3.8-flash": (0.15, 0.60),
    "gemini-4-hydrogen": (0.30, 1.20),
    "gemini-flash-lite-latest": (0.10, 0.40),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-flash-latest": (0.15, 0.60),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
}
_USD_TO_EUR_RATE = 0.92


def estimate_llm_cost(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    usd_to_eur: float = _USD_TO_EUR_RATE,
) -> Dict[str, Any]:
    """Estimate request cost in USD, EUR, and Euro-Cent from model token usage."""
    m_key = str(model or "").strip().lower()
    in_rate, out_rate = _MODEL_PRICING_USD_PER_1M.get(m_key, (0.30, 1.20))
    if m_key not in _MODEL_PRICING_USD_PER_1M:
        for known_name, rates in _MODEL_PRICING_USD_PER_1M.items():
            if known_name in m_key or m_key in known_name:
                in_rate, out_rate = rates
                break

    p_tok = max(0, int(prompt_tokens or 0))
    c_tok = max(0, int(completion_tokens or 0))
    usd_cost = (p_tok * in_rate + c_tok * out_rate) / 1_000_000.0
    eur_cost = usd_cost * float(usd_to_eur or _USD_TO_EUR_RATE)
    cents = eur_cost * 100.0

    if p_tok == 0 and c_tok == 0:
        formatted_cents = "0,00 ct"
    elif cents < 0.01:
        formatted_cents = "< 0,01 ct"
    else:
        formatted_cents = f"~{cents:.2f}".replace(".", ",") + " ct"

    return {
        "usd": round(usd_cost, 6),
        "eur": round(eur_cost, 6),
        "cents": round(cents, 4),
        "formatted_cents": formatted_cents,
        "input_usd_per_1m": in_rate,
        "output_usd_per_1m": out_rate,
        "is_estimated": True,
    }
