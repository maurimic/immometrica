"""
ImmoMetrica Centralized Timezone & Datetime Utilities.
Guarantees consistent timestamps across all platforms (Windows, Linux, Docker)
fixed to the 'Europe/Berlin' timezone (MEZ/MESZ).
"""

from datetime import datetime, date
from zoneinfo import ZoneInfo
from typing import Any, Dict, Optional

BERLIN_TZ = ZoneInfo("Europe/Berlin")


def get_berlin_now() -> datetime:
    """Returns timezone-aware datetime for Europe/Berlin."""
    return datetime.now(BERLIN_TZ)


def get_berlin_now_str(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Returns formatted string of current Berlin time."""
    return get_berlin_now().strftime(fmt)


def get_berlin_today_str() -> str:
    """Returns YYYY-MM-DD for current Berlin date."""
    return get_berlin_now().strftime("%Y-%m-%d")


def parse_iso_or_berlin(dt_str: Optional[str]) -> Optional[datetime]:
    """Parses various date/time formats into a datetime object."""
    if not dt_str:
        return None
    s = str(dt_str).strip()
    s_clean = s.replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s_clean[:19], fmt)
        except ValueError:
            continue
    return None


def compute_days_online(
    first_seen_date: Optional[str],
    fallback_days: Any = 0,
    reference_date: Optional[date] = None,
) -> int:
    """Compute non-negative days elapsed since first_seen_date in Europe/Berlin time."""
    ref_date = reference_date if reference_date is not None else get_berlin_now().date()
    parsed = parse_iso_or_berlin(first_seen_date)
    if parsed is not None:
        return max(0, (ref_date - parsed.date()).days)

    try:
        return max(0, int(fallback_days))
    except (TypeError, ValueError):
        return 0


def apply_dynamic_days_online(
    prop: Dict[str, Any],
    reference_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Refresh prop['days_online'] from first_seen_date in-place and return prop."""
    prop["days_online"] = compute_days_online(
        prop.get("first_seen_date"),
        fallback_days=prop.get("days_online", 0),
        reference_date=reference_date,
    )
    return prop
