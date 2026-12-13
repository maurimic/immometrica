"""
Tests for dynamic days_online calculation from first_seen_date, DB backfill,
API sorting/responses, and zero-initialized scraped/imported listings.
"""

import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

# Isolate database BEFORE importing app modules
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["DATABASE_PATH"] = _tmp_db.name
os.environ["TESTING"] = "1"
os.environ["APP_USERNAME"] = "admin"
os.environ["APP_PASSWORD"] = "test-secure-pass-123"
os.environ["SESSION_SECRET"] = "test-secret-key-32-chars-minimum!!"

from fastapi.testclient import TestClient

from app.auth import get_auth_config, hash_session_token
from app.database import get_connection, init_db, sync_properties_days_online
from app.datetime_utils import compute_days_online, get_berlin_now, get_berlin_today_str
from app.main import app
from app.scraper import import_scraped_deals_returning_ids

init_db()


class TestDynamicDaysOnline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.authed = TestClient(app)
        cfg = get_auth_config()
        token = hash_session_token(cfg["username"], cfg["password"], cfg["secret"])
        cls.authed.cookies.set("immo_session", token)

    def _insert_property(self, title: str, first_seen_date: str, days_online: int, portal_url: str, stage: str = "neu") -> int:
        conn = get_connection()
        try:
            c = conn.cursor()
            c.execute(
                """
                INSERT INTO properties (
                    title, address, postal_code, city, state, country,
                    property_type, building_type, rooms, living_space,
                    purchase_price, current_rent, expected_rent, gross_yield,
                    source_portal, portal_url, is_online, days_online, first_seen_date, pipeline_stage
                ) VALUES (?, 'Teststr. 1', '45127', 'Essen', 'Nordrhein-Westfalen', 'DE',
                          'Eigentumswohnung', 'Etagenwohnung', 2.0, 55.0,
                          120000.0, 500.0, 550.0, 5.0,
                          'Kleinanzeigen', ?, 1, ?, ?, ?)
                """,
                (title, portal_url, days_online, first_seen_date, stage),
            )
            conn.commit()
            return c.lastrowid
        finally:
            conn.close()

    def test_01_compute_days_online_unit(self):
        ref = date(2026, 12, 13)
        self.assertEqual(compute_days_online("2026-12-13", fallback_days=1, reference_date=ref), 0)
        self.assertEqual(compute_days_online("2026-12-12", fallback_days=1, reference_date=ref), 1)
        self.assertEqual(compute_days_online("2026-12-03", fallback_days=1, reference_date=ref), 10)
        self.assertEqual(compute_days_online("2026-12-03T14:22:00", fallback_days=1, reference_date=ref), 10)
        self.assertEqual(compute_days_online("03.12.2026", fallback_days=1, reference_date=ref), 10)
        self.assertEqual(compute_days_online("2026-12-20", fallback_days=1, reference_date=ref), 0)
        self.assertEqual(compute_days_online(None, fallback_days=4, reference_date=ref), 4)
        self.assertEqual(compute_days_online("", fallback_days=None, reference_date=ref), 0)

    def test_02_sync_backfills_stale_rows_and_default_is_zero(self):
        today = get_berlin_now().date()
        d0 = today.isoformat()
        d1 = (today - timedelta(days=1)).isoformat()
        d7 = (today - timedelta(days=7)).isoformat()

        pid_today = self._insert_property("Heute-Deal", d0, 1, "https://example.com/days-0")
        pid_yest = self._insert_property("Gestern-Deal", d1, 1, "https://example.com/days-1")
        pid_week = self._insert_property("Woche-Deal", d7, 1, "https://example.com/days-7")

        conn = get_connection()
        try:
            updated = sync_properties_days_online(conn)
            conn.commit()
            self.assertGreaterEqual(updated, 2)
            rows = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT id, days_online FROM properties WHERE id IN (?, ?, ?)",
                    (pid_today, pid_yest, pid_week),
                ).fetchall()
            }
            self.assertEqual(rows[pid_today], 0)
            self.assertEqual(rows[pid_yest], 1)
            self.assertEqual(rows[pid_week], 7)

            # Column schema default must be 0
            c_info = conn.execute("PRAGMA table_info(properties)").fetchall()
            days_col = next(col for col in c_info if col[1] == "days_online")
            self.assertEqual(str(days_col[4]), "0")
        finally:
            conn.close()

    def test_03_api_reads_and_sorts_dynamically_even_if_db_value_is_stale(self):
        today = get_berlin_now().date()
        d0 = today.isoformat()
        d12 = (today - timedelta(days=12)).isoformat()

        # Deliberately store stale days_online = 1 in SQLite to prove API computes dynamically
        pid_new = self._insert_property("API Heute", d0, 1, "https://example.com/api-days-0", stage="neu")
        pid_old = self._insert_property("API Alt", d12, 1, "https://example.com/api-days-12", stage="merkliste")

        # 1. GET /api/properties/{id}
        res_new = self.authed.get(f"/api/properties/{pid_new}")
        self.assertEqual(res_new.status_code, 200)
        self.assertEqual(res_new.json()["days_online"], 0)

        res_old = self.authed.get(f"/api/properties/{pid_old}")
        self.assertEqual(res_old.status_code, 200)
        self.assertEqual(res_old.json()["days_online"], 12)

        # 2. GET /api/properties with sort_by=days_online desc / asc
        res_desc = self.authed.get("/api/properties?sort_by=days_online&sort_order=desc")
        self.assertEqual(res_desc.status_code, 200)
        ids_desc = [p["id"] for p in res_desc.json()["properties"]]
        days_map_desc = {p["id"]: p["days_online"] for p in res_desc.json()["properties"]}
        self.assertEqual(days_map_desc[pid_new], 0)
        self.assertEqual(days_map_desc[pid_old], 12)
        self.assertLess(ids_desc.index(pid_old), ids_desc.index(pid_new))

        res_asc = self.authed.get("/api/properties?sort_by=days_online&sort_order=asc")
        self.assertEqual(res_asc.status_code, 200)
        ids_asc = [p["id"] for p in res_asc.json()["properties"]]
        self.assertLess(ids_asc.index(pid_new), ids_asc.index(pid_old))

        # 3. GET /api/pipeline/board
        board_res = self.authed.get("/api/pipeline/board")
        self.assertEqual(board_res.status_code, 200)
        board_props = {p["id"]: p for lane in board_res.json() for p in lane["properties"]}
        self.assertEqual(board_props[pid_new]["days_online"], 0)
        self.assertEqual(board_props[pid_old]["days_online"], 12)

        # 4. MCP get_deal_details & search_deals
        mcp_detail = self.authed.post("/mcp/call", json={"name": "get_deal_details", "arguments": {"property_id": pid_old}})
        self.assertEqual(mcp_detail.status_code, 200)
        self.assertEqual(mcp_detail.json()["result"]["days_online"], 12)

        mcp_search = self.authed.post("/mcp/call", json={"name": "search_deals", "arguments": {"city": "Essen"}})
        self.assertEqual(mcp_search.status_code, 200)
        mcp_map = {r["id"]: r["days_online"] for r in mcp_search.json()["result"]}
        self.assertEqual(mcp_map[pid_new], 0)
        self.assertEqual(mcp_map[pid_old], 12)

    def test_04_scraper_import_and_scraper_modules_start_at_zero(self):
        today_str = get_berlin_today_str()
        inserted = import_scraped_deals_returning_ids([
            {
                "title": "Frisch gescrapt heute",
                "address": "Musterweg 2",
                "postal_code": "45127",
                "city": "Essen",
                "state": "Nordrhein-Westfalen",
                "living_space": 60.0,
                "purchase_price": 140000.0,
                "portal_url": "https://example.com/fresh-scraped-today",
                "first_seen_date": today_str,
            }
        ])
        self.assertEqual(len(inserted), 1)
        res = self.authed.get(f"/api/properties/{inserted[0]}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["days_online"], 0)

        for scraper_file in Path("app/scrapers").glob("*.py"):
            txt = scraper_file.read_text(encoding="utf-8")
            self.assertNotIn('"days_online": 1', txt, f"Hardcoded days_online=1 remained in {scraper_file}")


if __name__ == "__main__":
    unittest.main()
