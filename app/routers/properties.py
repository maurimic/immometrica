from fastapi import APIRouter, Query, HTTPException, Body, Request, BackgroundTasks
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
import json
import logging
import os
import re
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from app.database import get_connection, get_system_setting
from app.datetime_utils import apply_dynamic_days_online, get_berlin_now

logger = logging.getLogger("immometrica.properties")
from app.calculator import calculate_cashflow
from app.valuation import evaluate_property_valuation, get_city_benchmark
from app.availability import check_portal_url_live
from app.ai_analyst import (
    generate_ai_due_diligence_report,
    reconcile_capex_with_images,
    build_missing_documents_request,
    build_property_ai_dossier,
    answer_property_followup_question,
)
from app.image_analyst import analyze_property_images, refine_photo_tag, sanitize_image_report_tags
from app.geo_resolver import resolve_city_coordinates, ensure_distinct_coord, _match_city_coord
from app.location_analyst import check_address_is_exact, analyze_property_location_and_pois, clean_real_estate_address

router = APIRouter(prefix="/api/properties", tags=["properties"])


def _resolve_updated_geo(
    cursor,
    prop_id: int,
    cur_lat: Optional[float],
    cur_lng: Optional[float],
    cur_address: Optional[str],
    cur_plz: Optional[str],
    cur_city: Optional[str],
    live_res: Optional[Dict[str, Any]] = None,
    occupied_set: Optional[set] = None,
):
    """
    Liefert aktualisierte (lat, lng, address, postal_code):
    Bevorzugt verifizierte Straßenkoordinaten (Nominatim/Photon) vor groben Stadtteil-Centroiden,
    übernimmt echte Portal-Kartenkoordinaten bei bekannten Straßen
    und korrigiert veraltete Grob-PLZ-Koordinaten.
    """
    if occupied_set is None:
        cursor.execute(
            "SELECT id, lat, lng FROM properties WHERE id != ? AND lat IS NOT NULL AND lng IS NOT NULL",
            (prop_id,),
        )
        occupied_set = {(round(float(r[1]), 4), round(float(r[2]), 4)) for r in cursor.fetchall()}

    live_res = live_res or {}
    plz_val = live_res.get("postal_code") or cur_plz or ""
    city_val = cur_city or ""

    new_addr = clean_real_estate_address(cur_address, city=city_val, postal_code=plz_val)
    if live_res.get("street_address"):
        st = clean_real_estate_address(str(live_res["street_address"]), city=city_val, postal_code=plz_val)
        st_exact, st_prec = check_address_is_exact(st, city=city_val)
        cur_exact, cur_prec = check_address_is_exact(new_addr, city=city_val)
        if st and st_prec in ["EXACT_STREET_AND_NUMBER", "PROBABLE_EXACT", "STREET_ONLY_NO_NUMBER"]:
            if not new_addr or (st_exact and not cur_exact) or cur_prec == "DISTRICT_OR_CITY_ONLY":
                new_addr = f"{st}, {plz_val} {city_val}".strip(" ,")

    # If new_addr contains a 5-digit German postal code, adopt it as authoritative
    m_plz = re.search(r"\b(\d{5})\b", new_addr)
    if m_plz:
        plz_val = m_plz.group(1)

    _, prec_type = check_address_is_exact(new_addr, city=city_val)
    is_street_known = prec_type in ["EXACT_STREET_AND_NUMBER", "PROBABLE_EXACT", "STREET_ONLY_NO_NUMBER"]

    # If the street is known (from exposé or portal):
    # ALWAYS resolve and prefer the exact street coordinates!
    if is_street_known and (plz_val or city_val):
        street_lat, street_lng = resolve_city_coordinates(
            city=city_val, postal_code=plz_val, street=new_addr, index=prop_id, allow_geocoder=True
        )
        if street_lat is not None and street_lng is not None:
            # If the portal provided an exact verified street address with coordinates, keep portal coords;
            # otherwise (e.g. Kleinanzeigen approximate district centroid), use the street coordinates!
            portal_has_street = bool(live_res.get("street_address") and check_address_is_exact(str(live_res["street_address"]), city=city_val)[0])
            if portal_has_street and live_res.get("lat") is not None and live_res.get("lng") is not None:
                lat_u, lng_u = ensure_distinct_coord(float(live_res["lat"]), float(live_res["lng"]), occupied_set, seed=prop_id)
                return lat_u, lng_u, new_addr, plz_val
            lat_u, lng_u = ensure_distinct_coord(street_lat, street_lng, occupied_set, seed=prop_id)
            return lat_u, lng_u, new_addr, plz_val

    # If no street is known (district / city only):
    # 1. Use portal coordinates if available
    if live_res.get("lat") is not None and live_res.get("lng") is not None:
        lat_u, lng_u = ensure_distinct_coord(float(live_res["lat"]), float(live_res["lng"]), occupied_set, seed=prop_id)
        return lat_u, lng_u, new_addr, plz_val

    # 2. Check if existing coordinates are reasonable
    if cur_lat is not None and cur_lng is not None and (plz_val or city_val):
        expected_lat, expected_lng = resolve_city_coordinates(
            city=city_val, postal_code=plz_val, street=new_addr, index=prop_id, allow_geocoder=True
        )
        # Check if cur_lat/cur_lng is just the generic city centroid while expected is a specific district or street
        city_coords = _match_city_coord(city_val.strip().lower())
        is_cur_generic_city = False
        if city_coords:
            c_lat, c_lng = city_coords
            if abs(float(cur_lat) - c_lat) < 0.005 and abs(float(cur_lng) - c_lng) < 0.005:
                is_cur_generic_city = True

        if not is_cur_generic_city and abs(float(cur_lat) - expected_lat) <= 0.05 and abs(float(cur_lng) - expected_lng) <= 0.07:
            kept_lat, kept_lng = float(cur_lat), float(cur_lng)
            if occupied_set is not None:
                occupied_set.add((round(kept_lat, 4), round(kept_lng, 4)))
            return kept_lat, kept_lng, new_addr, plz_val
        lat_u, lng_u = ensure_distinct_coord(expected_lat, expected_lng, occupied_set, seed=prop_id)
        return lat_u, lng_u, new_addr, plz_val

    expected_lat, expected_lng = resolve_city_coordinates(
        city=city_val, postal_code=plz_val, street=new_addr, index=prop_id, allow_geocoder=True
    )
    lat_u, lng_u = ensure_distinct_coord(expected_lat, expected_lng, occupied_set, seed=prop_id)
    return lat_u, lng_u, new_addr, plz_val

def extract_clean_listing_title(
    url: str,
    raw_title: str = "",
    description: str = "",
    city: str = "",
    rooms: float = 2.0,
    sqm: float = 60.0
) -> str:
    """
    Ensures properties NEVER have generic placeholder titles like 'Importiertes Inserat' or 'Beschreibung'.
    Extracts slug from URL, parses description, or constructs a crisp German real estate headline.
    """
    clean_t = (raw_title or "").strip()
    generic_placeholders = [
        "importiertes inserat", "inserat", "beschreibung", "expose",
        "kleinanzeigen inserat", "immowelt angebot", "immoscout inserat"
    ]
    if clean_t and clean_t.lower() not in generic_placeholders and len(clean_t) >= 6:
        return clean_t

    # 1. Try extracting slug from URL
    m = re.search(r"/(?:s-anzeige|expose)/([a-zA-Z0-9äöüÄÖÜß\-]+)(?:/\d+)?", url or "")
    if m:
        slug = m.group(1).strip("-")
        # Check if slug is just a GUID or hex
        if len(slug) > 8 and not re.match(r"^[a-f0-9\-]+$", slug, re.IGNORECASE):
            slug = slug.replace("-fuer-", "-für-").replace("-koerne", "-körne").replace("-rendit", "-rendite")
            words = [
                w.capitalize() if w.lower() not in ['zu', 'in', 'im', 'am', 'für', 'und', 'mit', 'nahe', 'der', 'die', 'das', 'den', 'vom', 'von'] else w.lower() 
                for w in slug.split('-') if w
            ]
            slug_title = " ".join(words)
            slug_title = re.sub(r"\b1 Zimmer\b", "1-Zimmer", slug_title, flags=re.IGNORECASE)
            slug_title = re.sub(r"\b2 Zimmer\b", "2-Zimmer", slug_title, flags=re.IGNORECASE)
            slug_title = re.sub(r"\b3 Zimmer\b", "3-Zimmer", slug_title, flags=re.IGNORECASE)
            slug_title = re.sub(r"\bTop Rendite\b", "Top-Rendite", slug_title, flags=re.IGNORECASE)
            if len(slug_title) >= 10:
                return slug_title[:100]

    # 2. Try extracting first meaningful sentence or headline from description
    if description:
        lines = [line.strip() for line in description.split("\n") if len(line.strip()) >= 15]
        for line in lines:
            if line.lower() in ["**beschreibung**", "beschreibung:", "objektbeschreibung", "beschreibung"]:
                continue
            cleaned_line = re.sub(r"^[\*\#\-\s]+", "", line).strip()
            if len(cleaned_line) >= 15 and not cleaned_line.lower().startswith("hallo") and not cleaned_line.lower().startswith("bitte "):
                return cleaned_line[:100]

    # 3. Construct professional title from location and size
    loc_part = f" in {city.strip()}" if city and city.strip() else ""
    room_str = f"{rooms:.0f}" if float(rooms or 2.0).is_integer() else f"{rooms:.1f}"
    sqm_str = f" ({sqm:.0f} m²)" if sqm and float(sqm) > 0 else ""
    return f"Gepflegte {room_str}-Zimmer-Wohnung{loc_part}{sqm_str}"

@router.get("")
def list_properties(
    q: Optional[str] = None,
    city: Optional[str] = None,
    state: Optional[str] = None,
    property_type: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    min_yield: Optional[float] = None,
    yield_basis: str = Query("any", description="Yield filter basis: 'any' (Ist oder Mietspiegel-Potenzial), 'actual' (nur Ist-Rendite), 'potential' (nur Mietspiegel/Soll)"),
    min_cashflow: Optional[float] = None,
    positive_cashflow: Optional[bool] = None,
    undervalued_only: Optional[bool] = None,
    foreclosure_only: Optional[bool] = None,
    private_only: Optional[bool] = None,
    online_only: Optional[bool] = None,
    sort_by: str = "gross_yield",
    sort_order: str = "desc"
):
    conn = get_connection()
    cursor = conn.cursor()

    conditions = ["1=1"]
    params = []

    if q:
        conditions.append("(title LIKE ? OR address LIKE ? OR city LIKE ? OR postal_code LIKE ?)")
        wildcard = f"%{q}%"
        params.extend([wildcard, wildcard, wildcard, wildcard])

    if city:
        conditions.append("city LIKE ?")
        params.append(f"%{city}%")

    if state:
        conditions.append("state = ?")
        params.append(state)

    if property_type and property_type != "all":
        conditions.append("property_type = ?")
        params.append(property_type)

    if min_price is not None:
        conditions.append("purchase_price >= ?")
        params.append(min_price)

    if max_price is not None:
        conditions.append("purchase_price <= ?")
        params.append(max_price)

    if min_yield is not None:
        actual_yield_sql = (
            "CASE "
            "WHEN is_rented = 1 AND current_rent > 0 THEN ((current_rent * 12.0 / NULLIF(purchase_price, 0)) * 100.0) "
            "WHEN is_rented = 1 AND gross_yield > 0 AND (expected_rent <= 0 OR ABS(gross_yield - ((expected_rent * 12.0 / NULLIF(purchase_price, 0)) * 100.0)) > 0.05) THEN gross_yield "
            "ELSE 0.0 END"
        )
        if yield_basis == "actual":
            conditions.append(f"{actual_yield_sql} >= ?")
            params.append(min_yield)
        elif yield_basis == "potential":
            conditions.append("((expected_rent * 12.0 / NULLIF(purchase_price, 0)) * 100.0) >= ?")
            params.append(min_yield)
        else:  # "any" (Standard: Entweder aktuelle Ist-Rendite ODER Mietspiegel-Potenzial)
            conditions.append("(gross_yield >= ? OR ((expected_rent * 12.0 / NULLIF(purchase_price, 0)) * 100.0) >= ?)")
            params.extend([min_yield, min_yield])

    if min_cashflow is not None:
        conditions.append("monthly_cashflow >= ?")
        params.append(min_cashflow)

    if positive_cashflow:
        conditions.append("monthly_cashflow >= 0")

    if undervalued_only:
        conditions.append("market_deviation_percent < -5")

    if foreclosure_only:
        conditions.append("is_foreclosure = 1")

    if private_only:
        conditions.append("is_private = 1")

    if online_only:
        conditions.append("is_online = 1")

    allowed_sorts = {
        "gross_yield": "gross_yield",
        "potential_yield": "((expected_rent * 12.0 / NULLIF(purchase_price, 0)) * 100.0)",
        "monthly_cashflow": "monthly_cashflow",
        "purchase_price": "purchase_price",
        "living_space": "living_space",
        "price_per_sqm": "purchase_price / NULLIF(living_space, 0)",
        "days_online": "days_online",
        "market_deviation": "market_deviation_percent"
    }

    sort_column = allowed_sorts.get(sort_by, "gross_yield")
    direction = "ASC" if sort_order.lower() == "asc" else "DESC"

    query = f"""
    SELECT * FROM properties 
    WHERE {' AND '.join(conditions)}
    ORDER BY {sort_column} {direction}
    """

    try:
        cursor.execute(query, params)
        rows = cursor.fetchall()
    finally:
        conn.close()

    berlin_today = get_berlin_now().date()
    results = []
    for r in rows:
        d = apply_dynamic_days_online(dict(r), reference_date=berlin_today)
        exp_r = float(d.get("expected_rent") or 0.0)
        p_price = float(d.get("purchase_price") or 0.0)
        d["potential_gross_yield"] = round((exp_r * 12.0 / p_price) * 100.0, 2) if p_price > 0 else 0.0
        try:
            d["tags"] = json.loads(d.get("tags") or "[]")
        except Exception:
            d["tags"] = []
        if d.get("ai_analysis"):
            try:
                d["ai_analysis"] = json.loads(d["ai_analysis"])
            except Exception:
                pass
        if d.get("image_analysis"):
            try:
                d["image_analysis"] = json.loads(d["image_analysis"])
            except Exception:
                pass
        if d.get("gallery_images"):
            try:
                d["gallery_images"] = json.loads(d["gallery_images"])
            except Exception:
                d["gallery_images"] = []
        results.append(d)

    if sort_by == "days_online":
        results.sort(key=lambda item: item["days_online"], reverse=(direction == "DESC"))

    return {
        "total": len(results),
        "properties": results
    }

@router.get("/by-url")
def get_property_by_url(url: str = Query(...)):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM properties WHERE portal_url = ?", (url,))
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Property not found for URL")
    return get_property(row[0])


@router.get("/zvg-view")
def view_zvg_notice(
    zvg_id: str = Query(...),
    land_abk: str = Query(...),
):
    """Render official ZVG notice server-side with required Referer and rewritten PDF links."""
    from app.scrapers.zvg import build_zvg_viewer_html, fetch_zvg_detail_html, validate_zvg_params

    try:
        z_clean, l_clean, _ = validate_zvg_params(zvg_id, land_abk)
        raw_html = fetch_zvg_detail_html(z_clean, l_clean)
        safe_html = build_zvg_viewer_html(raw_html, z_clean, l_clean)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return HTMLResponse(
        content=safe_html,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data: https://www.zvg-portal.de; base-uri 'none';",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/zvg-attachment")
def download_zvg_attachment(
    zvg_id: str = Query(...),
    land_abk: str = Query(...),
    file_id: str = Query(...),
):
    """Proxy official ZVG attachment PDFs with required Referer header."""
    from app.scrapers.zvg import fetch_zvg_attachment_bytes

    try:
        content, media_type, filename = fetch_zvg_attachment_bytes(zvg_id, land_abk, file_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/zvg-photo")
def get_cached_zvg_photo(
    zvg_id: str = Query(...),
    name: str = Query(...),
):
    """Serve an extracted image from a cached ZVG Gutachten PDF safely."""
    from app.scrapers.zvg_pdf import _DIGITS_RE, _IMAGE_NAME_RE, resolve_cached_zvg_photo_path

    if not _DIGITS_RE.fullmatch(str(zvg_id or "").strip()) or not _IMAGE_NAME_RE.fullmatch(str(name or "").strip()):
        raise HTTPException(status_code=400, detail="Ungültige Bildparameter")

    path = resolve_cached_zvg_photo_path(zvg_id, name)
    if not path:
        raise HTTPException(status_code=404, detail="ZVG-Bild nicht gefunden")

    with open(path, "rb") as f:
        raw = f.read()
    return Response(content=raw, media_type="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})


def resolve_active_audit_api_key(
    payload: Optional[Dict[str, Any]] = None,
    request: Optional[Request] = None,
) -> Optional[str]:
    """
    Resolve the currently active API key identically to KI-Audit:
    payload override -> X-Gemini-API-Key header -> active_ai_provider setting -> DB keys -> env.
    """
    api_key = None
    if payload and isinstance(payload, dict):
        api_key = payload.get("api_key")
    if not api_key and request:
        api_key = request.headers.get("X-Gemini-API-Key")
    if api_key and ("..." in api_key or "***" in api_key or len(api_key.strip()) < 15):
        api_key = None
    if not api_key:
        active_prov = get_system_setting("active_ai_provider")
        if active_prov == "oneprovider":
            api_key = get_system_setting("oneprovider_api_key") or get_system_setting("gemini_api_key")
        elif active_prov == "gemini":
            api_key = get_system_setting("google_gemini_api_key") or get_system_setting("gemini_api_key")
        else:
            api_key = (
                get_system_setting("oneprovider_api_key")
                or get_system_setting("google_gemini_api_key")
                or get_system_setting("gemini_api_key")
            )
    if not api_key:
        api_key = os.getenv("ONEPROVIDER_API_KEY") or os.getenv("GEMINI_API_KEY")
    return api_key.strip() if isinstance(api_key, str) and api_key.strip() else None


def _build_property_deeplink(request: Optional[Request], property_id: int) -> str:
    """Build canonical ImmoMetrica deal deeplink respecting reverse-proxy headers when present."""
    if not request:
        return f"/?deal={property_id}&view=audit"
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    fwd_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if fwd_host:
        scheme = fwd_proto or request.url.scheme or "http"
        return f"{scheme}://{fwd_host}/?deal={property_id}&view=audit"
    base = str(request.base_url).rstrip("/")
    return f"{base}/?deal={property_id}&view=audit"


def _load_property_with_context(property_id: int) -> Dict[str, Any]:
    """Load property record with parsed JSON fields and personal deal notes."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM properties WHERE id = ?", (property_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Property not found")

        prop = apply_dynamic_days_online(dict(row))
        try:
            prop["tags"] = json.loads(prop.get("tags") or "[]")
        except Exception:
            prop["tags"] = []
        if prop.get("ai_analysis"):
            try:
                prop["ai_analysis"] = json.loads(prop["ai_analysis"])
                if isinstance(prop["ai_analysis"], dict) and (not prop["ai_analysis"].get("missing_documents") or not prop["ai_analysis"].get("doc_checklist")):
                    doc_req = build_missing_documents_request(prop, prop["ai_analysis"])
                    prop["ai_analysis"]["missing_documents"] = doc_req.get("missing_documents", [])
                    prop["ai_analysis"]["doc_checklist"] = doc_req.get("missing_documents", [])
                    prop["ai_analysis"]["document_request"] = doc_req
            except Exception:
                pass
        if prop.get("image_analysis"):
            try:
                prop["image_analysis"] = json.loads(prop["image_analysis"])
                sanitize_image_report_tags(prop["image_analysis"])
            except Exception:
                pass
        if prop.get("gallery_images"):
            try:
                prop["gallery_images"] = json.loads(prop["gallery_images"])
            except Exception:
                prop["gallery_images"] = []

        cursor.execute("SELECT * FROM deal_notes WHERE property_id = ? ORDER BY created_at DESC", (property_id,))
        prop["notes"] = [dict(n) for n in cursor.fetchall()]
        return prop
    finally:
        conn.close()


@router.get("/{property_id}")
def get_property(property_id: int):
    prop = _load_property_with_context(property_id)
    benchmark = get_city_benchmark(prop["city"], postal_code=prop.get("postal_code"), state=prop.get("state"))
    prop["city_benchmark"] = benchmark

    return prop


@router.get("/{property_id}/ai-dossier")
def get_property_ai_dossier(
    property_id: int,
    format: str = Query("json"),
    download: bool = Query(False),
    request: Request = None,
):
    prop = _load_property_with_context(property_id)
    deeplink = _build_property_deeplink(request, property_id)
    markdown = build_property_ai_dossier(prop, property_url=deeplink)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(prop.get("city") or prop.get("title") or "objekt")).strip("-")[:40].lower() or "objekt"
    filename = f"immometrica-dossier-{property_id}-{slug}.md"

    if download or str(format).lower() in ("md", "markdown", "text"):
        headers = {}
        if download:
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return Response(content=markdown, media_type="text/markdown; charset=utf-8", headers=headers)

    return {
        "property_id": property_id,
        "title": prop.get("title") or "Immobilie",
        "portal_url": prop.get("portal_url") or "",
        "property_url": deeplink,
        "filename": filename,
        "markdown": markdown,
    }


@router.post("/{property_id}/ai-followup")
def ask_property_ai_followup(
    property_id: int,
    payload: Dict[str, Any] = Body(...),
    request: Request = None,
):
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Ungültige Anfrage")
    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Bitte gib eine Rückfrage ein.")

    prop = _load_property_with_context(property_id)
    api_key = resolve_active_audit_api_key(payload, request)
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="Kein aktiver API-Key für das KI-Audit gefunden. Bitte unter 'API Key' hinterlegen.",
        )

    history = payload.get("history") if isinstance(payload.get("history"), list) else []
    deeplink = _build_property_deeplink(request, property_id)
    try:
        result = answer_property_followup_question(
            prop,
            question=question,
            history=history,
            api_key=api_key,
            property_url=deeplink,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {
        "success": True,
        "property_id": property_id,
        **result,
    }


@router.post("/{property_id}/zvg-extract")
def extract_property_zvg_pdf(
    property_id: int,
    payload: Optional[Dict[str, Any]] = Body(default=None),
):
    """
    Download and parse the official ZVG Gutachten PDF (0 API-Cent cost locally):
    extracts valuation figures, Abt. II/construction damages, embedded photos/plans,
    and calculates ZVG procedural limits & Max-Bid recommendation.
    """
    from app.ai_analyst import (
        _append_zvg_pdf_risks,
        _apply_zvg_pdf_to_insights,
        _compact_zvg_pdf_summary,
        build_zvg_bidding_for_report,
    )
    from app.scrapers.zvg_pdf import fetch_and_extract_zvg_pdf_bundle

    prop = _load_property_with_context(property_id)
    portal_url = str(prop.get("portal_url") or "").strip()
    if "zvg-portal.de" not in portal_url.lower() or "zvg_id=" not in portal_url.lower():
        raise HTTPException(status_code=400, detail="Objekt besitzt keine ZVG-Portal-Detail-URL")

    force_refresh = bool(payload.get("force_refresh")) if isinstance(payload, dict) else False
    pdf_bundle = fetch_and_extract_zvg_pdf_bundle(portal_url, extract_images=True, force_refresh=force_refresh)
    if not pdf_bundle.get("success"):
        raise HTTPException(status_code=502, detail=pdf_bundle.get("error") or "ZVG-Gutachten-PDF konnte nicht geladen werden")

    compact_pdf = _compact_zvg_pdf_summary(pdf_bundle)
    new_gallery = list(pdf_bundle.get("gallery_images") or [])
    photo_meta = list(pdf_bundle.get("photo_meta") or [])

    # Pick first real building photo (preferring photo over blueprint) as cover thumbnail
    first_photo = next((m["url"] for m in photo_meta if m.get("kind") == "photo"), None) or (new_gallery[0] if new_gallery else None)
    cur_img = str(prop.get("image_url") or "").strip()
    if first_photo and (not cur_img or "unsplash" in cur_img or len(cur_img) < 15):
        prop["image_url"] = first_photo

    if new_gallery:
        prop["gallery_images"] = new_gallery
    if pdf_bundle.get("wohnflaeche_pdf") and float(prop.get("living_space") or 0) <= 0:
        prop["living_space"] = float(pdf_bundle["wohnflaeche_pdf"])
    if pdf_bundle.get("grundstuecksflaeche_pdf") and float(prop.get("land_area") or 0) <= 0:
        prop["land_area"] = float(pdf_bundle["grundstuecksflaeche_pdf"])
    if pdf_bundle.get("baujahr_pdf") and not prop.get("year_built"):
        prop["year_built"] = int(pdf_bundle["baujahr_pdf"])

    existing_ai = prop.get("ai_analysis") if isinstance(prop.get("ai_analysis"), dict) else None
    desc_enriched = str(prop.get("description") or "").strip()
    if pdf_bundle.get("digest_text") and "GUTACHTEN-PDF AUSZUG" not in desc_enriched:
        desc_enriched = f"{desc_enriched}\n\n--- GUTACHTEN-PDF AUSZUG ---\n{pdf_bundle['digest_text']}".strip()

    if existing_ai:
        insights = _apply_zvg_pdf_to_insights(dict(existing_ai.get("insights") or {}), pdf_bundle, prop)
        existing_ai["insights"] = insights
        existing_ai["zvg_gutachten"] = compact_pdf
        existing_ai["risks"] = _append_zvg_pdf_risks(list(existing_ai.get("risks") or []), pdf_bundle)
        existing_ai["zvg_bidding"] = build_zvg_bidding_for_report(
            prop,
            existing_ai.get("metrics") or {},
            existing_ai.get("capex") or {},
            compact_pdf,
        )
        updated_report = existing_ai
    else:
        updated_report = generate_ai_due_diligence_report(
            prop,
            desc_enriched,
            details={"zvg_pdf": pdf_bundle},
            api_key=None,
            image_analysis=prop.get("image_analysis") if isinstance(prop.get("image_analysis"), dict) else None,
            deep_analysis=False,
        )

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE properties
            SET ai_analysis = ?,
                gallery_images = ?,
                image_url = COALESCE(NULLIF(?, ''), image_url),
                living_space = ?,
                land_area = ?,
                parcel_area = CASE WHEN ? > 0 AND (parcel_area IS NULL OR parcel_area <= 0) THEN ? ELSE parcel_area END,
                year_built = COALESCE(?, year_built)
            WHERE id = ?
            """,
            (
                json.dumps(updated_report, ensure_ascii=False),
                json.dumps(new_gallery or (prop.get("gallery_images") or []), ensure_ascii=False),
                prop.get("image_url") or "",
                float(prop.get("living_space") or 0.0),
                float(prop.get("land_area") or 0.0),
                float(prop.get("land_area") or 0.0),
                float(prop.get("land_area") or 0.0),
                prop.get("year_built"),
                property_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "success": True,
        "property_id": property_id,
        "zvg_gutachten": updated_report.get("zvg_gutachten"),
        "zvg_bidding": updated_report.get("zvg_bidding"),
        "photo_meta": photo_meta,
        "gallery_images": new_gallery or (prop.get("gallery_images") or []),
        "image_url": prop.get("image_url") or "",
        "ai_audit": updated_report,
        "cost_cents": 0.0,
        "property_updates": {
            "image_url": prop.get("image_url") or "",
            "gallery_images": new_gallery or (prop.get("gallery_images") or []),
            "living_space": float(prop.get("living_space") or 0.0),
            "land_area": float(prop.get("land_area") or 0.0),
            "year_built": prop.get("year_built"),
        },
    }


@router.post("/{property_id}/check-availability")
def check_property_availability(property_id: int):
    """
    Actively checks whether the listing is still live and reachable on the portal.
    Updates the database with fresh verification status and extracts full description if available.
    """
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, portal_url, source_portal, city, postal_code, address, lat, lng, description FROM properties WHERE id = ?", (property_id,))
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Property not found")

    prop_id, portal_url, source_portal, city, plz, addr, cur_lat, cur_lng, existing_desc = row
    status_result = check_portal_url_live(portal_url, source_portal, city)

    is_online_val = 1 if status_result["is_online"] else 0
    new_desc = status_result.get("description") or existing_desc or ""

    conn_upd = get_connection()
    try:
        cursor = conn_upd.cursor()
        new_lat, new_lng, new_addr, new_plz = _resolve_updated_geo(
            cursor, prop_id, cur_lat, cur_lng, addr, plz, city, live_res=status_result
        )

        cursor.execute("""
            UPDATE properties 
            SET is_online = ?, availability_status = ?, status_message = ?, last_checked_at = ?, live_search_url = ?, description = ?,
                lat = ?, lng = ?, address = ?, postal_code = COALESCE(NULLIF(?, ''), postal_code)
            WHERE id = ?
        """, (
            is_online_val,
            status_result["availability_status"],
            status_result["status_message"],
            status_result["last_checked_at"],
            status_result["live_search_url"],
            new_desc,
            new_lat,
            new_lng,
            new_addr,
            new_plz,
            prop_id
        ))
        conn_upd.commit()
    finally:
        conn_upd.close()

    return {
        "property_id": prop_id,
        "is_online": status_result["is_online"],
        "availability_status": status_result["availability_status"],
        "status_message": status_result["status_message"],
        "last_checked_at": status_result["last_checked_at"],
        "live_search_url": status_result["live_search_url"],
        "has_description": bool(new_desc),
        "lat": new_lat,
        "lng": new_lng,
        "address": new_addr
    }

@router.post("/check-all-availability")
def check_all_properties_availability():
    """
    Batch-verifies all active property listings to guarantee that displayed deals are still live
    and synchronizes accurate map coordinates directly from the portals.
    Uses ThreadPoolExecutor for fast parallel portal verification, then merges
    geo-resolution and database updates cleanly in the main thread.
    """
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, portal_url, source_portal, city, postal_code, address, lat, lng, description
        FROM properties
        WHERE NOT (availability_status = 'offline' AND pipeline_stage = 'archiv')
    """)
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        return {
            "total_checked": 0,
            "online_count": 0,
            "offline_count": 0,
            "details": []
        }

    def _check_task(item):
        prop_id, portal_url, source_portal, city, plz, addr, cur_lat, cur_lng, existing_desc = item
        try:
            status = check_portal_url_live(portal_url, source_portal, city)
        except Exception as e:
            logger.error(f"Fehler bei Verfügbarkeitsprüfung für Objekt {prop_id}: {e}")
            from app.datetime_utils import get_berlin_now_str
            status = {
                "is_online": False,
                "availability_status": "unverified_error",
                "status_message": f"Prüfung fehlgeschlagen: {e}",
                "last_checked_at": get_berlin_now_str(),
                "live_search_url": portal_url,
                "description": "",
            }
        return item, status

    # Parallel live network verification across portals (max 8 workers)
    max_workers = min(len(rows), 8) or 1
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        raw_results = list(pool.map(_check_task, rows))

    # Sequential coordinate resolution and atomic SQLite update on main thread
    conn = get_connection()
    try:
        cursor = conn.cursor()

        checked_results = []
        online_count = 0
        offline_count = 0
        occupied_coords = set()

        for item, status in raw_results:
            prop_id, portal_url, source_portal, city, plz, addr, cur_lat, cur_lng, existing_desc = item
            is_online_bool = bool(status.get("is_online"))
            is_online_val = 1 if is_online_bool else 0
            if is_online_bool:
                online_count += 1
            else:
                offline_count += 1

            new_desc = status.get("description") or existing_desc or ""
            new_lat, new_lng, new_addr, new_plz = _resolve_updated_geo(
                cursor, prop_id, cur_lat, cur_lng, addr, plz, city, live_res=status, occupied_set=occupied_coords
            )

            cursor.execute("""
                UPDATE properties 
                SET is_online = ?, availability_status = ?, status_message = ?, last_checked_at = ?, live_search_url = ?, description = ?,
                    lat = ?, lng = ?, address = ?, postal_code = COALESCE(NULLIF(?, ''), postal_code)
                WHERE id = ?
            """, (
                is_online_val,
                status.get("availability_status", "unknown"),
                status.get("status_message", ""),
                status.get("last_checked_at"),
                status.get("live_search_url", ""),
                new_desc,
                new_lat,
                new_lng,
                new_addr,
                new_plz,
                prop_id
            ))

            checked_results.append({
                "id": prop_id,
                "is_online": is_online_bool,
                "status_message": status.get("status_message", ""),
                "lat": new_lat,
                "lng": new_lng
            })

        conn.commit()
    finally:
        conn.close()

    return {
        "total_checked": len(checked_results),
        "online_count": online_count,
        "offline_count": offline_count,
        "details": checked_results
    }

@router.post("/{property_id}/holistic-audit")
@router.post("/{property_id}/ai-audit")
def run_property_ai_audit(
    property_id: int,
    force_refresh: bool = False,
    skip_images: bool = False,
    request: Request = None,
    payload: Optional[Dict[str, Any]] = Body(default=None)
):
    """
    Ganzheitliche Exposé-Prüfung (Zahlen, Text & Bilder Fusion) nach 3-Stufen-Gating:
    1. STUFE 1 (Hard Knockout): Inserat offline oder 0 Zeichen Text -> Sofortiger Abbruch (Score 1.0/2.0, 0 Token).
    2. STUFE 2 (Quantitativ & Semantisch): Zahlen- und Text-Analyse (WEG, Hausgeld, GEG, Rendite).
    3. STUFE 3 (Smart Vision Gate): Bilder-KI nur bei kaufenswerten/Value-Add Deals (Vollständige Galerie-Analyse aller Bilder).
    4. STUFE 4 (Holistic Verdict): Ganzheitliche Entscheidung mit All-In Rentabilität und Value-Add Bonus.
    """
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM properties WHERE id = ?", (property_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Property not found")

    prop = dict(row)
    description = prop.get("description") or ""
    fetched_details: Dict[str, Any] = {}

    # Resolve optional API key using shared active audit key resolver
    if payload and isinstance(payload, dict) and "skip_images" in payload:
        skip_images = bool(payload.get("skip_images"))
    api_key = resolve_active_audit_api_key(payload, request)

    existing_img_json = prop.get("image_analysis")
    img_report = None
    if existing_img_json:
        try:
            img_report = json.loads(existing_img_json)
        except Exception:
            img_report = None

    # Reuse up-to-date LLM-v2 audit when force_refresh is False and LLM capability hasn't upgraded
    existing_ai = None
    if prop.get("ai_analysis"):
        try:
            existing_ai = json.loads(prop["ai_analysis"])
        except Exception:
            existing_ai = None

    # Invalidate stale audit cache on state changes (recovery from offline/stub, new Vision run, or missing images)
    is_offline_now = (prop.get("is_online", 1) == 0 or str(prop.get("availability_status", "")).lower() == "offline")
    desc_len_now = len((prop.get("description") or "").strip())
    if existing_ai:
        if (is_offline_now or desc_len_now < 50) and existing_ai.get("score", 0.0) > 2.0:
            existing_ai = None
        elif existing_ai.get("knockout_reason") in ("OFFLINE", "MISSING_DESCRIPTION") and not is_offline_now and desc_len_now >= 50:
            existing_ai = None
        elif not skip_images and not existing_ai.get("vision_gated_skip"):
            cached_img = existing_ai.get("image_analysis")
            if not cached_img or (isinstance(cached_img, dict) and cached_img.get("vision_skipped")):
                if img_report and not img_report.get("vision_skipped"):
                    existing_ai = None
                elif prop.get("gallery_images") or prop.get("image_url"):
                    existing_ai = None

    has_llm_key = bool(api_key and str(api_key).strip())
    if (
        not force_refresh
        and existing_ai
        and existing_ai.get("engine_version") == "llm-v2"
        and (existing_ai.get("used_llm") or not has_llm_key)
    ):
        conn.close()
        if not existing_ai.get("missing_documents") or not existing_ai.get("doc_checklist"):
            doc_req = build_missing_documents_request(prop, existing_ai)
            existing_ai["missing_documents"] = doc_req.get("missing_documents", [])
            existing_ai["doc_checklist"] = doc_req.get("missing_documents", [])
            existing_ai["document_request"] = doc_req
        sanitize_image_report_tags(img_report)
        ins = existing_ai.get("insights", {})
        met = existing_ai.get("metrics", {})
        return {
            "property_id": property_id,
            "ai_audit": existing_ai,
            "image_analysis": img_report,
            "missing_documents": existing_ai.get("missing_documents", []),
            "doc_checklist": existing_ai.get("doc_checklist", []),
            "document_request": existing_ai.get("document_request"),
            "holistic_verdict": existing_ai.get("status_label"),
            "property_updates": {
                "current_rent": prop.get("current_rent", met.get("current_monthly_rent", 0.0)),
                "expected_rent": prop.get("expected_rent", met.get("expected_monthly_rent", 0.0)),
                "gross_yield": prop.get("gross_yield", met.get("gross_yield", 0.0)),
                "monthly_cashflow": prop.get("monthly_cashflow", met.get("monthly_cashflow", 0.0)),
                "is_rented": prop.get("is_rented", 0),
                "is_private": prop.get("is_private", 0),
                "commission_percent": prop.get("commission_percent", 3.57),
                "city": prop.get("city"),
                "address": prop.get("address"),
                "property_type": prop.get("property_type"),
                "year_built": prop.get("year_built"),
                "land_area": prop.get("land_area", 0.0),
                "parcel_area": prop.get("parcel_area", 0.0),
                "parcel_id": prop.get("parcel_id"),
                "market_value": prop.get("market_value"),
                "market_value_per_sqm": prop.get("market_value_per_sqm"),
                "market_deviation_percent": prop.get("market_deviation_percent")
            }
        }

    fetch_res: Optional[Dict[str, Any]] = None
    fetched_details: Dict[str, Any] = {}
    # Beim ersten KI-Audit (wenn noch kein ai_analysis in der Datenbank vorliegt),
    # bei fehlender description oder bei explizitem force_refresh:
    # immer die vollständigen Exposé-Daten und alle Galeriebilder live von der Portal-URL laden.
    from app.llm_utils import is_search_card_summary, is_synthetic_or_truncated_title
    is_card_stub = is_search_card_summary(description)
    has_existing_ai = bool(prop.get("ai_analysis"))
    needs_live_fetch = (
        is_card_stub
        or force_refresh
        or (not has_existing_ai and not prop.get("gallery_images"))
    )
    if needs_live_fetch:
        portal_url = prop.get("portal_url", "")
        source_portal = prop.get("source_portal", "")
        city = prop.get("city", "")
        from app.datetime_utils import get_berlin_now_str
        now_str = get_berlin_now_str()

        if portal_url:
            if "immobilienscout24.de" in portal_url.lower() or source_portal == "ImmoScout24":
                from app.scrapers.immoscout import fetch_immoscout_expose
                scout_res = fetch_immoscout_expose(portal_url)
                if scout_res.get("success"):
                    fetched_desc = scout_res.get("description", "")
                    fetched_details = scout_res.get("details") or {}
                    if fetched_desc:
                        description = fetched_desc
                        prop["description"] = description

                    update_fields = [
                        "description = ?", "is_online = 1", "availability_status = 'online'",
                        "status_message = 'Live erreichbar & aktiv (ImmoScout24 API verifiziert)'",
                        "last_checked_at = ?"
                    ]
                    update_vals = [description, now_str]

                    # Gallery pictures from live expose
                    scout_pics = scout_res.get("pictures") or []
                    if scout_pics:
                        cur_gallery = []
                        if prop.get("gallery_images"):
                            try:
                                cur_gallery = json.loads(prop["gallery_images"]) if isinstance(prop["gallery_images"], str) else prop["gallery_images"]
                            except Exception:
                                cur_gallery = []
                        if len(scout_pics) > len(cur_gallery or []):
                            scout_gallery_json = json.dumps(scout_pics, ensure_ascii=False)
                            update_fields.append("gallery_images = ?")
                            update_vals.append(scout_gallery_json)
                            prop["gallery_images"] = scout_gallery_json
                            cur_img = prop.get("image_url") or ""
                            if not cur_img or "unsplash" in cur_img or len(cur_img) < 20:
                                update_fields.append("image_url = ?")
                                update_vals.append(scout_pics[0])
                                prop["image_url"] = scout_pics[0]

                    # Auto-fix title if it was generic, synthetic, or truncated
                    cur_title = (prop.get("title") or "").strip()
                    if scout_res.get("title") and (is_synthetic_or_truncated_title(cur_title) or force_refresh):
                        update_fields.append("title = ?")
                        update_vals.append(scout_res["title"])
                        prop["title"] = scout_res["title"]

                    # Update price / space / rooms if they were missing or default
                    if scout_res.get("price", 0) > 0 and (prop.get("purchase_price", 0) <= 0 or force_refresh or abs(scout_res["price"] - prop.get("purchase_price", 0)) > 1.0):
                        update_fields.append("purchase_price = ?")
                        update_vals.append(scout_res["price"])
                        prop["purchase_price"] = scout_res["price"]
                    if scout_res.get("living_space", 0) > 0 and (prop.get("living_space", 0) <= 0 or force_refresh or abs(scout_res["living_space"] - prop.get("living_space", 0)) > 1.0):
                        update_fields.append("living_space = ?")
                        update_vals.append(scout_res["living_space"])
                        prop["living_space"] = scout_res["living_space"]
                    if scout_res.get("rooms", 0) > 0 and prop.get("rooms", 0) <= 0:
                        update_fields.append("rooms = ?")
                        update_vals.append(scout_res["rooms"])
                        prop["rooms"] = scout_res["rooms"]
                    scout_addr = (scout_res.get("address") or "").strip()
                    if scout_addr:
                        scout_is_exact, _ = check_address_is_exact(scout_addr, city=prop.get("city"))
                        cur_addr = (prop.get("address") or "").strip()
                        cur_is_exact, _ = check_address_is_exact(cur_addr, city=prop.get("city"))
                        if not cur_addr or cur_addr.startswith("Zentrum") or (scout_is_exact and not cur_is_exact):
                            update_fields.append("address = ?")
                            update_vals.append(scout_addr)
                            prop["address"] = scout_addr

                    update_vals.append(property_id)
                    cursor.execute(f"UPDATE properties SET {', '.join(update_fields)} WHERE id = ?", tuple(update_vals))
                    conn.commit()

                    prop["_expose_fetched_live"] = True
                    fetch_res = {
                        "is_online": True,
                        "availability_status": "online",
                        "status_message": "Live erreichbar & aktiv (ImmoScout24 API verifiziert)",
                        "last_checked_at": now_str,
                        "description": description,
                        "details": fetched_details,
                        "lat": scout_res.get("lat"),
                        "lng": scout_res.get("lng"),
                        "street_address": scout_res.get("address")
                    }

            elif "immowelt.de" in portal_url.lower() or source_portal == "Immowelt":
                from app.scrapers.immowelt import fetch_immowelt_expose
                iw_res = fetch_immowelt_expose(portal_url)
                if iw_res.get("success"):
                    fetched_desc = iw_res.get("description", "")
                    fetched_details = iw_res.get("details") or {}
                    if iw_res.get("energy_certificate"):
                        fetched_details["energy_certificate"] = iw_res["energy_certificate"]
                    if iw_res.get("year_built"):
                        fetched_details["year_built"] = iw_res["year_built"]

                    if fetched_desc:
                        description = fetched_desc
                        prop["description"] = description

                    iw_price = float(iw_res.get("price") or 0.0)
                    upd_fields = ["description = ?", "is_online = 1", "availability_status = 'online'", "status_message = 'Live erreichbar & aktiv (Immowelt verifiziert)'", "last_checked_at = ?"]
                    upd_vals = [description, now_str]
                    if iw_price > 0 and (prop.get("purchase_price", 0) <= 0 or force_refresh or abs(iw_price - prop.get("purchase_price", 0)) > 1.0):
                        upd_fields.append("purchase_price = ?")
                        upd_vals.append(iw_price)
                        prop["purchase_price"] = iw_price

                    if iw_res.get("images") and len(iw_res["images"]) > 0:
                        cur_gallery = []
                        if prop.get("gallery_images"):
                            try:
                                cur_gallery = json.loads(prop["gallery_images"]) if isinstance(prop["gallery_images"], str) else prop["gallery_images"]
                            except Exception:
                                cur_gallery = []
                        if len(iw_res["images"]) > len(cur_gallery or []) or is_card_stub or force_refresh:
                            iw_gallery_json = json.dumps(iw_res["images"], ensure_ascii=False)
                            upd_fields.append("gallery_images = ?")
                            upd_vals.append(iw_gallery_json)
                            prop["gallery_images"] = iw_gallery_json
                            cur_img = prop.get("image_url") or ""
                            if not cur_img or "unsplash" in cur_img or "623472ee" in cur_img or len(cur_img) < 20 or is_card_stub:
                                upd_fields.append("image_url = ?")
                                upd_vals.append(iw_res["images"][0])
                                prop["image_url"] = iw_res["images"][0]

                    if iw_res.get("year_built") and (not prop.get("year_built") or prop.get("year_built") == 1980):
                        upd_fields.append("year_built = ?")
                        upd_vals.append(iw_res["year_built"])
                        prop["year_built"] = iw_res["year_built"]

                    if iw_res.get("living_space") and (prop.get("living_space", 0) <= 0 or force_refresh or abs(float(iw_res["living_space"]) - float(prop.get("living_space") or 0)) > 1.0):
                        upd_fields.append("living_space = ?")
                        upd_vals.append(iw_res["living_space"])
                        prop["living_space"] = iw_res["living_space"]
                    if iw_res.get("land_area") and float(iw_res.get("land_area") or 0) > 0 and (prop.get("land_area", 0) <= 0 or force_refresh):
                        upd_fields.append("land_area = ?")
                        upd_vals.append(float(iw_res["land_area"]))
                        prop["land_area"] = float(iw_res["land_area"])

                    if iw_res.get("rooms") and (prop.get("rooms", 0) <= 0 or (is_card_stub and float(iw_res["rooms"]) > 0)):
                        upd_fields.append("rooms = ?")
                        upd_vals.append(iw_res["rooms"])
                        prop["rooms"] = iw_res["rooms"]

                    cur_title = (prop.get("title") or "").strip()
                    if iw_res.get("title") and (is_synthetic_or_truncated_title(cur_title) or is_card_stub or force_refresh):
                        upd_fields.append("title = ?")
                        upd_vals.append(iw_res["title"])
                        prop["title"] = iw_res["title"]

                    upd_vals.append(property_id)
                    cursor.execute(f"UPDATE properties SET {', '.join(upd_fields)} WHERE id = ?", tuple(upd_vals))
                    conn.commit()

                    prop["_expose_fetched_live"] = True
                    is_card_stub = is_search_card_summary(description)
                    fetch_res = {
                        "is_online": True,
                        "availability_status": "online",
                        "status_message": "Live erreichbar & aktiv (Immowelt verifiziert)",
                        "last_checked_at": now_str,
                        "description": description,
                        "details": fetched_details
                    }
                else:
                    iw_status = int(iw_res.get("status_code") or 0)
                    iw_err = str(iw_res.get("error") or "Immowelt Detail-Exposé nicht abrufbar")
                    if iw_status in (404, 410):
                        prop["is_online"] = 0
                        prop["availability_status"] = "offline"
                        prop["status_message"] = iw_err
                        cursor.execute(
                            "UPDATE properties SET is_online = 0, availability_status = 'offline', status_message = ?, last_checked_at = ? WHERE id = ?",
                            (iw_err, now_str, property_id),
                        )
                        conn.commit()
                    else:
                        prop["_expose_fetch_blocked"] = True
                        prop["_expose_blocked_reason"] = iw_err
                        if is_card_stub:
                            status_msg_blocked = f"Nur Suchkarten-Vorschau (Detail-Exposé blockiert: {iw_err[:120]})"
                            prop["status_message"] = status_msg_blocked
                            cursor.execute(
                                "UPDATE properties SET status_message = ?, last_checked_at = ? WHERE id = ?",
                                (status_msg_blocked, now_str, property_id),
                            )
                            conn.commit()
                    fetch_res = {
                        "is_online": iw_status not in (404, 410),
                        "availability_status": "offline" if iw_status in (404, 410) else "unverified_bot_restricted",
                        "status_message": iw_err,
                        "last_checked_at": now_str,
                        "description": "",
                        "details": {},
                    }

            elif "zvg-portal.de" in portal_url.lower() and "zvg_id=" in portal_url.lower():
                from app.scrapers.zvg import fetch_zvg_expose
                from app.scrapers.zvg_pdf import fetch_and_extract_zvg_pdf_bundle

                zvg_res = fetch_zvg_expose(portal_url)
                if zvg_res.get("success"):
                    fetched_desc = zvg_res.get("description", "")
                    fetched_details = zvg_res.get("details") or {}
                    if fetched_desc:
                        description = fetched_desc
                        prop["description"] = description

                    pdf_bundle = fetch_and_extract_zvg_pdf_bundle(portal_url, extract_images=True, force_refresh=force_refresh)
                    if pdf_bundle.get("success"):
                        fetched_details["zvg_pdf"] = pdf_bundle
                        pdf_gallery = list(pdf_bundle.get("gallery_images") or [])
                        pdf_meta = list(pdf_bundle.get("photo_meta") or [])
                        if pdf_gallery:
                            prop["gallery_images"] = json.dumps(pdf_gallery, ensure_ascii=False)
                            first_photo = next((m["url"] for m in pdf_meta if m.get("kind") == "photo"), None) or pdf_gallery[0]
                            cur_img = str(prop.get("image_url") or "").strip()
                            if first_photo and (not cur_img or "unsplash" in cur_img or len(cur_img) < 15):
                                prop["image_url"] = first_photo
                        if pdf_bundle.get("wohnflaeche_pdf") and float(zvg_res.get("living_space") or 0) <= 0:
                            zvg_res["living_space"] = float(pdf_bundle["wohnflaeche_pdf"])
                        if pdf_bundle.get("grundstuecksflaeche_pdf") and float(zvg_res.get("land_area") or 0) <= 0:
                            zvg_res["land_area"] = float(pdf_bundle["grundstuecksflaeche_pdf"])
                        if pdf_bundle.get("baujahr_pdf") and not zvg_res.get("year_built"):
                            zvg_res["year_built"] = int(pdf_bundle["baujahr_pdf"])

                    upd_fields = [
                        "description = ?", "is_online = 1", "availability_status = 'online'",
                        "status_message = 'Offizielles Justizportal ZVG online'",
                        "is_foreclosure = 1", "commission_percent = 0.0", "last_checked_at = ?"
                    ]
                    upd_vals = [description, now_str]
                    if fetched_details.get("zvg_pdf") and fetched_details["zvg_pdf"].get("gallery_images"):
                        upd_fields.append("gallery_images = ?")
                        upd_vals.append(prop["gallery_images"])
                        upd_fields.append("image_url = COALESCE(NULLIF(?, ''), image_url)")
                        upd_vals.append(prop.get("image_url") or "")
                    if zvg_res.get("price", 0) > 0:
                        upd_fields.append("purchase_price = ?")
                        upd_vals.append(float(zvg_res["price"]))
                        prop["purchase_price"] = float(zvg_res["price"])
                    if zvg_res.get("living_space", 0) > 0 and (prop.get("living_space", 0) <= 0 or force_refresh):
                        upd_fields.append("living_space = ?")
                        upd_vals.append(float(zvg_res["living_space"]))
                        prop["living_space"] = float(zvg_res["living_space"])
                    if zvg_res.get("land_area", 0) > 0 and float(prop.get("land_area") or 0) <= 0:
                        upd_fields.append("land_area = ?")
                        upd_vals.append(float(zvg_res["land_area"]))
                        prop["land_area"] = float(zvg_res["land_area"])
                    if zvg_res.get("rooms", 0) > 0 and prop.get("rooms", 0) <= 0:
                        upd_fields.append("rooms = ?")
                        upd_vals.append(float(zvg_res["rooms"]))
                        prop["rooms"] = float(zvg_res["rooms"])
                    if zvg_res.get("year_built"):
                        fetched_details["year_built"] = zvg_res["year_built"]
                        if not prop.get("year_built"):
                            prop["year_built"] = int(zvg_res["year_built"])
                    if zvg_res.get("title") and (is_synthetic_or_truncated_title(prop.get("title")) or is_card_stub or force_refresh):
                        upd_fields.append("title = ?")
                        upd_vals.append(zvg_res["title"])
                        prop["title"] = zvg_res["title"]
                    upd_vals.append(property_id)
                    cursor.execute(f"UPDATE properties SET {', '.join(upd_fields)} WHERE id = ?", tuple(upd_vals))
                    conn.commit()
                    prop["_expose_fetched_live"] = True
                    prop["is_foreclosure"] = 1
                    prop["commission_percent"] = 0.0
                    fetch_res = {
                        "is_online": True,
                        "availability_status": "online",
                        "status_message": "Offizielles Justizportal ZVG online",
                        "last_checked_at": now_str,
                        "description": description,
                        "details": fetched_details,
                    }
                else:
                    zvg_st = int(zvg_res.get("status_code") or 404)
                    zvg_err = str(zvg_res.get("error") or "ZVG-Verfahren nicht aktiv")
                    if zvg_st in (404, 410):
                        prop["is_online"] = 0
                        prop["availability_status"] = "offline"
                        prop["status_message"] = zvg_err
                        cursor.execute(
                            "UPDATE properties SET is_online = 0, availability_status = 'offline', status_message = ?, last_checked_at = ? WHERE id = ?",
                            (zvg_err, now_str, property_id),
                        )
                        conn.commit()
                    fetch_res = {
                        "is_online": zvg_st not in (404, 410),
                        "availability_status": "offline" if zvg_st in (404, 410) else "unknown",
                        "status_message": zvg_err,
                        "last_checked_at": now_str,
                        "description": "",
                        "details": {},
                    }

            if not fetch_res:
                fetch_res = check_portal_url_live(portal_url, source_portal, city)
                fetched_desc = fetch_res.get("description", "")
                fetched_details = fetch_res.get("details") or {}
                if not fetched_desc and not fetch_res.get("is_online") and fetch_res.get("availability_status") == "offline":
                    prop["is_online"] = 0
                    prop["availability_status"] = "offline"
                    prop["status_message"] = fetch_res.get("status_message", "Inserat offline")
                    cursor.execute(
                        "UPDATE properties SET is_online = 0, availability_status = ?, status_message = ?, last_checked_at = ? WHERE id = ?",
                        (prop["availability_status"], prop["status_message"], fetch_res.get("last_checked_at"), property_id),
                    )
                    conn.commit()
                elif fetched_desc:
                    description = fetched_desc
                    prop["description"] = description
                    is_online_val = 1 if fetch_res["is_online"] else 0
                    
                    # Synchronize live portal price if available
                    live_price = float(fetch_res.get("price") or 0.0)
                    upd_fields = [
                        "description = ?", "is_online = ?", "availability_status = ?", 
                        "status_message = ?", "last_checked_at = ?"
                    ]
                    upd_vals = [
                        description,
                        is_online_val,
                        fetch_res["availability_status"],
                        fetch_res["status_message"],
                        fetch_res["last_checked_at"]
                    ]
                    if live_price > 0 and (prop.get("purchase_price", 0) <= 0 or force_refresh or abs(live_price - prop.get("purchase_price", 0)) > 1.0):
                        upd_fields.append("purchase_price = ?")
                        upd_vals.append(live_price)
                        prop["purchase_price"] = live_price
                    live_sqm = float(fetch_res.get("living_space") or 0.0)
                    if live_sqm > 0 and (float(prop.get("living_space") or 0) <= 0 or force_refresh):
                        upd_fields.append("living_space = ?")
                        upd_vals.append(live_sqm)
                        prop["living_space"] = live_sqm
                    live_rooms = float(fetch_res.get("rooms") or 0.0)
                    if live_rooms > 0 and (float(prop.get("rooms") or 0) <= 0 or force_refresh):
                        upd_fields.append("rooms = ?")
                        upd_vals.append(live_rooms)
                        prop["rooms"] = live_rooms
                    live_yb = int(fetch_res.get("year_built") or 0)
                    if live_yb > 1700 and (int(prop.get("year_built") or 0) <= 0 or prop.get("year_built") == 1980 or force_refresh):
                        upd_fields.append("year_built = ?")
                        upd_vals.append(live_yb)
                        prop["year_built"] = live_yb
                    live_rent = float(fetch_res.get("current_rent") or 0.0)
                    if live_rent > 0 and (float(prop.get("current_rent") or 0) <= 0 or force_refresh):
                        upd_fields.append("current_rent = ?")
                        upd_vals.append(live_rent)
                        prop["current_rent"] = live_rent
                        upd_fields.append("is_rented = ?")
                        upd_vals.append(1)
                        prop["is_rented"] = 1
                    elif fetch_res.get("is_rented") and not prop.get("is_rented"):
                        upd_fields.append("is_rented = ?")
                        upd_vals.append(1)
                        prop["is_rented"] = 1
                    if fetch_res.get("commission_percent") is not None:
                        live_comm = float(fetch_res["commission_percent"])
                        upd_fields.append("commission_percent = ?")
                        upd_vals.append(live_comm)
                        prop["commission_percent"] = live_comm

                    # Adopt gallery returned by live check or only extract when missing/single-thumbnail
                    from app.image_analyst import extract_gallery_images
                    cur_gallery = []
                    if prop.get("gallery_images"):
                        try:
                            cur_gallery = json.loads(prop["gallery_images"]) if isinstance(prop["gallery_images"], str) else prop["gallery_images"]
                        except Exception:
                            cur_gallery = []
                    live_gallery = fetch_res.get("gallery_images") or []
                    if not live_gallery and len(cur_gallery or []) <= 1:
                        live_gallery = extract_gallery_images(portal_url, source_portal, prop.get("image_url", ""))
                    if len(live_gallery) > len(cur_gallery or []):
                        upd_fields.append("gallery_images = ?")
                        upd_vals.append(json.dumps(live_gallery, ensure_ascii=False))
                        prop["gallery_images"] = json.dumps(live_gallery, ensure_ascii=False)
                        cur_img = prop.get("image_url") or ""
                        if not cur_img or "unsplash" in cur_img or len(cur_img) < 20:
                            upd_fields.append("image_url = ?")
                            upd_vals.append(live_gallery[0])
                            prop["image_url"] = live_gallery[0]

                    upd_vals.append(property_id)
                    cursor.execute(f"UPDATE properties SET {', '.join(upd_fields)} WHERE id = ?", tuple(upd_vals))
                    conn.commit()
                    prop["_expose_fetched_live"] = True

    # Auto-fix title if it is a generic placeholder like "Importiertes Inserat" or "Beschreibung"
    cur_t = (prop.get("title") or "").strip()
    generic_placeholders = ["importiertes inserat", "beschreibung", "inserat", "expose", "immowelt angebot", "kleinanzeigen inserat"]
    if not cur_t or cur_t.lower() in generic_placeholders:
        fixed_t = extract_clean_listing_title(
            portal_url,
            raw_title=cur_t,
            description=description,
            city=prop.get("city", ""),
            rooms=prop.get("rooms", 2.0),
            sqm=prop.get("living_space", 50.0)
        )
        if fixed_t and fixed_t.lower() not in generic_placeholders:
            prop["title"] = fixed_t
            cursor.execute("UPDATE properties SET title = ? WHERE id = ?", (fixed_t, property_id))
            conn.commit()

    desc_clean = (description or "").strip()
    is_offline = (prop.get("is_online", 1) == 0 or str(prop.get("availability_status", "")).lower() == "offline")
    portal_url_check = str(prop.get("portal_url") or "").lower()
    is_search_url = bool(re.search(r"/(?:suche|search|s-immobilien|s-wohnung-kaufen|s-haus-kaufen)\b", portal_url_check))
    is_missing_desc = (len(desc_clean) < 50 or is_search_url)

    # Stage 1 Knockout: If listing is offline or lacks description, abort immediately with 0 tokens / 0 Vision calls
    if is_offline or is_missing_desc:
        report = generate_ai_due_diligence_report(prop, desc_clean, details=fetched_details, api_key=api_key, image_analysis=None)
        doc_request = build_missing_documents_request(prop, report)
        report["missing_documents"] = doc_request.get("missing_documents", [])
        report["doc_checklist"] = doc_request.get("missing_documents", [])
        report["document_request"] = doc_request
        cursor.execute("UPDATE properties SET ai_analysis = ? WHERE id = ?", (json.dumps(report, ensure_ascii=False), property_id))
        conn.commit()
        conn.close()
        return {
            "property_id": property_id,
            "ai_audit": report,
            "image_analysis": None,
            "missing_documents": report.get("missing_documents", []),
            "doc_checklist": report.get("doc_checklist", []),
            "document_request": doc_request,
            "holistic_verdict": report.get("status_label"),
            "property_updates": {}
        }

    # Stufe 1: Reine Text- & Zahlen-Due-Diligence (Fast-Tier für ZVG-Erstprüfung / Standard-Inserate zur Kostenersparnis)
    from app.llm_utils import estimate_llm_cost, is_complex_listing_text
    has_zvg_pdf = bool(isinstance(fetched_details.get("zvg_pdf"), dict) and fetched_details["zvg_pdf"].get("success"))
    desc_for_ai = desc_clean
    if has_zvg_pdf and fetched_details["zvg_pdf"].get("digest_text"):
        desc_for_ai = f"{desc_clean}\n\n--- AUSZUG AUS DEM AMTSGERICHTLICHEN GUTACHTEN-PDF ---\n{fetched_details['zvg_pdf']['digest_text']}"
    use_deep_text = bool(force_refresh) if has_zvg_pdf else bool(force_refresh or is_complex_listing_text(prop.get("title", ""), desc_clean))
    report = generate_ai_due_diligence_report(
        prop,
        desc_for_ai,
        details=fetched_details,
        api_key=api_key,
        image_analysis=img_report,
        deep_analysis=use_deep_text,
    )
    if prop.get("_expose_fetch_blocked") and is_card_stub:
        blocked_reason = str(prop.get("_expose_blocked_reason") or "Bot-Schutz / API-Limit")
        report["expose_blocked"] = True
        report["expose_blocked_reason"] = blocked_reason
        risk_list = report.setdefault("risks", [])
        if not any("suchkarten-vorschau" in str(r.get("title", "")).lower() for r in risk_list):
            risk_list.insert(0, {
                "category": "DATENQUALITÄT",
                "severity": "HIGH",
                "badge": "⚠️ Nur Suchkarten-Daten",
                "title": "Detail-Exposé blockiert: Nur Suchkarten-Vorschau ausgewertet",
                "description": f"Die vollständige Exposé-Seite konnte nicht geladen werden ({blocked_reason}). Titel, Beschreibung und Fotos stammen nur aus der Suchkarten-Vorschau.",
                "impact": "Wichtige Angaben (Miete, Hausgeld, Sanierungsstand, restliche Fotos) können fehlen.",
                "action": "Inserat direkt über den Portallink öffnen oder KI-Audit nach Credit-Reset neu starten.",
            })

    # Stufe 2: Smart Vision Gating (Prüfung: Ist die Immobilie laut Textanalyse kaufenswert / interessant?)
    text_score = float(report.get("score") or 0.0)
    text_status = str(report.get("status") or "").upper()
    def _is_true_critical_deal_killer(r_obj: dict) -> bool:
        if r_obj.get("severity") != "CRITICAL":
            return False
        t = str(r_obj.get("title", "")).lower()
        d = str(r_obj.get("description", "")).lower()
        if any(k in t or k in d for k in [
            "unter marktdurchschnitt", "unter marktwert", "kaufpreisniveau", "niedriger kaufpreis", 
            "günstiger kaufpreis", "preisniveau", "marktabweichung", "preis unter", "preisabstand",
            "weit unter", "preis weit", "verdecktes risiko"
        ]):
            return False
        return True

    has_critical_trap = any(
        _is_true_critical_deal_killer(r)
        or any(k in str(r.get("title", "")).lower() or k in str(r.get("description", "")).lower() for k in ["erbbaurecht", "erbpacht"])
        for r in (report.get("risks") or [])
    )
    is_interesting = (text_score >= 5.0 or text_status in ["GREEN", "YELLOW"]) and not has_critical_trap

    # Stufe 3: Vollständige KI-Bildanalyse aller Fotos (bei qualifizierten Deals oder explizitem force_refresh)
    from app.image_analyst import analyze_property_images
    should_run_stage3 = (
        not skip_images
        and (is_interesting or force_refresh)
        and (not img_report or img_report.get("vision_skipped") or force_refresh)
    )
    if should_run_stage3:
        try:
            img_report = analyze_property_images(
                prop,
                full_description=desc_clean,
                api_key=api_key,
                deep_analysis=use_deep_text,
                force_vision=bool(force_refresh),
            )
            if img_report and not img_report.get("error"):
                prop["image_analysis"] = json.dumps(img_report, ensure_ascii=False)
                cursor.execute("UPDATE properties SET image_analysis = ? WHERE id = ?", (prop["image_analysis"], property_id))
                analyzed_urls = [p["url"] for p in img_report.get("analyzed_photos", [])]
                if analyzed_urls:
                    prop["gallery_images"] = json.dumps(analyzed_urls, ensure_ascii=False)
                    cursor.execute("UPDATE properties SET gallery_images = ? WHERE id = ?", (prop["gallery_images"], property_id))
                conn.commit()
        except Exception as e:
            logger.warning(f"Error during auto image analysis for property {property_id}: {e}")

    # Stufe 4: Abschließende ganzheitliche Bewertung (Zahlen, Text & Bilder Fusion)
    # Erst nachdem alle Fotos analysiert vorliegen, werden CaPEx, All-In Rentabilität & Gesamturteil finalisiert!
    if img_report:
        report.pop("vision_gated_skip", None)
        report.pop("vision_skip_reason", None)
        report = reconcile_capex_with_images(report, prop, img_report)
        report["image_analysis"] = img_report
        if img_report.get("total_visual_capex", 0) > 0:
            report["capex"]["visual_capex"] = img_report["total_visual_capex"]
            report["capex"]["visual_items"] = img_report["visual_capex_items"]
        sanitize_image_report_tags(img_report)

        # Combine Text + Vision token usage and estimate total Audit Cent cost
        from app.ai_analyst import _infer_model_from_provider_label
        t_tu = report.get("token_usage") or {}
        v_tu = img_report.get("token_usage") or {}
        t_cost = estimate_llm_cost(
            _infer_model_from_provider_label(report.get("ai_provider", "")),
            int(t_tu.get("prompt_tokens") or 0),
            int(t_tu.get("candidates_tokens") or 0),
        )
        v_cost = estimate_llm_cost(
            _infer_model_from_provider_label(img_report.get("ai_provider", "")),
            int(v_tu.get("prompt_tokens") or 0),
            int(v_tu.get("candidates_tokens") or 0),
        )
        tot_cents = round(float(t_cost.get("cents") or 0.0) + float(v_cost.get("cents") or 0.0), 4)
        tot_eur = round(float(t_cost.get("eur") or 0.0) + float(v_cost.get("eur") or 0.0), 6)
        tot_usd = round(float(t_cost.get("usd") or 0.0) + float(v_cost.get("usd") or 0.0), 6)
        tot_p = int(t_tu.get("prompt_tokens") or 0) + int(v_tu.get("prompt_tokens") or 0)
        tot_c = int(t_tu.get("candidates_tokens") or 0) + int(v_tu.get("candidates_tokens") or 0)
        if tot_p == 0 and tot_c == 0:
            fmt_c = "0,00 ct"
        elif tot_cents < 0.01:
            fmt_c = "< 0,01 ct"
        else:
            fmt_c = f"~{tot_cents:.2f}".replace(".", ",") + " ct"
        report["cost_estimate"] = {
            "usd": tot_usd,
            "eur": tot_eur,
            "cents": tot_cents,
            "formatted_cents": fmt_c,
            "total_tokens": tot_p + tot_c,
            "is_estimated": True,
        }
    else:
        report["image_analysis"] = None
        if not skip_images and not is_interesting and not force_refresh:
            report["vision_gated_skip"] = True
            report["vision_skip_reason"] = (
                "Kritisches Text-Risiko erkannt (Smart Vision-Gate)"
                if has_critical_trap
                else f"Vorab-Score {text_score:.1f}/10 unter Prüf-Schwelle (Smart Vision-Gate)"
            )

    # Re-run document request to reflect full image analysis (e.g. blueprint presence)
    doc_req = build_missing_documents_request(prop, report)
    report["missing_documents"] = doc_req.get("missing_documents", [])
    report["doc_checklist"] = doc_req.get("missing_documents", [])
    report["document_request"] = doc_req

    insights = report["insights"]
    metrics = report["metrics"]

    is_rented_val = 1 if metrics.get("is_rented", insights.get("is_rented", False)) else 0
    is_private_val = 1 if insights.get("is_private") else 0
    comm_pct_val = 0.0 if insights.get("commission_free") else float(insights.get("commission_percent", prop.get("commission_percent", 3.57)))
    cur_rent_val = float(metrics.get("current_monthly_rent") or 0.0)
    exp_rent_val = float(metrics.get("expected_monthly_rent") or 0.0)
    gross_yield_val = float(metrics.get("gross_yield") or 0.0)
    cashflow_val = float(metrics["monthly_cashflow"]) if metrics.get("monthly_cashflow") is not None else None

    # Sync refined metadata extracted from exposé text & live portal geo coordinates
    new_city = insights.get("corrected_city") or prop.get("city")
    district = insights.get("district")
    cur_addr = clean_real_estate_address(prop.get("address"), city=new_city, postal_code=prop.get("postal_code"), district=district)
    cand_addr = clean_real_estate_address(insights.get("corrected_address"), city=new_city, postal_code=prop.get("postal_code"), district=district)
    cur_exact, cur_prec = check_address_is_exact(cur_addr, city=new_city)
    cand_exact, cand_prec = check_address_is_exact(cand_addr, city=new_city)

    if cur_exact and not cand_exact:
        new_address = cur_addr
    elif cand_prec in ["EXACT_STREET_AND_NUMBER", "PROBABLE_EXACT", "STREET_ONLY_NO_NUMBER"]:
        new_address = cand_addr
    elif cur_prec in ["EXACT_STREET_AND_NUMBER", "PROBABLE_EXACT", "STREET_ONLY_NO_NUMBER"]:
        new_address = cur_addr
    else:
        new_address = cand_addr or cur_addr

    cand_plz = None
    m_plz = re.search(r"\b(\d{5})\b", new_address)
    if m_plz:
        cand_plz = m_plz.group(1)

    new_lat, new_lng, new_address, new_plz = _resolve_updated_geo(
        cursor,
        property_id,
        prop.get("lat"),
        prop.get("lng"),
        new_address,
        cand_plz or prop.get("postal_code"),
        new_city,
        live_res=fetch_res,
    )

    new_address = clean_real_estate_address(new_address, city=new_city, postal_code=new_plz, district=district)
    prop["lat"] = new_lat
    prop["lng"] = new_lng
    prop["address"] = new_address
    prop["postal_code"] = new_plz
    prop["city"] = new_city
    insights["corrected_address"] = new_address
    insights["postal_code"] = new_plz
    insights["corrected_city"] = new_city

    # Recalculate micro-location precision and Google Maps links without unused heuristic POI calculations
    report["location_analysis"] = analyze_property_location_and_pois(
        prop,
        full_description=desc_clean,
        insights=insights,
        include_pois=False
    )
    new_prop_type = insights.get("corrected_property_type") or prop.get("property_type")
    new_year_built = int(insights["year_built_extracted"]) if insights.get("year_built_extracted") else prop.get("year_built")

    # Property plot/land area cleanup: only real land_area for houses/plots, clear synthetic placeholders for ETWs
    is_apt_type = any(k in (new_prop_type or "").lower() for k in ["wohnung", "paket", "etw", "apartment", "maisonette", "penthouse", "loft"])
    if insights.get("land_area_extracted") and not is_apt_type:
        new_land_area = float(insights["land_area_extracted"])
        new_parcel_area = new_land_area
        new_parcel_id = prop.get("parcel_id")
    elif is_apt_type:
        new_land_area = 0.0
        new_parcel_area = 0.0
        cur_pid = prop.get("parcel_id")
        new_parcel_id = None if (not cur_pid or str(cur_pid).startswith("KAT-")) else cur_pid
    else:
        new_land_area = float(prop.get("land_area") or 0.0)
        new_parcel_area = float(prop.get("parcel_area") or 0.0)
        cur_pid = prop.get("parcel_id")
        new_parcel_id = None if (not cur_pid or str(cur_pid).startswith("KAT-")) else cur_pid

    new_market_value = float(metrics.get("market_value") or prop.get("market_value") or 0.0)
    new_market_value_sqm = float(metrics.get("market_value_per_sqm") or prop.get("market_value_per_sqm") or 0.0)
    new_market_dev = float(metrics.get("market_deviation_percent") if metrics.get("market_deviation_percent") is not None else (prop.get("market_deviation_percent") or 0.0))

    img_json = json.dumps(img_report, ensure_ascii=False) if img_report else existing_img_json
    gallery_json = prop.get("gallery_images")
    cur_img_url = str(prop.get("image_url") or "")

    # Synchronize all verified insights, metadata, geo coordinates and metrics back into DB
    prop_price_val = float(prop.get("purchase_price", 0.0))
    new_state = metrics.get("state") or prop.get("state")
    cursor.execute("""
        UPDATE properties 
        SET ai_analysis = ?,
            image_analysis = ?,
            gallery_images = ?,
            image_url = COALESCE(NULLIF(?, ''), image_url),
            purchase_price = ?,
            current_rent = ?,
            expected_rent = ?,
            gross_yield = ?,
            monthly_cashflow = ?,
            is_rented = ?,
            is_private = ?,
            commission_percent = ?,
            city = ?,
            state = COALESCE(NULLIF(?, ''), state),
            address = ?,
            postal_code = COALESCE(NULLIF(?, ''), postal_code),
            lat = ?,
            lng = ?,
            property_type = ?,
            year_built = ?,
            land_area = ?,
            parcel_area = ?,
            parcel_id = ?,
            market_value = ?,
            market_value_per_sqm = ?,
            market_deviation_percent = ?
        WHERE id = ?
    """, (
        json.dumps(report, ensure_ascii=False),
        img_json,
        gallery_json,
        cur_img_url,
        prop_price_val,
        cur_rent_val,
        exp_rent_val,
        gross_yield_val,
        cashflow_val,
        is_rented_val,
        is_private_val,
        comm_pct_val,
        new_city,
        new_state,
        new_address,
        new_plz,
        new_lat,
        new_lng,
        new_prop_type,
        new_year_built,
        new_land_area,
        new_parcel_area,
        new_parcel_id,
        new_market_value,
        new_market_value_sqm,
        new_market_dev,
        property_id
    ))

    # Keep deal_alerts table synchronized with verified audited metrics
    cursor.execute("""
        UPDATE deal_alerts
        SET monthly_cashflow = ?,
            gross_yield = ?,
            market_discount_pct = ?
        WHERE property_id = ?
    """, (cashflow_val, gross_yield_val, new_market_dev, property_id))

    conn.commit()
    conn.close()

    return {
        "property_id": property_id,
        "ai_audit": report,
        "image_analysis": img_report,
        "missing_documents": report.get("missing_documents", []),
        "doc_checklist": report.get("doc_checklist", []),
        "document_request": report.get("document_request"),
        "property_updates": {
            "purchase_price": prop_price_val,
            "current_rent": cur_rent_val,
            "expected_rent": exp_rent_val,
            "gross_yield": gross_yield_val,
            "monthly_cashflow": cashflow_val,
            "is_rented": is_rented_val,
            "is_private": is_private_val,
            "commission_percent": comm_pct_val,
            "city": new_city,
            "address": new_address,
            "lat": new_lat,
            "lng": new_lng,
            "property_type": new_prop_type,
            "year_built": new_year_built,
            "land_area": new_land_area,
            "parcel_area": new_parcel_area,
            "parcel_id": new_parcel_id,
            "market_value": new_market_value,
            "market_value_per_sqm": new_market_value_sqm,
            "market_deviation_percent": new_market_dev,
            "image_url": cur_img_url,
            "gallery_images": json.loads(gallery_json) if isinstance(gallery_json, str) else (gallery_json or []),
        }
    }


class UpdatePriceRequest(BaseModel):
    purchase_price: float


@router.post("/{property_id}/update-price")
def update_property_purchase_price(property_id: int, payload: UpdatePriceRequest):
    """
    Manually or semi-automatically adjusts the property purchase price
    (e.g. to resolve an exposé text discrepancy) and re-runs the full AI audit & financial metrics.
    """
    if payload.purchase_price <= 0:
        raise HTTPException(status_code=400, detail="Ungültiger Kaufpreis")

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE properties SET purchase_price = ? WHERE id = ?", (payload.purchase_price, property_id))
    conn.commit()
    conn.close()

    # Immediately re-run audit with fresh price to recalculate all yields & cashflows
    return run_property_ai_audit(property_id, force_refresh=True)

def execute_property_image_analysis(
    property_id: int,
    api_key: Optional[str] = None,
    raise_on_error: bool = False,
    deep_analysis: bool = True,
) -> Dict[str, Any]:
    """
    Core synchronous implementation of property image analysis.
    Used by both the HTTP endpoint (raise_on_error=True) and background search_agent (raise_on_error=False).
    """
    conn = get_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM properties WHERE id = ?", (property_id,))
        row = cursor.fetchone()
        if not row:
            if raise_on_error:
                raise HTTPException(status_code=404, detail="Property not found")
            return {"property_id": property_id, "error": True, "error_message": "Property not found", "image_analysis": None}

        prop = apply_dynamic_days_online(dict(row))
        description = prop.get("description") or ""

        if api_key and ("..." in api_key or "***" in api_key or len(api_key.strip()) < 15):
            api_key = None
        if not api_key:
            active_prov = get_system_setting("active_ai_provider")
            if active_prov == "oneprovider":
                api_key = get_system_setting("oneprovider_api_key") or get_system_setting("gemini_api_key")
            elif active_prov == "gemini":
                api_key = get_system_setting("google_gemini_api_key") or get_system_setting("gemini_api_key")
            else:
                api_key = get_system_setting("oneprovider_api_key") or get_system_setting("google_gemini_api_key") or get_system_setting("gemini_api_key")
        if not api_key:
            api_key = os.getenv("ONEPROVIDER_API_KEY") or os.getenv("GEMINI_API_KEY")

        img_report = analyze_property_images(
            prop,
            full_description=description,
            api_key=api_key,
            deep_analysis=deep_analysis,
            force_vision=True,
        )

        if isinstance(img_report, dict) and (img_report.get("error") or img_report.get("vision_failed")):
            err_detail = img_report.get("error_message") or img_report.get("vision_error") or "Fehler bei der KI-Bildanalyse"
            if raise_on_error:
                raise HTTPException(status_code=400, detail=err_detail)
            return {"property_id": property_id, "error": True, "error_message": err_detail, "image_analysis": img_report}

        sanitize_image_report_tags(img_report)

        img_json = json.dumps(img_report, ensure_ascii=False)
        analyzed_urls = [
            p["url"] for p in img_report.get("analyzed_photos", [])
            if p.get("url") and "images.unsplash.com/photo-1560448204-e02f11c3d0e2" not in str(p["url"])
        ]
        gallery_json = json.dumps(analyzed_urls, ensure_ascii=False) if analyzed_urls else None

        # Also update ai_analysis if present (inkl. Upgrade von Fallback-Audits, CaPEx-Abgleich & Checkliste!)
        # Do not overwrite ai_analysis when Vision was explicitly skipped!
        ai_analysis_val = prop.get("ai_analysis")
        updated_ai_obj = None
        refreshed_property_updates = None
        if ai_analysis_val and not img_report.get("vision_skipped"):
            try:
                ai_data = json.loads(ai_analysis_val)
                was_fallback = not bool(ai_data.get("used_llm"))
                if was_fallback and api_key:
                    from app.ai_analyst import generate_ai_due_diligence_report
                    refreshed_report = generate_ai_due_diligence_report(
                        prop,
                        full_description=description,
                        api_key=api_key,
                        image_analysis=img_report,
                    )
                    if refreshed_report and isinstance(refreshed_report, dict):
                        ai_data = refreshed_report
                ai_data = reconcile_capex_with_images(ai_data, prop, img_report)
                ai_data.pop("vision_gated_skip", None)
                ai_data.pop("vision_skip_reason", None)
                doc_req = build_missing_documents_request(prop, ai_data)
                ai_data["missing_documents"] = doc_req.get("missing_documents", [])
                ai_data["doc_checklist"] = doc_req.get("missing_documents", [])
                ai_data["document_request"] = doc_req
                updated_ai_obj = ai_data
                ai_analysis_val = json.dumps(ai_data, ensure_ascii=False)
                if was_fallback and api_key and updated_ai_obj.get("metrics"):
                    met = updated_ai_obj.get("metrics") or {}
                    ins = updated_ai_obj.get("insights") or {}
                    new_prop_type = ins.get("corrected_property_type") or prop.get("property_type")
                    new_is_rented = 1 if met.get("is_rented", ins.get("is_rented", False)) else 0
                    new_comm = 0.0 if ins.get("commission_free") else float(ins.get("commission_percent", prop.get("commission_percent", 3.57)))
                    refreshed_property_updates = {
                        "current_rent": float(met.get("current_monthly_rent") or 0.0),
                        "expected_rent": float(met.get("expected_monthly_rent") or 0.0),
                        "gross_yield": float(met.get("gross_yield") or 0.0),
                        "monthly_cashflow": float(met.get("monthly_cashflow") or 0.0),
                        "is_rented": new_is_rented,
                        "is_private": 1 if ins.get("is_private") else 0,
                        "commission_percent": new_comm,
                        "property_type": new_prop_type,
                        "state": met.get("state") or prop.get("state") or "",
                        "market_value": float(met.get("market_value") or prop.get("market_value") or 0.0),
                        "market_value_per_sqm": float(met.get("market_value_per_sqm") or prop.get("market_value_per_sqm") or 0.0),
                        "market_deviation_percent": float(met.get("market_deviation_percent") if met.get("market_deviation_percent") is not None else (prop.get("market_deviation_percent") or 0.0)),
                    }
            except Exception as e:
                logger.warning(f"Error updating ai_analysis after image analysis for property {property_id}: {e}")

        if refreshed_property_updates:
            cursor.execute("""
                UPDATE properties
                SET image_analysis = ?,
                    gallery_images = COALESCE(?, gallery_images),
                    ai_analysis = COALESCE(?, ai_analysis),
                    current_rent = ?,
                    expected_rent = ?,
                    gross_yield = ?,
                    monthly_cashflow = ?,
                    is_rented = ?,
                    is_private = ?,
                    commission_percent = ?,
                    property_type = ?,
                    state = COALESCE(NULLIF(?, ''), state),
                    market_value = ?,
                    market_value_per_sqm = ?,
                    market_deviation_percent = ?
                WHERE id = ?
            """, (
                img_json,
                gallery_json,
                ai_analysis_val,
                refreshed_property_updates["current_rent"],
                refreshed_property_updates["expected_rent"],
                refreshed_property_updates["gross_yield"],
                refreshed_property_updates["monthly_cashflow"],
                refreshed_property_updates["is_rented"],
                refreshed_property_updates["is_private"],
                refreshed_property_updates["commission_percent"],
                refreshed_property_updates["property_type"],
                refreshed_property_updates["state"],
                refreshed_property_updates["market_value"],
                refreshed_property_updates["market_value_per_sqm"],
                refreshed_property_updates["market_deviation_percent"],
                property_id,
            ))
            cursor.execute("""
                UPDATE deal_alerts
                SET monthly_cashflow = ?,
                    gross_yield = ?,
                    market_discount_pct = ?
                WHERE property_id = ?
            """, (
                refreshed_property_updates["monthly_cashflow"],
                refreshed_property_updates["gross_yield"],
                refreshed_property_updates["market_deviation_percent"],
                property_id,
            ))
        else:
            cursor.execute("""
                UPDATE properties 
                SET image_analysis = ?,
                    gallery_images = COALESCE(?, gallery_images),
                    ai_analysis = COALESCE(?, ai_analysis)
                WHERE id = ?
            """, (img_json, gallery_json, ai_analysis_val, property_id))
        conn.commit()
    finally:
        conn.close()

    resp_payload = {
        "property_id": property_id,
        "image_analysis": img_report
    }
    if updated_ai_obj is not None:
        resp_payload["ai_audit"] = updated_ai_obj
        resp_payload["missing_documents"] = updated_ai_obj.get("missing_documents", [])
        resp_payload["doc_checklist"] = updated_ai_obj.get("doc_checklist", [])
        resp_payload["document_request"] = updated_ai_obj.get("document_request")
    if refreshed_property_updates is not None:
        resp_payload["property_updates"] = refreshed_property_updates
    return resp_payload


@router.post("/{property_id}/analyze-images")
def run_property_image_analysis(
    property_id: int,
    request: Request = None,
    payload: Optional[Dict[str, Any]] = Body(default=None),
):
    """
    Performs AI Computer Vision & Multimodal Image Analysis on the property photos on demand.
    Requires/uses a Gemini/OneProvider API-Key (from request body, header X-Gemini-API-Key, system settings, or env).
    """
    api_key = None
    if payload and isinstance(payload, dict):
        api_key = payload.get("api_key")
    if not api_key and request:
        api_key = request.headers.get("X-Gemini-API-Key")
    return execute_property_image_analysis(property_id, api_key=api_key, raise_on_error=True)

@router.get("/{property_id}/image-analysis")
def get_property_image_analysis(property_id: int):
    """
    Returns the visual AI image analysis for a property.
    If not yet analyzed on-demand, returns status 'pending'.
    """
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT image_analysis FROM properties WHERE id = ?", (property_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Property not found")

    if row[0]:
        try:
            img_data = json.loads(row[0])
            sanitize_image_report_tags(img_data)
            return {"property_id": property_id, "image_analysis": img_data, "status": "completed"}
        except Exception:
            pass

    return {"property_id": property_id, "image_analysis": None, "status": "pending"}

@router.get("/{property_id}/ai-audit")
def get_property_ai_audit(property_id: int):
    """
    Returns the AI audit report for a property. If not yet generated, generates it automatically.
    """
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT ai_analysis FROM properties WHERE id = ?", (property_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Property not found")

    if row[0]:
        try:
            ai_data = json.loads(row[0])
            if isinstance(ai_data, dict) and (not ai_data.get("missing_documents") or not ai_data.get("doc_checklist")):
                cursor.execute("SELECT * FROM properties WHERE id = ?", (property_id,))
                p_row = cursor.fetchone()
                if p_row:
                    doc_req = build_missing_documents_request(dict(p_row), ai_data)
                    ai_data["missing_documents"] = doc_req.get("missing_documents", [])
                    ai_data["doc_checklist"] = doc_req.get("missing_documents", [])
                    ai_data["document_request"] = doc_req
            conn.close()
            return {
                "property_id": property_id,
                "ai_audit": ai_data,
                "missing_documents": ai_data.get("missing_documents", []),
                "doc_checklist": ai_data.get("doc_checklist", []),
                "document_request": ai_data.get("document_request")
            }
        except Exception:
            pass

    conn.close()
    # If not present, run it
    return run_property_ai_audit(property_id=property_id, force_refresh=False)

@router.post("/run-all-ai-audits")
def run_all_ai_audits(force_refresh: bool = False):
    """
    Performs AI Due Diligence across all properties in the database:
    extracts cold rents, stated yields, WEG risks, CaPEx, and provisions status,
    and synchronizes all properties with their verified real-world metrics.
    """
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM properties")
    ids = [r[0] for r in cursor.fetchall()]
    conn.close()

    audited = 0
    results = []
    for prop_id in ids:
        try:
            res = run_property_ai_audit(property_id=prop_id, force_refresh=force_refresh)
            audited += 1
            results.append({
                "id": prop_id,
                "score": res["ai_audit"]["score"],
                "status": res["ai_audit"]["status"],
                "gross_yield": res["property_updates"]["gross_yield"],
                "current_rent": res["property_updates"]["current_rent"],
                "is_private": res["property_updates"]["is_private"],
                "commission_percent": res["property_updates"]["commission_percent"]
            })
        except Exception as e:
            logger.error(f"Error auditing property {prop_id}: {e}")

    return {
        "status": "success",
        "total_audited": audited,
        "results": results
    }

@router.post("/{property_id}/toggle-favorite")
def toggle_favorite(property_id: int):
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT is_favorite FROM properties WHERE id = ?", (property_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Property not found")

        new_state = 0 if row[0] == 1 else 1
        cursor.execute("UPDATE properties SET is_favorite = ? WHERE id = ?", (new_state, property_id))
        conn.commit()
    finally:
        conn.close()

    return {"id": property_id, "is_favorite": new_state}

@router.post("/{property_id}/notes")
def add_note(property_id: int, note_data: Dict[str, str] = Body(...)):
    note_text = note_data.get("note", "").strip()
    if not note_text:
        raise HTTPException(status_code=400, detail="Note cannot be empty")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO deal_notes (property_id, note) VALUES (?, ?)", (property_id, note_text))
        conn.commit()

        cursor.execute("SELECT * FROM deal_notes WHERE property_id = ? ORDER BY created_at DESC", (property_id,))
        notes = [dict(n) for n in cursor.fetchall()]
    finally:
        conn.close()

    return {"success": True, "notes": notes}

@router.post("/live-scrape")
def trigger_live_scrape(payload: Dict[str, Any] = Body(...), request: Request = None, background_tasks: BackgroundTasks = None):
    """
    Triggers live multi-portal scraping (Kleinanzeigen, ImmoScout24, Immowelt) for any German city,
    applies Cross-Portal Deal Fusion, enriches listings with cashflow and valuations,
    strictly filters out deals below min_yield or outside price criteria,
    and returns immediately to the UI while running deep AI audits in the background.
    """
    from app.scraper import scrape_multi_portal_deals, import_scraped_deals_returning_ids

    city = (payload.get("city") or "").strip()
    if not city:
        raise HTTPException(status_code=400, detail="Bitte geben Sie eine Stadt für die Live-Suche an.")
    query = payload.get("query", "").strip()
    limit = int(payload.get("limit", 30))
    analyze_ai = bool(payload.get("analyze_with_ai", True))

    min_yield = None
    if payload.get("min_yield") is not None and str(payload.get("min_yield")).strip() != "":
        try:
            min_yield = float(payload.get("min_yield"))
        except (ValueError, TypeError):
            pass

    yield_basis = str(payload.get("yield_basis") or "any").strip().lower()

    min_price = None
    if payload.get("min_price") is not None and str(payload.get("min_price")).strip() != "":
        try:
            min_price = float(payload.get("min_price"))
        except (ValueError, TypeError):
            pass

    max_price = None
    if payload.get("max_price") is not None and str(payload.get("max_price")).strip() != "":
        try:
            max_price = float(payload.get("max_price"))
        except (ValueError, TypeError):
            pass

    if not city:
        raise HTTPException(status_code=400, detail="City name is required")

    raw_r = payload.get("radius_km")
    eff_radius_km = int(raw_r) if raw_r is not None and str(raw_r).strip() != "" else 25

    req_portals = payload.get("portals")
    if not req_portals and payload.get("foreclosure_only"):
        req_portals = ["zvg-portal"]

    deals = scrape_multi_portal_deals(
        city=city,
        query=query,
        portals=req_portals,
        max_results=limit,
        min_yield=min_yield,
        yield_basis=yield_basis,
        min_price=min_price,
        max_price=max_price,
        postal_code=(payload.get("postal_code") or "").strip() or None,
        radius_km=eff_radius_km,
        property_type=(payload.get("property_type") or "all").strip()
    )
    new_ids = import_scraped_deals_returning_ids(deals)
    saved_count = len(new_ids)

    # Run AI text & due diligence analysis in background so search responds in < 3 seconds
    if analyze_ai and new_ids:
        header_api_key = request.headers.get("X-Gemini-API-Key") if request else None

        def _bg_audit_batch(pids: List[int], api_key_override: Optional[str]):
            bg_payload = {"api_key": api_key_override} if api_key_override else None
            for pid in pids:
                try:
                    run_property_ai_audit(property_id=pid, force_refresh=True, request=None, payload=bg_payload)
                except Exception as exc:
                    print(f"Auto AI-Audit failed for newly scraped deal #{pid}: {exc}")

        if background_tasks:
            background_tasks.add_task(_bg_audit_batch, new_ids, header_api_key)
        else:
            threading.Thread(target=_bg_audit_batch, args=(new_ids, header_api_key), daemon=True).start()

    criteria_str = []
    if min_yield is not None:
        criteria_str.append(f"≥ {min_yield:.1f}% Rendite")
    if max_price is not None:
        criteria_str.append(f"bis {max_price:,.0f} €")
    crit_info = f" ({', '.join(criteria_str)})" if criteria_str else ""

    return {
        "status": "success",
        "city": city,
        "found": len(deals),
        "imported": saved_count,
        "analyzed_ids": new_ids,
        "message": f"{saved_count} neue passende Live-Deals in {city}{crit_info} gefunden und importiert!"
    }


@router.post("/import-url")
def import_property_from_url(payload: Dict[str, Any] = Body(...), request: Request = None):
    """
    Imports a listing directly by its portal URL (Kleinanzeigen, ImmoScout24, Immowelt).
    Fetches the exposé live, extracts pricing, space, rooms, location and full description,
    runs the complete AI Due Diligence Audit immediately, saves the property into the pipeline,
    and returns the complete deal object.
    """
    from datetime import datetime
    from app.scrapers.immoscout import fetch_immoscout_expose
    from app.scrapers.immowelt import fetch_immowelt_expose
    from app.geo_resolver import resolve_location_and_tax, resolve_city_coordinates, ensure_distinct_coord

    from app.network_security import validate_external_url
    raw_url = (payload.get("url") or "").strip()
    try:
        raw_url = validate_external_url(raw_url)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))

    conn = get_connection()
    existing_id = None
    existing_force = False
    try:
        cursor = conn.cursor()
        # 1. Check if already in DB
        cursor.execute("SELECT * FROM properties WHERE portal_url = ?", (raw_url,))
        existing = cursor.fetchone()
        if existing:
            existing_id = existing["id"]
            cur_t = existing["title"] or ""
            existing_force = True if (not cur_t or cur_t.lower() == "beschreibung" or existing["purchase_price"] <= 0) else False
    finally:
        conn.close()

    if existing_id is not None:
        audit_res = run_property_ai_audit(existing_id, force_refresh=existing_force, request=request)
        conn2 = get_connection()
        try:
            c2 = conn2.cursor()
            c2.execute("SELECT * FROM properties WHERE id = ?", (existing_id,))
            updated_row = apply_dynamic_days_online(dict(c2.fetchone()))
        finally:
            conn2.close()
        return {
            "status": "already_exists",
            "message": f"Dieses Inserat existiert bereits in Ihrer Pipeline (Deal #{existing_id}).",
            "property_id": existing_id,
            "property": updated_row,
            "ai_audit": audit_res.get("ai_audit")
        }

    # 2. Identify portal and fetch listing data
    url_lower = raw_url.lower()
    source_portal = "Kleinanzeigen"
    title = "Importiertes Inserat"
    description = ""
    price = 0.0
    sqm = 0.0
    land_area = 0.0
    rooms = 2.0
    year_built = 1980
    condition = "Gepflegt"
    address = ""
    postal_code = ""
    city = ""
    img_url = "https://images.unsplash.com/photo-1560448204-e02f11c3d0e2?w=800"
    lat = None
    lng = None
    gallery_images = []
    details: Dict[str, Any] = {}
    explicit_comm_pct: Optional[float] = None
    current_rent = 0.0
    is_rented_flag = 0
    explicit_is_private: Optional[int] = None
    explicit_is_foreclosure: Optional[int] = None
    hausgeld = 0.0

    if "immobilienscout24.de" in url_lower:
        source_portal = "ImmoScout24"
        scout_res = fetch_immoscout_expose(raw_url)
        if not scout_res.get("success"):
            err_msg = scout_res.get("error") or "ImmoScout24 Inserat konnte nicht ausgelesen werden (möglicherweise offline oder ungültige Scout-ID)."
            raise HTTPException(status_code=422, detail=f"Import fehlgeschlagen: {err_msg}")
        title = scout_res.get("title") or title
        description = scout_res.get("description") or ""
        addr_str = scout_res.get("address") or ""
        address = addr_str
        lat = scout_res.get("lat")
        lng = scout_res.get("lng")
        if scout_res.get("price", 0) > 0:
            price = scout_res["price"]
        if scout_res.get("living_space", 0) > 0:
            sqm = scout_res["living_space"]
        if scout_res.get("rooms", 0) > 0:
            rooms = scout_res["rooms"]
        if scout_res.get("pictures"):
            gallery_images = scout_res["pictures"]
            img_url = gallery_images[0]
        details = scout_res.get("details") or {}
        for k, v in details.items():
            kl = k.lower()
            vl = str(v).lower()
            if price <= 0 and ("kaufpreis" in kl or kl == "preis") and "m²" not in kl and "stellplatz" not in kl and "garage" not in kl and "miete" not in kl and "/m²" not in vl:
                no_dec = re.sub(r",\d{1,2}\b", "", str(v))
                m = re.search(r"([\d\.]+)", no_dec)
                if m:
                    try:
                        price = float(m.group(1).replace(".", ""))
                    except ValueError:
                        pass
            elif sqm <= 0 and ("wohnfläche" in kl or kl == "fläche") and "grundstück" not in kl and "nutz" not in kl:
                m = re.search(r"([\d,\.]+)", str(v))
                if m:
                    try:
                        sqm = float(m.group(1).replace(".", "").replace(",", "."))
                    except ValueError:
                        pass
            elif rooms <= 0 and "zimmer" in kl:
                m = re.search(r"([\d,\.]+)", str(v))
                if m:
                    try:
                        rooms = float(m.group(1).replace(",", "."))
                    except ValueError:
                        pass
        plz_m = re.search(r"\b(\d{5})\s+([^,|(\n\r]+)", addr_str)
        if plz_m:
            postal_code = plz_m.group(1).strip()
            city = re.sub(r"\s+", " ", plz_m.group(2)).strip(" -")

    elif "immowelt.de" in url_lower:
        source_portal = "Immowelt"
        iw_res = fetch_immowelt_expose(raw_url)
        if not iw_res.get("success"):
            err_msg = iw_res.get("error") or "Immowelt Inserat konnte nicht ausgelesen werden (möglicherweise offline oder Zugriff blockiert)."
            raise HTTPException(status_code=422, detail=f"Import fehlgeschlagen: {err_msg}")
        title = iw_res.get("title") or "Immowelt Angebot"
        description = iw_res.get("description") or ""
        if iw_res.get("price", 0) > 0:
            price = float(iw_res["price"])
        if iw_res.get("living_space", 0) > 0:
            sqm = float(iw_res["living_space"])
        if iw_res.get("rooms", 0) > 0:
            rooms = float(iw_res["rooms"])
        if iw_res.get("year_built", 0) > 0:
            year_built = int(iw_res["year_built"])
        if iw_res.get("postal_code"):
            postal_code = iw_res["postal_code"]
        if iw_res.get("city"):
            city = iw_res["city"]
        if iw_res.get("district"):
            address = f"{postal_code} {city}-{iw_res['district']}"
        if iw_res.get("images"):
            gallery_images = iw_res["images"]
            if iw_res.get("image_url"):
                img_url = iw_res["image_url"]
            elif gallery_images:
                img_url = gallery_images[0]
        if iw_res.get("energy_certificate"):
            details["energy_certificate"] = iw_res["energy_certificate"]

    elif "zvg-portal.de" in url_lower:
        source_portal = "ZVG-Portal"
        from app.scrapers.zvg import fetch_zvg_expose
        zvg_res = fetch_zvg_expose(raw_url)
        if not zvg_res.get("success"):
            err_msg = zvg_res.get("error") or "ZVG-Verfahren konnte nicht ausgelesen werden (aufgehoben oder ungültige ID)."
            raise HTTPException(status_code=422, detail=f"Import fehlgeschlagen: {err_msg}")
        title = zvg_res.get("title") or "ZVG Zwangsversteigerung"
        description = zvg_res.get("description") or ""
        if zvg_res.get("price", 0) > 0:
            price = float(zvg_res["price"])
        if zvg_res.get("living_space", 0) > 0:
            sqm = float(zvg_res["living_space"])
        if zvg_res.get("rooms", 0) > 0:
            rooms = float(zvg_res["rooms"])
        if (zvg_res.get("year_built") or 0) > 0:
            year_built = int(zvg_res["year_built"])
        if zvg_res.get("postal_code"):
            postal_code = zvg_res["postal_code"]
        if zvg_res.get("city"):
            city = zvg_res["city"]
        if zvg_res.get("address"):
            address = zvg_res["address"]
        details = zvg_res.get("details") or {}

    elif "kip.net" in url_lower:
        source_portal = "KIP"
        from app.scrapers.kip import fetch_kip_expose
        kip_res = fetch_kip_expose(raw_url)
        if not kip_res.get("success"):
            err_msg = kip_res.get("error") or "KIP-Inserat konnte nicht ausgelesen werden (offline oder ungültige URL)."
            raise HTTPException(status_code=422, detail=f"Import fehlgeschlagen: {err_msg}")
        title = kip_res.get("title") or "KIP Immobilienangebot"
        description = kip_res.get("description") or ""
        if kip_res.get("price", 0) > 0:
            price = float(kip_res["price"])
        if kip_res.get("living_space", 0) > 0:
            sqm = float(kip_res["living_space"])
        if kip_res.get("land_area", 0) > 0:
            land_area = float(kip_res["land_area"])
        if kip_res.get("rooms", 0) > 0:
            rooms = float(kip_res["rooms"])
        if (kip_res.get("year_built") or 0) > 0:
            year_built = int(kip_res["year_built"])
        if kip_res.get("condition"):
            condition = kip_res["condition"]
        if kip_res.get("postal_code"):
            postal_code = kip_res["postal_code"]
        if kip_res.get("city"):
            city = kip_res["city"]
        if kip_res.get("address"):
            address = kip_res["address"]
        lat = kip_res.get("lat")
        lng = kip_res.get("lng")
        if kip_res.get("images"):
            gallery_images = kip_res["images"]
            img_url = kip_res.get("image_url") or gallery_images[0]
        details = kip_res.get("details") or {}
        if kip_res.get("commission_percent") is not None:
            explicit_comm_pct = float(kip_res["commission_percent"])
        current_rent = float(kip_res.get("current_rent") or 0.0)
        is_rented_flag = int(kip_res.get("is_rented") or (current_rent > 0))
        explicit_is_private = int(kip_res.get("is_private") or 0)
        explicit_is_foreclosure = int(kip_res.get("is_foreclosure") or 0)
        hausgeld = float(kip_res.get("hausgeld") or 0.0)

    elif "ohne-makler.net" in url_lower:
        source_portal = "ohne-makler.net"
        from app.scrapers.ohne_makler import fetch_ohne_makler_expose
        om_res = fetch_ohne_makler_expose(raw_url)
        if not om_res.get("success"):
            err_msg = om_res.get("error") or "ohne-makler.net Inserat konnte nicht ausgelesen werden (offline oder ungültige URL)."
            raise HTTPException(status_code=422, detail=f"Import fehlgeschlagen: {err_msg}")
        title = om_res.get("title") or "ohne-makler.net Angebot"
        description = om_res.get("description") or ""
        if om_res.get("price", 0) > 0:
            price = float(om_res["price"])
        if om_res.get("living_space", 0) > 0:
            sqm = float(om_res["living_space"])
        if om_res.get("land_area", 0) > 0:
            land_area = float(om_res["land_area"])
        if om_res.get("rooms", 0) > 0:
            rooms = float(om_res["rooms"])
        if (om_res.get("year_built") or 0) > 0:
            year_built = int(om_res["year_built"])
        if om_res.get("condition"):
            condition = om_res["condition"]
        if om_res.get("postal_code"):
            postal_code = om_res["postal_code"]
        if om_res.get("city"):
            city = om_res["city"]
        if om_res.get("address"):
            address = om_res["address"]
        lat = om_res.get("lat")
        lng = om_res.get("lng")
        if om_res.get("images"):
            gallery_images = om_res["images"]
            img_url = om_res.get("image_url") or gallery_images[0]
        details = om_res.get("details") or {}
        if om_res.get("commission_percent") is not None:
            explicit_comm_pct = float(om_res["commission_percent"])
        current_rent = float(om_res.get("current_rent") or 0.0)
        is_rented_flag = int(om_res.get("is_rented") or (current_rent > 0))
        explicit_is_private = int(om_res.get("is_private") or 1)
        explicit_is_foreclosure = 0
        hausgeld = float(om_res.get("hausgeld") or 0.0)

    else:
        if "kleinanzeigen" in url_lower:
            source_portal = "Kleinanzeigen"
        live_check = check_portal_url_live(raw_url, source_portal)
        if not live_check.get("is_online"):
            status_msg = live_check.get("status_message") or "Inserat ist offline oder nicht erreichbar."
            raise HTTPException(status_code=422, detail=f"Import fehlgeschlagen: {status_msg}")
        if live_check.get("title"):
            title = live_check["title"]
        if live_check.get("price", 0) > 0:
            price = float(live_check["price"])
        description = live_check.get("description") or ""
        lat = live_check.get("lat")
        lng = live_check.get("lng")
        if live_check.get("postal_code"):
            postal_code = live_check["postal_code"]
        if live_check.get("locality"):
            city = live_check["locality"]
        if live_check.get("street_address"):
            address = live_check["street_address"]
        if live_check.get("gallery_images"):
            gallery_images = live_check["gallery_images"]
            if live_check.get("image_url"):
                img_url = live_check["image_url"]
            elif gallery_images:
                img_url = gallery_images[0]
        details = live_check.get("details") or {}
        for k, v in details.items():
            kl = k.lower()
            vl = str(v).lower()
            if ("preis" in kl or "kaufpreis" in kl) and "m²" not in kl and "stellplatz" not in kl and "garage" not in kl and "/m²" not in vl:
                no_dec = re.sub(r",\d{1,2}\b", "", str(v))
                m = re.search(r"([\d\.]+)", no_dec)
                if m:
                    try:
                        price = float(m.group(1).replace(".", ""))
                    except ValueError:
                        pass
            elif "wohnfläche" in kl and "grundstück" not in kl and "nutz" not in kl:
                m = re.search(r"([\d,\.]+)", str(v))
                if m:
                    try:
                        sqm = float(m.group(1).replace(".", "").replace(",", "."))
                    except ValueError:
                        pass
            elif "zimmer" in kl:
                m = re.search(r"([\d,\.]+)", str(v))
                if m:
                    try:
                        rooms = float(m.group(1).replace(",", "."))
                    except ValueError:
                        pass

    # 3. Fallback extraction from description text if fields were missing
    combined_all = f"{title}\n{description}"
    if price <= 0:
        p_match = re.search(r"(?:kaufpreis|preis|vb)?[^\d\n\r]{0,10}(\d{2,3}(?:\.\d{3})+)\s*€", combined_all, re.IGNORECASE)
        if p_match:
            try:
                price = float(p_match.group(1).replace(".", ""))
            except ValueError:
                pass

    if sqm <= 0:
        sq_match = re.search(r"(\d+(?:[\.,]\d+)?)\s*m²", combined_all, re.IGNORECASE)
        if sq_match:
            try:
                sqm = float(sq_match.group(1).replace(".", "").replace(",", "."))
            except ValueError:
                pass

    if not city:
        plz_match = re.search(r"\b(\d{5})\s+([^,|(\n\r]{2,40})", combined_all)
        if plz_match:
            postal_code = plz_match.group(1).strip()
            city = re.sub(r"\s+", " ", plz_match.group(2)).strip(" -")

    # 4. Strict Validation: Fail fast with clear error message instead of dummy fallbacks
    missing_fields = []
    if price <= 0:
        missing_fields.append("Kaufpreis")
    if sqm <= 0:
        missing_fields.append("Wohnfläche")
    if not city:
        missing_fields.append("Stadt/Ort")

    if missing_fields:
        err_detail = f"Die folgenden Pflichtangaben konnten aus dem Inserat nicht ausgelesen werden: {', '.join(missing_fields)}."
        logger.warning(f"Expose import missing mandatory fields for {source_portal}: {err_detail}")
        raise HTTPException(
            status_code=422,
            detail=f"Import fehlgeschlagen: {err_detail} Bitte prüfen Sie das Inserat auf dem Portal."
        )

    geo_info = resolve_location_and_tax(postal_code=postal_code, city=city)
    state = geo_info["state"]
    if not postal_code and geo_info.get("postal_code"):
        postal_code = geo_info["postal_code"]

    if not address:
        address = f"{postal_code} {city}".strip()

    if lat is None or lng is None:
        lat, lng = resolve_city_coordinates(city=city, postal_code=postal_code, street=address)

    # Ensure title is never a generic placeholder
    title = extract_clean_listing_title(raw_url, title, description, city, rooms, sqm)

    # Detect actual property & building type instead of hardcoding Eigentumswohnung
    details_str = " ".join(f"{k} {v}" for k, v in details.items()).lower()
    type_probe = f"{title} {url_lower} {details_str}".lower()
    detected_prop_type = "Eigentumswohnung"
    detected_bldg_type = "Etagenwohnung"
    if any(k in type_probe for k in ("mehrfamilienhaus", "zinshaus", "renditehaus", "mfh", "wohn- und geschäftshaus")):
        detected_prop_type = "Mehrfamilienhaus"
        detected_bldg_type = "Mehrfamilienhaus"
    elif any(k in type_probe for k in ("einfamilienhaus", "doppelhaushälfte", "doppelhaus", "reihenhaus", "bungalow", "stadthaus", "zweifamilienhaus", "efh")):
        detected_prop_type = "Einfamilienhaus"
        detected_bldg_type = "Haus"
    elif any(k in type_probe for k in ("baugrundstück", "bauplatz", "grundstück zum kauf")) and not any(w in type_probe for w in ("wohnung", "haus", "maisonette", "penthouse")):
        detected_prop_type = "Grundstück"
        detected_bldg_type = "Grundstück"
    elif "maisonette" in type_probe:
        detected_prop_type = "Maisonette"
        detected_bldg_type = "Maisonette"
    elif "penthouse" in type_probe:
        detected_prop_type = "Penthouse"
        detected_bldg_type = "Penthouse"

    benchmark = evaluate_property_valuation(city, sqm, price, property_type=detected_prop_type, postal_code=postal_code, state=state)
    expected_rent_per_sqm = benchmark.get("expected_rent_per_sqm", 11.50)
    expected_rent = round(sqm * expected_rent_per_sqm, 2) if detected_prop_type != "Grundstück" else 0.0
    gross_yield = round(((expected_rent * 12.0) / price) * 100.0, 2) if (price > 0 and expected_rent > 0) else 0.0

    cf = calculate_cashflow(
        price=price,
        rent=expected_rent,
        city=city,
        state=state,
        postal_code=postal_code,
        living_space=sqm,
        commission_percent=(
            explicit_comm_pct
            if explicit_comm_pct is not None
            else (0.0 if ("provisionsfrei" in combined_all.lower() or "ohne provision" in combined_all.lower() or "zvg-portal.de" in url_lower) else 3.57)
        ),
        additional_costs=max(50.0, round(hausgeld * 0.35, 2)) if hausgeld > 0 else 50.0,
    )
    monthly_cashflow = cf.get("monthly_cashflow", 0.0)

    is_foreclosure_val = (
        explicit_is_foreclosure
        if explicit_is_foreclosure is not None
        else (1 if ("zvg-portal.de" in url_lower or "zwangsversteigerung" in combined_all.lower() or re.search(r"\bzvg\b", combined_all.lower())) else 0)
    )
    is_private = (
        explicit_is_private
        if explicit_is_private is not None
        else (1 if ("provisionsfrei" in combined_all.lower() or "privatverkauf" in combined_all.lower() or "von privat" in combined_all.lower() or "ohne provision" in combined_all.lower()) else 0)
    )
    comm_pct = (
        explicit_comm_pct
        if explicit_comm_pct is not None
        else (0.0 if (is_private or is_foreclosure_val) else 3.57)
    )

    tags = ["URL Import", source_portal, state]
    if is_foreclosure_val:
        tags.append("ZVG Schnäppchen")
    if gross_yield >= 5.5:
        tags.append("Top-Rendite")

    conn_ins = get_connection()
    try:
        cursor = conn_ins.cursor()
        cursor.execute("SELECT lat, lng FROM properties WHERE lat IS NOT NULL AND lng IS NOT NULL")
        occupied_coords = {(round(float(r[0]), 4), round(float(r[1]), 4)) for r in cursor.fetchall()}
        clean_lat, clean_lng = ensure_distinct_coord(lat, lng, occupied_coords, seed=999)

        from app.datetime_utils import get_berlin_now_str, get_berlin_today_str
        now_str = get_berlin_now_str()
        sp_json = json.dumps([{"portal": source_portal, "url": raw_url, "price": price}])

        cursor.execute("""
            INSERT INTO properties (
                title, address, postal_code, city, state, country, property_type, building_type,
                rooms, living_space, land_area, year_built, condition, purchase_price, original_price,
                price_drop_amount, price_drop_percent, commission_percent, current_rent, expected_rent,
                gross_yield, monthly_cashflow, market_value, market_value_per_sqm, market_deviation_percent,
                source_portal, portal_url, image_url, days_online, first_seen_date, is_private,
                is_rented, is_foreclosure, is_favorite, pipeline_stage, tags, lat, lng, parcel_id,
                parcel_area, is_online, availability_status, status_message, last_checked_at, live_search_url,
                description, gallery_images, source_portals
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?
            )
        """, (
            title, address, postal_code, city, state, "DE",
            detected_prop_type, detected_bldg_type,
            rooms, sqm, land_area, year_built, condition,
            price, price, 0.0, 0.0, comm_pct,
            current_rent, expected_rent, gross_yield, monthly_cashflow,
            benchmark.get("estimated_market_value", price),
            benchmark.get("estimated_market_value_per_sqm", 2800.0),
            benchmark.get("market_deviation_percent", 0.0),
            source_portal, raw_url, img_url,
            0, get_berlin_today_str(),
            is_private, is_rented_flag, is_foreclosure_val, 0, "neu",
            json.dumps(tags, ensure_ascii=False),
            clean_lat, clean_lng, None, 0.0,
            1, "online", "Live importiert & verifiziert",
            now_str, raw_url,
            description, json.dumps(gallery_images), sp_json
        ))
        new_prop_id = cursor.lastrowid
        conn_ins.commit()
    finally:
        conn_ins.close()

    # 4. Trigger full AI Due Diligence Audit immediately (already fetched description & gallery above!)
    audit_res = {}
    try:
        audit_res = run_property_ai_audit(new_prop_id, force_refresh=False, request=request)
    except Exception as e:
        print(f"Error running initial AI audit on imported deal #{new_prop_id}: {e}")

    conn_read = get_connection()
    try:
        c_read = conn_read.cursor()
        c_read.execute("SELECT * FROM properties WHERE id = ?", (new_prop_id,))
        final_prop = apply_dynamic_days_online(dict(c_read.fetchone()))
    finally:
        conn_read.close()

    return {
        "status": "success",
        "message": f"Inserat von {source_portal} erfolgreich importiert und per KI analysiert!",
        "property_id": new_prop_id,
        "property": final_prop,
        "ai_audit": audit_res.get("ai_audit")
    }

@router.delete("/all")
def delete_all_properties_endpoint(clear_alerts: bool = True, clear_seen: bool = True):
    """Löscht alle Inserate / Deals aus der Datenbank"""
    from app.database import delete_all_properties
    deleted = delete_all_properties(clear_alerts=clear_alerts, clear_seen=clear_seen)
    return {
        "status": "success",
        "deleted_count": deleted,
        "message": f"Alle {deleted} Inserate wurden erfolgreich aus der Datenbank entfernt."
    }

@router.delete("/{property_id}")
def delete_property(property_id: int):
    """Delete a single property from the database"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, title FROM properties WHERE id = ?", (property_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Property not found")

        cursor.execute("DELETE FROM deal_alerts WHERE property_id = ?", (property_id,))
        cursor.execute("DELETE FROM deal_notes WHERE property_id = ?", (property_id,))
        cursor.execute("DELETE FROM properties WHERE id = ?", (property_id,))
        conn.commit()
    finally:
        conn.close()

    return {"status": "success", "deleted_id": property_id, "message": f"Deal #{property_id} erfolgreich gelöscht."}

@router.post("/delete-offline")
def delete_all_offline_properties():
    """Bulk delete all properties that are marked as deactivated / offline"""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM properties WHERE is_online = 0")
        offline_ids = [r[0] for r in cursor.fetchall()]

        if offline_ids:
            placeholders = ",".join("?" * len(offline_ids))
            cursor.execute(f"DELETE FROM deal_alerts WHERE property_id IN ({placeholders})", offline_ids)
            cursor.execute(f"DELETE FROM deal_notes WHERE property_id IN ({placeholders})", offline_ids)
            cursor.execute(f"DELETE FROM properties WHERE id IN ({placeholders})", offline_ids)
            conn.commit()
    finally:
        conn.close()
    return {
        "status": "success",
        "deleted_count": len(offline_ids),
        "deleted_ids": offline_ids,
        "message": f"{len(offline_ids)} deaktivierte Deals wurden gelöscht."
    }
