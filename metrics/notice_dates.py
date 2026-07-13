"""
Fetch real report announcement dates (NOTICE_DATE) per report period from
Eastmoney via AKShare, with a local JSON cache.

Used by the derive engine so TTM switches on the actual disclosure day
(matching Eastmoney's published PE/PB series) instead of regulatory deadlines.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / "data" / "cache"


def _symbol(code: str, exchange: Optional[str]) -> str:
    ex = (exchange or "").upper()
    if ex in {"SSE", "SH"}:
        return f"SH{code}"
    if ex in {"SZSE", "SZ"}:
        return f"SZ{code}"
    return ("SH" if code.startswith(("5", "6", "9")) else "SZ") + code


def get_notice_dates(code: str, exchange: Optional[str] = None, *, refresh: bool = False) -> dict[str, str]:
    """
    Return {report_period(YYYY-MM-DD): notice_date(YYYY-MM-DD)}.

    Cached at data/cache/notice_dates_{code}.json; falls back to empty dict on failure.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache = CACHE_DIR / f"notice_dates_{code}.json"
    if cache.exists() and not refresh:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except Exception:
            pass
    try:
        import akshare as ak
        import pandas as pd

        df = ak.stock_profit_sheet_by_report_em(symbol=_symbol(code, exchange))
        out: dict[str, str] = {}
        for _, r in df.iterrows():
            period = str(pd.to_datetime(r["REPORT_DATE"]).date())
            notice = r.get("NOTICE_DATE")
            if notice is None or (isinstance(notice, float) and pd.isna(notice)):
                continue
            out[period] = str(pd.to_datetime(notice).date())
        cache.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("notice dates fetch failed %s: %s", code, exc)
        return {}
