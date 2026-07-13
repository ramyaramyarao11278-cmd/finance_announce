"""
Daily quotes + share counts collector (AKShare stock_value_em / Eastmoney).

Facts stored: close, pct_change, total/float shares (+ source-published
valuations kept as src_* for cross-checking the derive engine).
成交金额 backfill via stock_zh_a_hist is TODO — endpoint currently
unreachable from this network (RemoteDisconnected).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence

import pandas as pd
from sqlalchemy import select

from collectors.base import CollectorRunStats
from storage.models import CollectionLog, DailyQuote
from storage.repositories import get_or_create_company, utcnow

logger = logging.getLogger(__name__)

COLMAP = {
    "数据日期": "trade_date",
    "当日收盘价": "close",
    "当日涨跌幅": "pct_change",
    "总市值": "src_total_mv",
    "流通市值": "src_float_mv",
    "总股本": "total_shares",
    "流通股本": "float_shares",
    "PE(TTM)": "src_pe_ttm",
    "PE(静)": "src_pe_static",
    "市净率": "src_pb",
    "市销率": "src_ps_ttm",
}


def _dec(v: Any) -> Optional[Decimal]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return None


class QuotesCollector:
    source_name = "akshare"

    def __init__(self, db_session) -> None:
        self.db = db_session

    def fetch_value_em(self, code: str) -> pd.DataFrame:
        import akshare as ak

        df = ak.stock_value_em(symbol=code)
        df = df.rename(columns=COLMAP)
        df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
        return df

    def sync_company(self, *, code: str, name: Optional[str], exchange: Optional[str]) -> dict:
        company, _ = get_or_create_company(
            self.db,
            market="CN",
            code=code,
            name=name or code,
            exchange=exchange,
            source=self.source_name,
        )
        df = self.fetch_value_em(code)
        existing_dates = set(
            self.db.scalars(
                select(DailyQuote.trade_date).where(DailyQuote.company_id == company.id)
            )
        )
        stats = {"fetched": len(df), "new": 0, "skipped": 0, "updated": 0}
        now = utcnow()
        latest_existing = max(existing_dates) if existing_dates else None
        for _, r in df.iterrows():
            d = r["trade_date"]
            if d in existing_dates:
                # refresh only the most recent stored day (source may restate it)
                if d == latest_existing:
                    row = self.db.scalar(
                        select(DailyQuote).where(
                            DailyQuote.company_id == company.id,
                            DailyQuote.trade_date == d,
                        )
                    )
                    changed = False
                    for col in ("close", "total_shares", "float_shares", "src_pe_ttm", "src_pb"):
                        new_v = _dec(r.get(col))
                        if getattr(row, col) != new_v:
                            setattr(row, col, new_v)
                            changed = True
                    if changed:
                        row.last_synced_at = now
                        stats["updated"] += 1
                    else:
                        stats["skipped"] += 1
                else:
                    stats["skipped"] += 1
                continue
            self.db.add(
                DailyQuote(
                    company_id=company.id,
                    trade_date=d,
                    close=_dec(r.get("close")),
                    pct_change=_dec(r.get("pct_change")),
                    amount=None,  # TODO backfill via stock_zh_a_hist when reachable
                    total_shares=_dec(r.get("total_shares")),
                    float_shares=_dec(r.get("float_shares")),
                    src_total_mv=_dec(r.get("src_total_mv")),
                    src_float_mv=_dec(r.get("src_float_mv")),
                    src_pe_ttm=_dec(r.get("src_pe_ttm")),
                    src_pe_static=_dec(r.get("src_pe_static")),
                    src_pb=_dec(r.get("src_pb")),
                    src_ps_ttm=_dec(r.get("src_ps_ttm")),
                    source=self.source_name,
                    last_synced_at=now,
                )
            )
            stats["new"] += 1
        self.db.commit()
        return stats

    def run(
        self,
        companies: Sequence[Mapping[str, Any]],
        *,
        task_name: str = "quotes_daily",
    ) -> CollectorRunStats:
        started = utcnow()
        stats = CollectorRunStats()
        detail: dict[str, Any] = {"companies": []}
        for cfg in companies:
            code = str(cfg["code"])
            entry: dict[str, Any] = {"code": code}
            try:
                local = self.sync_company(
                    code=code, name=cfg.get("name"), exchange=cfg.get("exchange")
                )
                stats.fetched += local["fetched"]
                stats.new += local["new"]
                stats.updated += local["updated"]
                stats.skipped += local["skipped"]
                entry.update(local)
            except Exception as exc:  # noqa: BLE001
                self.db.rollback()
                logger.exception("quotes failed %s", code)
                stats.failed += 1
                stats.errors.append(f"{code}: {exc}")
                entry["error"] = str(exc)
            detail["companies"].append(entry)

        self.db.add(
            CollectionLog(
                task_name=task_name,
                source=self.source_name,
                started_at=started,
                finished_at=utcnow(),
                status="failed" if stats.failed and not stats.new else (
                    "partial" if stats.failed else "success"
                ),
                companies_total=len(companies),
                fetched_count=stats.fetched,
                new_count=stats.new,
                updated_count=stats.updated,
                skipped_count=stats.skipped,
                failed_count=stats.failed,
                error_summary="; ".join(stats.errors[:20]) if stats.errors else None,
                detail_json=detail,
            )
        )
        self.db.commit()
        return stats
