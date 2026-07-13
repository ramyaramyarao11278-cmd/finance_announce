"""
Smoke: Phase 2B corporate events ingest + incremental re-run.

Usage (project root):
  .venv\\Scripts\\python scripts\\smoke_events.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select

from collectors.events_collector import EventsCollector
from metrics.derive import derive_for_company
from storage.database import init_db, make_session_factory
from storage.models import Company, CorporateEvent, DerivedMetric, DividendEvent

SMOKE = [
    {"code": "601899", "name": "紫金矿业", "exchange": "SSE"},
    {"code": "002668", "name": "TCL智家", "exchange": "SZSE"},
]

# Expect at least these from probe (allotment may be 0 for both)
EXPECT_MIN = {
    "601899": {"dividend": 1, "seo": 1, "insider": 1, "pledge": 1},
    "002668": {"dividend": 0, "seo": 1, "insider": 1, "pledge": 0},
}


def main() -> int:
    engine = init_db()
    session = make_session_factory(engine)()
    print("DB:", engine.url)

    collector = EventsCollector(session)
    s1 = collector.run(
        SMOKE,
        task_name="smoke_events",
        block_start="2026-01-01",
        block_end="2026-07-13",
    )
    print(
        f"[events run1] fetched={s1.fetched} new={s1.new} "
        f"updated={s1.updated} skipped={s1.skipped} failed={s1.failed}"
    )
    if s1.errors:
        print("  errors:", "; ".join(s1.errors[:5]))

    s2 = collector.run(
        SMOKE,
        task_name="smoke_events_incr",
        block_start="2026-01-01",
        block_end="2026-07-13",
    )
    print(
        f"[events run2] fetched={s2.fetched} new={s2.new} "
        f"updated={s2.updated} skipped={s2.skipped} failed={s2.failed}"
    )

    ok = s1.failed == 0 and s2.failed == 0 and s2.new == 0
    print()
    for cfg in SMOKE:
        company = session.scalar(select(Company).where(Company.code == cfg["code"]))
        assert company is not None
        n_div = session.scalar(
            select(func.count()).select_from(DividendEvent).where(
                DividendEvent.company_id == company.id
            )
        )
        by_type = dict(
            session.execute(
                select(CorporateEvent.event_type, func.count())
                .where(CorporateEvent.company_id == company.id)
                .group_by(CorporateEvent.event_type)
            ).all()
        )
        print(f"== {cfg['code']} dividends={n_div} events={by_type}")
        exp = EXPECT_MIN[cfg["code"]]
        if n_div < exp["dividend"]:
            print(f"  FAIL dividend count {n_div} < {exp['dividend']}")
            ok = False
        for et, mn in exp.items():
            if et == "dividend":
                continue
            got = by_type.get(et, 0)
            if got < mn:
                print(f"  FAIL {et} count {got} < {mn}")
                ok = False

        d = derive_for_company(session, company)
        n_dy = session.scalar(
            select(func.count()).select_from(DerivedMetric).where(
                DerivedMetric.company_id == company.id,
                DerivedMetric.metric == "dividend_yield",
            )
        )
        print(f"  [derive] new={d['new']} dividend_yield_rows={n_dy}")

    print()
    print("SMOKE PASSED" if ok else "SMOKE FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
