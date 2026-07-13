"""
Datayes (萝卜投研) collector — analyst consensus / 一致预期.

Requires login cookies in config/datayes_cookies.json (see docs/datayes_一致预期接口规格.md).
Scope: consensus yearly grid + summary + consensusLine + authorEvaluate (broker detail).
"""

from __future__ import annotations

import json
import logging
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import requests
import yaml

from collectors.base import CollectorRunStats
from storage.models import CollectionLog
from storage.repositories import (
    get_or_create_company,
    upsert_consensus_broker_forecast,
    upsert_consensus_line_actual,
    upsert_consensus_line_point,
    upsert_consensus_summary,
    upsert_consensus_year,
    upsert_main_composition,
    utcnow,
)

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "datayes.yaml"
BROKER_CATEGORIES = ("PROFIT", "INCOME", "EPS")
COMPOSITION_CLASSIF = {
    1: "industry",
    2: "product",
    3: "area",
}


class DatayesAuthError(RuntimeError):
    """Cookies missing or expired (Need login)."""


class DatayesCollector:
    source_name = "datayes"

    def __init__(
        self,
        db_session,
        *,
        config_path: Path | str = DEFAULT_CONFIG,
        cookies_path: Path | str | None = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.db = db_session
        self.config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
        self.http = session or requests.Session()
        ep = self.config.get("endpoints") or {}
        self.gateway = (ep.get("gateway") or "https://gw.datayes.com").rstrip("/")
        self.path_consensus = ep.get("consensus") or "/rrp_adventure/web/stockModel/v3/consensus"
        self.path_summary = ep.get("summary") or "/rrp_adventure/web/stockModel/v3/authorEvaluateSummary"
        self.path_line = ep.get("consensus_line") or "/rrp_adventure/web/stockModel/v3/consensusLine"
        self.path_author = ep.get("author_evaluate") or "/rrp_adventure/web/stockModel/v3/authorEvaluate"
        self.path_composition = ep.get("main_composition") or (
            "/rrp_adventure/web/stockFinancial/getMainComposition/{ticker}"
        )
        hdr = self.config.get("headers") or {}
        self.referer = hdr.get("referer") or "https://robo.datayes.com/"
        self.accept = hdr.get("accept") or "application/json"
        rate = self.config.get("rate_limit") or {}
        self.interval = float(rate.get("min_interval_seconds") or 0.8)
        self.max_retries = int(rate.get("max_retries") or 3)
        self._last_req = 0.0

        cpath = cookies_path or os.environ.get("DATAYES_COOKIES_PATH") or self.config.get(
            "cookies_path"
        )
        self.cookies_path = Path(cpath) if cpath else ROOT / "config" / "datayes_cookies.json"
        if not self.cookies_path.is_absolute():
            self.cookies_path = ROOT / self.cookies_path
        self._load_cookies()

    def _load_cookies(self) -> None:
        if not self.cookies_path.exists():
            raise DatayesAuthError(
                f"cookies file missing: {self.cookies_path} — "
                "login in CDP Chrome then export cookies"
            )
        raw = json.loads(self.cookies_path.read_text(encoding="utf-8"))
        if not isinstance(raw, list) or not raw:
            raise DatayesAuthError("cookies file empty")
        for c in raw:
            self.http.cookies.set(
                c["name"],
                c["value"],
                domain=c.get("domain") or ".datayes.com",
                path=c.get("path") or "/",
            )
        names = {c["name"] for c in raw}
        if "cloud-sso-token" not in names:
            logger.warning("cloud-sso-token not in cookie file; API may return Need login")

    def _throttle(self) -> None:
        wait = self.interval - (time.monotonic() - self._last_req)
        if wait > 0:
            time.sleep(wait)

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
            ),
            "Referer": self.referer,
            "Accept": self.accept,
            "Accept-Language": "zh-cn",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _check_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        code = payload.get("code")
        if code in (-403, 403) or str(payload.get("message", "")).lower().find(
            "need login"
        ) >= 0:
            raise DatayesAuthError(
                f"Need login (code={code}) — refresh {self.cookies_path}"
            )
        if code not in (0, 1, "0", "1", None):
            raise RuntimeError(f"datayes error: {payload}")
        return payload

    def _get(self, path: str, params: Optional[dict] = None) -> dict[str, Any]:
        url = f"{self.gateway}{path}"
        last_exc: Optional[BaseException] = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.http.get(
                    url, params=params, headers=self._headers(), timeout=60
                )
                self._last_req = time.monotonic()
                resp.raise_for_status()
                return self._check_payload(resp.json())
            except DatayesAuthError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(1.5 * attempt)
                logger.warning(
                    "datayes GET retry %s/%s %s: %s", attempt, self.max_retries, url, exc
                )
        assert last_exc is not None
        raise last_exc

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.gateway}{path}"
        last_exc: Optional[BaseException] = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.http.post(
                    url, json=body, headers=self._headers(json_body=True), timeout=60
                )
                self._last_req = time.monotonic()
                resp.raise_for_status()
                return self._check_payload(resp.json())
            except DatayesAuthError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(1.5 * attempt)
                logger.warning(
                    "datayes POST retry %s/%s %s: %s", attempt, self.max_retries, url, exc
                )
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def wan_to_yuan(v: Any) -> Optional[Decimal]:
        """API amounts are 万元 → store 元."""
        if v is None:
            return None
        try:
            return Decimal(str(v)) * Decimal("10000")
        except Exception:
            return None

    @staticmethod
    def to_dec(v: Any) -> Optional[Decimal]:
        if v is None:
            return None
        try:
            return Decimal(str(v))
        except Exception:
            return None

    @staticmethod
    def _date_ymd(v: Any) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            return None
        return s[:10]

    def fetch_consensus(self, ticker: str) -> list[dict[str, Any]]:
        payload = self._get(self.path_consensus, {"ticker": ticker})
        data = payload.get("data") or []
        if not isinstance(data, list):
            return []
        return data

    def fetch_summary(self, ticker: str) -> dict[str, Any]:
        payload = self._get(self.path_summary, {"ticker": ticker})
        data = payload.get("data") or {}
        return data if isinstance(data, dict) else {}

    def fetch_consensus_line(
        self, ticker: str, *, category: str = "PROFIT"
    ) -> dict[str, Any]:
        payload = self._get(self.path_line, {"ticker": ticker, "category": category})
        data = payload.get("data") or {}
        return data if isinstance(data, dict) else {}

    def fetch_author_evaluate_pages(
        self,
        ticker: str,
        *,
        category: str,
        page_size: int = 100,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page = 1
        total_page = 1
        while page <= total_page:
            payload = self._post(
                self.path_author,
                {
                    "category": category,
                    "ticker": ticker,
                    "organName": "",
                    "timeYear": "",
                    "pageNow": page,
                    "sortField": "",
                    "sortOrder": "",
                    "isDidMount": page == 1,
                    "pageSize": page_size,
                },
            )
            data = payload.get("data") or {}
            chunk = data.get("authorEvaluateList") or []
            if isinstance(chunk, list):
                rows.extend(chunk)
            total_page = int(data.get("totalPage") or 1)
            if not chunk:
                break
            page += 1
        return rows

    def fetch_main_composition(
        self,
        ticker: str,
        *,
        classification_cd: int,
        name: Optional[str] = None,
        report_type: str = "A",
        category: int = 1,
    ) -> dict[str, list[dict[str, Any]]]:
        path = self.path_composition.format(ticker=ticker)
        params = {
            "ticker": ticker,
            "stockName": name or "",
            "classificationCd": classification_cd,
            "category": category,
            "reportType": report_type,
            "beginDate": "19260713",
            "endDate": "20991231",
        }
        payload = self._get(path, params)
        data = payload.get("data") or {}
        return data if isinstance(data, dict) else {}

    def _map_year_row(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "is_predict": bool(raw.get("isPredict")),
            "income_actual": self.wan_to_yuan(raw.get("income"))
            if not raw.get("isPredict")
            else None,
            "profit_actual": self.wan_to_yuan(raw.get("profit"))
            if not raw.get("isPredict")
            else None,
            "eps_actual": self.to_dec(raw.get("eps")),
            "income_yoy_actual": self.to_dec(raw.get("incomeYoy")),
            "profit_yoy_actual": self.to_dec(raw.get("profitYoy")),
            "roe_actual": self.to_dec(raw.get("roe")),
            "pe_actual": self.to_dec(raw.get("pe")),
            "income_predict": self.wan_to_yuan(raw.get("predictIncome")),
            "profit_predict": self.wan_to_yuan(raw.get("predictProfit")),
            "eps_predict": self.to_dec(raw.get("predictEps")),
            "income_yoy_predict": self.to_dec(raw.get("predictIncomeYoy")),
            "profit_yoy_predict": self.to_dec(raw.get("predictProfitYoy")),
            "roe_predict": self.to_dec(raw.get("predictRoe")),
            "pe_predict": self.to_dec(raw.get("predictPe")),
            "con_date_ms": int(raw["conDate"]) if raw.get("conDate") is not None else None,
        }

    def _map_broker_amount(self, category: str, v: Any) -> Optional[Decimal]:
        if category in ("PROFIT", "INCOME"):
            return self.wan_to_yuan(v)
        return self.to_dec(v)

    def sync_ticker(
        self,
        *,
        code: str,
        name: Optional[str] = None,
        exchange: Optional[str] = None,
        include_line: bool = True,
        include_brokers: bool = True,
        include_composition: bool = False,
        broker_categories: Sequence[str] = BROKER_CATEGORIES,
        composition_classifs: Sequence[int] = (1, 2, 3),
        composition_report_types: Sequence[str] = ("A",),
    ) -> dict[str, int]:
        code = code.zfill(6) if code.isdigit() else code
        company, _ = get_or_create_company(
            self.db,
            market="CN",
            code=code,
            name=name or code,
            exchange=exchange,
            source=self.source_name,
        )
        stats = {"fetched": 0, "new": 0, "updated": 0, "skipped": 0}

        years = self.fetch_consensus(code)
        for raw in years:
            year = raw.get("year")
            if year is None:
                continue
            stats["fetched"] += 1
            action = upsert_consensus_year(
                self.db,
                company_id=company.id,
                fiscal_year=int(year),
                source=self.source_name,
                **self._map_year_row(raw),
            )
            stats[action] = stats.get(action, 0) + 1

        summary = self.fetch_summary(code)
        if summary:
            stats["fetched"] += 1
            action = upsert_consensus_summary(
                self.db,
                company_id=company.id,
                source=self.source_name,
                focus_year=int(summary["timeYear"])
                if summary.get("timeYear") is not None
                else None,
                eps=self.to_dec(summary.get("eps")),
                income=self.wan_to_yuan(summary.get("income")),
                profit=self.wan_to_yuan(summary.get("profit")),
                analyst_num=int(summary["analystNum"])
                if summary.get("analystNum") is not None
                else None,
                report_num=int(summary["reportNum"])
                if summary.get("reportNum") is not None
                else None,
                evaluate_num=int(summary["evaluateNum"])
                if summary.get("evaluateNum") is not None
                else None,
                act_pub_time=str(summary["actPubTime"])
                if summary.get("actPubTime") is not None
                else None,
            )
            stats[action] = stats.get(action, 0) + 1

        if include_line:
            line = self.fetch_consensus_line(code, category="PROFIT")
            for raw in line.get("predictList") or []:
                con_date = self._date_ymd(raw.get("conDate"))
                if not con_date:
                    continue
                stats["fetched"] += 1
                action = upsert_consensus_line_point(
                    self.db,
                    company_id=company.id,
                    con_date=con_date,
                    source=self.source_name,
                    fiscal_year=int(raw["year"]) if raw.get("year") is not None else None,
                    predict_income=self.wan_to_yuan(raw.get("predictIncome")),
                    predict_profit=self.wan_to_yuan(raw.get("predictProfit")),
                    predict_eps=self.to_dec(raw.get("predictEps")),
                )
                stats[action] = stats.get(action, 0) + 1
            for raw in line.get("historyList") or []:
                year = raw.get("year")
                if year is None:
                    continue
                stats["fetched"] += 1
                action = upsert_consensus_line_actual(
                    self.db,
                    company_id=company.id,
                    fiscal_year=int(year),
                    source=self.source_name,
                    con_date=self._date_ymd(raw.get("conDate")),
                    income=self.wan_to_yuan(raw.get("income")),
                    profit=self.wan_to_yuan(raw.get("profit")),
                    eps=self.to_dec(raw.get("eps")),
                )
                stats[action] = stats.get(action, 0) + 1

        if include_brokers:
            for cat in broker_categories:
                for raw in self.fetch_author_evaluate_pages(code, category=cat):
                    author_id = raw.get("authorID")
                    organ_id = raw.get("organID")
                    year = raw.get("timeYear")
                    if author_id is None or organ_id is None or year is None:
                        continue
                    stats["fetched"] += 1
                    action = upsert_consensus_broker_forecast(
                        self.db,
                        company_id=company.id,
                        category=cat,
                        author_id=int(author_id),
                        organ_id=int(organ_id),
                        fiscal_year=int(year),
                        source=self.source_name,
                        author_name=str(raw["authorName"])
                        if raw.get("authorName") is not None
                        else None,
                        organ_name=str(raw["organName"])
                        if raw.get("organName") is not None
                        else None,
                        forecast_min=self._map_broker_amount(cat, raw.get("forecastMin")),
                        forecast_max=self._map_broker_amount(cat, raw.get("forecastMax")),
                        actual_value=self._map_broker_amount(cat, raw.get("actualValue")),
                        forecast_error_mean=self.to_dec(raw.get("forecastErrorMean")),
                        forecast_error_max=self.to_dec(raw.get("forecastErrorMax")),
                        forecast_error_min=self.to_dec(raw.get("forecastErrorMin")),
                        forecast_error_std=self.to_dec(raw.get("forecastErrorStd")),
                        min_predict_date_ms=int(raw["minPredictDate"])
                        if raw.get("minPredictDate") is not None
                        else None,
                        max_predict_date_ms=int(raw["maxPredictDate"])
                        if raw.get("maxPredictDate") is not None
                        else None,
                        total_predict_times=int(raw["totalPredictTimes"])
                        if raw.get("totalPredictTimes") is not None
                        else None,
                    )
                    stats[action] = stats.get(action, 0) + 1

        if include_composition:
            for cd in composition_classifs:
                label = COMPOSITION_CLASSIF.get(int(cd), str(cd))
                for rt in composition_report_types:
                    by_period = self.fetch_main_composition(
                        code,
                        classification_cd=int(cd),
                        name=name,
                        report_type=rt,
                    )
                    for end_date, items in by_period.items():
                        if not isinstance(items, list):
                            continue
                        for raw in items:
                            item_id = raw.get("itemID")
                            item_name = raw.get("itemName")
                            if item_id is None or not item_name:
                                continue
                            stats["fetched"] += 1
                            action = upsert_main_composition(
                                self.db,
                                company_id=company.id,
                                end_date=str(end_date)[:10],
                                classification_cd=int(cd),
                                item_id=int(item_id),
                                report_type=rt or "A",
                                source=self.source_name,
                                classification=label,
                                item_name=str(item_name),
                                item_id_superior=int(raw["itemIDSuperior"])
                                if raw.get("itemIDSuperior") is not None
                                else None,
                                item_name_superior=str(raw["itemNameSuperior"])
                                if raw.get("itemNameSuperior") is not None
                                else None,
                                # API already returns 元
                                revenue=self.to_dec(raw.get("revenue")),
                                revenue_pct=self.to_dec(raw.get("revenuePctge")),
                                revenue_yoy=self.to_dec(raw.get("revenueYOY")),
                                cogs=self.to_dec(raw.get("cogs")),
                                cogs_pct=self.to_dec(raw.get("costPctge")),
                                cogs_yoy=self.to_dec(raw.get("cogsYOY")),
                                gross_profit=self.to_dec(raw.get("grossProfit")),
                                gross_profit_yoy=self.to_dec(raw.get("grossProfitYOY")),
                                gross_margin=self.to_dec(raw.get("grossMargin")),
                                gross_margin_yoy=self.to_dec(raw.get("grossMarginYOY")),
                            )
                            stats[action] = stats.get(action, 0) + 1

        self.db.commit()
        return stats

    def run(
        self,
        companies: Sequence[Mapping[str, Any]],
        *,
        task_name: str = "datayes_consensus",
        include_line: bool = True,
        include_brokers: bool = True,
        include_composition: bool = False,
    ) -> CollectorRunStats:
        started = utcnow()
        stats = CollectorRunStats()
        detail: dict[str, Any] = {"companies": []}
        for cfg in companies:
            code = str(cfg["code"])
            entry: dict[str, Any] = {"code": code}
            try:
                local = self.sync_ticker(
                    code=code,
                    name=cfg.get("name"),
                    exchange=cfg.get("exchange"),
                    include_line=include_line,
                    include_brokers=include_brokers,
                    include_composition=include_composition,
                )
                stats.fetched += local["fetched"]
                stats.new += local["new"]
                stats.updated += local["updated"]
                stats.skipped += local["skipped"]
                entry.update(local)
            except Exception as exc:  # noqa: BLE001
                self.db.rollback()
                logger.exception("datayes failed %s", code)
                stats.failed += 1
                stats.errors.append(f"{code}: {exc}")
                entry["error"] = str(exc)
            detail["companies"].append(entry)

        if stats.failed and (stats.new or stats.updated or stats.skipped):
            status = "partial"
        elif stats.failed:
            status = "failed"
        else:
            status = "success"
        self.db.add(
            CollectionLog(
                task_name=task_name,
                source=self.source_name,
                started_at=started,
                finished_at=utcnow(),
                status=status,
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
