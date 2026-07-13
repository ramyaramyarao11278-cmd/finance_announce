"""
Valuation derive engine (Phase 2A).

Formulas (verified vs Eastmoney + Datayes band on 2026-07-10/13):
  market_cap        = close × total_shares
  float_market_cap  = close × float_shares
  pe_ttm            = market_cap / TTM(归母净利润)
  pb                = market_cap / 最新归母净资产
  ps_ttm            = market_cap / TTM(营业总收入)
  dividend_yield    = TTM(每股现金分红) / close
                      每股现金分红 = 东财「现金分红比例」/ 10（10 派 X → X/10）
                      TTM 窗口 = 除权除息日落在 (asof-365d, asof] 的已实施分红

Availability conventions (empirically matched to Eastmoney published series):
  - PE/PS: fundamentals switch on the real announcement date (NOTICE_DATE via
    metrics.notice_dates cache; fallback CSRC deadlines Q1→04-30, H1→08-31,
    Q3→10-31, FY→next 04-30).
  - PB: Eastmoney applies the newest report retroactively from the report
    period END date (期末回溯) — verified 100% match on 601899/002668.

PB denominator = 归母净资产 − 其他权益工具 (OTHER_EQUITY_TOOL, e.g. 永续债) —
verified: Zijin 2026-07-10 gap of 31.4亿 exactly equals OTHER_EQUITY_TOOL;
with this + 期末回溯, PB matches EM 100% of days on both smoke tickers.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from storage.models import (
    Company,
    DailyQuote,
    DerivedMetric,
    DividendEvent,
    FinancialStatementItem,
)
from storage.repositories import utcnow

logger = logging.getLogger(__name__)

METRICS = (
    "market_cap",
    "float_market_cap",
    "pe_ttm",
    "pb",
    "ps_ttm",
    "dividend_yield",
)


def _deadline_date(period: str) -> str:
    """Regulatory latest-disclosure date for a report period (fallback)."""
    y, m, _d = period.split("-")
    y = int(y)
    if m == "03":
        return f"{y}-04-30"
    if m == "06":
        return f"{y}-08-31"
    if m == "09":
        return f"{y}-10-31"
    return f"{y + 1}-04-30"  # annual


class FundamentalSeries:
    """Cumulative series with availability dates, supporting as-of TTM."""

    def __init__(
        self,
        session: Session,
        company_id: int,
        item_code: str,
        notice_dates: Optional[dict[str, str]] = None,
    ) -> None:
        rows = session.execute(
            select(FinancialStatementItem).where(
                FinancialStatementItem.company_id == company_id,
                FinancialStatementItem.item_code == item_code,
            )
        ).scalars()
        by_period: dict[str, Decimal] = {}
        for r in rows:
            if r.value is None:
                continue
            # prefer annual row if duplicate period
            if r.report_period not in by_period or r.report_type == "annual":
                by_period[r.report_period] = Decimal(r.value)
        nd = notice_dates or {}
        self.entries = sorted(
            ((nd.get(p) or _deadline_date(p), p, v) for p, v in by_period.items()),
            key=lambda t: (t[0], t[1]),
        )
        self.by_period = by_period

    def latest_period_asof(self, trade_date: str) -> Optional[str]:
        """Latest period whose announcement date <= trade date."""
        best = None
        for avail, period, _v in self.entries:
            if avail <= trade_date:
                if best is None or period > best:
                    best = period
        return best

    def latest_period_by_end(self, trade_date: str) -> Optional[str]:
        """Latest period whose period END <= trade date (期末回溯, EM PB style)."""
        cands = [p for p in self.by_period if p <= trade_date]
        return max(cands) if cands else None

    def value(self, period: str) -> Optional[Decimal]:
        return self.by_period.get(period)

    def ttm_asof(self, trade_date: str) -> tuple[Optional[Decimal], Optional[str]]:
        latest = self.latest_period_asof(trade_date)
        if latest is None:
            return None, None
        if latest.endswith("12-31"):
            return self.by_period[latest], f"annual {latest}"
        y, m, d = latest.split("-")
        y = int(y)
        prior_annual = f"{y - 1}-12-31"
        prior_same = f"{y - 1}-{m}-{d}"
        if prior_annual in self.by_period and prior_same in self.by_period:
            ttm = self.by_period[latest] + self.by_period[prior_annual] - self.by_period[prior_same]
            return ttm, f"TTM {latest}+{prior_annual}-{prior_same}"
        if prior_annual in self.by_period:
            return self.by_period[prior_annual], f"fallback annual {prior_annual}"
        return None, None


def derive_for_company(
    session: Session,
    company: Company,
    *,
    date_from: Optional[str] = None,
    overwrite: bool = False,
) -> dict[str, int]:
    """Compute metrics for all quote dates; incremental unless overwrite."""
    from metrics.notice_dates import get_notice_dates

    nd = get_notice_dates(company.code, company.exchange)
    profit = FundamentalSeries(session, company.id, "PARENT_NETPROFIT", nd)
    income = FundamentalSeries(session, company.id, "TOTAL_OPERATE_INCOME", nd)
    equity = FundamentalSeries(session, company.id, "TOTAL_PARENT_EQUITY", nd)
    # 其他权益工具 (永续债等) — subtracted from PB denominator to match EM口径
    other_tool = FundamentalSeries(session, company.id, "OTHER_EQUITY_TOOL", nd)

    # Implemented dividends with ex-date (cash_per_10 → DPS = /10)
    div_rows = list(
        session.scalars(
            select(DividendEvent).where(
                DividendEvent.company_id == company.id,
                DividendEvent.ex_date.is_not(None),
                DividendEvent.cash_per_10.is_not(None),
            )
        )
    )
    div_events: list[tuple[str, Decimal]] = []
    for row in div_rows:
        progress = (row.progress or "")
        if progress and ("实施" not in progress and "完成" not in progress):
            # keep rows with blank progress if they already have an ex_date
            if "预案" in progress or "股东" in progress:
                continue
        assert row.ex_date is not None and row.cash_per_10 is not None
        div_events.append((row.ex_date, Decimal(row.cash_per_10)))
    div_events.sort(key=lambda t: t[0])

    def ttm_dps(asof: str) -> tuple[Optional[Decimal], Optional[str]]:
        from datetime import datetime, timedelta

        end = datetime.strptime(asof, "%Y-%m-%d").date()
        start = (end - timedelta(days=365)).isoformat()
        total = Decimal("0")
        n = 0
        for ex, cash10 in div_events:
            if start < ex <= asof:
                total += cash10 / Decimal("10")
                n += 1
        if n == 0:
            return None, None
        return total, f"TTM DPS n={n}"

    q = select(DailyQuote).where(DailyQuote.company_id == company.id)
    if date_from:
        q = q.where(DailyQuote.trade_date >= date_from)
    quotes = list(session.scalars(q.order_by(DailyQuote.trade_date.asc())))

    existing: set[tuple[str, str]] = set()
    if not overwrite:
        rows = session.execute(
            select(DerivedMetric.trade_date, DerivedMetric.metric).where(
                DerivedMetric.company_id == company.id
            )
        ).all()
        existing = {(d, m) for d, m in rows}

    stats = {"quotes": len(quotes), "new": 0, "skipped": 0}
    now = utcnow()
    for quote in quotes:
        d = quote.trade_date
        if quote.close is None or quote.total_shares is None:
            continue
        mv = quote.close * quote.total_shares
        fmv = quote.close * quote.float_shares if quote.float_shares is not None else None
        ttm_profit, basis_p = profit.ttm_asof(d)
        ttm_income, basis_i = income.ttm_asof(d)
        dps, basis_d = ttm_dps(d)
        # PB uses 期末回溯 (EM convention) + 扣除其他权益工具
        eq_period = equity.latest_period_by_end(d)
        eq_val = equity.value(eq_period) if eq_period else None
        if eq_val is not None and eq_period:
            tool = other_tool.value(eq_period)
            if tool:
                eq_val = eq_val - tool

        values: list[tuple[str, Optional[Decimal], Optional[str]]] = [
            ("market_cap", mv, None),
            ("float_market_cap", fmv, None),
            (
                "pe_ttm",
                (mv / ttm_profit) if ttm_profit else None,
                basis_p,
            ),
            ("pb", (mv / eq_val) if eq_val else None, eq_period),
            (
                "ps_ttm",
                (mv / ttm_income) if ttm_income else None,
                basis_i,
            ),
            (
                "dividend_yield",
                (dps / quote.close) if dps is not None and quote.close else None,
                basis_d,
            ),
        ]
        for metric, value, basis in values:
            if value is None:
                continue
            if (d, metric) in existing:
                stats["skipped"] += 1
                continue
            session.add(
                DerivedMetric(
                    company_id=company.id,
                    trade_date=d,
                    metric=metric,
                    value=value,
                    basis=basis,
                    last_synced_at=now,
                )
            )
            existing.add((d, metric))
            stats["new"] += 1
    session.commit()
    return stats
