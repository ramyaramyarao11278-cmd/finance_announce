"""
Cninfo (巨潮资讯网) announcement collector.

Positioning: official PDF/HTML archive + qualitative fallback
(parallel to AKShare structured fundamentals — do not replace each other).

No login / Cookie / CAS / captcha. orgId always resolved from stock_list JSON.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

import yaml

from cleaning.rules import (
    guess_report_period,
    is_correction_title,
    should_keep_title,
)
from collectors.base import AnnouncementListItem, BaseCollector, CollectorRunStats
from storage.repositories import utcnow
from sync.manager import SyncManager

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "cninfo.yaml"
DEFAULT_SETTINGS = ROOT / "config" / "settings.yaml"


class CninfoCollector(BaseCollector):
    source_name = "cninfo"

    def __init__(
        self,
        db_session,
        *,
        config_path: Path | str = DEFAULT_CONFIG,
        settings_path: Path | str = DEFAULT_SETTINGS,
        archive_root: Path | str | None = None,
        download: bool = True,
    ) -> None:
        self.db = db_session
        self.config = self._load_yaml(Path(config_path))
        settings = self._load_yaml(Path(settings_path)) if Path(settings_path).exists() else {}

        http = settings.get("http") or {}
        paths = settings.get("paths") or {}
        rate = self.config.get("rate_limit") or {}
        dl = self.config.get("download") or {}

        root = archive_root or paths.get("archive_root") or "./data/archives"
        archive_path = Path(root)
        if not archive_path.is_absolute():
            archive_path = ROOT / archive_path

        super().__init__(
            archive_root=archive_path,
            user_agent=http.get("user_agent")
            or (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/150.0.0.0 Safari/537.36"
            ),
            referer=http.get("referer") or "https://www.cninfo.com.cn/",
            send_referer=bool(dl.get("send_referer", True)),
            timeout_seconds=float(http.get("timeout_seconds") or 30),
            max_retries=int(rate.get("max_retries") or http.get("max_retries") or 3),
            retry_backoff_seconds=float(http.get("retry_backoff_seconds") or 1.5),
            request_interval_seconds=float(
                rate.get("min_interval_seconds")
                or http.get("request_interval_seconds")
                or 0.8
            ),
        )
        self.download = download
        self._stock_index: Optional[dict[str, dict[str, Any]]] = None
        endpoints = self.config.get("endpoints") or {}
        self.query_url = endpoints["announcement_query"]
        self.stock_list_url = endpoints["stock_list"]
        self.static_base = endpoints["static_base"]
        self.market = self.config.get("market") or "CN"
        self.query_defaults = dict(self.config.get("query_defaults") or {})
        self.market_params = self.config.get("market_params") or {}
        self.code_exchange_hints = self.config.get("code_exchange_hints") or {}
        self.periodic_categories = list(
            self.config.get("periodic_report_categories") or []
        )
        self.title_include = list(self.config.get("title_include_keywords") or [])
        self.title_exclude = list(self.config.get("title_exclude_keywords") or [])
        self.correction_keywords = tuple(
            self.config.get("correction_title_keywords") or ("更正", "修订")
        )
        self.content_type = (self.config.get("headers") or {}).get(
            "content_type",
            "application/x-www-form-urlencoded; charset=UTF-8",
        )

    @staticmethod
    def _load_yaml(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    # ----- orgId / exchange -------------------------------------------------

    def load_stock_index(self, force: bool = False) -> dict[str, dict[str, Any]]:
        if self._stock_index is not None and not force:
            return self._stock_index
        resp = self.request("GET", self.stock_list_url)
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("stockList") or []
        index: dict[str, dict[str, Any]] = {}
        for row in rows:
            code = str(row.get("code") or "").strip()
            if code:
                index[code] = row
        self._stock_index = index
        logger.info("cninfo stock_list loaded: %s codes", len(index))
        return index

    def resolve_org_id(self, code: str) -> str:
        index = self.load_stock_index()
        row = index.get(code)
        if not row or not row.get("orgId"):
            raise KeyError(
                f"orgId not found for {code} in {self.stock_list_url} "
                "(do not invent gssz/gssh prefixes)"
            )
        return str(row["orgId"])

    def resolve_exchange(self, code: str, hint: Optional[str] = None) -> str:
        if hint:
            return hint.upper()
        for prefix, ex in self.code_exchange_hints.items():
            if code.startswith(str(prefix)):
                return str(ex)
        return "DEFAULT"

    def column_plate_for(self, exchange: str) -> tuple[str, str]:
        block = self.market_params.get(exchange) or self.market_params.get("DEFAULT") or {}
        column = (block.get("column") or "").strip()
        plate = (block.get("plate") or "").strip()
        if not column or not plate:
            raise ValueError(
                f"column/plate 待确认 for exchange={exchange}: {block!r}"
            )
        return column, plate

    # ----- list API ---------------------------------------------------------

    def _se_date(self, date_from: Optional[date], date_to: Optional[date]) -> str:
        if not date_from and not date_to:
            return self.query_defaults.get("seDate") or ""
        left = date_from.isoformat() if date_from else "1970-01-01"
        right = date_to.isoformat() if date_to else date.today().isoformat()
        return f"{left}~{right}"

    def _category_param(self, *, periodic_only: bool, category: Optional[str]) -> str:
        if category is not None:
            return category
        if not periodic_only:
            return self.query_defaults.get("category") or ""
        parts = [c if c.endswith(";") else f"{c};" for c in self.periodic_categories]
        return "".join(parts)

    def fetch_list(
        self,
        *,
        code: str,
        org_id: str,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        page_size: int = 30,
        exchange: Optional[str] = None,
        periodic_only: bool = True,
        category: Optional[str] = None,
        max_pages: Optional[int] = None,
        apply_title_filter: bool = True,
        **kwargs: Any,
    ) -> Iterable[AnnouncementListItem]:
        ex = self.resolve_exchange(code, exchange)
        column, plate = self.column_plate_for(ex)
        stock = f"{code},{org_id}"
        cat = self._category_param(periodic_only=periodic_only, category=category)
        se_date = self._se_date(date_from, date_to)

        page_num = 1
        pages_done = 0
        while True:
            form = {
                "stock": stock,
                "tabName": self.query_defaults.get("tabName", "fulltext"),
                "pageSize": str(page_size),
                "pageNum": str(page_num),
                "column": column,
                "plate": plate,
                "category": cat,
                "seDate": se_date,
                "searchkey": self.query_defaults.get("searchkey", ""),
                "secid": self.query_defaults.get("secid", ""),
                "sortName": self.query_defaults.get("sortName", ""),
                "sortType": self.query_defaults.get("sortType", ""),
                "isHLtitle": self.query_defaults.get("isHLtitle", "true"),
            }
            resp = self.request(
                "POST",
                self.query_url,
                headers={"Content-Type": self.content_type},
                data=form,
            )
            resp.raise_for_status()
            payload = resp.json()
            announcements = payload.get("announcements") or []
            has_more = bool(payload.get("hasMore"))
            total = payload.get("totalAnnouncement")
            logger.info(
                "cninfo query %s page=%s n=%s total=%s hasMore=%s column=%s plate=%s",
                code,
                page_num,
                len(announcements),
                total,
                has_more,
                column,
                plate,
            )
            if total == 0 and page_num == 1:
                logger.warning(
                    "cninfo returned 0 for %s with column=%s plate=%s "
                    "(check exchange mapping; do not silent-skip)",
                    code,
                    column,
                    plate,
                )

            for raw in announcements:
                item = self._normalize(raw, code=code, org_id=org_id)
                if apply_title_filter and not should_keep_title(
                    item.title,
                    include_keywords=self.title_include or None,
                    exclude_keywords=self.title_exclude or None,
                ):
                    continue
                yield item

            pages_done += 1
            if max_pages is not None and pages_done >= max_pages:
                break
            if not has_more or not announcements:
                break
            # Guard: if server re-returns the same page, stop
            if len(announcements) < page_size and not has_more:
                break
            page_num += 1

    def _normalize(
        self, raw: Mapping[str, Any], *, code: str, org_id: str
    ) -> AnnouncementListItem:
        ann_id = str(raw.get("announcementId") or "")
        title = str(raw.get("announcementTitle") or "")
        ts = raw.get("announcementTime")
        if isinstance(ts, (int, float)):
            pub = datetime.fromtimestamp(ts / 1000.0).date()
        else:
            pub = date.today()
        adjunct_url = raw.get("adjunctUrl") or ""
        adjunct_type = raw.get("adjunctType")
        type_code = raw.get("announcementType")
        original = (
            f"http://www.cninfo.com.cn/new/disclosure/detail"
            f"?stockCode={raw.get('secCode') or code}"
            f"&announcementId={ann_id}&orgId={raw.get('orgId') or org_id}"
        )
        return AnnouncementListItem(
            source_announcement_id=ann_id,
            title=title,
            publish_date=pub,
            original_url=original,
            file_relative_url=str(adjunct_url) if adjunct_url else None,
            file_type_hint=str(adjunct_type) if adjunct_type else None,
            source_type_code=str(type_code) if type_code else None,
            report_period=guess_report_period(title, pub.year),
            is_correction=is_correction_title(title, self.correction_keywords),
            sec_code=str(raw.get("secCode") or code),
            org_id=str(raw.get("orgId") or org_id),
            sec_name=str(raw.get("secName") or "") or None,
            raw=dict(raw),
        )

    # ----- end-to-end -------------------------------------------------------

    def run(
        self,
        companies: Sequence[Mapping[str, Any]],
        **kwargs: Any,
    ) -> CollectorRunStats:
        task_name = kwargs.get("task_name") or "cninfo_collect"
        date_from = kwargs.get("date_from")
        date_to = kwargs.get("date_to")
        page_size = int(kwargs.get("page_size") or self.query_defaults.get("pageSize") or 30)
        max_pages = kwargs.get("max_pages")
        periodic_only = bool(kwargs.get("periodic_only", True))
        apply_title_filter = bool(kwargs.get("apply_title_filter", True))

        started = utcnow()
        stats = CollectorRunStats()
        sync = SyncManager(
            self.db,
            self,
            market=self.market,
            static_base=self.static_base,
            correction_keywords=self.correction_keywords,
            download=self.download,
        )
        detail: dict[str, Any] = {"companies": []}

        self.load_stock_index()

        for cfg in companies:
            code = str(cfg["code"]).zfill(6) if str(cfg["code"]).isdigit() else str(cfg["code"])
            name = str(cfg.get("name") or code)
            exchange = cfg.get("exchange")
            company_detail: dict[str, Any] = {"code": code, "name": name}
            try:
                org_id = cfg.get("org_id") or self.resolve_org_id(code)
                ex = self.resolve_exchange(code, exchange)
                column, plate = self.column_plate_for(ex)
                company_detail.update(
                    {"org_id": org_id, "exchange": ex, "column": column, "plate": plate}
                )
                company = sync.ensure_company(
                    code=code,
                    name=name,
                    exchange=ex,
                    org_id=org_id,
                    source=self.source_name,
                )
                # Prefer Chinese short name from stock list when available
                row = (self._stock_index or {}).get(code) or {}
                if row.get("zwjc"):
                    company.name = str(row["zwjc"])

                local_new = local_skip = local_upd = local_fail = 0
                seen_ids: set[str] = set()
                for item in self.fetch_list(
                    code=code,
                    org_id=org_id,
                    date_from=date_from,
                    date_to=date_to,
                    page_size=page_size,
                    exchange=ex,
                    periodic_only=periodic_only,
                    max_pages=max_pages,
                    apply_title_filter=apply_title_filter,
                ):
                    if item.source_announcement_id in seen_ids:
                        continue
                    seen_ids.add(item.source_announcement_id)
                    stats.fetched += 1
                    action = sync.process_item(company, item, stats)
                    if action == "new":
                        local_new += 1
                    elif action == "skipped":
                        local_skip += 1
                    elif action == "updated":
                        local_upd += 1
                    elif action == "failed":
                        local_fail += 1
                    # Keep inventory visible to subsequent lookups within the company loop
                    if action in {"new", "updated"}:
                        self.db.flush()
                company_detail.update(
                    {
                        "new": local_new,
                        "skipped": local_skip,
                        "updated": local_upd,
                        "failed": local_fail,
                    }
                )
                self.db.commit()
            except Exception as exc:  # noqa: BLE001
                self.db.rollback()
                logger.exception("cninfo company failed %s", code)
                stats.failed += 1
                msg = f"{code}: {exc}"
                stats.errors.append(msg)
                company_detail["error"] = str(exc)
            detail["companies"].append(company_detail)

        sync.write_collection_log(
            task_name=task_name,
            source=self.source_name,
            started_at=started,
            stats=stats,
            companies_total=len(companies),
            detail=detail,
        )
        self.db.commit()
        return stats
