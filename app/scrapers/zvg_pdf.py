"""
ZVG-Portal PDF Parser & Image Extractor for ImmoMetrica.
Extracts structured valuation metrics, risks (Abt. II, Bauschäden, Liquidationsobjekt),
a compact cost-saving LLM digest, and embedded photos/floorplans from judicial
ZVG Gutachten PDFs without wasting API tokens on boilerplate legal pages.
"""

import copy
import hashlib
import io
import logging
import os
import re
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import PIL.Image
from pypdf import PdfReader

from app.database import DB_PATH

logger = logging.getLogger("immometrica.scraper.zvg_pdf")

_PDF_CACHE_LOCK = threading.Lock()
_PDF_BUNDLE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_PDF_CACHE_TTL_SEC = 1800.0
_PDF_CACHE_MAX = 24

_PHOTO_PAGE_KEYWORDS = (
    "fotodokumentation",
    "lichtbild",
    "schadensbild",
    "straßenansicht",
    "hauseingang",
    "innenansicht",
    "hofansicht",
    "treppenhaus",
)
_MAP_PAGE_KEYWORDS = (
    "stadtplan",
    "tim-online",
    "flurkarte",
    "liegenschaftskataster",
    "umgebungslärm",
    "lärmkarte",
    "wohnlagenkarte",
    "gefährdungspotential",
    "flächennutzungsplan",
    "bodenrichtwertkarte",
)

_IMAGE_NAME_RE = re.compile(r"^p\d+_img\d+\.(jpg|jpeg|png|webp)$", re.IGNORECASE)
_DIGITS_RE = re.compile(r"^\d{1,12}$")
_LAND_RE = re.compile(r"^[a-z]{2,3}$")


def get_zvg_media_dir() -> str:
    """Return persistent directory for cached ZVG PDF photos alongside active DB."""
    db_path = os.getenv("DATABASE_PATH") or DB_PATH
    base_dir = os.path.dirname(os.path.abspath(db_path))
    media_dir = os.path.join(base_dir, "zvg_media")
    os.makedirs(media_dir, exist_ok=True)
    return media_dir


def resolve_cached_zvg_photo_path(zvg_id: str, filename: str) -> Optional[str]:
    """Validate ZVG media identifiers strictly and return path if present on disk."""
    z_clean = str(zvg_id or "").strip()
    f_clean = str(filename or "").strip()
    if not _DIGITS_RE.fullmatch(z_clean) or not _IMAGE_NAME_RE.fullmatch(f_clean):
        return None
    base_dir = os.path.abspath(get_zvg_media_dir())
    target = os.path.abspath(os.path.join(base_dir, z_clean, f_clean))
    if not target.startswith(base_dir + os.sep):
        return None
    return target if os.path.isfile(target) else None


def extract_local_zvg_photo_bytes(url: str) -> Optional[bytes]:
    """Read extracted ZVG photo bytes directly from disk when URL targets /api/properties/zvg-photo."""
    if not url or "/api/properties/zvg-photo" not in str(url):
        return None
    try:
        parsed = urllib.parse.urlsplit(str(url))
        qs = dict(urllib.parse.parse_qsl(parsed.query))
        path = resolve_cached_zvg_photo_path(qs.get("zvg_id", ""), qs.get("name", ""))
        if path:
            with open(path, "rb") as f:
                return f.read()
    except Exception as exc:
        logger.debug(f"Could not load cached ZVG photo for {url}: {exc}")
    return None


def _parse_de_number(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    txt = str(raw).replace("\xa0", " ").strip()
    m = re.search(r"(\d[\d\.]*(?:,\d+)?)", txt)
    if not m:
        return None
    num = m.group(1)
    if "," in num:
        num = num.replace(".", "").replace(",", ".")
    elif num.count(".") >= 1 and len(num.split(".")[-1]) == 3:
        num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return None


def _extract_value_near_label(text: str, label_patterns: List[str], max_val: float = 50_000_000.0) -> Optional[float]:
    for pat in label_patterns:
        m = re.search(pat, text, flags=re.IGNORECASE | re.DOTALL)
        if m:
            val = _parse_de_number(m.group(1))
            if val is not None and 0 < val <= max_val:
                return val
    return None


def _classify_pdf_page_images(page_text: str) -> str:
    low = (page_text or "").lower()
    if re.search(r"\b(?:bauzeichnung|grundriss(?:e|zeichnung(?:en)?)?)\b", low) or "anlage 2: ungeprüfte bauzeichnungen" in low:
        return "blueprint"
    if any(k in low for k in _MAP_PAGE_KEYWORDS):
        return "map"
    if any(k in low for k in _PHOTO_PAGE_KEYWORDS):
        return "photo"
    return "other"


def _extract_pdf_page_captions(page_text: str) -> List[str]:
    captions: List[str] = []
    for line in (page_text or "").splitlines():
        clean = re.sub(r"\s+", " ", line).strip()
        if re.match(r"^(?:Bild|Foto|Abb\.?)\s*\d+\s*[:.\-]", clean, re.IGNORECASE):
            captions.append(clean[:140])
    return captions


def _save_pdf_image_as_jpeg(raw_data: bytes, target_path: str) -> Tuple[bool, int, int]:
    """Convert embedded PDF image to optimized JPEG (max 1200px) cleanly."""
    try:
        img = PIL.Image.open(io.BytesIO(raw_data)).convert("RGB")
        w, h = img.size
        if min(w, h) < 180 or max(w, h) < 220:
            return False, w, h
        if max(w, h) > 1200:
            img.thumbnail((1200, 1200), PIL.Image.Resampling.LANCZOS)
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        img.save(target_path, format="JPEG", quality=82, optimize=True)
        return True, w, h
    except Exception:
        return False, 0, 0


def _collect_fast_xobjects(page: Any) -> List[Tuple[int, int, Optional[str], bytes]]:
    """
    Inspect page XObject image streams without decompressing non-image or tiny assets.
    Returns list of (width, height, filter_name, raw_bytes_or_empty).
    """
    items: List[Tuple[int, int, Optional[str], bytes]] = []
    res = page.get("/Resources") if hasattr(page, "get") else None
    if not res:
        return items
    xobj = res.get("/XObject") if hasattr(res, "get") else None
    if not xobj:
        return items
    try:
        xo = xobj.get_object()
    except Exception:
        return items

    for _, ref in xo.items():
        try:
            obj = ref.get_object()
            if obj.get("/Subtype") != "/Image":
                continue
            w = int(obj.get("/Width", 0) or 0)
            h = int(obj.get("/Height", 0) or 0)
            if min(w, h) < 180 or max(w, h) < 220:
                continue
            flt = obj.get("/Filter")
            if isinstance(flt, list) and flt:
                flt_name = str(flt[0])
            else:
                flt_name = str(flt) if flt else None
            raw = obj.get_data() if flt_name == "/DCTDecode" and max(w, h) <= 1200 else b""
            items.append((w, h, flt_name, raw))
        except Exception:
            continue
    return items


def _build_compact_pdf_digest(page_texts: List[Tuple[int, str]], max_chars: int = 18000) -> str:
    """
    Build a dense fact-focused extract from relevant Gutachten pages so LLM calls
    avoid paying tokens for § 194 BauGB / ImmoWertV legal textbook boilerplate.
    """
    priority_markers = (
        ("Übersichtsblatt & Kurzbeschreibung", ("übersichtsblatt", "kurzbeschreibung", "verkehrswert")),
        ("Grundbuch Abt. II / Baulasten / Altlasten", ("abteilung ii", "baulastenverzeichnis", "altlasten", "denkmalschutz", "flächennutzungsplan", "liquidationsobjekt")),
        ("Gebäudebeschreibung & Bauschäden", ("bauschäden", "baumängel", "instandhaltungsstau", "bauzahlen", "wohnfläche", "nutzungseinheiten", "heizung", "dach:")),
        ("Ertragswert & Mieten", ("ertragswertberechnung", "jahresrohertrag", "nettokaltmiete", "reinertrag", "liegenschaftszinssatz", "restnutzungsdauer", "bewirtschaftungskosten")),
        ("Sachwert & Bodenwert", ("sachwertberechnung", "bodenwertermittlung", "bodenrichtwert", "freilegungskosten")),
        ("Verkehrswertableitung & Sicherheitsabschlag", ("verkehrswertableitung", "sicherheitsabschlag", "zusammenstellung der verfahrensergebnisse")),
    )

    selected_pages: List[int] = []
    seen = set()

    for base_pg in (1, 4):
        if 1 <= base_pg <= len(page_texts) and base_pg not in seen:
            selected_pages.append(base_pg)
            seen.add(base_pg)

    for _, keywords in priority_markers:
        for pg_no, txt in page_texts:
            if pg_no in seen:
                continue
            low = txt.lower()
            if low.count("....") > 4 and len(txt) < 1800:
                continue
            if any(kw in low for kw in keywords):
                selected_pages.append(pg_no)
                seen.add(pg_no)

    sections: List[str] = []
    used_len = 0
    for pg_no in sorted(selected_pages):
        txt = page_texts[pg_no - 1][1]
        clean = re.sub(r"[ \t]+", " ", txt).strip()
        clean = re.sub(r"\n{3,}", "\n\n", clean)
        if not clean or len(clean) < 40:
            continue
        block = f"[Gutachten S.{pg_no}]\n{clean[:2600]}"
        if used_len + len(block) > max_chars:
            remaining = max_chars - used_len
            if remaining > 350:
                sections.append(block[:remaining] + "\n...[gekürzt]")
            break
        sections.append(block)
        used_len += len(block)

    return "\n\n".join(sections)


def parse_zvg_gutachten_pdf(
    pdf_bytes: bytes,
    zvg_id: str,
    land_abk: str = "nw",
    extract_images: bool = True,
) -> Dict[str, Any]:
    """
    Parse ZVG Gutachten PDF text, core valuation numbers, legal risks, and embedded photos.
    """
    if not pdf_bytes or not str(zvg_id or "").isdigit():
        return {"success": False, "error": "Ungültige PDF-Daten"}

    reader = PdfReader(io.BytesIO(pdf_bytes))
    num_pages = len(reader.pages)
    page_texts: List[Tuple[int, str]] = []
    low_text_pages = 0
    total_chars = 0

    for idx, page in enumerate(reader.pages, start=1):
        txt = page.extract_text() or ""
        page_texts.append((idx, txt))
        total_chars += len(txt)
        if len(txt.strip()) < 30:
            low_text_pages += 1

    # Rejoin hyphenated German line breaks cleanly for prose extraction
    full_text = "\n".join(t for _, t in page_texts)
    norm_text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", full_text)
    full_low = norm_text.lower()
    is_scanned_pdf = num_pages > 0 and (low_text_pages / float(num_pages)) >= 0.5

    overview_text = page_texts[3][1] if num_pages >= 4 else norm_text[:8000]
    first_pages = "\n".join(t for _, t in page_texts[:6])

    verkehrswert_pdf = _extract_value_near_label(
        overview_text + "\n" + first_pages,
        [
            r"Verkehrswert(?:\s*\(Marktwert\))?(?:\s*inkl\.\s*\d+\s*%\s*Sicherheitsabschlag)?(?:\s*unter\s*Berücksichtigung[^\n:]{0,60})?\s*[:\n\s]{1,40}(?:rd\.?\s*)?([\d\.]+(?:,\d+)?)\s*€",
            r"ermittelt\s+mit\s+(?:rd\.?\s*)?([\d\.]+(?:,\d+)?)\s*€",
        ],
    )
    sachwert = _extract_value_near_label(
        norm_text,
        [
            r"Der Sachwert wurde mit rd\.\s*([\d\.]+(?:,\d+)?)\s*€",
            r"(?:marktangepasster\s+)?Sachwert\s*=\s*([\d\.]+(?:,\d+)?)\s*€?",
            r"Sachwert\s*:\s*\n+\s*([\d\.]+(?:,\d+)?)\s*€",
        ],
    )
    ertragswert = _extract_value_near_label(
        norm_text,
        [
            r"der Ertragswert mit rd\.\s*([\d\.]+(?:,\d+)?)\s*€",
            r"Ertragswert\s*=\s*([\d\.]+(?:,\d+)?)\s*€",
            r"Ertragswert\s*:\s*\n+\s*([\d\.]+(?:,\d+)?)\s*€",
        ],
    )
    bodenwert = _extract_value_near_label(
        norm_text,
        [
            r"beitragsfreier Bodenwert[^€\n]{0,40}[=+]\s*([\d\.]+(?:,\d+)?)\s*€",
            r"Bodenwert(?:\s*\(beitragsfrei\))?\s*[:\n=\s]{1,25}(?:rd\.?\s*)?([\d\.]+(?:,\d+)?)\s*€",
        ],
    )

    rohertrag_jahr = _extract_value_near_label(
        norm_text,
        [
            r"jährlicher Rohertrag[^\n€]{0,120}?([\d\.]+,\d{2})\s*€",
            r"Rohertrag\s*\([^)]+\)\s*[:=\n\s]{1,25}([\d\.]+,\d{2})\s*€",
            r"Summe\s+[\d\.]+,\d{2}\s+[^\n]*?\s+[\d\.]+,\d{2}\s+([\d\.]+,\d{2})",
        ],
        max_val=5_000_000.0,
    )
    reinertrag_jahr = _extract_value_near_label(
        norm_text,
        [r"jährlicher Reinertrag[^\n€]{0,60}?[=:]\s*([\d\.]+,\d{2})\s*€"],
        max_val=5_000_000.0,
    )
    bewirtschaftung_jahr = _extract_value_near_label(
        norm_text,
        [r"Bewirtschaftungskosten[^\n€]{0,100}[−\-]\s*\n?\s*([\d\.]+,\d{2})\s*€"],
        max_val=2_000_000.0,
    )
    gutachter_miete_monat = round(rohertrag_jahr / 12.0, 2) if rohertrag_jahr else None

    rnd_m = re.search(r"\bRND\s*=\s*(\d{1,3})\s*Jahren?", norm_text, re.IGNORECASE)
    if not rnd_m:
        rnd_m = re.search(
            r"Restnutzungsdauer\s*(?:\(RND\))?\s*[:\n=\s]{0,60}(?:\d{1,3}\s*Jahre?\s+)?(\d{1,3})\s*Jahre?",
            norm_text,
            re.IGNORECASE,
        )
    restnutzungsdauer = int(rnd_m.group(1)) if rnd_m else None

    discount_m = re.search(r"Sicherheitsabschlag(?:\s*in\s*Höhe\s*von|\s*inkl\.)?\s*(\d{1,2})\s*%", norm_text, re.IGNORECASE)
    sicherheitsabschlag_pct = float(discount_m.group(1)) if discount_m else None

    baujahr_m = re.search(
        r"(?:Baujahr\s*[:\n\s]{1,20}(?:ca\.?\s*)?|(?:im\s+Jahr|um)\s+(?:ca\.?\s*)?)(18\d\d|19\d\d|20[0-2]\d)(?:\s+(?:gemäß|in\b))?",
        overview_text + "\n" + first_pages,
        re.IGNORECASE,
    )
    baujahr_pdf = int(baujahr_m.group(1)) if baujahr_m else None

    wf_m = re.search(
        r"Wohn(?:-?\s*/?\s*Nutz)?fläche(?:n)?\s*(?:beträgt|bemessen sich auf|insgesamt)?\s*[:\n\s]{0,25}(?:insgesamt\s*)?(?:ca\.?\s*)?([\d\.]+(?:,\d+)?)\s*m²",
        overview_text + "\n" + norm_text[:25000],
        re.IGNORECASE,
    )
    wohnflaeche_pdf = _parse_de_number(wf_m.group(1)) if wf_m else None

    gf_m = re.search(
        r"Grundstücks(?:größe|fläche)\s*(?:beträgt)?\s*[:\n\s]{0,25}(?:insgesamt\s*)?(?:ca\.?\s*)?([\d\.]+(?:,\d+)?)\s*m²",
        overview_text + "\n" + norm_text[:25000],
        re.IGNORECASE,
    )
    grundstuecksflaeche_pdf = _parse_de_number(gf_m.group(1)) if gf_m else None

    no_interior = any(
        p in full_low
        for p in (
            "keine innenbesichtigung",
            "innenbesichtigung des gebäudes war nicht möglich",
            "innenbesichtigung war nicht möglich",
            "ohne innenbesichtigung",
            "konnte das objekt zum zeitpunkt der ortsbesichtigung nicht von innen besichtigt",
        )
    )
    limited_interior = "eingeschränkter innenbesichtigung" in full_low
    innenbesichtigung = "NONE" if no_interior else ("LIMITED" if limited_interior else "YES")

    is_liquidation = any(
        k in full_low
        for k in (
            "liquidationsobjekt",
            "unter berücksichtigung von freilegungskosten",
            "ausschließliche berücksichtigung des bodenwertes",
            "abbruchkosten",
        )
    )

    rent_status = "UNBEKANNT"
    if "leerstand" in overview_text.lower() and "vermietet" in overview_text.lower():
        rent_status = "TEILVERMIETET"
    elif "leerstand" in overview_text.lower() or "gebäude leer" in full_low or "augenscheinlich leerstehend" in full_low:
        rent_status = "LEERSTAND"
    elif "vermietet" in overview_text.lower():
        rent_status = "VERMIETET"

    # Extract Abt. II encumbrances from section 3.5 or "Abteilung II des Grundbuchs" (skipping TOC lines)
    abt2_notes: List[str] = []
    for abt2_sec_m in re.finditer(
        r"(?:3\.5\s+Privatrechtliche Situation|Abteilung II des Grundbuchs[^\n]{0,60})\s*[:\n]+(.*?)(?:Anmerkung:|Herrschvermerke|3\.6\s+Öffentlich-rechtliche|$)",
        norm_text,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        block = abt2_sec_m.group(1)
        if block.count("....") >= 2:
            continue
        for ln in block.splitlines():
            cl = re.sub(r"\s+", " ", ln).strip(" -•\t")
            low_l = cl.lower()
            if not cl or len(cl) < 5 or cl.count("....") >= 2 or re.fullmatch(r"[\.\s\d]+", cl):
                continue
            if low_l.startswith((
                "grundbuchlich gesicherte",
                "dem unterzeichner",
                "lfd. nr",
                "die zwangsversteigerung ist angeordnet",
                "eingetragen am",
                "bezug:",
                "seite ",
            )) or "immobilienbewertung" in low_l:
                continue
            if len(abt2_notes) < 8 and cl[:180] not in abt2_notes:
                abt2_notes.append(cl[:180])

    # Extract Bauschäden & Baumängel cleanly (filtering page headers & line fragments)
    bauschaeden_liste: List[str] = []
    bs_match = re.search(
        r"Bauschäden und Baumängel\s*:\s*\n(.*?)(?:wirtschaftliche|4\.\d|Bauzahlen|Anlage|$)",
        norm_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if bs_match:
        for ln in bs_match.group(1).splitlines():
            cl = re.sub(r"\s+", " ", ln).strip(" •-\t")
            low_c = cl.lower()
            if not cl or len(cl) < 8:
                continue
            if (
                "ohne anspruch auf vollständigkeit" in low_c
                or "waren im rahmen der besichtigung" in low_c
                or "folgende mängel und schäden" in low_c
                or low_c.startswith(("wegmann", "seite "))
                or re.search(r"Seite\s+\d+\s+von\s+\d+", cl, re.IGNORECASE)
            ):
                continue
            bauschaeden_liste.append(cl[:180])
            if len(bauschaeden_liste) >= 12:
                break

    special_warnings: List[str] = []
    if is_liquidation:
        special_warnings.append("Liquidationsobjekt (Wert basiert lt. Gutachten auf Bodenwert abzgl. Freilegung/Abriss)")
    if "industriegebiet" in full_low:
        special_warnings.append("Flächennutzungsplan weist Industriegebiet aus (Nutzungs-/Erweiterungsprüfung nötig)")
    if any(k in " ".join(abt2_notes).lower() for k in ("erwerbsvormerkung", "nießbrauch", "wohnrecht", "wohnungsrecht", "wegerecht", "altenteil")):
        special_warnings.append("Recht in Grundbuch Abt. II prüfen (Vormerkung/Nießbrauch/Wohnrecht/Dienstbarkeit)")
    if restnutzungsdauer is not None and restnutzungsdauer <= 15:
        special_warnings.append(f"Kurze wirtschaftliche Restnutzungsdauer laut Gutachten ({restnutzungsdauer} Jahre)")

    # Extract real photos & floorplans fast using direct XObject metadata scan
    extracted_gallery: List[str] = []
    extracted_photo_meta: List[Dict[str, Any]] = []
    skipped_maps_count = 0
    skipped_logos_count = 0

    if extract_images:
        z_dir = os.path.join(get_zvg_media_dir(), str(zvg_id))
        seen_hashes = set()
        max_saved_images = 24

        for pg_no, page in enumerate(reader.pages, start=1):
            page_txt = page_texts[pg_no - 1][1]
            page_kind = _classify_pdf_page_images(page_txt)
            captions = _extract_pdf_page_captions(page_txt)

            # Skip cover/text/table pages unless explicit photo documentation or floorplan annex
            if page_kind == "map":
                xobjs = _collect_fast_xobjects(page)
                skipped_maps_count += len(xobjs)
                continue
            if page_kind == "other":
                continue

            xobjs = _collect_fast_xobjects(page)
            if not xobjs:
                continue

            # Only call expensive page.images decoding if page has non-DCTDecode images or >1200px needing PIL resize
            fallback_pil_imgs = None
            for im_idx, (w, h, flt_name, raw_dct) in enumerate(xobjs, start=1):
                raw_data = raw_dct
                if not raw_data:
                    if fallback_pil_imgs is None:
                        try:
                            fallback_pil_imgs = list(page.images)
                        except Exception:
                            fallback_pil_imgs = []
                    if im_idx - 1 < len(fallback_pil_imgs):
                        raw_data = getattr(fallback_pil_imgs[im_idx - 1], "data", b"") or b""

                if len(raw_data) < 5000:
                    skipped_logos_count += 1
                    continue

                img_hash = hashlib.sha256(raw_data).hexdigest()
                if img_hash in seen_hashes:
                    skipped_logos_count += 1
                    continue
                seen_hashes.add(img_hash)

                if len(extracted_gallery) >= max_saved_images:
                    continue

                fname = f"p{pg_no}_img{im_idx}.jpg"
                out_path = os.path.join(z_dir, fname)
                if raw_dct and flt_name == "/DCTDecode" and max(w, h) <= 1200:
                    os.makedirs(z_dir, exist_ok=True)
                    with open(out_path, "wb") as f:
                        f.write(raw_dct)
                    saved_ok = True
                else:
                    saved_ok, w, h = _save_pdf_image_as_jpeg(raw_data, out_path)

                if not saved_ok:
                    skipped_logos_count += 1
                    continue

                photo_url = f"/api/properties/zvg-photo?zvg_id={zvg_id}&name={fname}"
                caption = captions[im_idx - 1] if im_idx - 1 < len(captions) else f"Gutachten S.{pg_no}"
                kind = "blueprint" if page_kind == "blueprint" else "photo"
                extracted_gallery.append(photo_url)
                extracted_photo_meta.append({
                    "url": photo_url,
                    "page": pg_no,
                    "kind": kind,
                    "caption": caption,
                    "width": w,
                    "height": h,
                })

    digest_text = _build_compact_pdf_digest(page_texts)

    return {
        "success": True,
        "zvg_id": str(zvg_id),
        "land_abk": str(land_abk).lower(),
        "pages": num_pages,
        "total_chars": total_chars,
        "low_text_pages": low_text_pages,
        "is_scanned_pdf": is_scanned_pdf,
        "verkehrswert_pdf": verkehrswert_pdf,
        "sachwert": sachwert,
        "ertragswert": ertragswert,
        "bodenwert": bodenwert,
        "sicherheitsabschlag_pct": sicherheitsabschlag_pct,
        "rohertrag_jahr": rohertrag_jahr,
        "gutachter_miete_monat": gutachter_miete_monat,
        "gutachter_miete_qm": round((gutachter_miete_monat / wohnflaeche_pdf), 2) if (gutachter_miete_monat and wohnflaeche_pdf) else None,
        "bewirtschaftungskosten_jahr": bewirtschaftung_jahr,
        "reinertrag_jahr": reinertrag_jahr,
        "restnutzungsdauer_jahre": restnutzungsdauer,
        "baujahr_pdf": baujahr_pdf,
        "wohnflaeche_pdf": wohnflaeche_pdf,
        "grundstuecksflaeche_pdf": grundstuecksflaeche_pdf,
        "innenbesichtigung": innenbesichtigung,
        "is_liquidation": is_liquidation,
        "rent_status": rent_status,
        "abt2_lasten": abt2_notes,
        "bauschaeden_liste": bauschaeden_liste,
        "special_warnings": special_warnings,
        "gallery_images": extracted_gallery,
        "photo_meta": extracted_photo_meta,
        "photos_count": sum(1 for m in extracted_photo_meta if m["kind"] == "photo"),
        "blueprints_count": sum(1 for m in extracted_photo_meta if m["kind"] == "blueprint"),
        "skipped_maps_count": skipped_maps_count,
        "skipped_logos_count": skipped_logos_count,
        "digest_text": digest_text,
        "digest_chars": len(digest_text),
    }


def fetch_and_extract_zvg_pdf_bundle(
    portal_url: str,
    extract_images: bool = True,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    Download Gutachten.pdf for a ZVG portal URL (using required Referer) and return
    parsed ZVG facts + cached local image URLs.
    """
    from app.scrapers.zvg import _normalize_zvg_url, fetch_zvg_attachment_bytes, fetch_zvg_expose

    canonical = _normalize_zvg_url(portal_url)
    if not canonical or "zvg-portal.de" not in canonical.lower():
        return {"success": False, "error": "Keine gültige ZVG-Portal-URL."}

    qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(canonical).query))
    zvg_id = (qs.get("zvg_id") or "").strip()
    land_abk = (qs.get("land_abk") or "nw").strip().lower()
    if not _DIGITS_RE.fullmatch(zvg_id) or not _LAND_RE.fullmatch(land_abk):
        return {"success": False, "error": "Fehlende zvg_id oder land_abk."}

    cache_key = f"{zvg_id}:{land_abk}:{int(bool(extract_images))}"
    now_m = time.monotonic()
    if not force_refresh:
        with _PDF_CACHE_LOCK:
            cached = _PDF_BUNDLE_CACHE.get(cache_key)
            if cached and now_m < cached[0]:
                return copy.deepcopy(cached[1])

    expose = fetch_zvg_expose(canonical)
    if not expose.get("success"):
        return {"success": False, "error": expose.get("error") or "ZVG-Eintrag konnte nicht geladen werden."}

    attachments = expose.get("attachments") or []
    gutachten_att = None
    fallback_att = None
    for att in attachments:
        lbl = f"{att.get('label', '')} {att.get('name', '')}".lower()
        if "gutachten" in lbl and not gutachten_att:
            gutachten_att = att
        elif ("exposee" in lbl or "merkblatt" in lbl or "bekanntmachung" in lbl) and not fallback_att:
            fallback_att = att

    chosen = gutachten_att or fallback_att
    if not chosen or not chosen.get("url"):
        return {
            "success": False,
            "error": "Für dieses ZVG-Verfahren ist aktuell kein Gutachten-PDF hinterlegt.",
            "zvg_id": zvg_id,
            "land_abk": land_abk,
        }

    att_qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(str(chosen["url"]).strip()).query))
    file_id = (att_qs.get("file_id") or "").strip()
    if not _DIGITS_RE.fullmatch(file_id):
        return {"success": False, "error": "Keine gültige file_id im ZVG-Anhang."}

    try:
        pdf_bytes, _, pdf_filename = fetch_zvg_attachment_bytes(zvg_id, land_abk, file_id)
    except Exception as exc:
        return {"success": False, "error": f"PDF-Download fehlgeschlagen: {exc}"}

    parsed = parse_zvg_gutachten_pdf(pdf_bytes, zvg_id=zvg_id, land_abk=land_abk, extract_images=extract_images)
    parsed["pdf_filename"] = pdf_filename
    parsed["pdf_bytes"] = len(pdf_bytes)
    parsed["attachment_label"] = chosen.get("label") or chosen.get("name") or "Gutachten.pdf"
    parsed["attachments_count"] = len(attachments)

    if parsed.get("success"):
        with _PDF_CACHE_LOCK:
            if len(_PDF_BUNDLE_CACHE) >= _PDF_CACHE_MAX:
                _PDF_BUNDLE_CACHE.pop(next(iter(_PDF_BUNDLE_CACHE)), None)
            _PDF_BUNDLE_CACHE[cache_key] = (time.monotonic() + _PDF_CACHE_TTL_SEC, copy.deepcopy(parsed))

    return parsed
