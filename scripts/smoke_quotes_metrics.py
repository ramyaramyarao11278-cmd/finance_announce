"""
Smoke: quotes ingest → derive engine → validate vs Eastmoney published history.

Usage (project root):
  .venv\\Scripts\\python scripts\\smoke_quotes_metrics.py
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select

from collectors.quotes_collector import QuotesCollector
from metrics.derive import derive_for_company
from storage.database import init_db, make_session_factory
from storage.models import Company, DailyQuote, DerivedMetric

SMOKE = [
    {"code": "601899", "name": "紫金矿业", "exchange": "SSE"},
    {"code": "002668", "name": "TCL智家", "exchange": "SZSE"},
]

SRC_COL = {"pe_ttm": "src_pe_ttm", "pb": "src_pb", "ps_ttm": "src_ps_ttm", "market_cap": "src_total_mv"}


def main() -> int:
    engine = init_db()
    session = make_session_factory(engine)()
    print("DB:", engine.url)

    collector = QuotesCollector(session)
    s1 = collector.run(SMOKE, task_name="smoke_quotes")
    print(f"[quotes run1] fetched={s1.fetched} new={s1.new} updated={s1.updated} skipped={s1.skipped} failed={s1.failed}")
    s2 = collector.run(SMOKE, task_name="smoke_quotes_incr")
    print(f"[quotes run2] fetched={s2.fetched} new={s2.new} updated={s2.updated} skipped={s2.skipped} failed={s2.failed}")
    ok = s1.failed == 0 and s2.failed == 0 and s2.new == 0

    print()
    overall_ok = ok
    for cfg in SMOKE:
        company = session.scalar(select(Company).where(Company.code == cfg["code"]))
        d = derive_for_company(session, company)
        print(f"[derive {cfg['code']}] quotes={d['quotes']} new={d['new']} skipped={d['skipped']}")
        d2 = derive_for_company(session, company)
        print(f"[derive incr {cfg['code']}] new={d2['new']} (expect 0)")
        overall_ok = overall_ok and d2["new"] == 0

        # Validation vs source-published series
        print(f"== {cfg['code']} derived vs EM published ==")
        for metric, src_col in SRC_COL.items():
            rows = session.execute(
                select(DerivedMetric.trade_date, DerivedMetric.value, getattr(DailyQuote, src_col))
                .join(
                    DailyQuote,
                    (DailyQuote.company_id == DerivedMetric.company_id)
                    & (DailyQuote.trade_date == DerivedMetric.trade_date),
                )
                .where(
                    DerivedMetric.company_id == company.id,
                    DerivedMetric.metric == metric,
                    getattr(DailyQuote, src_col).is_not(None),
                )
            ).all()
            if not rows:
                print(f"  {metric}: no comparable rows")
                continue
            errs = []
            for _d, ours, src in rows:
                if ours is None or src in (None, 0):
                    continue
                errs.append(abs(float(ours) - float(src)) / abs(float(src)))
            if not errs:
                print(f"  {metric}: no valid pairs")
                continue
            errs.sort()
            n = len(errs)
            med = errs[n // 2]
            p90 = errs[int(n * 0.9)]
            within2 = sum(1 for e in errs if e <= 0.02) / n
            print(
                f"  {metric}: n={n} median={med*100:.3f}% p90={p90*100:.3f}% "
                f"within2%={within2*100:.1f}%"
            )
            # pass bar: median <1%, at least 85% of days within 2%
            if not (med < 0.01 and within2 >= 0.85):
                print(f"  !! {metric} exceeds tolerance")
                overall_ok = False
        print()

    n_q = session.scalar(select(func.count()).select_from(DailyQuote))
    n_m = session.scalar(select(func.count()).select_from(DerivedMetric))
    print(f"totals: daily_quotes={n_q} derived_metrics={n_m}")
    print("SMOKE PASSED" if overall_ok else "SMOKE FAILED")
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
