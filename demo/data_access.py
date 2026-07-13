"""
Read-only data access for the Streamlit demo.

只读，不修改任何数据。Reuses storage.database engine/session helpers.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Optional, Sequence

import pandas as pd
from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from storage.database import ROOT, init_db, make_session_factory
from storage.models import (
    Announcement,
    AnnouncementType,
    Company,
    ConsensusBrokerForecast,
    ConsensusLinePoint,
    ConsensusSummary,
    ConsensusYear,
    CorporateEvent,
    DailyQuote,
    DerivedMetric,
    DividendEvent,
    FinancialStatementItem,
    Shareholder,
)

# Unmapped Eastmoney codes that still matter for overview / charts
CODE_DISPLAY_ALIASES: dict[str, str] = {
    "TOTAL_ASSETS": "资产总计",
    "TOTAL_LIABILITIES": "负债合计",
    "TOTAL_EQUITY": "所有者权益合计",
    "TOTAL_PARENT_EQUITY": "归属于母公司股东权益合计",
    "TOTAL_CURRENT_ASSETS": "流动资产合计",
    "TOTAL_NONCURRENT_ASSETS": "非流动资产合计",
    "TOTAL_CURRENT_LIAB": "流动负债合计",
    "TOTAL_NONCURRENT_LIAB": "非流动负债合计",
}

# Overview defaults (Chinese display names)
OVERVIEW_METRICS: list[str] = [
    "营业总收入",
    "归属于母公司股东的净利润",
    "资产总计",
    "负债合计",
    "基本每股收益",
]

STATEMENT_TYPE_LABELS: dict[str, str] = {
    "balance_sheet": "资产负债表",
    "income_statement": "利润表",
    "cash_flow_statement": "现金流量表",
}

LABEL_TO_STATEMENT_TYPE: dict[str, str] = {v: k for k, v in STATEMENT_TYPE_LABELS.items()}

ARCHIVE_ROOT = ROOT / "data" / "archives"


def get_session() -> Session:
    engine = init_db()
    return make_session_factory(engine)()


def display_name(item_name_std: Optional[str], item_code: str) -> Optional[str]:
    if item_name_std:
        return item_name_std
    return CODE_DISPLAY_ALIASES.get(item_code)


def format_currency(value: Any, *, is_eps: bool = False) -> str:
    """Format yuan amounts as 亿元 / 万元; EPS stays as yuan/share."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if is_eps or abs(v) < 1000:
        return f"{v:,.4f}".rstrip("0").rstrip(".")
    abs_v = abs(v)
    sign = "-" if v < 0 else ""
    if abs_v >= 1e8:
        return f"{sign}{abs_v / 1e8:.2f}亿元"
    if abs_v >= 1e4:
        return f"{sign}{abs_v / 1e4:.2f}万元"
    return f"{sign}{abs_v:,.2f}"


def format_pct_change(curr: Any, prev: Any) -> Optional[float]:
    if curr is None or prev is None:
        return None
    try:
        c, p = float(curr), float(prev)
    except (TypeError, ValueError):
        return None
    if p == 0:
        return None
    return (c - p) / abs(p) * 100.0


def get_company_list(session: Session) -> pd.DataFrame:
    """Companies with counts for sidebar (read-only)."""
    rows = []
    for c in session.scalars(select(Company).order_by(Company.code)):
        n_f = session.scalar(
            select(func.count())
            .select_from(FinancialStatementItem)
            .where(FinancialStatementItem.company_id == c.id)
        ) or 0
        n_sh = session.scalar(
            select(func.count())
            .select_from(Shareholder)
            .where(Shareholder.company_id == c.id)
        ) or 0
        n_a = session.scalar(
            select(func.count())
            .select_from(Announcement)
            .where(Announcement.company_id == c.id)
        ) or 0
        rows.append(
            {
                "id": c.id,
                "code": c.code,
                "name": c.name,
                "exchange": c.exchange,
                "source": c.source,
                "label": f"{c.name}({c.code})",
                "n_financial": int(n_f),
                "n_shareholders": int(n_sh),
                "n_announcements": int(n_a),
            }
        )
    return pd.DataFrame(rows)


def get_available_metric_names(session: Session, company_id: int) -> list[str]:
    """Distinct display names for custom-chart multiselect."""
    rows = session.execute(
        select(
            FinancialStatementItem.item_name_std,
            FinancialStatementItem.item_code,
        ).where(FinancialStatementItem.company_id == company_id)
    ).all()
    names: set[str] = set()
    for name_std, code in rows:
        dn = display_name(name_std, code)
        if dn:
            names.add(dn)
    return sorted(names)


def _resolve_item_filter(item_names: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split requested display names into std names vs alias codes."""
    std_names: list[str] = []
    codes: list[str] = []
    alias_inv = {v: k for k, v in CODE_DISPLAY_ALIASES.items()}
    for name in item_names:
        if name in alias_inv:
            codes.append(alias_inv[name])
        else:
            std_names.append(name)
    return std_names, codes


def get_financial_metrics(
    session: Session,
    company_id: int,
    item_names: Sequence[str],
    *,
    limit_periods: Optional[int] = None,
) -> pd.DataFrame:
    """
    Time series for charting.

    Returns long DataFrame: report_period, item_name, value (yuan), report_type
    """
    if not item_names:
        return pd.DataFrame(columns=["report_period", "item_name", "value", "report_type"])

    std_names, codes = _resolve_item_filter(item_names)
    conditions = []
    if std_names:
        conditions.append(FinancialStatementItem.item_name_std.in_(std_names))
    if codes:
        conditions.append(FinancialStatementItem.item_code.in_(codes))
    if not conditions:
        return pd.DataFrame(columns=["report_period", "item_name", "value", "report_type"])

    from sqlalchemy import or_

    stmt = (
        select(
            FinancialStatementItem.report_period,
            FinancialStatementItem.report_type,
            FinancialStatementItem.item_name_std,
            FinancialStatementItem.item_code,
            FinancialStatementItem.value,
        )
        .where(
            FinancialStatementItem.company_id == company_id,
            or_(*conditions),
        )
        .order_by(FinancialStatementItem.report_period.asc())
    )
    raw = session.execute(stmt).all()
    records = []
    for period, rtype, name_std, code, value in raw:
        dn = display_name(name_std, code)
        if dn not in item_names:
            continue
        records.append(
            {
                "report_period": period,
                "item_name": dn,
                "value": float(value) if value is not None else None,
                "report_type": rtype,
            }
        )
    df = pd.DataFrame(records)
    if df.empty:
        return df
    # One value per (period, item); keep last if duplicates
    df = df.drop_duplicates(subset=["report_period", "item_name"], keep="last")
    if limit_periods:
        periods = sorted(df["report_period"].unique())
        keep = set(periods[-limit_periods:])
        df = df[df["report_period"].isin(keep)]
    return df.reset_index(drop=True)


def get_financial_statement_wide(
    session: Session,
    company_id: int,
    statement_type: str,
    *,
    max_periods: int = 8,
) -> pd.DataFrame:
    """
    Wide table: rows = subjects, columns = report periods (read-only).

    Prefer mapped / aliased names; skip anonymous unmapped codes.
    """
    stmt = (
        select(
            FinancialStatementItem.report_period,
            FinancialStatementItem.item_name_std,
            FinancialStatementItem.item_code,
            FinancialStatementItem.value,
        )
        .where(
            FinancialStatementItem.company_id == company_id,
            FinancialStatementItem.statement_type == statement_type,
        )
        .order_by(FinancialStatementItem.report_period.asc())
    )
    raw = session.execute(stmt).all()
    if not raw:
        return pd.DataFrame()

    records = []
    for period, name_std, code, value in raw:
        dn = display_name(name_std, code)
        if not dn:
            continue
        records.append(
            {
                "科目": dn,
                "report_period": period,
                "value": float(value) if value is not None else None,
            }
        )
    long_df = pd.DataFrame(records)
    if long_df.empty:
        return long_df

    periods = sorted(long_df["report_period"].unique())
    if max_periods and len(periods) > max_periods:
        periods = periods[-max_periods:]
        long_df = long_df[long_df["report_period"].isin(periods)]

    wide = long_df.pivot_table(
        index="科目",
        columns="report_period",
        values="value",
        aggfunc="last",
    )
    # Stable row order: mapped yaml-ish order not available; sort by name then
    # put totals near bottom if present
    wide = wide.reindex(sorted(wide.index))
    wide = wide.reset_index()
    return wide


def get_latest_shareholders(session: Session, company_id: int) -> pd.DataFrame:
    latest = session.scalar(
        select(func.max(Shareholder.report_period)).where(
            Shareholder.company_id == company_id
        )
    )
    if not latest:
        return pd.DataFrame()
    rows = session.execute(
        select(Shareholder)
        .where(
            Shareholder.company_id == company_id,
            Shareholder.report_period == latest,
        )
        .order_by(Shareholder.rank_no.asc().nullslast(), Shareholder.id.asc())
    ).scalars().all()
    data = []
    for r in rows:
        data.append(
            {
                "报告期": r.report_period,
                "名次": r.rank_no,
                "股东名称": r.shareholder_name,
                "股东性质": r.shareholder_nature,
                "股份类型": r.share_type,
                "持股比例(%)": float(r.shareholding_ratio)
                if r.shareholding_ratio is not None
                else None,
                "持股数量": float(r.shareholding_count)
                if r.shareholding_count is not None
                else None,
                "增减": r.change_amount,
                "质押冻结": r.pledge_status,
            }
        )
    return pd.DataFrame(data)


def get_recent_announcements(
    session: Session, company_id: int, limit: int = 20
) -> pd.DataFrame:
    stmt = (
        select(Announcement, AnnouncementType.name_zh)
        .outerjoin(
            AnnouncementType,
            Announcement.announcement_type_id == AnnouncementType.id,
        )
        .where(Announcement.company_id == company_id)
        .order_by(Announcement.publish_date.desc(), Announcement.id.desc())
        .limit(limit)
    )
    rows = session.execute(stmt).all()
    data = []
    for ann, type_name in rows:
        rel = ann.file_path
        abs_path = None
        if rel:
            candidate = ARCHIVE_ROOT / rel
            abs_path = str(candidate) if candidate.exists() else None
        data.append(
            {
                "标题": ann.title,
                "类型": type_name or "—",
                "发布日期": ann.publish_date.isoformat() if ann.publish_date else None,
                "是否更正": bool(ann.is_correction),
                "file_path": rel,
                "local_path": abs_path,
                "source_announcement_id": ann.source_announcement_id,
            }
        )
    return pd.DataFrame(data)


VALUATION_METRICS = {
    "pe_ttm": "PE-TTM",
    "pb": "PB",
    "ps_ttm": "PS-TTM",
    "market_cap": "总市值",
    "float_market_cap": "流通市值",
    "dividend_yield": "股息率",
}


def get_valuation_series(
    session: Session,
    company_id: int,
    metrics: Sequence[str] = ("pe_ttm", "pb", "market_cap"),
    *,
    date_from: Optional[str] = None,
) -> pd.DataFrame:
    """Derived valuation time series (read-only). Long format."""
    stmt = (
        select(DerivedMetric.trade_date, DerivedMetric.metric, DerivedMetric.value)
        .where(
            DerivedMetric.company_id == company_id,
            DerivedMetric.metric.in_(list(metrics)),
        )
        .order_by(DerivedMetric.trade_date.asc())
    )
    if date_from:
        stmt = stmt.where(DerivedMetric.trade_date >= date_from)
    rows = session.execute(stmt).all()
    return pd.DataFrame(
        [
            {
                "trade_date": d,
                "metric": m,
                "metric_label": VALUATION_METRICS.get(m, m),
                "value": float(v) if v is not None else None,
            }
            for d, m, v in rows
        ]
    )


def get_latest_quote(session: Session, company_id: int) -> Optional[dict[str, Any]]:
    row = session.scalar(
        select(DailyQuote)
        .where(DailyQuote.company_id == company_id)
        .order_by(DailyQuote.trade_date.desc())
        .limit(1)
    )
    if row is None:
        return None
    return {
        "trade_date": row.trade_date,
        "close": float(row.close) if row.close is not None else None,
        "total_shares": float(row.total_shares) if row.total_shares is not None else None,
        "src_pe_ttm": float(row.src_pe_ttm) if row.src_pe_ttm is not None else None,
        "src_pb": float(row.src_pb) if row.src_pb is not None else None,
    }


def get_consensus_years(session: Session, company_id: int) -> pd.DataFrame:
    rows = session.scalars(
        select(ConsensusYear)
        .where(ConsensusYear.company_id == company_id)
        .order_by(ConsensusYear.fiscal_year.asc())
    ).all()
    data = []
    for r in rows:
        data.append(
            {
                "年份": f"{r.fiscal_year}{'E' if r.is_predict else ''}",
                "fiscal_year": r.fiscal_year,
                "is_predict": r.is_predict,
                "营收·实际": float(r.income_actual) if r.income_actual is not None else None,
                "营收·预期": float(r.income_predict) if r.income_predict is not None else None,
                "利润·实际": float(r.profit_actual) if r.profit_actual is not None else None,
                "利润·预期": float(r.profit_predict) if r.profit_predict is not None else None,
                "EPS·实际": float(r.eps_actual) if r.eps_actual is not None else None,
                "EPS·预期": float(r.eps_predict) if r.eps_predict is not None else None,
                "PE·实际": float(r.pe_actual) if r.pe_actual is not None else None,
                "PE·预期": float(r.pe_predict) if r.pe_predict is not None else None,
            }
        )
    return pd.DataFrame(data)


def get_consensus_summary(session: Session, company_id: int) -> Optional[dict[str, Any]]:
    row = session.scalar(
        select(ConsensusSummary).where(ConsensusSummary.company_id == company_id)
    )
    if row is None:
        return None
    return {
        "focus_year": row.focus_year,
        "analyst_num": row.analyst_num,
        "report_num": row.report_num,
        "evaluate_num": row.evaluate_num,
        "eps": float(row.eps) if row.eps is not None else None,
        "income": float(row.income) if row.income is not None else None,
        "profit": float(row.profit) if row.profit is not None else None,
        "act_pub_time": row.act_pub_time,
    }


def get_consensus_line(
    session: Session, company_id: int, *, date_from: Optional[str] = None
) -> pd.DataFrame:
    stmt = (
        select(ConsensusLinePoint)
        .where(ConsensusLinePoint.company_id == company_id)
        .order_by(ConsensusLinePoint.con_date.asc())
    )
    if date_from:
        stmt = stmt.where(ConsensusLinePoint.con_date >= date_from)
    rows = session.scalars(stmt).all()
    return pd.DataFrame(
        [
            {
                "con_date": r.con_date,
                "fiscal_year": r.fiscal_year,
                "predict_income": float(r.predict_income) / 1e8
                if r.predict_income is not None
                else None,
                "predict_profit": float(r.predict_profit) / 1e8
                if r.predict_profit is not None
                else None,
                "predict_eps": float(r.predict_eps) if r.predict_eps is not None else None,
            }
            for r in rows
        ]
    )


def get_broker_forecasts(
    session: Session,
    company_id: int,
    *,
    category: str = "PROFIT",
    fiscal_year: Optional[int] = None,
    limit: int = 50,
) -> pd.DataFrame:
    stmt = select(ConsensusBrokerForecast).where(
        ConsensusBrokerForecast.company_id == company_id,
        ConsensusBrokerForecast.category == category,
    )
    if fiscal_year is not None:
        stmt = stmt.where(ConsensusBrokerForecast.fiscal_year == fiscal_year)
    stmt = stmt.order_by(
        ConsensusBrokerForecast.fiscal_year.desc(),
        ConsensusBrokerForecast.organ_name.asc(),
    ).limit(limit)
    rows = session.scalars(stmt).all()
    wan = category in ("PROFIT", "INCOME")
    data = []
    for r in rows:
        def _v(x):
            if x is None:
                return None
            f = float(x)
            return f / 1e8 if wan else f

        data.append(
            {
                "年份": r.fiscal_year,
                "券商": r.organ_name,
                "分析师": r.author_name,
                "预测下限": _v(r.forecast_min),
                "预测上限": _v(r.forecast_max),
                "实际值": _v(r.actual_value),
                "预测次数": r.total_predict_times,
            }
        )
    return pd.DataFrame(data)


def get_broker_years(session: Session, company_id: int, category: str) -> list[int]:
    rows = session.execute(
        select(distinct(ConsensusBrokerForecast.fiscal_year))
        .where(
            ConsensusBrokerForecast.company_id == company_id,
            ConsensusBrokerForecast.category == category,
        )
        .order_by(ConsensusBrokerForecast.fiscal_year.desc())
    ).all()
    return [int(r[0]) for r in rows]


EVENT_TYPE_LABELS = {
    "seo": "增发",
    "allotment": "配股",
    "block_trade": "大宗交易",
    "insider": "高管/股东增减持",
    "pledge": "股权质押",
}


def get_dividends(session: Session, company_id: int) -> pd.DataFrame:
    rows = session.scalars(
        select(DividendEvent)
        .where(DividendEvent.company_id == company_id)
        .order_by(DividendEvent.report_period.desc())
    ).all()
    return pd.DataFrame(
        [
            {
                "报告期": r.report_period,
                "方案": r.cash_desc,
                "每10股派息": float(r.cash_per_10) if r.cash_per_10 is not None else None,
                "股息率(源)": float(r.dividend_yield_src)
                if r.dividend_yield_src is not None
                else None,
                "除权日": r.ex_date,
                "登记日": r.register_date,
                "进度": r.progress,
                "公告日": r.latest_announce_date,
            }
            for r in rows
        ]
    )


def get_corporate_events(
    session: Session,
    company_id: int,
    *,
    event_type: Optional[str] = None,
    limit: int = 100,
) -> pd.DataFrame:
    stmt = select(CorporateEvent).where(CorporateEvent.company_id == company_id)
    if event_type:
        stmt = stmt.where(CorporateEvent.event_type == event_type)
    stmt = stmt.order_by(
        CorporateEvent.event_date.desc().nullslast(),
        CorporateEvent.id.desc(),
    ).limit(limit)
    rows = session.scalars(stmt).all()
    return pd.DataFrame(
        [
            {
                "类型": EVENT_TYPE_LABELS.get(r.event_type, r.event_type),
                "event_type": r.event_type,
                "日期": r.event_date,
                "公告日": r.announce_date,
                "主体": r.party_name,
                "方向": r.side,
                "数量": float(r.quantity) if r.quantity is not None else None,
                "价格": float(r.price) if r.price is not None else None,
                "金额": float(r.amount) if r.amount is not None else None,
                "比例": float(r.ratio) if r.ratio is not None else None,
                "状态": r.status,
            }
            for r in rows
        ]
    )


def metric_latest_delta(series_df: pd.DataFrame, item_name: str) -> dict[str, Any]:
    """Latest value + % change vs same-calendar prior year when possible."""
    sub = series_df[series_df["item_name"] == item_name].sort_values("report_period")
    if sub.empty:
        return {"label": item_name, "value": None, "delta_pct": None, "period": None}
    last = sub.iloc[-1]
    prev_val = None
    # Prefer YoY (same MM-DD one year earlier)
    try:
        y, m, d = last["report_period"].split("-")
        yoy = f"{int(y) - 1}-{m}-{d}"
        hit = sub[sub["report_period"] == yoy]
        if not hit.empty:
            prev_val = hit.iloc[-1]["value"]
    except Exception:
        prev_val = None
    if prev_val is None and len(sub) >= 2:
        prev_val = sub.iloc[-2]["value"]
    return {
        "label": item_name,
        "value": last["value"],
        "period": last["report_period"],
        "delta_pct": format_pct_change(last["value"], prev_val),
    }
