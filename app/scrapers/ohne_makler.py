"""
ohne-makler.net Scraper Engine for ImmoMetrica.
Queries commission-free listings directly via GeoDB autocomplete and LiveComponents HTMX search,
and parses full exposé pages including tables, prose sections, MapLibre coordinates, rent, Hausgeld, and HD galleries.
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
    is_valid_german_coord,
    parse_commission_percent,
    parse_german_float,
)
from app.valuation import evaluate_property_valuation

logger = logging.getLogger("immometrica.scraper.ohne_makler")

OM_BASE_URL = "https://www.ohne-makler.net"
OM_PLACEHOLDER_IMG = "https://images.unsplash.com/photo-1560448204-e02f11c3d0e2?w=800"
_OM_VALID_RADII = (0, 10, 25, 50, 100)

_OM_LOCK = threading.Lock()
_OM_SEARCH_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_OM_EXPOSE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_OM_SEARCH_TTL_SEC = 180.0
_OM_EXPOSE_TTL_SEC = 600.0
_OM_CACHE_MAX = 200


def reset_ohne_makler_state() -> None:
    """Clears in-memory ohne-makler.net caches."""
    with _OM_LOCK:
        _OM_SEARCH_CACHE.clear()
        _OM_EXPOSE_CACHE.clear()


def _map_om_radius(radius_km: int) -> int:
    for r in _OM_VALID_RADII:
        if int(radius_km or 0) <= r:
            return r
    return 100


def _map_om_object_class(property_type: str) -> str:
    pt = str(property_type or "all").lower().strip()
    if any(k in pt for k in ("grundst", "plot", "land")):
        return "GRND"
    if any(k in pt for k in ("mehrfamilien", "mfh", "zinshaus", "renditehaus", "einfamilien", "efh", "doppelhaus", "reihenhaus", "haus")):
        return "HAUS"
    if any(k in pt for k in ("wohnung", "etw", "maisonette", "penthouse")):
        return "WHNG"
    return ""


def _slugify_om(text: str) -> str:
    s = str(text or "").strip().lower()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "ss")):
        s = s.replace(a, b)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def _normalize_om_url(url_or_slug: str) -> str:
    raw = str(url_or_slug or "").strip()
    if not raw:
        return ""
    if raw.upper().startswith("OM-"):
        raw = raw[3:].strip()
    if re.fullmatch(r"[a-z0-9]{4,12}", raw, re.I):
        return f"{OM_BASE_URL}/immobilie/{raw.lower()}/"
    if raw.startswith("/"):
        return urllib.parse.urljoin(OM_BASE_URL, raw.split("?")[0].rstrip("/") + "/")
    parsed = urllib.parse.urlsplit(raw)
    path = parsed.path.rstrip("/") + "/"
    return urllib.parse.urlunsplit(("https", parsed.netloc.lower() or "www.ohne-makler.net", path, "", ""))


def _resolve_om_geodb(city: str = "", postal_code: Optional[str] = None) -> Optional[Dict[str, Any]]:
    plz_clean = re.sub(r"\D", "", str(postal_code or ""))[:5]
    city_clean = str(city or "").strip()
    term = plz_clean or city_clean
    if not term:
        return None
    try:
        resp = requests.get(
            f"{OM_BASE_URL}/geodb/cities/find/",
            params={"term": term, "format": "objects", "iso2": "DE"},
            headers=BROWSER_HEADERS,
            timeout=8.0,
        )
        if resp.status_code != 200:
            return None
        items = resp.json()
        if not isinstance(items, list) or not items:
            return None

        if plz_clean:
            for it in items:
                if it.get("model") == "ZIPCODE" and str(it.get("name") or "").strip() == plz_clean:
                    return it

        city_low = city_clean.lower()
        for it in items:
            if it.get("model") == "CITY" and str(it.get("name") or "").strip().lower() == city_low:
                return it
        for it in items:
            if it.get("model") == "CITY":
                return it
        return items[0]
    except Exception as exc:
        logger.debug(f"OM GeoDB lookup failed for '{term}': {exc}")
        return None


def _fetch_om_search_html(
    city: str = "",
    postal_code: Optional[str] = None,
    radius_km: int = 25,
    object_class: str = "",
) -> Tuple[str, str]:
    """
    Executes LiveComponents HTMX search on ohne-makler.net for any German city or PLZ.
    Falls back to regional URL path if LiveComponents cannot be invoked.
    Returns (html, canonical_search_url).
    """
    om_radius = _map_om_radius(radius_km)
    geo_obj = _resolve_om_geodb(city=city, postal_code=postal_code)

    sess = requests.Session()
    try:
        r0 = sess.get(f"{OM_BASE_URL}/immobilien/immobilie-kaufen/", headers=BROWSER_HEADERS, timeout=12.0)
        if r0.status_code == 200 and geo_obj:
            soup0 = BeautifulSoup(r0.text, "html.parser")
            form = soup0.find("form", id="search-form")
            hx_post = form.get("hx-post") if form else ""
            csrf_inp = soup0.find("input", {"name": "csrfmiddlewaretoken"})
            csrf = csrf_inp["value"] if (csrf_inp and csrf_inp.get("value")) else sess.cookies.get("csrftoken", "")
            if hx_post:
                label = str(geo_obj.get("finder_label") or geo_obj.get("name") or city or postal_code or "")
                post_headers = {
                    **BROWSER_HEADERS,
                    "HX-Request": "true",
                    "Referer": f"{OM_BASE_URL}/immobilien/immobilie-kaufen/",
                }
                if csrf:
                    post_headers["X-CSRFToken"] = csrf
                rp = sess.post(
                    urllib.parse.urljoin(OM_BASE_URL, hx_post),
                    data={
                        "geodb": json.dumps(geo_obj),
                        "geodb_raw": label,
                        "city_autocomplete": label,
                        "country": "DE",
                        "marketing_type": "SELL",
                        "object_class": object_class,
                        "radius": str(om_radius),
                    },
                    headers=post_headers,
                    timeout=15.0,
                )
                if rp.status_code == 200 and "/immobilie/" in rp.text:
                    push_url = f"{OM_BASE_URL}/immobilien/immobilie-kaufen/"
                    hx_trig = rp.headers.get("HX-Trigger") or ""
                    try:
                        trig_json = json.loads(hx_trig) if hx_trig else {}
                        rel_push = (trig_json.get("om:push-url") or {}).get("url")
                        if rel_push:
                            push_url = urllib.parse.urljoin(OM_BASE_URL, rel_push)
                    except Exception:
                        pass
                    return (rp.text, push_url)
    except Exception as exc:
        logger.warning(f"OM HTMX search failed for city='{city}', plz='{postal_code}': {exc}")

    # Direct regional URL fallback
    geo_info = resolve_location_and_tax(city=city, postal_code=postal_code)
    st_slug = _slugify_om(geo_info.get("state") or "")
    ct_slug = _slugify_om(city or "")
    if st_slug and ct_slug:
        fallback_url = f"{OM_BASE_URL}/immobilien/immobilie-kaufen/{st_slug}/{ct_slug}/?radius={om_radius}"
        try:
            rf = requests.get(fallback_url, headers=BROWSER_HEADERS, timeout=12.0)
            if rf.status_code == 200:
                return (rf.text, rf.url)
        except Exception:
            pass
    return ("", f"{OM_BASE_URL}/immobilien/immobilie-kaufen/")


def _extract_om_cards(html: str, search_url: str) -> List[Dict[str, Any]]:
    """Extracts listing card summaries from ohne-makler.net HTML search results."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    cards: List[Dict[str, Any]] = []
    seen_slugs = set()

    for a in soup.find_all("a", href=re.compile(r"^/immobilie/([a-z0-9]+)/$")):
        href = a.get("href") or ""
        m_slug = re.fullmatch(r"/immobilie/([a-z0-9]+)/", href)
        if not m_slug or m_slug.group(1) in ("list",):
            continue
        slug = m_slug.group(1)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)

        # Walk up minimally inside a single card
        card = a
        for _ in range(4):
            if card.parent and card.parent.name in ("div", "li", "article"):
                links_in_parent = card.parent.find_all("a", href=re.compile(r"^/immobilie/[a-z0-9]+/$"))
                hrefs = {l.get("href") for l in links_in_parent}
                if len(hrefs) == 1 and len(str(card.parent)) < 8000:
                    card = card.parent
                else:
                    break

        card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
        m_price = re.search(r"(\d[\d\.]*(?:,\d{1,2})?)\s*€", card_text)
        price = parse_german_float(m_price.group(1)) if m_price else 0.0
        m_sqm = re.search(r"(\d[\d\.]*(?:,\d+)?)\s*m²", card_text)
        sqm = parse_german_float(m_sqm.group(1)) if m_sqm else 0.0
        m_loc = re.search(r"\b(\d{5})\s+([A-ZÄÖÜ][A-Za-zäöüß\-\.\s]{1,35})", card_text)
        plz = m_loc.group(1).strip() if m_loc else ""
        card_city = re.sub(r"\s*\(.*$", "", m_loc.group(2)).strip(" ,-") if m_loc else ""

        thumb = ""
        for img in card.find_all("img"):
            src = (img.get("src") or img.get("data-src") or "").strip()
            if "media.ohne-makler.net" in src:
                thumb = src
                break

        cards.append({
            "slug": slug,
            "portal_url": f"{OM_BASE_URL}/immobilie/{slug}/",
            "title": re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:180],
            "price": price,
            "living_space": sqm,
            "postal_code": plz,
            "city": card_city,
            "thumb_url": thumb,
            "search_url": search_url,
            "card_text": card_text,
        })

    return cards


def fetch_ohne_makler_expose(url_or_slug: str) -> Dict[str, Any]:
    """
    Fetches and parses a complete single property exposé from ohne-makler.net.
    Extracts structured table fields, prose sections, MapLibre coordinates, rent, Hausgeld, and HD gallery URLs.
    """
    url = _normalize_om_url(url_or_slug)
    if not url:
        return {"success": False, "status_code": 400, "error": "Leere ohne-makler.net URL"}

    try:
        url = validate_external_url(url)
    except ValueError as err:
        return {"success": False, "status_code": 400, "error": str(err)}

    now_mono = time.time()
    with _OM_LOCK:
        cached = _OM_EXPOSE_CACHE.get(url)
        if cached and (now_mono - cached[0]) < _OM_EXPOSE_TTL_SEC:
            return dict(cached[1])

    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=12.0, allow_redirects=True)
    except Exception as exc:
        return {"success": False, "status_code": 503, "error": f"ohne-makler.net nicht erreichbar: {exc}"}

    if resp.status_code in (404, 410):
        return {
            "success": False,
            "status_code": resp.status_code,
            "error": "ohne-makler.net Inserat nicht gefunden oder bereits offline.",
        }

    final_path = urllib.parse.urlsplit(resp.url).path.lower()
    if "/immobilie/" not in final_path or "/immobilie/list" in final_path:
        return {
            "success": False,
            "status_code": 410,
            "error": "Inserat wurde deaktiviert (Weiterleitung auf Übersichtsseite).",
        }

    soup = BeautifulSoup(resp.text, "html.parser")
    h1 = soup.find("h1")
    title = re.sub(r"\s+", " ", h1.get_text(" ", strip=True)) if h1 else ""

    # 1. Extract structured table rows (Objekt-Nr, Objektart, Aktuelle Nutzung, Kaufpreis, Hausgeld, Baujahr, etc.)
    details: Dict[str, str] = {}
    for tr in soup.find_all("tr"):
        cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
        if len(cells) >= 2 and cells[0] and cells[1] and len(cells[0]) <= 60:
            details[cells[0].rstrip(":")] = cells[1]

    # 2. Extract address block cleanly from the location anchor right under H1 ("Straße Nr, 45277 Essen (Stadtteil) – Bundesland")
    address = ""
    postal_code = ""
    city = ""
    top_txt = ""
    if h1:
        addr_anchor = h1.find_next_sibling("a", href="#ort") or soup.select_one("a[href='#ort']")
        addr_raw = re.sub(r"\s+", " ", addr_anchor.get_text(" ", strip=True)) if addr_anchor else ""
        top_box = h1.find_parent("div")
        for _ in range(3):
            if top_box and top_box.find_parent("div") and len(top_box.get_text(" ", strip=True)) < 250:
                top_box = top_box.find_parent("div")
        top_txt = re.sub(r"\s+", " ", top_box.get_text(" ", strip=True)) if top_box else ""
        addr_probe = addr_raw or top_txt
        m_addr = re.search(
            r"(?:(?P<street>[^,\n]{3,80}),\s*)?(?P<plz>\d{5})\s+(?P<city>[A-ZÄÖÜ][A-Za-zäöüß\-\.\s]{1,40}?)(?:\s*\((?P<district>[^)]+)\))?(?:\s*[–-]\s*[A-ZÄÖÜ][A-Za-zäöüß\-]+|\s*(?:\d[\d\.]*\s*€|$))",
            addr_probe,
        )
        if m_addr:
            postal_code = m_addr.group("plz").strip()
            city = re.sub(r"\s+", " ", m_addr.group("city")).strip(" ,-")
            st = (m_addr.group("street") or "").strip(" ,-")
            if st and title.lower() not in st.lower() and not any(bad in st.lower() for bad in ("exposé", "drucken", "merken", "teilen")):
                address = f"{st}, {postal_code} {city}"
            else:
                address = f"{postal_code} {city}"

    # Fallback PLZ/city from page <title> or body
    if not city:
        pt = soup.title.string if soup.title and soup.title.string else ""
        if " - " in pt:
            city = pt.split(" - ")[-1].strip()
        m_plz2 = re.search(r"\b(\d{5})\s+([A-ZÄÖÜ][A-Za-zäöüß\-]{2,35})", soup.get_text(" ", strip=True)[:3500])
        if m_plz2:
            postal_code = postal_code or m_plz2.group(1)
            city = city or m_plz2.group(2)

    # 3. Highlight KPI badges near H1 (Wohnfläche, Zimmer, Grundstücksfläche, Kaufpreis)
    def _extract_badge_metric(label_name: str) -> float:
        lbl = soup.find(string=re.compile(rf"^\s*{re.escape(label_name)}\s*$", re.I))
        if lbl and lbl.parent and lbl.parent.parent:
            txt = lbl.parent.parent.get_text(" ", strip=True)
            return parse_german_float(txt)
        return 0.0

    price = 0.0
    for k, v in details.items():
        kl = k.lower()
        if kl == "kaufpreis":
            price = parse_german_float(v)
            break
    if price <= 0:
        m_p_top = re.search(r"(\d[\d\.]*(?:,\d{1,2})?)\s*€", top_txt if h1 else "")
        if m_p_top:
            price = parse_german_float(m_p_top.group(1))
    if price <= 0:
        price = _extract_badge_metric("Kaufpreis")

    sqm = _extract_badge_metric("Wohnfläche")
    rooms = _extract_badge_metric("Zimmer")
    land_area = _extract_badge_metric("Grundstücksfläche")

    year_built = 0
    hausgeld = 0.0
    condition = "Gepflegt"
    type_hint = f"{details.get('Objektart', '')} {details.get('Objekttyp', '')}".strip()
    comm_raw = ""

    for k, v in details.items():
        kl = k.lower()
        if "baujahr" in kl and year_built <= 0:
            m_yb = re.search(r"\b(18\d{2}|19\d{2}|20[0-2]\d)\b", v)
            if m_yb:
                year_built = int(m_yb.group(1))
        elif "hausgeld" in kl and hausgeld <= 0:
            hausgeld = parse_german_float(v)
        elif "zustand" in kl:
            condition = v
        elif "wohnfläche" in kl and sqm <= 0:
            sqm = parse_german_float(v)
        elif "grundstück" in kl and land_area <= 0:
            land_area = parse_german_float(v)
        elif "zimmer" in kl and "schlaf" not in kl and "bade" not in kl and rooms <= 0:
            rooms = parse_german_float(v)
        elif "provision" in kl and not comm_raw:
            comm_raw = v

    # 4. Coordinates from MapLibre marker script (`setLngLat([lon, lat])`)
    lat: Optional[float] = None
    lng: Optional[float] = None
    m_coord = re.search(r"setLngLat\(\[\s*([+-]?\d+\.\d+)\s*,\s*([+-]?\d+\.\d+)\s*\]\)", resp.text)
    if m_coord:
        try:
            ln_c = float(m_coord.group(1))
            la_c = float(m_coord.group(2))
            if is_valid_german_coord(la_c, ln_c):
                lat, lng = round(la_c, 6), round(ln_c, 6)
        except ValueError:
            pass
    if lat is None or lng is None:
        lat, lng = resolve_city_coordinates(city=city, postal_code=postal_code, street=address)

    # 5. Extract clean exposé prose without POI spam or footer blocks
    desc_parts: List[str] = []
    seen_chunks = set()

    for prose_el in soup.select("div.prose"):
        t = re.sub(r"\s+", " ", prose_el.get_text(" ", strip=True)).strip()
        low_t = t.lower()
        if len(t) < 25:
            continue
        if any(skip in low_t for skip in ("nach § 7 uwg", "makleranfragen unerwünscht", "notar und grundbuch wurden berechnet", "ohne-makler magazin")):
            continue
        if t not in seen_chunks:
            seen_chunks.add(t)
            desc_parts.append(t)

    # Also grab heading sections (Angaben zur Ausstattung, Lage, Sonstiges) cleanly if prose missed any
    for heading in soup.find_all(["h2", "h3"]):
        ht = heading.get_text(" ", strip=True)
        if ht not in ("Angaben zur Ausstattung", "Lage", "Sonstiges", "Objektbeschreibung"):
            continue
        header_wrap = heading.find_parent("div")
        parent_block = header_wrap.find_parent("div") if header_wrap else None
        if not parent_block:
            continue
        # Collect text from sibling blocks inside parent_block skipping Lage-Check & Themenportale
        lines: List[str] = []
        for child in parent_block.find_all(["p", "li", "div"], recursive=False):
            ct = re.sub(r"\s+", " ", child.get_text(" ", strip=True))
            if not ct or ct == ht or len(ct) < 10:
                continue
            low_c = ct.lower()
            if any(stop in low_c for stop in ("lage-check", "orte in der nähe", "themenportale", "ähnliche immobilien", "makleranfragen unerwünscht")):
                continue
            lines.append(ct)
        sec_body = "\n".join(lines).strip()
        if sec_body and sec_body not in seen_chunks and not any(sec_body[:80] in p for p in desc_parts):
            seen_chunks.add(sec_body)
            desc_parts.append(f"{ht}:\n{sec_body}")

    # Append compact structured summary so AI audit has every key field verbatim
    if details:
        kv_summary = "\n".join(f"- {k}: {v}" for k, v in details.items() if k not in ("Objekt-Nr",))
        if kv_summary:
            desc_parts.append(f"Eckdaten laut Exposé:\n{kv_summary}")

    full_desc = "\n\n".join(desc_parts).strip()

    # 6. Commission (0% standard on ohne-makler.net unless explicitly stated otherwise) & Rent
    comm_pct = parse_commission_percent(comm_raw, default=0.0) if comm_raw else 0.0
    is_private = 1
    current_rent, is_rented = extract_rent_info_from_text(full_desc, details)

    # 7. High-res gallery images (deduplicated by media key so 488px thumbnails don't duplicate 1920px HD photos)
    gallery_by_key: Dict[str, str] = {}
    for img in soup.find_all(["img", "a"]):
        for attr in ("src", "data-src", "href"):
            val = (img.get(attr) or "").strip()
            if "media.ohne-makler.net" not in val:
                continue
            if any(skip in val.lower() for skip in ("logo", "static/maplibre", "icon")):
                continue
            # S3 key sits at end of path before ?sig=...
            path_part = urllib.parse.urlsplit(val).path
            media_key = path_part.split("/")[-1]
            if not media_key:
                continue
            prev = gallery_by_key.get(media_key)
            if not prev or ("1920:1080" in val and "1920:1080" not in prev):
                gallery_by_key[media_key] = val

    gallery_images = list(gallery_by_key.values())[:20]
    prop_type, bldg_type = classify_property_type(title=title, type_hint=type_hint, url=url, desc=full_desc)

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
        "address": address or f"{postal_code} {city}".strip(),
        "lat": lat,
        "lng": lng,
        "description": full_desc,
        "details": details,
        "images": gallery_images,
        "image_url": gallery_images[0] if gallery_images else "",
        "commission_percent": comm_pct,
        "current_rent": current_rent,
        "is_rented": is_rented,
        "is_private": is_private,
        "is_foreclosure": 0,
        "hausgeld": hausgeld,
    }

    with _OM_LOCK:
        if len(_OM_EXPOSE_CACHE) >= _OM_CACHE_MAX:
            _OM_EXPOSE_CACHE.clear()
        _OM_EXPOSE_CACHE[url] = (now_mono, dict(result))

    return result


def search_ohne_makler_deals(
    city: str,
    query: str = "",
    max_results: int = 20,
    exclude_urls: Optional[Any] = None,
    postal_code: Optional[str] = None,
    radius_km: int = 25,
    property_type: str = "all",
) -> List[Dict[str, Any]]:
    """
    Searches ohne-makler.net for commission-free listings around a German city/PLZ,
    enriches candidates with full exposé data & HD galleries concurrently,
    and returns normalized ImmoMetrica deal records.
    """
    plz_clean = re.sub(r"\D", "", str(postal_code or ""))[:5]
    city_clean = str(city or "").strip()
    obj_class = _map_om_object_class(property_type)
    om_radius = _map_om_radius(radius_km)
    cache_key = f"{city_clean.lower()}|{plz_clean}|{om_radius}|{obj_class}|{query.lower()}|{max_results}"

    exclude_set = {_normalize_om_url(u) for u in exclude_urls} if exclude_urls else set()

    now_mono = time.time()
    raw_cards: Optional[List[Dict[str, Any]]] = None
    with _OM_LOCK:
        cached = _OM_SEARCH_CACHE.get(cache_key)
        if cached and (now_mono - cached[0]) < _OM_SEARCH_TTL_SEC:
            raw_cards = list(cached[1])

    if raw_cards is None:
        html, search_url = _fetch_om_search_html(
            city=city_clean,
            postal_code=plz_clean,
            radius_km=om_radius,
            object_class=obj_class,
        )
        raw_cards = _extract_om_cards(html, search_url)
        with _OM_LOCK:
            if len(_OM_SEARCH_CACHE) >= _OM_CACHE_MAX:
                _OM_SEARCH_CACHE.clear()
            _OM_SEARCH_CACHE[cache_key] = (now_mono, list(raw_cards))

    q_low = str(query or "").strip().lower()
    filtered_cards: List[Dict[str, Any]] = []
    for c in raw_cards:
        norm_u = _normalize_om_url(c["portal_url"])
        if norm_u in exclude_set:
            continue
        if q_low and q_low != city_clean.lower():
            if q_low not in (c.get("card_text") or "").lower():
                continue
        if float(c.get("price") or 0.0) <= 0:
            continue
        filtered_cards.append(c)
        if len(filtered_cards) >= max_results:
            break

    if not filtered_cards:
        return []

    expose_map: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(fetch_ohne_makler_expose, c["portal_url"]): c["portal_url"] for c in filtered_cards}
        for fut, p_url in futs.items():
            try:
                res = fut.result()
                if res.get("success"):
                    expose_map[p_url] = res
            except Exception as exc:
                logger.debug(f"OM expose enrichment failed for {p_url}: {exc}")

    deals: List[Dict[str, Any]] = []
    now_str = get_berlin_now_str()
    today_str = get_berlin_today_str()

    for c in filtered_cards:
        p_url = c["portal_url"]
        exp = expose_map.get(p_url, {})

        title = exp.get("title") or c.get("title") or "ohne-makler.net Angebot"
        price = float(exp.get("price") or c.get("price") or 0.0)
        if price <= 0:
            continue

        sqm = float(exp.get("living_space") or c.get("living_space") or 0.0)
        land_area = float(exp.get("land_area") or 0.0)
        rooms = float(exp.get("rooms") or 2.0)
        year_built = int(exp.get("year_built") or 1980)
        condition = exp.get("condition") or "Gepflegt"
        deal_plz = exp.get("postal_code") or c.get("postal_code") or plz_clean
        deal_city = exp.get("city") or c.get("city") or city_clean
        deal_addr = exp.get("address") or f"{deal_plz} {deal_city}".strip()
        desc = exp.get("description") or ""
        prop_type, bldg_type = classify_property_type(
            title=title,
            type_hint=(exp.get("details") or {}).get("Objekttyp", ""),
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

        comm_pct = float(exp.get("commission_percent", 0.0))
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
        img_url = gallery[0] if gallery else OM_PLACEHOLDER_IMG

        tags = ["Live Scraped", "ohne-makler.net", deal_state]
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
            "source_portal": "ohne-makler.net",
            "portal_url": p_url,
            "source_portals": [{"portal": "ohne-makler.net", "url": p_url, "price": price}],
            "image_url": img_url,
            "gallery_images": json.dumps(gallery, ensure_ascii=False),
            "days_online": 1,
            "first_seen_date": today_str,
            "is_private": 1,
            "is_rented": is_rented,
            "is_foreclosure": 0,
            "is_favorite": 0,
            "pipeline_stage": "merkliste" if gross_yield >= 5.0 else "neu",
            "tags": json.dumps(tags, ensure_ascii=False),
            "lat": lat,
            "lng": lng,
            "parcel_id": None,
            "parcel_area": land_area,
            "is_online": 1,
            "availability_status": "online",
            "status_message": "Live erreichbar & aktiv (ohne-makler.net verifiziert)",
            "last_checked_at": now_str,
            "live_search_url": c.get("search_url") or f"{OM_BASE_URL}/immobilien/immobilie-kaufen/",
            "description": desc,
        })

    return deals
