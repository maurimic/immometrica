"""
Tests for ZVG Gutachten PDF extraction (text + embedded XObject images),
local ZVG photo endpoint & Vision loader bypass, ZVG Maximalgebot calculator,
and cost-saving Fast-Tier KI-Audit + Cent cost reporting.
"""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import PIL.Image
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    EncodedStreamObject,
    NameObject,
    NumberObject,
)

# Isolate SQLite DB and zvg_media folder in a temporary directory BEFORE app imports
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(_TMP_DIR.name, "test_zvg.db")
os.environ["TESTING"] = "1"
os.environ["APP_USERNAME"] = "admin"
os.environ["APP_PASSWORD"] = "test-secure-pass-123"
os.environ["SESSION_SECRET"] = "test-secret-key-32-chars-minimum!!"

from app.ai_analyst import build_property_ai_dossier
from app.auth import get_auth_config, hash_session_token
from app.calculator import calculate_zvg_max_bid
from app.database import get_connection, init_db
from app.image_analyst import analyze_property_images
from app.main import app, assemble_index_html
from app.scrapers.zvg_pdf import extract_local_zvg_photo_bytes, get_zvg_media_dir, parse_zvg_gutachten_pdf

init_db()


def _make_jpeg_bytes(width: int, height: int, seed_val: int) -> bytes:
    img = PIL.Image.effect_noise((width, height), 45.0).convert("RGB")
    r, g, b = img.split()
    r = r.point(lambda x: min(255, (x + seed_val) % 256))
    img = PIL.Image.merge("RGB", (r, g, b))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _make_flat_jpeg_bytes(width: int, height: int, color: tuple) -> bytes:
    img = PIL.Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _add_page(
    writer: PdfWriter,
    lines: list[str],
    images: list[tuple[str, int, int, tuple]] | None = None,
) -> None:
    page = writer.add_blank_page(width=595, height=842)
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )
    font_ref = writer._add_object(font_dict)

    resources = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
            NameObject("/ProcSet"): ArrayObject([NameObject("/PDF"), NameObject("/Text"), NameObject("/ImageC")]),
        }
    )

    xobjects = DictionaryObject()
    draw_ops = []
    if images:
        for img_name, w, h, seed_or_color in images:
            if isinstance(seed_or_color, tuple):
                jpg = _make_flat_jpeg_bytes(w, h, seed_or_color)
            else:
                jpg = _make_jpeg_bytes(w, h, seed_or_color)
            xobj = EncodedStreamObject()
            xobj.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): NumberObject(w),
                    NameObject("/Height"): NumberObject(h),
                    NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                    NameObject("/BitsPerComponent"): NumberObject(8),
                    NameObject("/Filter"): NameObject("/DCTDecode"),
                }
            )
            xobj._data = jpg
            xobj_ref = writer._add_object(xobj)
            xobjects[NameObject(f"/{img_name}")] = xobj_ref
            draw_ops.append(f"q 200 0 0 150 40 40 cm /{img_name} Do Q")
        resources[NameObject("/XObject")] = xobjects

    page[NameObject("/Resources")] = resources

    text_ops = ["BT", "/F1 11 Tf", "50 790 Td"]
    for idx, line in enumerate(lines):
        if idx > 0:
            text_ops.append("0 -16 Td")
        text_ops.append(f"({_escape_pdf_text(line)}) Tj")
    text_ops.append("ET")

    content_bytes = "\n".join(text_ops + draw_ops).encode("cp1252", errors="replace")
    content_stream = DecodedStreamObject()
    content_stream.set_data(content_bytes)
    page[NameObject("/Contents")] = writer._add_object(content_stream)


def build_synthetic_zvg_pdf_bytes() -> bytes:
    writer = PdfWriter()
    # Page 1: Title & TOC with false-positive Abt II reference
    _add_page(
        writer,
        [
            "VERKEHRSWERTGUTACHTEN - Amtsgericht Duisburg",
            "Inhaltsverzeichnis",
            "3.5 Privatrechtliche Situation ................................. 14",
            "Bewertungsobjekt: Mehrfamilienhaus, Baujahr 1911",
            "Wohnflaeche: ca. 333 m2, Grundstuecksflaeche: 288 m2",
            "Verkehrswert: 88.000 €",
        ],
    )
    # Page 2: Abt. II & Besichtigung & Bauschaeden & Liquidation
    _add_page(
        writer,
        [
            "3.5 Privatrechtliche Situation",
            "Hiernach besteht in Abteilung II des Grundbuchs folgende Eintragung:",
            "Aufloesend bedingte Erwerbsvormerkung eingetragen am 11.06.2024.",
            "Hinweis: Eine Innenbesichtigung war nicht möglich (nur Außenbesichtigung).",
            "Bauschaeden / Baumaengel: Fassade mit Feuchtigkeitsschaeden; Fenster im DG marode.",
            "RND = 10 Jahre",
            "jährlicher Rohertrag: 19.980,00 € (ca. 5,00 €/m2)",
            "Bodenwert: 23.760 €",
            "Sachwert = 117.000 €",
            "Ertragswert = 107.000 €",
            "Sicherheitsabschlag: 20 %",
            "Wegen wirtschaftlicher Ueberalterung liegt ein Liquidationsobjekt vor.",
        ],
    )
    # Page 3: Fotodokumentation with decorative small logo + blank stamp (<5KB) + real 600x400 JPEG (kept)
    _add_page(
        writer,
        [
            "Anlage 1: Fotodokumentation / Strassenansicht",
            "Vorderansicht und Hofseite des Mehrfamilienhauses.",
        ],
        images=[("TinyLogo", 120, 40, (220, 220, 220)), ("BlankStamp", 300, 220, (255, 255, 255)), ("ImgPhoto", 600, 400, 17)],
    )
    # Page 4: Grundriss -> classified blueprint
    _add_page(
        writer,
        [
            "Anlage 2: Bauzeichnung / Grundriss Erdgeschoss",
            "Massstab 1:100 ohne Gewaehr.",
        ],
        images=[("ImgPlan", 700, 500, 53)],
    )
    # Page 5: Map / Flurkarte -> MUST be skipped from gallery_images
    _add_page(
        writer,
        [
            "Anlage 3: Liegenschaftskataster / Stadtplan TIM-Online",
            "Uebersichtskarte der Umgebung.",
        ],
        images=[("ImgMap", 800, 600, 99)],
    )

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class TestZvgPdfAndBidding(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.unauth = TestClient(app)
        cls.authed = TestClient(app)
        cfg = get_auth_config()
        token = hash_session_token(cfg["username"], cfg["password"], cfg["secret"])
        cls.authed.cookies.set("immo_session", token)
        cls.pdf_bytes = build_synthetic_zvg_pdf_bytes()

        conn = get_connection()
        try:
            c = conn.cursor()
            c.execute(
                """
                INSERT INTO properties (
                    title, property_type, address, purchase_price, market_value,
                    current_rent, expected_rent, gross_yield, monthly_cashflow,
                    city, state, postal_code, living_space, land_area, rooms, year_built,
                    condition, source_portal, portal_url, image_url, gallery_images,
                    is_foreclosure, is_online, availability_status, description
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 'online', ?)
                """,
                (
                    "Zwangsversteigerung: Mehrfamilienhaus in Duisburg [0651 K 0051/2025]",
                    "Mehrfamilienhaus",
                    "Beispielstraße 10, 47169 Duisburg",
                    88000.0,
                    88000.0,
                    0.0,
                    1665.0,
                    22.7,
                    450.0,
                    "Duisburg",
                    "Nordrhein-Westfalen",
                    "47169",
                    333.0,
                    288.0,
                    10.0,
                    1911,
                    "Renovierungsbedürftig",
                    "ZVG-Portal",
                    "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=165906&land_abk=nw",
                    "",
                    json.dumps([]),
                    "Amtsgericht Duisburg Az. 0651 K 0051/2025. Verkehrswert: 88.000 EUR.",
                ),
            )
            cls.prop_id = c.lastrowid
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        try:
            _TMP_DIR.cleanup()
        except Exception:
            pass

    def test_01_pdf_parser_extracts_metrics_risks_and_filters_photos(self):
        parsed = parse_zvg_gutachten_pdf(
            self.pdf_bytes,
            zvg_id="165906",
            land_abk="nw",
            extract_images=True,
        )
        self.assertTrue(parsed["success"])
        self.assertEqual(parsed["pages"], 5)
        self.assertEqual(parsed["verkehrswert_pdf"], 88000.0)
        self.assertEqual(parsed["sachwert"], 117000.0)
        self.assertEqual(parsed["ertragswert"], 107000.0)
        self.assertEqual(parsed["bodenwert"], 23760.0)
        self.assertEqual(parsed["rohertrag_jahr"], 19980.0)
        self.assertEqual(parsed["gutachter_miete_monat"], 1665.0)
        self.assertEqual(parsed["restnutzungsdauer_jahre"], 10)
        self.assertEqual(parsed["innenbesichtigung"], "NONE")
        self.assertTrue(parsed["is_liquidation"])

        # TOC line with dots must be skipped while real Section 3.5 entry is kept
        abt2_joined = " ".join(parsed["abt2_lasten"])
        self.assertIn("Erwerbsvormerkung", abt2_joined)
        self.assertNotIn("....", abt2_joined)

        # Images: 1 photo + 1 blueprint = 2 kept; logo & map skipped
        self.assertEqual(parsed["photos_count"], 1)
        self.assertEqual(parsed["blueprints_count"], 1)
        self.assertEqual(parsed["skipped_logos_count"], 1)
        self.assertEqual(parsed["skipped_maps_count"], 1)
        self.assertEqual(len(parsed["gallery_images"]), 2)
        self.assertTrue(all("/api/properties/zvg-photo?" in u for u in parsed["gallery_images"]))

    def test_02_zvg_photo_endpoint_auth_validation_and_vision_loader(self):
        import urllib.parse

        parsed = parse_zvg_gutachten_pdf(
            self.pdf_bytes,
            zvg_id="165906",
            land_abk="nw",
            extract_images=True,
        )
        photo_url = parsed["gallery_images"][0]
        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(photo_url).query))
        filename = qs["name"]

        # Unauthenticated blocked
        r_unauth = self.unauth.get(photo_url)
        self.assertEqual(r_unauth.status_code, 401)

        # Path traversal blocked
        r_trav = self.authed.get("/api/properties/zvg-photo?zvg_id=165906&name=../secret.jpg")
        self.assertEqual(r_trav.status_code, 400)

        # Valid cached JPEG served
        r_ok = self.authed.get(photo_url)
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.headers.get("content-type", "").startswith("image/jpeg"))
        self.assertTrue(len(r_ok.content) > 100)

        # Vision loader reads local /api/properties/zvg-photo without SSRF block
        self.assertTrue(os.path.isdir(get_zvg_media_dir()))
        raw = extract_local_zvg_photo_bytes(photo_url)
        self.assertEqual(raw, r_ok.content)
        self.assertTrue(os.path.isfile(os.path.join(get_zvg_media_dir(), "165906", filename)))

        # End-to-end analyze_property_images (CV path, api_key=None) loads local ZVG photo bytes cleanly
        vis = analyze_property_images(
            {
                "id": self.prop_id,
                "portal_url": "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=165906&land_abk=nw",
                "gallery_images": list(parsed["gallery_images"]),
                "image_url": photo_url,
                "living_space": 333.0,
                "purchase_price": 88000.0,
                "market_value": 88000.0,
                "gross_yield": 22.7,
                "monthly_cashflow": 450.0,
                "_expose_fetched_live": True,
            },
            image_urls=[photo_url],
            full_description="Amtsgericht Duisburg Az. 0651 K 0051/2025. Zwangsversteigerung Mehrfamilienhaus mit Gutachten-PDF und Fotodokumentation.",
            api_key=None,
            metrics={"gross_yield": 22.7, "monthly_cashflow": 450.0},
        )
        self.assertEqual(len(vis.get("analyzed_photos", [])), 1)
        self.assertEqual(vis["analyzed_photos"][0]["width"], 600)
        self.assertEqual(vis["analyzed_photos"][0]["height"], 400)

    def test_03_zvg_max_bid_calculator_and_endpoint(self):
        res = calculate_zvg_max_bid(
            verkehrswert=100000.0,
            monthly_rent=1000.0,
            capex_costs=10000.0,
            state="Nordrhein-Westfalen",
            target_yield_percent=8.0,
            zvg_risk_discount_percent=0.0,
            custom_bid=68000.0,
        )
        self.assertEqual(res["limit_50"], 50000.0)
        self.assertEqual(res["limit_70"], 70000.0)
        self.assertEqual(res["bidder_security"], 10000.0)
        self.assertEqual(res["commission_percent"], 0.0)
        self.assertEqual(res["transfer_tax_percent"], 6.5)
        self.assertAlmostEqual(res["ancillary_percent"], 7.9, places=2)
        self.assertEqual(res["evaluated_bid"]["bid"], 68000.0)
        self.assertTrue(res["evaluated_bid"]["above_50"])
        self.assertFalse(res["evaluated_bid"]["above_70"])
        self.assertEqual(len(res["scenarios"]), 6)

        # Liquidation cap <= bodenwert
        liq = calculate_zvg_max_bid(
            verkehrswert=88000.0,
            monthly_rent=1665.0,
            is_liquidation=True,
            bodenwert=23760.0,
            state="Nordrhein-Westfalen",
        )
        self.assertLessEqual(liq["max_bid_substance"], 23760.0)
        self.assertLessEqual(liq["max_bid_recommended"], 23760.0)
        self.assertEqual(liq["verdict_zone"], "SECOND_AUCTION_ONLY")

        # HTTP endpoint check
        r_api = self.authed.post(
            "/api/calculator/zvg-bidding",
            json={
                "verkehrswert": 88000.0,
                "monthly_rent": 1665.0,
                "capex_costs": 15000.0,
                "state": "Nordrhein-Westfalen",
                "target_yield_percent": 7.5,
                "custom_bid": 55000.0,
            },
        )
        self.assertEqual(r_api.status_code, 200)
        body = r_api.json()
        self.assertEqual(body["limit_50"], 44000.0)
        self.assertEqual(body["limit_70"], 61600.0)
        self.assertEqual(body["evaluated_bid"]["bid"], 55000.0)

    def test_04_zvg_extract_endpoint_is_zero_cost_and_updates_db(self):
        fake_expose = {
            "success": True,
            "description": "Amtsgericht Duisburg Az. 0651 K 0051/2025",
            "attachments": [
                {
                    "label": "Gutachten",
                    "url": "https://www.zvg-portal.de/index.php?button=showAnhang&file_id=370298&zvg_id=165906&land_abk=nw",
                }
            ],
        }
        with patch("app.scrapers.zvg.fetch_zvg_expose", return_value=fake_expose), patch(
            "app.scrapers.zvg.fetch_zvg_attachment_bytes",
            return_value=(self.pdf_bytes, "application/pdf", "370298.pdf"),
        ):
            r = self.authed.post(f"/api/properties/{self.prop_id}/zvg-extract", json={"force_refresh": True})

        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["cost_cents"], 0.0)
        self.assertEqual(len(data["gallery_images"]), 2)
        self.assertTrue(data["image_url"].startswith("/api/properties/zvg-photo?"))
        self.assertEqual(data["zvg_gutachten"]["sachwert"], 117000.0)
        self.assertEqual(data["zvg_bidding"]["limit_70"], 61600.0)

        # Verify persisted in DB & returned by property GET
        r_prop = self.authed.get(f"/api/properties/{self.prop_id}")
        self.assertEqual(r_prop.status_code, 200)
        prop_json = r_prop.json()
        self.assertEqual(len(prop_json["gallery_images"]), 2)
        self.assertEqual(prop_json["ai_analysis"]["zvg_gutachten"]["ertragswert"], 107000.0)

        # Dossier export includes Section 3b ZVG-Gutachten & Maximalgebot-Analyse
        dossier = build_property_ai_dossier(prop_json)
        self.assertIn("3b. ZVG-Gutachten & Maximalgebot-Analyse", dossier)
        self.assertIn("117.000", dossier)
        self.assertIn("50-%-Grenze", dossier)

    def test_05_zvg_ai_audit_uses_fast_tier_initially_and_reports_cents_and_dossier(self):
        fake_expose = {
            "success": True,
            "description": "Amtsgericht Duisburg Az. 0651 K 0051/2025. Zwangsversteigerung eines Mehrfamilienhauses.",
            "details": {"zvg_id": "165906", "land_abk": "nw", "attachments": []},
        }
        parsed_bundle = parse_zvg_gutachten_pdf(
            self.pdf_bytes,
            zvg_id="165906",
            land_abk="nw",
            extract_images=True,
        )
        fake_llm_report = {
            "score": 6.8,
            "status": "YELLOW",
            "status_label": "ZVG mit Abt.-II-Prüfbedarf",
            "executive_summary": "ZVG-Objekt mit starkem Rohertrag, aber Abt. II Vormerkung und kurzer RND.",
            "ai_provider": "OneProvider claude-haiku-4-5",
            "token_usage": {"prompt_tokens": 2200, "candidates_tokens": 550},
            "metrics": {
                "purchase_price": 88000.0,
                "market_value": 88000.0,
                "expected_monthly_rent": 1665.0,
                "current_monthly_rent": 0.0,
                "gross_yield": 22.7,
                "monthly_cashflow": 450.0,
            },
            "insights": {"commission_free": True, "commission_percent": 0.0},
            "capex": {"total_capex": 12000.0, "items": []},
            "risks": [],
            "location_analysis": {"location_score": 6.5, "summary": "Industrienahe Wohnlage"},
            "negotiation_target_price": 55000.0,
        }
        fake_vision = {
            "overall_visual_score": 6.0,
            "condition_label": "Solide Altbausubstanz",
            "total_visual_capex": 15000.0,
            "visual_capex_items": [],
            "ai_provider": "OneProvider claude-haiku-4-5 Vision",
            "token_usage": {"prompt_tokens": 1800, "candidates_tokens": 420},
            "analyzed_photos": [{"index": 0, "url": parsed_bundle["gallery_images"][0], "tag": "Außenansicht"}],
            "reconstructed_capex_items": [],
        }

        with patch("app.scrapers.zvg.fetch_zvg_expose", return_value=fake_expose), patch(
            "app.scrapers.zvg_pdf.fetch_and_extract_zvg_pdf_bundle", return_value=parsed_bundle
        ), patch("app.routers.properties.resolve_active_audit_api_key", return_value="test-key-123"), patch(
            "app.routers.properties.generate_ai_due_diligence_report", return_value=dict(fake_llm_report)
        ) as mock_text_ai, patch(
            "app.image_analyst.analyze_property_images", return_value=dict(fake_vision)
        ), patch(
            "app.routers.properties.reconcile_capex_with_images", side_effect=lambda r, v, p: r
        ), patch(
            "app.routers.properties.build_missing_documents_request",
            return_value={"missing_documents": [], "summary": ""},
        ):
            r_audit = self.authed.post(f"/api/properties/{self.prop_id}/ai-audit?force_refresh=false")

        self.assertEqual(r_audit.status_code, 200)
        res_json = r_audit.json()
        self.assertEqual(mock_text_ai.call_args.kwargs.get("deep_analysis"), False)

        cost_est = res_json["ai_audit"].get("cost_estimate") or {}
        self.assertGreater(cost_est.get("cents", 0.0), 0.0)
        self.assertIn("ct", cost_est.get("formatted_cents", ""))
        self.assertEqual(cost_est.get("total_tokens"), 2200 + 550 + 1800 + 420)

    def test_06_ui_modals_and_index_have_zvg_panel_and_cost_badge(self):
        assembled = assemble_index_html()
        with open("static/index.html", encoding="utf-8") as fh:
            static_index = fh.read()
        for label, html in [("assembled", assembled), ("static_index", static_index)]:
            self.assertIn("extractZvgPdf(", html, f"missing extractZvgPdf in {label}")
            self.assertIn("scheduleZvgBiddingRecalc(", html, f"missing slider handler in {label}")
            self.assertIn("sendZvgBidToCalculator(", html, f"missing ZVG calculator handoff in {label}")
            self.assertIn("zvgBiddingCalc.max_bid_recommended", html, f"missing max bid display in {label}")
            self.assertIn("cost_estimate.formatted_cents", html, f"missing Cent cost pill in {label}")

    def test_07_no_40_plus_portals_claim_and_no_claude_sonnet_in_chains(self):
        from app.llm_utils import _MODEL_CHAINS, get_model_chain
        from app.main import build_pwa_manifest
        from app.scraper import get_active_search_portals

        self.assertEqual(
            get_active_search_portals(include_immowelt=False),
            ["kleinanzeigen", "immoscout24", "kip", "ohne-makler", "zvg-portal"],
        )
        self.assertEqual(
            get_active_search_portals(include_immowelt=True),
            ["kleinanzeigen", "immoscout24", "kip", "ohne-makler", "zvg-portal", "immowelt"],
        )

        # Ensure Claude Sonnet is removed from every active model chain
        for task in ("text", "vision"):
            for deep in (False, True):
                for provider in _MODEL_CHAINS[task][deep]:
                    chain = get_model_chain(task, provider, deep=deep)
                    self.assertFalse(
                        any("sonnet" in m.lower() for m in chain),
                        f"Sonnet found in {task}/{provider}/deep={deep}: {chain}",
                    )

        # Ensure misleading 40+ Portale claims are removed from UI and manifest
        assembled = assemble_index_html()
        with open("static/index.html", encoding="utf-8") as fh:
            static_index = fh.read()
        for label, html in [("assembled", assembled), ("static_index", static_index)]:
            self.assertNotIn("40+ Portale", html, f"40+ Portale still present in {label}")
            self.assertNotIn("über 30 regionale Tageszeitungsverlage", html, f"fake portal list still in {label}")
        self.assertNotIn("40+ Portale", build_pwa_manifest()["description"])


if __name__ == "__main__":
    unittest.main()
