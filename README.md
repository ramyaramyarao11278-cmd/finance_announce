# finance_announce

精简版「理杏仁」：A 股公告 / 财报 / 估值 / 一致预期 / 公司事件 / 主营构成。

## Demo（Streamlit）

```bat
cd finance_announce
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\streamlit run demo/app.py
```

浏览器打开提示的本地地址（默认 http://localhost:8501）。

### Streamlit Community Cloud

1. Fork / 推送本仓库到 GitHub
2. [share.streamlit.io](https://share.streamlit.io) → New app
3. Main file path: `demo/app.py`
4. Python requirements: `requirements.txt`

仓库已包含 `data/db/announce.db` 演示快照（紫金 / TCL / 光线 / 格力等样本）。

## 采集（本地）

- 巨潮公告、AKShare 财报/行情/事件、萝卜投研一致预期与主营构成
- Cookie：`config/datayes_cookies.json`（勿提交；见 `docs/datayes_一致预期接口规格.md`）
- 冒烟脚本：`scripts/smoke_*.py`

## 说明

- 估值（PE/PB/PS/市值/股息率）由本地公式推演，不依赖外部直接给估值
- 一致预期 / 主营构成需登录萝卜投研后导出 Cookie
- EDGAR、同花顺业绩预测、港股、全市场筛选器：后置
