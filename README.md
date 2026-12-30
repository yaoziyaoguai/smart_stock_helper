# 观市 · A 股个人投研、量化选股与三本账复盘工作台

**面向白天上班、没有时间盯盘的 A 股个人投资者：下班后用 10 分钟看清盘面攻守、筛出同业高分候选、按本金算清整手股数与破位最大亏损，并用三本独立账持续复盘。**

观市把复杂的行业中性多因子计算、跨资产风险平价控仓、除权除息对账和券商交割单解析留在底层，把前台收敛成普通股民一眼能看懂的行动页面。

手动模拟盘、自动量化舱、实盘交割记账**三本账物理隔离**。**观市不连接券商自动下单，也不代客理财。**

[打开线上工作台](https://stock.wangjinkun333.me/) · [盘后十分钟闭环](#收盘后的十分钟) · [核心界面导览](#核心界面导览) · [系统架构](#系统架构) · [本机运行](#本机运行) · [数据与模拟边界](#数据与模拟的边界)

![观市 3 分钟今日简报：一屏展示盘面攻守红绿灯、建议总仓位上限、持仓风险报平安，以及按 50 万本金和 1.5% 单笔风险预算自动算好的整手股数与破位亏损金额](docs/images/ui-brief.png)

*界面截图均来自本机隔离演示空间，图中股票、行情、模拟委托与收益仅作功能演示，不构成任何投资建议。*

---

## 为什么做观市

大多数股票工具走向两个极端：要么是满屏技术术语、需要自己写代码调参的专业研究终端，要么是只有模糊口号、算不清真实手续费与整手门槛的聊天框。

观市围绕个人投资者最常遇到的六个实际问题设计（重点覆盖 **20 万 / 50 万 / 100 万** 主流本金场景）：

1. **现在适合进攻还是防守？** —— 先看全市场涨跌温度、沪深 300 趋势状态与建议总仓位上限，逆风期先控仓。
2. **今天该重点看谁、为什么是它？** —— 采用 **V3 行业中性多因子 + 160 日 K 线深评**，同业内部比估值、盈利质量、筹码拥挤度与趋势效率，直接标出 `Alpha A–D · 同业前 X%` 并提示追高乖离与 45 日大额解禁风险。
3. **我的本金能买多少手、看错最多亏多少钱？** —— 切换 `20万 / 50万 / 100万`（或输入自定义本金），按 A 股整手规则（主板 100 股、科创板 200 股起）和 `1.5%` 单笔止损风险预算，直接算出可买股数、含佣金印花税成本与跌破止损线的最大亏损额 `¥`。
4. **不懂量化代码，怎么试跑稳健策略？** —— 内置 **全天候核心-卫星 50/50 双舱**（50% 跨资产 ETF 轮动底仓 + 50% 股票主力策略卫星舱），一键创建两个独立模拟舱按 `T+1` 真实开盘价推进；已证伪的高回撤策略移入折叠研究对照架并禁止建舱。
5. **实盘券商交割单怎么复盘？** —— 原生支持主流券商导出的 `.xls` / `.xlsx` / `CSV` 交割单免改表直导（自动识别表头、忽略逆回购与理财归集流水），在周月总结中对比「计划内交易 vs 临时起意无计划交易」的真实净盈亏。
6. **没有配置外部大模型能不能用？** —— 所有选股、回测、算仓、对账均由本地确定性引擎计算；AI 问答在未配置密钥或上游额度耗尽时自动无感切换**本地量化规则与白话投研百科**，核心功能零损可用。

![观市盘后 10 分钟投研闭环与三本账物理隔离](docs/images/workflow-10min-loop.jpg)

---

## 第一次使用

打开右上角的 **🧭 玩法引导**，选「读评分，设提醒」跟着聚光灯走一遍；想自己浏览可随时按 `Esc` 或点「跳过」。

| 想解决的事 | 直达入口 | 第一个动作 |
| --- | --- | --- |
| **3 分钟看清全局** | [3 分钟今日简报](https://stock.wangjinkun333.me/live.html#brief) | 看盘面红绿灯与持仓警报，切 `50万` 档位核对候选股整手股数与止损亏损额 `¥`，顺手点「记明日计划」。 |
| **看透一只股票** | [盯盘 · 看股](https://stock.wangjinkun333.me/live.html#watch) | 搜代码或拼音首字母，看前复权 K 线支撑/压力/止损虚线、四维短板与仓位试算条，底部可直接问「什么是止损？ROE 怎么看？」。 |
| **横向挑出更优股** | [选股雷达](https://stock.wangjinkun333.me/live.html#screener) | 按预设条件筛选沪深 300 / 中证 500 / 中证 800，勾选两只候选股打开**并排 PK** 逐项对比估值、动量与风险。 |
| **管住明日纪律** | [复盘 · 计划](https://stock.wangjinkun333.me/live.html#review) | 检查持仓与自选体检，填入触发价与破位止损价；次日收盘自动核验是否触价，也可一键转模拟条件单（OCO）。 |
| **试跑全天候策略** | [自动量化舱](https://stock.wangjinkun333.me/live.html#trade?tab=quant) | 试跑「核心-卫星 50/50 均衡组合」或「全天候自适应阿尔法」，对比不同历史选股范围与 3 倍滑点压力测试后再建模拟舱。 |
| **核对实盘交割单** | [实盘交割记账](https://stock.wangjinkun333.me/live.html#personal) | 直接上传券商 `.xlsx` / `.xls` / `CSV` 交割单，独立核算税费与净现金，绝不混入模拟盘盈亏。 |

桌面支持键盘流：按 `/` 查全 A 股票，`⌘ K` / `Ctrl K` 快速跳转任意页面，`?` 查看快捷键；选股榜支持 `j` / `k` / `Enter` / `f` / `c` / `p` 切行、看图、加自选、加入 PK 和记计划，看盘页支持 `[` / `]` 切换自选股。手机端底部导航与 `390×844` 触屏卡片均针对单手浏览做了零横向溢出适配。

---

<a name="核心界面导览"></a>

## 核心界面导览

````
① 今日简报 (#brief) ──► ② 选股与双股 PK (#screener) ──► ③ 个股深评与试算 (#watch) ──► ④ 核心-卫星双舱与三本账 (#trade / #personal)
````

### 1. 个股深评、点位试算与白话投研副驾（`#watch`）

看盘页在同一屏内给出前复权 K 线（含自动绘制的关注支撑带、目标压力位、破位止损线及分红/财报/解禁事件锚点）、四维评分拆解、`20万/50万/100万` 风险预算整手试算条，以及 `7×24` 模拟委托与投研问答。

![个股看盘工作台：中间为带支撑/压力/止损点位线的前复权日 K 线与公告排雷雷达，右侧为四维评分拆解、50 万风险预算仓位试算条与本地白话投研百科问答](docs/images/ui-watch-copilot.png)

### 2. 全天候核心-卫星 50/50 双舱与策略货架（`#trade?tab=quant`）

针对不懂编写策略的个人投资者，自动量化中心按实时盘面温度与本金给出适配方案，提供 **50% 跨资产 ETF 动量轮动底仓 + 50% 股票策略卫星舱** 的一键双舱组合，用跨资产低相关性压低单一股票多头回撤；每套模拟舱独立记账、支持随时暂停、归档与恢复。

![自动量化中心：顶部清晰区分手动模拟盘、自动量化舱与实盘交割记账三本账，中部提供 50 万本金核心-卫星 50/50 均衡与稳健防守双舱一键启动](docs/images/ui-quant-core-satellite.png)

### 3. 手机触屏自适应与双股横向 PK（`390 × 844`）

手机端与桌面端共用同一套零构建代码，自动切换触屏聚焦栏、卡片式选股榜与双列紧凑 PK 弹窗，方便通勤途中用 3 分钟完成简报速览与候选对比。

<p align="center">
  <img src="docs/images/ui-brief-mobile.png" width="320" alt="手机端 3 分钟今日简报：盘面攻守红绿灯、温度与总仓位上限一目了然">
  &nbsp;&nbsp;&nbsp;
  <img src="docs/images/ui-pk-mobile.png" width="320" alt="手机端双股横向并排 PK 弹窗：同屏对比总分、同业 Alpha 分位、估值、ROE 与止损距离">
</p>

---

<a name="盘后只有十分钟时"></a>

## 收盘后的十分钟

登录后可从「3 分钟今日简报」或收藏 [今晚先看](https://stock.wangjinkun333.me/live.html#actions?view=tonight) 开始每日晚间例行检查：

| 用时 | 去哪里 | 看完再决定 |
| --- | --- | --- |
| **2 分钟** | [3 分钟今日简报](https://stock.wangjinkun333.me/live.html#brief) / 今日待办 | 先看盘面攻守红绿灯与建议总仓位上限，确认现有模拟持仓、实盘登记持仓和自选股有无触及止损或解禁警报。 |
| **3 分钟** | 今晚先看 / [选股雷达](https://stock.wangjinkun333.me/live.html#screener) | 核对收盘日期，切到自己的本金档位，对比两只入选候选的同业 Alpha 排名与基本面短板，展开「何时需重看」确认失效条件。 |
| **2 分钟** | [盘后 3 步复盘](https://stock.wangjinkun333.me/live.html#review) | 为真正打算跟踪的 1–2 只股票记下明日触发价与破位止损价；没有把握的买点直接留空休息。 |
| **3 分钟** | 到期成绩单 / [周月总结](https://stock.wangjinkun333.me/live.html#periodic) | 回看 5 日、20 日前候选与计划的真实兑现情况；做过模拟跟单或导入过实盘交割单的，点开原单逐笔核对税费与纪律偏差。 |

### 用小本金先算清整手门槛与两种回测范围

**先算最低需要多少钱。** 在「今晚先看」填 `30000` 元、单只上限 `25%`，每只最多分配 7,500 元。若样本股最低买 200 股（科创板门槛），按收盘价 25 元加上 5.05 元模拟买费，合计 **5,005.05 元** 可正常买入；若改填 2 万元本金（单只上限 5,000 元），连同买费即超预算，系统会直接标明超预算原因而不会静默凑单。

**再比较两种历史选股范围。** 在股票策略卡点「按本金试跑」，保持本金与参数不变，分别对比「成交额前 36 + 持仓（近似实时活跃池，含幸存者偏差提示）」与「历史周名单 · 全池（按当时中证指数真实周成分回放）」，同时查看万分之五与 **万分之十五（3 倍滑点压力）** 下的扣费净收益衰减。

<p align="center">
  <img src="docs/images/ui-tonight-mobile.png" width="330" alt="手机端按本金与单只上限做整手含费预算核对">
  &nbsp;&nbsp;&nbsp;
  <img src="docs/images/ui-backtest-ranges-mobile.png" width="275" alt="同本金同区间对照历史周名单全池与活跃股近似池回测">
</p>

<details>
<summary>名单空了、显示「待核实」或回测没有两行对照，怎么判断原因？</summary>

- **没有符合条件的变化**：短线波段、中线趋势、低换手研究各从前三名中最多取一只，按代码去重，跳过已有风险标记或超过单票预算的股票，只看新入选或排名上升的变化。
- **记录待核实**：短线和中线读取本账户当晚的收盘留档，低换手读取当晚留存的研究排名。缺档绝不用事后历史回填冒充当晚前瞻记录。
- **金额与默认档位**：量化中心「按本金试跑」与顶部推荐栏试跑默认采用 **50 万元**，策略卡静态基线保留 **100 万元** 示例，所有试跑弹窗均支持 **20万 / 50万 / 100万** 一键切换。
- **观察期说明**：短线波段参考 5–10 交易日，中线趋势参考 20–60 交易日，候选成绩单固定在 5、20 个交易日后回看。评分与观察期限不预测何时盈利，也不代表盈利概率。

</details>

<details>
<summary>查看更多桌面选股雷达与盘后三步复盘截图</summary>

![选股雷达按评分排列候选，勾选两只后页面底部出现并排 PK 入口](docs/images/ui-screener.png)

![复盘页从市场综述开始，接着检查持仓与自选，点填入计划继续制定明日计划](docs/images/ui-review.png)

</details>

---

## 系统架构

观市采用**零前端构建、单 Python 3.12 进程、双存储引擎（SQLite / PostgreSQL 15）**的极简架构：没有引入微服务、外部消息队列或重型前端打包链，一台笔记本或一台 2C4G 云服务器即可完整运行全部实时看盘、回测、模拟撮合与后台静默数据维护。

![观市 V3 全天候投研工作台系统架构图（Nano Banana 3 绘制）](docs/images/architecture-visual.jpg)

[查看高清架构图](docs/images/architecture-visual.jpg) · [查看 SVG 矢量架构图](docs/images/guanshi-architecture.svg)

### 核心数据流与代码锚点

想核对任何一项数字的来龙去脉，可直接顺着下面的模块读源码：

| 想核对的事 | 源码调用链 | 关键工程边界 |
| --- | --- | --- |
| **3 分钟简报与个股评分怎么算？** | [双源行情与 PIT 容灾](market_feed.py) → [四维深评与 V3 行业中性 Alpha](quant_v2.py) → [今日简报聚合](today_brief.py) / [分页核验](screener.py) | `#brief`、`#screener`、`#watch`、`#review` 四处共用同一套 `blend_bar_score_with_alpha` 截面融合口径，拒绝跨页分值割裂。 |
| **自动策略回测与模拟舱如何对齐？** | [周成分与 16 列 PIT 财报库](research_history.py) → [组合回测与核心-卫星双舱](quant_auto.py) → [次日开盘撮合](quant_open.py) | 实盘自动舱拼接本地 `research.bars (≤T-1)` 与实时全池快照，消除 36 股截断；开盘必须拿到未复权真实开盘证据才成交。 |
| **三本账与分批卖单怎么按分对账？** | [手动模拟与 OCO 条件单](workbench_v2.py) / [券商 Excel/CSV 解析](personal_statements.py) → [实盘账本](personal_book.py) → [周月与纪律归因](periodic_review.py) | 手动模拟、自动策略舱、实盘交割凭证物理分表；全部费用按分四舍五入，历史已确认收益绝不因后续加减仓被篡改。 |
| **样本外因子有没有过拟合？** | [滚动样本外与 IC 检验引擎](research_eval.py) / [同资金选股实验室](selection_lab.py) | 内置带 20 日隔离带的 Anchored Purged Walk-Forward、5 相位偏移离散度与 Newey-West `t` 检验；已证伪策略强制收进研究对照架。 |

<details>
<summary>更多模块职责与后台静默调度时间表（上海时间）</summary>

| 层级 | 核心文件 |
| --- | --- |
| 前端原生视图 | [工作台骨架](live.html) · [主工作台交互](live.js) · [3 分钟简报](today_brief.js) · [实盘记账](personal.js) · [周月总结](periodic.js) · [选股实验室](selection.js) · [新手引导](guide.js) · [今日待办](actions.js) |
| 服务与安全 | [CLI 与归档入口](guanshi.py) · [HTTP 网关与定时调度](live_http.py) · [PBKDF2 认证与邀请码](auth_service.py) · [双数据库适配层](db_backend.py) · [调度健康](scheduler_health.py) |
| 数据与模型 | [BaoStock 防封禁采集](provider_baostock.py) · [组合风险与欧拉波动拆解](wb_analytics.py) · [多模型 SSRF 防护适配](llm_provider.py) · [证据摘要](ai_facts.py) |

开启后台调度（不带 `--no-schedule`）后，服务按上海时间自动执行：
- **09:32 起**：同步自动模拟舱当日开盘成交（`open-v2`）；
- **盘中交易时段**：低频巡检到价提醒与模拟条件单 / OCO 触发；
- **15:05 / 15:10 起**：执行收盘候选冻结与自动策略舱收盘信号生成（遇上游抖动在 **23:30 前**自动退避重试，多租户共享单次日终指数深评）；
- **20:30 / 20:45 起**：采集每日归档快照，并按最旧缺口轮转增量补齐免费东财季报与行业快照；
- **非交易静默时段（避开工作日 `08:55–15:35` 与 `20:00–21:15`，含周末全天）**：后台守护线程按每 25 分钟一小批、`≥1.25s` 串行节流、偶发限流自动退避 6 小时的防封禁策略，在独立持久化影子库分两阶段自动补齐 **3 年及 12 年（2015 年起）中证 800 + 6 大核心 ETF + PIT 行业与 16 列财报**，100% 校验封口后原子切换上线并刷新内存缓存（可通过 `GUANSHI_AUTO_BACKFILL=0` 关闭，实时进度见管理员 `GET /api/admin/ops-health`）。

</details>

---

## 本机运行

只需 Git 和 **Python 3.12**（macOS / Linux），默认使用本机 SQLite，无需安装 Node.js、无需配置外部大模型密钥即可启动完整工作台：

```sh
git clone https://github.com/yaoziyaoguai/smart_stock_helper.git
cd smart_stock_helper
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python guanshi.py serve --no-schedule
```

浏览器打开 [http://127.0.0.1:8765/](http://127.0.0.1:8765/) 即可使用。默认个人账本位于 `~/.guanshi/personal.sqlite3`；若想与个人真实记账完全隔离试用，可指定独立数据库文件：

```sh
.venv/bin/python guanshi.py --db ./trial.sqlite3 serve --no-schedule
```

- **`--no-schedule` 仅关闭后台定时任务**（日报归档、提醒巡检、收盘留档、自动策略定时同步与静默历史回填），前台看盘、选股、回测、模拟委托与交割单导入均可正常使用。
- 日常长期运行时，停止试用进程后执行 `.venv/bin/python guanshi.py serve --after 20:30` 即可开启完整盘后调度。

<details>
<summary>准备本地历史研究库与查看调度状态</summary>

个人版在账本同目录使用独立的 `research.sqlite3`。可先用 `.venv/bin/python guanshi.py research-status` 查看覆盖状态；首次手动准备研究库可执行：

```sh
.venv/bin/python guanshi.py research-history --start 2023-12-01 --end 2026-12-28 --universe hs300
```

若开启日常 `serve`（未禁用 `GUANSHI_AUTO_BACKFILL`），服务也会在晚间和周末静默时段自动在影子库中渐进补齐 3 年与 10 年+ 中证 800 历史研究库，无需手工盯守。`GET /api/v2/patrol/health` 可查看当前账户的提醒巡检、收盘冻结与策略同步健康度。

</details>

<details>
<summary>多人云端部署（PostgreSQL 15 + 受邀注册 + 自动备份回滚）</summary>

多人环境配置 `DATABASE_URL`、`GUANSHI_AUTH_REQUIRED=1`、`GUANSHI_STATE_DIR=/data/.guanshi` 与 HTTPS `GUANSHI_PUBLIC_ORIGIN`。首次启动可通过 `GUANSHI_BOOTSTRAP_ADMIN_EMAIL` 与 `GUANSHI_BOOTSTRAP_ADMIN_PASSWORD` 初始化管理员账号，随后在「设置」页签发邀请码。每个注册用户拥有独立的 PostgreSQL `user_<id>` Schema，共享只读 `research.*` 历史库。详见 [部署脚本](scripts/deploy-guanshi.sh) 与 [CI/CD 流水线](.github/workflows/ci-cd.yml)。

</details>

<details>
<summary>可选 · 同花顺同行财报核对与公开样本质量观测</summary>

需要深度比对同行三年合并报表与公告披露日时，可按提示隐藏输入个人 [同花顺 API Key](https://fuyao.aicubes.cn/admin/) 生成离线核对报告（密钥切勿写入仓库或命令行历史）：

```sh
.venv/bin/python guanshi.py hithink-check --codes 600519,000858 --report "$HOME/guanshi-study.html"
```

生成的 HTML 离线可读，也可在工作台「选股雷达 → 今晚先看 → 加载离线报告」中载入当前浏览器标签页内存做交叉核对（刷新或退出即清空）。固定 30 只样本观测、盘后自动更新与多人共享只读配置详见 [同花顺接入计划](docs/hithink-data-plan.md)：

```sh
.venv/bin/python guanshi.py hithink-observe --directory "$HOME/guanshi-study/ths30"
.venv/bin/python guanshi.py hithink-observe --directory "$HOME/guanshi-study/ths30" --status
.venv/bin/python guanshi.py serve --hithink-dir "$HOME/guanshi-study/ths30" --hithink-auto --hithink-follow 600519,000858
```

PostgreSQL 多人环境下默认关闭，仅在确认数据授权允许后由管理员显式开启 `GUANSHI_HITHINK_MODE=shared-read` 或 `shared-auto`。

</details>

---

## 选股雷达里的数字怎么看

在 [选股雷达](https://stock.wangjinkun333.me/live.html#screener) 中，**股票池总数 → 筛选条件命中数 → 当前展示行数**全程一一对应、可溯源：

- **名单为什么变少**：所有生效筛选条件均以顶部胶囊展示，点 `×` 移除单项或点「全部重置」即可恢复全池；切进细分行业板块或自选池时会自动清空旧搜索词，ST 风险排除默认保持开启。
- **盘口快评 vs K 线深评**：首屏秒开展示基于实时截面与研究库尾窗融合的评级；勾选「站上 MA20」或开启「K 线深评」后，系统逐批核验 160 日复权 K 线并显示核查进度，点进任意股票看 K 线后返回仍停留在原浏览位置。
- **看到「待核实」**：说明上游暂时缺少日线、财务披露日或解禁核验数据，系统如实标记缺口，绝不拿 `0` 填充缺失财报或静默伪造高分。

---

## 选股实验室

在 [选股雷达 → 选股实验室](https://stock.wangjinkun333.me/live.html#screener?view=selection) 中，使用同一份历史周成分名单、相同交易规则与税费，横向对比四套选股规则在不同本金下的真实净值曲线、最弱月份、前三大贡献股剔除压力测试与万分之十五滑点测试。

![选股实验室：同资金四组规则净值对照、逐日回撤曲线与整手预算检查](docs/images/ui-selection.png)

<details>
<summary>查看手机端实验室深色曲线与当晚前瞻封存口径</summary>

<p align="center">
  <img src="docs/images/ui-screener-mobile.png" alt="手机端按评分排序展开候选卡核对指标" width="310">
  &nbsp;&nbsp;&nbsp;
  <img src="docs/images/ui-selection-mobile.png" alt="手机深色模式逐日对照与压力测试" width="310">
</p>

- **历史滚动复核**：每 15 个交易日调仓、最多 6 席，按 242 个交易日滚动窗口对照沪深 300 ETF（`510300`）。
- **当晚前瞻观察**：交易日 20:30 后仅在当日真实归档与研究库均就绪时封存当晚排名，缺档不补；满 20 个交易日后按原始开盘价与模拟税费独立核算前瞻配对表现。实验室纯只读，不会修改默认策略或创建委托。

</details>

---

## 一张卖单，怎样分给两次跟单

模拟账户与成绩单严格遵循 **FIFO 批次按分对账**。例如先后以 `500 元`、`600 元` 各买入 `200 股` 同一标的，随后用一张卖单以 `620 元` 全部卖出 `400 股`：

| 金额（元） | 第一批（200 股 @ 500） | 第二批（200 股 @ 600） |
| --- | ---: | ---: |
| 买入含费支出 | 100,026.00 | 120,031.20 |
| 分摊卖出成交额 | 124,000.00 | 124,000.00 |
| 分摊卖出税费 | 94.24 | 94.24 |
| 分摊卖出净收款 | 123,905.76 | 123,905.76 |
| **批次已实现净盈亏** | **+23,879.76** | **+3,874.56** |

整张卖单成交 `248,000.00 元`，扣税费 `188.48 元`，账户实际入账 **`247,811.52 元`**，两批合计净盈利 **`+27,754.32 元`**。从任一候选批次点订单号均可直达同一张原始卖单，分毫不差。详见 [逐笔对账口径与算例](docs/scorecard-attribution.md)。

![桌面复盘中的候选批次、跨批卖单分摊、税费与逐笔净盈亏](docs/images/ui-ledger-review.png)

<details>
<summary>查看手机端原始卖单凭证与三步交互教学（390 × 844）</summary>

<p align="center">
  <img src="docs/images/ui-ledger-order-mobile.png" width="300" alt="手机模拟委托记录中的原始卖单明细">
</p>

| ① 看评分短板设提醒 | ② 按登记时点回看账本 | ③ 追溯原始分红与税费凭证 |
| :---: | :---: | :---: |
| <img src="docs/images/ui-score-guide-mobile.png" width="260" alt="看股教学高亮四项分数与止损参考位"> | <img src="docs/images/ui-history-guide-mobile.png" width="260" alt="实盘记账按上海时间回看当时已实现净收益"> | <img src="docs/images/ui-proof-guide-mobile.png" width="260" alt="周月复盘点开原始分红与买卖凭证"> |

</details>

---

## 数据与模拟的边界

- **严格区分前瞻留档与事后回填**：当晚按时封存的记录标为 `forward`，事后补录标为 `backfill`；历史查看日严禁混入未来成交或未披露季报（严格校验 `pub_date ≤ trade_date`）。
- **A 股真实费用与微观交易约束**：模拟盘执行 `T+1` 交割、涨跌停封板不可买/卖、停牌冻结、除权除息自动校准与整手约束；2026-12-13 起执行新版按分模拟费率（佣金万分之 2.5 最低 5 元、股票双向过户费与卖出印花税，参考[上交所收费说明](https://one.sse.com.cn/onething/gptz/)与[中国结算深市收费表](https://www.chinaclear.cn/zdjs/fbzyls/202506/ab6384ba25514554a7eceaee3e521032/files/深圳市场证券登记结算业务收费及代收税费一览表.pdf#page=3)）。实盘交割记账只认券商单据实收费用（支持多费项分列、OOXML 数字日期与多工作表选择核对），不套用模拟费率。
- **风险提示**：免费公开行情无法还原交易所真实撮合排队次序与盘口冲击成本；策略在历史样本或滚动样本外测试中的表现受限于区间与成分覆盖，**历史回测与模拟收益均不代表未来真实投资表现。**

---

## 开发与验证

在仓库根目录执行完整回归测试（PostgreSQL 15 多租户测试通过 `TEST_DATABASE_URL` 指定专用测试库，CI 会自动拉起隔离的 PostgreSQL 15 服务跑满全量双库套件）：

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m unittest discover -s . -p "test_*.py"
for file in *.js *.cjs scripts/*.cjs; do node --check "$file" || exit 1; done
TZ=UTC node --test
```

<details>
<summary>桌面与手机真实浏览器自动化验收与请求耗时诊断</summary>

使用本机 Chrome 与 Playwright 在全新隔离临时库上验证桌面（`1440×900`）与手机触屏（`390×844`）全链路交互：

```sh
.venv/bin/python -IB scripts/check_ui.py --case onboarding --evidence-dir "$(mktemp -d)/onboarding"
.venv/bin/python -IB scripts/check_ui.py --case radar --evidence-dir "$(mktemp -d)/radar"
.venv/bin/python -IB scripts/check_ui.py --case quant --evidence-dir "$(mktemp -d)/quant"
.venv/bin/python -IB scripts/check_ui.py --case opportunities --evidence-dir "$(mktemp -d)/opportunities"
.venv/bin/python -IB scripts/check_ui.py --case ledger --evidence-dir "$(mktemp -d)/ledger"
.venv/bin/python -IB scripts/check_personal.py --evidence-dir "$(mktemp -d)/personal"
.venv/bin/python -IB scripts/check_periodic.py --evidence-dir "$(mktemp -d)/periodic"
```

所有核心接口均输出 `Server-Timing`（`queue` / `db` / `auth` / `app` / `encode`），也可在工作台「设置 → 最近请求耗时」中直接查看本标签页最近 6 次请求的真实阶段耗时。

</details>

[产品演进与完整验收记录](PRODUCT.md) · [逐笔对账算例](docs/scorecard-attribution.md) · [首次体验归档](docs/first-session-walkthrough.md) · [MIT 许可证](LICENSE)
