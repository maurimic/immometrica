import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ["TESTING"] = "1"

import app.database as db_mod  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.auth import COOKIE_NAME, get_auth_config, hash_session_token  # noqa: E402
from app.main import app, assemble_index_html  # noqa: E402


def _auth_cookies():
    cfg = get_auth_config()
    token = hash_session_token(cfg["username"], cfg["password"], cfg["secret"])
    return {COOKIE_NAME: token}


def _mock_resp(status_code: int = 200, text: str = "", url: str = "", json_data=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.url = url
    resp.headers = headers or {}
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


class TestKipAndOhneMakler(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._db_path = os.path.join(cls._tmp_dir.name, "test_kip_om.db")
        cls._db_patcher = patch.object(db_mod, "DB_PATH", cls._db_path)
        cls._db_patcher.start()
        db_mod.init_db()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        try:
            cls._db_patcher.stop()
        except Exception:
            pass
        try:
            cls._tmp_dir.cleanup()
        except Exception:
            pass

    def setUp(self):
        from app.scrapers.kip import reset_kip_state
        from app.scrapers.ohne_makler import reset_ohne_makler_state

        reset_kip_state()
        reset_ohne_makler_state()

    # ------------------------------------------------------------------
    # 1. KIP Unit Tests
    # ------------------------------------------------------------------
    def test_01_kip_canonical_region_path_and_redirect_loop_guard(self):
        from app.scrapers.kip import _canonical_kip_region_path, _kip_get

        self.assertEqual(_canonical_kip_region_path("nordrhein-westfalen,essen,essen,45127"), "/nordrhein-westfalen/essen")
        self.assertEqual(_canonical_kip_region_path("saarland,saarlouis,dillingen"), "/saarland/saarlouis")
        self.assertEqual(_canonical_kip_region_path("berlin,berlin,mitte"), "/berlin")
        self.assertEqual(_canonical_kip_region_path("hamburg"), "/hamburg")
        self.assertEqual(_canonical_kip_region_path("bayern"), "/bayern")

        # Self-redirect loop guard: HTTP 301 back to identical URL must stop on first hop
        loop_url = "https://www.kip.net/nordrhein-westfalen/essen/essen/kaufen/haeuser"
        with patch(
            "app.scrapers.kip.requests.get",
            return_value=_mock_resp(301, headers={"Location": loop_url}, url=loop_url),
        ) as m_get:
            res = _kip_get(loop_url, timeout=5.0)
            self.assertEqual(res.status_code, 301)
            self.assertEqual(m_get.call_count, 1)

    def test_02_kip_card_and_expose_parsing_and_zvg_and_offline(self):
        from app.scrapers.kip import _extract_kip_cards, fetch_kip_expose

        list_html = """
        <div class="list-element">
          <h3><a href="/nordrhein-westfalen/essen/kaufen/Wohnung_W12345">Helle 3-Zimmer-ETW in Südviertel</a></h3>
          <h4>45136 Essen</h4>
          <dl><dt>198.400 €</dt><dd>Kaufpreis</dd></dl>
          <dl><dt>67,00 m²</dt><dd>Wohnfläche</dd></dl>
          <dl><dt>3</dt><dd>Zimmer</dd></dl>
          <dl><dt>nein</dt><dd>Käuferprovision</dd></dl>
          <img src="//media.wunschgrundstueck.de/bilder/image/12345/01.jpg" />
        </div>
        <div class="list-element">
          <h3><a href="/nordrhein-westfalen/essen/kaufen/Wohnung_W99999">Dummy Logo Skip</a></h3>
          <img src="/bilder/logo/kip_logo.png" />
        </div>
        """
        cards = _extract_kip_cards(list_html, "https://www.kip.net/nordrhein-westfalen/essen/kaufen/wohnungen")
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["portal_url"], "https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_W12345")
        self.assertEqual(cards[0]["price"], 198400.0)
        self.assertEqual(cards[0]["living_space"], 67.0)
        self.assertEqual(cards[0]["rooms"], 3.0)
        self.assertEqual(cards[0]["postal_code"], "45136")
        self.assertEqual(cards[0]["city"], "Essen")
        self.assertEqual(cards[0]["commission_percent"], 0.0)
        self.assertEqual(cards[0]["thumb_url"], "https://media.wunschgrundstueck.de/bilder/image/12345/01.jpg")
        self.assertEqual(cards[1]["thumb_url"], "")

        expose_url = "https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_W7587577"
        expose_html = """
        <html><head><title>ETW Essen</title></head><body>
          <h1>Gepflegte Eigentumswohnung in Rüttenscheid</h1>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Objektadresse</h2></div>
            <p>Adelgundenweg 20, 45136 Essen</p>
          </div>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Angaben zur Immobilie</h2></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Kaufpreis</span><span class="exposeInfoBoxValue">198.400,00 €</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Wohnfläche</span><span class="exposeInfoBoxValue">67,00 m²</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Zimmer</span><span class="exposeInfoBoxValue">3</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Baujahr</span><span class="exposeInfoBoxValue">1965</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Hausgeld</span><span class="exposeInfoBoxValue">219,00 €</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Käuferprovision</span><span class="exposeInfoBoxValue">nein</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Aktuelle Nutzung</span><span class="exposeInfoBoxValue">vermietet</span></div>
          </div>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Objektbeschreibung</h2></div>
            <p>Die gepflegte Wohnung erzielt aktuell 620 € Kaltmiete monatlich und bietet solides Potenzial.</p>
          </div>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Kontakt zum Anbieter</h2></div>
            <p>Dieser Text darf nicht in der Objektbeschreibung landen!</p>
          </div>
          <img src="https://www.kip.net/bilder/1x1.png" />
          <img src="/bilder/spinner_rot.gif" />
          <img src="https://media.wunschgrundstueck.de/bilder/image/7587577/a.jpg" />
          <a href="https://media.wunschgrundstueck.de/bilder/image/7587577/b.jpg">Bild</a>
        </body></html>
        """
        with patch("app.scrapers.kip._kip_get", return_value=_mock_resp(200, text=expose_html, url=expose_url)), \
             patch("app.scrapers.kip.resolve_city_coordinates", return_value=(51.437, 7.019)):
            res = fetch_kip_expose(expose_url)

        self.assertTrue(res["success"])
        self.assertEqual(res["address"], "Adelgundenweg 20, 45136 Essen")
        self.assertEqual(res["postal_code"], "45136")
        self.assertEqual(res["city"], "Essen")
        self.assertEqual(res["price"], 198400.0)
        self.assertEqual(res["living_space"], 67.0)
        self.assertEqual(res["year_built"], 1965)
        self.assertEqual(res["hausgeld"], 219.0)
        self.assertEqual(res["commission_percent"], 0.0)
        self.assertEqual(res["current_rent"], 620.0)
        self.assertEqual(res["is_rented"], 1)
        self.assertEqual(res["is_foreclosure"], 0)
        self.assertEqual(
            res["images"],
            [
                "https://media.wunschgrundstueck.de/bilder/image/7587577/a.jpg",
                "https://media.wunschgrundstueck.de/bilder/image/7587577/b.jpg",
            ],
        )
        self.assertNotIn("Kontakt zum Anbieter", res["description"])
        self.assertNotIn("darf nicht in der Objektbeschreibung landen", res["description"])

        # ZVG teaser on KIP
        zvg_url = "https://www.kip.net/nordrhein-westfalen/bochum/kaufen/Haus_H1111"
        zvg_html = """
        <html><body>
          <h1>Mehrfamilienhaus im Wege der Zwangsversteigerung</h1>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Objektadresse</h2></div>
            <p>Hattinger Str. 5, 44789 Bochum</p>
          </div>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Angaben zur Immobilie</h2></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Verkehrswert</span><span class="exposeInfoBoxValue">240.000 €</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Wohnfläche</span><span class="exposeInfoBoxValue">210 m²</span></div>
          </div>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Anbieter dieses Objekts</h2></div>
            <p>AZ Agentur fuer Zwangsversteigerungsinformationen GmbH - Keine Originalbilder</p>
          </div>
        </body></html>
        """
        with patch("app.scrapers.kip._kip_get", return_value=_mock_resp(200, text=zvg_html, url=zvg_url)), \
             patch("app.scrapers.kip.resolve_city_coordinates", return_value=(51.47, 7.21)):
            zvg_res = fetch_kip_expose(zvg_url)
        self.assertTrue(zvg_res["success"])
        self.assertEqual(zvg_res["is_foreclosure"], 1)
        self.assertEqual(zvg_res["commission_percent"], 0.0)
        self.assertEqual(zvg_res["price"], 240000.0)

        # Header InfoBox PLZ fallback (when Objektadresse hides street with "vom Anbieter nicht freigegeben")
        hdr_url = "https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_HDR1"
        hdr_html = """
        <html><head><title>45130 Essen (Objekt-ID: W123 | Essen Rüttenscheid)</title></head><body>
          <h1>Schöne Altbauwohnung</h1>
          <div class="exposeInfoBox">
            <div><h2 class="adress">45130 Essen</h2></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Kaufpreis</span><span class="exposeInfoBoxValue">250.000,00 €</span></div>
            <div class="exposeInfoBoxRow"><span class="exposeInfoBoxKey">Wohnfläche</span><span class="exposeInfoBoxValue">80,00 m²</span></div>
          </div>
          <div class="exposeInfoBox">
            <div class="exposeInfoBoxHeader"><h2>Objektadresse</h2></div>
            <p>Die genaue Adresse des Objekts ist vom Anbieter nicht freigegeben.</p>
          </div>
        </body></html>
        """
        with patch("app.scrapers.kip._kip_get", return_value=_mock_resp(200, text=hdr_html, url=hdr_url)), \
             patch("app.scrapers.kip.resolve_city_coordinates", return_value=(51.43, 7.00)):
            hdr_res = fetch_kip_expose(hdr_url)
        self.assertTrue(hdr_res["success"])
        self.assertEqual(hdr_res["postal_code"], "45130")
        self.assertEqual(hdr_res["city"], "Essen")

        # Offline HTTP 410
        off_url = "https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_OFF410"
        with patch("app.scrapers.kip._kip_get", return_value=_mock_resp(410, text="Objekt nicht gefunden", url=off_url)):
            off_res = fetch_kip_expose(off_url)
        self.assertFalse(off_res["success"])
        self.assertEqual(off_res["status_code"], 410)

    # ------------------------------------------------------------------
    # 2. ohne-makler.net Unit Tests
    # ------------------------------------------------------------------
    def test_03_om_geodb_htmx_search_and_card_extraction(self):
        from app.scrapers.ohne_makler import _extract_om_cards, _fetch_om_search_html

        geodb_payload = [{"id": 123, "name": "Duisburg", "finder_label": "47051 Duisburg"}]
        search_page_html = """
        <form id="search-form" hx-post="/livecomponents/search-list/">
          <input type="hidden" name="csrfmiddlewaretoken" value="csrf_abc_123" />
        </form>
        """
        htmx_result_html = """
        <div class="card">
          <a href="/immobilie/abc123/">Top 4-Zimmer-Wohnung Duisburg</a>
          <span>289.000 €</span>
          <span>107 m²</span>
          <span>4 Zimmer</span>
          <span>47051 Duisburg</span>
          <img src="https://media.ohne-makler.net/rs:fit:488:320/plain/s3://om/a.jpg" />
        </div>
        """

        sess_mock = MagicMock()
        sess_mock.cookies = {}
        sess_mock.get.return_value = _mock_resp(200, text=search_page_html)
        sess_mock.post.return_value = _mock_resp(
            200,
            text=htmx_result_html,
            headers={"HX-Trigger": '{"om:push-url": {"url": "/immobilien/immobilie-kaufen/nordrhein-westfalen/duisburg/?radius=25"}}'},
        )

        with patch("app.scrapers.ohne_makler.requests.get", return_value=_mock_resp(200, json_data=geodb_payload)), \
             patch("app.scrapers.ohne_makler.requests.Session", return_value=sess_mock):
            html, canon_url = _fetch_om_search_html(city="Duisburg", radius_km=25, object_class="WHNG")

        self.assertIn("/immobilie/abc123/", html)
        self.assertIn("/duisburg/?radius=25", canon_url)
        post_kwargs = sess_mock.post.call_args[1]
        self.assertEqual(post_kwargs["headers"]["X-CSRFToken"], "csrf_abc_123")
        self.assertEqual(post_kwargs["headers"]["HX-Request"], "true")
        self.assertEqual(post_kwargs["data"]["marketing_type"], "SELL")
        self.assertEqual(post_kwargs["data"]["object_class"], "WHNG")

        cards = _extract_om_cards(html, canon_url)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["portal_url"], "https://www.ohne-makler.net/immobilie/abc123/")
        self.assertEqual(cards[0]["price"], 289000.0)
        self.assertEqual(cards[0]["living_space"], 107.0)
        self.assertEqual(cards[0]["postal_code"], "47051")
        self.assertEqual(cards[0]["city"], "Duisburg")

    def test_04_om_expose_parsing_coords_rent_gallery_and_offline(self):
        from app.scrapers.ohne_makler import fetch_ohne_makler_expose

        om_url = "https://www.ohne-makler.net/immobilie/mx66w4/"
        om_html = """
        <html><head><title>Eigentumswohnung - Essen</title></head><body>
          <div>
            <h1>Großzügige Eigentumswohnung mit Balkon</h1>
            <a href="#ort">An der Zeche Heinrich 11, 45277 Essen (Überruhr) – Nordrhein-Westfalen</a>
          </div>
          <table>
            <tr><th>Objekt-Nr</th><td>MX66W4</td></tr>
            <tr><th>Objektart</th><td>Etagenwohnung</td></tr>
            <tr><th>Aktuelle Nutzung</th><td>Vermietet</td></tr>
            <tr><th>Kaufpreis</th><td>289.000 €</td></tr>
            <tr><th>Wohnfläche</th><td>107 m²</td></tr>
            <tr><th>Zimmer</th><td>4</td></tr>
            <tr><th>Baujahr</th><td>1978</td></tr>
            <tr><th>Hausgeld</th><td>331 €</td></tr>
            <tr><th>Kaltmiete mtl.</th><td>1.090 €</td></tr>
          </table>
          <div class="prose">
            Sehr gepflegte 4-Zimmer-Wohnung in ruhiger Lage, zuverlässig vermietet ohne Maklerprovision.
          </div>
          <img src="https://media.ohne-makler.net/rs:fit:488:320/plain/s3://bucket/photo1.jpg?sig=aaa" />
          <a href="https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://bucket/photo1.jpg?sig=bbb">HD 1</a>
          <img src="https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://bucket/photo2.jpg?sig=ccc" />
          <img src="https://media.ohne-makler.net/static/maplibre/pin.png" />
          <script>
            new maplibregl.Marker().setLngLat([7.07637, 51.41627]).addTo(map);
          </script>
        </body></html>
        """
        with patch("app.scrapers.ohne_makler.requests.get", return_value=_mock_resp(200, text=om_html, url=om_url)):
            res = fetch_ohne_makler_expose(om_url)

        self.assertTrue(res["success"])
        self.assertEqual(res["address"], "An der Zeche Heinrich 11, 45277 Essen")
        self.assertEqual(res["postal_code"], "45277")
        self.assertEqual(res["city"], "Essen")
        self.assertEqual(res["lat"], 51.41627)
        self.assertEqual(res["lng"], 7.07637)
        self.assertEqual(res["price"], 289000.0)
        self.assertEqual(res["living_space"], 107.0)
        self.assertEqual(res["rooms"], 4.0)
        self.assertEqual(res["year_built"], 1978)
        self.assertEqual(res["hausgeld"], 331.0)
        self.assertEqual(res["commission_percent"], 0.0)
        self.assertEqual(res["is_private"], 1)
        self.assertEqual(res["current_rent"], 1090.0)
        self.assertEqual(res["is_rented"], 1)
        # HD 1920:1080 photo1 replaces 488:320 thumbnail, static maplibre excluded
        self.assertEqual(
            res["images"],
            [
                "https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://bucket/photo1.jpg?sig=bbb",
                "https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://bucket/photo2.jpg?sig=ccc",
            ],
        )

        # Offline redirect away from /immobilie/<slug>/
        off_url = "https://www.ohne-makler.net/immobilie/dead99/"
        with patch(
            "app.scrapers.ohne_makler.requests.get",
            return_value=_mock_resp(200, text="Übersicht", url="https://www.ohne-makler.net/immobilien/immobilie-kaufen/"),
        ):
            off_res = fetch_ohne_makler_expose(off_url)
        self.assertFalse(off_res["success"])
        self.assertEqual(off_res["status_code"], 410)

        # Offline HTTP 404
        with patch("app.scrapers.ohne_makler.requests.get", return_value=_mock_resp(404, text="Not Found", url=off_url)):
            off404 = fetch_ohne_makler_expose(off_url)
        self.assertFalse(off404["success"])
        self.assertEqual(off404["status_code"], 404)

    # ------------------------------------------------------------------
    # 3. Portal Registry, Availability, Routing, Import API & UI Wiring
    # ------------------------------------------------------------------
    def test_05_wiring_availability_fusion_scraping_and_images(self):
        from app.availability import check_portal_url_live, generate_live_search_url
        from app.image_analyst import extract_gallery_images
        from app.scraper import get_active_search_portals, scrape_multi_portal_deals
        from app.scrapers.deal_fusion import normalize_portal_url

        portals = get_active_search_portals(include_immowelt=False)
        self.assertIn("kip", portals)
        self.assertIn("ohne-makler", portals)

        self.assertEqual(
            normalize_portal_url("https://www.ohne-makler.net/immobilie/mx66w4/?utm_source=x#top"),
            "https://www.ohne-makler.net/immobilie/mx66w4/",
        )
        self.assertEqual(
            normalize_portal_url("https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_W123/?foo=bar#sec"),
            "https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_W123",
        )

        self.assertIn("kip.net", generate_live_search_url("KIP", "Essen"))
        self.assertIn("ohne-makler.net", generate_live_search_url("ohne-makler.net", "Duisburg"))

        kip_mock = {
            "success": True,
            "title": "KIP Test ETW",
            "price": 150000.0,
            "living_space": 65.0,
            "rooms": 2.5,
            "year_built": 1970,
            "address": "Weg 1, 45136 Essen",
            "postal_code": "45136",
            "city": "Essen",
            "lat": 51.45,
            "lng": 7.01,
            "description": "Beschreibung",
            "details": {"Hausgeld": "200 €"},
            "images": ["https://media.wunschgrundstueck.de/bilder/image/1/a.jpg"],
            "image_url": "https://media.wunschgrundstueck.de/bilder/image/1/a.jpg",
            "commission_percent": 0.0,
            "current_rent": 650.0,
            "is_rented": 1,
            "is_private": 0,
            "is_foreclosure": 0,
            "hausgeld": 200.0,
        }
        om_mock = {
            "success": True,
            "title": "OM Test Haus",
            "price": 290000.0,
            "living_space": 110.0,
            "rooms": 4.0,
            "year_built": 1982,
            "address": "Str 2, 47051 Duisburg",
            "postal_code": "47051",
            "city": "Duisburg",
            "lat": 51.43,
            "lng": 6.76,
            "description": "Privatverkauf",
            "details": {"Objektart": "Haus"},
            "images": ["https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://b/1.jpg"],
            "image_url": "https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://b/1.jpg",
            "commission_percent": 0.0,
            "current_rent": 0.0,
            "is_rented": 0,
            "is_private": 1,
            "is_foreclosure": 0,
            "hausgeld": 0.0,
        }

        with patch("app.scrapers.kip.fetch_kip_expose", return_value=kip_mock), \
             patch("app.scrapers.ohne_makler.fetch_ohne_makler_expose", return_value=om_mock):
            chk_kip = check_portal_url_live("https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_W1", "KIP")
            chk_om = check_portal_url_live("https://www.ohne-makler.net/immobilie/abc123/", "ohne-makler.net")
            imgs_kip = extract_gallery_images("https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_W1")
            imgs_om = extract_gallery_images("https://www.ohne-makler.net/immobilie/abc123/")

        self.assertTrue(chk_kip["is_online"])
        self.assertEqual(chk_kip["commission_percent"], 0.0)
        self.assertTrue(chk_om["is_online"])
        self.assertEqual(chk_om["lat"], 51.43)
        self.assertEqual(imgs_kip, kip_mock["images"])
        self.assertEqual(imgs_om, om_mock["images"])

        # scrape_multi_portal_deals routing
        with patch("app.scraper.search_kip_deals", return_value=[{"title": "KIP 1", "city": "Essen", "purchase_price": 120000, "living_space": 60, "gross_yield": 6.5, "source_portal": "KIP", "portal_url": "https://www.kip.net/k/1"}]) as m_kip, \
             patch("app.scraper.search_ohne_makler_deals", return_value=[{"title": "OM 1", "city": "Essen", "purchase_price": 180000, "living_space": 80, "gross_yield": 5.8, "source_portal": "ohne-makler.net", "portal_url": "https://www.ohne-makler.net/immobilie/x1/"}]) as m_om:
            res = scrape_multi_portal_deals(city="Essen", portals=["kip", "ohne-makler"], min_yield=0.0)

        m_kip.assert_called_once()
        m_om.assert_called_once()
        self.assertEqual(sorted(d["source_portal"] for d in res), ["KIP", "ohne-makler.net"])

    def test_06_import_url_endpoint_and_ui_bundles(self):
        kip_payload = {
            "success": True,
            "title": "KIP Import Test",
            "price": 198400.0,
            "living_space": 67.0,
            "land_area": 0.0,
            "rooms": 3.0,
            "year_built": 1965,
            "condition": "Gepflegt",
            "postal_code": "45136",
            "city": "Essen",
            "address": "Adelgundenweg 20, 45136 Essen",
            "lat": 51.437,
            "lng": 7.019,
            "description": "Provisionsfreie ETW laut Exposé.",
            "details": {"Hausgeld": "219,00 €"},
            "images": ["https://media.wunschgrundstueck.de/bilder/image/1/a.jpg"],
            "image_url": "https://media.wunschgrundstueck.de/bilder/image/1/a.jpg",
            "commission_percent": 0.0,
            "current_rent": 620.0,
            "is_rented": 1,
            "is_private": 1,
            "is_foreclosure": 0,
            "hausgeld": 219.0,
        }
        om_payload = {
            "success": True,
            "title": "OM Import Test",
            "price": 289000.0,
            "living_space": 107.0,
            "land_area": 0.0,
            "rooms": 4.0,
            "year_built": 1978,
            "condition": "Gepflegt",
            "postal_code": "45277",
            "city": "Essen",
            "address": "An der Zeche Heinrich 11, 45277 Essen",
            "lat": 51.41627,
            "lng": 7.07637,
            "description": "Ohne Makler vermietet.",
            "details": {"Hausgeld": "331 €"},
            "images": ["https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://b/1.jpg"],
            "image_url": "https://media.ohne-makler.net/rs:fit:1920:1080/plain/s3://b/1.jpg",
            "commission_percent": 0.0,
            "current_rent": 1090.0,
            "is_rented": 1,
            "is_private": 1,
            "is_foreclosure": 0,
            "hausgeld": 331.0,
        }

        with patch("app.scrapers.kip.fetch_kip_expose", return_value=kip_payload), \
             patch("app.scrapers.ohne_makler.fetch_ohne_makler_expose", return_value=om_payload), \
             patch("app.routers.properties.run_property_ai_audit", return_value={"ai_audit": {"summary": "OK"}}):
            r_kip = self.client.post(
                "/api/properties/import-url",
                json={"url": "https://www.kip.net/nordrhein-westfalen/essen/kaufen/Wohnung_WTEST1"},
                cookies=_auth_cookies(),
            )
            r_om = self.client.post(
                "/api/properties/import-url",
                json={"url": "https://www.ohne-makler.net/immobilie/testom1/"},
                cookies=_auth_cookies(),
            )

        self.assertEqual(r_kip.status_code, 200, r_kip.text)
        self.assertEqual(r_om.status_code, 200, r_om.text)

        kip_id = r_kip.json()["property_id"]
        om_id = r_om.json()["property_id"]

        conn = db_mod.get_connection()
        try:
            row_kip = dict(conn.execute("SELECT * FROM properties WHERE id = ?", (kip_id,)).fetchone())
            row_om = dict(conn.execute("SELECT * FROM properties WHERE id = ?", (om_id,)).fetchone())
        finally:
            conn.close()

        self.assertEqual(row_kip["source_portal"], "KIP")
        self.assertEqual(row_kip["commission_percent"], 0.0)
        self.assertEqual(row_kip["current_rent"], 620.0)
        self.assertEqual(row_kip["is_rented"], 1)
        self.assertEqual(row_kip["year_built"], 1965)

        self.assertEqual(row_om["source_portal"], "ohne-makler.net")
        self.assertEqual(row_om["commission_percent"], 0.0)
        self.assertEqual(row_om["current_rent"], 1090.0)
        self.assertEqual(row_om["is_rented"], 1)
        self.assertEqual(row_om["lat"], 51.41627)
        self.assertEqual(row_om["lng"], 7.07637)

        # Verify UI markup & JS contain KIP / ohne-makler.net badges and zero 40+ Portale claims
        assembled = assemble_index_html()
        with open("static/index.html", encoding="utf-8") as fh:
            static_index = fh.read()
        with open("static/js/app.js", encoding="utf-8") as fh:
            app_js = fh.read()

        self.assertIn("ohne-makler.net", app_js)
        self.assertIn("kip", app_js.lower())
        for label, html in [("assembled", assembled), ("static_index", static_index)]:
            self.assertIn("ohne-makler.net", html, f"missing ohne-makler.net in {label}")
            self.assertIn("KIP", html, f"missing KIP in {label}")
            self.assertNotIn("40+ Portale", html, f"unexpected 40+ Portale in {label}")

    def test_07_force_refresh_bypasses_vision_gating_and_lightbox_uses_gallery(self):
        import json
        from app.image_analyst import analyze_property_images

        conn = db_mod.get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO properties (title, address, postal_code, city, state, property_type, living_space, purchase_price, commission_percent, source_portal, portal_url, description, gallery_images, is_online, availability_status) "
                "VALUES ('OM Nachtspeicher Test', 'Str 9, 45277 Essen', '45277', 'Essen', 'Nordrhein-Westfalen', 'Eigentumswohnung', 107.0, 289000.0, 0.0, 'ohne-makler.net', 'https://www.ohne-makler.net/immobilie/gate99/', ?, ?, 1, 'online')",
                (
                    "Gepflegte 4-Zimmer-Wohnung in ruhiger Lage mit Nachtspeicherheizung und großem Balkon. " * 2,
                    json.dumps(["https://media.ohne-makler.net/1.jpg", "https://media.ohne-makler.net/2.jpg"]),
                ),
            )
            pid = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

        red_report = {
            "timestamp": "2026-12-12 15:00:00",
            "engine_version": "llm-v2",
            "used_llm": True,
            "score": 6.1,
            "status": "RED",
            "status_label": "🔴 Hohes Risiko / Finger weg",
            "risks": [{"severity": "CRITICAL", "title": "Nachtspeicherheizung (Veraltete Stromheizung)", "description": "Nachtspeicheröfen."}],
            "capex": {"items": [], "total_capex": 0.0},
            "insights": {"corrected_city": "Essen", "corrected_address": "Str 9, 45277 Essen", "commission_free": True, "is_private": True},
            "metrics": {"state": "Nordrhein-Westfalen", "gross_yield": 4.5, "monthly_cashflow": -178.0, "market_value": 230000.0, "market_value_per_sqm": 2150.0, "market_deviation_percent": 25.0},
        }
        fake_vis = {
            "ai_provider": "Test-Vision",
            "photos_analyzed_count": 2,
            "has_interior_photos": True,
            "blueprints_count": 0,
            "analyzed_photos": [
                {"index": 1, "url": "https://media.ohne-makler.net/1.jpg", "tag": "🛋️ Wohnbereich", "description": "Hell"},
                {"index": 2, "url": "https://media.ohne-makler.net/2.jpg", "tag": "🛁 Badezimmer & Sanitär", "description": "Modern"},
            ],
            "visual_capex_items": [],
            "total_visual_capex": 0.0,
            "vision_mode": "ALL_PHOTOS",
            "vision_skipped": False,
        }

        with patch("app.routers.properties.generate_ai_due_diligence_report", return_value=dict(red_report)) as m_txt, \
             patch("app.image_analyst.analyze_property_images", return_value=dict(fake_vis)) as m_vis, \
             patch("app.routers.properties.reconcile_capex_with_images", side_effect=lambda r, p, im: r), \
             patch("app.routers.properties.check_portal_url_live", return_value={"is_online": True, "availability_status": "online", "status_message": "OK", "last_checked_at": "2026-12-12 15:00:00", "description": ""}):
            # 1. Initial audit (force_refresh=false) gates out Vision due to CRITICAL Nachtspeicherheizung
            r1 = self.client.post(f"/api/properties/{pid}/ai-audit?force_refresh=false", cookies=_auth_cookies())
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(m_vis.call_count, 0)
            self.assertEqual(m_txt.call_count, 1)
            self.assertTrue(r1.json()["ai_audit"].get("vision_gated_skip"))

            # 2. Re-opening modal (force_refresh=false) must hit cache instead of looping text LLM
            r2 = self.client.post(f"/api/properties/{pid}/ai-audit?force_refresh=false", cookies=_auth_cookies())
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(m_txt.call_count, 1)
            self.assertEqual(m_vis.call_count, 0)

            # 3. Clicking 'Ganzheitliche Exposé-Prüfung' (force_refresh=true) bypasses gating and runs Vision
            r3 = self.client.post(f"/api/properties/{pid}/ai-audit?force_refresh=true", cookies=_auth_cookies())
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(m_vis.call_count, 1)
            self.assertTrue(m_vis.call_args.kwargs.get("force_vision"))
            self.assertFalse(r3.json()["ai_audit"].get("vision_gated_skip"))
            self.assertEqual(len((r3.json().get("image_analysis") or {}).get("analyzed_photos", [])), 2)

        # Direct analyze_property_images with force_vision=True bypasses unprofitable metrics gate
        with patch("app.image_analyst.requests.get", return_value=_mock_resp(404)):
            forced_res = analyze_property_images(
                {"id": pid, "is_online": 1, "gallery_images": ["https://media.ohne-makler.net/1.jpg"]},
                full_description="Ausführliche Wohnungsbeschreibung mit über fünfzig Zeichen für den Test.",
                metrics={"gross_yield": 1.5, "monthly_cashflow": -500.0},
                force_vision=True,
            )
        self.assertFalse(forced_res.get("vision_skipped"))
        self.assertEqual(forced_res.get("photos_analyzed_count"), 1)

        # UI openMainPhotoLightbox uses gallery_images when image_analysis is not yet present
        with open("static/js/modules/modals.js", encoding="utf-8") as fh:
            modals_js = fh.read()
        self.assertIn("prop.gallery_images", modals_js)


if __name__ == "__main__":
    unittest.main()
