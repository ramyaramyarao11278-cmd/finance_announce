"""
Phase 2B corporate-event collector (AKShare / Eastmoney).

Per-code: dividends (fhps), pledge (individual).
Full-market once then filter: SEO, allotment, insider (ggcg cached by day).
Date-window: block trades (A股, app-layer amount ≥ 10M).
"""

from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import pandas as pd
from sqlalchemy import select

from collectors.base import CollectorRunStats
from storage.models import CollectionLog, Company
from storage.repositories import (
    get_or_create_company,
    upsert_corporate_event,
    upsert_dividend_event,
    utcnow,
)

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / "data" / "cache"
VERIFY_GGCG = ROOT / "data" / "verify" / "ggcg_full.csv"

BLOCK_MIN_AMOUNT = Decimal("10000000")  # 1000 万


def _dec(v: Any) -> Optional[Decimal]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip()
    if not s or s.lower() in {"nan", "none", "-"}:
        return None
    try:
        return Decimal(s)
    except Exception:
        return None


def _date_str(v: Any) -> Optional[str]:
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, (datetime, date, pd.Timestamp)):
        ts = pd.Timestamp(v)
        if pd.isna(ts):
            return None
        return ts.strftime("%Y-%m-%d")
    s = str(v).strip()
    if not s or s.lower() in {"nat", "nan", "none"}:
        return None
    try:
        ts = pd.to_datetime(s)
        if pd.isna(ts):
            return None
        return ts.strftime("%Y-%m-%d")
    except Exception:
        return s[:10]


def _code6(v: Any) -> str:
    return str(v).strip().zfill(6)


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    return obj


def _source_key(*parts: Any) -> str:
    raw = "|".join(
        ""
        if p is None or (isinstance(p, float) and pd.isna(p))
        else str(p).strip()
        for p in parts
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _bump(stats: dict[str, int], result: str) -> None:
    stats[result] = stats.get(result, 0) + 1
    stats["fetched"] = stats.get("fetched", 0) + 1


class EventsCollector:
    source_name = "akshare"

    def __init__(self, db_session, *, cache_dir: Path | None = None) -> None:
        self.db = db_session
        self.cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._seo_df: Optional[pd.DataFrame] = None
        self._pg_df: Optional[pd.DataFrame] = None
        self._ggcg_df: Optional[pd.DataFrame] = None

    def _company(self, cfg: Mapping[str, Any]) -> Company:
        company, _ = get_or_create_company(
            self.db,
            market="CN",
            code=str(cfg["code"]).zfill(6),
            name=cfg.get("name") or str(cfg["code"]),
            exchange=cfg.get("exchange"),
            source=self.source_name,
        )
        return company

    # ----- dividends (per code) -----------------------------------------

    def sync_dividends(self, company: Company) -> dict[str, int]:
        import akshare as ak

        df = ak.stock_fhps_detail_em(symbol=company.code)
        stats: dict[str, int] = {"fetched": 0, "new": 0, "updated": 0, "skipped": 0}
        if df is None or df.empty:
            return stats
        for _, r in df.iterrows():
            period = _date_str(r.get("报告期"))
            announce = _date_str(r.get("最新公告日期")) or _date_str(r.get("预案公告日"))
            if not period or not announce:
                continue
            result = upsert_dividend_event(
                self.db,
                company_id=company.id,
                report_period=period,
                latest_announce_date=announce,
                cash_per_10=_dec(r.get("现金分红-现金分红比例")),
                cash_desc=None
                if pd.isna(r.get("现金分红-现金分红比例描述"))
                else str(r.get("现金分红-现金分红比例描述")),
                stock_bonus_ratio=_dec(r.get("送转股份-送股比例")),
                stock_transfer_ratio=_dec(r.get("送转股份-转股比例")),
                total_send_ratio=_dec(r.get("送转股份-送转总比例")),
                dividend_yield_src=_dec(r.get("现金分红-股息率")),
                plan_announce_date=_date_str(r.get("预案公告日")),
                register_date=_date_str(r.get("股权登记日")),
                ex_date=_date_str(r.get("除权除息日")),
                progress=None if pd.isna(r.get("方案进度")) else str(r.get("方案进度")),
            )
            _bump(stats, result)
        self.db.commit()
        return stats

    # ----- SEO / allotment (full market) --------------------------------

    def _load_seo(self) -> pd.DataFrame:
        if self._seo_df is None:
            import akshare as ak

            self._seo_df = ak.stock_qbzf_em()
        return self._seo_df

    def _load_allotment(self) -> pd.DataFrame:
        if self._pg_df is None:
            import akshare as ak

            self._pg_df = ak.stock_pg_em()
        return self._pg_df

    def sync_seo(self, company: Company) -> dict[str, int]:
        df = self._load_seo()
        stats: dict[str, int] = {"fetched": 0, "new": 0, "updated": 0, "skipped": 0}
        if df is None or df.empty:
            return stats
        hits = df[df["股票代码"].astype(str).map(_code6) == company.code]
        for _, r in hits.iterrows():
            issue_date = _date_str(r.get("发行日期"))
            key = _source_key(r.get("增发代码"), issue_date, r.get("发行总数"))
            result = upsert_corporate_event(
                self.db,
                company_id=company.id,
                event_type="seo",
                source_key=key,
                event_date=issue_date,
                announce_date=_date_str(r.get("增发上市日期")),
                side=None if pd.isna(r.get("发行方式")) else str(r.get("发行方式")),
                quantity=_dec(r.get("发行总数")),
                price=_dec(r.get("发行价格")),
                detail_json=_jsonable({
                    "seo_code": None if pd.isna(r.get("增发代码")) else str(r.get("增发代码")),
                    "online_issue": _dec(r.get("网上发行")),
                    "lockup": None if pd.isna(r.get("锁定期")) else str(r.get("锁定期")),
                    "list_date": _date_str(r.get("增发上市日期")),
                })
            )
            _bump(stats, result)
        self.db.commit()
        return stats

    def sync_allotment(self, company: Company) -> dict[str, int]:
        df = self._load_allotment()
        stats: dict[str, int] = {"fetched": 0, "new": 0, "updated": 0, "skipped": 0}
        if df is None or df.empty:
            return stats
        hits = df[df["股票代码"].astype(str).map(_code6) == company.code]
        for _, r in hits.iterrows():
            reg = _date_str(r.get("股权登记日"))
            key = _source_key(r.get("配售代码"), reg, r.get("配股数量"))
            result = upsert_corporate_event(
                self.db,
                company_id=company.id,
                event_type="allotment",
                source_key=key,
                event_date=reg,
                announce_date=_date_str(r.get("上市日")),
                quantity=_dec(r.get("配股数量")),
                price=_dec(r.get("配股价")),
                ratio=_dec(r.get("配股比例")),
                detail_json=_jsonable({
                    "allot_code": None if pd.isna(r.get("配售代码")) else str(r.get("配售代码")),
                    "shares_before": _dec(r.get("配股前总股本")),
                    "shares_after": _dec(r.get("配股后总股本")),
                    "pay_start": _date_str(r.get("缴款起始日期")),
                    "pay_end": _date_str(r.get("缴款截止日期")),
                    "list_date": _date_str(r.get("上市日")),
                })
            )
            _bump(stats, result)
        self.db.commit()
        return stats

    # ----- block trades (date window) -----------------------------------

    def sync_block_trades(
        self,
        companies: Sequence[Company],
        *,
        start_date: str,
        end_date: str,
        min_amount: Decimal = BLOCK_MIN_AMOUNT,
    ) -> dict[str, dict[str, int]]:
        import akshare as ak

        code_map = {c.code: c for c in companies}
        out = {
            c.code: {"fetched": 0, "new": 0, "updated": 0, "skipped": 0}
            for c in companies
        }
        start = start_date.replace("-", "")
        end = end_date.replace("-", "")
        df = ak.stock_dzjy_mrmx(symbol="A股", start_date=start, end_date=end)
        if df is None or df.empty:
            return out
        df = df.copy()
        df["_code"] = df["证券代码"].astype(str).map(_code6)
        df = df[df["_code"].isin(code_map)]
        for _, r in df.iterrows():
            amt = _dec(r.get("成交额"))
            if amt is None or amt < min_amount:
                continue
            company = code_map[r["_code"]]
            trade_date = _date_str(r.get("交易日期"))
            buyer = "" if pd.isna(r.get("买方营业部")) else str(r.get("买方营业部"))
            seller = "" if pd.isna(r.get("卖方营业部")) else str(r.get("卖方营业部"))
            key = _source_key(
                trade_date, r.get("成交价"), r.get("成交量"), buyer, seller
            )
            result = upsert_corporate_event(
                self.db,
                company_id=company.id,
                event_type="block_trade",
                source_key=key,
                event_date=trade_date,
                announce_date=trade_date,
                party_name=buyer or None,
                side="block",
                quantity=_dec(r.get("成交量")),
                price=_dec(r.get("成交价")),
                amount=amt,
                detail_json=_jsonable({
                    "buyer": buyer or None,
                    "seller": seller or None,
                    "premium": _dec(r.get("折溢率")),
                })
            )
            _bump(out[company.code], result)
        self.db.commit()
        return out

    # ----- insider (full market, day cache) -----------------------------

    def _load_ggcg(self, *, force_refresh: bool = False) -> pd.DataFrame:
        if self._ggcg_df is not None and not force_refresh:
            return self._ggcg_df
        today = date.today().strftime("%Y%m%d")
        cache_path = self.cache_dir / f"ggcg_em_{today}.csv"
        if not force_refresh and cache_path.exists():
            logger.info("loading ggcg cache %s", cache_path)
            self._ggcg_df = pd.read_csv(cache_path, dtype=str)
            return self._ggcg_df
        if not force_refresh and VERIFY_GGCG.exists():
            # reuse probe dump from the same day if cache not yet written
            mtime = datetime.fromtimestamp(VERIFY_GGCG.stat().st_mtime).date()
            if mtime == date.today():
                logger.info("loading ggcg verify dump %s", VERIFY_GGCG)
                self._ggcg_df = pd.read_csv(VERIFY_GGCG, dtype=str)
                self._ggcg_df.to_csv(cache_path, index=False, encoding="utf-8-sig")
                return self._ggcg_df
        import akshare as ak

        logger.info("fetching stock_ggcg_em(全部) — slow (~5 min)")
        df = ak.stock_ggcg_em(symbol="全部")
        df.to_csv(cache_path, index=False, encoding="utf-8-sig")
        self._ggcg_df = df
        return df

    def sync_insider(self, company: Company) -> dict[str, int]:
        df = self._load_ggcg()
        stats: dict[str, int] = {"fetched": 0, "new": 0, "updated": 0, "skipped": 0}
        if df is None or df.empty:
            return stats
        code_col = "代码" if "代码" in df.columns else [c for c in df.columns if "代码" in c][0]
        hits = df[df[code_col].astype(str).map(_code6) == company.code]
        for _, r in hits.iterrows():
            party = "" if pd.isna(r.get("股东名称")) else str(r.get("股东名称"))
            start = _date_str(r.get("变动开始日"))
            side = "" if pd.isna(r.get("持股变动信息-增减")) else str(r.get("持股变动信息-增减"))
            qty = r.get("持股变动信息-变动数量")
            key = _source_key(party, start, side, qty)
            result = upsert_corporate_event(
                self.db,
                company_id=company.id,
                event_type="insider",
                source_key=key,
                event_date=start,
                announce_date=_date_str(r.get("公告日")),
                party_name=party or None,
                side=side or None,
                quantity=_dec(qty),
                ratio=_dec(r.get("持股变动信息-占总股本比例")),
                detail_json=_jsonable({
                    "end_date": _date_str(r.get("变动截止日")),
                    "float_ratio": _dec(r.get("持股变动信息-占流通股比例")),
                    "after_total": _dec(r.get("变动后持股情况-持股总数")),
                    "after_total_ratio": _dec(r.get("变动后持股情况-占总股本比例")),
                })
            )
            _bump(stats, result)
        self.db.commit()
        return stats

    # ----- pledge (per code) --------------------------------------------

    def sync_pledge(self, company: Company) -> dict[str, int]:
        import akshare as ak

        df = ak.stock_gpzy_individual_pledge_ratio_detail_em(symbol=company.code)
        stats: dict[str, int] = {"fetched": 0, "new": 0, "updated": 0, "skipped": 0}
        if df is None or df.empty:
            return stats
        for _, r in df.iterrows():
            party = "" if pd.isna(r.get("股东名称")) else str(r.get("股东名称"))
            start = _date_str(r.get("质押开始日期"))
            qty = r.get("质押股份数量")
            org = "" if pd.isna(r.get("质押机构")) else str(r.get("质押机构"))
            key = _source_key(party, start, qty, org)
            end_col = "质押结束日期" if "质押结束日期" in df.columns else "质押解除日期"
            result = upsert_corporate_event(
                self.db,
                company_id=company.id,
                event_type="pledge",
                source_key=key,
                event_date=start,
                announce_date=_date_str(r.get("公告日期")),
                party_name=party or None,
                side=org or None,
                quantity=_dec(qty),
                price=_dec(r.get("质押日收盘价")),
                ratio=_dec(r.get("占总股本比例")),
                status=None if pd.isna(r.get("状态")) else str(r.get("状态")),
                detail_json=_jsonable({
                    "held_ratio": _dec(r.get("占所持股份比例")),
                    "end_date": _date_str(r.get(end_col)),
                    "close_line": _dec(r.get("预估平仓线")),
                })
            )
            _bump(stats, result)
        self.db.commit()
        return stats

    # ----- orchestration ------------------------------------------------

    def run(
        self,
        companies: Sequence[Mapping[str, Any]],
        *,
        task_name: str = "events_sync",
        kinds: Optional[Sequence[str]] = None,
        block_start: Optional[str] = None,
        block_end: Optional[str] = None,
        force_ggcg_refresh: bool = False,
    ) -> CollectorRunStats:
        wanted = set(
            kinds
            or (
                "dividend",
                "seo",
                "allotment",
                "block_trade",
                "insider",
                "pledge",
            )
        )
        started = utcnow()
        stats = CollectorRunStats()
        detail: dict[str, Any] = {"companies": []}

        resolved = [self._company(cfg) for cfg in companies]
        self.db.commit()

        if "insider" in wanted:
            try:
                self._load_ggcg(force_refresh=force_ggcg_refresh)
            except Exception as exc:  # noqa: BLE001
                logger.exception("ggcg load failed")
                stats.failed += 1
                stats.errors.append(f"ggcg: {exc}")
                wanted.discard("insider")

        if "seo" in wanted:
            try:
                self._load_seo()
            except Exception as exc:  # noqa: BLE001
                logger.exception("seo load failed")
                stats.failed += 1
                stats.errors.append(f"seo: {exc}")
                wanted.discard("seo")

        if "allotment" in wanted:
            try:
                self._load_allotment()
            except Exception as exc:  # noqa: BLE001
                logger.exception("allotment load failed")
                stats.failed += 1
                stats.errors.append(f"allotment: {exc}")
                wanted.discard("allotment")

        block_by_code: dict[str, dict[str, int]] = {}
        if "block_trade" in wanted:
            end = block_end or date.today().isoformat()
            start = block_start or (date.today() - timedelta(days=90)).isoformat()
            try:
                block_by_code = self.sync_block_trades(
                    resolved, start_date=start, end_date=end
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("block trades failed")
                stats.failed += 1
                stats.errors.append(f"block_trade: {exc}")

        for company in resolved:
            entry: dict[str, Any] = {"code": company.code}
            try:
                if "dividend" in wanted:
                    entry["dividend"] = self.sync_dividends(company)
                if "seo" in wanted:
                    entry["seo"] = self.sync_seo(company)
                if "allotment" in wanted:
                    entry["allotment"] = self.sync_allotment(company)
                if "insider" in wanted:
                    entry["insider"] = self.sync_insider(company)
                if "pledge" in wanted:
                    entry["pledge"] = self.sync_pledge(company)
                if company.code in block_by_code:
                    entry["block_trade"] = block_by_code[company.code]
                for sub in entry.values():
                    if isinstance(sub, dict) and "fetched" in sub:
                        stats.fetched += sub.get("fetched", 0)
                        stats.new += sub.get("new", 0)
                        stats.updated += sub.get("updated", 0)
                        stats.skipped += sub.get("skipped", 0)
            except Exception as exc:  # noqa: BLE001
                self.db.rollback()
                logger.exception("events failed %s", company.code)
                stats.failed += 1
                stats.errors.append(f"{company.code}: {exc}")
                entry["error"] = str(exc)
            detail["companies"].append(entry)

        self.db.add(
            CollectionLog(
                task_name=task_name,
                source=self.source_name,
                started_at=started,
                finished_at=utcnow(),
                status="failed"
                if stats.failed and not stats.new
                else ("partial" if stats.failed else "success"),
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
