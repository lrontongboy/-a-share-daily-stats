# A股盘后大盘统计

## 项目简介

这是一套 A 股每日盘后大盘统计与复盘工具。脚本会自动抓取盘后大盘与资金面数据，并在次日补录融资净买入；随后导出复盘 Excel（`A股盘后大盘统计.xlsx`）和静态网页（`web/index.html`）。网页上的「复制表格」只复制最新一期表头下一行，方便粘贴到 Excel / WPS。需要时也可以把网页发布到 Dropfly。

仓库内已包含 2026-12-15 至 2026-12-30 的交易日统计结果，以及对应的 Excel 和网页。

## 目录结构

```
.
├── fetch_market_stats.py      # 抓取单日盘后统计，输出 JSON / 摘要
├── daily_update.py            # 每日更新：抓取当日、补录融资净买入、重建 Excel 与网页
├── export_excel.py            # 根据 stats_*.json 导出复盘 Excel
├── export_web.py              # 根据 stats_*.json 生成静态网页，可选发布到 Dropfly
├── stats_YYYY-MM-DD.json      # 每个交易日一份统计结果
├── A股盘后大盘统计.xlsx        # 复盘汇总表，最新日期在最上方
├── requirements.txt
└── web/
    ├── index.html             # 静态复盘页
    └── 9dd79873df4ecc63cee63f06035008d8.txt   # Dropfly 站点验证文件
```

- `fetch_market_stats.py`：按交易日抓取公开行情与资金数据，默认处理最近一个已收盘交易日。
- `daily_update.py`：一键完成当日抓取、历史融资净买入补录，并重建 Excel 与网页。
- `export_excel.py`：把全部 `stats_YYYY-MM-DD.json` 写成「汇总」样式的复盘表。
- `export_web.py`：生成 `web/index.html`；传入 `--publish` 时上传网页和验证文件。
- `stats_YYYY-MM-DD.json`：单日完整统计，供导出脚本读取。
- `A股盘后大盘统计.xlsx`：每个交易日占两行，最新日期在最上面。
- `web/`：静态网页与 Dropfly 验证文件。本地密钥文件 `web/.dropfly_api_key` 由 `.gitignore` 忽略，不会进入仓库。

## 统计指标与口径说明

数据来自公开接口，按脚本当前实现统计。金额单位为亿元。

| 指标 | 来源与口径 |
| --- | --- |
| 上证收盘及涨跌幅 | 东方财富上证指数日 K。收盘价取当日收盘；涨跌幅优先用接口字段，缺失时用前收计算。 |
| 主力净额与净占比 | 东方财富上证指数资金流日 K。净额为上证主力净流入，净占比为对应主力净占比。 |
| 上证成交额与 GC007 | 左侧为上证日 K 成交额，导出时向下取整；右侧为上交所 GC007（7 天国债逆回购）成交额，四舍五入到整数。表中写成 `上证成交额=GC007成交额`。该右侧口径对应国债逆回购成交额，央行公开市场 7 天逆回购操作量仅写入 JSON 供参考。 |
| 涨停热点前 3 | 东方财富涨停池的所属行业计数，保留涨停家数不少于 3 家的行业，导出时取前 3 个，格式如 `电池7小金属3`。 |
| 威廉指标 LWR | 用上证指数日 K 计算：窗口 9 日，`RSV = (HHV - 收盘) / (HHV - LLV) × 100`，再按 3 日平滑得到 LWR1。表中显示为 `R` 加整数部分，例如 `R76`。 |
| 连板梯队 | 东方财富涨停池连板数统计 2 板至 7 板家数；一字板用全市场日线判断（开=高=低=收且涨停），并剔除 ST。表中写成 `2+3+4+5+6+7+一字`。 |
| 涨停分档 | 东方财富涨停池按代码分档：`30cm-20cm-10cm`。北交所计入 30cm，创业板 / 科创板计入 20cm，其余计入 10cm。 |
| 跌幅分档 | baostock 沪深全市场日线（不含北交所），格式 `-20cm跌停+10cm左右跌幅+10%~20%跌幅`。20cm 跌停为创业板 / 科创板收盘跌停家数；10cm 左右跌幅为非 20cm 且涨跌幅 ≤ -9.5% 的家数；第三档为 20cm 个股跌幅位于 10% 至 20% 之间、且未跌停的家数。 |
| 融资净买入 | 东方财富融资融券汇总 `RZJME`（融资买入 − 融资偿还）。当日盘后通常尚未公布，Excel / 网页显示「待公布」，由次日 `daily_update.py` 自动补录。 |
| 两市主力资金 | 上证主力净流入与深证成指主力净流入之和。表中「流入」列显示绝对值整数，方向由红绿表示。 |
| 中信期货 IF | 中金所成交持仓排名中，中信期货在 IF 当月合约（最近仍有持仓的合约）上的多单、空单持仓及增减，格式 `多单±增减=空单±增减`。 |
| 红绿配色 | 上涨、净流入、持仓增加用红色；下跌、净流出、持仓减少用绿色。上证收盘 / 涨跌幅、主力净额 / 净占比、融资净买入、两市主力资金按正负着色。`上证成交额=GC007` 左侧跟随上证当日涨跌，右侧跟随 GC007 当日 K 线阴阳（收盘不低于开盘为红）。涨停分档为红，跌幅分档为绿。IF 多单、空单分别按各自增减着色。 |

KDJ、机构资金、多空、R85、备注、30 分钟 / 60 分钟多空等手工栏保留在表格中，脚本不自动填写。

## 使用方法

建议使用 Python 3.10 及以上版本。在项目根目录执行：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 单日抓取

```bash
python fetch_market_stats.py
python fetch_market_stats.py --date 2026-12-30
python fetch_market_stats.py --date 2026-12-30 --save stats_2026-12-30.json
```

未指定日期时，抓取最近一个已收盘交易日；若当天是交易日且尚未到 15:05，则使用上一交易日。

### 每日更新与补录

```bash
python daily_update.py
python daily_update.py --date 2026-12-30
python daily_update.py --backfill-only
```

`daily_update.py` 会抓取目标交易日并写入 `stats_YYYY-MM-DD.json`，再检查全部历史 JSON，把已经公布的融资净买入补进去，最后重建 Excel 与网页。`--backfill-only` 只做融资补录和本地重建。

### 导出 Excel 与网页

```bash
python export_excel.py
python export_web.py
```

生成结果分别是 `A股盘后大盘统计.xlsx` 和 `web/index.html`。打开网页后点击「复制表格」，只会复制最新一期表头下一行，不含表头。

### 可选发布到 Dropfly

在本地自行创建 `web/.dropfly_api_key`，写入 Dropfly API Key。该文件已被 `.gitignore` 忽略，不在仓库中。

```bash
python export_web.py --publish
python daily_update.py --publish
```

发布时会把 `web/index.html` 和 `web/` 下的验证 `.txt` 一起上传。
