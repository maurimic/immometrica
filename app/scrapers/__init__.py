"""
Scrapers package for ImmoMetrica.
Provides multi-portal scrapers for Kleinanzeigen, ImmoScout24, Immowelt, ZVG-Portal,
KIP (Kommunales Immobilienportal), ohne-makler.net, and cross-portal deal fusion engine.
"""

from app.scrapers.kleinanzeigen import scrape_kleinanzeigen_deals
from app.scrapers.immoscout import search_immoscout_deals, fetch_immoscout_expose
from app.scrapers.immowelt import search_immowelt_deals, fetch_immowelt_expose
from app.scrapers.zvg import search_zvg_deals, fetch_zvg_expose
from app.scrapers.kip import search_kip_deals, fetch_kip_expose
from app.scrapers.ohne_makler import search_ohne_makler_deals, fetch_ohne_makler_expose
from app.scrapers.deal_fusion import fuse_deals

__all__ = [
    "scrape_kleinanzeigen_deals",
    "search_immoscout_deals",
    "fetch_immoscout_expose",
    "search_immowelt_deals",
    "fetch_immowelt_expose",
    "search_zvg_deals",
    "fetch_zvg_expose",
    "search_kip_deals",
    "fetch_kip_expose",
    "search_ohne_makler_deals",
    "fetch_ohne_makler_expose",
    "fuse_deals"
]
