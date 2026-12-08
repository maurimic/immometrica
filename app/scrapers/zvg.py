"""
ZVG-Portal (Justizportal Zwangsversteigerungstermine) Scraper Engine for ImmoMetrica.
Crawls official foreclosure notices across all 16 German federal states from zvg-portal.de,
extracting Verkehrs­wert, auction date, Amtsgericht, Aktenzeichen, address, living space,
year built, and Gutachten PDF links.
"""

import re
import copy
import time
import zlib
import urllib.parse
import logging
import threading
import requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger("immometrica.scraper.zvg")

ZVG_BASE_URL = "https://www.zvg-portal.de/"
ZVG_PLACEHOLDER_IMG = "https://images.unsplash.com/photo-1560448204-e02f11c3d0e2?w=800"

STATE_TO_LAND_ABK = {
    "Baden-Württemberg": "bw",
    "Bayern": "by",
    "Berlin": "be",
    "Brandenburg": "br",
    "Bremen": "hb",
    "Hamburg": "hh",
    "Hessen": "he",
    "Mecklenburg-Vorpommern": "mv",
    "Niedersachsen": "ni",
    "Nordrhein-Westfalen": "nw",
    "Rheinland-Pfalz": "rp",
    "Saarland": "sl",
    "Sachsen": "sn",
    "Sachsen-Anhalt": "st",
    "Schleswig-Holstein": "sh",
    "Thüringen": "th",
}
LAND_ABK_TO_STATE = {v: k for k, v in STATE_TO_LAND_ABK.items()}

ZVG_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
}

_ZVG_LOCK = threading.Lock()
_ZVG_EXPOSE_CACHE: Dict[str, tuple] = {}
_ZVG_SEARCH_CACHE: Dict[str, tuple] = {}
_ZVG_EXPOSE_TTL_SEC = 600.0
_ZVG_SEARCH_TTL_SEC = 180.0
_ZVG_CACHE_MAX = 200


def reset_zvg_state() -> None:
    """Clears in-memory ZVG expose and search caches."""
    with _ZVG_LOCK:
        _ZVG_EXPOSE_CACHE.clear()
        _ZVG_SEARCH_CACHE.clear()


def _normalize_zvg_url(raw_href: str) -> str:
    """Normalizes a relative or absolute ZVG detail link into a canonical https URL."""
    href = str(raw_href or "").strip()
    if not href:
        return ""
    if href.startswith("?"):
        href = "index.php" + href
    full = urllib.parse.urljoin(ZVG_BASE_URL, href)
    parsed = urllib.parse.urlsplit(full)
    qs = dict(urllib.parse.parse_qsl(parsed.query))
    if "zvg_id" in qs and "land_abk" in qs:
        canonical_q = urllib.parse.urlencode([
            ("button", "showZvg"),
            ("zvg_id", qs["zvg_id"]),
            ("land_abk", qs["land_abk"]),
        ])
        return urllib.parse.urlunsplit(("https", "www.zvg-portal.de", "/index.php", canonical_q, ""))
    return urllib.parse.urlunsplit((parsed.scheme or "https", parsed.netloc or "www.zvg-portal.de", parsed.path, parsed.query, ""))


def _parse_german_float(raw: str) -> float:
    """Parses German formatted numbers such as '152.000,00' or '113,1' into float."""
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


def _classify_zvg_property_type(obj_label: str, desc: str = "") -> Tuple[str, str, bool]:
    """Maps official ZVG object labels (primary) and descriptions (fallback) to canonical property types."""
    label_low = (obj_label or "").lower()
    desc_low = (desc or "").lower()
    combined = f"{label_low} {desc_low}"

    non_real_estate_kw = (
        "schiff", "binnenschiff", "seekabel", "luftfahrzeug", "aufgebotsverfahren",
    )
    if any(k in combined for k in non_real_estate_kw):
        return ("Sonstiges", "Sonstiges", False)

    # 1. Check authoritative ZVG Objekt/Lage label first (avoids ETW inside an MFH building matching 'mehrfamilienhaus')
    for hay in (label_low, desc_low):
        if not hay:
            continue
        if any(k in hay for k in ("mehrfamilienhaus", "zinshaus", "renditehaus", "wohn- und geschäftshaus", "wohn-/geschäftshaus", "wohn- & geschäftshaus")):
            return ("Mehrfamilienhaus", "Mehrfamilienhaus", True)
        if any(k in hay for k in ("eigentumswohnung", "wohnungseigentum", "etw", "zimmerwohnung", "zimmer-wohnung", "wohnung")):
            if "penthouse" in combined:
                return ("Penthouse", "Penthouse", True)
            if "maisonette" in combined:
                return ("Maisonette", "Maisonette", True)
            return ("Eigentumswohnung", "Etagenwohnung", True)
        if any(k in hay for k in ("doppelhaushälfte", "doppelhaus", "reihenhaus", "einfamilienhaus", "zweifamilienhaus", "bungalow", "stadthaus", "wohnhaus", "ferienhaus")):
            return ("Einfamilienhaus", "Haus", True)
        if any(k in hay for k in ("gewerbeeinheit", "büro- und geschäftshaus", "bürohaus", "laden", "büro", "gewerblich genutztes")):
            return ("Gewerbe", "Gewerbe", True)
        if any(k in hay for k in ("baugrundstück", "unbebautes grundstück", "grundstück", "land- und forstwirtschaftlich")):
            # If description explicitly names a residential building on the plot, refine type cleanly
            if hay == label_low and desc_low:
                if any(k in desc_low for k in ("mehrfamilienhaus", "wohn- und geschäftshaus")):
                    return ("Mehrfamilienhaus", "Mehrfamilienhaus", True)
                if any(k in desc_low for k in ("einfamilienhaus", "einfamilienwohnhaus", "doppelhaushälfte", "reihenhaus", "zweifamilienhaus")):
                    return ("Einfamilienhaus", "Haus", True)
                if any(k in desc_low for k in ("büro- und geschäftshaus", "gewerbe")):
                    return ("Gewerbe", "Gewerbe", True)
            return ("Grundstück", "Grundstück", True)

    if any(k in label_low for k in ("garage", "kfz-stellplatz", "tiefgarage", "sonstiges teileigentum")):
        return ("Garage/Stellplatz", "Garage", False)

    return ("Einfamilienhaus" if "haus" in combined else "Eigentumswohnung", "Bestandsobjekt", True)


def _extract_address_parts(obj_lage: str, fallback_city: str = "", fallback_plz: str = "") -> Dict[str, str]:
    """Splits 'Objekt/Lage' strings like 'Garage, ETW: Sachsenring 102, 45279 Essen' into components."""
    raw = re.sub(r"\s+", " ", (obj_lage or "").replace("\xa0", " ")).strip()
    obj_label = raw
    addr_part = raw
    if ":" in raw:
        parts = raw.split(":", 1)
        obj_label = parts[0].strip()
        addr_part = parts[1].strip()

    plz = fallback_plz
    city = fallback_city
    district = ""
    street = ""

    plz_m = re.search(r"\b(\d{5})\s+([^,\(\n]+?)(?:,\s*([^,\n]+))?$", addr_part)
    if plz_m:
        plz = plz_m.group(1).strip()
        city = re.sub(r"\s+", " ", plz_m.group(2)).strip(" ,")
        if plz_m.group(3):
            district = plz_m.group(3).strip()
        street = addr_part[:plz_m.start()].strip(" ,")
    else:
        any_plz = re.search(r"\b(\d{5})\b", addr_part)
        if any_plz:
            plz = any_plz.group(1)

    return {
        "obj_label": obj_label,
        "address": addr_part or raw,
        "street": street,
        "postal_code": plz,
        "city": city,
        "district": district,
    }


def _extract_metrics_from_text(obj_label: str, desc: str, prop_type: str) -> Dict[str, Any]:
    """Extracts living_space, land_area, rooms, year_built, and is_rented from ZVG description text."""
    text = f"{obj_label or ''} {desc or ''}"
    text_low = text.lower()

    living_space = 0.0
    land_area = 0.0

    # Explicit living-space prefixes first (common in ZVG Gutachten: "WF: ca. 113,1 m²", "Wohnfläche ca. 85 m²")
    wf_match = re.search(
        r"(?:wohn-?\s*und\s*nutzfläche|wohnfläche|wohnfl\.?|wf)\s*[:=]?\s*(?:ca\.?\s*)?([\d\.]+(?:,\d+)?)\s*(?:m²|qm)\b",
        text,
        re.IGNORECASE,
    )
    if wf_match:
        cand = _parse_german_float(wf_match.group(1))
        if 8.0 <= cand <= 10000.0:
            living_space = cand

    gr_match = re.search(
        r"(?:grundstücksgröße|grundstücksfläche|grdst\.?-?(?:größe|fläche)?)\s*[:=]?\s*(?:ca\.?\s*)?([\d\.]+(?:,\d+)?)\s*(?:m²|qm)\b",
        text,
        re.IGNORECASE,
    )
    if gr_match:
        cand_land = _parse_german_float(gr_match.group(1))
        if 15.0 <= cand_land <= 500000.0:
            land_area = cand_land

    if living_space <= 0 and prop_type != "Grundstück":
        # Any m² mention that is not clearly plot/land/balcony/garden area
        for m in re.finditer(r"([\d\.]+(?:,\d+)?)\s*(?:m²|qm)\b", text, re.IGNORECASE):
            ctx_before = text[max(0, m.start() - 30):m.start()].lower()
            if any(k in ctx_before for k in ("grundstück", "grdst", "garten", "balkon", "terrasse", "keller", "garage", "stellplatz")):
                continue
            cand = _parse_german_float(m.group(1))
            if 12.0 <= cand <= 5000.0:
                living_space = cand
                break
    elif land_area <= 0 and prop_type == "Grundstück":
        m_any = re.search(r"([\d\.]+(?:,\d+)?)\s*(?:m²|qm)\b", text, re.IGNORECASE)
        if m_any:
            cand_land = _parse_german_float(m_any.group(1))
            if 15.0 <= cand_land <= 500000.0:
                land_area = cand_land

    rooms = 0.0
    rm_match = re.search(r"(\d+(?:[.,]\d+)?)\s*-?\s*(?:Zimmer|Zi\b)", desc or "", re.IGNORECASE)
    if rm_match:
        try:
            cand_r = float(rm_match.group(1).replace(",", "."))
            if 1.0 <= cand_r <= 40.0:
                rooms = cand_r
        except ValueError:
            pass
    if rooms <= 0:
        if "1 bis 2 zimmer" in text_low:
            rooms = 2.0
        elif "3 bis 4 zimmer" in text_low:
            rooms = 3.5
        elif "ab 5 zimmer" in text_low:
            rooms = 5.0
        elif "einfamilienhaus" in text_low or "reihenhaus" in text_low or "doppelhaushälfte" in text_low:
            rooms = 4.0
        elif prop_type == "Grundstück":
            rooms = 0.0
        else:
            rooms = 2.0

    year_built = None
    yb_match = re.search(
        r"(?:baujahr|bj\.?|errichtet|erbaut)\s*[:.]?\s*(?:(?:ca\.?|circa|etwa|um)\s*)?(\d{4})\b",
        text,
        re.IGNORECASE,
    )
    if yb_match:
        try:
            yb = int(yb_match.group(1))
            if 1750 <= yb <= 2030:
                year_built = yb
        except ValueError:
            pass

    is_rented = 1 if (
        ("vermietet" in text_low or "verpachtet" in text_low or "mietverhältnis" in text_low)
        and "unvermietet" not in text_low
        and "nicht vermietet" not in text_low
        and "leerstehend" not in text_low
    ) else 0

    return {
        "living_space": living_space,
        "land_area": land_area,
        "rooms": rooms,
        "year_built": year_built,
        "is_rented": is_rented,
    }


def _parse_zvg_detail_html(html: str, canonical_url: str) -> Dict[str, Any]:
    """Parses a single ZVG-Portal detail HTML page into structured property data."""
    soup = BeautifulSoup(html, "html.parser")
    text_all = soup.get_text(" ", strip=True)
    text_low = text_all.lower()

    if text_low.strip() in ("error", "fehler") or "falsche parameter" in text_low:
        return {
            "success": False,
            "status_code": 502,
            "error": "ZVG-Portal meldet 'error' (Referer-Prüfung oder temporärer Serverfehler).",
            "portal": "ZVG-Portal",
        }
    if "wurde aufgehoben" in text_low or "termin aufgehoben" in text_low:
        return {
            "success": False,
            "status_code": 404,
            "error": "ZVG-Versteigerungstermin wurde aufgehoben.",
            "portal": "ZVG-Portal",
        }
    if "keine daten" in text_low or "nicht gefunden" in text_low or len(text_all) < 120:
        return {
            "success": False,
            "status_code": 404,
            "error": "ZVG-Verfahren nicht mehr aktiv oder nicht gefunden.",
            "portal": "ZVG-Portal",
        }

    fields: Dict[str, str] = {}
    aktenzeichen = ""
    amtsgericht = ""
    attachments: List[Dict[str, str]] = []

    am_m = re.search(r"Amtsgericht:\s*([^\n]+)", soup.get_text("\n", strip=True))
    if am_m:
        amtsgericht = am_m.group(1).strip()

    for tr in soup.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if not cells:
            continue
        first_txt = cells[0].get_text(" ", strip=True).replace("\xa0", " ").strip()
        val_txt = cells[1].get_text(" ", strip=True).replace("\xa0", " ").strip() if len(cells) >= 2 else ""

        if re.search(r"\b\d+\s+K\s+\d+\s*/\s*\d{4}\b", first_txt):
            aktenzeichen = re.sub(r"\s*/\s*", "/", re.sub(r"\s+", " ", first_txt)).strip()
            continue

        key_clean = first_txt.rstrip(":").strip().lower()
        if key_clean and val_txt:
            fields[key_clean] = val_txt

        for a in tr.find_all("a", href=True):
            if "showanhang" in a["href"].lower():
                att_url = urllib.parse.urljoin(ZVG_BASE_URL, a["href"].strip())
                att_name = val_txt or a.get_text(" ", strip=True) or "PDF-Dokument"
                attachments.append({"label": first_txt.rstrip(":"), "name": att_name, "url": att_url})

    obj_lage = fields.get("objekt/lage", "")
    gutachten_desc = fields.get("beschreibung", "")
    verkehrswert_raw = fields.get("verkehrswert in €") or fields.get("verkehrswert") or ""
    termin = fields.get("termin", "")
    versteigerung_ort = fields.get("ort der versteigerung", "")
    grundbuch = fields.get("grundbuch", "")
    verfahrensart = fields.get("art der versteigerung", "")

    parsed_qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(canonical_url).query))
    land_abk = parsed_qs.get("land_abk", "").lower()
    zvg_id = parsed_qs.get("zvg_id", "")

    state = LAND_ABK_TO_STATE.get(land_abk, "")
    addr_info = _extract_address_parts(obj_lage)
    if not state and (addr_info["postal_code"] or addr_info["city"]):
        try:
            from app.geo_resolver import resolve_location_and_tax
            state = resolve_location_and_tax(postal_code=addr_info["postal_code"], city=addr_info["city"]).get("state", "")
        except Exception:
            pass

    prop_type, bldg_type, is_real_estate = _classify_zvg_property_type(addr_info["obj_label"], gutachten_desc)
    metrics = _extract_metrics_from_text(addr_info["obj_label"], gutachten_desc, prop_type)
    price_val = _parse_german_float(verkehrswert_raw)

    if price_val <= 0 and not gutachten_desc and not obj_lage:
        return {
            "success": False,
            "status_code": 404,
            "error": "ZVG-Eintrag enthält weder Verkehrswert noch Objektbeschreibung.",
            "portal": "ZVG-Portal",
        }

    # Construct clear title containing ZVG context, property type, size, and city
    loc_label = addr_info["city"] or addr_info["postal_code"] or "Amtsgericht"
    size_hint = (
        f" ({metrics['living_space']:.0f} m²)"
        if metrics["living_space"] > 0
        else (f" ({metrics['land_area']:.0f} m² Grundstück)" if metrics["land_area"] > 0 else "")
    )
    title = f"Zwangsversteigerung: {prop_type} in {loc_label}{size_hint}"
    if aktenzeichen:
        title = f"{title} [{aktenzeichen}]"

    limit_70 = round(price_val * 0.70, 2) if price_val > 0 else 0.0
    limit_50 = round(price_val * 0.50, 2) if price_val > 0 else 0.0

    desc_sections = []
    if gutachten_desc:
        desc_sections.append(f"Amtliche Objektbeschreibung (ZVG-Gutachten):\n{gutachten_desc}")
    fact_lines = [
        f"- Portal: ZVG-Portal (Amtliches Justizportal{' ' + state if state else ''})",
        f"- Aktenzeichen: {aktenzeichen}" if aktenzeichen else "",
        f"- Amtsgericht: {amtsgericht}" if amtsgericht else "",
        f"- Verfahrensart: {verfahrensart}" if verfahrensart else "",
        f"- Objektkategorie: {addr_info['obj_label']}" if addr_info["obj_label"] else "",
        f"- Lage: {addr_info['address']}" if addr_info["address"] else "",
        f"- Grundbuch: {grundbuch}" if grundbuch else "",
        f"- Amtlicher Verkehrswert: {price_val:,.0f} €".replace(",", ".") if price_val > 0 else "",
        f"- 70-%-Grenze / 50-%-Grenze: {limit_70:,.0f} € / {limit_50:,.0f} €".replace(",", ".") if price_val > 0 else "",
        f"- Versteigerungstermin: {termin}" if termin else "",
        f"- Versteigerungsort: {versteigerung_ort}" if versteigerung_ort else "",
        "- Maklerprovision: 0,0 % (amtliche Zwangsversteigerung, keine Käuferprovision)",
    ]
    desc_sections.append("ZVG-Verfahrensdaten:\n" + "\n".join(ln for ln in fact_lines if ln))
    if attachments:
        att_lines = [f"- {att['label']}: {att['name']} ({att['url']})" for att in attachments]
        desc_sections.append("Amtliche Dokumente (PDF):\n" + "\n".join(att_lines))

    full_desc = "\n\n".join(desc_sections).strip()

    details_dict = {
        "Verkehrswert": f"{price_val:,.0f} €".replace(",", ".") if price_val > 0 else "",
        "Wohnfläche": f"{metrics['living_space']:.1f} m²" if metrics["living_space"] > 0 else "",
        "Grundstücksfläche": f"{metrics['land_area']:.1f} m²" if metrics["land_area"] > 0 else "",
        "Zimmer": str(metrics["rooms"]) if metrics["rooms"] > 0 else "",
        "Baujahr": str(metrics["year_built"]) if metrics["year_built"] else "",
        "Aktenzeichen": aktenzeichen,
        "Amtsgericht": amtsgericht,
        "Versteigerungstermin": termin,
        "Versteigerungsort": versteigerung_ort,
        "Grundbuch": grundbuch,
        "Provision": "0,0 % (Zwangsversteigerung)",
        "Dokumente": [att["url"] for att in attachments],
    }
    details_dict = {k: v for k, v in details_dict.items() if v}

    return {
        "success": True,
        "zvg_id": zvg_id,
        "land_abk": land_abk,
        "aktenzeichen": aktenzeichen,
        "title": title,
        "description": full_desc,
        "price": price_val,
        "living_space": metrics["living_space"],
        "land_area": metrics["land_area"],
        "rooms": metrics["rooms"] if metrics["rooms"] > 0 else 1.0,
        "year_built": metrics["year_built"],
        "is_rented": metrics["is_rented"],
        "property_type": prop_type,
        "building_type": bldg_type,
        "is_real_estate": is_real_estate,
        "is_foreclosure": 1,
        "commission_percent": 0.0,
        "city": addr_info["city"],
        "postal_code": addr_info["postal_code"],
        "district": addr_info["district"],
        "state": state,
        "address": addr_info["address"],
        "termin": termin,
        "amtsgericht": amtsgericht,
        "images": [],
        "image_url": "",
        "attachments": attachments,
        "details": details_dict,
        "portal": "ZVG-Portal",
        "portal_url": canonical_url,
    }


def fetch_zvg_expose(url: str) -> Dict[str, Any]:
    """Fetches a live ZVG-Portal expose detail page with SSRF validation and 10-min TTL caching."""
    canonical = _normalize_zvg_url(url)
    if not canonical or "zvg-portal.de" not in canonical.lower():
        return {"success": False, "status_code": 400, "error": "Ungültige ZVG-Portal-URL.", "portal": "ZVG-Portal"}

    now_m = time.monotonic()
    with _ZVG_LOCK:
        cached = _ZVG_EXPOSE_CACHE.get(canonical)
        if cached and now_m < cached[0]:
            return copy.deepcopy(cached[1])

    try:
        from app.network_security import safe_requests_get
        det_headers = dict(ZVG_HEADERS)
        det_headers["Referer"] = "https://www.zvg-portal.de/index.php?button=Suchen"
        resp = safe_requests_get(canonical, headers=det_headers, timeout=12.0)
        if resp.status_code != 200:
            return {
                "success": False,
                "status_code": resp.status_code,
                "error": f"ZVG-Portal meldet HTTP {resp.status_code}.",
                "portal": "ZVG-Portal",
            }
        resp.encoding = resp.encoding or "utf-8"
        result = _parse_zvg_detail_html(resp.text, canonical)
        if result.get("success"):
            with _ZVG_LOCK:
                if len(_ZVG_EXPOSE_CACHE) >= _ZVG_CACHE_MAX:
                    _ZVG_EXPOSE_CACHE.pop(next(iter(_ZVG_EXPOSE_CACHE)), None)
                _ZVG_EXPOSE_CACHE[canonical] = (time.monotonic() + _ZVG_EXPOSE_TTL_SEC, copy.deepcopy(result))
        return result
    except Exception as exc:
        logger.warning(f"Error fetching ZVG expose {canonical}: {exc}")
        return {
            "success": False,
            "status_code": 500,
            "error": f"Fehler beim Laden des ZVG-Exposés: {exc}",
            "portal": "ZVG-Portal",
        }


def _parse_zvg_search_cards(html: str, default_land_abk: str = "") -> List[Dict[str, Any]]:
    """Extracts pre-detail summary cards from ZVG search results HTML without fetching detail pages."""
    soup = BeautifulSoup(html, "html.parser")
    cards: List[Dict[str, Any]] = []
    seen_urls = set()

    # In ZVG search results, each listing begins at a <tr> containing the 'showZvg' link
    # and spans sibling <tr> rows until the next Aktenzeichen / <hr> separator.
    all_trs = soup.find_all("tr")
    i = 0
    while i < len(all_trs):
        tr = all_trs[i]
        a_det = tr.find("a", href=re.compile(r"button=showZvg", re.IGNORECASE))
        if not a_det:
            i += 1
            continue

        canonical_url = _normalize_zvg_url(a_det["href"])
        if not canonical_url or canonical_url in seen_urls:
            i += 1
            continue
        seen_urls.add(canonical_url)

        block_lines = [tr.get_text(" ", strip=True).replace("\xa0", " ")]
        j = i + 1
        while j < len(all_trs):
            nxt = all_trs[j]
            if nxt.find("a", href=re.compile(r"button=showZvg", re.IGNORECASE)) or nxt.find("hr"):
                break
            txt = nxt.get_text(" ", strip=True).replace("\xa0", " ").strip()
            if txt:
                block_lines.append(txt)
            # Detect row boundary on canceled-notice rows (which have no showZvg link)
            if "aktenzeichen" in txt.lower() and j > i + 1:
                break
            j += 1
        i = j

        block_text = "\n".join(block_lines)
        block_low = block_text.lower()
        if "wurde aufgehoben" in block_low or "termin aufgehoben" in block_low:
            continue

        # Parse structured label-value pairs from lines inside block
        amtsgericht = ""
        obj_lage = ""
        verkehrswert_raw = ""
        termin = ""
        for idx_l, ln in enumerate(block_lines):
            ln_low = ln.lower()
            if ln_low.startswith("amtsgericht"):
                amtsgericht = ln[len("Amtsgericht"):].strip(" :") or (block_lines[idx_l + 1] if idx_l + 1 < len(block_lines) else "")
            elif ln_low.startswith("objekt/lage"):
                obj_lage = ln[len("Objekt/Lage"):].strip(" :") or (block_lines[idx_l + 1] if idx_l + 1 < len(block_lines) else "")
            elif ln_low.startswith("verkehrswert in"):
                verkehrswert_raw = ln
                if idx_l + 1 < len(block_lines) and "€" in block_lines[idx_l + 1]:
                    verkehrswert_raw += " " + block_lines[idx_l + 1]
            elif ln_low.startswith("termin"):
                termin = ln[len("Termin"):].strip(" :") or (block_lines[idx_l + 1] if idx_l + 1 < len(block_lines) else "")

        if not obj_lage and len(block_lines) >= 3:
            obj_lage = block_text

        price_val = _parse_german_float(verkehrswert_raw)
        if price_val < 15000.0:
            continue

        addr_info = _extract_address_parts(obj_lage)
        prop_type, bldg_type, is_real_estate = _classify_zvg_property_type(addr_info["obj_label"])
        if not is_real_estate:
            continue

        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(canonical_url).query))
        land_abk = qs.get("land_abk", default_land_abk).lower()
        state = LAND_ABK_TO_STATE.get(land_abk, "")

        cards.append({
            "portal_url": canonical_url,
            "aktenzeichen": a_det.get_text(" ", strip=True).replace("(Detailansicht)", "").strip(),
            "amtsgericht": amtsgericht,
            "obj_label": addr_info["obj_label"],
            "address": addr_info["address"],
            "postal_code": addr_info["postal_code"],
            "city": addr_info["city"],
            "district": addr_info["district"],
            "state": state,
            "property_type": prop_type,
            "building_type": bldg_type,
            "purchase_price": price_val,
            "termin": termin,
            "card_text": block_text,
        })

    return cards


def search_zvg_deals(
    city: str,
    query: str = "",
    max_results: int = 15,
    exclude_urls: Optional[Any] = None,
    postal_code: Optional[str] = None,
    radius_km: int = 25,
    property_type: str = "all",
) -> List[Dict[str, Any]]:
    """
    Searches official Zwangsversteigerung notices on zvg-portal.de for the given city/PLZ and radius.
    Filters out non-real-estate, canceled auctions, out-of-radius hits, and seen URLs before fetching
    showZvg detail pages for Wohnfläche, Baujahr, rooms, and Gutachten details.
    """
    from app.geo_resolver import resolve_location_and_tax, resolve_city_coordinates, is_within_search_radius
    from app.calculator import calculate_cashflow
    from app.valuation import evaluate_property_valuation
    from app.scrapers.deal_fusion import normalize_portal_url
    from app.scraper import matches_property_type
    from app.datetime_utils import get_berlin_now_str, get_berlin_today_str

    plz_clean = re.sub(r"\D", "", str(postal_code or ""))[:5]
    loc_input = (city or plz_clean or "").strip()
    if not loc_input:
        return []

    geo = resolve_location_and_tax(postal_code=plz_clean or None, city=city or "")
    state = geo.get("state", "")
    land_abk = STATE_TO_LAND_ABK.get(state, "")
    if not land_abk:
        logger.info(f"ZVG search skipped for '{loc_input}': federal state '{state}' could not be mapped to land_abk.")
        return []

    exclude_set = {normalize_portal_url(u) for u in exclude_urls} if exclude_urls else set()

    # For exact city/PLZ searches (radius_km == 0), pass server-side ort/plz filter;
    # for radius searches (> 0), fetch the state list (1 request) and apply exact geo radius filtering locally.
    server_ort = city.strip() if (int(radius_km or 0) <= 0 and city and city.strip()) else ""
    server_plz = plz_clean if (int(radius_km or 0) <= 0 and not server_ort and plz_clean) else ""
    cache_key = f"{land_abk}|{server_ort.lower()}|{server_plz}"

    search_html: Optional[str] = None
    now_m = time.monotonic()
    with _ZVG_LOCK:
        cached_srch = _ZVG_SEARCH_CACHE.get(cache_key)
        if cached_srch and now_m < cached_srch[0]:
            search_html = cached_srch[1]

    if search_html is None:
        try:
            sess = requests.Session()
            sess.get(
                "https://www.zvg-portal.de/index.php?button=Termine%20suchen",
                headers=ZVG_HEADERS,
                timeout=12.0,
            )
            payload = {
                "ger_name": "-- Alle Amtsgerichte --",
                "order_by": "1",
                "land_abk": land_abk,
                "ger_id": "0",
                "az1": "", "az2": "", "az3": "", "az4": "",
                "art": "",
                "obj": "",
                "str": "", "hnr": "",
                "plz": server_plz,
                "ort": server_ort,
                "ortsteil": "",
                "vtermin": "", "btermin": "",
            }
            post_headers = dict(ZVG_HEADERS)
            post_headers["Referer"] = "https://www.zvg-portal.de/index.php?button=Termine%20suchen"
            resp = sess.post(
                "https://www.zvg-portal.de/index.php?button=Suchen&all=1",
                data=payload,
                headers=post_headers,
                timeout=18.0,
            )
            if resp.status_code != 200:
                logger.warning(f"ZVG search returned HTTP {resp.status_code} for land_abk={land_abk}")
                return []
            resp.encoding = resp.encoding or "utf-8"
            search_html = resp.text
            if search_html:
                with _ZVG_LOCK:
                    if len(_ZVG_SEARCH_CACHE) >= _ZVG_CACHE_MAX:
                        _ZVG_SEARCH_CACHE.pop(next(iter(_ZVG_SEARCH_CACHE)), None)
                    _ZVG_SEARCH_CACHE[cache_key] = (time.monotonic() + _ZVG_SEARCH_TTL_SEC, search_html)
        except Exception as exc:
            logger.warning(f"ZVG search request error for {loc_input}: {exc}")
            return []

    raw_cards = _parse_zvg_search_cards(search_html, default_land_abk=land_abk)
    candidates: List[Dict[str, Any]] = []

    for card in raw_cards:
        norm_url = normalize_portal_url(card["portal_url"])
        if exclude_set and norm_url in exclude_set:
            continue
        if property_type and property_type.lower() != "all":
            if not matches_property_type(property_type, card["property_type"]):
                continue
        if query:
            ql = query.lower().strip()
            if ql not in card["card_text"].lower() and ql not in card["address"].lower():
                continue

        deal_city = card["city"] or city
        deal_plz = card["postal_code"] or plz_clean
        if city or plz_clean:
            in_range, _ = is_within_search_radius(
                target_city=city,
                target_postal_code=plz_clean or None,
                radius_km=radius_km,
                deal_city=deal_city,
                deal_postal_code=deal_plz,
                allow_geocoder=False,
            )
            if not in_range:
                continue

        candidates.append(card)
        if len(candidates) >= max_results:
            break

    if not candidates:
        return []

    # Fetch detail pages in parallel for filtered candidates to extract WF (living_space), Baujahr, and Gutachten text
    detail_results: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        fut_map = {executor.submit(fetch_zvg_expose, c["portal_url"]): c["portal_url"] for c in candidates}
        for fut, purl in fut_map.items():
            try:
                detail_results[purl] = fut.result()
            except Exception:
                detail_results[purl] = {}

    now_str = get_berlin_now_str()
    today_str = get_berlin_today_str()
    results: List[Dict[str, Any]] = []

    for card in candidates:
        purl = card["portal_url"]
        det = detail_results.get(purl) or {}
        if det and det.get("success") is False:
            # Auction canceled / invalid on detail page
            continue

        resolved_city = det.get("city") or card["city"] or city or "Deutschland"
        resolved_plz = det.get("postal_code") or card["postal_code"] or plz_clean
        resolved_state = det.get("state") or card["state"] or state
        prop_type = det.get("property_type") or card["property_type"]
        bldg_type = det.get("building_type") or card["building_type"]
        price_val = float(det.get("price") or card["purchase_price"] or 0.0)
        if price_val <= 0:
            continue
        if property_type and property_type.lower() != "all":
            if not matches_property_type(property_type, prop_type):
                continue

        sqm_val = float(det.get("living_space") or 0.0)
        land_val = float(det.get("land_area") or 0.0)
        rooms_val = float(det.get("rooms") or (0.0 if prop_type == "Grundstück" else 2.0))
        year_built = det.get("year_built")
        is_rented = int(det.get("is_rented") or 0)

        eff_sqm = sqm_val if sqm_val > 0 else 0.0
        benchmark = (
            evaluate_property_valuation(resolved_city, eff_sqm, price_val, property_type=prop_type, postal_code=resolved_plz, state=resolved_state)
            if eff_sqm > 0
            else {"estimated_market_value": price_val, "estimated_market_value_per_sqm": 2500.0, "market_deviation_percent": 0.0, "expected_rent_per_sqm": 0.0}
        )
        expected_rent_per_sqm = float(benchmark.get("expected_rent_per_sqm") or 0.0)
        expected_rent = round(eff_sqm * expected_rent_per_sqm, 2) if (eff_sqm > 0 and prop_type != "Grundstück") else 0.0
        gross_yield = round(((expected_rent * 12.0) / price_val) * 100.0, 2) if (price_val > 0 and expected_rent > 0) else 0.0

        cf = calculate_cashflow(
            price=price_val,
            rent=expected_rent,
            city=resolved_city,
            state=resolved_state,
            postal_code=resolved_plz,
            living_space=eff_sqm if eff_sqm > 0 else 50.0,
            commission_percent=0.0,
        )
        monthly_cashflow = cf.get("monthly_cashflow")

        url_seed = zlib.crc32(purl.encode("utf-8"))
        prop_lat, prop_lng = resolve_city_coordinates(
            city=resolved_city,
            postal_code=resolved_plz,
            index=(len(results) + (url_seed % 17)),
        )

        title = det.get("title") or f"Zwangsversteigerung: {prop_type} in {resolved_city}"
        full_desc = det.get("description") or f"{title}\n\nObjekt/Lage: {card['address']}\nVerkehrswert: {price_val:,.0f} €\nTermin: {card['termin']}".replace(",", ".")

        tags = ["Live Scraped", "ZVG-Portal", "Zwangsversteigerung", resolved_state]
        if gross_yield >= 5.5:
            tags.append("Top-Rendite")
        if monthly_cashflow is not None and monthly_cashflow > 0 and eff_sqm > 0:
            tags.append("Positiver Cashflow")

        results.append({
            "title": title,
            "address": det.get("address") or card["address"] or f"{resolved_plz} {resolved_city}".strip(),
            "postal_code": resolved_plz,
            "city": resolved_city,
            "state": resolved_state,
            "property_type": prop_type,
            "building_type": bldg_type,
            "rooms": rooms_val,
            "living_space": sqm_val,
            "land_area": land_val,
            "year_built": year_built or 1975,
            "condition": "Zwangsversteigerung (siehe Gutachten)",
            "purchase_price": price_val,
            "original_price": price_val,
            "price_drop_amount": 0.0,
            "price_drop_percent": 0.0,
            "commission_percent": 0.0,
            "current_rent": 0.0,
            "expected_rent": expected_rent,
            "gross_yield": gross_yield,
            "monthly_cashflow": monthly_cashflow if eff_sqm > 0 else 0.0,
            "market_value": benchmark.get("estimated_market_value", price_val),
            "market_value_per_sqm": benchmark.get("estimated_market_value_per_sqm", 2500.0),
            "market_deviation_percent": benchmark.get("market_deviation_percent", 0.0),
            "source_portal": "ZVG-Portal",
            "portal_url": purl,
            "image_url": ZVG_PLACEHOLDER_IMG,
            "days_online": 1,
            "first_seen_date": today_str,
            "is_private": 0,
            "is_rented": is_rented,
            "is_foreclosure": 1,
            "is_favorite": 0,
            "pipeline_stage": "neu",
            "tags": tags,
            "lat": prop_lat,
            "lng": prop_lng,
            "is_online": 1,
            "availability_status": "online",
            "status_message": "Offizielles Justizportal ZVG online",
            "last_checked_at": now_str,
            "description": full_desc,
            "gallery_images": [],
        })

    return results


def validate_zvg_params(zvg_id: str, land_abk: str, file_id: Optional[str] = None) -> Tuple[str, str, Optional[str]]:
    """Strictly validate ZVG query parameters to prevent SSRF or open-proxy abuse."""
    z_clean = str(zvg_id or "").strip()
    l_clean = str(land_abk or "").strip().lower()
    if not re.fullmatch(r"\d{1,12}", z_clean):
        raise ValueError("Ungültige zvg_id")
    if not re.fullmatch(r"[a-z]{2,3}", l_clean):
        raise ValueError("Ungültiges land_abk")
    f_clean: Optional[str] = None
    if file_id is not None:
        f_clean = str(file_id).strip()
        if not re.fullmatch(r"\d{1,12}", f_clean):
            raise ValueError("Ungültige file_id")
    return z_clean, l_clean, f_clean


def fetch_zvg_detail_html(zvg_id: str, land_abk: str) -> str:
    """Fetch official ZVG detail page HTML using the required zvg-portal.de Referer header."""
    from app.network_security import safe_requests_get

    z_clean, l_clean, _ = validate_zvg_params(zvg_id, land_abk)
    target_url = f"https://www.zvg-portal.de/index.php?button=showZvg&zvg_id={z_clean}&land_abk={l_clean}"
    headers = dict(ZVG_HEADERS)
    headers["Referer"] = "https://www.zvg-portal.de/index.php?button=Suchen"
    resp = safe_requests_get(target_url, headers=headers, timeout=12.0)
    if resp.status_code != 200:
        raise RuntimeError(f"ZVG-Portal meldet HTTP {resp.status_code}")
    resp.encoding = resp.encoding or "utf-8"
    html = resp.text or ""
    if html.strip().lower() in ("error", "fehler") or len(html.strip()) < 80:
        raise RuntimeError("ZVG-Portal meldet vorübergehend 'error' für diesen Eintrag.")
    return html


def build_zvg_viewer_html(raw_html: str, zvg_id: str, land_abk: str) -> str:
    """Sanitize ZVG HTML and rewrite attachment links to ImmoMetrica's safe viewer endpoints."""
    z_clean, l_clean, _ = validate_zvg_params(zvg_id, land_abk)
    soup = BeautifulSoup(raw_html, "html.parser")

    for tag in soup.find_all(["script", "iframe", "object", "embed"]):
        tag.decompose()
    for meta in soup.find_all("meta"):
        if str(meta.get("http-equiv") or "").lower() == "refresh":
            meta.decompose()

    for el in soup.find_all(True):
        for attr in list(el.attrs.keys()):
            if str(attr).lower().startswith("on"):
                del el.attrs[attr]

    for a in soup.find_all("a", href=True):
        href = str(a["href"] or "").strip()
        low = href.lower()
        if "showanhang" in low:
            parsed = urllib.parse.urlsplit(urllib.parse.urljoin(ZVG_BASE_URL, href))
            qs = dict(urllib.parse.parse_qsl(parsed.query))
            fid = qs.get("file_id", "")
            q_zvg = qs.get("zvg_id", z_clean)
            q_land = qs.get("land_abk", l_clean)
            try:
                vz, vl, vf = validate_zvg_params(q_zvg, q_land, fid)
                a["href"] = f"/api/properties/zvg-attachment?zvg_id={vz}&land_abk={vl}&file_id={vf}"
                a["target"] = "_blank"
                a["rel"] = "noopener noreferrer"
                continue
            except ValueError:
                pass
        if low.startswith("javascript:") or low.startswith("data:") or low.startswith("vbscript:"):
            a["href"] = "#"
        elif not low.startswith(("http://", "https://")):
            a["href"] = urllib.parse.urljoin(ZVG_BASE_URL, href)
            a["target"] = "_blank"
            a["rel"] = "noopener noreferrer"
        else:
            a["target"] = "_blank"
            a["rel"] = "noopener noreferrer"

    for form in soup.find_all("form"):
        form.decompose()

    banner_html = (
        '<div style="background:#0f172a;color:#f8fafc;padding:10px 16px;font-family:system-ui,-apple-system,sans-serif;'
        'font-size:13px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;'
        'border-bottom:2px solid #0284c7;margin-bottom:14px;">'
        '<div><strong>ImmoMetrica ZVG-Viewer</strong> · Live geladen von <code>www.zvg-portal.de</code> '
        '<span style="color:#94a3b8;">(mit Referer-Fix gegen die „error“-Sperre)</span></div>'
        '<div style="display:flex;gap:10px;align-items:center;">'
        '<a href="https://www.zvg-portal.de/index.php?button=Termine%20suchen" target="_blank" rel="noopener noreferrer" '
        'style="color:#38bdf8;text-decoration:underline;font-weight:600;">ZVG-Suche öffnen</a>'
        '</div></div>'
    )
    style_html = (
        '<style>'
        'body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:0 0 28px 0;background:#ffffff;color:#0f172a;}'
        'table{max-width:1100px;margin:0 auto 12px auto;border-collapse:collapse;}'
        'td,th{padding:6px 10px;vertical-align:top;border-bottom:1px solid #e2e8f0;font-size:14px;}'
        'a{color:#0369a1;}'
        '</style>'
    )

    if soup.head:
        soup.head.append(BeautifulSoup(style_html, "html.parser"))
    if soup.body:
        soup.body.insert(0, BeautifulSoup(banner_html, "html.parser"))
        return str(soup)
    return f"<!DOCTYPE html><html lang='de'><head><meta charset='utf-8'>{style_html}</head><body>{banner_html}{soup}</body></html>"


def fetch_zvg_attachment_bytes(zvg_id: str, land_abk: str, file_id: str) -> Tuple[bytes, str, str]:
    """Fetch official ZVG attachment PDF/file with strict validation and required Referer."""
    from app.network_security import safe_requests_get

    z_clean, l_clean, f_clean = validate_zvg_params(zvg_id, land_abk, file_id)
    target_url = f"https://www.zvg-portal.de/index.php?button=showAnhang&land_abk={l_clean}&file_id={f_clean}&zvg_id={z_clean}"
    headers = dict(ZVG_HEADERS)
    headers["Referer"] = f"https://www.zvg-portal.de/index.php?button=showZvg&zvg_id={z_clean}&land_abk={l_clean}"
    resp = safe_requests_get(target_url, headers=headers, timeout=20.0)
    if resp.status_code != 200:
        raise RuntimeError(f"ZVG-Anhang meldet HTTP {resp.status_code}")

    raw_bytes = resp.content or b""
    if len(raw_bytes) < 64 and b"error" in raw_bytes.lower():
        raise RuntimeError("ZVG-Portal meldet vorübergehend 'error' für diesen Anhang.")

    content_type = (resp.headers.get("content-type") or "application/pdf").split(";")[0].strip() or "application/pdf"
    cd = resp.headers.get("content-disposition") or ""
    m_fn = re.search(r'filename="?([^";\r\n]+)"?', cd)
    raw_fn = m_fn.group(1) if m_fn else f"zvg-{z_clean}-{f_clean}.pdf"
    safe_fn = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_fn).strip("_") or f"zvg-{z_clean}-{f_clean}.pdf"
    return raw_bytes, content_type, safe_fn
