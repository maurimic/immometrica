"""
Portal Health & Canary Monitoring Engine for ImmoMetrica.
Periodically verifies scraper and portal availability across Kleinanzeigen, ImmoScout24, and Immowelt.
Triggers immediate Telegram alerts and surfaces startpage notification banners upon portal layout changes or failures.
"""

import os
import time
import json
import logging
import requests
from datetime import datetime, timedelta
from app.datetime_utils import get_berlin_now, get_berlin_now_str
from typing import Dict, Any, List, Optional

from app.database import get_system_setting, set_system_setting
from app.telegram_notifier import send_system_telegram_alert, sanitize_error_message

logger = logging.getLogger("immometrica.portal_health")

# Standard test URL for Immowelt
IMMOWELT_TEST_URL = "https://www.immowelt.de/expose/461cd070-709d-40a9-9dc4-55fcc8111e86"

# Confirmed Immowelt credit cost on ScraperAPI (/account/urlcost)
SCRAPERAPI_IMMOWELT_COST_STANDARD = 10
SCRAPERAPI_IMMOWELT_COST_PREMIUM = 20


def _fmt_de_int(val: Optional[int]) -> str:
    if val is None:
        return "0"
    return f"{int(val):,}".replace(",", ".")


def _fmt_iso_date_de(iso_str: Optional[str]) -> Optional[str]:
    if not iso_str:
        return None
    try:
        clean = str(iso_str).strip()
        if len(clean) >= 10 and clean[4] == "-" and clean[7] == "-":
            yyyy, mm, dd = clean[:4], clean[5:7], clean[8:10]
            return f"{dd}.{mm}.{yyyy}"
    except Exception:
        pass
    return None


def check_scraper_api_quota(allow_in_testing: bool = False) -> Dict[str, Any]:
    """
    Queries ScraperAPI's 0-credit /account endpoint to check remaining credits and
    compute remaining Immowelt API calls (10 Credits standard / 20 Credits premium).
    Never logs or returns the API key.
    """
    scraper_key = (os.getenv("SCRAPER_API_KEY") or os.getenv("SCRAPING_API_KEY") or "").strip()
    service = os.getenv("SCRAPING_SERVICE", "scraperapi").strip().lower()
    gateway_enabled = os.getenv("SCRAPER_API_ENABLED", "1").strip().lower() not in ("0", "false", "no")
    direct_first = os.getenv("SCRAPER_DIRECT_FIRST", "1").strip().lower() not in ("0", "false", "no")
    premium_mode = os.getenv("SCRAPER_PREMIUM_MODE", "fallback").strip().lower()
    proxy_url = os.getenv("SCRAPER_PROXY_URL", "").strip()

    base_info: Dict[str, Any] = {
        "configured": bool(scraper_key and gateway_enabled),
        "service": service if (scraper_key and gateway_enabled) else ("custom_proxy" if proxy_url else "none"),
        "checked": False,
        "checked_at": get_berlin_now_str("%Y-%m-%d %H:%M:%S"),
        "gateway_enabled": gateway_enabled,
        "direct_first": direct_first,
        "premium_mode": premium_mode,
        "credits_left": None,
        "request_count": None,
        "request_limit": None,
        "remaining_calls_standard": None,
        "remaining_calls_premium": None,
        "remaining_calls_display": "—",
        "credits_per_call_standard": SCRAPERAPI_IMMOWELT_COST_STANDARD,
        "credits_per_call_premium": SCRAPERAPI_IMMOWELT_COST_PREMIUM,
        "quota_exhausted": False,
        "next_billing_date": None,
        "next_billing_date_de": None,
        "status": "unknown",
        "message": ""
    }

    if proxy_url and not (scraper_key and gateway_enabled):
        base_info["status"] = "custom_proxy"
        base_info["message"] = "Eigener Proxy konfiguriert (kein ScraperAPI-Limit)."
        return base_info

    if not scraper_key or not gateway_enabled:
        base_info["status"] = "not_configured"
        base_info["message"] = "Kein ScraperAPI-Gateway aktiv (nur Direktabruf mit 0 Credits)."
        return base_info

    if service != "scraperapi":
        base_info["status"] = "unsupported_service"
        base_info["message"] = f"Automatische Kontingent-Abfrage für {service} nicht verfügbar."
        return base_info

    if os.getenv("TESTING") == "1" and not allow_in_testing:
        base_info["status"] = "skipped_testing"
        base_info["message"] = "Kontingent-Abfrage im Testmodus übersprungen."
        return base_info

    try:
        resp = requests.get(
            "https://api.scraperapi.com/account",
            params={"api_key": scraper_key},
            timeout=4.0,
        )
        if resp.status_code == 200:
            data = resp.json() if hasattr(resp, "json") else {}
            req_count = int(data.get("requestCount") or 0)
            req_limit = int(data.get("requestLimit") or 0)
            raw_credits = data.get("creditsLeft")
            credits_left = (
                max(0, int(raw_credits))
                if raw_credits is not None
                else max(0, req_limit - req_count)
            )
            next_billing = data.get("nextBillingDate")
            next_billing_de = _fmt_iso_date_de(next_billing)

            calls_std = credits_left // SCRAPERAPI_IMMOWELT_COST_STANDARD
            calls_prem = credits_left // SCRAPERAPI_IMMOWELT_COST_PREMIUM
            quota_exhausted = credits_left < SCRAPERAPI_IMMOWELT_COST_STANDARD

            if quota_exhausted:
                rem_display = "0"
                q_status = "exhausted"
                reset_suffix = f", Reset: {next_billing_de}" if next_billing_de else ""
                if credits_left == 0:
                    msg = (
                        f"ScraperAPI-Kontingent erschöpft: 0 Credits / 0 Immowelt-API-Abrufe übrig "
                        f"(Verbrauch: {_fmt_de_int(req_count)} / {_fmt_de_int(req_limit)}{reset_suffix})"
                    )
                else:
                    msg = (
                        f"ScraperAPI-Restguthaben ({_fmt_de_int(credits_left)} Credits) unter 10-Credit-Minimum "
                        f"→ 0 Immowelt-API-Abrufe übrig (Verbrauch: {_fmt_de_int(req_count)} / {_fmt_de_int(req_limit)}{reset_suffix})"
                    )
            else:
                q_status = "ok" if calls_std >= 20 else "low"
                if premium_mode == "always":
                    rem_display = _fmt_de_int(calls_prem)
                    rate_hint = f"Premium {SCRAPERAPI_IMMOWELT_COST_PREMIUM} Cr./Abruf"
                elif premium_mode == "never" or calls_prem == calls_std:
                    rem_display = _fmt_de_int(calls_std)
                    rate_hint = f"Standard {SCRAPERAPI_IMMOWELT_COST_STANDARD} Cr./Abruf"
                else:
                    rem_display = f"{_fmt_de_int(calls_prem)}–{_fmt_de_int(calls_std)}"
                    rate_hint = f"{SCRAPERAPI_IMMOWELT_COST_STANDARD}–{SCRAPERAPI_IMMOWELT_COST_PREMIUM} Cr./Abruf"
                reset_suffix = f", Reset: {next_billing_de}" if next_billing_de else ""
                msg = (
                    f"Noch ca. {rem_display} Immowelt-API-Abrufe übrig "
                    f"({_fmt_de_int(credits_left)} Credits frei, Verbrauch {_fmt_de_int(req_count)} / {_fmt_de_int(req_limit)}, {rate_hint}{reset_suffix})"
                )

            base_info.update({
                "checked": True,
                "credits_left": credits_left,
                "request_count": req_count,
                "request_limit": req_limit,
                "remaining_calls_standard": calls_std,
                "remaining_calls_premium": calls_prem,
                "remaining_calls_display": rem_display,
                "quota_exhausted": quota_exhausted,
                "next_billing_date": next_billing,
                "next_billing_date_de": next_billing_de,
                "status": q_status,
                "message": msg,
            })
            return base_info

        if resp.status_code in (401, 403):
            base_info.update({
                "checked": True,
                "quota_exhausted": resp.status_code == 403,
                "status": "auth_error",
                "message": f"ScraperAPI /account abgelehnt (HTTP {resp.status_code} – API-Key prüfen oder Kontingent gesperrt)."
            })
            return base_info

        base_info.update({
            "checked": False,
            "status": "error",
            "message": f"ScraperAPI /account lieferte HTTP {resp.status_code}."
        })
        return base_info
    except Exception as exc:
        safe_err = sanitize_error_message(str(exc)).replace(scraper_key, "***")
        logger.warning(f"ScraperAPI /account check failed: {safe_err}")
        base_info.update({
            "checked": False,
            "status": "error",
            "message": f"ScraperAPI-Kontingent konnte nicht abgefragt werden ({safe_err[:120]})."
        })
        return base_info


def run_canary_checks(force_notify: bool = False) -> Dict[str, Any]:
    """
    Executes live verification tests across all portals.
    Checks whether listings, prices, living spaces, and cities are accurately extracted.
    Saves results to SQLite system_settings and dispatches Telegram alerts if degraded.
    """
    results: Dict[str, Dict[str, Any]] = {}
    now_iso = get_berlin_now_str("%Y-%m-%d %H:%M:%S")
    scraper_quota = check_scraper_api_quota()

    # 1. Kleinanzeigen Check
    t0 = time.time()
    try:
        from app.scrapers.kleinanzeigen import scrape_kleinanzeigen_deals
        valid_deals = []
        for attempt in range(2):
            try:
                ka_deals = scrape_kleinanzeigen_deals(city="Dortmund", max_results=3)
                valid_deals = [d for d in ka_deals if float(d.get("purchase_price") or 0) > 0 and float(d.get("living_space") or 0) > 0]
                if valid_deals:
                    break
            except Exception:
                pass
            if attempt == 0:
                time.sleep(1.5)

        elapsed = round(time.time() - t0, 2)
        if valid_deals:
            results["Kleinanzeigen"] = {
                "status": "healthy",
                "status_code": 200,
                "latency_s": elapsed,
                "message": f"{len(valid_deals)} Inserate erfolgreich mit Kaufpreis und Wohnfläche verifiziert.",
                "target_url": "https://www.kleinanzeigen.de/s-wohnung-kaufen/dortmund/c196l1099",
                "last_checked_at": now_iso
            }
        else:
            results["Kleinanzeigen"] = {
                "status": "degraded",
                "status_code": 200,
                "latency_s": elapsed,
                "message": "Suchlauf lieferte keine Inserate mit gültigem Preis und m² (Formatänderung vermutet).",
                "target_url": "https://www.kleinanzeigen.de/s-wohnung-kaufen/dortmund/c196l1099",
                "last_checked_at": now_iso
            }
    except Exception as e:
        results["Kleinanzeigen"] = {
            "status": "critical",
            "status_code": 500,
            "latency_s": round(time.time() - t0, 2),
            "message": f"Verbindungs- oder Parser-Fehler: {str(e)}",
            "target_url": "https://www.kleinanzeigen.de/s-wohnung-kaufen/dortmund/c196l1099",
            "last_checked_at": now_iso
        }

    # 2. ImmoScout24 Check
    t0 = time.time()
    try:
        from app.scrapers.immoscout import search_immoscout_deals
        valid_is = []
        for attempt in range(2):
            try:
                is_deals = search_immoscout_deals(city="Dortmund", max_results=3)
                valid_is = [d for d in is_deals if float(d.get("purchase_price") or 0) > 0 and float(d.get("living_space") or 0) > 0]
                if valid_is:
                    break
            except Exception:
                pass
            if attempt == 0:
                time.sleep(1.5)

        elapsed = round(time.time() - t0, 2)
        if valid_is:
            results["ImmoScout24"] = {
                "status": "healthy",
                "status_code": 200,
                "latency_s": elapsed,
                "message": f"{len(valid_is)} Inserate erfolgreich verifiziert.",
                "target_url": "https://www.immobilienscout24.de/Suche/de/nordrhein-westfalen/dortmund/wohnung-kaufen",
                "last_checked_at": now_iso
            }
        else:
            results["ImmoScout24"] = {
                "status": "degraded",
                "status_code": 200,
                "latency_s": elapsed,
                "message": "ImmoScout24 lieferte keine parsebaren Angebote (API oder Layout geändert).",
                "target_url": "https://www.immobilienscout24.de/Suche/de/nordrhein-westfalen/dortmund/wohnung-kaufen",
                "last_checked_at": now_iso
            }
    except Exception as e:
        results["ImmoScout24"] = {
            "status": "critical",
            "status_code": 500,
            "latency_s": round(time.time() - t0, 2),
            "message": f"ImmoScout-Fehler: {str(e)}",
            "target_url": "https://www.immobilienscout24.de/Suche/de/nordrhein-westfalen/dortmund/wohnung-kaufen",
            "last_checked_at": now_iso
        }

    # 3. Immowelt Check
    t0 = time.time()
    try:
        from app.scrapers.immowelt import fetch_immowelt_expose, search_immowelt_deals
        canary_use_gw = os.getenv("SCRAPER_CANARY_USE_GATEWAY", "1").strip().lower() not in ("0", "false", "no")
        iw_res = None
        for attempt in range(2):
            try:
                if canary_use_gw:
                    iw_res = fetch_immowelt_expose(IMMOWELT_TEST_URL)
                else:
                    iw_res = fetch_immowelt_expose(IMMOWELT_TEST_URL, allow_gateway=False)
                if iw_res.get("success") and float(iw_res.get("price") or 0) > 0 and float(iw_res.get("living_space") or 0) > 0:
                    break
                st_try = int(iw_res.get("status_code") or 0) if iw_res else 0
                if st_try in (403, 404, 410, 429):
                    break
            except Exception:
                pass
            if attempt == 0:
                time.sleep(1.5)

        quota_suffix = (
            f" | API-Kontingent: {scraper_quota['remaining_calls_display']} Abrufe übrig"
            if scraper_quota.get("checked")
            else ""
        )
        elapsed = round(time.time() - t0, 2)
        if iw_res and iw_res.get("success") and float(iw_res.get("price") or 0) > 0 and float(iw_res.get("living_space") or 0) > 0:
            results["Immowelt"] = {
                "status": "healthy",
                "status_code": 200,
                "latency_s": elapsed,
                "message": f"Exposé erfolgreich ausgelesen ({iw_res.get('city')}, {iw_res.get('price'):,.0f} €, {iw_res.get('living_space')} m²).{quota_suffix}",
                "target_url": IMMOWELT_TEST_URL,
                "last_checked_at": now_iso,
                "failure_cause": None,
                "quota_exhausted": False,
                "remaining_api_calls": scraper_quota.get("remaining_calls_display")
            }
        else:
            st = iw_res.get("status_code", 400) if iw_res else 400
            err = iw_res.get("error") if iw_res else "Kaufpreis oder Wohnfläche konnten nicht extrahiert werden."
            level = "degraded" if st in [403, 429] else "critical"
            gateway_quota_hit = bool(iw_res and iw_res.get("quota_exhausted"))

            # If it failed due to a bot-block (403), rate-limit (429) or dead URL (404/500), verify via single-page ETW search
            fallback_success = False
            if st in [403, 404, 429, 500, 502, 503] and os.getenv("TESTING") != "1" and not gateway_quota_hit:
                try:
                    fallback_deals = search_immowelt_deals(
                        city="Dortmund",
                        max_results=3,
                        property_type="Eigentumswohnung",
                        max_pages=1,
                    )
                    valid_fallback = [d for d in fallback_deals if float(d.get("purchase_price") or 0) > 0 and float(d.get("living_space") or 0) > 0]
                    if valid_fallback:
                        fallback_success = True
                        results["Immowelt"] = {
                            "status": "healthy",
                            "status_code": 200,
                            "latency_s": round(time.time() - t0, 2),
                            "message": f"Suchlauf verifiziert ({len(valid_fallback)} Angebote intakt; Test-Exposé URL temporär nicht erreichbar).{quota_suffix}",
                            "target_url": IMMOWELT_TEST_URL,
                            "last_checked_at": now_iso,
                            "failure_cause": None,
                            "quota_exhausted": False,
                            "remaining_api_calls": scraper_quota.get("remaining_calls_display")
                        }
                except Exception:
                    pass

            if not fallback_success:
                account_quota_exhausted = bool(scraper_quota.get("checked") and scraper_quota.get("quota_exhausted"))
                is_quota_failure = gateway_quota_hit or (
                    account_quota_exhausted and st in (401, 402, 403, 429, 500, 502, 503)
                )
                if is_quota_failure:
                    failure_cause = "quota_exhausted"
                    if scraper_quota.get("checked"):
                        reset_hint = (
                            f", Reset am {scraper_quota['next_billing_date_de']}"
                            if scraper_quota.get("next_billing_date_de")
                            else ""
                        )
                        err = (
                            f"Immowelt nicht erreichbar (HTTP {st} Bot-Schutz/Gateway): Ursache ist das aufgebrauchte ScraperAPI-Kontingent "
                            f"(0 Immowelt-API-Abrufe / {_fmt_de_int(scraper_quota.get('credits_left'))} Credits übrig, "
                            f"Verbrauch {_fmt_de_int(scraper_quota.get('request_count'))}/{_fmt_de_int(scraper_quota.get('request_limit'))}{reset_hint}) "
                            f"— kein Portal-Layout-Fehler."
                        )
                    else:
                        err = (
                            f"Immowelt nicht erreichbar (HTTP {st}): Ursache ist das erschöpfte ScraperAPI-Kontingent "
                            f"(0 Credits / API-Limit erreicht) — kein Portal-Layout-Fehler."
                        )
                elif st in (403, 429):
                    failure_cause = "bot_protection"
                    if scraper_quota.get("checked"):
                        err = (
                            f"{err} (ScraperAPI-Kontingent nicht schuld: noch {scraper_quota['remaining_calls_display']} "
                            f"Abrufe / {_fmt_de_int(scraper_quota.get('credits_left'))} Credits übrig)"
                        )
                else:
                    failure_cause = "portal_or_layout_error"
                    if scraper_quota.get("checked"):
                        err = (
                            f"{err} (ScraperAPI-Kontingent OK: noch {scraper_quota['remaining_calls_display']} "
                            f"Abrufe / {_fmt_de_int(scraper_quota.get('credits_left'))} Credits übrig → Portal-/Layout-Ursache)"
                        )

                results["Immowelt"] = {
                    "status": level,
                    "status_code": st,
                    "latency_s": elapsed,
                    "message": err,
                    "target_url": IMMOWELT_TEST_URL,
                    "last_checked_at": now_iso,
                    "failure_cause": failure_cause,
                    "quota_exhausted": is_quota_failure,
                    "remaining_api_calls": scraper_quota.get("remaining_calls_display")
                }
    except Exception as e:
        results["Immowelt"] = {
            "status": "critical",
            "status_code": 500,
            "latency_s": round(time.time() - t0, 2),
            "message": f"Immowelt-Fehler: {str(e)}",
            "target_url": IMMOWELT_TEST_URL,
            "last_checked_at": now_iso
        }

    # Determine overall status
    overall = "healthy"
    failing_portals = []
    for portal, res in results.items():
        if res["status"] == "critical":
            overall = "critical"
            failing_portals.append(f"{portal} ({res['message']})")
        elif res["status"] == "degraded" and overall != "critical":
            overall = "degraded"
            failing_portals.append(f"{portal} ({res['message']})")

    # Update system settings in DB
    set_system_setting("portal_health_status", json.dumps(results))
    set_system_setting("portal_health_overall", overall)
    set_system_setting("portal_health_last_check", now_iso)
    if scraper_quota.get("checked") or scraper_quota.get("status") != "skipped_testing":
        set_system_setting("portal_health_quota", json.dumps(scraper_quota))

    if overall != "healthy":
        immowelt_quota_exhausted = bool(results.get("Immowelt", {}).get("quota_exhausted"))
        if immowelt_quota_exhausted:
            alert_title = "⚠️ ScraperAPI-Kontingent erschöpft (Immowelt nicht erreichbar)"
            tg_title = "ScraperAPI-Kontingent aufgebraucht (Immowelt blockiert)"
            alert_msg = f"Immowelt nicht erreichbar wegen erschöpftem ScraperAPI-Kontingent: {'; '.join(failing_portals)}"
        else:
            alert_title = "⚠️ Portal-Warnung: Scraper eingeschränkt"
            tg_title = "Scraper-Anomalie / Portal-Format geändert"
            alert_msg = f"Einschränkung bei Immobilienportal(en) erkannt: {'; '.join(failing_portals)}"

        set_system_setting("portal_alert_active", "1")
        set_system_setting("portal_alert_message", alert_msg)
        set_system_setting("portal_alert_level", overall)
        set_system_setting("portal_alert_title", alert_title)

        # Track consecutive failures to suppress transient single-check false-alarms
        cur_fails = 0
        try:
            cur_fails = int(get_system_setting("canary_consecutive_failures", "0"))
        except Exception:
            cur_fails = 0
        cur_fails += 1
        set_system_setting("canary_consecutive_failures", str(cur_fails))

        # Check Telegram rate limit: Only alert if confirmed across consecutive checks (>= 2) or forced
        last_tg = get_system_setting("telegram_last_canary_alert")
        should_send_tg = force_notify or (cur_fails >= 2)
        if should_send_tg and not force_notify and last_tg:
            try:
                last_dt = datetime.strptime(last_tg, "%Y-%m-%d %H:%M:%S")
                if (get_berlin_now().replace(tzinfo=None) - last_dt).total_seconds() < 21600: # Max once every 6 hours
                    should_send_tg = False
            except Exception:
                pass

        failing_names = [p for p, r in results.items() if r.get("status") != "healthy"]
        failing_urls = [r.get("target_url") for p, r in results.items() if r.get("status") != "healthy" and r.get("target_url")]
        target_url_str = ", ".join(failing_urls) if failing_urls else None
        error_details_tg = scraper_quota.get("message") if scraper_quota.get("checked") else None

        if should_send_tg:
            tg_res = send_system_telegram_alert(
                title=tg_title,
                message=alert_msg,
                portal=", ".join(failing_names) if failing_names else "Unbekannt",
                error_details=error_details_tg,
                target_url=target_url_str,
                portal_statuses=results,
                level=overall
            )
            if isinstance(tg_res, dict) and tg_res.get("success"):
                set_system_setting("telegram_last_canary_alert", now_iso)
    else:
        # Reset consecutive failure counter and alert state on success
        set_system_setting("canary_consecutive_failures", "0")
        prev_active = get_system_setting("portal_alert_active")
        if prev_active == "1":
            set_system_setting("portal_alert_active", "0")
            set_system_setting("portal_alert_message", "")

    return {
        "overall": overall,
        "last_checked_at": now_iso,
        "portals": results,
        "scraper_quota": scraper_quota,
        "alert_active": overall != "healthy",
        "alert_title": get_system_setting("portal_alert_title", ""),
        "alert_message": get_system_setting("portal_alert_message", ""),
        "alert_level": overall
    }


def get_portal_health_status() -> Dict[str, Any]:
    """
    Returns the current cached health status and alert information for UI consumption.
    """
    raw_status = get_system_setting("portal_health_status")
    portals = {}
    if raw_status:
        try:
            portals = json.loads(raw_status)
        except Exception:
            portals = {}

    raw_quota = get_system_setting("portal_health_quota")
    scraper_quota = None
    if raw_quota:
        try:
            scraper_quota = json.loads(raw_quota)
        except Exception:
            scraper_quota = None

    overall = get_system_setting("portal_health_overall", "healthy")
    last_check = get_system_setting("portal_health_last_check")
    alert_active = get_system_setting("portal_alert_active", "0") in ("1", "true", "True")
    alert_msg = get_system_setting("portal_alert_message", "")
    alert_level = get_system_setting("portal_alert_level", "warning")
    alert_title = get_system_setting("portal_alert_title", "⚠️ Portal-Warnung")

    # If never checked, return empty/unknown state
    if not portals:
        return {
            "overall": "unknown",
            "last_checked_at": None,
            "portals": {
                "Kleinanzeigen": {"status": "unknown", "message": "Noch nicht geprüft"},
                "ImmoScout24": {"status": "unknown", "message": "Noch nicht geprüft"},
                "Immowelt": {"status": "unknown", "message": "Noch nicht geprüft"}
            },
            "scraper_quota": scraper_quota,
            "alert": {
                "active": False,
                "title": "",
                "message": "",
                "level": "info"
            }
        }

    return {
        "overall": overall,
        "last_checked_at": last_check,
        "portals": portals,
        "scraper_quota": scraper_quota,
        "alert": {
            "active": alert_active,
            "title": alert_title,
            "message": alert_msg,
            "level": alert_level
        }
    }


def record_portal_incident(portal: str, reason: str, details: str = "", target_url: str = ""):
    """
    Records an incident when a portal parser fails due to missing mandatory fields or schema changes.
    Surfaces the notification banner on the startpage and notifies Telegram (max 1x/hour per portal).
    """
    now_iso = get_berlin_now_str("%Y-%m-%d %H:%M:%S")
    logger.warning(f"Recording portal incident for {portal}: {reason} ({details})")

    set_system_setting("portal_alert_active", "1")
    set_system_setting("portal_alert_title", f"⚠️ Warnung: {portal} Scraper-Format geändert")
    set_system_setting("portal_alert_message", f"Beim Abruf von {portal} konnten Pflichtdaten nicht extrahiert werden: {reason}")
    set_system_setting("portal_alert_level", "critical" if "Schema" in reason else "warning")
    set_system_setting("portal_alert_updated_at", now_iso)

    raw_status = get_system_setting("portal_health_status")
    portals = {}
    if raw_status:
        try:
            portals = json.loads(raw_status)
        except Exception:
            portals = {}
    portals[portal] = {
        "status": "degraded",
        "status_code": 422,
        "message": reason,
        "details": details,
        "target_url": target_url,
        "last_checked_at": now_iso
    }
    set_system_setting("portal_health_status", json.dumps(portals))
    set_system_setting("portal_health_overall", "degraded")

    last_tg = get_system_setting(f"telegram_last_alert_{portal.lower()}")
    should_send = True
    if last_tg:
        try:
            last_dt = datetime.strptime(last_tg, "%Y-%m-%d %H:%M:%S")
            if (get_berlin_now().replace(tzinfo=None) - last_dt).total_seconds() < 3600:
                should_send = False
        except Exception:
            pass

    if should_send:
        tg_res = send_system_telegram_alert(
            title=f"Format-Änderung / Scraper-Fehler bei {portal}",
            message=reason,
            portal=portal,
            target_url=target_url or None,
            error_details=details,
            level="warning"
        )
        if isinstance(tg_res, dict) and tg_res.get("success"):
            set_system_setting(f"telegram_last_alert_{portal.lower()}", now_iso)


def dismiss_portal_alert() -> bool:
    """Dismisses the active alert banner on the frontend."""
    set_system_setting("portal_alert_active", "0")
    return True
