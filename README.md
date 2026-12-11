# 观市 · A 股盘后投研工作台

下班后打开观市，可以回答三个问题：今天有哪些股票值得跟踪，当时为什么选它们，如果照着做，扣完费用到底赚了多少。观市把收盘候选、次日计划和模拟成交保存在一起。隔几天再看，也能回到当时的那份记录。

[打开线上工作台](https://stock.wangjinkun333.me/) · [本机运行](#本机运行) · [系统架构](#系统架构) · [跟单怎么算](docs/scorecard-attribution.md)

![观市看盘工作台，左侧为自选股，中间为行情与 K 线，右侧为评分和操作](docs/images/ui-watch-light.png)

## 收盘后的十分钟

| 时间 | 打开哪里 | 带走什么 |
| --- | --- | --- |
| 2 分钟 | **看盘**，查看持仓和自选的异动 | 哪只股票触及计划价、放量或跌破支撑，值得今晚多看一眼。 |
| 3 分钟 | **选股 · 预测**，切换股票池和观察周期 | 查看趋势、量价、动量、基本面四项评分和整手预算。冻结当日候选，留存当时的排名、价格和理由。 |
| 2 分钟 | **每日复盘**，写下明日计划 | 把准备观察的价位和条件写进计划卡。想试验时可提交模拟委托，之后能核查是否成交。 |
| 3 分钟 | **每日复盘 → 到期成绩单**，展开候选跟单明细 | 同时看信号表现、实际买卖和费用。点击订单号可跳到原始委托，再返回同一份复盘。 |

短线波段看 5–10 日，中线趋势看 20–60 日。**5 日、20 日成绩单**则在固定交易日数后复核收盘候选。观察期用来约定何时回头看，评分本身没有给出盈利概率。

<details>
<summary>查看选股雷达和盘后计划界面</summary>

![选股页的候选排序、量化维度和价格区间](docs/images/ui-screener.png)

![每日复盘页的持仓体检和次日计划](docs/images/ui-review.png)

</details>

## 一张卖单，怎样分给两次跟单

在下面的受控模拟账户里，同一只股票分两次各买了 200 股，成本不同。后来一张卖单按 620.00 元卖出 400 股。点开候选看它分到了多少，再点订单号，就能看到整张单的实际金额。两张截图来自同一张卖单。

| 账目 | 第一批 200 股 | 第二批 200 股 | 原单合计 |
| --- | ---: | ---: | ---: |
| 卖出成交额 | 124,000.00 | 124,000.00 | 248,000.00 |
| 卖出费用 | 94.24 | 94.24 | 188.48 |
| 卖出现金净流入 | 123,905.76 | 123,905.76 | 247,811.52 |
| 扣除买入成本及买卖费用后的已实现盈亏 | +23,879.76 | +3,874.56 | **+27,754.32** |

![桌面复盘中的候选批次、卖出分摊、费用与逐笔盈亏](docs/images/ui-ledger-review.png)

<details>
<summary>查看手机成交卡片，展开原始卖单后可直接返回复盘（390 × 844）</summary>
<p align="center"><img src="docs/images/ui-ledger-order-mobile.png" width="320" alt="手机模拟委托记录中的第 3 号卖单，成交额 248,000.00 元，费用 188.48 元"></p>
</details>

回看昨天时，今天的加仓留在今天。缺少可核验的历史收盘价时，页面保留股数和费用，标出估值缺失。旧单的成交先后无法确定时，账户合计和能够确定的批次金额各自保留，无法确定的对应关系显示待核对。[逐笔对账口径与算例](docs/scorecard-attribution.md)

「标记跟进」记录个人判断。「跟单已成交」只在截止日已有对应买入成交时显示。提交委托、撤单或替换持仓都不会改写个人标记和备注。

手动和自动模拟都与沪深 300 指数（000300）比较。竞技榜按共同首日的净值起算，至少有两个共同净值日才排名。账户详情从各自启动时算起，包含首日建仓费用。手动账户的收益曲线和回撤扣除已记录的外部资金变动。缺少对应日期的指数收盘价时，曲线断开，缺少起点或终点时不报超额收益。策略历史回测沿用沪深 300 ETF（510300）。

## 系统架构

![观市系统架构图。桌面和手机浏览器连接 Python 服务。行情网关接收行情，评分、模拟撮合与收益归因在服务内完成。数据保存到本机 SQLite 或多用户 PostgreSQL，AI 解读为可选项。](docs/images/architecture-visual.jpg)

| 从哪里开始读 | 负责什么 |
| --- | --- |
| [行情网关](market_feed.py) · [历史研究库](research_history.py) | 工作台查询东方财富与腾讯行情。历史研究使用 BaoStock、指数成分文件与周快照，保存数据来源和日期。 |
| [量化评分](quant_v2.py) · [自动模拟](quant_auto.py) | 为候选评分、冻结信号，按规则推进独立的模拟账户。滚动样本外评估见[研究模型](research_model.py)。 |
| [工作台与账本](workbench_v2.py) · [HTTP 接口](live_http.py) | 记录委托、成交、费用、公司行动和持仓调整。按查看日回放，连接账户原单与候选批次。 |
| [存储](db_backend.py) · [认证](auth_service.py) | 个人使用 SQLite。多人部署使用 PostgreSQL，为每名用户分配独立 schema，统一管理登录和邀请。 |
| [模型接入](llm_provider.py) · [本机研究助手](local_planner.py) | 按配置提供自然语言解读。候选、费用和盈亏由行情、规则与账本计算。 |

## 本机运行

需要 Python 3.12 和 Git。首次启动使用本机 SQLite。下面的命令关闭收盘定时归档，适合先体验界面。

```sh
git clone https://github.com/yaoziyaoguai/smart_stock_helper.git
cd smart_stock_helper
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python guanshi.py serve --no-schedule
```

打开 [本机工作台](http://127.0.0.1:8765/)。个人账本默认位于 `~/.guanshi/personal.sqlite3`。想试用一个单独的账户，可执行 `.venv/bin/python guanshi.py --db ./trial.sqlite3 serve --no-schedule`。

**需要每天自动归档时**，用 `.venv/bin/python guanshi.py serve --after 20:30` 启动，让进程保持运行。调度器按上海时间和交易日历工作。当天在前瞻窗口归档的记录标为 `forward`，历史补录标为 `backfill`。行情接口可用性会影响数据何时到齐。

**多人使用时**，配置 `DATABASE_URL`、`GUANSHI_AUTH_REQUIRED=1` 和 HTTPS 的 `GUANSHI_PUBLIC_ORIGIN`。首次部署可通过 `GUANSHI_BOOTSTRAP_ADMIN_EMAIL` 与 `GUANSHI_BOOTSTRAP_ADMIN_PASSWORD` 创建管理员，再从设置页管理邀请。此仓库的生产流水线会运行测试、构建同一提交的镜像、备份数据库并检查上线后的服务。[部署脚本](scripts/deploy-guanshi.sh) · [GitHub Actions](.github/workflows/ci-cd.yml)

## 数据与模拟的边界

- 收盘冻结记录和历史回填分别标记。回放以所选日期为截止日，历史周成分名单的精度取决于当时取得的文件。
- 模拟盘有资金、可卖份额、整手、交易日和费用约束。免费行情无法复原交易所排队次序或真实滑点。挂单、成交和撤单都只影响模拟账户。
- 看图可以使用复权价格。历史账户估值需要同日期可核验的原始价格，送转和现金红利另作记录。示例金额展示记账方法，策略表现需要独立验证。

## 开发与验证

在仓库根目录运行。PostgreSQL 集成测试需要专用测试数据库，通过 `TEST_DATABASE_URL` 指定；CI 会创建独立 PostgreSQL 15 实例。

```sh
.venv/bin/python -m unittest discover -v
node --check live.js
node --check auth.js
node --test quant.test.cjs paper.test.cjs watch.test.cjs
```

[产品与验收记录](PRODUCT.md) · [MIT 许可证](LICENSE)
