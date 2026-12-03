"""
Business-day clocks for the dashboard.

A "day" is a local calendar day: Dubai time for the GCC (UAE + KSA) and US
Eastern for the USA. "Today" follows the same clocks — never the server's
(UTC) date, which runs 4 hours behind Dubai.

Lives in its own module (like chart_theme) so pages can import it even if a
stale, cached utils module is still loaded on Streamlit Cloud.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pandas as pd

MARKET_TZ = {"UAE": "Asia/Dubai", "KSA": "Asia/Dubai", "USA": "America/New_York"}
BUSINESS_TZ = "Asia/Dubai"


def business_today(market: str | None = None) -> pd.Timestamp:
    """Today's date (naive midnight) on the market's clock; Dubai by default."""
    tz = ZoneInfo(MARKET_TZ.get(market, BUSINESS_TZ))
    return pd.Timestamp.now(tz=tz).normalize().tz_localize(None)
