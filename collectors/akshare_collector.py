"""
AKShare collector — structured financial statements + top shareholders.

Parallel to cninfo announcement pipeline; does not download PDFs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import pandas as pd
import yaml

from collectors.base import CollectorRunStats
from storage.models import CollectionLog
from storage.repositories import (
    get_or_create_company,
    upsert_financial_item,
    upsert_shareholder,
    utcnow,
)

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MAPPING = ROOT / "config" / "field_mappings_akshare.yaml"

STATEMENT_APIS = {
    "balance_sheet": ("balance", "stock_balance_sheet_by_report_em"),
    "income_statement": ("profit", "stock_profit_sheet_by_report_em"),
    "cash_flow_statement": ("cash", "stock_cash_flow_sheet_by_report_em"),
}

META_COLUMNS = {
    "SECUCODE",
    "SECURITY_CODE",
    "SECURITY_NAME_ABBR",
    "ORG_CODE",
    "ORG_TYPE",
    "REPORT_DATE",
    "REPORT_TYPE",
    "REPORT_DATE_NAME",
    "SECURITY_TYPE_CODE",
    "NOTICE_DATE",
    "UPDATE_DATE",
    "CURRENCY",
    "OPINION_TYPE",
    "OSOPINION_TYPE",
}


@dataclass
class AkshareRunDetail:
    code: str
    symbol: str
    company_id: Optional[int] = None
    statement_new: int = 0
    statement_updated: int = 0
    statement_skipped: int = 0
    shareholder_new: int = 0
    shareholder_updated: int = 0
    shareholder_skipped: int = 0
    errors: list[str] = field(default_factory=list)


class AkshareCollector:
    """Pull Eastmoney fundamentals via AKShare into long-format tables."""

    source_name = "akshare"

    def __init__(
        self,
        session,
        *,
        mapping_path: Path | str = DEFAULT_MAPPING,
        store_unmapped_items: bool = True,
        fetch_shareholders: bool = True,
    ) -> None:
        self.session = session
        self.mapping_path = Path(mapping_path)
        self.store_unmapped_items = store_unmapped_items
        self.fetch_shareholders = fetch_shareholders
        self.mapping = self._load_mapping(self.mapping_path)
        # item_code -> (statement_key, chinese_name)
        self.code_to_name: dict[str, str] = {}
        for section in ("balance", "profit", "cash"):
            block = self.mapping.get(section) or {}
            if isinstance(block, dict):
                for zh, code in block.items():
                    if isinstance(code, str):
                        self.code_to_name[code] = zh

    @staticmethod
    def _load_mapping(path: Path) -> dict[str, Any]:
        if not path.exists():
            logger.warning("mapping file missing: %s", path)
            return {}
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    @staticmethod
    def to_ak_symbol(code: str, exchange: Optional[str] = None) -> str:
        code = code.strip()
        if code.upper().startswith(("SH", "SZ", "BJ")):
            return code.upper()
        ex = (exchange or "").upper()
        if ex in {"SSE", "SH", "SHA"}:
            return f"SH{code}"
        if ex in {"SZSE", "SZ", "SZE"}:
            return f"SZ{code}"
        if code.startswith(("5", "6", "9")):
            return f"SH{code}"
        return f"SZ{code}"

    @staticmethod
    def report_type_from_period(period: str) -> str:
        try:
            dt = pd.to_datetime(period)
            m = int(dt.month)
        except Exception:
            return "unknown"
        if m == 12:
            return "annual"
        if m == 6:
            return "semi_annual"
        if m in (3, 9):
            return "quarterly"
        return "other"

    @staticmethod
    def to_decimal(val: Any) -> Optional[Decimal]:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return None
        if isinstance(val, Decimal):
            return val
        try:
            if isinstance(val, str):
                val = val.replace(",", "").strip()
                if not val or val.lower() in {"nan", "none", "-", "--"}:
                    return None
            return Decimal(str(val))
        except (InvalidOperation, ValueError):
            return None

    def _call_statement(self, api_name: str, symbol: str) -> pd.DataFrame:
        import akshare as ak

        fn = getattr(ak, api_name)
        df = fn(symbol=symbol)
        if df is None or df.empty:
            return pd.DataFrame()
        return df

    def _iter_statement_facts(
        self,
        df: pd.DataFrame,
        statement_type: str,
    ):
        if df.empty or "REPORT_DATE" not in df.columns:
            return
        work = df.copy()
        work["REPORT_DATE"] = pd.to_datetime(work["REPORT_DATE"], errors="coerce")
        work = work.dropna(subset=["REPORT_DATE"])
        for _, row in work.iterrows():
            period = str(row["REPORT_DATE"].date())
            rtype = self.report_type_from_period(period)
            for col in work.columns:
                col_s = str(col)
                if col_s in META_COLUMNS or col_s.endswith("_YOY"):
                    continue
                if col_s in {"REPORT_DATE"}:
                    continue
                val = self.to_decimal(row[col])
                # Skip empty non-mapped columns to reduce noise when store_unmapped
                name_std = self.code_to_name.get(col_s)
                if name_std is None and not self.store_unmapped_items:
                    continue
                if val is None and name_std is None:
                    continue
                yield {
                    "statement_type": statement_type,
                    "report_period": period,
                    "report_type": rtype,
                    "item_code": col_s,
                    "item_name_std": name_std,
                    "value": val,
                }

    def sync_statements_for_company(
        self,
        *,
        company_id: int,
        symbol: str,
        detail: AkshareRunDetail,
    ) -> None:
        for statement_type, (_section, api_name) in STATEMENT_APIS.items():
            try:
                df = self._call_statement(api_name, symbol)
            except Exception as exc:
                msg = f"{symbol} {api_name}: {exc}"
                logger.exception(msg)
                detail.errors.append(msg)
                continue
            for fact in self._iter_statement_facts(df, statement_type):
                action = upsert_financial_item(
                    self.session,
                    company_id=company_id,
                    source=self.source_name,
                    **fact,
                )
                if action == "new":
                    detail.statement_new += 1
                elif action == "updated":
                    detail.statement_updated += 1
                else:
                    detail.statement_skipped += 1

    def sync_shareholders_for_company(
        self,
        *,
        company_id: int,
        symbol: str,
        detail: AkshareRunDetail,
        report_period: Optional[str] = None,
    ) -> None:
        import akshare as ak

        # Prefer explicit period; else latest annual from balance cache in DB is ideal,
        # but for simplicity use provided or last Dec-31 of previous completed year.
        if not report_period:
            # Try latest annual period from just-synced statements via API date guess
            today = datetime.now()
            year = today.year if today.month >= 4 else today.year - 1
            report_period = f"{year}-12-31"

        date_compact = report_period.replace("-", "")
        sym_l = symbol.lower()
        try:
            df = ak.stock_gdfx_top_10_em(symbol=sym_l, date=date_compact)
        except Exception as exc:
            msg = f"{symbol} shareholders {date_compact}: {exc}"
            logger.warning(msg)
            detail.errors.append(msg)
            return
        if df is None or df.empty:
            detail.errors.append(f"{symbol} shareholders empty for {date_compact}")
            return

        # Normalize period to ISO
        period_iso = report_period
        if len(date_compact) == 8 and "-" not in report_period:
            period_iso = f"{date_compact[:4]}-{date_compact[4:6]}-{date_compact[6:]}"

        for _, row in df.iterrows():
            name = str(row.get("股东名称") or "").strip()
            if not name:
                continue
            rank_raw = row.get("名次")
            try:
                rank_no = int(rank_raw) if pd.notna(rank_raw) else None
            except Exception:
                rank_no = None
            action = upsert_shareholder(
                self.session,
                company_id=company_id,
                report_period=period_iso,
                shareholder_name=name,
                rank_no=rank_no,
                share_type=(
                    str(row.get("股份类型")) if pd.notna(row.get("股份类型")) else None
                ),
                shareholding_count=self.to_decimal(row.get("持股数")),
                shareholding_ratio=self.to_decimal(row.get("占总股本持股比例")),
                change_amount=(
                    None
                    if pd.isna(row.get("增减"))
                    else str(row.get("增减"))
                ),
                change_ratio=self.to_decimal(row.get("变动比率")),
                source=self.source_name,
            )
            if action == "new":
                detail.shareholder_new += 1
            elif action == "updated":
                detail.shareholder_updated += 1
            else:
                detail.shareholder_skipped += 1

    def run(
        self,
        companies: Sequence[Mapping[str, Any]],
        *,
        task_name: str = "akshare_financials",
        shareholder_period: Optional[str] = None,
    ) -> CollectorRunStats:
        stats = CollectorRunStats()
        details: list[dict[str, Any]] = []
        started = utcnow()
        log = CollectionLog(
            task_name=task_name,
            source=self.source_name,
            started_at=started,
            status="running",
            companies_total=len(companies),
        )
        self.session.add(log)
        self.session.flush()

        for raw in companies:
            code = str(raw["code"])
            name = str(raw.get("name") or code)
            market = str(raw.get("market") or "CN")
            exchange = raw.get("exchange")
            symbol = str(raw.get("symbol") or self.to_ak_symbol(code, exchange))
            detail = AkshareRunDetail(code=code, symbol=symbol)
            try:
                company, _created = get_or_create_company(
                    self.session,
                    market=market,
                    code=code,
                    name=name,
                    exchange=exchange,
                    source=self.source_name,
                )
                detail.company_id = company.id
                self.sync_statements_for_company(
                    company_id=company.id,
                    symbol=symbol,
                    detail=detail,
                )
                if self.fetch_shareholders:
                    # Prefer latest annual period ending in -12-31 from mapping smoke default
                    period = shareholder_period or raw.get("shareholder_period") or "2024-12-31"
                    self.sync_shareholders_for_company(
                        company_id=company.id,
                        symbol=symbol,
                        detail=detail,
                        report_period=str(period),
                    )
                self.session.commit()
            except Exception as exc:
                self.session.rollback()
                msg = f"{symbol} failed: {exc}"
                logger.exception(msg)
                detail.errors.append(msg)
                stats.failed += 1
            stats.fetched += (
                detail.statement_new
                + detail.statement_updated
                + detail.statement_skipped
                + detail.shareholder_new
                + detail.shareholder_updated
                + detail.shareholder_skipped
            )
            stats.new += detail.statement_new + detail.shareholder_new
            stats.updated += detail.statement_updated + detail.shareholder_updated
            stats.skipped += detail.statement_skipped + detail.shareholder_skipped
            if detail.errors:
                stats.errors.extend(detail.errors)
            details.append(detail.__dict__)

        log.finished_at = utcnow()
        log.fetched_count = stats.fetched
        log.new_count = stats.new
        log.updated_count = stats.updated
        log.skipped_count = stats.skipped
        log.failed_count = stats.failed
        log.status = (
            "success"
            if stats.failed == 0
            else ("partial" if stats.new or stats.updated else "failed")
        )
        log.error_summary = "; ".join(stats.errors[:5]) if stats.errors else None
        log.detail_json = {"companies": details}
        self.session.commit()
        return stats
