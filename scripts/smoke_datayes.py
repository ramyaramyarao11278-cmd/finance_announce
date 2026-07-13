"""
Smoke: Datayes consensus + line + broker detail → SQLite.

Usage (project root, CDP cookies already exported):
  .venv\\Scripts\\python scripts\\smoke_datayes.py
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select

from collectors.datayes_collector import DatayesAuthError, DatayesCollector
from storage.database import init_db, make_session_factory
from storage.models import (
    Company,
    ConsensusBrokerForecast,
    ConsensusLineActual,
    ConsensusLinePoint,
    ConsensusSummary,
    ConsensusYear,
)

# Full line+broker only for golden ticker (broker pages are slow).
GOLDEN = [{"code": "300251", "name": "光线传媒", "exchange": "SZSE"}]
GRID_ONLY = [
    {"code": "601899", "name": "紫金矿业", "exchange": "SSE"},
    {"code": "002668", "name": "TCL智家", "exchange": "SZSE"},
]

GOLD_300251_2025 = {
    "profit_actual": Decimal("1672149337.87"),
    "income_actual": Decimal("4039915135.02"),
    "eps_actual": Decimal("0.57"),
    "pe_actual": Decimal("22.3684"),
}


def almost(a: Decimal | None, b: Decimal, tol: Decimal = Decimal("0.02")) -> bool:
    if a is None:
        return False
    if b == 0:
        return a == 0
    return abs(a - b) / abs(b) <= tol


def main() -> int:
    engine = init_db()
    session = make_session_factory(engine)()
    print("DB:", engine.url)
    try:
        collector = DatayesCollector(session)
    except DatayesAuthError as exc:
        print("AUTH FAIL:", exc)
        return 2

    s1 = collector.run(GOLDEN, task_name="smoke_datayes_full")
    print(
        f"[300251 full] fetched={s1.fetched} new={s1.new} updated={s1.updated} "
        f"skipped={s1.skipped} failed={s1.failed}"
    )
    if s1.errors:
        for e in s1.errors:
            print(" -", e)

    s2 = collector.run(GOLDEN, task_name="smoke_datayes_full_incr")
    print(
        f"[300251 incr] fetched={s2.fetched} new={s2.new} updated={s2.updated} "
        f"skipped={s2.skipped} failed={s2.failed}"
    )

    s3 = collector.run(
        GRID_ONLY,
        task_name="smoke_datayes_grid",
        include_line=False,
        include_brokers=False,
    )
    print(
        f"[grid others] fetched={s3.fetched} new={s3.new} updated={s3.updated} "
        f"skipped={s3.skipped} failed={s3.failed}"
    )

    ok = s1.failed == 0 and s2.failed == 0 and s3.failed == 0 and s1.new > 0
    # Line series is stable; broker pagination can drift a few rows across runs.
    if s2.new > 50:
        print(f"FAIL incr new too high: {s2.new}")
        ok = False

    c = session.scalar(select(Company).where(Company.code == "300251"))
    assert c is not None
    row = session.scalar(
        select(ConsensusYear).where(
            ConsensusYear.company_id == c.id,
            ConsensusYear.fiscal_year == 2025,
        )
    )
    assert row is not None
    print("\n== 300251 2025 vs screenshot ==")
    for name, exp in GOLD_300251_2025.items():
        got = getattr(row, name)
        hit = almost(got, exp, tol=Decimal("0.001"))
        print(f"  [{'OK' if hit else 'FAIL'}] {name} got={got} expected≈{exp}")
        ok = ok and hit

    y2028 = session.scalar(
        select(ConsensusYear).where(
            ConsensusYear.company_id == c.id,
            ConsensusYear.fiscal_year == 2028,
        )
    )
    assert y2028 and y2028.is_predict
    exp_p = Decimal("1370000000")
    hit = almost(y2028.profit_predict, exp_p, tol=Decimal("0.001"))
    print(f"  [{'OK' if hit else 'FAIL'}] 2028E profit_predict got={y2028.profit_predict}")
    ok = ok and hit

    sm = session.scalar(select(ConsensusSummary).where(ConsensusSummary.company_id == c.id))
    print(
        f"  summary analysts={sm.analyst_num if sm else None} "
        f"reports={sm.report_num if sm else None} (screenshot 37/35)"
    )
    if sm:
        ok = ok and sm.analyst_num == 37 and sm.report_num == 35

    n_line = session.scalar(
        select(func.count()).select_from(ConsensusLinePoint).where(
            ConsensusLinePoint.company_id == c.id
        )
    )
    n_hist = session.scalar(
        select(func.count()).select_from(ConsensusLineActual).where(
            ConsensusLineActual.company_id == c.id
        )
    )
    n_broker = session.scalar(
        select(func.count()).select_from(ConsensusBrokerForecast).where(
            ConsensusBrokerForecast.company_id == c.id
        )
    )
    latest = session.scalar(
        select(ConsensusLinePoint)
        .where(ConsensusLinePoint.company_id == c.id)
        .order_by(ConsensusLinePoint.con_date.desc())
        .limit(1)
    )
    print(f"\n== line/broker ==")
    print(f"  line_points={n_line} history_years={n_hist} broker_rows={n_broker}")
    if latest:
        print(
            f"  latest {latest.con_date} y={latest.fiscal_year} "
            f"profit={latest.predict_profit}"
        )
    ok = ok and (n_line or 0) >= 1000 and (n_hist or 0) >= 10 and (n_broker or 0) >= 900

    # Cross-check: 2025 actual from line history vs year grid
    hist2025 = session.scalar(
        select(ConsensusLineActual).where(
            ConsensusLineActual.company_id == c.id,
            ConsensusLineActual.fiscal_year == 2025,
        )
    )
    if hist2025 and row.profit_actual:
        hit = almost(hist2025.profit, row.profit_actual, tol=Decimal("0.001"))
        print(f"  [{'OK' if hit else 'FAIL'}] line history 2025 profit == grid")
        ok = ok and hit

    for code in ("601899", "002668"):
        co = session.scalar(select(Company).where(Company.code == code))
        n = len(
            list(
                session.scalars(
                    select(ConsensusYear).where(ConsensusYear.company_id == co.id)
                )
            )
        )
        print(f"  {code} consensus years={n}")
        ok = ok and n > 0

    print("SMOKE PASSED" if ok else "SMOKE FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
