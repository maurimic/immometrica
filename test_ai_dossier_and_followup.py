"""
Tests for 1-click Markdown KI-Dossier export and inline KI-Audit follow-up Q&A.
Uses an isolated temporary SQLite database and mocked LLM HTTP calls.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Isolate database BEFORE importing app modules
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["DATABASE_PATH"] = _tmp_db.name
os.environ["TESTING"] = "1"
os.environ["APP_USERNAME"] = "admin"
os.environ["APP_PASSWORD"] = "test-secure-pass-123"
os.environ["SESSION_SECRET"] = "test-secret-key-32-chars-minimum!!"

from fastapi.testclient import TestClient

from app.ai_analyst import answer_property_followup_question, build_property_ai_dossier
from app.auth import get_auth_config, hash_session_token
from app.database import get_connection, init_db, set_system_setting
from app.llm_utils import estimate_llm_cost
from app.main import app, assemble_index_html
from app.routers.properties import resolve_active_audit_api_key
from app.scrapers.zvg import _parse_zvg_detail_html

init_db()


class TestAiDossierAndFollowup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.unauth = TestClient(app)
        cls.authed = TestClient(app)
        cfg = get_auth_config()
        token = hash_session_token(cfg["username"], cfg["password"], cfg["secret"])
        cls.authed.cookies.set("immo_session", token)

        conn = get_connection()
        try:
            c = conn.cursor()
            ai_payload = {
                "timestamp": "2026-12-06 15:00:00",
                "ai_provider": "OneProvider claude-haiku-5-5",
                "score": 7.4,
                "status": "YELLOW",
                "status_label": "Solides Objekt mit Verhandlungspotenzial",
                "executive_summary": "Zentrale 3-Zimmer-ETW mit fairer Ist-Miete, aber Modernisierungsbedarf im Bad.",
                "negotiation_target_price": 172000.0,
                "recommended_discount": 13000.0,
                "metrics": {
                    "purchase_price": 185000.0,
                    "price_per_sqm": 2500.0,
                    "market_value": 195000.0,
                    "market_value_per_sqm": 2635.0,
                    "current_monthly_rent": 790.0,
                    "expected_monthly_rent": 850.0,
                    "gross_yield": 5.12,
                    "monthly_cashflow": -95.0,
                    "all_in_investment": 218000.0,
                    "all_in_gross_yield": 4.35,
                },
                "mietspiegel_analysis": {
                    "summary": "Ist-Miete liegt rund 7% unter lokalem Mietspiegel."
                },
                "capex": {
                    "total_capex": 15000.0,
                    "items": [
                        {
                            "title": "Badsanierung",
                            "amount": 15000.0,
                            "urgency": "HOCH",
                            "evidence_source": "Foto #5 zeigt Fliesen aus den 1980er Jahren.",
                        }
                    ],
                },
                "risks": [
                    {
                        "severity": "HIGH",
                        "title": "Niedrige WEG-Instandhaltungsrücklage",
                        "description": "Im Exposé wird keine konkrete Rücklagenhöhe genannt.",
                        "action": "Aktuelle WEG-Abrechnung und Protokolle anfordern.",
                    }
                ],
                "location_analysis": {
                    "location_score": 8.2,
                    "summary": "Sehr gute ÖPNV-Anbindung in fußläufiger Entfernung.",
                },
                "missing_documents": [
                    {"id": "weg_protokolle", "label": "WEG-Protokolle der letzten 3 Jahre", "reason": "Pflichtprüfung"}
                ],
                "insights": {
                    "energy_certificate": {
                        "efficiency_class": "D",
                        "consumption_kwh": 118.5,
                        "primary_energy_carrier": "Fernwärme",
                    }
                },
            }
            img_payload = {
                "overall_visual_score": 6.8,
                "condition_label": "🟡 Befriedigender Zustand",
                "photos_analyzed_count": 2,
                "ai_generated_photos_count": 1,
                "blueprints_count": 1,
                "investor_summary": "Wohnräume wirken gepflegt, Foto 12 ist digital möbliert.",
                "categories": {
                    "bathroom": {"score": 4.5, "status": "Sanierungsbedürftig", "findings": "Ältere Sanitärobjekte"},
                },
                "analyzed_photos": [
                    {
                        "index": 12,
                        "tag": "🛋️ Wohnzimmer (KI-Staging)",
                        "is_ai_generated": True,
                        "is_blueprint": False,
                        "quality_score": None,
                        "description": "Virtuell möbliertes Wohnzimmer auf Foto 12.",
                        "findings": "Keine reale Substanzbeurteilung der Böden durch Staging.",
                    },
                    {
                        "index": 13,
                        "tag": "📐 Grundriss",
                        "is_ai_generated": False,
                        "is_blueprint": True,
                        "quality_score": None,
                        "description": "Wohnungsgrundriss EG.",
                    },
                ],
            }
            c.execute(
                """
                INSERT INTO properties (
                    title, address, postal_code, city, state, property_type,
                    living_space, rooms, year_built, condition, purchase_price,
                    current_rent, expected_rent, gross_yield, monthly_cashflow,
                    market_value, market_value_per_sqm, market_deviation_percent,
                    is_online, is_rented, source_portal, portal_url, description,
                    ai_analysis, image_analysis
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "Schöne 3-Zi ETW im Grüne-Straße Viertel",
                    "Grüne Straße 14",
                    "80331",
                    "München",
                    "Bayern",
                    "Eigentumswohnung",
                    74.0,
                    3.0,
                    1978,
                    "Gepflegt",
                    185000.0,
                    790.0,
                    850.0,
                    5.12,
                    -95.0,
                    195000.0,
                    2635.0,
                    -5.1,
                    1,
                    1,
                    "Immowelt",
                    "https://www.immowelt.de/expose/test-dossier-106",
                    "Vollständige Exposébeschreibung: Ruhige Wohnlage, Fernwärme, Balkon nach Süden, aktuelle Kaltmiete 790 EUR.",
                    json.dumps(ai_payload, ensure_ascii=False),
                    json.dumps(img_payload, ensure_ascii=False),
                ),
            )
            cls.prop_id = c.lastrowid
            c.execute(
                "INSERT INTO deal_notes (property_id, note) VALUES (?, ?)",
                (cls.prop_id, "Telefonat Makler: Rücklage aktuell bei ca. 14.500 EUR."),
            )
            conn.commit()
        finally:
            conn.close()

    def setUp(self):
        # Reset provider settings cleanly before each test
        set_system_setting("active_ai_provider", "")
        set_system_setting("oneprovider_api_key", "")
        set_system_setting("google_gemini_api_key", "")
        set_system_setting("gemini_api_key", "")

    def test_01_auth_required_for_dossier_and_followup(self):
        self.assertEqual(self.unauth.get(f"/api/properties/{self.prop_id}/ai-dossier").status_code, 401)
        self.assertEqual(
            self.unauth.post(f"/api/properties/{self.prop_id}/ai-followup", json={"question": "Test?"}).status_code,
            401,
        )

    def test_02_dossier_endpoint_json_and_markdown_download(self):
        res_404 = self.authed.get("/api/properties/999999/ai-dossier")
        self.assertEqual(res_404.status_code, 404)

        res = self.authed.get(f"/api/properties/{self.prop_id}/ai-dossier")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["property_id"], self.prop_id)
        self.assertEqual(data["portal_url"], "https://www.immowelt.de/expose/test-dossier-106")
        self.assertTrue(data["filename"].endswith(".md"))
        # ASCII filename even when city contains "ü"
        self.assertTrue(data["filename"].isascii())

        md = data["markdown"]
        self.assertIn("https://www.immowelt.de/expose/test-dossier-106", md)
        self.assertIn(f"?deal={self.prop_id}&view=audit", md)
        self.assertIn("7.4/10", md)
        self.assertNotIn("7.4/100", md)
        self.assertIn("Badsanierung", md)
        self.assertIn("Niedrige WEG-Instandhaltungsrücklage", md)
        self.assertIn("WEG-Protokolle (letzte 3 Jahre)", md)
        self.assertIn("Foto #12", md)
        self.assertIn("🤖 KI-Staging", md)
        self.assertIn("-/10", md)
        self.assertIn("📐 Grundriss/Plan", md)
        self.assertIn("Vollständige Exposébeschreibung: Ruhige Wohnlage", md)
        self.assertIn("Rücklage aktuell bei ca. 14.500 EUR", md)

        # Download mode
        dl_res = self.authed.get(f"/api/properties/{self.prop_id}/ai-dossier?download=1")
        self.assertEqual(dl_res.status_code, 200)
        self.assertIn("text/markdown", dl_res.headers.get("content-type", ""))
        self.assertIn("attachment; filename=", dl_res.headers.get("content-disposition", ""))
        self.assertIn("# ImmoMetrica KI-Objektdossier:", dl_res.text)

    def test_03_resolve_active_audit_api_key_matches_audit_logic(self):
        set_system_setting("oneprovider_api_key", "sk-oneprovider-db-key-123456")
        set_system_setting("google_gemini_api_key", "AIzaSyGeminiDbKey1234567890")

        set_system_setting("active_ai_provider", "oneprovider")
        self.assertEqual(resolve_active_audit_api_key(), "sk-oneprovider-db-key-123456")

        set_system_setting("active_ai_provider", "gemini")
        self.assertEqual(resolve_active_audit_api_key(), "AIzaSyGeminiDbKey1234567890")

        # Masked header must be ignored in favor of active DB key
        fake_req_masked = MagicMock()
        fake_req_masked.headers = {"X-Gemini-API-Key": "sk-abcd...wxyz"}
        self.assertEqual(resolve_active_audit_api_key(request=fake_req_masked), "AIzaSyGeminiDbKey1234567890")

        # Valid explicit header overrides DB
        fake_req_real = MagicMock()
        fake_req_real.headers = {"X-Gemini-API-Key": "sk-header-override-key-99999"}
        self.assertEqual(resolve_active_audit_api_key(request=fake_req_real), "sk-header-override-key-99999")

        # Valid payload overrides header & DB
        self.assertEqual(
            resolve_active_audit_api_key(payload={"api_key": "AIzaSyPayloadOverride12345"}, request=fake_req_real),
            "AIzaSyPayloadOverride12345",
        )

    def test_04_followup_validation_and_missing_key(self):
        # Empty question -> 400
        res_empty = self.authed.post(f"/api/properties/{self.prop_id}/ai-followup", json={"question": "   "})
        self.assertEqual(res_empty.status_code, 400)

        # No key anywhere -> 400
        with patch.dict(os.environ, {"ONEPROVIDER_API_KEY": "", "GEMINI_API_KEY": ""}, clear=False):
            res_nokey = self.authed.post(
                f"/api/properties/{self.prop_id}/ai-followup",
                json={"question": "Wie hoch ist die Miete?"},
            )
            self.assertEqual(res_nokey.status_code, 400)
            self.assertIn("API-Key", res_nokey.json()["detail"])

    def test_05_followup_uses_active_oneprovider_key_with_plain_text_mode(self):
        set_system_setting("active_ai_provider", "oneprovider")
        set_system_setting("oneprovider_api_key", "sk-active-oneprovider-key-999")
        set_system_setting("google_gemini_api_key", "AIzaSyInactiveGeminiKey999")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "Die Ist-Kaltmiete beträgt 790 EUR, wichtigstes Risiko ist die niedrige WEG-Rücklage."}}],
            "usage": {"prompt_tokens": 600, "completion_tokens": 45, "total_tokens": 645},
        }

        with patch("app.llm_utils.post_oneprovider_chat", return_value=mock_resp) as mock_op:
            res = self.authed.post(
                f"/api/properties/{self.prop_id}/ai-followup",
                json={
                    "question": "Was sind die wichtigsten Risiken?",
                    "history": [{"role": "user", "content": "Kurzer Check"}, {"role": "assistant", "content": "Verstanden."}],
                },
            )
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertTrue(body["success"])
            self.assertIn("790 EUR", body["answer"])
            self.assertTrue(body["ai_provider"].startswith("OneProvider "))
            self.assertEqual(body["token_usage"]["total_tokens"], 645)
            self.assertIn("cost_estimate", body)
            self.assertIn("ct", body["cost_estimate"]["formatted_cents"])

            mock_op.assert_called_once()
            _, kwargs = mock_op.call_args
            self.assertEqual(kwargs["api_key"], "sk-active-oneprovider-key-999")
            self.assertFalse(kwargs["json_mode"])
            system_msg = kwargs["messages"][0]["content"]
            self.assertIn("https://www.immowelt.de/expose/test-dossier-106", system_msg)
            self.assertIn("Badsanierung", system_msg)
            self.assertEqual(kwargs["messages"][1]["content"], "Kurzer Check")
            self.assertEqual(kwargs["messages"][-1]["content"], "Was sind die wichtigsten Risiken?")

    def test_06_followup_uses_active_gemini_key_and_sanitizes_errors(self):
        set_system_setting("active_ai_provider", "gemini")
        set_system_setting("oneprovider_api_key", "sk-inactive-oneprovider-key-111")
        set_system_setting("google_gemini_api_key", "AIzaSyActiveGeminiKey987654321")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "Zielangebot laut Audit liegt bei 172.000 EUR wegen 15.000 EUR Bad-CaPEx."}]}}],
            "usageMetadata": {"promptTokenCount": 520, "candidatesTokenCount": 35, "totalTokenCount": 555},
        }

        with patch("app.ai_analyst.requests.post", return_value=mock_resp) as mock_post:
            res = self.authed.post(
                f"/api/properties/{self.prop_id}/ai-followup",
                json={"question": "Welches Gebot empfiehlst du?"},
            )
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertTrue(body["success"])
            self.assertIn("172.000 EUR", body["answer"])
            self.assertTrue(body["ai_provider"].startswith("Google Gemini ("))
            self.assertEqual(body["token_usage"]["total_tokens"], 555)
            self.assertIn("cost_estimate", body)
            self.assertIn("ct", body["cost_estimate"]["formatted_cents"])

            called_url = mock_post.call_args[0][0]
            called_kwargs = mock_post.call_args[1]
            self.assertIn("generativelanguage.googleapis.com", called_url)
            self.assertNotIn("AIzaSy", called_url)
            self.assertEqual(called_kwargs["headers"]["x-goog-api-key"], "AIzaSyActiveGeminiKey987654321")
            self.assertIn("Vollständige Exposébeschreibung", called_kwargs["json"]["systemInstruction"]["parts"][0]["text"])

        # Secret redaction when provider returns 401 echoing key
        fail_resp = MagicMock()
        fail_resp.status_code = 401
        fail_resp.text = "Invalid API key AIzaSyActiveGeminiKey987654321 supplied"
        with patch("app.ai_analyst.requests.post", return_value=fail_resp):
            res_fail = self.authed.post(
                f"/api/properties/{self.prop_id}/ai-followup",
                json={"question": "Test Fehlerbehandlung"},
            )
            self.assertEqual(res_fail.status_code, 502)
            self.assertNotIn("AIzaSyActiveGeminiKey987654321", res_fail.json()["detail"])

    def test_07_frontend_partials_and_fallback_include_dossier_and_qa_ui(self):
        assembled = assemble_index_html()
        fallback = Path("static/index.html").read_text(encoding="utf-8")
        for label, html in [("assembled", assembled), ("fallback", fallback)]:
            self.assertIn("Für KI kopieren", html, f"Missing export button in {label}")
            self.assertNotIn("Für Gemini kopieren", html, f"Vendor-specific export label remained in {label}")
            self.assertNotIn("für Gemini kopieren", html, f"Vendor-specific export tooltip remained in {label}")
            self.assertIn("KI-Rückfrage zu diesem Objekt", html, f"Missing Q&A card in {label}")
            self.assertIn("copyAiDossier", html, f"Missing copyAiDossier handler in {label}")
            self.assertIn("submitAiFollowup", html, f"Missing submitAiFollowup handler in {label}")
            self.assertIn("formatAiMarkdown(msg.content)", html, f"Missing Markdown renderer in {label}")
            self.assertIn("formatFollowupMeta(msg)", html, f"Missing Cent meta formatter in {label}")
            self.assertIn("resolvePortalUrl(", html, f"Missing ZVG portal URL resolver in {label}")
        modals_js = Path("static/js/modules/modals.js").read_text(encoding="utf-8")
        self.assertIn("direkt in eine KI einfügbar!", modals_js)
        self.assertNotIn("direkt in Gemini einfügbar!", modals_js)

    def test_08_cost_estimate_in_cents(self):
        zero_cost = estimate_llm_cost("deepseek-v4-flash-vision-exp", 0, 0)
        self.assertEqual(zero_cost["formatted_cents"], "0,00 ct")

        tiny_cost = estimate_llm_cost("claude-haiku-5-5", 10, 5)
        self.assertEqual(tiny_cost["formatted_cents"], "< 0,01 ct")

        real_cost = estimate_llm_cost("deepseek-v4-flash-vision-exp", 2985, 140)
        # (2985 * 0.30 + 140 * 1.20) / 1e6 * 0.92 * 100 ~= 0.0978 ct -> ~0,10 ct
        self.assertEqual(real_cost["formatted_cents"], "~0,10 ct")
        self.assertTrue(real_cost["is_estimated"])

    def test_09_zvg_error_response_not_treated_as_offline(self):
        parsed = _parse_zvg_detail_html(
            "<html><head></head><body>error</body></html>",
            "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=165906&land_abk=nw",
        )
        self.assertFalse(parsed["success"])
        self.assertEqual(parsed["status_code"], 502)

    def test_10_zvg_viewer_and_attachment_endpoints_security_and_rewriting(self):
        # Auth enforcement
        self.assertEqual(self.unauth.get("/api/properties/zvg-view?zvg_id=165906&land_abk=nw").status_code, 401)
        self.assertEqual(
            self.unauth.get("/api/properties/zvg-attachment?zvg_id=165906&land_abk=nw&file_id=370298").status_code,
            401,
        )

        # Validation against arbitrary SSRF / bad IDs
        self.assertEqual(self.authed.get("/api/properties/zvg-view?zvg_id=abc&land_abk=nw").status_code, 400)
        self.assertEqual(self.authed.get("/api/properties/zvg-view?zvg_id=165906&land_abk=evil.com").status_code, 400)
        self.assertEqual(
            self.authed.get("/api/properties/zvg-attachment?zvg_id=165906&land_abk=nw&file_id=bad").status_code,
            400,
        )

        mock_html = (
            "<html><head><title>ZVG</title><script>alert('xss')</script></head>"
            "<body><table><tr><td onclick='evil()'>Aktenzeichen</td><td>0651 K 0051/2025</td></tr>"
            "<tr><td>Gutachten:</td><td>"
            "<a href='?button=showAnhang&land_abk=nw&file_id=370298&zvg_id=165906 '>Gutachten.pdf</a>"
            "</td></tr></table><form action='index.php'><input /></form></body></html>"
        )
        fake_html_resp = MagicMock()
        fake_html_resp.status_code = 200
        fake_html_resp.encoding = "utf-8"
        fake_html_resp.text = mock_html

        with patch("app.network_security.safe_requests_get", return_value=fake_html_resp) as mock_get:
            r_view = self.authed.get("/api/properties/zvg-view?zvg_id=165906&land_abk=nw")
            self.assertEqual(r_view.status_code, 200)
            self.assertIn("default-src 'none'", r_view.headers.get("content-security-policy", ""))
            self.assertIn("ImmoMetrica ZVG-Viewer", r_view.text)
            self.assertIn("/api/properties/zvg-attachment?zvg_id=165906&amp;land_abk=nw&amp;file_id=370298", r_view.text)
            self.assertNotIn("<script>", r_view.text)
            self.assertNotIn("onclick=", r_view.text)
            self.assertNotIn("<form", r_view.text)
            self.assertEqual(
                mock_get.call_args[1]["headers"]["Referer"],
                "https://www.zvg-portal.de/index.php?button=Suchen",
            )

        fake_pdf_resp = MagicMock()
        fake_pdf_resp.status_code = 200
        fake_pdf_resp.content = b"%PDF-1.7 test pdf payload bytes 1234567890" * 3
        fake_pdf_resp.headers = {
            "content-type": "application/pdf",
            "content-disposition": 'inline; filename="Gutachten_0651_K_0051_2025.pdf"',
        }
        with patch("app.network_security.safe_requests_get", return_value=fake_pdf_resp) as mock_pdf_get:
            r_pdf = self.authed.get("/api/properties/zvg-attachment?zvg_id=165906&land_abk=nw&file_id=370298")
            self.assertEqual(r_pdf.status_code, 200)
            self.assertEqual(r_pdf.headers.get("x-content-type-options"), "nosniff")
            self.assertTrue(r_pdf.content.startswith(b"%PDF-1.7"))
            self.assertIn("zvg-portal.de", mock_pdf_get.call_args[1]["headers"]["Referer"])

    def test_11_frontend_markdown_and_zvg_resolver_js(self):
        import subprocess

        js_harness = r"""
const fs = require('fs');
const assert = require('assert');
global.window = { location: { origin: 'http://127.0.0.1:8000' } };

const appSrc = fs.readFileSync('static/js/app.js', 'utf8');
const modSrc = fs.readFileSync('static/js/modules/modals.js', 'utf8');

function extractMethod(src, name) {
  const idx = src.indexOf(name + '(');
  if (idx === -1) throw new Error('Method not found: ' + name);
  let braceStart = src.indexOf('{', idx);
  let depth = 0, i = braceStart;
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') { depth--; if (depth === 0) break; }
  }
  return src.slice(idx, i + 1);
}

const helpersCode = `
return {
  ${extractMethod(appSrc, 'escapeHtml')},
  ${extractMethod(appSrc, 'safeHttpUrl')},
  ${extractMethod(appSrc, 'resolvePortalUrl')},
  ${extractMethod(modSrc, 'formatFollowupMeta')},
  ${extractMethod(modSrc, '_formatInlineMarkdown')},
  ${extractMethod(modSrc, 'formatAiMarkdown')}
};`;
const vmObj = (new Function(helpersCode))();

const zvgResolved = vmObj.resolvePortalUrl('https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=165906&land_abk=nw');
assert.strictEqual(zvgResolved, '/api/properties/zvg-view?zvg_id=165906&land_abk=nw');
const pdfResolved = vmObj.resolvePortalUrl('https://www.zvg-portal.de/?button=showAnhang&land_abk=nw&file_id=370298&zvg_id=165906');
assert.strictEqual(pdfResolved, '/api/properties/zvg-attachment?zvg_id=165906&land_abk=nw&file_id=370298');
assert.strictEqual(vmObj.resolvePortalUrl('https://www.immowelt.de/expose/123'), 'https://www.immowelt.de/expose/123');

const metaStr = vmObj.formatFollowupMeta({ provider: 'OneProvider deepseek-v4-flash', tokens: 3125, costCents: '~0,10 ct' });
assert.ok(metaStr.includes('OneProvider deepseek-v4-flash'));
assert.ok(metaStr.includes('Tokens'));
assert.ok(metaStr.includes('~0,10 ct'));

const mdInput = [
  '### Analyse & Risiken',
  '',
  '- **Verkehrswert:** 88.000 EUR',
  '- [ZVG Link](https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=165906&land_abk=nw)',
  '',
  '| Punkt | Wert |',
  '|---|---|',
  '| Miete | 790 EUR |',
  '',
  '<script>alert(1)</script>'
].join('\n');
const rendered = vmObj.formatAiMarkdown(mdInput);
assert.ok(rendered.includes('<h5 '), 'Heading should render as HTML');
assert.ok(rendered.includes('<strong '), 'Bold should render as strong tag');
assert.ok(rendered.includes('<ul '), 'Bullets should render as ul list');
assert.ok(rendered.includes('<table '), 'Markdown table should render as table');
assert.ok(rendered.includes('/api/properties/zvg-view?zvg_id=165906'), 'ZVG link in markdown should route to viewer');
assert.ok(!rendered.includes('<script>alert(1)</script>'), 'Raw HTML script tag must be escaped');
console.log('JS_HARNESS_OK');
"""
        proc = subprocess.run(["node", "-e", js_harness], capture_output=True, text=True, check=True)
        self.assertIn("JS_HARNESS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
