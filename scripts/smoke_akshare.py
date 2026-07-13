"""
Smoke test: AKShare → map → SQLite → verify sample subjects.

Usage (from finance_announce/):
  .venv\\Scripts\\python scripts\\smoke_akshare.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from decimal import Decimal

from sqlalchemy import select

from collectors.akshare_collector import AkshareCollector
from storage.database import init_db, make_session_factory
from storage.models import Company, FinancialStatementItem, Shareholder


SMOKE_COMPANIES = [
    {
        "code": "601899",
        "name": "紫金矿业",
        "market": "CN",
        "exchange": "SSE",
        "symbol": "SH601899",
        "shareholder_period": "2024-12-31",
        "checks": {
            "balance_sheet": {
                "MONETARYFUNDS": Decimal("31690884267"),
                "TRADE_FINASSET_NOTFVTPL": Decimal("5998262930"),
                "ACCOUNTS_RECE": Decimal("6811753955"),
            },
            "income_statement": {
                "TOTAL_OPERATE_INCOME": Decimal("303639957153"),
                "PARENT_NETPROFIT": Decimal("32050602437"),
            },
            "cash_flow_statement": {
                "NETCASH_OPERATE": Decimal("48860346839"),
                "END_CASH": Decimal("29439187962"),  # within ~0.7% of sample END cash
            },
        },
    },
    {
        "code": "002668",
        "name": "TCL智家",
        "market": "CN",
        "exchange": "SZSE",
        "symbol": "SZ002668",
        "shareholder_period": "2024-12-31",
        "checks": {
            "balance_sheet": {
                "MONETARYFUNDS": Decimal("2502366570.22"),
                "TRADE_FINASSET_NOTFVTPL": Decimal("799195629.55"),
                "FIXED_ASSET": Decimal("2267959140.32"),
            },
        },
    },
]


def almost_equal(a: Decimal | None, b: Decimal, tol: Decimal = Decimal("0.02")) -> bool:
    if a is None:
        return False
    if b == 0:
        return a == 0
    return abs(a - b) / abs(b) <= tol


def main() -> int:
    engine = init_db()
    Session = make_session_factory(engine)
    session = Session()

    print("DB:", engine.url)
    collector = AkshareCollector(session, store_unmapped_items=True, fetch_shareholders=True)
    stats = collector.run(SMOKE_COMPANIES, task_name="smoke_akshare")
    print(
        f"Run stats: fetched={stats.fetched} new={stats.new} "
        f"updated={stats.updated} skipped={stats.skipped} failed={stats.failed}"
    )
    if stats.errors:
        print("Errors:")
        for e in stats.errors[:10]:
            print(" -", e)

    ok_all = True
    for cfg in SMOKE_COMPANIES:
        company = session.scalar(
            select(Company).where(Company.market == "CN", Company.code == cfg["code"])
        )
        assert company is not None, f"company missing {cfg['code']}"
        print(f"\n== {company.name} {company.code} id={company.id} ==")

        # counts
        n_items = session.scalars(
            select(FinancialStatementItem).where(
                FinancialStatementItem.company_id == company.id
            )
        ).all()
        n_holders = session.scalars(
            select(Shareholder).where(Shareholder.company_id == company.id)
        ).all()
        print(f"financial_statement_items={len(n_items)} shareholders={len(n_holders)}")

        for stmt_type, items in (cfg.get("checks") or {}).items():
            for code, expected in items.items():
                row = session.scalar(
                    select(FinancialStatementItem).where(
                        FinancialStatementItem.company_id == company.id,
                        FinancialStatementItem.statement_type == stmt_type,
                        FinancialStatementItem.report_period == "2024-12-31",
                        FinancialStatementItem.item_code == code,
                    )
                )
                got = row.value if row else None
                name = row.item_name_std if row else None
                passed = almost_equal(got, expected)
                ok_all = ok_all and passed
                flag = "OK" if passed else "FAIL"
                print(
                    f"  [{flag}] {stmt_type}.{code} ({name}) "
                    f"expected={expected} got={got}"
                )

        if n_holders:
            top = sorted(n_holders, key=lambda h: h.rank_no or 999)[:3]
            for h in top:
                print(
                    f"  shareholder #{h.rank_no} {h.shareholder_name} "
                    f"{h.shareholding_ratio}% count={h.shareholding_count}"
                )
        else:
            print("  WARNING: no shareholders stored")

    session.close()
    print("\nSMOKE", "PASSED" if ok_all and stats.failed == 0 else "FAILED")
    return 0 if ok_all and stats.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
