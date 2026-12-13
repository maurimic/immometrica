"""
Kommunales Immobilienportal (KIP / kip.net) Scraper Engine for ImmoMetrica.
Searches listings by city/postal code across municipal portals (kip.net),
resolves canonical KIP region paths safely (avoiding KIP's 3-segment redirect loops),
and extracts full exposé metadata, descriptions, commissions, and galleries.
"""

import json
import logging
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

from app.calculator import calculate_cashflow
from app.datetime_utils import get_berlin_now_str, get_berlin_today_str
from app.geo_resolver import is_within_search_radius, resolve_city_coordinates, resolve_location_and_tax
from app.network_security import validate_external_url
from app.scrapers.common import (
    BROWSER_HEADERS,
    classify_property_type,
    extract_rent_info_from_text,
    parse_commission_percent,
    parse_german_float,
)
from app.valuation import evaluate_property_valuation

logger = logging.getLogger("immometrica.scraper.kip")

KIP_BASE_URL = "https://www.kip.net"
KIP_PLACEHOLDER_IMG = "https://images.unsplash.com/photo-1560448204-e02f11c3d0e2?w=800"
_KIP_CITY_STATES = {"berlin", "hamburg", "bremen"}

_KIP_LOCK = threading.Lock()
_KIP_SEARCH_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_KIP_EXPOSE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_KIP_SEARCH_TTL_SEC = 180.0
_KIP_EXPOSE_TTL_SEC = 600.0
_KIP_CACHE_MAX = 200


def reset_kip_state() -> None:
    """Clears in-memory KIP search and exposé caches."""
    with _KIP_LOCK:
        _KIP_SEARCH_CACHE.clear()
        _KIP_EXPOSE_CACHE.clear()


def _kip_get(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
    extra_headers: Optional[Dict[str, str]] = None,
    max_redirects: int = 3,
) -> requests.Response:
    """
    Performs a safe HTTP GET against kip.net with SSRF validation and self-redirect loop protection.
    KIP returns 301 pointing back to the exact same URL for 3-segment subpaths; aborting immediately prevents hangs.
    """
    headers = dict(BROWSER_HEADERS)
    if extra_headers:
        headers.update(extra_headers)

    current_url = validate_external_url(url)
    for hop in range(max_redirects + 1):
        resp = requests.get(
            current_url,
            params=params if hop == 0 else None,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = (resp.headers.get("Location") or "").strip()
            if not loc:
                return resp
            next_url = urllib.parse.urljoin(current_url, loc)
            if next_url.rstrip("/") == current_url.rstrip("/"):
                logger.debug(f"KIP self-redirect loop detected on {current_url}")
                return resp
            current_url = validate_external_url(next_url)
            continue
        return resp
    return resp


def _normalize_kip_image_url(raw: str) -> str:
    """Normalizes protocol-relative KIP/Wunschgrundstück media URLs and filters logos/placeholders."""
    u = str(raw or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = urllib.parse.urljoin(KIP_BASE_URL, u)
    low = u.lower()
    if any(bad in low for bad in ("1x1.png", "spinner", "double-tail-spin", "kip_logo", "/bilder/logo/", "/bilder/mitgliedschaft/", "placeholder")):
        return ""
    if "media.wunschgrundstueck.de/bilder/image/" not in low and not re.search(r"\.(?:jpg|jpeg|png|webp)(?:\?|$)", low):
        return ""
    return u


def _slugify_kip_part(text: str) -> str:
    s = str(text or "").strip().lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def _canonical_kip_region_path(raw_ac_url: str) -> str:
    """
    Converts KIP autocomplete 'url' (e.g. 'nordrhein-westfalen,essen,essen,45127' or 'saarland,saarlouis,dillingen')
    into a canonical 1- or 2-segment URL path that does not trigger KIP's 3-segment self-redirect loop.
    """
    parts = [p.strip().lower() for p in str(raw_ac_url or "").split(",") if p.strip()]
    parts = [p for p in parts if not re.fullmatch(r"\d{5}", p)]
    if not parts:
        return ""
    if parts[0] in _KIP_CITY_STATES:
        return f"/{parts[0]}"
    if len(parts) >= 2:
        return f"/{parts[0]}/{parts[1]}"
    return f"/{parts[0]}"


def _resolve_kip_region_path(city: str = "", postal_code: Optional[str] = None) -> Tuple[str, str]:
    """
    Queries KIP's autocomplete endpoint to find the canonical KIP region/city path and resolved city label.
    Returns (base_path, resolved_city_hint).
    """
    plz_clean = re.sub(r"\D", "", str(postal_code or ""))[:5]
    city_clean = str(city or "").strip()
    query_term = plz_clean or city_clean
    if not query_term:
        return ("", "")

    candidates: List[Dict[str, Any]] = []
    try:
        resp = _kip_get(
            f"{KIP_BASE_URL}/immobilien-suchen/autocomplete",
            params={"query": query_term},
            timeout=6.0,
            extra_headers={"X-Requested-With": "XMLHttpRequest"},
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                candidates = [c for c in data if isinstance(c, dict) and c.get("url")]
    except Exception as err:
        logger.debug(f"KIP autocomplete lookup failed for '{query_term}': {err}")

    if candidates:
        city_low = city_clean.lower()
        chosen = None
        # 1. Exact city/PLZ match on label (preferring Stadt over Bundesland)
        for c in candidates:
            lbl = str(c.get("label") or "").strip().lower()
            sub = str(c.get("sublabel") or "").strip().lower()
            if plz_clean and plz_clean in lbl:
                chosen = c
                break
            if city_low and (lbl == city_low or lbl.startswith(city_low + " ")) and "bundesland" not in sub:
                chosen = c
                break
        # 2. First non-Bundesland match
        if not chosen:
            for c in candidates:
                if "bundesland" not in str(c.get("sublabel") or "").lower():
                    chosen = c
                    break
        if not chosen:
            chosen = candidates[0]

        path = _canonical_kip_region_path(str(chosen.get("url") or ""))
        lbl_clean = re.sub(r"^\d{5}\s+", "", str(chosen.get("label") or city_clean)).strip()
        if path:
            return (path, lbl_clean or city_clean)

    # Geo-resolver fallback
    geo = resolve_location_and_tax(city=city_clean, postal_code=plz_clean)
    st_slug = _slugify_kip_part(geo.get("state") or "")
    ct_slug = _slugify_kip_part(city_clean)
    if st_slug in _KIP_CITY_STATES:
        return (f"/{st_slug}", city_clean or st_slug.title())
    if st_slug and ct_slug:
        return (f"/{st_slug}/{ct_slug}", city_clean)
    return ("", city_clean)


def _extract_kip_cards(html: str, source_url: str) -> List[Dict[str, Any]]:
    """Extracts structured property summary dicts from KIP search listing pages."""
    soup = BeautifulSoup(html, "html.parser")
    cards: List[Dict[str, Any]] = []
    seen_urls = set()

    for el in soup.select("div.list-element"):
        title_link = el.select_one("h3 a[href]") or el.find("a", href=re.compile(r"/(?:kaufen|bauen)/[A-Za-z]+_[A-Za-z0-9]+"))
        if not title_link:
            continue
        href = (title_link.get("href") or "").strip()
        if not href:
            continue
        portal_url = urllib.parse.urljoin(KIP_BASE_URL, href).split("#")[0]
        if portal_url in seen_urls:
            continue
        seen_urls.add(portal_url)

        title = re.sub(r"\s+", " ", title_link.get_text(" ", strip=True))
        loc_el = el.select_one("h4")
        loc_text = re.sub(r"\s+", " ", loc_el.get_text(" ", strip=True)) if loc_el else ""

        plz = ""
        card_city = ""
        m_loc = re.search(r"\b(\d{5})\s+(.+)", loc_text)
        if m_loc:
            plz = m_loc.group(1).strip()
            card_city = m_loc.group(2).strip(" ,-")

        metrics: Dict[str, str] = {}
        for dl in el.find_all("dl"):
            dt = dl.find("dt")
            dd = dl.find("dd")
            if dt and dd:
                k = dd.get_text(" ", strip=True).lower()
                v = dt.get_text(" ", strip=True)
                metrics[k] = v

        price = 0.0
        for pk in ("kaufpreis", "verkehrswert", "preis"):
            if pk in metrics and "miete" not in pk:
                price = parse_german_float(metrics[pk])
                if price > 0:
                    break

        sqm = parse_german_float(metrics.get("wohnfläche", "") or metrics.get("fläche", ""))
        land_area = parse_german_float(metrics.get("grundstück", "") or metrics.get("grundstücksfläche", ""))
        rooms = parse_german_float(metrics.get("zimmer", "")) or 2.0
        type_hint = metrics.get("haustyp", "") or metrics.get("wohnungstyp", "") or metrics.get("objektart", "")
        comm_raw = metrics.get("käuferprovision", "") or metrics.get("provision", "")
        comm_pct = parse_commission_percent(comm_raw, default=3.57)

        img_el = el.find("img")
        thumb = ""
        if img_el:
            thumb = _normalize_kip_image_url(img_el.get("data-original") or img_el.get("data-src") or img_el.get("src") or "")

        cards.append({
            "title": title,
            "portal_url": portal_url,
            "postal_code": plz,
            "city": card_city,
            "address": loc_text,
            "price": price,
            "living_space": sqm,
            "land_area": land_area,
            "rooms": rooms,
            "type_hint": type_hint,
            "commission_percent": comm_pct,
            "thumb_url": thumb,
            "search_url": source_url,
        })

    return cards


def fetch_kip_expose(url_or_id: str) -> Dict[str, Any]:
    """
    Fetches and parses a full single listing page from kip.net.
    Returns structured property attributes, full prose description, address, rent, commission, and gallery URLs.
    """
    raw = str(url_or_id or "").strip()
    if not raw:
        return {"success": False, "status_code": 400, "error": "Leere KIP-URL"}

    url = urllib.parse.urljoin(KIP_BASE_URL, raw) if raw.startswith("/") else raw
    try:
        url = validate_external_url(url)
    except ValueError as err:
        return {"success": False, "status_code": 400, "error": str(err)}

    now_mono = time.time()
    with _KIP_LOCK:
        cached = _KIP_EXPOSE_CACHE.get(url)
        if cached and (now_mono - cached[0]) < _KIP_EXPOSE_TTL_SEC:
            return dict(cached[1])

    try:
        resp = _kip_get(url, timeout=12.0)
    except Exception as exc:
        return {"success": False, "status_code": 503, "error": f"KIP Verbindung fehlgeschlagen: {exc}"}

    if resp.status_code in (404, 410):
        return {
            "success": False,
            "status_code": resp.status_code,
            "error": "KIP-Inserat nicht gefunden oder bereits deaktiviert.",
        }
    if resp.status_code != 200:
        return {
            "success": False,
            "status_code": resp.status_code,
            "error": f"KIP lieferte HTTP {resp.status_code}.",
        }

    soup = BeautifulSoup(resp.text, "html.parser")
    page_title = soup.title.string.strip().lower() if soup.title and soup.title.string else ""
    if "nicht gefunden" in page_title or "nicht mehr verfügbar" in resp.text[:4000].lower():
        return {
            "success": False,
            "status_code": 410,
            "error": "KIP-Inserat ist nicht mehr verfügbar.",
        }

    h1 = soup.find("h1")
    title = re.sub(r"\s+", " ", h1.get_text(" ", strip=True)) if h1 else ""

    # Collect all <dl> key-value fields on the exposé
    details: Dict[str, str] = {}
    for dl in soup.find_all("dl"):
        dt_list = dl.find_all("dt")
        dd_list = dl.find_all("dd")
        if len(dt_list) == len(dd_list) and dt_list:
            for dt_el, dd_el in zip(dt_list, dd_list):
                k = re.sub(r"\s+", " ", dt_el.get_text(" ", strip=True)).rstrip(":")
                v = re.sub(r"\s+", " ", dd_el.get_text(" ", strip=True))
                if k and v and len(k) <= 60:
                    details[k] = v

    # Collect InfoBox sections cleanly (skip contact form, provider privacy notice & generic nav)
    ignored_headings = {
        "kontaktdaten",
        "kontakt zum anbieter",
        "anbieter dieses objekts",
        "ihre anfrage war erfolgreich",
    }
    desired_sections = [
        "objektadresse",
        "objektbeschreibung",
        "ausstattung",
        "lagebeschreibung",
        "sonstige angaben",
        "angaben zur immobilie",
        "energie",
    ]
    section_texts: Dict[str, str] = {}
    provider_text = ""

    for box in soup.select(".exposeInfoBox, .InfoBox, .infoBox"):
        header_div = box.select_one(".exposeInfoBoxHeader")
        heading = (header_div.find(["h2", "h3", "h4"]) if header_div else None) or box.find(["h2", "h3", "h4"], recursive=False)
        if not heading:
            continue
        h_text = re.sub(r"\s+", " ", heading.get_text(" ", strip=True))
        h_low = h_text.lower()

        # Extract structured key/value rows inside this exposeInfoBox
        for row in box.select(".exposeInfoBoxRow"):
            k_el = row.select_one(".exposeInfoBoxKey")
            v_el = row.select_one(".exposeInfoBoxValue")
            if k_el and v_el:
                kk = re.sub(r"\s+", " ", k_el.get_text(" ", strip=True)).rstrip(":")
                vv = re.sub(r"\s+", " ", v_el.get_text(" ", strip=True))
                if kk and vv and len(kk) <= 60:
                    details[kk] = vv

        box_text = re.sub(r"\s+", " ", box.get_text(" ", strip=True))
        if "anbieter" in h_low or "kontaktdaten" in h_low:
            if len(box_text) > len(provider_text) and "kontaktformular" not in box_text.lower():
                provider_text = box_text
            continue
        if any(ign in h_low for ign in ignored_headings):
            continue

        # Collect clean body text excluding the header div
        body_chunks: List[str] = []
        for child in box.find_all(recursive=False):
            if header_div is not None and child == header_div:
                continue
            ct = re.sub(r"\s+", " ", child.get_text(" ", strip=True))
            if ct:
                body_chunks.append(ct)
        body_text = "\n".join(body_chunks).strip()
        if not body_text:
            body_text = box_text[len(h_text):].strip(" :-|") if box_text.lower().startswith(h_low) else box_text
        if not body_text or "datenschutz" in body_text.lower()[:80]:
            continue

        for sec_key in desired_sections:
            if sec_key in h_low:
                if sec_key not in section_texts or len(body_text) > len(section_texts[sec_key]):
                    section_texts[sec_key] = body_text
                break

    # Fallback: scan direct 2-child InfoBox rows
    for row in soup.select(".exposeInfoBoxRow"):
        k_el = row.select_one(".exposeInfoBoxKey")
        v_el = row.select_one(".exposeInfoBoxValue")
        if k_el and v_el:
            kk = re.sub(r"\s+", " ", k_el.get_text(" ", strip=True)).rstrip(":")
            vv = re.sub(r"\s+", " ", v_el.get_text(" ", strip=True))
            if kk and vv and len(kk) <= 60:
                details.setdefault(kk, vv)

    # Extract address
    postal_code = ""
    city = ""
    street_addr = ""
    addr_candidate = section_texts.get("objektadresse", "")
    if not addr_candidate or not re.search(r"\b\d{5}\b", addr_candidate):
        # First check InfoBox headers (e.g. "<h2 class='adress'>45130 Essen</h2>") before scanning full page text
        for hdr in soup.select("h2.adress, .exposeInfoBox h2, .exposeInfoBox h3, .InfoBox h2, .InfoBox h3, .infoBox h2"):
            ht_raw = re.sub(r"\s+", " ", hdr.get_text(" ", strip=True))
            m_hdr = re.search(r"\b(\d{5})\s+([A-ZÄÖÜ][A-Za-zäöüß\-\.\s]{1,40}?)(?:\s*[\(\|]|,|\n|$)", ht_raw)
            if m_hdr:
                addr_candidate = f"{m_hdr.group(1)} {m_hdr.group(2).strip()}"
                break
    if not addr_candidate or not re.search(r"\b\d{5}\b", addr_candidate):
        # Check page text fallback (e.g. "45136 Essen, Adelgundenweg 20" or "45130 Essen (Objekt-ID: ...)")
        m_head_addr = re.search(
            r"\b(\d{5})\s+([A-ZÄÖÜ][A-Za-zäöüß\-\.\s]{1,40}(?:,\s*[^\n\|\(]{3,50})?)",
            soup.get_text("\n", strip=True),
        )
        if m_head_addr:
            addr_candidate = m_head_addr.group(0).strip()

    if addr_candidate:
        m_plz_city = re.search(
            r"\b(\d{5})\s+([A-ZÄÖÜ][A-Za-zäöüß\-\.\s]{1,40}?)(?=\s*[\(\|]|,|\n|$)",
            addr_candidate,
        )
        if m_plz_city:
            postal_code = m_plz_city.group(1).strip()
            city = re.sub(r"\s+", " ", m_plz_city.group(2)).strip(" ,-")
            # Street before or after PLZ City
            before = addr_candidate[:m_plz_city.start()].strip(" ,-\n")
            after = addr_candidate[m_plz_city.end():].strip(" ,-\n")
            if before and not any(x in before.lower() for x in ("objektadresse", "keine originalbilder")):
                street_addr = f"{before}, {postal_code} {city}"
            elif after and len(after) > 3 and not any(x in after.lower() for x in ("deutschland", "objekt-id")):
                street_addr = f"{after}, {postal_code} {city}"
            else:
                street_addr = f"{postal_code} {city}"

    # Fallback city from URL (/bundesland/stadt/kaufen/...)
    if not city:
        url_parts = [p for p in urllib.parse.urlsplit(url).path.strip("/").split("/") if p]
        if len(url_parts) >= 2 and url_parts[1] not in ("kaufen", "bauen", "mieten"):
            city = url_parts[1].replace("-", " ").title()

    # Numeric metrics
    price = 0.0
    for k, v in details.items():
        kl = k.lower()
        if any(pk in kl for pk in ("kaufpreis", "verkehrswert")) and "m²" not in kl and "miete" not in kl:
            price = parse_german_float(v)
            if price > 0:
                break

    sqm = 0.0
    land_area = 0.0
    rooms = 0.0
    year_built = 0
    hausgeld = 0.0
    comm_raw = ""
    type_hint = ""
    condition = "Gepflegt"

    for k, v in details.items():
        kl = k.lower()
        if "wohnfläche" in kl and sqm <= 0:
            sqm = parse_german_float(v)
        elif ("grundstück" in kl or "grundstueck" in kl) and land_area <= 0:
            land_area = parse_german_float(v)
        elif "zimmer" in kl and rooms <= 0:
            rooms = parse_german_float(v)
        elif "baujahr" in kl and year_built <= 0:
            m_yb = re.search(r"\b(18\d{2}|19\d{2}|20[0-2]\d)\b", v)
            if m_yb:
                year_built = int(m_yb.group(1))
        elif "hausgeld" in kl and hausgeld <= 0:
            hausgeld = parse_german_float(v)
        elif "provision" in kl and not comm_raw:
            comm_raw = v
        elif ("wohnungstyp" in kl or "haustyp" in kl or "objektart" in kl) and not type_hint:
            type_hint = v
        elif "zustand" in kl:
            condition = v

    # Fallback regex across page text for key facts if <dl> wasn't captured
    full_sec_text = "\n\n".join(
        f"{k.title()}:\n{v}" for k, v in section_texts.items() if k != "objektadresse" and v
    )
    if price <= 0:
        m_p = re.search(r"(?:Kaufpreis|Verkehrswert)\s*[:\|]?\s*(\d[\d\.]*(?:,\d{1,2})?)\s*€", soup.get_text(" ", strip=True), re.I)
        if m_p:
            price = parse_german_float(m_p.group(1))
    if sqm <= 0:
        m_sq = re.search(r"Wohnfläche\s*(?:\(ca\.\))?\s*[:\|]?\s*(\d[\d\.]*(?:,\d{1,2})?)\s*m²", soup.get_text(" ", strip=True), re.I)
        if m_sq:
            sqm = parse_german_float(m_sq.group(1))
    if rooms <= 0:
        m_rm = re.search(r"Zimmer\s*[:\|]?\s*(\d+(?:[,\.]\d+)?)", soup.get_text(" ", strip=True), re.I)
        if m_rm:
            rooms = parse_german_float(m_rm.group(1))
    if year_built <= 0:
        m_yb2 = re.search(r"Baujahr\s*[:\|]?\s*(18\d{2}|19\d{2}|20[0-2]\d)\b", full_sec_text, re.I)
        if m_yb2:
            year_built = int(m_yb2.group(1))
    if hausgeld <= 0:
        m_hg = re.search(r"Hausgeld\s*[:\|]?\s*(\d[\d\.]*(?:,\d{1,2})?)\s*€", soup.get_text(" ", strip=True), re.I)
        if m_hg:
            hausgeld = parse_german_float(m_hg.group(1))

    if hausgeld > 0:
        details["Hausgeld mtl."] = f"{hausgeld:.2f} €"

    combined_text = f"{title}\n{full_sec_text}\n{provider_text}"
    is_foreclosure = int(
        "zwangsversteigerung" in combined_text.lower()
        or "verkehrswert" in details.get("Kaufpreis", "").lower()
        or any("verkehrswert" in k.lower() for k in details)
        or "zwangsversteigerung" in provider_text.lower()
    )
    is_private = int(
        any(k in combined_text.lower() for k in ("provisionsfrei", "von privat", "privatverkauf", "ohne makler", "ohne-makler"))
    )

    if is_foreclosure:
        comm_pct = 0.0
    elif comm_raw:
        comm_pct = parse_commission_percent(comm_raw, default=0.0 if is_private else 3.57)
    elif is_private:
        comm_pct = 0.0
    else:
        comm_pct = parse_commission_percent(full_sec_text, default=3.57)

    current_rent, is_rented = extract_rent_info_from_text(full_sec_text, details)

    # Gallery images (strictly full/large media.wunschgrundstueck.de/bilder/image/ URLs)
    gallery_images: List[str] = []
    seen_imgs = set()
    for tag in soup.find_all(["img", "a"]):
        for attr in ("data-original", "data-src", "src", "href"):
            cand = tag.get(attr)
            if not cand:
                continue
            norm = _normalize_kip_image_url(cand)
            if norm and "media.wunschgrundstueck.de/bilder/image/" in norm and norm not in seen_imgs:
                seen_imgs.add(norm)
                gallery_images.append(norm)
    # Fallback any image already in gallery
    gallery_images = gallery_images[:20]

    lat, lng = resolve_city_coordinates(city=city, postal_code=postal_code, street=street_addr)
    prop_type, bldg_type = classify_property_type(title=title, type_hint=type_hint, url=url, desc=full_sec_text)

    if hausgeld > 0 and f"Hausgeld: {hausgeld:.0f}" not in full_sec_text:
        full_sec_text = f"Hausgeld: {hausgeld:.2f} € mtl.\n\n{full_sec_text}".strip()

    result = {
        "success": True,
        "status_code": 200,
        "portal_url": url,
        "title": title,
        "price": price,
        "living_space": sqm,
        "land_area": land_area,
        "rooms": rooms if rooms > 0 else 2.0,
        "year_built": year_built if year_built > 0 else 1980,
        "condition": condition,
        "property_type": prop_type,
        "building_type": bldg_type,
        "postal_code": postal_code,
        "city": city,
        "address": street_addr or f"{postal_code} {city}".strip(),
        "lat": lat,
        "lng": lng,
        "description": full_sec_text.strip(),
        "details": details,
        "images": gallery_images,
        "image_url": gallery_images[0] if gallery_images else "",
        "commission_percent": comm_pct,
        "current_rent": current_rent,
        "is_rented": is_rented,
        "is_private": is_private,
        "is_foreclosure": is_foreclosure,
        "hausgeld": hausgeld,
    }

    with _KIP_LOCK:
        if len(_KIP_EXPOSE_CACHE) >= _KIP_CACHE_MAX:
            _KIP_EXPOSE_CACHE.clear()
        _KIP_EXPOSE_CACHE[url] = (now_mono, dict(result))

    return result


def search_kip_deals(
    city: str,
    query: str = "",
    max_results: int = 20,
    exclude_urls: Optional[Any] = None,
    postal_code: Optional[str] = None,
    radius_km: int = 25,
    property_type: str = "all",
) -> List[Dict[str, Any]]:
    """
    Searches Kommunales Immobilienportal (kip.net) for buy listings in a German city/region,
    fetches full exposés concurrently, and returns fully enriched ImmoMetrica deal records.
    """
    plz_clean = re.sub(r"\D", "", str(postal_code or ""))[:5]
    city_clean = str(city or "").strip()
    cache_key = f"{city_clean.lower()}|{plz_clean}|{property_type.lower()}|{query.lower()}|{max_results}"

    exclude_set = {str(u).rstrip("/") for u in exclude_urls} if exclude_urls else set()

    base_path, resolved_hint = _resolve_kip_region_path(city=city_clean, postal_code=plz_clean)
    if not base_path:
        logger.info(f"KIP search skipped: could not resolve region path for city='{city_clean}', plz='{plz_clean}'.")
        return []

    now_mono = time.time()
    raw_cards: Optional[List[Dict[str, Any]]] = None
    with _KIP_LOCK:
        cached = _KIP_SEARCH_CACHE.get(cache_key)
        if cached and (now_mono - cached[0]) < _KIP_SEARCH_TTL_SEC:
            raw_cards = list(cached[1])

    if raw_cards is None:
        pt_low = str(property_type or "all").lower()
        category_paths: List[str] = []
        if any(k in pt_low for k in ("grundst", "plot", "land")):
            category_paths = [f"{base_path}/bauen/grundstuecke"]
        elif any(k in pt_low for k in ("mehrfamilien", "mfh", "einfamilien", "efh", "haus", "reihen", "doppel")):
            category_paths = [f"{base_path}/kaufen/haeuser"]
        elif any(k in pt_low for k in ("wohnung", "etw", "maisonette", "penthouse")):
            category_paths = [f"{base_path}/kaufen/eigentumswohnungen"]
        else:
            category_paths = [
                f"{base_path}/kaufen/eigentumswohnungen",
                f"{base_path}/kaufen/haeuser",
            ]

        collected: List[Dict[str, Any]] = []
        seen_card_urls = set()
        for cat_path in category_paths:
            cat_url = f"{KIP_BASE_URL}{cat_path}"
            try:
                resp = _kip_get(cat_url, timeout=10.0)
                if resp.status_code == 200:
                    for c in _extract_kip_cards(resp.text, cat_url):
                        u = c["portal_url"].rstrip("/")
                        if u not in seen_card_urls:
                            seen_card_urls.add(u)
                            collected.append(c)
            except Exception as err:
                logger.warning(f"KIP category fetch failed ({cat_url}): {err}")

        raw_cards = collected
        with _KIP_LOCK:
            if len(_KIP_SEARCH_CACHE) >= _KIP_CACHE_MAX:
                _KIP_SEARCH_CACHE.clear()
            _KIP_SEARCH_CACHE[cache_key] = (now_mono, list(raw_cards))

    # Filter cards against query, exclude_urls, and purchase price presence
    filtered_cards: List[Dict[str, Any]] = []
    q_low = str(query or "").strip().lower()
    for c in raw_cards:
        if c["portal_url"].rstrip("/") in exclude_set:
            continue
        if q_low:
            hay = f"{c.get('title', '')} {c.get('address', '')} {c.get('type_hint', '')}".lower()
            if q_low not in hay and q_low != city_clean.lower():
                continue
        if float(c.get("price") or 0.0) <= 0:
            continue
        filtered_cards.append(c)
        if len(filtered_cards) >= max_results:
            break

    if not filtered_cards:
        return []

    # Concurrently enrich cards with full expose details
    expose_map: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(fetch_kip_expose, c["portal_url"]): c["portal_url"] for c in filtered_cards}
        for fut, p_url in futs.items():
            try:
                res = fut.result()
                if res.get("success"):
                    expose_map[p_url] = res
            except Exception as exc:
                logger.debug(f"KIP expose enrichment failed for {p_url}: {exc}")

    deals: List[Dict[str, Any]] = []
    now_str = get_berlin_now_str()
    today_str = get_berlin_today_str()

    for c in filtered_cards:
        p_url = c["portal_url"]
        exp = expose_map.get(p_url, {})

        title = exp.get("title") or c.get("title") or "KIP Immobilienangebot"
        price = float(exp.get("price") or c.get("price") or 0.0)
        if price <= 0:
            continue

        sqm = float(exp.get("living_space") or c.get("living_space") or 0.0)
        land_area = float(exp.get("land_area") or c.get("land_area") or 0.0)
        rooms = float(exp.get("rooms") or c.get("rooms") or 2.0)
        year_built = int(exp.get("year_built") or 1980)
        condition = exp.get("condition") or "Gepflegt"
        deal_plz = exp.get("postal_code") or c.get("postal_code") or plz_clean
        deal_city = exp.get("city") or c.get("city") or city_clean or resolved_hint
        deal_addr = exp.get("address") or c.get("address") or f"{deal_plz} {deal_city}".strip()
        desc = exp.get("description") or ""
        prop_type, bldg_type = classify_property_type(
            title=title,
            type_hint=c.get("type_hint") or exp.get("property_type", ""),
            url=p_url,
            desc=desc,
        )

        geo_info = resolve_location_and_tax(postal_code=deal_plz, city=deal_city)
        deal_state = geo_info["state"]
        if not deal_plz and geo_info.get("postal_code"):
            deal_plz = geo_info["postal_code"]

        lat = exp.get("lat")
        lng = exp.get("lng")
        if lat is None or lng is None:
            lat, lng = resolve_city_coordinates(city=deal_city, postal_code=deal_plz, street=deal_addr)

        if city_clean or plz_clean:
            in_range, _ = is_within_search_radius(
                target_city=city_clean,
                target_postal_code=plz_clean,
                radius_km=radius_km,
                deal_city=deal_city,
                deal_postal_code=deal_plz,
                deal_lat=lat,
                deal_lng=lng,
            )
            if not in_range:
                continue

        eff_sqm = sqm if sqm > 0 else 65.0
        benchmark = evaluate_property_valuation(
            deal_city,
            eff_sqm,
            price,
            property_type=prop_type,
            postal_code=deal_plz,
            state=deal_state,
        )
        expected_rent_per_sqm = benchmark.get("expected_rent_per_sqm", 11.0)
        expected_rent = round(eff_sqm * expected_rent_per_sqm, 2) if (prop_type != "Grundstück" and sqm > 0) else 0.0
        gross_yield = round(((expected_rent * 12.0) / price) * 100.0, 2) if (price > 0 and expected_rent > 0) else 0.0

        comm_pct = exp.get("commission_percent")
        if comm_pct is None:
            comm_pct = c.get("commission_percent", 3.57)
        comm_pct = float(comm_pct)

        is_foreclosure = int(exp.get("is_foreclosure", 0))
        is_private = int(exp.get("is_private", 0) or (comm_pct == 0.0 and not is_foreclosure))
        current_rent = float(exp.get("current_rent") or 0.0)
        is_rented = int(exp.get("is_rented") or (current_rent > 0))
        hausgeld = float(exp.get("hausgeld") or 0.0)

        cf = calculate_cashflow(
            price=price,
            rent=expected_rent,
            city=deal_city,
            state=deal_state,
            postal_code=deal_plz,
            living_space=eff_sqm,
            commission_percent=comm_pct,
            additional_costs=max(50.0, round(hausgeld * 0.35, 2)) if hausgeld > 0 else 50.0,
        )
        monthly_cashflow = cf.get("monthly_cashflow", 0.0)

        gallery = exp.get("images") or ([c["thumb_url"]] if c.get("thumb_url") else [])
        img_url = gallery[0] if gallery else KIP_PLACEHOLDER_IMG

        tags = ["Live Scraped", "KIP", deal_state]
        if comm_pct == 0.0:
            tags.append("Provisionsfrei")
        if gross_yield >= 5.5:
            tags.append("Top-Rendite")
        if monthly_cashflow > 0:
            tags.append("Positiver Cashflow")

        deals.append({
            "title": title,
            "address": deal_addr,
            "postal_code": deal_plz,
            "city": deal_city,
            "state": deal_state,
            "country": "DE",
            "property_type": prop_type,
            "building_type": bldg_type,
            "rooms": rooms,
            "living_space": sqm,
            "land_area": land_area,
            "year_built": year_built,
            "condition": condition,
            "purchase_price": price,
            "original_price": price,
            "price_drop_amount": 0.0,
            "price_drop_percent": 0.0,
            "commission_percent": comm_pct,
            "current_rent": current_rent,
            "expected_rent": expected_rent,
            "gross_yield": gross_yield,
            "monthly_cashflow": monthly_cashflow,
            "market_value": benchmark.get("estimated_market_value", price),
            "market_value_per_sqm": benchmark.get("estimated_market_value_per_sqm", 2800.0),
            "market_deviation_percent": benchmark.get("market_deviation_percent", 0.0),
            "source_portal": "KIP",
            "portal_url": p_url,
            "source_portals": [{"portal": "KIP", "url": p_url, "price": price}],
            "image_url": img_url,
            "gallery_images": json.dumps(gallery, ensure_ascii=False),
            "days_online": 0,
            "first_seen_date": today_str,
            "is_private": is_private,
            "is_rented": is_rented,
            "is_foreclosure": is_foreclosure,
            "is_favorite": 0,
            "pipeline_stage": "merkliste" if gross_yield >= 5.0 else "neu",
            "tags": json.dumps(tags, ensure_ascii=False),
            "lat": lat,
            "lng": lng,
            "parcel_id": None,
            "parcel_area": land_area,
            "is_online": 1,
            "availability_status": "online",
            "status_message": "Live erreichbar & aktiv (KIP verifiziert)",
            "last_checked_at": now_str,
            "live_search_url": c.get("search_url") or f"{KIP_BASE_URL}{base_path}/kaufen",
            "description": desc,
        })

    return deals
