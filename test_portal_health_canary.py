"""
Unit & Integration Tests for Portal Health & Canary Monitoring System.
Verifies canary checks, startpage alert state management, incident recording,
and Telegram alerting logic.
"""

import os
import tempfile
import unittest
from unittest.mock import patch, MagicMock

_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(_TMP_DIR.name, "test_canary.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.auth import hash_session_token, get_auth_config  # noqa: E402
from app.portal_health import (  # noqa: E402
    run_canary_checks,
    get_portal_health_status,
    record_portal_incident,
    dismiss_portal_alert,
    check_scraper_api_quota,
)
from app.telegram_notifier import send_system_telegram_alert  # noqa: E402
from app.database import init_db, get_system_setting, set_system_setting  # noqa: E402


class TestPortalHealthCanary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)
        cfg = get_auth_config()
        token = hash_session_token(cfg["username"], cfg["password"], cfg["secret"])
        cls.client.cookies.set("immo_session", token)

    @classmethod
    def tearDownClass(cls):
        try:
            _TMP_DIR.cleanup()
        except Exception:
            pass

    def setUp(self):
        # Reset alert settings before each test
        set_system_setting("portal_alert_active", "0")
        set_system_setting("portal_alert_message", "")
        set_system_setting("portal_health_status", "")
        set_system_setting("portal_health_overall", "healthy")
        set_system_setting("portal_health_quota", "")
        set_system_setting("telegram_last_canary_alert", "")
        set_system_setting("telegram_last_alert_immowelt", "")
        set_system_setting("telegram_last_alert_kleinanzeigen", "")
        set_system_setting("telegram_last_alert_immoscout24", "")
        set_system_setting("telegram_last_alert_kip", "")
        set_system_setting("telegram_last_alert_ohne-makler.net", "")
        set_system_setting("telegram_last_alert_zvg-portal", "")

    def test_get_portal_health_status(self):
        status = get_portal_health_status()
        self.assertIn("overall", status)
        self.assertIn("portals", status)
        self.assertIn("alert", status)
        for p in ("Kleinanzeigen", "ImmoScout24", "Immowelt", "KIP", "ohne-makler.net", "ZVG-Portal"):
            self.assertIn(p, status["portals"])

        # Legacy 3-portal cached state must also backfill newly added canary portals cleanly
        set_system_setting("portal_health_status", '{"Kleinanzeigen":{"status":"healthy"},"ImmoScout24":{"status":"healthy"},"Immowelt":{"status":"healthy"}}')
        legacy_merged = get_portal_health_status()
        for p in ("KIP", "ohne-makler.net", "ZVG-Portal"):
            self.assertIn(p, legacy_merged["portals"])
            self.assertEqual(legacy_merged["portals"][p]["status"], "unknown")

    @patch("app.scrapers.kleinanzeigen.scrape_kleinanzeigen_deals")
    @patch("app.scrapers.immoscout.search_immoscout_deals")
    @patch("app.scrapers.immowelt.fetch_immowelt_expose")
    @patch("app.scrapers.kip.search_kip_deals")
    @patch("app.scrapers.ohne_makler.search_ohne_makler_deals")
    @patch("app.scrapers.zvg.search_zvg_deals")
    def test_run_canary_checks_all_healthy(self, mock_zvg, mock_om, mock_kip, mock_iw, mock_is, mock_ka):
        mock_ka.return_value = [{"title": "KA Wohnung", "purchase_price": 120000.0, "living_space": 60.0}]
        mock_is.return_value = [{"title": "IS24 Wohnung", "purchase_price": 150000.0, "living_space": 70.0}]
        mock_iw.return_value = {"success": True, "price": 75000.0, "living_space": 59.0, "city": "Hagen"}
        mock_kip.return_value = [{"title": "KIP ETW", "purchase_price": 198400.0, "living_space": 67.0}]
        mock_om.return_value = [{"title": "OM ETW", "purchase_price": 289000.0, "living_space": 107.0}]
        mock_zvg.return_value = [{"title": "ZVG ETW", "purchase_price": 72000.0, "living_space": 67.0, "portal_url": "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=1&land_abk=nw"}]

        res = run_canary_checks()
        self.assertEqual(res["overall"], "healthy")
        self.assertFalse(res["alert_active"])
        for p in ("Kleinanzeigen", "ImmoScout24", "Immowelt", "KIP", "ohne-makler.net", "ZVG-Portal"):
            self.assertEqual(res["portals"][p]["status"], "healthy", f"{p} not healthy: {res['portals'].get(p)}")

    @patch("app.scrapers.kleinanzeigen.scrape_kleinanzeigen_deals")
    @patch("app.scrapers.immoscout.search_immoscout_deals")
    @patch("app.scrapers.immowelt.fetch_immowelt_expose")
    @patch("app.scrapers.kip.search_kip_deals")
    @patch("app.scrapers.ohne_makler.search_ohne_makler_deals")
    @patch("app.scrapers.zvg.search_zvg_deals")
    @patch("app.portal_health.send_system_telegram_alert")
    def test_run_canary_checks_immowelt_failing_triggers_alert_and_telegram(
        self, mock_tg, mock_zvg, mock_om, mock_kip, mock_iw, mock_is, mock_ka
    ):
        mock_ka.return_value = [{"title": "KA Wohnung", "purchase_price": 120000.0, "living_space": 60.0}]
        mock_is.return_value = [{"title": "IS24 Wohnung", "purchase_price": 150000.0, "living_space": 70.0}]
        mock_kip.return_value = [{"title": "KIP ETW", "purchase_price": 198400.0, "living_space": 67.0}]
        mock_om.return_value = [{"title": "OM ETW", "purchase_price": 289000.0, "living_space": 107.0}]
        mock_zvg.return_value = [{"title": "ZVG ETW", "purchase_price": 72000.0, "living_space": 67.0, "portal_url": "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=1&land_abk=nw"}]
        # Immowelt fails due to format change (e.g. price and sqm not found)
        mock_iw.return_value = {"success": False, "status_code": 422, "error": "Schema-Änderung: Kaufpreis nicht auffindbar"}

        res = run_canary_checks(force_notify=True)
        self.assertEqual(res["overall"], "critical")
        self.assertTrue(res["alert_active"])
        self.assertIn("Immowelt", res["alert_message"])
        mock_tg.assert_called_once()
        call_kwargs = mock_tg.call_args[1]
        # Clearly identify ONLY the failing portal
        self.assertEqual(call_kwargs["portal"], "Immowelt")
        # Clearly provide the tested failing URL
        self.assertIn("immowelt.de/expose", call_kwargs.get("target_url", ""))
        self.assertIn("Immowelt", call_kwargs.get("portal_statuses", {}))

    def test_record_portal_incident_and_dismiss(self):
        with patch("app.portal_health.send_system_telegram_alert") as mock_tg:
            record_portal_incident(
                portal="Immowelt",
                reason="Pflichtfelder Kaufpreis/Wohnfläche fehlen",
                details="HTTP 200 aber React-State geändert"
            )
            mock_tg.assert_called_once()

            status = get_portal_health_status()
            self.assertTrue(status["alert"]["active"])
            self.assertIn("Immowelt", status["alert"]["title"])

            dismiss_portal_alert()
            status_after = get_portal_health_status()
            self.assertFalse(status_after["alert"]["active"])

    def test_portal_health_api_endpoints(self):
        # 1. GET /api/portal-health
        resp_get = self.client.get("/api/portal-health")
        self.assertEqual(resp_get.status_code, 200)
        data = resp_get.json()
        self.assertIn("overall", data)
        self.assertIn("alert", data)

        # 2. POST /api/portal-health/dismiss
        resp_dismiss = self.client.post("/api/portal-health/dismiss")
        self.assertEqual(resp_dismiss.status_code, 200)
        self.assertTrue(resp_dismiss.json().get("success"))

    @patch("requests.post")
    def test_telegram_system_alert_payload_formatting(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        res = send_system_telegram_alert(
            title="Immowelt Layout geändert",
            message="Kaufpreise können nicht ausgelesen werden",
            portal="Immowelt",
            target_url="https://www.immowelt.de/expose/test-123",
            error_details="Key 'hardFacts' missing",
            portal_statuses={
                "Kleinanzeigen": {"status": "healthy", "message": "3 Inserate ok"},
                "ImmoScout24": {"status": "healthy", "message": "3 Inserate ok"},
                "Immowelt": {"status": "degraded", "message": "HTTP 403 Bot-Schutz"}
            },
            bot_token="123456:ABC-DEF",
            chat_id="987654321",
            base_url="https://immometrica.local"
        )
        self.assertTrue(res["success"])
        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args[1]
        payload = call_kwargs["json"]
        self.assertEqual(payload["chat_id"], "987654321")
        self.assertIn("Immowelt", payload["text"])
        self.assertIn("https://www.immowelt.de/expose/test-123", payload["text"])
        self.assertIn("Status aller Portale im Check", payload["text"])
        self.assertIn("https://immometrica.local", payload["text"])

    def test_check_scraper_api_quota_remaining_calls_math(self):
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "creditsLeft": 150,
            "requestCount": 850,
            "requestLimit": 1000,
            "nextBillingDate": "2026-12-21T18:59:17.000Z",
        }
        secret_dummy_key = "test_secret_scraperapi_key_999"
        with patch.dict(os.environ, {
            "SCRAPER_API_KEY": secret_dummy_key,
            "SCRAPING_SERVICE": "scraperapi",
            "SCRAPER_API_ENABLED": "1",
            "SCRAPER_PREMIUM_MODE": "fallback",
        }):
            with patch("app.portal_health.requests.get", return_value=fake_resp) as mock_get:
                quota = check_scraper_api_quota(allow_in_testing=True)

        mock_get.assert_called_once()
        self.assertTrue(quota["checked"])
        self.assertFalse(quota["quota_exhausted"])
        self.assertEqual(quota["credits_left"], 150)
        self.assertEqual(quota["remaining_calls_standard"], 15)
        self.assertEqual(quota["remaining_calls_premium"], 7)
        self.assertEqual(quota["remaining_calls_display"], "7–15")
        self.assertEqual(quota["next_billing_date_de"], "21.12.2026")
        self.assertNotIn(secret_dummy_key, quota["message"])

    @patch("app.scrapers.kleinanzeigen.scrape_kleinanzeigen_deals")
    @patch("app.scrapers.immoscout.search_immoscout_deals")
    @patch("app.scrapers.immowelt.fetch_immowelt_expose")
    @patch("app.scrapers.kip.search_kip_deals")
    @patch("app.scrapers.ohne_makler.search_ohne_makler_deals")
    @patch("app.scrapers.zvg.search_zvg_deals")
    @patch("app.portal_health.check_scraper_api_quota")
    @patch("app.portal_health.send_system_telegram_alert")
    def test_run_canary_checks_immowelt_quota_exhausted_diagnosis(
        self, mock_tg, mock_quota, mock_zvg, mock_om, mock_kip, mock_iw, mock_is, mock_ka
    ):
        mock_ka.return_value = [{"title": "KA Wohnung", "purchase_price": 120000.0, "living_space": 60.0}]
        mock_is.return_value = [{"title": "IS24 Wohnung", "purchase_price": 150000.0, "living_space": 70.0}]
        mock_kip.return_value = [{"title": "KIP ETW", "purchase_price": 198400.0, "living_space": 67.0}]
        mock_om.return_value = [{"title": "OM ETW", "purchase_price": 289000.0, "living_space": 107.0}]
        mock_zvg.return_value = [{"title": "ZVG ETW", "purchase_price": 72000.0, "living_space": 67.0, "portal_url": "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=1&land_abk=nw"}]
        mock_iw.return_value = {"success": False, "status_code": 403, "error": "Blocked"}
        mock_quota.return_value = {
            "configured": True,
            "checked": True,
            "credits_left": 0,
            "request_count": 3660,
            "request_limit": 1000,
            "remaining_calls_standard": 0,
            "remaining_calls_premium": 0,
            "remaining_calls_display": "0",
            "quota_exhausted": True,
            "next_billing_date_de": "21.12.2026",
            "status": "exhausted",
            "message": "ScraperAPI-Kontingent erschöpft: 0 Credits / 0 Immowelt-API-Abrufe übrig",
        }
        mock_tg.return_value = {"success": True}

        with patch.dict(os.environ, {"TESTING": "1"}):
            res = run_canary_checks(force_notify=True)

        iw = res["portals"]["Immowelt"]
        self.assertTrue(iw["quota_exhausted"])
        self.assertEqual(iw["failure_cause"], "quota_exhausted")
        self.assertIn("aufgebrauchte ScraperAPI-Kontingent", iw["message"])
        self.assertIn("kein Portal-Layout-Fehler", iw["message"])
        self.assertIn("ScraperAPI-Kontingent erschöpft", res["alert_title"])
        mock_tg.assert_called_once()
        self.assertIn("Kontingent aufgebraucht", mock_tg.call_args[1]["title"])

        cached = get_portal_health_status()
        self.assertEqual(cached["scraper_quota"]["credits_left"], 0)
        self.assertTrue(cached["scraper_quota"]["quota_exhausted"])

    @patch("app.scrapers.kleinanzeigen.scrape_kleinanzeigen_deals")
    @patch("app.scrapers.immoscout.search_immoscout_deals")
    @patch("app.scrapers.immowelt.fetch_immowelt_expose")
    @patch("app.scrapers.kip.search_kip_deals")
    @patch("app.scrapers.ohne_makler.search_ohne_makler_deals")
    @patch("app.scrapers.zvg.search_zvg_deals")
    @patch("app.portal_health.check_scraper_api_quota")
    @patch("app.portal_health.send_system_telegram_alert")
    def test_run_canary_checks_immowelt_portal_error_with_healthy_quota(
        self, mock_tg, mock_quota, mock_zvg, mock_om, mock_kip, mock_iw, mock_is, mock_ka
    ):
        mock_ka.return_value = [{"title": "KA Wohnung", "purchase_price": 120000.0, "living_space": 60.0}]
        mock_is.return_value = [{"title": "IS24 Wohnung", "purchase_price": 150000.0, "living_space": 70.0}]
        mock_kip.return_value = [{"title": "KIP ETW", "purchase_price": 198400.0, "living_space": 67.0}]
        mock_om.return_value = [{"title": "OM ETW", "purchase_price": 289000.0, "living_space": 107.0}]
        mock_zvg.return_value = [{"title": "ZVG ETW", "purchase_price": 72000.0, "living_space": 67.0, "portal_url": "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=1&land_abk=nw"}]
        mock_iw.return_value = {"success": False, "status_code": 422, "error": "Schema-Änderung"}
        mock_quota.return_value = {
            "configured": True,
            "checked": True,
            "credits_left": 500,
            "request_count": 500,
            "request_limit": 1000,
            "remaining_calls_standard": 50,
            "remaining_calls_premium": 25,
            "remaining_calls_display": "25–50",
            "quota_exhausted": False,
            "next_billing_date_de": "21.12.2026",
            "status": "ok",
            "message": "Noch ca. 25–50 Immowelt-API-Abrufe übrig (500 Credits frei)",
        }
        mock_tg.return_value = {"success": True}

        res = run_canary_checks(force_notify=True)
        iw = res["portals"]["Immowelt"]
        self.assertFalse(iw["quota_exhausted"])
        self.assertEqual(iw["failure_cause"], "portal_or_layout_error")
        self.assertIn("Portal-/Layout-Ursache", iw["message"])
        self.assertIn("Portal-Format", mock_tg.call_args[1]["title"])

    def test_immowelt_gateway_quota_response_no_premium_escalation(self):
        from app.scrapers.immowelt import (
            fetch_immowelt_expose,
            reset_immowelt_gateway_state,
        )

        reset_immowelt_gateway_state()
        direct_block = MagicMock()
        direct_block.status_code = 403
        direct_block.text = "<html><title>immowelt.de</title><script>captcha-delivery.com datadome</script></html>"

        gw_quota = MagicMock()
        gw_quota.status_code = 403
        gw_quota.text = "You have exhausted your API credits. Please visit the billing page to upgrade your plan."

        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if "api.scraperapi.com" in url:
                return gw_quota
            return direct_block

        try:
            with patch.dict(os.environ, {
                "SCRAPER_API_KEY": "dummy_test_key",
                "SCRAPING_SERVICE": "scraperapi",
                "SCRAPER_API_ENABLED": "1",
                "SCRAPER_DIRECT_FIRST": "1",
                "SCRAPER_PREMIUM_MODE": "fallback",
                "SCRAPER_PROXY_URL": "",
            }):
                with patch("app.scrapers.immowelt.requests.get", side_effect=fake_get):
                    res = fetch_immowelt_expose("https://www.immowelt.de/expose/461cd070-709d-40a9-9dc4-55fcc8111e86", use_cache=False)
        finally:
            reset_immowelt_gateway_state()

        self.assertFalse(res["success"])
        self.assertTrue(res["quota_exhausted"])
        self.assertIn("Scraper-Kontingent erschöpft", res["error"])
        # Must NOT escalate to &premium=true once gateway reports exhausted credits
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("premium=true" not in u for u in calls))

    @patch("app.scrapers.kleinanzeigen.scrape_kleinanzeigen_deals")
    @patch("app.scrapers.immoscout.search_immoscout_deals")
    @patch("app.scrapers.immowelt.fetch_immowelt_expose")
    @patch("app.scrapers.kip.search_kip_deals")
    @patch("app.scrapers.ohne_makler.search_ohne_makler_deals")
    @patch("app.scrapers.zvg.search_zvg_deals")
    @patch("app.portal_health.send_system_telegram_alert")
    def test_run_canary_checks_kip_degraded_triggers_alert(
        self, mock_tg, mock_zvg, mock_om, mock_kip, mock_iw, mock_is, mock_ka
    ):
        mock_ka.return_value = [{"title": "KA Wohnung", "purchase_price": 120000.0, "living_space": 60.0}]
        mock_is.return_value = [{"title": "IS24 Wohnung", "purchase_price": 150000.0, "living_space": 70.0}]
        mock_iw.return_value = {"success": True, "price": 75000.0, "living_space": 59.0, "city": "Hagen"}
        mock_kip.return_value = [{"title": "Kaputt ohne Preis", "purchase_price": 0.0, "living_space": 0.0}]
        mock_om.return_value = [{"title": "OM ETW", "purchase_price": 289000.0, "living_space": 107.0}]
        mock_zvg.return_value = [{"title": "ZVG Plot", "purchase_price": 45000.0, "living_space": 0.0, "portal_url": "https://www.zvg-portal.de/index.php?button=showZvg&zvg_id=9&land_abk=nw"}]
        mock_tg.return_value = {"success": True}

        res = run_canary_checks(force_notify=True)
        self.assertEqual(res["overall"], "degraded")
        self.assertEqual(res["portals"]["KIP"]["status"], "degraded")
        self.assertEqual(res["portals"]["ohne-makler.net"]["status"], "healthy")
        self.assertEqual(res["portals"]["ZVG-Portal"]["status"], "healthy")
        mock_tg.assert_called_once()
        self.assertEqual(mock_tg.call_args[1]["portal"], "KIP")
        self.assertIn("kip.net", mock_tg.call_args[1]["target_url"])

    @patch("app.scrapers.kleinanzeigen.scrape_kleinanzeigen_deals")
    @patch("app.scrapers.immoscout.search_immoscout_deals")
    @patch("app.scrapers.immowelt.fetch_immowelt_expose")
    @patch("app.scrapers.kip.search_kip_deals")
    @patch("app.scrapers.ohne_makler.search_ohne_makler_deals")
    @patch("app.scrapers.zvg.search_zvg_deals")
    @patch("app.portal_health.send_system_telegram_alert")
    def test_run_canary_checks_ohne_makler_critical_and_zvg_degraded(
        self, mock_tg, mock_zvg, mock_om, mock_kip, mock_iw, mock_is, mock_ka
    ):
        mock_ka.return_value = [{"title": "KA Wohnung", "purchase_price": 120000.0, "living_space": 60.0}]
        mock_is.return_value = [{"title": "IS24 Wohnung", "purchase_price": 150000.0, "living_space": 70.0}]
        mock_iw.return_value = {"success": True, "price": 75000.0, "living_space": 59.0, "city": "Hagen"}
        mock_kip.return_value = [{"title": "KIP ETW", "purchase_price": 198400.0, "living_space": 67.0}]
        mock_om.side_effect = RuntimeError("HTMX Formular nicht gefunden")
        mock_zvg.return_value = []
        mock_tg.return_value = {"success": True}

        res = run_canary_checks(force_notify=True)
        self.assertEqual(res["overall"], "critical")
        self.assertEqual(res["portals"]["ohne-makler.net"]["status"], "critical")
        self.assertEqual(res["portals"]["ohne-makler.net"]["status_code"], 500)
        self.assertIn("HTMX Formular nicht gefunden", res["portals"]["ohne-makler.net"]["message"])
        self.assertEqual(res["portals"]["ZVG-Portal"]["status"], "degraded")
        mock_tg.assert_called_once()
        self.assertIn("ohne-makler.net", mock_tg.call_args[1]["portal"])
        self.assertIn("ZVG-Portal", mock_tg.call_args[1]["portal"])
        self.assertIn("ohne-makler.net", mock_tg.call_args[1]["target_url"])
        self.assertIn("zvg-portal.de", mock_tg.call_args[1]["target_url"])


if __name__ == "__main__":
    unittest.main()
