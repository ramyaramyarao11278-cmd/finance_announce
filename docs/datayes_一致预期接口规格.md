# 萝卜投研 · 一致预期接口规格（Phase 2C）

> 抓包日期：2026-07-13 · HAR：`replay_fenxishi.md` / `replay_fenxishi2.md`（内容等价）  
> 需登录（无 Cookie → `{"code":-403,"message":"Need login"}`）

## 鉴权

- Cookie 导出至 `config/datayes_cookies.json`（已 gitignore）
- 关键名含：`cloud-sso-token`、`cloud-anonymous-token`、`rrp-wechat-login-token` 等
- 过期后在 CDP Chrome 重新登录，再跑导出脚本或 collector 内置 refresh 提示

## 1. 年度一致预期表（已实现）

```
GET https://gw.datayes.com/rrp_adventure/web/stockModel/v3/consensus?ticker={code}
```

→ 表 `consensus_years`。收入/利润 API=万元，入库×10000→元。

光线传媒 300251 黄金样：2025 `profit`=167214.933787 万元 → **1672.149 百万**。

## 2. 摘要（已实现）

```
GET .../authorEvaluateSummary?ticker={code}
```

→ 表 `consensus_summaries`（分析师数、报告数、焦点年实际值）。

## 3. 一致预期走势（已实现）

```
GET .../consensusLine?ticker={code}&category=PROFIT|INCOME|EPS
```

HAR 对三个 category 各打了一次；**响应里 `predictIncome` / `predictProfit` / `predictEps` 三字段始终齐全**，仅 `predictValue`/`actualValue` 随 category 切换。  
Collector **只拉 `category=PROFIT` 一次** 即可写入完整走势。

| 字段组 | 入库表 | 备注 |
|---|---|---|
| `predictList` (~3600 点) | `consensus_line_points` | 唯一键 `(company_id, con_date)`；金额万元→元 |
| `historyList` | `consensus_line_actuals` | 按 `fiscal_year` |
| `mktEqudDTOList` | 不存 | 收盘价已有 `daily_quotes` |
| `publishDateList` | 不存 | 公告日另有 notice_dates |

最新点样例（300251，2026-07-10）：`predictProfit`=89473.1667 万元，`year`=2026。

## 4. 券商/分析师明细（已实现）

```
POST .../authorEvaluate
Content-Type: application/json

{
  "category": "PROFIT",   // 或 INCOME / EPS
  "ticker": "300251",
  "organName": "",
  "timeYear": "",
  "pageNow": 1,
  "pageSize": 100,
  "sortField": "",
  "sortOrder": "",
  "isDidMount": true
}
```

→ 表 `consensus_broker_forecasts`。分页拉全（300251 约 944×3 类）。  
PROFIT/INCOME 的 `forecastMin/Max/actualValue` 为万元→元；EPS 为元。

唯一键：`(company_id, category, author_id, organ_id, fiscal_year)`。

## 冒烟

```
.venv\Scripts\python scripts\smoke_datayes.py
```

300251 全量（grid+line+broker）+ 增量 `new=0`；601899/002668 只拉年度表。

## 5. 主营构成（已实现）

```
GET .../stockFinancial/getMainComposition/{ticker}
  ?ticker=&stockName=&classificationCd=1|2|3&category=1&reportType=A
  &beginDate=19260713&endDate=20991231
```

| classificationCd | 含义 |
|---|---|
| 1 | 行业 industry |
| 2 | 产品 product |
| 3 | 地区 area |

→ 表 `main_compositions`。金额 API **已是元**（勿再 ×10000）。  
HAR：`mitm_capture/har/robo.datayes.234com.har`（格力 000651）。  
冒烟：`scripts/smoke_main_composition.py`。
