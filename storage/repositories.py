"""Repository helpers for companies / financial items / shareholders / announcements."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from storage.models import (
    Announcement,
    AnnouncementType,
    Company,
    ConsensusBrokerForecast,
    ConsensusLineActual,
    ConsensusLinePoint,
    ConsensusSummary,
    ConsensusYear,
    CorporateEvent,
    DividendEvent,
    FinancialStatementItem,
    MainComposition,
    Shareholder,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_or_create_company(
    session: Session,
    *,
    market: str,
    code: str,
    name: str,
    exchange: Optional[str] = None,
    source: str = "akshare",
    source_org_id: Optional[str] = None,
) -> tuple[Company, bool]:
    stmt = select(Company).where(Company.market == market, Company.code == code)
    company = session.scalar(stmt)
    if company:
        if name and company.name != name:
            company.name = name
        if exchange and company.exchange != exchange:
            company.exchange = exchange
        if source_org_id and company.source_org_id != source_org_id:
            company.source_org_id = source_org_id
        return company, False
    company = Company(
        market=market,
        code=code,
        name=name,
        exchange=exchange,
        source=source,
        source_org_id=source_org_id,
        is_active=True,
    )
    session.add(company)
    session.flush()
    return company, True


def get_or_create_announcement_type(
    session: Session,
    *,
    source: str,
    code: str,
    name_zh: str,
    source_type_code: Optional[str] = None,
) -> AnnouncementType:
    stmt = select(AnnouncementType).where(
        AnnouncementType.source == source,
        AnnouncementType.code == code,
    )
    row = session.scalar(stmt)
    if row:
        if source_type_code and not row.source_type_code:
            row.source_type_code = source_type_code
        return row
    row = AnnouncementType(
        source=source,
        code=code,
        name_zh=name_zh,
        source_type_code=source_type_code,
        is_active=True,
    )
    session.add(row)
    session.flush()
    return row


def get_announcement_by_source_id(
    session: Session,
    *,
    source: str,
    source_announcement_id: str,
) -> Optional[Announcement]:
    return session.scalar(
        select(Announcement).where(
            Announcement.source == source,
            Announcement.source_announcement_id == source_announcement_id,
        )
    )


def find_correction_target(
    session: Session,
    *,
    company_id: int,
    title: str,
    report_period: Optional[str],
    normalize_title,
) -> Optional[Announcement]:
    """
    Soft-find prior current row that a correction likely supersedes.

    Phase 1: match same report_period if available, else normalized title containment.
    """
    stmt = select(Announcement).where(
        Announcement.company_id == company_id,
        Announcement.is_current.is_(True),
    )
    candidates = list(session.scalars(stmt))
    if report_period:
        period_hits = [c for c in candidates if c.report_period == report_period]
        if len(period_hits) == 1:
            return period_hits[0]
        if period_hits:
            candidates = period_hits
    needle = normalize_title(title)
    if not needle:
        return None
    best = None
    best_score = 0
    for c in candidates:
        base = normalize_title(c.title)
        if not base:
            continue
        if base in needle or needle in base:
            score = min(len(base), len(needle))
            if score > best_score:
                best = c
                best_score = score
    return best


def upsert_financial_item(
    session: Session,
    *,
    company_id: int,
    statement_type: str,
    report_period: str,
    report_type: str,
    item_code: str,
    item_name_std: Optional[str],
    value: Optional[Decimal],
    source: str = "akshare",
) -> str:
    """
    Insert or update one fact row.

    Returns: 'new' | 'updated' | 'skipped'
    """
    stmt = select(FinancialStatementItem).where(
        FinancialStatementItem.company_id == company_id,
        FinancialStatementItem.statement_type == statement_type,
        FinancialStatementItem.report_period == report_period,
        FinancialStatementItem.item_code == item_code,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            FinancialStatementItem(
                company_id=company_id,
                statement_type=statement_type,
                report_period=report_period,
                report_type=report_type,
                item_code=item_code,
                item_name_std=item_name_std,
                value=value,
                source=source,
                last_synced_at=now,
            )
        )
        return "new"

    changed = False
    if row.value != value:
        row.value = value
        changed = True
    if item_name_std and row.item_name_std != item_name_std:
        row.item_name_std = item_name_std
        changed = True
    if row.report_type != report_type:
        row.report_type = report_type
        changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_shareholder(
    session: Session,
    *,
    company_id: int,
    report_period: str,
    shareholder_name: str,
    rank_no: Optional[int] = None,
    shareholder_nature: Optional[str] = None,
    share_type: Optional[str] = None,
    shareholding_ratio: Optional[Decimal] = None,
    shareholding_count: Optional[Decimal] = None,
    change_amount: Optional[str] = None,
    change_ratio: Optional[Decimal] = None,
    pledge_status: Optional[str] = None,
    source: str = "akshare",
) -> str:
    stmt = select(Shareholder).where(
        Shareholder.company_id == company_id,
        Shareholder.report_period == report_period,
        Shareholder.shareholder_name == shareholder_name,
    )
    row = session.scalar(stmt)
    now = utcnow()
    payload: dict[str, Any] = {
        "rank_no": rank_no,
        "shareholder_nature": shareholder_nature,
        "share_type": share_type,
        "shareholding_ratio": shareholding_ratio,
        "shareholding_count": shareholding_count,
        "change_amount": change_amount,
        "change_ratio": change_ratio,
        "pledge_status": pledge_status,
    }
    if row is None:
        session.add(
            Shareholder(
                company_id=company_id,
                report_period=report_period,
                shareholder_name=shareholder_name,
                source=source,
                last_synced_at=now,
                **payload,
            )
        )
        return "new"

    changed = False
    for k, v in payload.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_consensus_year(
    session: Session,
    *,
    company_id: int,
    fiscal_year: int,
    source: str = "datayes",
    **fields: Any,
) -> str:
    stmt = select(ConsensusYear).where(
        ConsensusYear.company_id == company_id,
        ConsensusYear.fiscal_year == fiscal_year,
        ConsensusYear.source == source,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            ConsensusYear(
                company_id=company_id,
                fiscal_year=fiscal_year,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_consensus_summary(
    session: Session,
    *,
    company_id: int,
    source: str = "datayes",
    **fields: Any,
) -> str:
    stmt = select(ConsensusSummary).where(
        ConsensusSummary.company_id == company_id,
        ConsensusSummary.source == source,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            ConsensusSummary(
                company_id=company_id,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_consensus_line_point(
    session: Session,
    *,
    company_id: int,
    con_date: str,
    source: str = "datayes",
    **fields: Any,
) -> str:
    stmt = select(ConsensusLinePoint).where(
        ConsensusLinePoint.company_id == company_id,
        ConsensusLinePoint.con_date == con_date,
        ConsensusLinePoint.source == source,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            ConsensusLinePoint(
                company_id=company_id,
                con_date=con_date,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_consensus_line_actual(
    session: Session,
    *,
    company_id: int,
    fiscal_year: int,
    source: str = "datayes",
    **fields: Any,
) -> str:
    stmt = select(ConsensusLineActual).where(
        ConsensusLineActual.company_id == company_id,
        ConsensusLineActual.fiscal_year == fiscal_year,
        ConsensusLineActual.source == source,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            ConsensusLineActual(
                company_id=company_id,
                fiscal_year=fiscal_year,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_consensus_broker_forecast(
    session: Session,
    *,
    company_id: int,
    category: str,
    author_id: int,
    organ_id: int,
    fiscal_year: int,
    source: str = "datayes",
    **fields: Any,
) -> str:
    stmt = select(ConsensusBrokerForecast).where(
        ConsensusBrokerForecast.company_id == company_id,
        ConsensusBrokerForecast.category == category,
        ConsensusBrokerForecast.author_id == author_id,
        ConsensusBrokerForecast.organ_id == organ_id,
        ConsensusBrokerForecast.fiscal_year == fiscal_year,
        ConsensusBrokerForecast.source == source,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            ConsensusBrokerForecast(
                company_id=company_id,
                category=category,
                author_id=author_id,
                organ_id=organ_id,
                fiscal_year=fiscal_year,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_dividend_event(
    session: Session,
    *,
    company_id: int,
    report_period: str,
    latest_announce_date: str,
    source: str = "akshare",
    **fields: Any,
) -> str:
    stmt = select(DividendEvent).where(
        DividendEvent.company_id == company_id,
        DividendEvent.report_period == report_period,
        DividendEvent.latest_announce_date == latest_announce_date,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            DividendEvent(
                company_id=company_id,
                report_period=report_period,
                latest_announce_date=latest_announce_date,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_main_composition(
    session: Session,
    *,
    company_id: int,
    end_date: str,
    classification_cd: int,
    item_id: int,
    report_type: str = "A",
    source: str = "datayes",
    **fields: Any,
) -> str:
    stmt = select(MainComposition).where(
        MainComposition.company_id == company_id,
        MainComposition.end_date == end_date,
        MainComposition.classification_cd == classification_cd,
        MainComposition.item_id == item_id,
        MainComposition.report_type == report_type,
        MainComposition.source == source,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            MainComposition(
                company_id=company_id,
                end_date=end_date,
                classification_cd=classification_cd,
                item_id=item_id,
                report_type=report_type,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"


def upsert_corporate_event(
    session: Session,
    *,
    company_id: int,
    event_type: str,
    source_key: str,
    source: str = "akshare",
    **fields: Any,
) -> str:
    stmt = select(CorporateEvent).where(
        CorporateEvent.company_id == company_id,
        CorporateEvent.event_type == event_type,
        CorporateEvent.source_key == source_key,
    )
    row = session.scalar(stmt)
    now = utcnow()
    if row is None:
        session.add(
            CorporateEvent(
                company_id=company_id,
                event_type=event_type,
                source_key=source_key,
                source=source,
                last_synced_at=now,
                **fields,
            )
        )
        return "new"
    changed = False
    for k, v in fields.items():
        if getattr(row, k) != v:
            setattr(row, k, v)
            changed = True
    row.last_synced_at = now
    return "updated" if changed else "skipped"
