"""
SQLAlchemy 2.x ORM models for phase-1 announcement storage.

Design notes (confirmed):
- Incremental inventory lives in ``announcements`` (no separate sync_inventory).
- Correction history = multiple rows with ``is_current`` (no announcement_versions yet).
- ``missing_fields`` is JSON array of field names.
- ``content_hash`` is a first-class field (SHA-256 hex); NULL only before file archive.
- ``announcement_types.source_type_code`` uses a partial unique index (non-NULL only).
- ``companies.source_org_id`` stores cninfo orgId resolved from stock_list JSON
  (never invent via gssz/gssh + code concatenation).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    BigInteger,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON


class Base(DeclarativeBase):
    """Declarative base for all models."""


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class Company(TimestampMixin, Base):
    """Listed company master data."""

    __tablename__ = "companies"
    __table_args__ = (
        UniqueConstraint("market", "code", name="uq_companies_market_code"),
        Index("ix_companies_source", "source"),
        Index("ix_companies_is_active", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    market: Mapped[str] = mapped_column(String(16), nullable=False)  # CN / HK / BJ / US
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    name_en: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    # Source-native org / entity id (cninfo orgId, etc.). Resolved dynamically — do not invent.
    source_org_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    cik: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)  # EDGAR only
    exchange: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)  # SZSE / SSE / …
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # cninfo / edgar / akshare
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    announcements: Mapped[list["Announcement"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    financial_items: Mapped[list["FinancialStatementItem"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    shareholders: Mapped[list["Shareholder"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    consensus_years: Mapped[list["ConsensusYear"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    consensus_summaries: Mapped[list["ConsensusSummary"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    daily_quotes: Mapped[list["DailyQuote"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    derived_metrics: Mapped[list["DerivedMetric"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    dividend_events: Mapped[list["DividendEvent"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    corporate_events: Mapped[list["CorporateEvent"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    consensus_line_points: Mapped[list["ConsensusLinePoint"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    consensus_line_actuals: Mapped[list["ConsensusLineActual"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    consensus_broker_forecasts: Mapped[list["ConsensusBrokerForecast"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    main_compositions: Mapped[list["MainComposition"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Company {self.market}:{self.code} org={self.source_org_id}>"


class AnnouncementType(Base):
    """Announcement type dictionary (internal code + per-source mapping)."""

    __tablename__ = "announcement_types"
    __table_args__ = (
        UniqueConstraint("source", "code", name="uq_announcement_types_source_code"),
        Index(
            "uq_announcement_types_source_type_code",
            "source",
            "source_type_code",
            unique=True,
            sqlite_where=text("source_type_code IS NOT NULL"),
            postgresql_where=text("source_type_code IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)  # e.g. ANNUAL_REPORT
    name_zh: Mapped[str] = mapped_column(String(128), nullable=False)
    name_en: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # cninfo / edgar / common
    source_type_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    parent_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    announcements: Mapped[list["Announcement"]] = relationship(
        back_populates="announcement_type",
    )

    def __repr__(self) -> str:
        return f"<AnnouncementType {self.source}:{self.code}>"


class Announcement(TimestampMixin, Base):
    """
    Announcement metadata + incremental sync inventory.

    Uniqueness of (source, source_announcement_id) drives skip/new/update decisions.
    Corrections keep old rows with is_current=False; new row becomes current.
    """

    __tablename__ = "announcements"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "source_announcement_id",
            name="uq_announcements_source_sid",
        ),
        Index("ix_announcements_company_publish", "company_id", "publish_date"),
        Index(
            "ix_announcements_company_type_period_current",
            "company_id",
            "announcement_type_id",
            "report_period",
            "is_current",
        ),
        Index("ix_announcements_is_correction", "is_correction"),
        Index("ix_announcements_last_synced_at", "last_synced_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_announcement_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    announcement_type_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("announcement_types.id", ondelete="SET NULL"),
        nullable=True,
    )
    publish_date: Mapped[date] = mapped_column(Date, nullable=False)
    report_period: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    original_url: Mapped[str] = mapped_column(Text, nullable=False)
    file_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    file_format: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    is_correction: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    corrects_of_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("announcements.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    adjudication_flag: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    missing_fields: Mapped[Optional[list[Any]]] = mapped_column(JSON, nullable=True)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="announcements")
    announcement_type: Mapped[Optional["AnnouncementType"]] = relationship(
        back_populates="announcements",
    )
    corrects_of: Mapped[Optional["Announcement"]] = relationship(
        remote_side="Announcement.id",
        foreign_keys=[corrects_of_id],
    )

    def __repr__(self) -> str:
        return (
            f"<Announcement {self.source}:{self.source_announcement_id} "
            f"v{self.version_no} current={self.is_current}>"
        )


class CollectionLog(Base):
    """One row per collector task run (success / partial / failed counts)."""

    __tablename__ = "collection_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_name: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    companies_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fetched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    new_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    detail_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)

    def __repr__(self) -> str:
        return f"<CollectionLog {self.task_name} {self.status}>"


class FinancialStatementItem(TimestampMixin, Base):
    """
    Long-format financial statement facts (one row = company + period + item).

    Unique on (company_id, statement_type, report_period, item_code) for upsert/incremental sync.
    """

    __tablename__ = "financial_statement_items"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "statement_type",
            "report_period",
            "item_code",
            name="uq_fsi_company_type_period_item",
        ),
        Index("ix_fsi_company_period", "company_id", "report_period"),
        Index("ix_fsi_statement_type", "statement_type"),
        Index("ix_fsi_item_name_std", "item_name_std"),
        Index("ix_fsi_last_synced_at", "last_synced_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    # balance_sheet / income_statement / cash_flow_statement
    statement_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # ISO date string from source, e.g. 2024-12-31
    report_period: Mapped[str] = mapped_column(String(32), nullable=False)
    # annual / semi_annual / quarterly
    report_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # Raw AKShare / Eastmoney field code, e.g. TRADE_FINASSET_NOTFVTPL
    item_code: Mapped[str] = mapped_column(String(128), nullable=False)
    # Mapped Chinese name from field_mappings_akshare.yaml (nullable if unmapped)
    item_name_std: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    value: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="akshare")
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="financial_items")

    def __repr__(self) -> str:
        return (
            f"<FinancialStatementItem {self.statement_type} "
            f"{self.report_period} {self.item_code}={self.value}>"
        )


class Shareholder(TimestampMixin, Base):
    """Top shareholders for a company at a report period (from AKShare gdfx APIs)."""

    __tablename__ = "shareholders"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "report_period",
            "shareholder_name",
            name="uq_shareholders_company_period_name",
        ),
        Index("ix_shareholders_company_period", "company_id", "report_period"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    report_period: Mapped[str] = mapped_column(String(32), nullable=False)
    rank_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    shareholder_name: Mapped[str] = mapped_column(String(256), nullable=False)
    # e.g. 流通A股 / 流通H股 — sample uses 股份类型; nature may be unavailable
    shareholder_nature: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    share_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    shareholding_ratio: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(12, 6),
        nullable=True,
    )
    shareholding_count: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(24, 4),
        nullable=True,
    )
    change_amount: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    change_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6), nullable=True)
    pledge_status: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="akshare")
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="shareholders")

    def __repr__(self) -> str:
        return (
            f"<Shareholder {self.report_period} {self.shareholder_name} "
            f"{self.shareholding_ratio}%>"
        )


class ConsensusYear(TimestampMixin, Base):
    """
    One row = company + fiscal year consensus/actuals from Datayes.

    Maps UI「分析师预期 → 最新预测」grid.
    Amounts stored in 元 (API 万元 × 10000).
    """

    __tablename__ = "consensus_years"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "fiscal_year",
            "source",
            name="uq_consensus_years_company_year_source",
        ),
        Index("ix_consensus_years_company_year", "company_id", "fiscal_year"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="datayes")
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False)
    is_predict: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Actuals (null for pure forecast years)
    income_actual: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    profit_actual: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    eps_actual: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    income_yoy_actual: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    profit_yoy_actual: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    roe_actual: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    pe_actual: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    # Consensus / predict
    income_predict: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    profit_predict: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    eps_predict: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    income_yoy_predict: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    profit_yoy_predict: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    roe_predict: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    pe_predict: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    con_date_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="consensus_years")

    def __repr__(self) -> str:
        return f"<ConsensusYear {self.fiscal_year} predict={self.is_predict}>"


class ConsensusSummary(TimestampMixin, Base):
    """Latest analyst-tracking summary blurb per company (Datayes)."""

    __tablename__ = "consensus_summaries"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "source",
            name="uq_consensus_summaries_company_source",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="datayes")
    focus_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    eps: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    income: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    profit: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    analyst_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    report_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    evaluate_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    act_pub_time: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="consensus_summaries")

    def __repr__(self) -> str:
        return f"<ConsensusSummary year={self.focus_year} analysts={self.analyst_num}>"


class ConsensusLinePoint(TimestampMixin, Base):
    """
    Daily consensus trajectory (Datayes consensusLine.predictList).

    One fetch of category=PROFIT already carries predictIncome/Profit/Eps.
    Amounts stored in 元 (API 万元 × 10000); EPS in 元.
    """

    __tablename__ = "consensus_line_points"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "con_date",
            "source",
            name="uq_consensus_line_points_company_date_source",
        ),
        Index("ix_consensus_line_points_company_date", "company_id", "con_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="datayes")
    con_date: Mapped[str] = mapped_column(String(10), nullable=False)  # YYYY-MM-DD
    fiscal_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    predict_income: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    predict_profit: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    predict_eps: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="consensus_line_points")

    def __repr__(self) -> str:
        return f"<ConsensusLinePoint {self.con_date} y={self.fiscal_year}>"


class ConsensusLineActual(TimestampMixin, Base):
    """Yearly actuals embedded in consensusLine.historyList."""

    __tablename__ = "consensus_line_actuals"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "fiscal_year",
            "source",
            name="uq_consensus_line_actuals_company_year_source",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="datayes")
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False)
    con_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    income: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    profit: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    eps: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="consensus_line_actuals")

    def __repr__(self) -> str:
        return f"<ConsensusLineActual {self.fiscal_year}>"


class ConsensusBrokerForecast(TimestampMixin, Base):
    """
    Broker/analyst forecast detail (POST authorEvaluate).

    category ∈ {PROFIT, INCOME, EPS}.
    forecast_* for PROFIT/INCOME stored in 元; EPS in 元/share.
    """

    __tablename__ = "consensus_broker_forecasts"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "category",
            "author_id",
            "organ_id",
            "fiscal_year",
            "source",
            name="uq_consensus_broker_forecasts_natural",
        ),
        Index(
            "ix_consensus_broker_company_cat_year",
            "company_id",
            "category",
            "fiscal_year",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="datayes")
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    author_id: Mapped[int] = mapped_column(Integer, nullable=False)
    author_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    organ_id: Mapped[int] = mapped_column(Integer, nullable=False)
    organ_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False)
    forecast_min: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    forecast_max: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    actual_value: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    forecast_error_mean: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    forecast_error_max: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    forecast_error_min: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    forecast_error_std: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    min_predict_date_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    max_predict_date_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    total_predict_times: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="consensus_broker_forecasts")

    def __repr__(self) -> str:
        return (
            f"<ConsensusBrokerForecast {self.category} "
            f"{self.organ_name}/{self.author_name} {self.fiscal_year}>"
        )


class MainComposition(TimestampMixin, Base):
    """
    主营构成 (Datayes getMainComposition).

    classification_cd: 1=行业 industry, 2=产品 product, 3=地区 area.
    Amounts from API are already 元 (not 万元).
    """

    __tablename__ = "main_compositions"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "end_date",
            "classification_cd",
            "item_id",
            "report_type",
            "source",
            name="uq_main_compositions_natural",
        ),
        Index(
            "ix_main_compositions_company_class_date",
            "company_id",
            "classification_cd",
            "end_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="datayes")
    classification_cd: Mapped[int] = mapped_column(Integer, nullable=False)
    classification: Mapped[str] = mapped_column(String(16), nullable=False)
    report_type: Mapped[str] = mapped_column(String(16), nullable=False, default="A")
    end_date: Mapped[str] = mapped_column(String(10), nullable=False)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False)
    item_name: Mapped[str] = mapped_column(String(256), nullable=False)
    item_id_superior: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    item_name_superior: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    revenue: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 4), nullable=True)
    revenue_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    revenue_yoy: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    cogs: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 4), nullable=True)
    cogs_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    cogs_yoy: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    gross_profit: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 4), nullable=True)
    gross_profit_yoy: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    gross_margin: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    gross_margin_yoy: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="main_compositions")

    def __repr__(self) -> str:
        return f"<MainComposition {self.classification} {self.end_date} {self.item_name}>"


class DailyQuote(TimestampMixin, Base):
    """
    Daily quote + share counts (facts) per company.

    Primary source: AKShare stock_value_em (Eastmoney).
    src_* columns keep the source-published valuations for cross-checking our
    derived metrics — do NOT read them as our own output.
    ``amount`` (成交金额) is nullable: stock_zh_a_hist is currently unreachable
    from this network; backfill later.
    """

    __tablename__ = "daily_quotes"
    __table_args__ = (
        UniqueConstraint("company_id", "trade_date", name="uq_daily_quotes_company_date"),
        Index("ix_daily_quotes_company_date", "company_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_date: Mapped[str] = mapped_column(String(10), nullable=False)  # YYYY-MM-DD
    close: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    pct_change: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6), nullable=True)
    amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 4), nullable=True)
    total_shares: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 0), nullable=True)
    float_shares: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 0), nullable=True)
    src_total_mv: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 2), nullable=True)
    src_float_mv: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 2), nullable=True)
    src_pe_ttm: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    src_pe_static: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    src_pb: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    src_ps_ttm: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="akshare")
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="daily_quotes")

    def __repr__(self) -> str:
        return f"<DailyQuote {self.trade_date} close={self.close}>"


class DerivedMetric(TimestampMixin, Base):
    """
    Our own formula-derived valuation metrics (Phase 2A engine output).

    metric ∈ {market_cap, float_market_cap, pe_ttm, pb, ps_ttm}
    """

    __tablename__ = "derived_metrics"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "trade_date",
            "metric",
            name="uq_derived_metrics_company_date_metric",
        ),
        Index("ix_derived_metrics_company_metric", "company_id", "metric", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_date: Mapped[str] = mapped_column(String(10), nullable=False)
    metric: Mapped[str] = mapped_column(String(32), nullable=False)
    value: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    # Which fundamentals fed the formula (e.g. TTM window note) for auditability
    basis: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="derived_metrics")

    def __repr__(self) -> str:
        return f"<DerivedMetric {self.trade_date} {self.metric}={self.value}>"


class DividendEvent(TimestampMixin, Base):
    """
    Dividend / bonus-share plan (AKShare stock_fhps_detail_em).

    ``cash_per_10`` is Eastmoney's 现金分红比例 (元 / 每 10 股含税).
    Per-share cash DPS ≈ cash_per_10 / 10.
    """

    __tablename__ = "dividend_events"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "report_period",
            "latest_announce_date",
            name="uq_dividend_events_company_period_announce",
        ),
        Index("ix_dividend_events_company_ex", "company_id", "ex_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    report_period: Mapped[str] = mapped_column(String(10), nullable=False)
    cash_per_10: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    cash_desc: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    stock_bonus_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    stock_transfer_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    total_send_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    dividend_yield_src: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    plan_announce_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    register_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    ex_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    progress: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    latest_announce_date: Mapped[str] = mapped_column(String(10), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="akshare")
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="dividend_events")

    def __repr__(self) -> str:
        return f"<DividendEvent {self.report_period} cash10={self.cash_per_10}>"


class CorporateEvent(TimestampMixin, Base):
    """
    Generic corporate-action / market event row (Phase 2B).

    event_type ∈ {seo, allotment, block_trade, insider, pledge}
    Typed common columns + ``detail_json`` for source-specific extras.
    ``source_key`` is a stable SHA-1 of natural-key parts (unique per company+type).
    """

    __tablename__ = "corporate_events"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "event_type",
            "source_key",
            name="uq_corporate_events_company_type_key",
        ),
        Index("ix_corporate_events_company_type_date", "company_id", "event_type", "event_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    event_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    announce_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    party_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    side: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    quantity: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 6), nullable=True)
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(24, 4), nullable=True)
    ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    status: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    detail_json: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="akshare")
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped["Company"] = relationship(back_populates="corporate_events")

    def __repr__(self) -> str:
        return f"<CorporateEvent {self.event_type} {self.event_date} {self.party_name}>"
