"""
Smoke: Datayes 主营构成 (getMainComposition) → main_compositions.

Usage:
  .venv\\Scripts\\python scripts\\smoke_main_composition.py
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
from storage.models import Company, MainComposition

SMOKE = [
    {"code": "000651", "name": "格力电器", "exchange": "SZSE"},
    {"code": "601899", "name": "紫金矿业", "exchange": "SSE"},
]

# HAR sample 格力 2025 年报 · 行业「制造业」revenue
GOLD_REV = Decimal("153781972343.46")


def almost(a: Decimal | None, b: Decimal, tol: Decimal = Decimal("0.001")) -> bool:
    if a is None:
        return False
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

    s1 = collector.run(
        SMOKE,
        task_name="smoke_main_composition",
        include_line=False,
        include_brokers=False,
        include_composition=True,
    )
    print(
        f"[run1] fetched={s1.fetched} new={s1.new} updated={s1.updated} "
        f"skipped={s1.skipped} failed={s1.failed}"
    )
    if s1.errors:
        for e in s1.errors:
            print(" -", e)

    s2 = collector.run(
        SMOKE,
        task_name="smoke_main_composition_incr",
        include_line=False,
        include_brokers=False,
        include_composition=True,
    )
    print(
        f"[run2] fetched={s2.fetched} new={s2.new} updated={s2.updated} "
        f"skipped={s2.skipped} failed={s2.failed}"
    )

    ok = s1.failed == 0 and s2.failed == 0 and s1.new > 0 and s2.new < 20

    for cfg in SMOKE:
        co = session.scalar(select(Company).where(Company.code == cfg["code"]))
        assert co is not None
        by_class = dict(
            session.execute(
                select(MainComposition.classification, func.count())
                .where(MainComposition.company_id == co.id)
                .group_by(MainComposition.classification)
            ).all()
        )
        print(f"== {cfg['code']} compositions={by_class}")
        ok = ok and sum(by_class.values()) > 0

    # Golden: 格力 制造业 2025 revenue
    gree = session.scalar(select(Company).where(Company.code == "000651"))
    row = session.scalar(
        select(MainComposition).where(
            MainComposition.company_id == gree.id,
            MainComposition.end_date == "2025-12-31",
            MainComposition.classification_cd == 1,
            MainComposition.item_name == "制造业",
            MainComposition.report_type == "A",
        )
    )
    if row is None:
        print("FAIL: missing 格力 制造业 2025-12-31")
        ok = False
    else:
        hit = almost(row.revenue, GOLD_REV)
        print(
            f"  [{'OK' if hit else 'FAIL'}] 制造业 revenue={row.revenue} "
            f"pct={row.revenue_pct} margin={row.gross_margin}"
        )
        ok = ok and hit

    print("SMOKE PASSED" if ok else "SMOKE FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
