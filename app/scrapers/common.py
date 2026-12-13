"""
Shared parsing and classification helpers for ImmoMetrica web scrapers (KIP, ohne-makler.net, etc.).
"""

import re
from typing import Dict, Optional, Tuple

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
}


def parse_german_float(raw: str) -> float:
    """Parses German formatted numbers like '475.000,00 €' or '67,00 m²' into float."""
    if not raw:
        return 0.0
    txt = str(raw).replace("\xa0", " ").strip()
    m = re.search(r"(\d[\d\.]*(?:,\d+)?)", txt)
    if not m:
        return 0.0
    num = m.group(1)
    if "," in num:
        norm = num.replace(".", "").replace(",", ".")
    elif re.match(r"^\d{1,3}(?:\.\d{3})+$", num):
        norm = num.replace(".", "")
    else:
        norm = num
    try:
        return float(norm)
    except ValueError:
        return 0.0


def parse_commission_percent(raw: str, default: float = 3.57) -> float:
    """Parses buyer commission strings ('nein', '0%', 'provisionsfrei', '3,57 % inkl. MwSt.')."""
    txt = str(raw or "").strip().lower()
    if not txt:
        return default
    if any(k in txt for k in ("nein", "keine", "provisionsfrei", "ohne provision", "ohne makler", "0%", "0,00%", "0,0%", "0 %")):
        return 0.0
    m = re.search(r"(\d+(?:[,\.]\d+)?)\s*%", txt)
    if m:
        try:
            val = float(m.group(1).replace(",", "."))
            if 0.0 <= val <= 15.0:
                return round(val, 2)
        except ValueError:
            pass
    return default


def classify_property_type(title: str = "", type_hint: str = "", url: str = "", desc: str = "") -> Tuple[str, str]:
    """Maps raw listing titles and labels to canonical (property_type, building_type)."""
    primary = f"{title} {type_hint} {url}".lower()
    combined = f"{primary} {desc[:500]}".lower()

    for haystack in (primary, combined):
        if any(k in haystack for k in ("mehrfamilien", "zinshaus", "renditehaus", "mfh", "wohn- und geschäftshaus", "wohn-/geschäftshaus", "3-familienhaus", "dreifamilienhaus", "vierfamilienhaus", "anlageobjekt")):
            return ("Mehrfamilienhaus", "Mehrfamilienhaus")
        if "zweifamilienhaus" in haystack or "2-familienhaus" in haystack:
            return ("Zweifamilienhaus", "Haus")
        if any(k in haystack for k in ("doppelhaushälfte", "doppelhaus", "dhh")):
            return ("Doppelhaushälfte", "Doppelhaushälfte")
        if any(k in haystack for k in ("reihenhaus", "reihenmittelhaus", "reiheneckhaus")):
            return ("Reihenhaus", "Reihenhaus")
        if any(k in haystack for k in ("einfamilienhaus", "efh", "bungalow", "stadthaus", "villa", "hofreite")):
            return ("Einfamilienhaus", "Haus")
        if "maisonette" in haystack:
            return ("Maisonette", "Maisonette")
        if "penthouse" in haystack:
            return ("Penthouse", "Penthouse")
        if any(k in haystack for k in ("baugrundstück", "bauplatz", "bauland", "grundstück", "grundstueck")) and not any(
            w in haystack for w in ("wohnung", "etw", "haus", "maisonette", "penthouse", "zimmer")
        ):
            return ("Grundstück", "Grundstück")
        if any(k in haystack for k in ("wohnung", "etw", "etagenwohnung", "erdgeschosswohnung", "dachgeschosswohnung", "souterrain", "apartment")):
            return ("Eigentumswohnung", "Etagenwohnung")
        if "haus" in haystack or "haeuser" in haystack:
            return ("Einfamilienhaus", "Haus")

    return ("Eigentumswohnung", "Etagenwohnung")


def extract_rent_info_from_text(text: str, details: Optional[Dict[str, str]] = None) -> Tuple[float, int]:
    """
    Extracts actual monthly cold rent (EUR/month) and is_rented flag (0/1)
    from structured details and exposé prose without confusing sqm rates, garage fees, or purchase price.
    """
    details_str = " ".join(f"{k}: {v}" for k, v in (details or {}).items())
    full = f"{details_str}\n{text or ''}"
    low = full.lower()

    is_rented = 0
    if any(k in low for k in ("aktuelle nutzung: vermietet", "aktuell vermietet", "voll vermietet", "ist vermietet", "sind vermietet", "vermietet seit", "vermietete einheiten")):
        is_rented = 1
    elif re.search(r"\bvermietet\b", low) and not re.search(r"\b(?:nicht|un|neu|künftig|potenziell|ziel)\s*vermietet\b|\bvermietbar\b|\bleerstand\b|\bbezugsfrei\b", low):
        is_rented = 1

    # Explicit annual cold rent patterns
    annual_pats = [
        r"(?:jahres(?:netto)?kaltmiete|mieteinnahmen\s*(?:p\.?\s*a\.?|jährlich|im\s*jahr)|jährliche\s*kaltmiete)[^\d\n\r]{0,25}(\d[\d\.]*(?:,\d{1,2})?)\s*€",
    ]
    for pat in annual_pats:
        m = re.search(pat, full, re.IGNORECASE)
        if m:
            val = parse_german_float(m.group(1))
            if 1200.0 <= val <= 500000.0:
                return (round(val / 12.0, 2), 1)

    # Explicit monthly cold rent patterns (skip /m² values)
    monthly_pats = [
        r"(?:monatliche\s*(?:netto)?kaltmiete|kaltmiete\s*(?:mtl\.?|monatlich|beträgt(?:\s*insgesamt)?|aktuell|derzeit)|aktuelle\s*(?:netto)?kaltmiete|ist-?miete\s*(?:mtl\.?)?)[^\d\n\r]{0,25}(\d[\d\.]*(?:,\d{1,2})?)\s*€(?!\s*/?\s*(?:qm|m²|m2)\b|\s*(?:pro|je)\s*(?:qm|m²|m2)\b)",
        r"(?:kaltmiete|mieteinnahmen)[^\d\n\r]{0,20}(\d[\d\.]*(?:,\d{1,2})?)\s*€\s*(?:/?\s*(?:monat|mon\.|mtl))",
        r"(\d[\d\.]*(?:,\d{1,2})?)\s*€\s*(?:netto)?kaltmiete\b(?!\s*/?\s*(?:qm|m²|m2)\b)",
    ]
    for pat in monthly_pats:
        m = re.search(pat, full, re.IGNORECASE)
        if m:
            val = parse_german_float(m.group(1))
            if 150.0 <= val <= 50000.0:
                return (round(val, 2), 1)

    return (0.0, is_rented)


def is_valid_german_coord(lat: Optional[float], lng: Optional[float]) -> bool:
    if lat is None or lng is None:
        return False
    return 47.2 <= float(lat) <= 55.2 and 5.5 <= float(lng) <= 15.6
