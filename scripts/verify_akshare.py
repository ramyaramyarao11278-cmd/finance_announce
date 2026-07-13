"""
Verify whether AKShare Eastmoney financial statement APIs can cover
customer sample Excel sheets (三大报表 + 补充明细).

Usage (from finance_announce/):
  .venv\\Scripts\\python scripts\\verify_akshare.py
"""

from __future__ import annotations

import json
import re
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import akshare as ak
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "verify"
SAMPLES_DIR = ROOT / "samples"
REPORT_PATH = ROOT / "scripts" / "verify_report.md"
MAPPING_PATH = ROOT / "config" / "field_mappings_akshare.yaml"

# Customer sample target subjects
BALANCE_SUBJECTS = [
    "货币资金",
    "交易性金融资产",
    "应收账款",
    "存货",
    "固定资产",
    "无形资产",
    "商誉",
    "短期借款",
    "应付账款",
    "未分配利润",
]
PROFIT_SUBJECTS = [
    "营业总收入",
    "营业成本",
    "净利润",
    "归属于母公司股东的净利润",
    "基本每股收益",
]
CASH_SUBJECTS = [
    "经营活动产生的现金流量净额",
    "投资活动产生的现金流量净额",
    "筹资活动产生的现金流量净额",
    "期末现金及现金等价物余额",
]

STOCKS = [
    {"name": "贵州茅台", "symbol": "SH600519", "sample": None},
    {"name": "紫金矿业", "symbol": "SH601899", "sample": "紫金矿业年报.xlsx"},
    # Resolved via stock list / common knowledge: TCL智家 = 000921
    {"name": "TCL智家", "symbol": "SZ000921", "sample": "TCL智家年报.xlsx"},
]


def parse_number(val: Any) -> Optional[float]:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("，", "")
    if not s or s.lower() in {"nan", "none", "-"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def find_sample_file(name_substr: str) -> Optional[Path]:
    if SAMPLES_DIR.exists():
        for p in SAMPLES_DIR.glob("*.xlsx"):
            if name_substr.replace(".xlsx", "") in p.name:
                return p
    dl = Path.home() / "Downloads"
    for p in sorted(dl.glob("*.xlsx"), key=lambda x: x.stat().st_mtime, reverse=True):
        if name_substr.replace(".xlsx", "") in p.name:
            return p
    return None


def load_sample_sheet(path: Path, sheet: str) -> pd.DataFrame:
    return pd.read_excel(path, sheet_name=sheet, header=None)


def sample_value(df: pd.DataFrame, subject: str, period_hint: str = "2024") -> tuple[Any, Any]:
    """Return (period_label, value) for subject matching period_hint in header."""
    header = [str(x) if pd.notna(x) else "" for x in df.iloc[0].tolist()]
    col = None
    for i, h in enumerate(header):
        if i == 0:
            continue
        if period_hint in h.replace(" ", ""):
            col = i
            break
    if col is None and len(header) > 1:
        col = 1  # first data column
    for _, row in df.iterrows():
        name = str(row.iloc[0]).strip() if pd.notna(row.iloc[0]) else ""
        if name == subject or subject in name:
            return header[col], row.iloc[col]
    return None, None


def call_report(fn_name: str, symbol: str, use_cache: bool = True) -> dict[str, Any]:
    result: dict[str, Any] = {
        "fn": fn_name,
        "symbol": symbol,
        "ok": False,
        "error": None,
        "rows": 0,
        "cols": 0,
        "columns": [],
        "period_col": None,
        "periods": [],
        "earliest": None,
        "latest": None,
        "has_quarter": False,
        "has_annual_only_hint": None,
        "from_cache": False,
    }
    out = OUT_DIR / f"{symbol}_{fn_name}.csv"
    try:
        df = None
        if use_cache and out.exists() and out.stat().st_size > 0:
            df = pd.read_csv(out)
            result["from_cache"] = True
        else:
            fn = getattr(ak, fn_name)
            df = fn(symbol=symbol)
            if df is not None and not df.empty:
                df.to_csv(out, index=False, encoding="utf-8-sig")
        if df is None or df.empty:
            result["error"] = "empty dataframe"
            return result
        result["ok"] = True
        result["rows"] = int(df.shape[0])
        result["cols"] = int(df.shape[1])
        result["columns"] = [str(c) for c in df.columns.tolist()]
        period_candidates = [
            c
            for c in df.columns
            if any(k in str(c) for k in ("REPORT_DATE", "报告日", "报告期"))
        ]
        period_col = period_candidates[0] if period_candidates else df.columns[0]
        result["period_col"] = str(period_col)
        periods = pd.to_datetime(df[period_col], errors="coerce").dropna()
        if not periods.empty:
            result["earliest"] = str(periods.min().date())
            result["latest"] = str(periods.max().date())
            result["periods"] = sorted({str(p.date()) for p in periods})
            months = {p.month for p in periods}
            result["has_quarter"] = bool(months - {12})
            result["has_annual_only_hint"] = months <= {12}
        result["csv"] = str(out.relative_to(ROOT))
        result["_df"] = df
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["traceback"] = traceback.format_exc()
        return result


def fuzzy_find_columns(columns: list[str], subject: str) -> list[str]:
    """Find AKShare columns that may map to a Chinese subject name."""
    # Known Eastmoney SECUCODE style English names
    aliases = {
        "货币资金": ["货币资金", "MONETARYFUNDS", "MONETARY_FUNDS"],
        "交易性金融资产": ["交易性金融资产", "TRADE_FINASSET", "TRADEFINASSET"],
        "应收账款": ["应收账款", "ACCOUNTS_RECE", "ACCOUNTSRECE"],
        "存货": ["存货", "INVENTORY"],
        "固定资产": ["固定资产", "FIXED_ASSET", "FIXEDASSET"],
        "无形资产": ["无形资产", "INTANGIBLE_ASSET", "INTANGIBLEASSET"],
        "商誉": ["商誉", "GOODWILL"],
        "短期借款": ["短期借款", "SHORT_LOAN", "SHORTLOAN"],
        "应付账款": ["应付账款", "ACCOUNTS_PAYABLE", "ACCOUNTSPAYABLE"],
        # Eastmoney typo observed in live data: UNASSIGN_RPOFIT
        "未分配利润": ["未分配利润", "UNASSIGN_RPOFIT", "UNASSIGNED_PROFIT", "UNASSIGNRPOFIT"],
        "营业总收入": ["营业总收入", "TOTAL_OPERATE_INCOME", "TOTALOPERATEREVE", "OPERATE_INCOME"],
        "营业成本": ["营业成本", "OPERATE_COST", "OPERATEEXP", "OPERATE_EXPENSE"],
        "净利润": ["净利润", "NETPROFIT", "NET_PROFIT"],
        "归属于母公司股东的净利润": [
            "归属于母公司股东的净利润",
            "PARENT_NETPROFIT",
            "PARENTNETPROFIT",
            "归属母公司所有者净利润",
            "归母净利润",
        ],
        "基本每股收益": ["基本每股收益", "BASIC_EPS", "BASICEPS", "EPSBASIC"],
        "经营活动产生的现金流量净额": [
            "经营活动产生的现金流量净额",
            "NETCASH_OPERATE",
            "NETCASHOPERATE",
            "经营现金流量净额",
        ],
        "投资活动产生的现金流量净额": [
            "投资活动产生的现金流量净额",
            "NETCASH_INVEST",
            "NETCASHINVEST",
        ],
        "筹资活动产生的现金流量净额": [
            "筹资活动产生的现金流量净额",
            "NETCASH_FINANCE",
            "NETCASHFINANCE",
        ],
        "期末现金及现金等价物余额": [
            "期末现金及现金等价物余额",
            "END_CASH_EQUIVALENTS",
            "END_CASH",
            "ENDBALANCASH",
            "CASH_CASH_EQU_END_PERIOD",
        ],
    }
    keys = aliases.get(subject, [subject])
    hits: list[str] = []
    # 1) exact match first (ignore _YOY variants)
    colset = {str(c): str(c) for c in columns}
    for k in keys:
        if k in colset and not str(k).endswith("_YOY"):
            hits.append(k)
        # case-insensitive exact
        for c in columns:
            if str(c).upper() == k.upper() and not str(c).endswith("_YOY"):
                hits.append(str(c))
    # 2) fuzzy contains
    for col in columns:
        if str(col).endswith("_YOY"):
            continue
        cu = str(col).upper().replace("_", "")
        cl = str(col)
        for k in keys:
            ku = k.upper().replace("_", "")
            if k == cl or ku == cu or (len(ku) >= 5 and ku in cu):
                hits.append(str(col))
                break
    seen: set[str] = set()
    out: list[str] = []
    for h in hits:
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def pick_report_row(df: pd.DataFrame, period_col: str, year: int = 2024, prefer_annual: bool = True):
    periods = pd.to_datetime(df[period_col], errors="coerce")
    mask = periods.dt.year == year
    sub = df.loc[mask].copy()
    if sub.empty:
        return None, None
    sub["_p"] = pd.to_datetime(sub[period_col], errors="coerce")
    if prefer_annual:
        annual = sub[sub["_p"].dt.month == 12]
        if not annual.empty:
            row = annual.sort_values("_p").iloc[-1]
            return row, str(row["_p"].date())
    row = sub.sort_values("_p").iloc[-1]
    return row, str(row["_p"].date())


def compare_value(sample_num: Optional[float], ak_num: Optional[float]) -> dict[str, Any]:
    if sample_num is None or ak_num is None:
        return {"match": False, "reason": "missing value", "ratio": None}
    if sample_num == 0 and ak_num == 0:
        return {"match": True, "reason": "both zero", "ratio": 1.0}
    # allow unit mistakes: yuan vs 万元 vs 亿元
    for scale, label in ((1, "元"), (1e4, "万元"), (1e8, "亿元")):
        scaled = ak_num * scale
        # also try ak already in yuan vs sample
        if abs(sample_num) > 0:
            rel = abs(scaled - sample_num) / abs(sample_num)
            if rel < 0.02:  # 2%
                return {
                    "match": True,
                    "reason": f"match within 2% if AKShare unit treated as {label} (scale={scale})",
                    "ratio": scaled / sample_num,
                    "rel_error": rel,
                }
    # direct
    rel = abs(ak_num - sample_num) / max(abs(sample_num), 1e-9)
    return {
        "match": rel < 0.02,
        "reason": "direct compare",
        "ratio": ak_num / sample_num if sample_num else None,
        "rel_error": rel,
    }


def probe_extra_apis(symbol_plain: str) -> list[dict[str, Any]]:
    """
    symbol_plain like 601899 without market prefix for some APIs.

    IMPORTANT: skip APIs that scrape the whole market by date-only args
    (e.g. stock_zh_a_gdhs(date), stock_ggcg_em('全部')) — they are too heavy
    for a verification run and not single-ticker friendly.
    """
    probes: list[dict[str, Any]] = []
    market_sym = f"SH{symbol_plain}" if symbol_plain.startswith("6") else f"SZ{symbol_plain}"
    market_sym_l = market_sym.lower()

    def try_call(label: str, callable_expr, kwargs: dict, note: str = ""):
        item: dict[str, Any] = {
            "label": label,
            "kwargs": kwargs,
            "ok": False,
            "error": None,
            "shape": None,
            "note": note,
        }
        try:
            df = callable_expr(**kwargs)
            if df is None or (hasattr(df, "empty") and df.empty):
                item["error"] = "empty"
            else:
                item["ok"] = True
                item["shape"] = list(df.shape)
                item["columns_sample"] = [str(c) for c in list(df.columns)[:20]]
                if hasattr(df, "head"):
                    item["preview"] = df.head(5).astype(str).values.tolist()
                out = OUT_DIR / f"extra_{label}_{symbol_plain}.csv"
                try:
                    df.to_csv(out, index=False, encoding="utf-8-sig")
                    item["csv"] = str(out.relative_to(ROOT))
                except Exception:
                    pass
        except Exception as exc:
            item["error"] = f"{type(exc).__name__}: {exc}"
        probes.append(item)

    # 主营构成（单票）
    if hasattr(ak, "stock_zygc_em"):
        try_call("stock_zygc_em", ak.stock_zygc_em, {"symbol": market_sym}, "主营构成")
    else:
        probes.append({"label": "stock_zygc_em", "ok": False, "error": "API not found"})

    # 前十大股东（单票+报告期）
    if hasattr(ak, "stock_gdfx_top_10_em"):
        try_call(
            "stock_gdfx_top_10_em",
            ak.stock_gdfx_top_10_em,
            {"symbol": market_sym_l, "date": "20241231"},
            "前十大股东",
        )
    else:
        probes.append({"label": "stock_gdfx_top_10_em", "ok": False, "error": "API not found"})

    # 十大股东（另一实现）
    if hasattr(ak, "stock_main_stock_holder"):
        try_call(
            "stock_main_stock_holder",
            ak.stock_main_stock_holder,
            {"stock": symbol_plain},
            "主要股东",
        )

    # 个股信息（可能含员工等概况字段）
    if hasattr(ak, "stock_individual_info_em"):
        try_call(
            "stock_individual_info_em",
            ak.stock_individual_info_em,
            {"symbol": symbol_plain},
            "个股信息",
        )

    # Explicitly document skipped full-market APIs
    for name, reason in [
        ("stock_zh_a_gdhs", "按日期返回全市场股东户数，验证阶段跳过"),
        ("stock_ggcg_em", "默认'全部'会扫全市场，验证阶段跳过"),
        ("stock_gdfx_free_holding_detail_em", "按日期全市场明细，验证阶段跳过"),
    ]:
        probes.append(
            {
                "label": name,
                "ok": False,
                "error": f"SKIPPED: {reason}",
                "note": "不是单票接口",
            }
        )

    return probes


def build_mapping_draft(all_columns: dict[str, list[str]]) -> dict:
    """Build subject -> candidate column mapping from observed columns."""
    mapping = {"akshare_version": ak.__version__, "balance": {}, "profit": {}, "cash": {}}
    for subject in BALANCE_SUBJECTS:
        hits = []
        for cols in all_columns.get("balance", []):
            hits.extend(fuzzy_find_columns(cols, subject))
        mapping["balance"][subject] = sorted(set(hits))
    for subject in PROFIT_SUBJECTS:
        hits = []
        for cols in all_columns.get("profit", []):
            hits.extend(fuzzy_find_columns(cols, subject))
        mapping["profit"][subject] = sorted(set(hits))
    for subject in CASH_SUBJECTS:
        hits = []
        for cols in all_columns.get("cash", []):
            hits.extend(fuzzy_find_columns(cols, subject))
        mapping["cash"][subject] = sorted(set(hits))
    return mapping


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    MAPPING_PATH.parent.mkdir(parents=True, exist_ok=True)

    meta = {
        "akshare_version": ak.__version__,
        "pandas_version": pd.__version__,
        "run_at": datetime.now().isoformat(timespec="seconds"),
    }
    print("META", meta)

    statements = {
        "balance": "stock_balance_sheet_by_report_em",
        "profit": "stock_profit_sheet_by_report_em",
        "cash": "stock_cash_flow_sheet_by_report_em",
    }

    stock_results = []
    all_cols: dict[str, list[list[str]]] = {"balance": [], "profit": [], "cash": []}

    for stock in STOCKS:
        print(f"\n=== {stock['name']} {stock['symbol']} ===")
        entry = {"stock": stock, "statements": {}, "comparisons": [], "extras": []}
        for kind, fn in statements.items():
            print(f"  calling {fn} ...")
            r = call_report(fn, stock["symbol"])
            # drop dataframe before json dump
            df = r.pop("_df", None)
            entry["statements"][kind] = r
            print(
                f"    ok={r['ok']} rows={r['rows']} cols={r['cols']} "
                f"range={r.get('earliest')}~{r.get('latest')} quarter={r.get('has_quarter')} err={r.get('error')}"
            )
            if r["ok"]:
                all_cols[kind].append(r["columns"])

            # value compare vs sample for Zijin / TCL annual
            sample_name = stock.get("sample")
            if sample_name and r["ok"] and df is not None:
                sample_path = find_sample_file(sample_name)
                sheet_map = {
                    "balance": ("合并资产负债表", BALANCE_SUBJECTS),
                    "profit": ("合并利润表", PROFIT_SUBJECTS),
                    "cash": ("合并现金流量表", CASH_SUBJECTS),
                }
                sheet, subjects = sheet_map[kind]
                if sample_path:
                    sdf = load_sample_sheet(sample_path, sheet)
                    row, period = pick_report_row(df, r["period_col"], year=2024, prefer_annual=True)
                    for subj in subjects:
                        s_period, s_val = sample_value(sdf, subj, "2024")
                        s_num = parse_number(s_val)
                        hits = fuzzy_find_columns(r["columns"], subj)
                        ak_val = None
                        used_col = None
                        if row is not None and hits:
                            used_col = hits[0]
                            ak_val = parse_number(row.get(used_col))
                        cmp = compare_value(s_num, ak_val)
                        entry["comparisons"].append(
                            {
                                "kind": kind,
                                "subject": subj,
                                "sample_file": sample_path.name,
                                "sample_period": s_period,
                                "sample_value": s_val if not isinstance(s_val, float) or pd.notna(s_val) else None,
                                "sample_number": s_num,
                                "ak_period": period,
                                "ak_column_candidates": hits,
                                "ak_column_used": used_col,
                                "ak_value": ak_val,
                                "compare": cmp,
                            }
                        )

        # extras only for Zijin as representative
        if stock["symbol"].endswith("601899"):
            plain = "601899"
            print("  probing extra APIs ...")
            entry["extras"] = probe_extra_apis(plain)

        stock_results.append(entry)

    mapping = build_mapping_draft(all_cols)
    MAPPING_PATH.write_text(
        yaml.safe_dump(mapping, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    # Also dump raw JSON results (without huge column lists truncated)
    slim = []
    for e in stock_results:
        se = {
            "stock": e["stock"],
            "statements": {},
            "comparisons": e["comparisons"],
            "extras": e["extras"],
        }
        for k, v in e["statements"].items():
            vv = dict(v)
            cols = vv.get("columns") or []
            vv["columns_count"] = len(cols)
            vv["columns_head"] = cols[:30]
            vv.pop("columns", None)
            vv.pop("periods", None)
            se["statements"][k] = vv
        slim.append(se)
    (OUT_DIR / "verify_raw.json").write_text(
        json.dumps({"meta": meta, "results": slim}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    write_report(meta, stock_results, mapping)
    print(f"\nReport written: {REPORT_PATH}")
    print(f"Mapping draft: {MAPPING_PATH}")


def write_report(meta: dict, stock_results: list, mapping: dict) -> None:
    lines: list[str] = []
    lines.append("# AKShare 财务数据验证报告\n")
    lines.append(f"- 运行时间: {meta['run_at']}\n")
    lines.append(f"- akshare 版本: **{meta['akshare_version']}**\n")
    lines.append(f"- pandas 版本: {meta['pandas_version']}\n")
    lines.append(
        "- 验证接口: `stock_balance_sheet_by_report_em` / "
        "`stock_profit_sheet_by_report_em` / `stock_cash_flow_sheet_by_report_em`\n"
    )

    lines.append("\n## 1. 三大报表接口可用性\n")
    lines.append("| 股票 | 报表 | 调用 | 行数 | 字段数 | 最早报告期 | 最晚报告期 | 含季报(非12月) | 备注 |\n")
    lines.append("|---|---|---|---|---|---|---|---|---|\n")
    for e in stock_results:
        name = e["stock"]["name"]
        sym = e["stock"]["symbol"]
        for kind, label in (
            ("balance", "资产负债表"),
            ("profit", "利润表"),
            ("cash", "现金流量表"),
        ):
            r = e["statements"][kind]
            lines.append(
                f"| {name} `{sym}` | {label} | "
                f"{'OK' if r['ok'] else 'FAIL'} | {r.get('rows')} | {r.get('cols')} | "
                f"{r.get('earliest')} | {r.get('latest')} | {r.get('has_quarter')} | "
                f"{(r.get('error') or r.get('csv') or '')} |\n"
            )

    lines.append("\n## 2. 与客户样本数值核对（紫金矿业 / TCL智家 2024 年报）\n")
    lines.append(
        "说明：客户样本数值单位一般为**人民币元**；AKShare 东财接口通常亦为**元**。"
        "允许相对误差 < 2%。\n\n"
    )
    lines.append(
        "| 公司 | 报表 | 科目 | 样本值 | AKShare列 | AKShare值 | 结论 |\n"
    )
    lines.append("|---|---|---|---|---|---|---|\n")
    for e in stock_results:
        for c in e["comparisons"]:
            verdict = "通过" if c["compare"].get("match") else "不通过"
            if not c["ak_column_candidates"]:
                verdict = "缺字段"
            elif c["sample_number"] is None:
                verdict = "样本无值"
            reason = c["compare"].get("reason", "")
            lines.append(
                f"| {e['stock']['name']} | {c['kind']} | {c['subject']} | "
                f"{c['sample_number']} | `{c.get('ak_column_used')}` | {c.get('ak_value')} | "
                f"{verdict} ({reason}) |\n"
            )

    lines.append("\n## 3. 科目映射草稿\n")
    lines.append(f"详见 `{MAPPING_PATH.relative_to(ROOT).as_posix()}`。摘录：\n\n")
    lines.append("```yaml\n")
    lines.append(yaml.safe_dump(mapping, allow_unicode=True, sort_keys=False))
    lines.append("```\n")

    # Extras section from Zijin probes
    zijin = next((e for e in stock_results if e["stock"]["symbol"].endswith("601899")), None)
    lines.append("\n## 4. 补充明细表数据源排查\n")
    if zijin:
        lines.append("以紫金矿业 `601899` 为代表探测相关 AKShare 接口：\n\n")
        lines.append("| 探测接口 | 结果 | 详情 |\n|---|---|---|\n")
        for x in zijin["extras"]:
            lines.append(
                f"| `{x.get('label')}` | {'OK' if x.get('ok') else 'FAIL'} | "
                f"{x.get('error') or x.get('shape') or x.get('kwargs')} |\n"
            )

    lines.append("\n## 5. 汇总矩阵（相对客户样本 Sheet）\n")
    lines.append(
        "| 客户样本Sheet | 数据类型 | 是否有现成结构化接口 | 接口名/数据源 | 历史深度 | 验证结论 |\n"
    )
    lines.append("|---|---|---|---|---|---|\n")

    # Derive 三大报表 conclusion from results
    def stmts_ok() -> bool:
        for e in stock_results:
            for k in ("balance", "profit", "cash"):
                if not e["statements"][k]["ok"]:
                    return False
        return True

    def depth_note() -> str:
        depths = []
        for e in stock_results:
            r = e["statements"]["balance"]
            if r.get("ok"):
                depths.append(f"{e['stock']['name']}: {r.get('earliest')}~{r.get('latest')}")
        return "<br>".join(depths) if depths else "N/A"

    cmp_pass = [c for e in stock_results for c in e["comparisons"] if c["compare"].get("match")]
    cmp_all = [c for e in stock_results for c in e["comparisons"] if c.get("sample_number") is not None]
    three_verdict = "通过" if stmts_ok() and cmp_pass else ("部分通过" if stmts_ok() else "不通过")
    if stmts_ok() and cmp_all:
        ratio = len(cmp_pass) / max(len(cmp_all), 1)
        if ratio >= 0.8:
            three_verdict = "通过"
        elif ratio >= 0.3:
            three_verdict = "部分通过"
        else:
            three_verdict = "不通过（字段/数值难对齐）"

    lines.append(
        f"| 合并资产负债表 | 科目时间序列 | 是 | stock_balance_sheet_by_report_em | {depth_note()} | {three_verdict} |\n"
    )
    lines.append(
        f"| 合并利润表 | 科目时间序列 | 是 | stock_profit_sheet_by_report_em | 同上 | {three_verdict} |\n"
    )
    lines.append(
        f"| 合并现金流量表 | 科目时间序列 | 是 | stock_cash_flow_sheet_by_report_em | 同上 | {three_verdict} |\n"
    )
    lines.append(
        "| 现金流量表补充资料 | 附注明细 | 部分/否 | 三大表字段可能含折旧摊销等，完整性未保证 | — | 部分通过/需抽检 |\n"
    )

    # extras conclusions
    def extra_ok(label_substr: str) -> bool:
        if not zijin:
            return False
        return any(label_substr in (x.get("label") or "") and x.get("ok") for x in zijin["extras"])

    zygc_ok = extra_ok("zygc")
    holder_ok = any(
        x.get("ok")
        for x in (zijin["extras"] if zijin else [])
        if any(k in (x.get("label") or "") for k in ("gdfx", "holder", "gdhs", "ggcg"))
    )
    profile_ok = any(
        x.get("ok")
        for x in (zijin["extras"] if zijin else [])
        if any(k in (x.get("label") or "") for k in ("individual_info", "profile", "zyjs"))
    )

    lines.append(
        f"| 营业收入和营业成本 | 主营/其他拆分 | {'是' if zygc_ok else '否/待定'} | "
        f"{'stock_zygc_em' if zygc_ok else '无稳定对应或需另测'} | — | "
        f"{'通过/需字段对照' if zygc_ok else '无现成接口或调用失败；建议主营构成用 stock_zygc_em 再测，否则 PDF'} |\n"
    )
    lines.append(
        "| 应收票据分类列示 | 银票/商票 | 否 | — | — | 无现成接口，建议方案：从巨潮PDF公告解析 |\n"
    )
    lines.append(
        f"| 员工情况 | 人数 | {'部分' if profile_ok else '否'} | "
        f"{'stock_individual_info_em 等概况接口（未必含母/子拆分）' if profile_ok else '—'} | — | "
        f"{'部分通过：可能仅有合计；母公司/子公司拆分需PDF' if profile_ok else '无现成接口，需PDF摘取'} |\n"
    )
    lines.append(
        f"| 收入情况（分行业/产品/地区） | 构成明细 | {'是' if zygc_ok else '否/待定'} | "
        f"{'stock_zygc_em' if zygc_ok else '—'} | — | "
        f"{'通过/需对照毛利率字段' if zygc_ok else '无现成接口或失败；建议 PDF / 另数据源'} |\n"
    )
    lines.append(
        "| 产销量情况 | 产销数据 | 否 | — | — | 无现成接口，建议方案：从巨潮PDF公告解析 |\n"
    )
    lines.append(
        "| 其他信息（审计意见/利润分配等） | 定性 | 否 | — | — | 无现成接口，需PDF摘取或人工整理 |\n"
    )
    lines.append(
        f"| 前十大股东 | 股东名单 | {'是' if holder_ok else '否/待定'} | "
        f"{'stock_gdfx_* / gdhs 等' if holder_ok else '—'} | — | "
        f"{'通过/需核对字段' if holder_ok else '无现成接口或调用失败；可再试东财股东接口，否则 PDF'} |\n"
    )

    lines.append("\n## 6. 一句话总结\n")
    lines.append(
        f"**核心三大报表：AKShare 东财接口在本环境（v{meta['akshare_version']}）"
        f"调用结果为「{three_verdict}」**——"
        "标准化资产负债表/利润表/现金流量表的历史时间序列大概率可用现成接口替代从零 PDF 表格解析；"
        "但客户样本中的**应收票据分类、产销量、审计意见/利润分配等定性及其他高度定制附注**，"
        "仍应保留巨潮公告 PDF 归档 + 解析/人工整理路径。"
        "因此：**不要用 AKShare 替代巨潮采集器**；更合理的架构是 "
        "**巨潮负责公告与原文凭证，AKShare（或同类）负责三大报表结构化补齐**。\n"
    )

    REPORT_PATH.write_text("".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
