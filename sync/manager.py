"""
Incremental sync for announcement collectors.

Lookup key: (source, source_announcement_id)
- exists → skip
- new → download + insert
- correction (title keywords) → soft-history via is_current / version_no / corrects_of_id
"""

from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy.orm import Session

from cleaning.rules import (
    is_correction_title,
    map_type_code,
    strip_correction_noise,
)
from collectors.base import AnnouncementListItem, BaseCollector, CollectorRunStats
from storage.models import Announcement, CollectionLog, Company
from storage.repositories import (
    find_correction_target,
    get_announcement_by_source_id,
    get_or_create_announcement_type,
    get_or_create_company,
    utcnow,
)

logger = logging.getLogger(__name__)


class SyncManager:
    """Persist list items with incremental skip / soft correction history."""

    def __init__(
        self,
        session: Session,
        collector: BaseCollector,
        *,
        market: str = "CN",
        static_base: str,
        correction_keywords: tuple[str, ...] = ("更正", "修订"),
        download: bool = True,
    ) -> None:
        self.session = session
        self.collector = collector
        self.market = market
        self.static_base = static_base
        self.correction_keywords = correction_keywords
        self.download = download

    def ensure_company(
        self,
        *,
        code: str,
        name: str,
        exchange: Optional[str],
        org_id: Optional[str],
        source: str,
    ) -> Company:
        company, _ = get_or_create_company(
            self.session,
            market=self.market,
            code=code,
            name=name or code,
            exchange=exchange,
            source=source,
            source_org_id=org_id,
        )
        return company

    def process_item(
        self,
        company: Company,
        item: AnnouncementListItem,
        stats: CollectorRunStats,
    ) -> str:
        """
        Returns action: 'new' | 'updated' | 'skipped' | 'failed'
        """
        existing = get_announcement_by_source_id(
            self.session,
            source=self.collector.source_name,
            source_announcement_id=item.source_announcement_id,
        )
        if existing is not None:
            stats.skipped += 1
            return "skipped"

        is_corr = item.is_correction or is_correction_title(
            item.title, self.correction_keywords
        )
        type_code, type_name, primary_src = map_type_code(item.source_type_code)
        ann_type = get_or_create_announcement_type(
            self.session,
            source=self.collector.source_name,
            code=type_code,
            name_zh=type_name,
            source_type_code=primary_src,
        )

        corrects_of_id = None
        version_no = 1
        if is_corr:
            target = find_correction_target(
                self.session,
                company_id=company.id,
                title=item.title,
                report_period=item.report_period,
                normalize_title=strip_correction_noise,
            )
            if target is not None:
                target.is_current = False
                corrects_of_id = target.id
                version_no = (target.version_no or 1) + 1

        file_path = None
        file_format = None
        content_hash = None
        if self.download and item.file_relative_url:
            try:
                file_url = self.collector.build_static_url(
                    self.static_base, item.file_relative_url
                )
                dl = self.collector.download_and_archive(
                    file_url=file_url,
                    market=company.market,
                    code=company.code,
                    publish_date=item.publish_date,
                    source_announcement_id=item.source_announcement_id,
                    version_no=version_no,
                    file_type_hint=item.file_type_hint,
                    relative_url=item.file_relative_url,
                )
                file_path = dl.file_path
                file_format = dl.file_format
                content_hash = dl.content_hash
            except Exception as exc:  # noqa: BLE001 — count + continue
                logger.exception(
                    "download failed %s: %s", item.source_announcement_id, exc
                )
                stats.failed += 1
                stats.errors.append(
                    f"{company.code}:{item.source_announcement_id}: {exc}"
                )
                return "failed"

        now = utcnow()
        row = Announcement(
            company_id=company.id,
            source=self.collector.source_name,
            source_announcement_id=item.source_announcement_id,
            title=item.title,
            announcement_type_id=ann_type.id,
            publish_date=item.publish_date,
            report_period=item.report_period,
            original_url=item.original_url,
            file_path=file_path,
            file_format=file_format,
            is_correction=is_corr,
            version_no=version_no,
            corrects_of_id=corrects_of_id,
            is_current=True,
            content_hash=content_hash,
            last_synced_at=now,
            missing_fields=[],
        )
        self.session.add(row)
        if is_corr and corrects_of_id:
            stats.updated += 1
            return "updated"
        stats.new += 1
        return "new"

    def write_collection_log(
        self,
        *,
        task_name: str,
        source: str,
        started_at,
        stats: CollectorRunStats,
        companies_total: int,
        detail: Optional[dict] = None,
    ) -> CollectionLog:
        finished = utcnow()
        if stats.failed and (stats.new or stats.skipped or stats.updated):
            status = "partial"
        elif stats.failed and not (stats.new or stats.skipped or stats.updated):
            status = "failed"
        else:
            status = "success"
        log = CollectionLog(
            task_name=task_name,
            source=source,
            started_at=started_at,
            finished_at=finished,
            status=status,
            companies_total=companies_total,
            fetched_count=stats.fetched,
            new_count=stats.new,
            updated_count=stats.updated,
            skipped_count=stats.skipped,
            failed_count=stats.failed,
            error_summary="; ".join(stats.errors[:20]) if stats.errors else None,
            detail_json=detail,
        )
        self.session.add(log)
        return log
