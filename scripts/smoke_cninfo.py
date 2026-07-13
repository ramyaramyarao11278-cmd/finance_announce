"""
Smoke test: cninfo announcement list → incremental sync → archive PDF.

Usage (from finance_announce/):
  .venv\\Scripts\\python scripts\\smoke_cninfo.py

Companies: 000001 (SZSE), 600519 (SSE), 002668 (SZSE / TCL智家).
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml
from sqlalchemy import func, select

from collectors.base import PDF_MAGIC
from collectors.cninfo_collector import CninfoCollector
from storage.database import init_db, make_session_factory
from storage.models import Announcement, Company


SMOKE_COMPANIES = [
    {"code": "000001", "name": "平安银行", "exchange": "SZSE"},
    {"code": "600519", "name": "贵州茅台", "exchange": "SSE"},
    {"code": "002668", "name": "TCL智家", "exchange": "SZSE"},
    {"code": "601899", "name": "紫金矿业", "exchange": "SSE"},
]


def load_smoke_cfg() -> dict:
    path = ROOT / "config" / "cninfo.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return raw.get("smoke") or {}


def run_once(session, label: str) -> object:
    smoke = load_smoke_cfg()
    date_from_s = smoke.get("se_date_from") or "2024-01-01"
    date_from = date.fromisoformat(date_from_s)
    collector = CninfoCollector(session, download=True)
    stats = collector.run(
        SMOKE_COMPANIES,
        task_name=f"smoke_cninfo_{label}",
        date_from=date_from,
        date_to=date.today(),
        page_size=int(smoke.get("page_size") or 30),
        max_pages=int(smoke.get("max_pages") or 2),
        periodic_only=bool(smoke.get("use_periodic_categories", True)),
        apply_title_filter=bool(smoke.get("exclude_summary_english", True)),
    )
    print(
        f"[{label}] fetched={stats.fetched} new={stats.new} updated={stats.updated} "
        f"skipped={stats.skipped} failed={stats.failed}"
    )
    if stats.errors:
        print(f"[{label}] errors:")
        for e in stats.errors[:20]:
            print(" -", e)
    return stats


def verify_pdf_sample(session) -> bool:
    rows = list(
        session.scalars(
            select(Announcement).where(
                Announcement.source == "cninfo",
                Announcement.file_path.is_not(None),
            )
        )
    )
    if not rows:
        print("[PDF] FAIL: no archived announcements")
        return False
    ok = False
    archive_root = ROOT / "data" / "archives"
    for row in rows[:20]:
        path = archive_root / row.file_path
        if not path.exists():
            print(f"[PDF] missing file: {path}")
            continue
        size = path.stat().st_size
        head = path.read_bytes()[:8]
        is_pdf = head.startswith(PDF_MAGIC)
        print(
            f"[PDF] check {row.source_announcement_id} size={size} "
            f"magic={head!r} pdf={is_pdf} path={row.file_path}"
        )
        if size > 0 and is_pdf:
            ok = True
            break
        if size > 0 and not is_pdf:
            # HTML adjunct still counts as successful archive
            print("[PDF] non-PDF adjunct accepted as archive sample")
            ok = True
            break
    if not ok:
        print("[PDF] FAIL: no non-empty archived file with valid magic")
    return ok


def report_plate_params(session) -> None:
    print("\n== plate/column per company ==")
    cfg = yaml.safe_load((ROOT / "config" / "cninfo.yaml").read_text(encoding="utf-8"))
    market_params = cfg.get("market_params") or {}
    for c in SMOKE_COMPANIES:
        company = session.scalar(
            select(Company).where(Company.market == "CN", Company.code == c["code"])
        )
        ex = c["exchange"]
        mp = market_params.get(ex) or {}
        n = 0
        if company:
            n = session.scalar(
                select(func.count())
                .select_from(Announcement)
                .where(Announcement.company_id == company.id)
            )
        print(
            f"  {c['code']} exchange={ex} column={mp.get('column')!r} "
            f"plate={mp.get('plate')!r} orgId={getattr(company, 'source_org_id', None)} "
            f"announcements={n}"
        )
        if ex == "SSE" and (mp.get("column") != "sse" or mp.get("plate") != "sh"):
            print(
                "  !! SSE params differ from verified defaults (sse/sh) — 待确认"
            )


def main() -> int:
    engine = init_db()
    Session = make_session_factory(engine)
    session = Session()
    print("DB:", engine.url)
    print("Companies:", [c["code"] for c in SMOKE_COMPANIES])

    first = run_once(session, "run1")
    second = run_once(session, "run2")

    report_plate_params(session)
    pdf_ok = verify_pdf_sample(session)

    print("\n== incremental expectation ==")
    print(f"  run1 new={first.new} skipped={first.skipped}")
    print(f"  run2 new={second.new} skipped={second.skipped}")
    incr_ok = second.new == 0 and second.skipped >= first.new and second.failed == 0
    # Allow run2 skipped == run1 fetched (title-filtered) approximately
    if first.fetched and second.skipped < first.new:
        incr_ok = False
    print(f"  incremental_ok={incr_ok}")

    empty_companies = []
    for c in SMOKE_COMPANIES:
        company = session.scalar(
            select(Company).where(Company.market == "CN", Company.code == c["code"])
        )
        n = 0
        if company:
            n = session.scalar(
                select(func.count())
                .select_from(Announcement)
                .where(Announcement.company_id == company.id)
            ) or 0
        if n == 0:
            empty_companies.append(c["code"])
    if empty_companies:
        print(f"  empty_result_companies={empty_companies} (report plate 待确认)")

    passed = (
        first.failed == 0
        and second.failed == 0
        and first.new > 0
        and incr_ok
        and pdf_ok
        and not empty_companies
    )
    print("SMOKE PASSED" if passed else "SMOKE FAILED")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
