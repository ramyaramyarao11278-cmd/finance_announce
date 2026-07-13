"""
finance_announce · Streamlit Demo

选公司 → 基本面 / 自定义图表 / 财报 / 估值 / 一致预期 / 公司事件 / 股东与公告。
运行（项目根目录）:
  .venv\\Scripts\\pip install -r demo/requirements_demo.txt
  .venv\\Scripts\\streamlit run demo/app.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import plotly.express as px
import streamlit as st

from demo.data_access import (
    EVENT_TYPE_LABELS,
    LABEL_TO_STATEMENT_TYPE,
    OVERVIEW_METRICS,
    STATEMENT_TYPE_LABELS,
    format_currency,
    get_available_metric_names,
    get_broker_forecasts,
    get_broker_years,
    get_company_list,
    get_consensus_line,
    get_consensus_summary,
    get_consensus_years,
    get_corporate_events,
    get_dividends,
    get_financial_metrics,
    get_financial_statement_wide,
    get_latest_quote,
    get_latest_shareholders,
    get_recent_announcements,
    get_session,
    get_valuation_series,
    metric_latest_delta,
)

st.set_page_config(
    page_title="finance_announce Demo",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Compact visual direction — avoid generic purple dashboard chrome
st.markdown(
    """
    <style>
      .block-container { padding-top: 1.2rem; max-width: 1200px; }
      div[data-testid="stMetricValue"] { font-size: 1.35rem; }
      h1, h2, h3 { letter-spacing: -0.02em; }
    </style>
    """,
    unsafe_allow_html=True,
)


@st.cache_resource
def _session_factory():
    return get_session


def load_companies() -> pd.DataFrame:
    session = get_session()
    try:
        return get_company_list(session)
    finally:
        session.close()


def line_chart(df: pd.DataFrame, title: str, *, y_is_eps: bool = False):
    if df.empty:
        st.info(f"「{title}」暂无数据")
        return
    plot_df = df.copy()
    if y_is_eps:
        plot_df["显示值"] = plot_df["value"]
        y_title = "元/股"
    else:
        plot_df["显示值"] = plot_df["value"] / 1e8
        y_title = "亿元"
    fig = px.line(
        plot_df,
        x="report_period",
        y="显示值",
        markers=True,
        title=title,
        labels={"report_period": "报告期", "显示值": y_title},
    )
    fig.update_layout(
        margin=dict(l=10, r=10, t=48, b=10),
        height=280,
        xaxis_title=None,
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
    )
    fig.update_xaxes(showgrid=False)
    fig.update_yaxes(gridcolor="rgba(0,0,0,0.08)")
    st.plotly_chart(fig, width="stretch")


def tab_overview(session, company_id: int):
    st.subheader("基本面概览")
    st.caption("关键科目时间序列（原始单位：元；图中金额轴为亿元）")
    df = get_financial_metrics(
        session, company_id, OVERVIEW_METRICS, limit_periods=16
    )
    missing = [m for m in OVERVIEW_METRICS if m not in set(df["item_name"])] if not df.empty else list(OVERVIEW_METRICS)
    if df.empty:
        st.warning(
            "该公司暂无 financial_statement_items 数据。"
            "请先对有 AKShare 管道的标的（如 601899 / 002668）跑采集。"
        )
        return
    if missing:
        st.warning("以下概览指标在库中缺失或未映射：" + "、".join(missing))

    cols = st.columns(len(OVERVIEW_METRICS))
    for col, name in zip(cols, OVERVIEW_METRICS):
        meta = metric_latest_delta(df, name)
        with col:
            is_eps = name == "基本每股收益"
            label = f"{name}"
            if meta["value"] is None:
                st.metric(label, "—")
            else:
                st.metric(
                    label,
                    format_currency(meta["value"], is_eps=is_eps),
                    None
                    if meta["delta_pct"] is None
                    else f"{meta['delta_pct']:+.1f}% 同比",
                    help=f"最新报告期 {meta['period']}（涨跌优先对比上年同期）",
                )

    chart_cols = st.columns(2)
    for i, name in enumerate(OVERVIEW_METRICS):
        sub = df[df["item_name"] == name]
        with chart_cols[i % 2]:
            line_chart(sub, name, y_is_eps=(name == "基本每股收益"))


def tab_custom_chart(session, company_id: int):
    st.subheader("自定义图表")
    st.caption("自由勾选科目，叠加到同一张折线图（理杏仁式组合）")
    names = get_available_metric_names(session, company_id)
    if not names:
        st.warning("无可用科目：financial_statement_items 为空或均无展示名。")
        return

    defaults = [n for n in ("营业总收入", "归属于母公司股东的净利润", "资产总计") if n in names]
    if not defaults:
        defaults = names[: min(3, len(names))]

    selected = st.multiselect(
        "选择科目（可多选）",
        options=names,
        default=defaults,
        help="列表含已映射中文名，以及资产总计/负债合计等常用别名",
    )
    limit = st.slider("最近报告期数量", min_value=4, max_value=40, value=16, step=1)

    if not selected:
        st.info("请至少选择一个科目")
        return

    df = get_financial_metrics(
        session, company_id, selected, limit_periods=limit
    )
    if df.empty:
        st.error("已选科目在数据库中查不到时间序列，请换科目或检查采集结果。")
        return

    # Mixed EPS + 亿元: split scale note
    has_eps = "基本每股收益" in selected
    plot_df = df.copy()
    if has_eps and len(selected) > 1:
        st.caption("提示：基本每股收益单位为元/股，与金额类科目量纲不同，已分轴绘制。")
        amount = plot_df[plot_df["item_name"] != "基本每股收益"].copy()
        eps = plot_df[plot_df["item_name"] == "基本每股收益"].copy()
        amount["显示值"] = amount["value"] / 1e8
        fig = px.line(
            amount,
            x="report_period",
            y="显示值",
            color="item_name",
            markers=True,
            labels={"report_period": "报告期", "显示值": "亿元", "item_name": "科目"},
        )
        if not eps.empty:
            fig2 = px.line(
                eps,
                x="report_period",
                y="value",
                color="item_name",
                markers=True,
            )
            for tr in fig2.data:
                tr.update(yaxis="y2", name=f"{tr.name} (元/股)")
                fig.add_trace(tr)
            fig.update_layout(
                yaxis2=dict(title="元/股", overlaying="y", side="right", showgrid=False)
            )
        fig.update_layout(
            margin=dict(l=10, r=10, t=20, b=10),
            height=420,
            legend_title_text="",
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
        )
        st.plotly_chart(fig, width="stretch")
    else:
        y_is_eps = selected == ["基本每股收益"]
        plot_df["显示值"] = plot_df["value"] if y_is_eps else plot_df["value"] / 1e8
        y_title = "元/股" if y_is_eps else "亿元"
        fig = px.line(
            plot_df,
            x="report_period",
            y="显示值",
            color="item_name",
            markers=True,
            labels={"report_period": "报告期", "显示值": y_title, "item_name": "科目"},
        )
        fig.update_layout(
            margin=dict(l=10, r=10, t=20, b=10),
            height=420,
            legend_title_text="",
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
        )
        st.plotly_chart(fig, width="stretch")

    with st.expander("原始数值（元）"):
        show = df.pivot_table(
            index="report_period", columns="item_name", values="value", aggfunc="last"
        ).sort_index()
        st.dataframe(show, width="stretch")


def tab_statements(session, company_id: int):
    st.subheader("财报明细")
    label = st.selectbox("报表类型", list(STATEMENT_TYPE_LABELS.values()))
    statement_type = LABEL_TO_STATEMENT_TYPE[label]
    max_periods = st.slider("横向报告期数量", 4, 16, 8, key="stmt_periods")
    wide = get_financial_statement_wide(
        session, company_id, statement_type, max_periods=max_periods
    )
    if wide.empty:
        st.warning(f"「{label}」无数据可展示（该公司可能尚未采集该报表）。")
        return

    # Format numeric columns for display
    display = wide.copy()
    value_cols = [c for c in display.columns if c != "科目"]
    for c in value_cols:
        display[c] = display[c].map(
            lambda v: format_currency(v, is_eps=False) if pd.notna(v) else "—"
        )
    st.caption(f"{label} · 行=科目 · 列=报告期（展示已格式化；库内单位为元）")
    st.dataframe(display, width="stretch", height=520)


def tab_valuation(session, company_id: int):
    st.subheader("估值")
    st.caption(
        "由本地公式推演：市值=收盘价×总股本；PE=市值÷TTM归母净利润；"
        "PB=市值÷(归母净资产−其他权益工具)；股息率=近12月每股现金分红÷收盘价。"
    )
    quote = get_latest_quote(session, company_id)
    if quote is None:
        st.warning("该公司暂无日行情数据（daily_quotes 为空），请先跑 quotes 采集。")
        return

    years = st.slider("回看年数", 1, 8, 3, key="val_years")
    from datetime import date as _date

    date_from = f"{_date.today().year - years}-{_date.today().strftime('%m-%d')}"
    df = get_valuation_series(
        session,
        company_id,
        ("pe_ttm", "pb", "ps_ttm", "market_cap", "dividend_yield"),
        date_from=date_from,
    )
    if df.empty:
        st.warning("derived_metrics 为空：请先运行推演引擎（scripts/smoke_quotes_metrics.py）。")
        return

    latest = {
        m: sub.iloc[-1]["value"]
        for m, sub in df.groupby("metric")
        if not sub.empty
    }
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("PE-TTM", f"{latest.get('pe_ttm'):.2f}" if latest.get("pe_ttm") else "—")
    c2.metric("PB", f"{latest.get('pb'):.2f}" if latest.get("pb") else "—")
    c3.metric("PS-TTM", f"{latest.get('ps_ttm'):.2f}" if latest.get("ps_ttm") else "—")
    dy = latest.get("dividend_yield")
    c4.metric("股息率", f"{dy * 100:.2f}%" if dy is not None else "—")
    c5.metric(
        "总市值",
        format_currency(latest.get("market_cap")) if latest.get("market_cap") else "—",
        help=f"收盘 {quote['close']} × 总股本（{quote['trade_date']}）",
    )

    ratio_df = df[df["metric"].isin(("pe_ttm", "pb", "ps_ttm"))]
    fig = px.line(
        ratio_df,
        x="trade_date",
        y="value",
        color="metric_label",
        labels={"trade_date": "日期", "value": "倍数", "metric_label": "指标"},
    )
    fig.update_layout(
        margin=dict(l=10, r=10, t=20, b=10),
        height=380,
        legend_title_text="",
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
    )
    st.plotly_chart(fig, width="stretch")

    dy_df = df[df["metric"] == "dividend_yield"].copy()
    if not dy_df.empty:
        dy_df["pct"] = dy_df["value"] * 100
        fig_dy = px.line(
            dy_df,
            x="trade_date",
            y="pct",
            labels={"trade_date": "日期", "pct": "%"},
            title="股息率（%）",
        )
        fig_dy.update_layout(
            margin=dict(l=10, r=10, t=48, b=10),
            height=260,
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
        )
        st.plotly_chart(fig_dy, width="stretch")

    mv_df = df[df["metric"] == "market_cap"].copy()
    if not mv_df.empty:
        mv_df["亿元"] = mv_df["value"] / 1e8
        fig2 = px.area(
            mv_df,
            x="trade_date",
            y="亿元",
            labels={"trade_date": "日期"},
            title="总市值（亿元）",
        )
        fig2.update_layout(
            margin=dict(l=10, r=10, t=48, b=10),
            height=300,
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
        )
        st.plotly_chart(fig2, width="stretch")


def tab_consensus(session, company_id: int, company_code: str):
    st.subheader("一致预期")
    st.caption("萝卜投研 · 最新预测 / 走势 / 券商明细（需 datayes cookie 采集入库）")
    sm = get_consensus_summary(session, company_id)
    years = get_consensus_years(session, company_id)
    if years.empty and sm is None:
        st.warning(
            f"{company_code} 暂无一致预期数据。可对 300251 等跑 "
            "`scripts/smoke_datayes.py`（需有效 cookie）。"
        )
        return

    if sm:
        a, b, c, d = st.columns(4)
        a.metric("跟踪分析师", sm.get("analyst_num") or "—")
        b.metric("研报数", sm.get("report_num") or "—")
        c.metric("焦点年", sm.get("focus_year") or "—")
        d.metric(
            "焦点年利润",
            format_currency(sm.get("profit")) if sm.get("profit") else "—",
        )

    st.markdown("#### 最新预测")
    show = years.copy()
    for col in ("营收·实际", "营收·预期", "利润·实际", "利润·预期"):
        if col in show.columns:
            show[col] = show[col].map(
                lambda v: format_currency(v) if v is not None and pd.notna(v) else "—"
            )
    for col in ("EPS·实际", "EPS·预期", "PE·实际", "PE·预期"):
        if col in show.columns:
            show[col] = show[col].map(
                lambda v: f"{v:.4g}" if v is not None and pd.notna(v) else "—"
            )
    drop_cols = [c for c in ("fiscal_year", "is_predict") if c in show.columns]
    st.dataframe(show.drop(columns=drop_cols), width="stretch", hide_index=True)

    st.markdown("#### 一致预期走势")
    line = get_consensus_line(session, company_id)
    if line.empty:
        st.info("暂无走势序列（consensus_line_points）。")
    else:
        metric = st.radio(
            "指标",
            ["利润", "营收", "EPS"],
            horizontal=True,
            key="cons_line_metric",
        )
        colmap = {
            "利润": ("predict_profit", "亿元"),
            "营收": ("predict_income", "亿元"),
            "EPS": ("predict_eps", "元"),
        }
        ycol, ytitle = colmap[metric]
        fig = px.line(
            line,
            x="con_date",
            y=ycol,
            labels={"con_date": "日期", ycol: ytitle},
        )
        fig.update_layout(
            margin=dict(l=10, r=10, t=20, b=10),
            height=340,
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
        )
        st.plotly_chart(fig, width="stretch")

    st.markdown("#### 券商明细")
    cat_label = st.selectbox(
        "类别",
        ["归母净利润", "营业收入", "EPS"],
        key="broker_cat",
    )
    cat = {"归母净利润": "PROFIT", "营业收入": "INCOME", "EPS": "EPS"}[cat_label]
    yopts = get_broker_years(session, company_id, cat)
    if not yopts:
        st.info("暂无券商明细。")
        return
    year = st.selectbox("预测年份", yopts, key="broker_year")
    brokers = get_broker_forecasts(
        session, company_id, category=cat, fiscal_year=year, limit=80
    )
    if brokers.empty:
        st.info("该年暂无明细。")
        return
    unit = "亿元" if cat in ("PROFIT", "INCOME") else "元"
    st.caption(f"单位：{unit}")
    disp = brokers.copy()
    for col in ("预测下限", "预测上限", "实际值"):
        if col in disp.columns:
            if cat in ("PROFIT", "INCOME"):
                disp[col] = disp[col].map(
                    lambda v: f"{v:.2f}" if v is not None and pd.notna(v) else "—"
                )
            else:
                disp[col] = disp[col].map(
                    lambda v: f"{v:.4g}" if v is not None and pd.notna(v) else "—"
                )
    st.dataframe(disp, width="stretch", hide_index=True)


def tab_events(session, company_id: int, company_code: str):
    st.subheader("公司事件")
    st.caption("分红 / 增发 / 配股 / 大宗(≥1000万) / 增减持 / 质押")

    st.markdown("#### 分红")
    divs = get_dividends(session, company_id)
    if divs.empty:
        st.info(f"{company_code} 暂无分红记录（可跑 events 采集）。")
    else:
        show = divs.copy()
        if "股息率(源)" in show.columns:
            show["股息率(源)"] = show["股息率(源)"].map(
                lambda v: f"{v * 100:.2f}%" if v is not None and pd.notna(v) else "—"
            )
        st.dataframe(show, width="stretch", hide_index=True, height=280)

    st.markdown("#### 其他事件")
    type_opts = ["全部"] + list(EVENT_TYPE_LABELS.values())
    pick = st.selectbox("事件类型", type_opts, key="evt_type")
    et = None
    if pick != "全部":
        inv = {v: k for k, v in EVENT_TYPE_LABELS.items()}
        et = inv[pick]
    ev = get_corporate_events(session, company_id, event_type=et, limit=120)
    if ev.empty:
        st.info("暂无事件行。")
        return
    show = ev.drop(columns=["event_type"], errors="ignore").copy()
    for col in ("数量", "价格", "金额", "比例"):
        if col in show.columns:
            show[col] = show[col].map(
                lambda v: f"{v:,.4g}" if v is not None and pd.notna(v) else "—"
            )
    st.dataframe(show, width="stretch", hide_index=True, height=420)


def tab_holders_announcements(session, company_id: int, company_code: str):
    st.subheader("前十大股东")
    holders = get_latest_shareholders(session, company_id)
    if holders.empty:
        st.warning(
            f"公司 {company_code} 的 shareholders 表无数据。"
            "（例如仅跑过巨潮公告、未跑 AKShare 股东采集时会出现此情况。）"
        )
    else:
        period = holders["报告期"].iloc[0]
        st.caption(f"最新报告期：{period}")
        show = holders.drop(columns=["报告期"], errors="ignore").copy()
        if "持股数量" in show.columns:
            show["持股数量"] = show["持股数量"].map(
                lambda v: f"{v:,.0f}" if v is not None and pd.notna(v) else "—"
            )
        if "持股比例(%)" in show.columns:
            show["持股比例(%)"] = show["持股比例(%)"].map(
                lambda v: f"{v:.2f}" if v is not None and pd.notna(v) else "—"
            )
        st.dataframe(show, width="stretch", hide_index=True)

    st.divider()
    st.subheader("近期公告")
    anns = get_recent_announcements(session, company_id, limit=20)
    if anns.empty:
        st.warning(
            f"公司 {company_code} 的 announcements 表无数据。"
            "紫金矿业(601899)若只跑过 AKShare、未纳入巨潮 smoke 名单，此处会为空。"
        )
        return

    for _, row in anns.iterrows():
        left, right = st.columns([4, 1])
        with left:
            st.markdown(
                f"**{row['标题']}**  \n"
                f"{row['类型']} · {row['发布日期']}"
                + (" · 更正" if row["是否更正"] else "")
            )
        with right:
            local = row.get("local_path")
            if local:
                path = Path(local)
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    st.error(f"读取失败: {exc}")
                    continue
                st.download_button(
                    label="下载PDF",
                    data=data,
                    file_name=path.name,
                    mime="application/pdf",
                    key=f"dl_{row['source_announcement_id']}",
                )
            elif row.get("file_path"):
                st.caption("归档路径缺失")
            else:
                st.caption("无附件")


def main():
    st.title("finance_announce")
    st.caption("精简版理杏仁 Demo")

    companies = load_companies()
    if companies.empty:
        st.error("companies 表为空，请先运行采集 / smoke。")
        return

    # Prefer companies with financial rows for default selection
    with_fin = companies[companies["n_financial"] > 0]
    default_idx = 0
    if not with_fin.empty:
        # Prefer 紫金 if present
        prefer = with_fin[with_fin["code"] == "601899"]
        pick = prefer if not prefer.empty else with_fin
        default_label = pick.iloc[0]["label"]
        labels = companies["label"].tolist()
        default_idx = labels.index(default_label)

    with st.sidebar:
        st.header("公司")
        label = st.selectbox(
            "选择公司",
            companies["label"].tolist(),
            index=default_idx,
        )
        row = companies[companies["label"] == label].iloc[0]
        st.markdown(
            f"**代码** {row['code']}  \n"
            f"**交易所** {row['exchange'] or '—'}  \n"
            f"**来源** {row['source']}  \n"
            f"财务科目行 `{row['n_financial']}` · "
            f"股东 `{row['n_shareholders']}` · "
            f"公告 `{row['n_announcements']}`"
        )
        st.divider()

    company_id = int(row["id"])
    company_code = str(row["code"])

    t1, t2, t3, t4, t5, t6, t7 = st.tabs(
        [
            "基本面概览",
            "自定义图表",
            "财报明细",
            "估值",
            "一致预期",
            "公司事件",
            "股东与公告",
        ]
    )
    session = get_session()
    try:
        with t1:
            tab_overview(session, company_id)
        with t2:
            tab_custom_chart(session, company_id)
        with t3:
            tab_statements(session, company_id)
        with t4:
            tab_valuation(session, company_id)
        with t5:
            tab_consensus(session, company_id, company_code)
        with t6:
            tab_events(session, company_id, company_code)
        with t7:
            tab_holders_announcements(session, company_id, company_code)
    finally:
        session.close()


if __name__ == "__main__":
    main()
