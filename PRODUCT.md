# 观市 · A 股投研工作台

面向个人投资者的 A 股投研工作台。盘后先核对市场、持仓和自选，再记下一交易日的观察条件。手动模拟、自动策略与券商交割凭证分账保存。

## 全项目对抗审计 13 项根因闭环与可复现实证基准 · 2026-12-30

- **P0 账本、风控、体检诚实性与副驾隐私加固（`personal_statements.py` / `personal_records.py` / `today_brief.py` / `today_brief.js` / `quant_auto.py` / `workbench_v2.py` / `live.js`）**：
  - **01 券商多费项列序无关与跨版预览校验**：将 `经手费`（`handling`）、`证管费`（`regulation`）、`规费`（`reg_fee`）与 `其他费用`（`other`）升级为主表头独立字段，杜绝第二费用列被静默丢弃；仅有独立明细项时按分相加，汇总列与子项并存时先凭 `费用合计`/`净发生额` 校验包含或独立关系，缺总费/净额无法判明包含关系时明确报错阻断确认；解析版本升级为 `cn-statement-v2` 并纳入 `preview_token` HMAC，阻断旧版预览令牌越界确认。
  - **02/11 简报持仓体检与精选候选诚实降级**：`_inspect_personal_holdings_readonly` 严格区分应查总数、实时已核验、过期参考（`quality="stale"`，缺 `quote_at` 标 `时间未知`，绝不伪造请求当前时间）与取价/读账失败（`personal_holdings_unchecked > 0` 或 `book_error` 时 `status="warn"`、`coverage_scope="partial_books"`/`"degraded"` 并提供一键「重试体检」）；`_build_opportunities_with_status` 仅捕获 `MarketDataError` 输出 `opportunities_status="unavailable"` 与重试入口，不归咎用户筛选条件且不吞编程异常。
  - **03 组合回撤保护统一控仓与三端对账（零改动 7 个冻结文件）**：新增 `_compute_drawdown_basket_targets`，当 `max_drawdown_stop_pct > 0` 且收盘净值较峰值回撤达阈值时，对续持仓位（经 `pending_trims` 及冻结 `quant_open._sell(weight > 0)` 原生部分减仓通道）与空余新席位统一按满席基准×`0.5`（叠加 `adaptive_alpha` 大盘系数与行业上限）计算目标权重，非定期调仓日触线次日开盘即执行减半，连续触线严格幂等不二次砍半，`current_signals` 手动跟单预览同步减半；默认关闭（`0`）时三年全策略逐日曲线与交易 100% 零变化。
  - **04 投研副驾个人交易信息出站隔离**：扩展 `_PRIVATE_CHAT` 与 `_public_turn` 覆盖阿拉伯/中文数量（股/手）、买价/成本价/均价及历史双边（`user` + `assistant`）回显；混合提问仅保留白名单公开研究意图出站，纯个人持仓盈亏提问直接走本地零外发引擎，同时放行「券商板块」「200 股最低手续费怎么算」等公共投研问答。
- **P1/P2 评分顺序无关性、日线连续性、PIT 财报边界、Excel 多表日期与可复现实证（`workbench_v2.py` / `market_feed.py` / `research_history.py` / `live_http.py` / `quant_v2.py` / `research_eval.py`）**：
  - **05/12 评分与打开顺序无关及全池/同行分位透明化**：补齐 `_SNAP_SIG_FIELDS` 全部 V3 财务与 `trade_date` 字段并将 `research_revision` 纳入 `_SCORED_POOL_CACHE` 键；`_lookup_cached_pool_alpha` 固定对照池优先级（支持 `#watch?code=...&pool=csi800` 显式继承来源池，默认固定 `hs300` 优先）并核验交易日与财报披露日，使**同对照池、同周期、同交易日且同为 K 线深评口径**下各入口分值与打开顺序无关；`quant_v2` 新增 `sector_peer_count` 与 `sector_ranked`（同业有效样本 `<3` 只或缺行业时不冒充「同业前 X%」），徽标与触屏点按提示统一明确 `Alpha A=全池前20%、B=前45%、C=前75%、D=后25%`。
  - **06/07/08/09 数据时点与调度完整性**：新增 `_are_adjacent_trading_days` 拦截跨缺失交易日将真实涨跌幅误折算为 `prev_close / last_close` 除权比例，并禁止落后 `stale` 图表压过更新的 `research.bars`；`market_feed.batch_fundamentals` 按 `as_of_day` 隔离缓存并过滤 `fin_pub_date > as_of_day` 的未来财报；`research_history._advance_existing_enrichment_through` 停止未查源虚增 `enrichment_state.through_date`；跨年日历未确认 `(True, False)` 时返回 `calendar_unconfirmed=1` 并记录 `scheduler_health` 待核原因，不提前锁死 `last_eod_day` / `last_auto_day`。
  - **10 Excel 多工作表与 OOXML 数字日期序号**：原生解析 `xl/workbook.xml`（`date1904`、工作表顺序与隐藏状态）及 `xl/styles.xml`（内置/自定义日期时间 `numFmtId` 与前导零编码格式），检测到多张非空工作表时明确列出表名与行数并阻断静默单表导入，前端 `#personal` 提供一键工作表切换预览。
  - **13 可复现选股与组合回撤实证（只读 `research.sqlite3`，`SHA-256 = 4ae55d7e84b7c57ef51b21244ccef102d5f65dab0d80a3b2ba5ddedc8d071a8a`，`revision = baostock-weekly-v2-7c604b3eef66fd3c68b3fbb05e77004b7e496c8a9dc2c4fd54ea63d2df3c6a47`）**：
    - `research_eval.factor_ic_decay_eval` 新增 `non_overlap_mean_ic` 与 `non_overlap_hit_rate`，严格区分 `step=10` 重叠窗口均值与 `step=20` 非重叠窗口均值（`hs300` 历史周成分，`T+1` 可买开盘价入场剔停牌/涨停，单边成本合 `15 bps`）：三年全区间（`2023-12-01..2026-12-28`）中线单股静态基线 `20d` 非重叠 Rank IC 为 `+0.0172`（`37` 期，`step=10` 重叠均值 `+0.0315`），V3 在线 65 日尾窗拼接 `alpha_score` `20d` 非重叠 Rank IC 为 **`+0.0899`**（`37` 期，胜率 `70.3%`，重叠均值 `+0.0898`，`t_NW = +3.24`），融合 `total_score`（`trend`）非重叠 Rank IC 为 **`+0.0758`**（胜率 `73.0%`）；后半段 `2025-06-03..2026-12-28`（`19` 个非重叠 20 日期）单股基线非重叠 Rank IC `+0.0406` -> V3 在线 `alpha_score` **`+0.0717`**（`step=10` 重叠 37 期均值 `+0.0791`，`t_NW = +2.46`）、融合 `total_score` **`+0.0668`**。*局限说明*：该三年沪深 300 研究库已用于前期因子筛选与多轮回归核查，上述结果属于同库历史回放/保留段复核而非全新未见前瞻样本。
    - 50 万本金三年组合回撤保护（`max_drawdown_stop_pct=15` vs 关闭，万 5 滑点+真实税费，`hs300` `weekly`）：`adaptive_alpha` 最大回撤 `20.23% → 17.81%`（收益 `+97.91% → +77.27%`），`multifactor_core` 最大回撤 `19.38% → 17.15%`（收益 `+58.37% → +50.15%`），`steady_momentum` 最大回撤 `29.72% → 22.49%`（收益 `+144.30% → +119.03%`，回撤超 15% 且仓位 >60% 天数由 `166` 天降至 `3` 天），`low_vol_value` 最大回撤 `23.24% → 20.13%`（收益 `+58.28% → +55.61%`，超限高仓天数由 `126` 天降至 `5` 天）——回撤刹车以牺牲反弹初期部分仓位换取深跌段敞口收敛，维持默认关闭、由用户按风险承受力显式开启。
  - **第十二轮双端零剧透小白盲测收口（`workspace.css` / `workbench_v2.py` / `personal.js` / `periodic_review.py` / `periodic.js` / `live.js` / `live.html` / `scripts/check_tours.cjs`）**：① 修复 `<=768px` 手机 `#screener` 候选卡内加长 `.alpha-pill` 越出名称列遮挡涨跌幅的问题，并在 `check_tours.cjs`（`320px/390px`）固化无碰撞像素断言；② 增强本地投研副驾（`adapter is None`）零外联识别提问点名的单股代码/中文简称（同时保持页面 `facts` 新鲜度令牌避免误触整页重绘）、本机核算口述股数与买价的浮动盈亏及止损距离、支持单股测算与小白概念百科同答，并避免「明天能卖吗 / 单票买几成仓位」误落入空模拟组合；③ `#personal` 多表 Excel 待选表阶段消除误导性「错误 1」黄框、保留原生文件框已选状态、去黑话（隐藏 `cn-statement-v2`、标明经手/证管规费与未关联计划说明），`#periodic` 实盘复盘顶置 `receipt_summary` 本期已平仓实盘净收益汇总并与计划触发价纪律归因清晰分层。全量隔离验证 `931` 项 Python 测试、`57` 项 JS 测试与 `19` 组双视口浏览器回归通过。

## 业界对标 Tier-0 / Tier-1 核心短板闭环：V3 在线选股恢复、免费财报自愈管线、券商原表直导与全景实盘策略舱 · 2026-12-29

- **Tier-0A · V3 截面 Alpha 在线预测力恢复、研究对照策略禁建舱与副驾边界加固（`quant_v2.py` / `screener.py` / `today_brief.py` / `workbench_v2.py` / `quant_auto.py` / `live.js`）**：
  - 修复 `score_cross_section_alpha` 在东财实时快照有 `ocf_per_share` 但缺 `cfo_to_or` 时将 `0.15` 毛利率权重退化为死常数 `50.0` 的四分支公式缺陷；`workbench_v2._scored_pool` 零网络拼接内存缓存的 `research.bars` 近 65 日因果前复权尾窗 + 当日快照传入 `score_pool_batch(..., bars_by_code=...)`，并在 `blend_bar_score_with_alpha` 支持按截面经验分位环 `_ALPHA_CS_RING` 用真实日 K 重算 `micro_crowd` 与 `on_in_mom`，使同对照池 K 线深评口径对齐（2026-12-30 审计进一步补齐跨日/跨池缓存校验与非重叠 Rank IC 复现口径，详见上节）。
  - `quant_auto.create_bot` 与 `launch_staggered_bots` 服务端硬拦截 3 套已证伪负期望的 `research_control` 策略（`short_reversal` / `turtle_breakout` / `rsrs_timing`），前端 `#q-research-shelf` 标明「仅供对照 · 禁建舱」并禁用回测弹窗启动按钮。
  - 收窄 `workbench_v2._PRIVATE_CHAT` 正则误杀，放行「券商板块」「25 元」「200 股」「50 万本金仓位」及长英文词等公共投研提问，纯个人持仓诊断自动分流零 Token 本地规则引擎且严守 `test_copilot_boundary` 隐私红线。
- **Tier-0B · 纯免费数据源管线自愈、多租户日终 `O(1)` 提外层与运维健康探针（`provider_baostock.py` / `Dockerfile` / `research_history.py` / `market_feed.py` / `workbench_v2.py` / `live_http.py`）**：
  - `provider_baostock.py` 接入 `GUANSHI_STATE_DIR`（容器持久化至 `/data/.guanshi`）跨发版保留冷却锁，并为长会话 `10001001` 未登录错误增加单次节流自动重登重试；`research_history.enrich_research` 按 `(prev_through_date, code)` 轮转补最旧缺口。
  - `market_feed.py` 新增 `set_research_fallback_target` 与 `_load_research_pit_snapshot`，在东财 `datacenter-web` 限流或中证 `.xls` 失败时无缝降级至本地/PG `research.financials` / `industries` / `members` PIT 快照并同报告期回填 `cfo_to_or`。
  - `workbench_v2._precompute_shared_eod_snapshot` 将多租户日终 `hs300` 60 股深评提到租户循环外共享（500 租户由 `30,000` 次降为 `60` 次）；`live_http.py` 补齐 `09:32` 晨间开盘同步、放宽 `15:05/15:10` 重试窗至 `23:30`、新增 `20:45` 每日免费东财季报增量补齐，并提供管理员专属 `GET /api/admin/ops-health`。
  - 新增零封禁低频静默历史回填调度（`provider_baostock.gentle_pacing` + `research_history.step_auto_backfill` + `live_http._auto_backfill_bg_worker`）：避开交易日 `08:55–15:35` 与 `20:00–21:15` 高峰窗口、在独立守护线程中利用晚间/凌晨与周末全天每 25 分钟（跨发版继承落盘间隔）以 `>=1.25s` 串行间隔（覆盖 SDK 2000 行翻页节流、修复 BaoStock 0.9.4 `recv()==b""` 死循环与翻页静默截断，偶发 `10001011` 立即退避 6 小时）在持久化 `/data/.guanshi/staging_csi800_*.sqlite3` 影子库分两阶段回填（先 3 年 `csi800` `2023-12-01..latest`，再 12 年 `csi800` `2015-01-05..latest`，东财季报预扫移出会话锁、`20:45` 日常轮转限定 `baostock_max_items=0`、18:30 前封顶未结算日并快速拦截全市场空表、追平新股补完财报且目标锁内防回退核验后经 `sync_sqlite_research_to_pg` / SQLite `backup()` 原子替换上线并联动清理 `market_feed` / `workbench_v2` / `quant_auto` 派生缓存；同步修复 `market_feed._load_research_pit_snapshot` 漏引 `closing`）。
- **Tier-1A · 主流券商 `.xls/.xlsx/CSV` 免改表直导、`#brief` 实盘持仓只读体检与 `#periodic` 纪律对照（`personal_statements.py` / `personal_records.py` / `personal.js` / `today_brief.py` / `today_brief.js` / `periodic.js`）**：
  - `personal_statements.py` 原生支持 `.xlsx`（防 XXE / 4MB 解压炸弹）、BIFF8 `.xls`、HTML 表格伪 `.xls` 与 CSV/TSV，前 15 行自动寻表头、跳过底部合计、解包 `="000001"` 前导零并自动忽略逆回购/现金理财归集流水；保留默认按分恒等校验并提供显式勾选/一键重试兼容券商分批成交四舍五入均价。
  - `#brief` 新增 `_inspect_personal_holdings_readonly` 严格只读扫描实盘记账持仓破止损、深回撤、急跌与事件排雷并输出真实 `coverage_scope`；`#periodic` 新增 `[data-discipline-summary]` 计划内已平仓净盈亏 vs 无计划临时起意交易对照卡。
- **Tier-1B · 实盘策略舱全成分股零风暴拼接面板与组合回撤断路器（`quant_auto.py` / `live.js`）**：
  - `_load_stitched_research_live_stock_panel` 拼接 `research.bars (<=T-1)`（因果 QFQ 折算 + 股→手成交量量纲统一）与单次 `pool_snapshot (T)`（含停牌股无损保留），仅对基准与 `<24` 只新进缺档股按需拉图，彻底消除实盘自动舱 `max_stocks=36` 流动性截断。
  - `run_portfolio_backtest` 与 `open-v2` 实盘信号引擎同步支持可选 `max_drawdown_stop_pct`（组合回撤触线自动减半目标仓位，零改动 7 个冻结文件），回测弹窗提供单行业上限 `35%` 与组合回撤保护 `15%` 显式风控控件。
- **第九/十/十一轮双端小白真机走测收口与跨零点容灾加固（`market_feed.py` / `quant_v2.py` / `quant_auto.py` / `workbench_v2.py` / `today_brief.py` / `screener.py` / `live.css` / `live.js` / `README.md`）**：
  - 修复 `1440×900` 桌面复盘 STEP 3 计划表第 7 列横向裁切（`<=1520px` 自动上下排布）；`_answer_beginner_concept_question` 补齐本金×单价×股数实时算账与分仓指南；`_is_ignored_direction` 覆盖带后缀逆回购/理财流水；`resolve_local_stock_names` 零外联透传实盘账本与周期复盘股票中文简称；手机端预览自动收起底部 Toast、选股栏显式标注快评/深评口径，并按本机非标端口隔离 `guanshi_session_<port>` 消除同机多端口 `401` 互踢。
  - 根因修复第十一轮跨零点走测新暴露的 4 项夜间/SWR 隐蔽问题：① 同交易日 `15:05` 收盘后腾讯批量快照时钟（`16:14`）切回东财交易所结算时钟（深市 `15:34` / 沪市 `16:11`）不再误标 `out_of_order`（同源、盘中及跨日倒序仍严格拦截）；② 新增 `quant_v2.effective_tradable` 贯穿快评、截面批量评分、选股核验与个股深评，消除 SWR 窗口期（`stale_quote=True, raw_tradable=True`）把正常交易标的误标「破位回避」及休市 `7×24` 预埋挂单误报 `400`（盘中撮合与持仓落库盯市仍严格要求非 stale 新鲜报价）；③ 东财 `push2his` 与腾讯 `ifzq` 夜间同时触发 WAF `501` 时自动微退避重试并支持从就绪 `research.bars` 无前视回退前复权日 K（含 `quant_auto._load_stitched_research_live_stock_panel` 基准 `sh.510300` 本地拼接），保障核心-卫星双舱与策略建舱夜间 `200 OK`；④ AI 副驾支持行内 `` `code` `` 标签渲染并在 `ai_facts` 刷新重绘时无缝保留最新回答气泡，`#brief` 仓位上限对齐 `suggested_pos_cap_pct` 且盘后同日温度不因短时熔断闪烁黄灯，`#import-choice` 支持单次 `Esc` 关闭，手机 `#watch` 首屏直达 `#brief`；同步升级图文并茂的 `README.md` 与 Nano Banana 3 V3 架构图及 10 分钟闭环信息图。
- **验证范围**：隔离 SQLite 全量 `921` 项、临时 PostgreSQL 15.17 全量 `921/921` 项、`node --test` `56/56` 项、双视口 Playwright 回归与第十一轮跨零点双端真机复测（桌面 `1440×900` + 手机 `390×844`）`0 errors / 0px overflow` 全部通过。

## 全链路小白真机体验打磨与 AI 无感本地降级闭环 · 2026-12-29

- **AI 额度无感收口与 18 类小白多概念白话问答（`live_http.py` / `workbench_v2.py` / `live.js` / `today_brief.py`）**：
  - 全站隐藏面向普通用户的 AI 配额胶囊与剩余额度提示，非管理员 `#settings` 展示极简就绪卡片；`/api/v2/ai/{stock,chat,review}` 在上游 429/502/503 或配额耗尽时自动无感静默切换本地结构化规则引擎（`local_fallback: true`，同步补齐 `ai_digest` 与白话概念百科 `_answer_beginner_concept_question`，支持单句多概念拆解）。
- **小白试用八轮全场景修复与双端细节收口（`quant_v2.py` / `quant_auto.py` / `wb_analytics.py` / `live.css` / `workspace.css` / `guide.js` / `personal.js` / `periodic.js` / `selection.js` / `hithink_view.js` / `auth.html`）**：
  - 修复 `quant_v2.blend_bar_score_with_alpha` 评级映射（`strong_bull`）使 `#brief` 精选卡片规避高分误标 `avoid`；`today_brief.py` 对 `avoid` 标的不再追加「入低吸区」标签，科创板按最低 `200` 股起算破位风险提示，支持自定义本金（如 `35万`）胶囊联动；
  - 新增 `quant_auto.unarchive_bot`（`POST /api/v2/quant/bots/<id>/unarchive`）与 `#q-archived-shelf` 已归档策略舱恢复架；
  - 修复手机 `390×844` `.pk-table[data-pk-cols="2"]` 双列挤压、选股实验室 `.sl-form` 本金输入框裁切、网格复选框右漂移、`#watch` 盯盘提醒角标同步、`#periodic` 股票中文名称补齐，并清理模拟归因页「欧拉风险贡献」术语。
- **验证范围**：隔离 SQLite 全量 `911` 项（非 PG `793/793` 通过）、临时 PostgreSQL 15 全量 `910/911` + 独立 `test_feed_perf` `13/13` 通过、`node --test` `56/56` 通过、19 组双视口 Playwright 回归与第八轮双源隔离真机全页面盲测（桌面 137 步 + 手机 78 步）`0 errors / 0px overflow` 通过。

## 四路实证调研与代际升级：V3 行业中性选股、核心-卫星双舱、滚动样本外引擎与 3 分钟今日简报 · 2026-12-29

- **量化底座与数据根基加固（`research_history.py` / `provider_baostock.py` / `research_eval.py`）**：
  - 修复只读审计新发现的 2 项底层数据隐患：① 强制 ETF（`CORE_ETF_CODES` 及 `sh.51/sh.56/sh.58/sz.15`）入库与加载时 `is_st = 0`（拦截 2026 年 1,428 行 ETF 误标 ST）；② 将 `_step_causal_factor` 复权因子偏离容忍度由 `0.50..2.00` 收紧至 `±0.5%` 并阻断 `m_raw >= 1.0` 时的无拆股因子负向漂移（同步覆盖 `sz.302132` 伪暴涨与 `sz.000002` `2025-01-09` 负向微跌），并补齐 6 大核心 ETF `securities` 元数据。
  - `provider_baostock.py` 新增 `BaoStockCooldownError`（命中 `10001011` 立即中止并按 `HOME` 持久化冷却时间，杜绝盲目重试加重限流）及真实接口串行节流器（`0.42s`，mock 测试保持 `0.0s`）。
  - 新增纯标准库零依赖评估引擎 `research_eval.py`（直接复用 `quant_auto._MarketPanel`，热态 `< 3s`），内置带 20 日隔离带的 Anchored Purged Walk-Forward、5 相位起始日平移离散度与非重叠 `T+1` 开盘（剔停牌/涨停）Spearman Rank IC / ICIR / Newey-West `t` 检验。
- **V3 行业中性多因子选股升级（`quant_v2.py` / `market_feed.py`）**：
  - 扩容 `_ENRICH_PREFIX_MAX` 至 `2048` 消除中证 800 缓存抖动；`market_feed.batch_fundamentals` 零额外请求透传 `fin_stat_date`（仅当 `roe` 来自真实季报 `WEIGHTAVG_ROE` 时挂接，绝不挂到隐含 ROE）、`gp_margin`、`ocf_per_share` 与 `cfo_to_or`；`_score_fundamental` 对 `03/06/09` 季报累计 YTD ROE 自动按 `{3:4, 6:2, 9:4/3}` 年化，根治一季报/中报期季节性误判。
  - 上线经 Discovery（`2023-12..2025-05`）与 Holdout OOS（`2025-06..2026-11`）独立复算验证的 `score_cross_section_alpha`（PIT 行业中性估值/盈利质量 + 营收净利一致性 + 反换手拥挤/反高波偏度 + 20 日隔夜/日内拆分，替换原负 IC 放量追高项），20 日样本外 Rank IC 由 `-0.001 / +0.008` 提升至 **`+0.085 ~ +0.087`**（OOS ICIR `+0.62`，`t_NW +3.14`，Top10 P90 回撤由 `15.5%` 压降至 `7.6%–8.4%`）；在 `score_pool_batch` 中对真实多行业股票池（`len >= 20` 且有效行业 `>= 3`）无破坏融合 `total_score` 并输出 `alpha_grade` / `sector_percentile`。
- **策略货架排雷、拥挤度微调与核心-卫星双舱（`quant_auto.py` / `wb_analytics.py`）**：
  - 将经 Discovery 与 Holdout 双期证伪的 3 套负期望策略（`short_reversal` / `turtle_breakout` / `rsrs_timing`）标记为 `shelf_tier="research_control"`，移出 `build_quant_recommendations` 默认首推并折叠收纳于 `#q-research-shelf`（保持 8 策略 DOM 契约），同时为 `steady_momentum` 增加高波动/龙头集中度风险提示。
  - `adaptive_alpha` 接入严格因果的换手拥挤度微调（`+0.03 * z_crowd`，纯量价 100% 保持 `open-v2` 分精度一致，50 万 3 年 `weekly` `+90.35% → +97.77%`、最大回撤 `21.43% → 20.23%`、万 15 三倍滑点压力 `+77.59% → +86.85%`）。
  - 新增配对 2 舱 `open-v2` 全天候方案 `CORE_SATELLITE_PRESETS`（`balanced_50_50` 跨资产 ETF + 自适应阿尔法：50 万 3 年 `+70.14%` / 回撤 `12.8%` / 夏普 `1.22` / 卡玛 `1.48`，20 万档自动切换卫星 4 席防整手截断；`defensive_50_50` 跨资产 ETF + 低波价值：50 万 `+48.43%` / 回撤 `7.8%` / 卡玛 `1.77`），支持 `POST /api/v2/quant/core-satellite/launch` 单事务原子启双舱且零改动冻结 `quant_open.py`；`wb_analytics.py` 补齐 6 大核心 ETF 角色穿透标识。
- **3 分钟今日简报与全站本金风险预算试算器（`today_brief.py` / `today_brief.js` / `live_http.py` / `live.html` / `live.js` / `actions.js` / `guide.js` / `selection.js` / `workspace.css`）**：
  - 新增纯只读 `GET /api/v2/brief` 与原生 JS `#brief` 决策页（一屏呈现盘面攻守红绿灯与建议总仓位、持仓风险报平安、按 `20万/50万/100万` 本金与 `1.5%` 单笔止损风险预算实时算好的 A 股整手股数与最大亏损金额 `¥`）；精选卡片点击「记明日计划」就地打开 `openQuickPlanModal` 自动预填股票代码、支撑关注价、止损价与风险预算整手股数；看盘页 `#watch-actions` 与选股雷达常驻醒目 `#brief` 入口，看盘页 `.levels-grid` 下方嵌入零额外请求本金试算条，`selection.js` 补齐 `20万/50万` 档位，严格维持 4 顶栏导航、零新增跨页请求及全量 Playwright 契约。
- **收口闭环与本地研究库清洗升级（`research_history.py` / `quant_v2.py` / `screener.py` / `workbench_v2.py` / `quant_auto.py` / `wb_analytics.py`）**：
  - **三页 V3 评分统一闭环**：`quant_v2.blend_bar_score_with_alpha` 打通 `screener.Scan._batch` 深评与 `workbench_v2.get_stock_workbench`（经 `_lookup_cached_pool_alpha` 复核池子截面 V3 分位），个股看盘页新增 `Alpha A–D · 同业前 X%` 徽章并收敛 `<=2` 分微差提示，彻底消除 `#brief`、`#screener` 与 `#watch` 的分值割裂。
  - **进阶风控落地**：新增 `POST /api/v2/quant/bots/staggered` 与 `quant_auto.launch_staggered_bots`（严格门控总本金 `>= 50 万元`、周期调仓 `>= 9` 日与 `active + 3 <= MAX_BOTS_PER_USER` 事务锁，单事务原子启 3 个原生 `open-v2` 错峰子舱，零改动冻结 `quant_open.py`）；`wb_analytics.get_trading_analytics` 新增 `stop_loss_exposure` 并在组合风控页展示「持仓破位最大风险敞口（已设条件止损 vs 参考止损 8%，含预估卖出税费）」。
  - **本地研究库清洗与续更**：备份至 `~/.guanshi/research.sqlite3.bak-pre-20261229` 后执行 `repair_research_hygiene()` + `extend_research("2026-12-28")`，就地修复 2026 年 6 大核心 ETF 共 `1,428` 行 `is_st=1` 脏标、补齐 5 只核心 ETF `securities` 元数据、因果修复 `sz.302132` 与 `sz.000002` 共 `930` 行复权因子并留痕 `revision_notes`，研究库更新至 `2023-12-01..2026-12-28`（`335,451` 行，`416` 标的，新版本 `baostock-weekly-v2-7c604b3eef66fd3c68b3fbb05e77004b7e496c8a9dc2c4fd54ea63d2df3c6a47`；50 万 `adaptive_alpha` 复算 `+99.81%` / 回撤 `20.25%` / 万 15 `+90.38%` / 5 折 Purged WF `+102.80%`）。注：中证 500 历史周成分扩池途中遇 BaoStock 长会话 `10001001 用户未登录` 断连已自动事务回滚，待增加会话自动重登后可续跑。
- **本轮全量验证范围（`TZ=UTC` 隔离环境）**：SQLite 全量 **`909` 项通过**（`skipped=118`，`100.7s`）、临时本地 PostgreSQL 15.17 全量 **`909/909` 通过**（`0` 跳过、`0` 失败、`0` 错误，`150.8s`）、全量 `.js`/`.cjs` `node --check` 与 `node --test` **`55/55` 通过**、13 组既有真实 Chrome Playwright 双视口回归 + 新增 `#brief`/错峰 3 子舱/止损风险敞口双视口交互专测全部 `0 errors / 0px overflow` 通过，7 个冻结文件 `0` 改动、`guanshi.fingerprint()` 不变。

## 全仓 6 路实证深度审计与系统加固 · 2026-12-27

- **全仓 6 大子系统闭环加固（0 改动 7 个冻结文件，三年只读基线零漂移）**：
  - **手动账本、OCO 与实盘凭证（`workbench_v2.py` / `plan_reminders.py` / `alert_delivery.py` / `personal_records.py`）**：统一 `_build_history_sellable_for_code` 将历史买单从 `corp_basis_date` 折算至当前持仓尺度并前置于 `_order_oco_candidates` 与 `_match_conditional_rows` 复用（根治跨缩股漏止损、跨送转买日破 T+1 与 OCO 错腿触发）；补齐纯送转（`bonus_10 > 0, cash_10 == 0`）折算隔夜限价挂单、多笔对账循环传入实时内存余额 `available_cash_cents` 杜绝撞 `CHECK (cash >= 0)`、迟报除权跳过已按除权后行情棘轮上移的 `trailing_stop` 价格二次折算、`submit_order` 盘中涨跌停容差统一复用 `px_eps` 与全路径 `_to_shanghai` 时区归一；实盘凭证撤销错单后允许修改字段重导更正单（同时阻断原样重传复活）并按日终口径统一归并无时间批次余额；`alert_delivery.enqueue` 遇唯一键冲突回查差异并回退哈希键重试、`due()` 过期清理防队尾饿死。
  - **选股评分、组合归因与 AI 副驾（`quant_v2.py` / `wb_analytics.py` / `screener.py` / `workbench_v2.py`）**：`quant_v2._score_pool_item_uncached` 停止静默编造缺失的 `turnover_rate`/`volume_ratio`（缺项输出 `None` 并保留合法 `0.0`）；`wb_analytics.get_trading_analytics` FIFO 归因补齐缩股按最大余数法缩放、先按 `trade_date` 截断杜绝缺序号旧单早弹未来 `position_event`、深拷 `_FIFO_ATTR_CACHE` 嵌套字段并对超过 10 只持仓的波动率拆解输出 `uncovered_count` 与 `coverage_note`；`screener.Scan.page` 同步克隆 `metrics_ext`/`highlights`/`risks`；`workbench_v2` 的 AI 副驾 `create_trade_plan_card` 补传 `owner=action_center.workspace(db, user)` 并防 `rationale=None` 写入字面 `"None"`；`get_daily_review` 历史视图按 `created_at` 与 `plan_reminders.owners` 杜绝跨用户及未来核验/委托泄露；`freeze_closing_candidates` 拒绝在 K 线深评失败时封存 `bar_scored=False` 粗评；`_SCORED_POOL_CACHE` 接入 `PoolSnapshot._snapshot_rev` 彻底修复 `csi800` 中证 500 报价陈旧并保持暖缓存 `< 1.0ms`。
  - **自动量化引擎与回测一致性（`quant_auto.py`）**：`create_bot` 与 `sync_bot` 预取全部 6 只核心 ETF 除权除息事件以对齐未持仓核心 ETF 分红/拆股后的回测与 `open-v2` 选股；`_bot_etf_history_since` 覆盖持仓建仓日自动升级 `limit=640`，并允许超最大窗口且连续日 K 与昨日正式净值闭环锚定的长期持仓持续运行不卡死；`create_bot` 写事务内加锁复检 `MAX_BOTS_PER_USER` 消除并发 TOCTOU；5 个股票策略补齐 `(-score, code)` 确定性二级排序；同步加固 `_now_iso` 时区归一、`copy_signal_to_manual` 重放深拷贝及 `_load_research_panel` `_CACHE_EPOCH` 校验。
  - **行情并发、研究库因果与双库迁移（`market_feed.py` / `research_history.py` / `provider_baostock.py` / `scripts/migrate_sqlite_to_pg.py`）**：`pool_snapshot("csi800")` 接入独立 `pool:csi800` singleflight 与 `_POOL_COORD_EXECUTOR` + `_submit_io()` 嵌套检出彻底消除 `_IO_EXECUTOR` 线程饥饿死锁；`_TTLCache.get_or_load_with_state()` 消除 `stock_detail()` TOCTOU；闭合全部行情/图表/盘口/基础面缓存可变对象引用泄漏并引入 `PoolSnapshot._snapshot_rev`；`session_info()` 在 `TZ=UTC` 下将 naive 时钟视作上海墙钟，`_KeepAliveHTTPPool` 加固 IPv6 隧道、无 `Location` 3xx 拒收与 16 MiB 读取/流式解压上限；`research_history._append_day` 断层复检与停牌复牌分支统一走 `_step_causal_factor`；`provider_baostock._session` 防止 `bs.logout()` 异常掩盖业务报错；`migrate_sqlite_to_pg.py` 研究库迁移统一经版本核验或原子 `sync_sqlite_research_to_pg` 替换杜绝旧数据配新 `revision`，`V2_ACCOUNT_TABLES` 补齐 `v2_plan_reminders` 并采用无目标列 `ON CONFLICT DO NOTHING` 防二级唯一约束崩溃。
  - **HTTP/PG 连接池/LLM 安全/同花顺与部署（`db_backend.py` / `live_http.py` / `llm_provider.py` / `hithink_daily.py` / `deploy/nginx-stock.wangjinkun333.me.conf` / `scripts/deploy-guanshi.sh`）**：`llm_provider.py` 补齐公网 DNS 解析全量 `is_global` 校验、IP 钉扎（保留 TLS SNI）、禁重定向防跨主机透传密钥头、`4 MiB` 响应上限、改 `base_url` 不继承 `api_key_env`、多轮 Tool-Calling 协议规范化，并分离只读落盘配置解析（`_parse_store_dict` 零 DNS I/O，保障 `/api/v2/bootstrap` 与管理员清理历史条目不被失效域名锁死）与写入/激活/测试/外发四路径强制实时公网 SSRF 校验；`llm_provider` 与 `hithink_daily.patrol` 在 PG 下复用请求已持连接，且研究库拆分独立 `_PG_RESEARCH_SLOTS` 消除主连接池嵌套借连自死锁；`PgConnection` 在 `BEGIN`/`SAVEPOINT` 成功后压栈并在 `INERROR` 下显式回滚同步 `search_path`，`_translate_sql` 补齐美元引用/嵌套注释/`E'...'`/JSONB 操作符与带分号事务语句；`live_http.py` 脱敏 409 `IntegrityError` 并限制单次回填 `snapshot_dates <= 30`；`hithink_daily.patrol` 按 `include_index` 过滤管理员 `hs300` 摘要；Nginx 固定域名 301 重定向并设 `keepalive_timeout 10s`，`deploy-guanshi.sh` 校验 `RELEASE_SHA` 并以 `grep -Fvx` 精确过滤镜像。
  - **前端 12 模块交互与契约对齐（`live.js` / `guide.js`）**：修复 `/api/v2/candidates/backfill` 发送 `snapshot_dates` 对齐后端契约；为 `#q-sync-all-btn` 与单舱异步动作补齐 `navGeneration`/`tradeTab`/`isConnected` 守卫；明日计划表单区分买方手数与卖方/观察 `min="1" step="1"` 解除零股 `stepMismatch` 阻塞；将 `#quant-copy-dialog`（含倒计时定时器）、`#import-choice`、`#quick-dialog` 统一纳入 `hasOpenModal` / `closeActionModals` / `resetClientSessionState` 清理；补齐 IME 组合态防误触与全局 `/` 快捷键 `shortcutKeyAllowed` 门控。
  - **小白零源码试用专项体验打磨（`quant_auto.py` / `workbench_v2.py` / `live.js` / `live.css`）**：两轮独立零源码小白双视口验收闭环——跟单试算精准区分「策略权重预算不足 1 手（`weight_below_min_lot`，附实际可用现金对比）」与「账户现金不足 1 手（`insufficient_cash`）」；新建自动量化舱待执行买单新增一键「手动模拟跟单」按钮并补充实时池 vs 历史回测口径说明，同步改写量化策略与模拟归因页晦涩黑话（如 `MAD 去极值`、`尾部崩盘带迟滞带`、`股数加权持有期`）；看盘页接入「日线深评」标识与榜单快评分差解释（同步回写自选侧栏）、下单面板「改本金」直达入口/实时手数/非整百手行内校验；全站（含选股雷达、PK 弹窗表头、复盘 STEP 1 盘后综述、行业仓位暴露）统一映射原始国标行业编码（`C36/C38/C39/D45/J68` 等）为通俗中文简称；`#trade?tab=real` / `#trade?tab=personal` 直达路由统一归口至 `personal`；复盘页「填入计划」切至止盈/突破自动联动压力位并在计划表展示计划股数；桌面大盘温度文案取消省略截断、收紧顶部条块让 K 线尽早露头、Toast 下移底部居中不遮挡首行；手机 `390×844` 端回测目标 5 列表格重构为移动端卡片布局、2 股 PK 弹窗同屏零裁切、顶部大盘速览/领涨主线/今日行动计划价位全部自然折行零裁切。
- **本轮验证范围（全部在 `TZ=UTC` 隔离环境实测）**：隔离 PostgreSQL 15 全量 Python 测试 **`887/887` OK**（`0` 跳过、`0` 失败、`0` 错误，新增 45 项回归测试）、隔离 SQLite 全量测试 **`887` OK**（`skipped=118`，95.5s）、全部 29 个前端 `.js`/`.cjs` `node --check` 通过、`TZ=UTC node --test` **`52/52` 通过**（新增 5 项 VM 测试）、`bash -n scripts/deploy-guanshi.sh` 与 `devco-repository.json` 及 `guanshi.fingerprint()` 校验通过、三年只读 `research.sqlite3` 基线零漂移，以及真实 Chrome + Playwright 双视口（`1440×900` / `390×844`）8 组回归（`opportunities` / `quant` / `tours` / `ledger` / `radar` / `plan` / `patrol` / `import`）`0 errors` 全通过。

## 13 年 ETF 跨周期盲测、中证 800 多池底座与东财/BaoStock 混合财报 · 2026-12-26

- **零 BaoStock 量化三件套升级（`quant_auto.py` / `live_http.py` / `live.js`）**：
  - **可选 PIT 财报排雷保护（`financial_filter` / `#qbt-finguard`）**：接入东财/BaoStock 16 列无前视季报字段（`profit_yoy` / `revenue_yoy` / `cfo_to_or` / `debt_ratio`，严格按 `pub_date <= signal_date` 对齐，并通过 SQLite/PostgreSQL 元数据前置探测扩展列避免旧库 PG 事务中断），默认关闭（`False`，保持 `selection_lab.py`、`test_quant_settlement.py` 与既有回测基线不变，ETF 强制关闭）；开启后剔除业绩双杀（`profit_yoy < -20%` 且 `revenue_yoy < -10%`）或非金融高债失血（`debt_ratio > 75%` 且 `cfo_to_or < 0%`，银行/保险/证券/金融/资本市场行业自动豁免），并同步覆盖 `open-v2` 自动模拟舱（非破坏浅拷贝覆盖当日最新季报）。在本地 3 年 410 股真实研究库（50 万元）实测：`low_vol_value` `weekly` 由 `+57.11%`（回撤 `23.24%`、夏普 `0.89`、卡玛 `0.68`）升至 **`+69.66%`**（回撤 **`20.49%`**、夏普 **`1.03`**、卡玛 **`0.92`**，剔除 `1,483` 股次），`active36` `+86.03% -> +88.45%`；`multifactor_core` `active36` 回撤由 `20.46%` 降至 **`14.84%`**（卡玛 `0.90 -> 1.12`，收益 `+68.41% -> +60.27%`），但 `weekly` 收益由 `+58.82%` 略降至 `+55.13%`（回撤 `19.38% -> 21.94%`）；`adaptive_alpha` `weekly` 回撤由 `21.43%` 降至 **`19.52%`**（卡玛 `1.09 -> 1.18`，收益 `+90.35% -> +88.87%`），`active36` 回撤 `18.40% -> 17.39%`（卡玛 `1.72 -> 1.77`）。因不同策略在全池下存在收益/回撤权衡，产品默认保持关闭、由用户按需勾选。
  - **`etf_rotation` 零新增参数吊灯锁利 + 离场当日同步重排（解决 20 日相位敏感性）**：复用意图一致的 `adaptive_alpha` 既有 `2.8×ATR` 吊灯移动锁利（浮盈 `>= +12%` 激活，仅作用于风险 ETF、排除避险国债 `511010`），在风险 ETF 触发硬止损或吊灯锁利离场当日立即触发重排并排除当期退出标的、同步刷新 `last_rebalance_date`，并在 `_live_signals_for_bot` 预取全部 6 只核心 ETF 报价以确保 `open-v2` 与零滑点回测逐笔按分一致。实测 3 年官方 BaoStock 研究库（`2023-12-01` 至 `2026-12-25`）：50 万元由 `+39.24% / 回撤 17.92% / 卡玛 0.64` 升级为 **`+39.71% / 回撤 11.17% / 夏普 0.84 / 卡玛 1.03`**（76 笔，税费 `¥4,047.76`，万 15 压力 `+34.21% / 11.90%`；20 万 `+39.45% / 11.17%`、100 万 `+39.77% / 11.18%`），5 相位偏移（`+0/+4/+8/+12/+16` 交易日）回撤收窄至 **`11.17%–11.21%`**（带宽仅 `0.04pp`），收益区间 `+36.23% ~ +42.95%`；10 年纯未见样本外（`2014–2023`，5 相位）均值由 `+69.73%` 升至 **`+87.78%`**（回撤由 `17.63%–29.23%` 收敛至 **`18.42%–18.51%`**）。
  - **分段回测时间段快捷切换、多轮多模型终审全量加固与缓存隔离**：`POST /api/v2/quant/backtest` 透传并严格校验 `start_date`（拒绝非字符串/纯空白参数），`get_quant_overview` 暴露扣除预热期且通过完整周名单与成交额门槛的实际可回测 `research_pool_spans`、`research_span` 与按 6 只核心 ETF 共同有效日历独立计算的 `research_etf_span`（静态/残缺成分库返回 `None`，前端严禁跨池或 ETF 借用 `hs300` 跨度，可执行跨度严禁跨越行情空洞且不受无关股票历史长度拖延）。针对六轮多模型并行终审（Codex Astra 6.3 `xhigh`/`ultra` 与 Gemini Carbon `High`）检出的全部边界缺陷完成根因闭环并累计新增 213 项 Python 与 9 项 Node 回归测试：统一财报/ROE/行业 PIT 时点解析（兼容 `financial_pub_date` 等别名、无披露日快照/F10 ROE 标 `roe_undated` 严禁借用其他财报披露日回填前日、240 天统一时效、最新报告期与同期最新披露优先合并、超日线财报时间线保留、独立 `industry_cap_pct` 预加载、`_close_updates` 连贯刷新 `pe_ttm`/`pb` 并在亏损 PE 清空残留 ROE、东财 F10 稀疏按日落库不复制旧披露日字段并升级 `financials_eastmoney_v6` 仅按 `pub_date > ?` 清理旧库误复制副本保留当日 BaoStock 独立值、多页及首页 `[None]`/`IncompleteRead` 重试抛错不写完成标记、中证 800 SQLite `ON CONFLICT` 语法与 `ready` 版本原子保护、`sync_sqlite_research_to_pg` 固定读快照与目标 `_revision` 独立重算校验、`migrate_sqlite_to_pg` 全路径启用自动舱 ID 业务键优先重映射并在 `target_preserved` 保留目标手动账本时同步重映射迁入 `bot:*` 28 列 `v2_corp_actions_applied`）；精确 `Decimal` 缩股与 `share_listing_date`/跨批公告冲突转 `pending_verification`、未知上市日/派息日隔离、待上市份额上市日交付前持续可见且收盘推进期间高点与复买合并高点追溯、存量旧账已付分红兼容迁移（`BIGINT` 冲本额）防双算应收、同日跨批权益补齐与 `record_date` 登记日库存（含登记后清仓派息与迟补 `record_date` 双向重述、现金不足扣回在手动账本转 `pending_verification` 与自动舱抛 `MarketDataError` 杜绝负现金）、手动账户隔夜挂单跨缩股+派息一致折算/退冻与 `_raw_fill_terms` 非整比精确还原、历史原价补成交双向重述股息与跨普通单/条件单严守 T+1、`pending_verification` 买卖及转单全阻断与 `adjust_position_manual` 人工核准恢复（记录 `manual_cond` 避免先派息后缩股二次扣息并同步折算计划单）、`convert_plan_to_order` 先对账重读、成绩单多批缩股归零成本结转与 `:memory:` 高位魔数 Schema 哨兵；ETF 开盘（`at_open=True` 无前视、非 `fixture` 独立历史昨收审批、未来报价/脏报价原子剥离 `open_actions` 并锁死 `open=None` 与独立重算涨跌停、双超窗 ETF 缺前日 K 防 `q_prev` 抵销）与收盘/盘后首事务原子连续性校验（含 QFQ 断层拦截与持久原价跳变拦截）；`exact_ledger` 严格因果与预热期 QFQ 兼容；东财/腾讯/详情/快照四入口统一精确 `1e-6` 涨跌停刻度与清洗前高低价倒置/倒挂检出、缺现价非法昨收禁回填、全链路写/读入口及实时股票池/跟单预演 `corrupt_quote` 过滤、成交量三态（`volume_unknown`）与 `confirmed_suspensions` 停牌证据贯通 `panel_seq`/`_BACKTEST_CACHE`/`_SHOWCASE_CACHE`、`_TTLCache` 全线程协作接管消除 SWR×IO 循环等待与入队级 Epoch 驱逐防护（含前缀失效记录 4096 上限）、同批重复标的写权一致性与日线收益解耦；日历感知 `_research_etf_range` 空洞阻断与短缺口子段恢复、全区间 `_decision_bar_error` 门控、阻塞日隔离出权益曲线/回撤并在前端回测弹窗与预设截止日准确反馈 `signals_blocked`。
  - **本轮验证范围**：隔离 PostgreSQL 15 全量 Python 测试 **`842/842` OK**（`0` 跳过、`0` 失败、`0` 错误，涵盖全部 727 项 SQLite 用例与 115 项 PG 专测）、独立 SQLite 全量测试 **`842` OK**（`skipped=115`）、全部 29 个前端 `.js`/`.cjs` `node --check` 通过、`node --test` **`47/47` 通过**、`bash -n scripts/deploy-guanshi.sh` 与 `devco-repository.json` 及 `guanshi.fingerprint()` 校验通过，以及真实 Chrome + Playwright 双视口（`1440×900` / `390×844`）`opportunities` / `quant` / `tours` 回归 `0 errors` 全部通过。
- **6 大核心 ETF 10 年完全未见样本外（OOS）与 13 年全周期逐年盲测（零参数调整，50 万元，腾讯 `hfq` 真实历史日线 `2013-06-03` 至 `2026-12-25`）**：
  - **纯未见 10 年 OOS（`2014-01-02` 至 `2023-11-30`，2,413 交易日）**：新版 `etf_rotation`（`0dd1508`）万 5 累计 **`+80.76%`**（年化 `+6.12%`，相对沪深 300 超额 `+7.47pp`，最大回撤 **`17.23%`**，夏普 `+0.39`，卡玛 **`+0.36`**，胜率 `56.6%`，219 笔，税费 `¥18,477.76`；万 15 压力 `+66.09%` / 回撤 `19.12%`）；旧版 `etf_rotation`（`9c43994`）万 5 `+135.05%`（最大回撤 `37.27%`、水下 6 年 3 个月，卡玛 `+0.24`，414 笔，税费 `¥61,107.89`；万 15 骤降至 `+87.08%` / 回撤 `42.08%`）；沪深 300（`sh.510300`）`+73.29%`（回撤 `44.36%`，卡玛 `+0.13`）；6 只 ETF 等权月度再平衡 `+87.36%`（回撤 `35.13%`，卡玛 `+0.19`）。旧版 10 年绝对收益领先 100% 来自 2014–2015 杠杆牛，在 2016–2023 八年震荡/熊市中新版为 `+21.18%`（回撤 `17.23%`）显著优于旧版 `+3.06%`（回撤 `22.13%`）。
  - **13 年全周期（`2014-01-02` 至 `2026-12-25`，3,157 交易日）**：新版万 5 **`+187.07%`**（年化 `+8.42%`，超额 `+84.83pp`，最大回撤 **`17.23%`**，夏普 **`+0.57`**，卡玛 **`+0.49`**，286 笔，税费 `¥26,090.94`；万 15 **`+156.98%`**）；旧版万 5 `+245.65%`（回撤 `37.27%`，卡玛 `+0.27`，549 笔，税费 `¥86,995.97`；万 15 衰减 `88.70pp` 至 `+156.95%`）。全部 13 个自然年新版单年最大回撤均 `<= 15.15%`、最差单年仅 `-3.14%`（2022 熊市，同期沪深 300 `-18.19%`），20 万 / 50 万 / 100 万三档 OOS 收益一致（`+81.83% / +80.76% / +81.09%`）。
  - **审慎边界与已知局限（PASS WITH CAVEATS）**：① 20 日调仓存在相位敏感性（起始日平移 0/4/8/12/16 交易日，10 年 OOS 收益分布 `+44.79% ~ +83.13%`、最大回撤 `17.23% ~ 29.46%`）；② 单边快牛市（2014/2019/2020）因目标波动率与 MA60 滤波明显跑输沪深 300，且 2021-02 至 2024-04 曾水下 3 年 2 个月；③ 腾讯 `hfq` 对现金分红采用加法截距而非乘法再投资，会压低高分红标的（如 `sh.510880`）的波动率与复合收益，未来可考虑以 BaoStock 乘法复权复核并评估错峰分批调仓。
- **中证 800 多池研究底座与分段回测升级（`db_backend.py` / `provider_baostock.py` / `research_history.py` / `scripts/migrate_sqlite_to_pg.py` / `guanshi.py` / `market_feed.py` / `quant_auto.py` / `live.js`）**：
  - SQLite 与 PostgreSQL `research.*` 幂等新增 `zz500_weeks` / `zz500_members` 表及 `financials` 扩展列（`ocf_per_share` / `cfo_to_or_pct` / `debt_ratio_pct`）；支持 `guanshi.py research-history --universe {hs300,csi800} --max-items N`（含退市 0 行容错与全量可断点续跑）、`extend_research` 自动跟进中证 500 历史周成分、`research-sync-pg` 与 `migrate_sqlite_to_pg.py` 原子同步新表。
  - `research-enrich` 升级为高速年度+二分历史行业抓取及 **东方财富 + BaoStock 混合无幸存者偏差 PIT 财报引擎**（`--financial-source {auto,baostock,eastmoney}`，非破坏性 `COALESCE` 合并，严格 `pub_date >= stat_date`；在既有 BaoStock 退市记录完整保留前提下，`eastmoney` 模式无需登录 BaoStock 即可补齐在市股缺失的营收同比与每股经营现金流）。
  - `market_feed.py` 与 `quant_auto.py` 全面打通 `hs300` / `zz500` / `csi800` 多池（单次加载共享只读数组、按池隔离 `_MarketPanel` 视图、`zz500_members` 为空时严格保持旧版返回契约）、`run_portfolio_backtest(..., start_date=...)` 分段回测（保留 `start_date` 之前指标预热窗并透传 3× 滑点压力测试），前端 `live.js` 按 `research_pools` 动态开放对应历史研究库口径并移除硬编码「三年」措辞。
- **本地 410 股研究库东财 16 列非破坏性财报补齐与 `quant_v2` 实证**：
  - 备份 `~/.guanshi/research.sqlite3`（`~/.guanshi/research.sqlite3.bak-3y-20261225`）后执行纯东财 `research-enrich --financials --financial-source eastmoney`（联合 `RPT_LICO_FN_CPD` 与保留首次披露日的 `RPT_F10_FINANCE_MAINFINADATA`，0 次 BaoStock 请求，最终 `revision = baostock-weekly-v2-ca3824617f92df294e0f4a650a316392b340039f89e59e47af57a0663fbd45be`），`financials` 共 `7,296` 行、全部 16 列均已补齐：`revenue_yoy_pct` 由 `37.2%` 提升至 **`99.5%`（7,260 行）**、`ocf_per_share` 由 `0%` 提升至 **`99.1%`（7,229 行）**、`cfo_to_or_pct` 由 `0%` 提升至 **`99.4%`（7,253 行）**、`debt_ratio_pct` 由 `0%` 提升至 **`99.2%`（7,241 行）**，`net_profit_yoy_pct` `99.9%`、`roe_ytd_pct` `99.9%`，`COALESCE` 完整保留既有 `np_margin_pct`（`99.8%`）及退市股（`sh.600837` 10/10、`sh.601989` 13/13）。
  - 在 73 期无前视截面（`2023-12-01` 至 `2026-11-24`，21,864 股日）实测 `quant_v2`：真实 PIT 财报使价值陷阱/业绩承压排雷触发 `4,074`–`4,091` 次（18.7% 样本，此前 0 次），中线 `trend` 的 5 日 Rank IC `+0.0096 -> +0.0151`、Top10 20 日超额 `+0.33% -> +0.58%`；但单股静态评分整体 Rank IC 仍温和（`0.003–0.015`），定位维持为筛选与避雷辅助而非独立 Alpha 引擎。
- **本轮验证范围与已知阻塞**：
  - 隔离验证通过：SQLite 全量 Python 测试 `627/627` OK（`skipped=112` PG 专测，174.6s）、临时隔离 PostgreSQL 15 全量 Python 测试 `627/627` OK（`0` 跳过，285.2s）、全部 12 个前端 `.js` `node --check` 通过、`node --test` `37/37` 通过、`bash -n scripts/deploy-guanshi.sh` 通过。
  - **外部数据源阻塞**：本机出口 IP 临时触发 BaoStock `10001011 黑名单用户` 限制，遵守规则未绕过；待 IP 恢复后可执行 `research-history --start 2015-01-05 --end 2026-12-25 --universe csi800 --max-items 200` 分批回填 10 年中证 800 历史周成分与日线。

## 历史研究库底座与 3 年 ETF 轮动改造 · 2026-12-25

- **补齐免费历史研究数据底座与原子 PostgreSQL 同步（`db_backend.py` / `provider_baostock.py` / `research_history.py` / `quant_auto.py` / `guanshi.py` / `scripts/migrate_sqlite_to_pg.py`）**：
  - 在 SQLite 与 PostgreSQL `research.*` 双端幂等新增 `industries`（按 `effective_date` 记录行业变更史）、`financials`（按真实 `pub_date` 记录季报 ROE/毛利/净利/营收同比，比例统一转为百分点，空 `MBRevenue` 保持 `None` 不伪造 0）与 `enrichment_state`（断点续跑进度）。`_revision` 在扩展表为空时保持原指纹不变，有数据时自动纳入版本哈希。
  - 新增 `guanshi.py research-enrich [--etfs] [--industries] [--financials] [--max-items N]`（断点续跑补齐 6 大核心跨资产 ETF、稀疏探测+二分定位历史行业切换日、严格 `pub_date <= trade_date` 对齐季报与营收同比，且 `extend_research` 自动跟进全部已入库核心 ETF）与 `guanshi.py research-sync-pg --from <sqlite>`（及 `migrate_sqlite_to_pg.py --replace-research`，单 PG 事务原子替换并校验 `rows` 与 `revision` SHA-256 完全一致）。
  - **因果复权断层防护**：真实 BaoStock 烟测发现 `sh.510500` 在 `2024-05-17` 缺失早期折算基准（`backAdjustFactor` 由 `1.0` 跳至 `0.326220`，而真实未复权 `prev_close/preclose = 1.016034`，造成假 `-67.89%` 暴跌）。已在 `_read_prices`、`_append_day` 与 `reconcile_recent_factors` 统一加入纯因果 `_step_causal_factor` 连续性校验（仅在供应商跳跃相对真实除权比偏离超过 `0.5×–2.0×` 时按 `prev_factor × (prev_raw_close / raw_preclose)` 链式修复，6 只核心 ETF 全部 0 断层）。另在现有只读 `research.sqlite3` 中审计发现 1 处既有断层（`sz.302132` 在 `2025-02-18` 从 `1.0` 跳至 `5.975678`），按红线未擅自改写原研究库。
  - **真实 3 年 6 大核心 ETF 轮动首测与改造实证（`2023-12-01` 至 `2026-12-25`，本地 `~/.guanshi/research.sqlite3` 续更补齐后，744 交易日、416 标的、335,038 行、`unexplained_member_bars: 0`、`core_etfs_ready: 6/6`、`industry_symbols: 410/410`、`financial_symbols: 410/410`、`financial_rows: 7,282`）**：
    - 补齐无断层 6 只 ETF 3 年买入持有收益（`non_div_jumps>5%` 均为 0）：黄金 `sh.518880 +61.41%`、红利 `sh.510880 +32.64%`、沪深300 `sh.510300 +20.14%`、中证500 `sh.510500 +19.04%`、创业板 `sz.159915 +17.28%`、十年国债 `sh.511010 +10.44%`。
    - **改造前** `etf_rotation`（原始 20/60 日动量 + MA20 + 10 日调仓 + 8% 止损 + 等权）：50 万元累计 **`+3.91%`**（年化 `+1.26%`，跑输基准 `-16.23pp`，最大回撤 `26.38%`，夏普 `0.06`，卡玛 `0.05`，148 笔，税费 `¥10,225.43`，万 15 压力 `-3.70%` / 回撤 `28.44%`）。
    - **改造后** `etf_rotation`（20/60/120 日风险调整动量 + MA60 与 60 日正动量过滤 + 波动率倒数配权与 15% 目标波动率控仓 + 余仓自动切入国债 `511010` + 20 日月频调仓 + 12% 止损；`open-v2` 与回测同步豁免国债余仓席位上限）：
      - 50 万元：累计 **`+39.24%`**（年化 `+11.38%`，跑赢基准 `+19.10pp`，最大回撤 `17.92%`，夏普 `0.73`，卡玛 `0.64`，胜率 `65.7%`，71 笔，税费 `¥4,174.16`，万 15 压力 `+35.33%` / 回撤 `18.62%`；分年 `2023:+0.2%`、`2024:+13.5%`、`2025:+33.2%`、`2026:-8.1%`）；
      - 20 万元：`+39.65%`（年化 `+11.49%`，回撤 `17.59%`，夏普 `0.74`，71 笔，税费 `¥1,636.09`）；
      - 100 万元：`+38.94%`（年化 `+11.31%`，回撤 `18.08%`，夏普 `0.72`，72 笔，税费 `¥8,395.89`）。
      - 注：上述对比为回顾性历史回放且仍属样本内定型（邻域 `rebal 15/20/25` 与 `MA 40/60/80` 均稳定跑赢基准，但未来泛化仍需前瞻积累）；真实 PIT 行业上限 `45%` 在同一区间对 `adaptive_alpha`（`weekly`）表现为 `+90.35% -> +60.84%`（回撤 `21.43% -> 20.08%`，拦截 85 次），对 `multifactor_core` 为 `+58.82% -> +48.44%`（回撤 `19.38% -> 15.70%`，拦截 40 次），故默认保持 `100%` 不强行打开。

## 轻量风控与交易摩擦透明度迭代 · 2026-12-25

在不引入任何新增第三方依赖、零改动 12 项 P0 账本红线且保持三年历史默认回测基线完全不变（`adaptive_alpha` 50 万元 `weekly +89.91%`、`active36 +126.76%`）的前提下，补齐三项实用风控与摩擦透明能力：

- **自动量化策略单行业仓位上限保护（`quant_auto.py` · `industry_cap_pct`）**：参考组合行业暴露约束，为股票型策略提供可选参数 `industry_cap_pct`（默认 `100.0` 保持既有回测完全兼容，前端回测弹窗提供「赛道集中度保护 · 单行业上限 45%」开关并透传至 `open-v2` 自动舱）。同一已知行业新开仓与续持权重合计超限时按比例缩减新买目标并将超额部分留作现金，绝不强塞次优股，也绝不将未知/未分类股票归并成同一行业；静态 `meta.industry` 仅允许落到最新一日杜绝历史前视泄漏。因本地三年公开研究库未收录逐日历史行业分类，界面明确告知历史回测未猜测行业、该约束在最新选股信号及 `open-v2` 自动模拟舱按当日真实行业自动生效（并与零滑点回测按分对齐，超限拒单写明原因）。
- **回测真实费用、3× 滑点压力测试与近 60 日风格逆风提示（`quant_auto.py` / `live_http.py` / `live.js`）**：回测返回累计模拟税费 `total_fees`，`POST /api/v2/quant/backtest` 在复用同一内存面板前提下自动附带 3 倍滑点压力对照（默认万 5 → 万 15，50 万元 `adaptive_alpha` 3 年 `weekly` 税费 `¥23,063.83`、扩至万 15 收益 `+77.30%` 衰减 `12.61` 个百分点；`active36` 税费 `¥18,180.81`、扩至万 15 收益 `+117.02%` 衰减 `9.74` 个百分点）；同时基于完整净值曲线计算近 60 交易日相对基准超额（`<= -6.0` 个百分点标记「近期风格逆风」提示，不改变策略推荐排序公式）。
- **个人持仓波动风险拆解（`wb_analytics.py` / `live.js` / `live.css`）**：在「模拟与账本 → 交易归因与组合风控」新增纯 Python 欧拉边际波动率拆解卡片（「持仓波动风险拆解（谁在带动账户起伏）」），基于前 10 大持仓近 60 个共同交易日收益率协方差拆解每只持仓对组合波动的贡献占比（合计 `100%`），标注「主波动源」与负相关「对冲」标的；单只占风险 `>= 50%` 且高出持仓占比 `>= 12` 个百分点时自动触发「波动来源集中」提醒；空仓、估值缺失、共同交易日不足 20 日或零波动时严格诚实降级，绝不伪造波动率。
- **本轮验证范围**：本机离线隔离环境下通过 SQLite 全量 Python 测试 `614` 项（`0` 失败、`0` 错误、`111` 项 PostgreSQL 专测跳过）、临时隔离 PostgreSQL 15 全量 Python 测试 `614` 项（`0` 失败、`0` 错误、`0` 跳过）、全部前端 `.js` / `.cjs` 语法检查与 `node --test` `37/37` 通过、`bash -n scripts/deploy-guanshi.sh`、官方 `scripts/check_ui.py` 5 组双视口真浏览器回归（`quant`/`opportunities`/`tours`/`ledger`/`radar`）以及新增三项功能的桌面 `1440×900` & 手机 `390×844` 真 Chrome 实点与截图验收（`0` 报错、`0px` 横向溢出）。

## 面向 20 万+ 用户的选股策略升级、极简交互与三年历史对照 · 2026-12-25

- **架构收敛与代码清理**：删除 32 个旧版 v0/v1 冗余与过渡文件，从 `workbench_v2.py` 拆出独立组合归因模块 `wb_analytics.py`，移除 `live.js` 中无调用方的死函数 `isEditableKeyTarget`，对外 API、`open-v2` 整分撮合与 `multifactor_core` / `selection_lab.py` 既有契约保持不变。
- **选股评分（`quant_v2.py`）双周期升级**：在保留 `0.35/0.30/0.25/0.10`（短线波段 `swing`）与 `0.30/0.15/0.20/0.35`（中线趋势 `trend`）维度结构下，引入近 20 日 Kaufman 趋势效率 `er20`、近 60 日高点回撤惩罚 `dd60`、MA20 乖离过热防追高（`swing > 13%` / `trend > 16%`）、低 PE 业绩下滑价值陷阱排雷与 GARP PEG 识别；中线 `trend` 另做去饱和趋势基线、弱势反抽过滤、极端波动尾部扣分及合理估值质量（QARP）细分。全字段补充非有限数（`NaN`/`Inf`）清洗与零值保留，避免单只异常股污染截面或回退异构字段。
- **旗舰组合策略（`quant_auto.py` · `adaptive_alpha`）面向 20 万+ 主流本金纯化**：移除 3 万元以下凑手数递补与繁琐席位门槛，聚焦 `20万 / 50万 / 100万` 主流资金；默认参数为 `5` 席、每 `15` 个交易日调仓、单只上限 `24%`、硬止损 `9.5%`、开启大盘风控。大盘择时采用带企稳迟滞带的尾部崩盘熔断（`rsrs < -0.70` 切空仓 `0.0`，深度弱势震荡降仓 `0.60`，其余常态保持 `1.0` 消除 60% 现金锁死与锯齿清仓）；截面采用连续排名缓冲与按大盘攻守切换的四维因子合成（平滑动量、低波换手、估值与 ROE），配波动率倒数权重与浮盈 `+12%` 激活的 `2.8×ATR` 吊灯移动锁利。与 `open-v2` 次日原始开盘撮合逐笔按分对齐，零前视泄露。
- **极简界面与快交互**：量化中心顶部推荐栏试跑与未设自定义预算时的「按本金试跑」默认 `50 万元`（策略卡与「回测调参」保留 `100 万元` 示例），弹窗提供 `20万 / 50万 / 100万` 快捷档位与按大盘温度生成的策略推荐栏；看盘页补充关键价位距当前价空间提示，选股雷达支持行内一键加入明日计划/提醒与桌面键盘流（`/` 查股、`⌘K`/`Ctrl K` 搜功能、`?` 帮助、选股榜 `j`/`k`/`Enter`/`f`/`c`/`p`、看盘 `[`/`]`/`f`），输入态、弹窗与教学期间自动门控不误触发。

### 三年真实历史策略对照（2023-12-01 至 2026-12-02，50 万元主力档）

基于只读公开沪深 300 历史研究库（320,406 行、381 个代码、156 份历史周成分，SHA-256 `29219cb540b30b124c262fcb28a29eb006e69e61e5a38eccb99a39d6cee8eb41`），统一按 `T` 日收盘信号 → `T+1` 原始开盘价撮合、真实交易日税费加单边万五滑点回放，基准 `sh.510300` 同期累计 `+25.37%`（分自然年：2024 `+17.41%` / 回撤 `12.44%`，2025 `+20.84%` / 回撤 `10.08%`，2026 `-10.40%` / 回撤 `22.24%`）。

| 口径 | 策略 | 累计收益 | 年化收益 | 相对基准超额 | 最大回撤 | 夏普 | 卡玛 | 成交笔数 | 2024 / 2025 / 2026 收益 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `weekly` | **`adaptive_alpha`** | **+89.91%** | +23.84% | +64.54% | 21.43% | 1.04 | 1.11 | 335 | +23.26% / +38.83% / +12.45% |
| `weekly` | `multifactor_core` | +57.91% | +16.45% | +32.54% | 19.38% | 0.85 | 0.85 | 140 | +38.55% / +11.11% / +1.83% |
| `weekly` | `low_vol_value` | +53.65% | +15.39% | +28.28% | 23.24% | 0.86 | 0.66 | 46 | +42.00% / +4.92% / +1.82% |
| `weekly` | `steady_momentum` | +151.10% | +35.92% | +125.73% | 28.40% | 1.04 | 1.26 | 543 | +32.71% / +53.23% / +25.32% |
| `weekly` | `rsrs_timing` / `turtle_breakout` / `short_reversal` | -11.39% / -32.98% / -45.50% | — | — | 42.01% / 47.67% / 48.52% | -0.09 / -0.47 / -0.71 | — | 320 / 667 / 1457 | — |
| `active36` | **`adaptive_alpha`** | **+126.76%** | +31.38% | +101.39% | 18.40% | 1.20 | 1.71 | 287 | +5.12% / +59.81% / +37.46% |
| `active36` | `multifactor_core` | +67.00% | +18.64% | +41.63% | 20.46% | 1.10 | 0.91 | 39 | +38.58% / +20.32% / -0.20% |
| `active36` | `low_vol_value` | +85.67% | +22.91% | +60.30% | 15.85% | 1.27 | 1.45 | 8 | +47.01% / +19.65% / +5.11% |
| `active36` | `steady_momentum` | +126.49% | +31.33% | +101.12% | 35.30% | 0.93 | 0.89 | 521 | +20.95% / +49.94% / +28.50% |
| `active36` | `rsrs_timing` / `turtle_breakout` / `short_reversal` | -12.43% / -20.11% / -13.60% | — | — | 34.59% / 44.71% / 43.32% | -0.09 / -0.17 / -0.10 | — | 304 / 585 / 1139 | — |

三档本金稳健性：`adaptive_alpha` 在 `20万 / 50万 / 100万` 下，`weekly` 累计收益分别为 `+84.54%`（回撤 `21.39%`，卡玛 `1.06`）、`+89.91%`（`21.43%`，`1.11`）、`+90.17%`（`21.74%`，`1.10`）；`active36` 分别为 `+130.57%`（`15.19%`，`2.11`）、`+126.76%`（`18.40%`，`1.71`）、`+136.22%`（`18.87%`，`1.76`）。

### 单股选股评分三年截面预测力对照（新版 `quant_v2.py` vs 基线 `06f7b27`）

在 `2023-12-01` 至 `2026-10-27` 期间每隔 10 个交易日抽样无前视沪深 300 周成分截面（共 71 期），仅使用截至信号日收盘 K 线与当日 PE/PB（隐含 ROE=PB/PE×100），次日原始开盘买入持有 5 日 / 20 日：

| 模式 & 持有期 | 评分器 | 原版 `06f7b27`（Top5 均收 / 超额胜率 / Rank IC / 20日回撤均·P90） | 新版（Top5 均收 / 超额胜率 / Rank IC / 20日回撤均·P90） | Top10 均收（原版 → 新版） |
| --- | --- | --- | --- | --- |
| 短线 `swing` 5d | K线深评 | -0.03% / 43.7% / -0.0159 / 9.47%·20.67% | **+0.21%** / **54.9%** / -0.0115 / **8.37%·18.78%** | +0.18% → +0.10%（胜率 45.1% → 49.3%） |
| 短线 `swing` 20d | K线深评 | -0.10% / 38.0% / -0.0080 / 9.47%·20.67% | **+0.88%** / 38.0% / -0.0060 / **8.37%·18.78%** | +0.94% → +0.70% |
| 短线 `swing` 20d | 盘口快评 | +1.81% / 46.5% / -0.0045 / 10.36%·21.54% | **+1.96%** / **47.9%** / -0.0126 / **10.07%·20.98%** | +1.50% → **+1.52%**（胜率 45.1% → 46.5%） |
| 中线 `trend` 5d | K线深评 | +0.43% / 53.5% / +0.0042 / 7.82%·18.18% | **+0.53%** / **62.0%** / **+0.0083** / **7.11%·15.74%** | +0.18% → +0.18%（胜率 49.3% → 52.1%） |
| 中线 `trend` 20d | K线深评 | +1.92% / 50.7% / +0.0077 / 7.82%·18.18% | **+1.99%** / 49.3% / **+0.0120** / **7.11%·15.74%** | +1.74% → +1.51%（胜率 52.1% → 54.9%） |
| 中线 `trend` 20d | 盘口快评 | +2.88% / 53.5% / +0.0223 / 9.46%·20.58% | +1.98% / 47.9% / **+0.0244** / **9.26%·20.00%** | +1.60% → **+2.08%**（强势-回避差 +0.89% → +1.36%） |

- **数据与实证边界（独立审计复核披露）**：
  - 公开研究库仅含沪深 300 历史周成分股与 `sh.510300`，不含其余 5 只跨资产 ETF 历史日线，故不对 `etf_rotation` 构造三年跨资产回放；历史回放未含实时盘口队列与极端冲击滑点。
  - **样本内校准性质**：`adaptive_alpha` 的迟滞带/吊灯参数与 `quant_v2` 中线 `trend` 的去饱和/QARP 参数均基于本套三年历史库（`2023-12-01` 至 `2026-12-02`）校准，属于历史样本内回放与回顾对照，**不能**视作独立样本外（OOS）收益证明；真正泛化能力须依赖后续自然积累的前瞻记录验证。
  - **历史收益集中度与前半段滞后**：`adaptive_alpha` 三年已实现盈利高度集中于前三大 AI 硬件牛股（`weekly` 前三占 `78.94%`，剔除后累计收益降至 `+18.26%` 低于基准 `+25.37%`；`active36` 前三占 `73.93%`，剔除后 `+31.88%`），且 `active36` 在前半段（`2023-12` 至 `2025-05`）累计 `-2.64%` 落后基准 `16.61` 个百分点。
  - **旧策略回测微小偏移溯源**：6 套原有股票策略 × 2 范围中 7/12 与基线 `06f7b27` 逐位一致，5/12 出现 `0.17`–`3.54` 个百分点变动，已反事实证伪并锁定 100% 来自 `quant_auto.py` 持仓单位成本改按含买入手续费计算以对齐 `open-v2` 实盘口径，并非因子篡改。
  - **财报同比分支历史未触发**：公开研究库 `bars` 表不含 `revenue_yoy` / `net_profit_yoy` 列，`quant_v2` 的 GARP PEG 与低 PE 业绩下滑价值陷阱排雷在三年历史回放中触发 `0` 次，仅在实时行情/同花顺盘后接口具备同比字段时生效。
- **阶段四终审与新手试用返修（2026-12-25）**：
  - 独立量化与账本审计复核 12 项 P0 账本红线全部通过（`0` 项 P0），检出并修复 1 项 P1（`quant_auto.py` `_freeze_next_signals` 在 `regime == 'risk_off'` 日不再推进 `last_rebalance_date`，与 `run_portfolio_backtest` 对齐并补 `test_open_parity.py` 回归）、1 项 P2 部署预检缺项（`scripts/deploy-guanshi.sh` 离线导入补齐 `wb_analytics`）及 `scale_60` 文案（改为「新开仓位系数 60%」）。
  - 全新上下文零源码炒股小白双端（`1440×900` & `390×844`）真实 Chrome 试用验证选股数字 15/15 严丝合缝、三本账零污染、控制台 0 报错；检出并修复 1 项 P1（`personal.js` 内置「填入脱敏示例」按 `data.as_of` 动态锚定相邻日期，`docs/examples/personal-statement.csv` 改为已过历史交易日 `2025-12-09/10`，消除未来日期拦截）及 7 项双端体验/布局摩擦（选股雷达板块穿透「全部重置」退出并显示可移除条件标签、手动模拟跟单弹窗 60 秒实时倒计时与超时锁定、看盘页关注支撑带「距下沿」防截断、手机端看盘底部自选栏满宽、手机端多股 PK 弹窗紧凑列与滑动提示、手机端复盘 STEP 2 标题折行、日 K 支撑/止损点位文字垂直避让、自动舱收益说明连续编号与 260 日实时窗说明、快捷键帮助补 `/` 并隐藏手机端快捷键按钮）。
- **本轮最终验证范围**：本机离线隔离环境下通过 SQLite 全量 Python 测试 `611` 项（`0` 失败、`0` 错误、`111` 项 PostgreSQL 专测跳过）、临时隔离 PostgreSQL 15 全量 Python 测试 `611` 项（`0` 失败、`0` 错误、`0` 跳过）、全部前端 `.js` 与 `scripts/*.cjs` 语法检查、`node --test` `37/37` 通过、`bash -n scripts/deploy-guanshi.sh`、容器/静态清单/CI 断网导入/`devco-repository.json` 契约校验、`15` 组官方真实 Chrome + Playwright 双视口回归（`check_ui.py` 12 项 + `check_actions` / `check_personal` / `check_periodic`，`15/15` 通过）及修复后双视口 Chrome 实机截图复验。线上部署、盘中实时推送与未来前瞻数据积累另行开展。

## 沪深300 盘后核对 · 2026-12-16

- 管理员可在「选股雷达 → 今晚先看 → 财报与估值二筛」查看全部成分，按名称或代码查找、逐页展开并打开个股。范围与候选榜分开，快找不改变推荐、预算或委托。
- `hs300` 按当日中证名单核对 300 只，固定观测中不在当日名单的股票另列。收盘价核对、当日滚动市盈率、行业分类和近三年年报分别计数，四项齐全仍需按企业类型判断能否比较。只使用已取得的资料，不补写既有前瞻记录。
- 每天最多 60 次，优先全池收盘价和估值，再补年报。真实小样本验证了百股估值、行业反查及近十个交易日日线文件，300 只文件收盘价按分与同日归档相符。长期连续性需继续观察，详见[取数与验收](docs/hithink-data-plan.md)。

## 同花顺公共盘后资料与个人核对 · 2026-12-16

- 盘中看价、提醒和模拟撮合继续使用既有行情链路。盘后行情、估值、未复权日线及行业指数按交易日重取。行业分类最多沿用 7 个自然日，三年年报在 1 至 4 月最多沿用 3 天，其他月份 30 天。保留最初核对时间和逐表披露日。没有当时可得证据的数据不进入历史回测。
- 已登录管理员可选用 PostgreSQL 公共资料。仅在确认使用授权后按用户编号额外开通。旧版数字样本模式的公开池来自固定 30 只和上一交易日已核验的沪深 300 归档。个人自选、模拟仓位、预警、买卖与前瞻对照留在各自工作空间。个人公告仅限本机主动指定。
- 17:15 起独立更新，20:30 起按用户分别等待当晚的前瞻条件。网页读取不触发采集。失败重试、当天请求数和交易日缺口可在工作台查看。盘中仅按明确的账面标记估算持仓，混合日期暂停占比，更新到盘中价后暂停按昨收试算加仓。
- 旧版数字样本模式的隔离验证中，合成的 22 行业、固定成分场景中，目标 300 只、每日上限 60 次，10 个交易日用量为 54 至 59 次，第 6 天覆盖到 300 只。真实账号额度、授权范围和长期连续性仍需单独核对。详见[运行说明](docs/hithink-data-plan.md)。

## 同花顺个人研究 · 2026-12-16

- 个人单机可显式启用 `serve --hithink-dir DIR --hithink-auto`。17:15 起更新独立缓存，20:30 起等待真实前瞻日报及当晚沪深 300 波段排名。同一交易日只记录首次符合条件的对照。不开启计划任务也可用 `hithink-update` 独立刷新资料。
- 组合试算、财报二筛、关注公告和行业指数都放进「今晚先看」。公告只查 `--hithink-follow` 明确指定的 1 至 10 只股票，手动模拟持仓与自选在本机求并集后匹配。不上传已有关注名单、账面金额或逐笔记录。个人版只在本机回环、SQLite、未开启登录或已登录管理员的情况下可读。
- 波段原榜与二筛的前瞻试算独立于页面临时筛选。每期 10 万元，每席最多 25%，次日开盘起持有 5 个交易日。两组都跳过原榜不合格或已知风险股票，二筛另将触发条件的席位留现金，未覆盖的保留，单列原因。只统计同一窗口内两组和基准证据齐全的结果。当前没有用这些规则替换默认策略。

- `hithink-check` 按用户明确指定的 1 至 10 只股票核对资料和公告。`hithink-observe` 另用固定 30 只公开样本观测，不循环请求公告。两条命令均在初始化账户库之前独立执行。12 月 16 日完成第 1 个交易日，不能据此判断十天稳定性。
- 用户在「今晚先看」或当下个股页选择本机报告后，浏览器只解析内嵌数据，按实际候选匹配同业与财报。换预算重新计算，未命中、行业缺失及披露日不同分开提示。刷新或退出清空。服务器、日报调度、默认排名、模拟委托和实盘凭证不读取这份报告。
- 日报和选股实验室读取同一行业历史。只用当时已经生效、已经观测的记录，存在归档时以其生成时间为上限。上班族实验使用原始信号生成时间。只知日期的观测按当日结束处理。行业资料晚到不会改写早先决策的依据。
- 行业分类保留原核对日，估值标注当次批次时间。三表按股票与年末对齐，披露日分开列出。新数据还不能参与历史评分，详见[验收与后续计划](docs/hithink-data-plan.md)。

## 盘后体验核对 · 2026-12-16

以下编号与 18 项新手体验审计一一对应。优先保证用户从数字点进去能对上原记录，资料不齐时能看出影响和下一步。

| 编号 | 操作 | 可以核对的结果 |
| --- | --- | --- |
| 01–03 | 看计划价、市场温度、收盘榜 | 缺报价不报触发，缺两市同日家数不推算精确温度或仓位上限。收盘榜使用实际交易日，午休不生成当天收盘结果。 |
| 04 | 从策略舱或信号列表跟到手动模拟盘 | 统一先试算再确认。来源比例、实际比例、费用和手动账户资金分列。试算有效 60 秒，确认时复核报价、资金与持仓。 |
| 05–07 | 筛行动记录、展开到期成绩、自选体检 | 筛后计数可还原，候选、到期、实际跟单分别对照。超过一批的自选分批核查，缺行情仍保留该行。 |
| 08–09 | 对比策略、信号和账户 | 分清实时估算、结算与同区间收益，注明比较起止日。信号数和列表使用同一集合。 |
| 10–12 | 查风险保护、部分卖出、行业风险 | 分开计划和实际受保护股数。跨来源卖出保留合并成本与各来源证据。未知行业和 ETF 分列。 |
| 13–14 | 下班后补记、设置定时摘要 | 超时后可补记执行情况并核对，保留原状态。手机从设置直接定位到摘要配置。 |
| 15–17 | 试跑、跳转复盘和切换账本 | 保留所选规则、周期和试算本金，解释筛选和策略预算差异。明确持仓归属与实际截止日期。 |
| 18 | 导入券商凭证 | 辨认常见业务名称，列出数量乘均价与成交额的差异。仍严格按分核对，不自动补平。 |

模拟跟单的网页入口使用账户隔离的短时确认凭据。重复确认在同一服务进程的保留期内返回原结果，重启或失效需重新试算。旧版直接提交接口仍兼容原客户端。试算不写账，正式确认沿用已有委托和公司行动处理。账户变化时不追加与预览不一致的新单。

既有工作台无需同花顺 API Key。只有主动运行研究命令或开启自动采集才向同花顺请求数据。

## 选股数量与行情缺失

- 实时榜按同一批行情依次做范围检查、基础条件、风险核验、可选的日线深评、最低分与分类，最后排序分页。分类总和等于「全部」，点击某类后名单总数等于该类数字。盘口快评只是走势核查期间的预览。超出 300 只的核查由用户主动开始，每次最多取 12 只。确认列表、缺资料数量、未核查进度分开显示。
- 筛选结果保存在服务进程内，按数据库、账户和随机标识隔离。最多 48 份，闲置 10 分钟过期。容量满时优先淘汰占用最多的账户中最久未用的一份。切分类、排序、展开和从个股返回沿用这份名单。快照失效时提示并按原条件重取一次，核查中途失效时可主动重启。相同游标成功后不重复推进，分批读取日线前释放数据库连接。收盘存档沿用原来的前排深评范围，并复用已核对过覆盖率的那批行情。
- 中证 500 的主源按每页 100 只请求五页。若成分重复或缺失，比较整批备用行情，不拼接不同时点的名单。活跃池与大板块有样本上限，覆盖不足要标明。无法核实板块成分时不借用其他行业填满页面。
- 看盘按大盘、个股报价、日线和所选周期分别处理缺失。策略体检按所需数据源隔离故障，核心 ETF 缺一只日线就不展示该组回测。缺持仓报价时，保留已有成交、历史收益曲线、可确认的单只市值，整舱实时总资产和权重留空。现金、市值、总资产按分核对，并检查持仓数、买入日期和后续成交。通过后才展示带日期的收盘参考。缺少日期或早于持仓、已确认净值的报价不能算作当前价。抄单显式传入空权重或零权重时，在读取模拟账户前拒绝。
- 本地复现使用可控行情。300 只中，前 120 只均未站上均线，后 180 只符合，正反排序应得到同一批代码。桌面和手机另测 500 只、380 只符合、首批 120 只的展开与返回。策略舱检查一只持仓缺价及一只核心 ETF 缺日线时的明细、账本和恢复。接口日志仅记录缺失环节，不记录查询参数。
- 发布前验证通过 541 项 Python 测试（含隔离的 PostgreSQL 15）、43 项 JavaScript 测试和 17 组浏览器巡检。桌面与手机在隔离账户和可控行情下验证，不能据此推断线上行情覆盖率。

## 盘后先看什么，自己的本金能否执行（2026-12-14）

- **今日待办与选股雷达**共用「今晚先看」。按上海交易日历只读最近两个已收盘交易日，同一规则下比较前三名。短线波段、中线趋势读取本账户的成功收盘记录，低换手研究读取当晚实际留存的公共排名及已核验的前瞻归档。回填、当日未完成、日期未知和有效空榜分别处理。没有可比上期时仅显示观察基线。历史待办不插入今天的名单。
- 按各组排名依次筛选，排除当日已有收盘风险标记、本人已核验风险事件和超出单只上限的标的，每组最多一只，股票代码去重。门槛按收盘价、最低股数和当前模拟买入费估算到分。未填写本金时不判断可负担性。保留原提醒授权、模拟订单、真实凭证与复盘入口，不新增推送。
- **收盘风险核验**。解禁请求显式指定返回列并编码日期条件。大股票池查询 45 天窗口的完整分页，核对记录数、代码和日期顺序后再匹配。查询失败、响应为空或漏页不计为排查通过。原收盘调度在 15:05 至 17:00 前重试。窗口过后保留失败记录，不能用修复后的查询替代当时的证据。
- **经典策略**保留原回测。沪深 300 股票策略增加同区间的历史周名单全池（`weekly`）和按当日成交额前 36 加持仓（`active36`）。从有效名单开始，检查 300 只成员、基准和至少九成收盘价覆盖。后一范围还校验有效交易股票的原始成交额。只使用本地研究面板，缺失时说明原因。仅在数据版本、日期、参数、本金和费用一致时并排展示。对照不可用时可显式选择策略卡原区间。手动模拟跟单另行确认，其预算基于手动账户。自动模拟舱使用当时行情快照与持仓，历史周名单与日线只能近似这一范围。
- **验收原则**。先在临时账户跑通本金、回测和单独确认启动，核对原有策略舱、手动账本、历史跟单与跨用户隔离。策略评估看不同本金下扣费后的成交、收益和回撤。未经独立前瞻检验的表现不用于自动切换策略或替用户决定仓位。

## 等待时间与大榜单（2026-12-14）

从自选里切换个股时，同一账户、同一份看盘快照、相同的历史与估值提示才复用大盘、列表和行动栏。个股详情、图表及交易表单按当前标的重新建立。切股超过 2.5 秒显示等待提示，不自动重复请求。鼠标按下或触屏滑动不增加新的个股预取。保留原有缓存时限、会话校验、模拟撮合和账本口径。

选股榜在桌面先显示 10 行，宽度不超过 768 像素时先显示 6 行。给首批留出一次绘制机会后，每帧最多补 24 行。排序和筛选作用于完整数据。刷新或离开时取消旧批次，手机可展开末行、加入对比。旧版在首次绘制前就把 20 行补到 44 行。现在分别验收首批和全榜，允许末行晚一帧出现。

连续切股保留同一页未变化的教学栏。先定位个股，再按当前容器尺寸绘制 K 线，缩放后也不借用上一只股票的画布尺寸。两端各用 10 次独立页面对比，额外缓存尺寸对模拟切股中位数的影响不足 1 毫秒，因此没有引入第二份尺寸状态。交割凭证和周月复盘仍在内容就绪后选择对应的教学。

普通股票池和板块列表同时缺少缓存时并行读取两份公共行情。固定 300 只模拟股票、两个数据源分别等待 120 和 90 毫秒、返回前 120 行的本机对照中，六次中位数由 220 降至 126 毫秒，与 `685df56` 的完整响应内容一致。

设置页可折叠查看本页最近的接口计时，不展示证券代码、账号或请求地址。公网对照分开报告点击到可见、首次收到响应、服务端已计时阶段和缓存命中，超时与失败单列。复测方法见 [README](README.md)。

## 切股与后台刷新（2026-12-14）

从选股榜或自选列表主动切换股票时，手机优先显示所选证券、报价和 K 线。新股数据未到前，上一只股票的表单、提醒和计划不能使用。用户连续选股，以最后一次选择为准。后台刷新不主动滚动页面。

看盘页的行动摘要独立请求。同一账户可以合并在途请求，复用 6 秒内通过会话核验的结果。写操作按原规则使缓存失效。业务数据与页面状态不变时，后台刷新保留已有内容。报价、持仓、提醒和其他业务字段变化仍需按原逻辑处理。手动模拟、自动策略、交易费用、收益与凭证核验规则不变。

双端验证入口为 `scripts/check_ui.py --case latency`。线上对照使用 1440×900 和 390×844 触控视口，从点击计至目标内容挂载后的绘制帧。切股要核对股票代码、K 线和实际视口，区分首次取数、复用缓存、后台刷新。以 `01520ad` 为对照，不用模拟行情跑分替代公网耗时。

## 看盘、选股与复盘等待时间（2026-12-14）

从看盘打开选股时，只有同一行情源在 8 秒内取得的完整行业列表可以复用。前 86 行的板块、涨跌幅及领涨股信息须通过检查。缓存按原采集时刻计算剩余有效期。缺项、过期或熔断时沿用原请求和备用源。直接打开选股仍按需加载。

当日复盘先并行读取体检前十只股票的事件，每个进程最多同时处理四只。成绩单仍独立核对公司行动，沿用本页的交易日期。历史复盘摘要不加载今天的公告。自选与复盘由请求线程汇总日线，行情线程无需等待同一线程池里的子任务。看盘、选股榜、复盘的首屏请求可与样式表同时加载，预取范围、鉴权、账本与评分规则不变。

并行读取报价和日线时，先返回的报价可能缺少 5 日和 60 日涨跌幅。个股详情只在股票、日线周期、交易日和最后一根日线日期匹配时，用已取得的日线补齐有足够样本的缺项。保留来源的零值和显式空值。此补充只作用于输出，不写回共享报价，也不参与评分、提醒或收益计算。

下表为对照 `8902021` 的本机合成行情实测。每次模拟上游请求增加 60 毫秒延时，复盘含一只分红来源失败的股票。两版在表中场景的固定交易日返回内容逐项比对一致。公网等待时间取决于行情源、缓存和并发用户数。

| 场景 | 轮数 | 优化前中位数 | 优化后中位数 | 核对项 |
| --- | ---: | ---: | ---: | --- |
| 10 只模拟持仓的当日复盘 | 8 | 686 ms | 211 ms | 每轮仍取 40 份事件来源，保留未核验提示 |
| 看盘后立即打开沪深 300 选股榜 | 15 | 151 ms | 84 ms | 上游请求从 4 次减至 3 次，排名与板块一致 |

回归用例见 `test_server_perf.py` 和 `test_feed_perf.py`。用受控时钟、并发等待点、请求计数与结果断言验证行为，不依赖机器跑分。

## 账本回看、凭证教学与发布检查（2026-12-13）

在 `e46401a` 上，个人历史回看只能走完前两步，周月原始凭证第一步就找不到筛选器。新建账户表单收起时，浏览器还能返回隐藏按钮的布局尺寸，实际点不到。教学现按页面当前状态选择目标，并同步更新「本页怎么用」。切换状态不重置收起偏好。

| 场景 | 三步指引 | 保护内容 |
| --- | --- | --- |
| 尚未建账 | 了解账本、确认别名入口、预览凭证入口 | 不展开收起的表单，不清除别名草稿，不代建账户 |
| 个人账本 | 最新记录看账户与预览。历史记录看回看时间、当时收益、返回最新 | 载入中提示等待，失败时引导核对账户与重试。教学不重发请求 |
| 周月复盘 | 空账户可转模拟汇总。有记录时可选账户与区间。打开原始凭证后核对版本、净现金和返回入口 | 教学结束留在原处。主动返回才恢复明细焦点与筛选 |

`scripts/check_personal.py` 和 `scripts/check_periodic.py` 使用临时账户及合成凭证。在桌面和手机触控视口逐步检查目标中心点、高亮与气泡位置、零横向溢出、返回焦点及请求记录。更正样例的历史净收益仍为 118.39 元，最新为 118.38 元。买入、卖出、分红分别核对净现金 −1,015.00、+1,085.00、+20.00 元。

CI 容器和部署前的断网候选镜像均显式导入 `periodic_review` 的模拟汇总、凭证复盘、问答、参数解析及 `workday_experiment` 的实验报告入口。缺模块或缺少导入项时停止发布。该检查不会加载用户凭证或发起真实交易。

## 上手教学与四个主入口（2026-12-13）

### 复核与决定

以 `f120abf` 的页面和账户接口核对体验审计。文中的 11 项是用户可以切换的视图，包含页签。老账户无 `auth_onboarding` 记录时，接口返回空值，旧页面当作主动关闭，且局部提示还要求先选目标。有保存进度的账户不一定受影响。原版已有注册任务和示例，欠缺的是登录后仍能发现、能在当前页面上操作的教学。个人记录为空时原页有说明，但没有直接看手动模拟盘的路径。

| 操作 | 界面决定 | 保持的边界 |
| --- | --- | --- |
| 从哪里开始 | 未配置时显示看股、模拟、复盘三张卡。顶栏教学包含四套实操。各视图可独立收起、重播 | 收起一页不关闭其他页。重播不写委托、提醒、计划或策略，不请求 AI |
| 盯盘 · 看股 | 按服务端上海时段提示下一步。简洁模式突出评分、价位和提醒，完整模式保留委托区 | 看盘布局按浏览器与账号分别保存。资料不全不宣称没有风险 |
| 选股雷达 | 实时榜按预设和信号筛选，选两只可对比。实验室独立比较规则 | 快评和深评使用的输入不同，混合口径不标总分最优 |
| 复盘 · 计划 | 盘面、持仓与自选、明日计划依次排列。其后展开收盘候选、成绩单与逐笔分摊。今日待办连接定时摘要与推送渠道 | 一级到期摘要仅用当晚记录，事后补算在明细中单列。提醒与委托分别确认 |
| 模拟与账本 | 三张身份卡区分手动模拟、独立自动舱和实盘凭证。导入前选去向，回测参数变动需重算 | 真实凭证不调仓。OCO 一端触发并产生模拟委托后撤销另一端，是否成交看原单 |

### 周月总结与旧链接

- `#periodic?source=simulation` 展示本周或本月。新增 `GET /api/v2/simulation/review?period=week|month`，按上海成交日读取当前用户的已成交原单。以分累计已实现盈亏、各证券卖出贡献、费用和净收付。没有卖出与盈亏为零分开，缺少金额时显示待核对。汇总不调账户刷新，不重算成本，不做数据库迁移。
- 历史手动单没有成交日时，读取沿用既有迁移口径，用不早于提交日的结算日，否则用提交日，逐笔标注推定。已记录的成交日优先。读取不补列，不回写日期。
- `#trade?tab=analytics` 在「模拟与账本」内查看累计归因和当前持仓，可回到手动盘，与「复盘 · 计划」中的周月总结双向跳转。两页单独保存玩法栏收起偏好。此入口和模拟原单会沿用原模拟账户刷新规则。`#periodic?source=personal` 只看真实凭证。旧 `#periodic` 有个人账户时保留原入口，无个人账户时直接显示模拟总结。
- `#actions`、`#personal`、`#screener?view=selection` 及原交易子页保留日期、账户和订单上下文。分组只决定导航高亮。设置仍从工具区进入。

### 可重复验收

- 旧账号主动收起用显式 `hidden` 优先、兼容 `dismissed`，首次进入和保存单页偏好后规则相同。本机 v1 只有使用记录时仍展示教学。除教学中的回测弹窗，其他弹窗打开即清理高亮。检查提醒关闭返回焦点、快捷导航和导入分流。手机选股卡另测 320 与 390 宽度。
- `scripts/check_ui.py --case tours` 在 1440×900 和 390×844 检查每个视图。逐步计算高亮框、控件、气泡与视口的交集，检查中心点命中、前后步、退出与重播。复盘另核对实际纵坐标，避免样式重排。教学结束后核查模拟账、提醒、计划与模型用量。
- `--case ledger` 在临时库用模拟撮合生成 400 股买卖。买入 599 元，费用 62.30 元。卖出 620 元，费用 188.48 元。两端从候选跳原单，再回同一组明细。原单净收付分别为 −239,662.30 元和 +247,811.52 元，合计 +8,149.22 元。
- `scripts/check_periodic.py` 用同代码的模拟记录和真实凭证样例验证来源隔离。模拟本周 +104.67 元、本月 +19.67 元，凭证 +70.00 元。比较查看前后的受保护表。
- 5 秒找到教学、60 秒独立完成首次提醒、3 分钟自主复盘和能否复述三本账的区别，留给未接触过项目的试用者计时。审计中的覆盖率、控件降幅和理解率没有可比较的实测基线。

## 月度研究与选股实验室（2026-12-13）

- 新增只读 `POST /api/v2/quant/selection`。共用历史周名单和模拟组合引擎，比较原多因子、低换手、低换手复合与新仓递补。展示逐日曲线、月度盈亏、回撤恢复、滚动和压力测试。行业仅在截止日已知且有分类时展示。默认策略不变。
- 收盘冻结预算。前三组不能负担的席位留现，递补组只在收盘顺延。新计费版使用含费现金能负担的最大合法股数，历史模拟账户保留原版本。10,000 元六席测试中，前五笔各买 100 股、单价 16.62 元，最后一手单价 16.59 元后余 0.88 元，16.60 元则拒绝。
- 每晚 20:30 起仅在真实当晚归档、研究数据和完整排名均已就绪时追加 `selection_observations`。过期不补，以未来同一到期日评估正常与晚一天买入。中途缺证据、混入回填或权益不明均不得计入配对。12 个不重叠期次只触发人工复核，不能自动替换默认策略。
- 隔离核对 320,406 行行情，2023-12-01 至 2026-12-02 共 727 个交易日，单日符合字段要求的成分股最少 296 只。3 万、5 万、10 万本金的 SQLite 和 PostgreSQL 逐字段一致。25 个滚动窗口有重叠，全部历史结果仅用于研究。真实前瞻需要上线后逐日积累。
- 桌面增加键盘跳转和搜索防乱序，手机增加底部导航和候选卡。图表支持鼠标、触控、键盘和最弱月份定位，切换规则保持查阅日期。跟单明细的正负号与金额整体换行。自动检查使用合成行情与临时账户，生产环境不做下单试验。

## S5 独立复审修复与盘后核账（2026-12-12）

交接包为 `~/Downloads/guanshi-s5-audit-20261212`。只使用根目录任务，内层旧包保持原样做回归。接手时执行文件指纹 `38ee0be6449910cc09e8d4d301da8a2597d054b497c7538893df68e1dff129f2`，两库均为 13/29。修前手动和自动模拟的账务检查通过，原始委托每端各有 156 笔未列净现金。

| 任务 | 产品行为与证据边界 |
| --- | --- |
| F01、F02 | 同一账户、交易日、市场与成交编号下核实经济字段。缺少可选委托号不会多记成交。可信号不同的分笔保留。现金方向、金额和费用矛盾时整批拒绝。旧疑点逐条标记，由本人核实，不改原单。 |
| F03、F04 | 余额按相邻区间逐段核对，首尾相抵仍保留各段差额。更正自报和分配时贯通核查计划版本、证券、方向、日期和双方剩余数量。旧错链退出已验证归因，原凭证的实际现金仍可查。 |
| F05、N01 | 用户决定使未领取的旧重试失效。按事件与决定版本记录到时任务，重新核验外发授权、目标、时效、静默与额度。在途请求按实际回执记录，未知不自动重发。已读独立于决定。回卡仅使用服务端校验的 HTTPS 来源，外发卡过期只读，原有纯站内事件仍可补登记。 |
| N02 | 今日行动和个人记录共用未结判断。只核余额与持仓按账户、业务时点、录入时点及版本保存，支持部分核查、空仓、零余额与补证。自报不会自动变成真实成交。待核差额保留到补证解决，不能用暂缓提醒消除差异。 |
| N02b | 在手动原始委托与自动原单详情中按成交额和总费列整单净现金分。未成交和证据缺失不填零。成交、费用、账本、策略结算和分摊算法沿用原口径。 |
| N03 | 个人持仓检查默认关闭，账户授权与代码查询授权分开。已有自选、模拟和计划按证券去重，个人证据单独存放。仅站内显示覆盖、证据时间和缺口，撤销后移除个人来源。 |

新增的 `v2_action_snoozes`、`personal_checkpoints`、`personal_coverage` 和 `personal_inspections` 随现有建库及迁移机制管理。个人资料删除沿用账户级联规则。外部消息只含通用回卡说明，个人检查不创建外发任务。回看依照当时已知证据，不补写旧版本。

最终执行源码指纹 `e580d541907815d318807bd44ae953e7648650f5f7f41f6a14205ebc577a0b6b`。交接包 `verify.sh after` 退出 0，两库各 29/29，晚到 6/6。P0 45/45、HISTORY 8/8，116 笔历史原单零差。R6 42/42、R7 23/23 和 34/34、PG 27/27、UI 12/12 和 66/66、迁移 10/10、完整性 5/5、项目 9/9。Python 479 项含本轮双库 60 项，JS 34 项。桌面和 390 触控各有 142 笔手动和 14 笔自动净现金一致，另测自动卖出、拒绝、待执行与缺证据。143 条分摊中核算 58 条，36 条归属不明保持未归属。12 个错误样本均被识别。

本轮独立证据集中在 `~/Downloads/guanshi-S5-fix.nI88ycGu`。保留中途失败与复测原件，包括命令行来源退出恢复、净现金负号兼容、旧页面抢先响应及回退焦点。所有结果只适用于合成数据、本机回环、临时双库和浏览器触控模拟。未连接真实私库、行情、消息、券商、模型或生产服务。真机、真人耗时与线上连续运行未测。

## S5 首次使用与场景引导（2026-12-12）

注册后可选找一只关注股、跟踪持仓风险、制定明日计划或体验模拟交易。首页在「今日行动」和异常提示之后展示当前一步。切换目标、跳过和重新打开都在顶部「?」可达。原有账户不自动弹窗。五只预置自选标明示例，可以移除。

进入选股页或打开技术回测不推进进度。选择具体股票、展开评分说明、成功设置提醒或保存计划才记录相应动作。模拟练习在页面内完成，答错会解释，重练不产生写入。引导不自动调用 AI、下单或启动策略。选股、复盘、今日行动、手动与自动模拟、个人记录和周月复盘提供可收起的局部说明，空页面可查看相应示例。

登录账户的目标、完成项和提示开关保存在独立的 `auth_onboarding` 表。服务端按会话归属校验并逐项合并更新，引导不保存股票、持仓、价格和练习答案。进度在下次登录或刷新时读取，未启用登录时保存在当前浏览器。上手进度和账本互不依赖。保存失败有重试入口。

本地隔离验收包含 SQLite 和 PostgreSQL 的 6 项新增测试。原执行包 `replay.py --gate --full` 退出 0，Python 419/419、JS 34/34、P0 45/45、HISTORY 8/8、R6 42/42、R7 23/23 和 34/34，历史原单 116 行零差。P0-R1 六组原反例退出 0。本轮没有更改撮合或结算规则。

Chrome 桌面和手机触控视口走完注册、选择、跨浏览器恢复、提醒、计划、练习、关闭和重试。360 像素补测发现跨页后教学弹窗遮挡，修复后复测通过，后退与页面滚动已纳入长期回归。周月复盘有一次手机浏览器启动超时，原日志保留，同一源码完整复跑通过。真机和真人新手计时未测。截图入口为 `~/Downloads/guanshi-S5.WCXyI9Ve/preview.html`，同目录 `summary.json` 记录验证与增量。未提交、推送或部署。

## P0-R1 自动模拟延迟开盘与日结（2026-12-12）

**本轮本地隔离验收通过，保留独立复审入口。** 原反例在修前退出 1，六组净值均有差异。修后退出 0。默认、每日和强制调仓下，晚到恢复与完整行情对照的成交、费用、现金、仓位、收盘净值、最高权益、最大回撤、超额和下期信号均一致。

| 2026-11-17 晚到场景 | 修前曲线 → 修后收盘净值 | 最大回撤幅度 | 超额（百分点） | 每日及强制调仓的次日信号 |
|---|---|---|---|---|
| ETF 轮动 | 99,975.07 → 99,564.67 元 | 0.16% → 0.44% | +0.80 → +0.38 | 恢复卖出 `sh.510300` |
| 低波价值 | 99,974.55 → 99,543.55 元 | 0.27% → 0.46% | +0.79 → +0.36 | 不再多买 `sz.000858` |

开盘按冻结顺序独立入账，不写净值。到期开盘证据不全时保留待执行状态，后续委托不得抢用资金。收盘后提出的强制调仓仅保留至当日结算。取得同日收盘证据后，在同一事务中归档净值和风险指标、冻结下一期信号并推进完成日。收盘失败可重试，已入账成交不重做。跨日过期不追单，不补写错过的收盘或已冻结历史。列表和详情从一致的账本快照读取，待结算时分别标明最新估值和已归档日期。

原执行包 `replay.py --gate --full` 退出 0。P0 45/45、HISTORY 8/8、原单 116 行零差、R6 42/42、R7 23/23 和 34/34。Python 413 项含 `test_quant_settlement.py` 新增 23 项，JS 34 项全部通过。S2 至 S4 专项复跑通过，重新核算 156 条成交和 143 条分摊，可核金额最大差 0 分。SQLite 和 PostgreSQL 均完成重启重放及桌面、手机触控视口检查。首次补充浏览器检查超时，完整复跑保留 288 张截图。未使用真机、真实账户、真实通知或生产服务。

本轮证据入口为 `~/Downloads/guanshi-R1.BEwWGD0f/delivery-R1/README.md`，同目录 `evidence.csv` 按绝对路径列出文件、大小及 SHA-256。下方 S1 至 S4 记录和证据保留原样。

## 当前研发与隔离验收（2026-12-12）

**S1 至 S4 已完成本地研发与隔离验收。** 七项 P0 从 18/45 提升至 45/45，四个阶段的完整门禁均退出 0。历史原单 116 行无差异。S4 另从原始记录复算手动 142 条、自动 14 条，所有可核金额最大绝对差 0 分。两库的相同业务分开计行。没有执行提交、推送、发布或部署。

交付入口为 `~/Downloads/guanshi-check.UP36QIfT/delivery-S4/checklist.csv`。每行列出环境、命令、退出码、实际值和证据绝对路径，末尾单列未测范围。`stages.json` 逐阶段记录指纹和账本位置。`order-evidence.csv` 按账户、用例和订单编号定位原始快照、两端视图和分摊行。全部证据保留在仓库外。

| 交付项 | 位置与核验结果 |
|---|---|
| 成交 | `~/Downloads/guanshi-check.UP36QIfT/merged-S4/orders.csv` 共 156 行。按品种价格精度核对数量、成交金额、手续费、净现金、余额变动及适用的原单盈亏。 |
| 分摊 | `~/Downloads/guanshi-check.UP36QIfT/merged-S4/allocations.csv` 共 143 行。已确认卖出分摊 58 行、手动余仓 34 行、自动初仓 14 行、非交易移出 1 行。另有 18 条卖单及 18 条已消耗买入批次无法唯一配对，保留原因和可证金额，批次净盈亏留空。 |
| 浏览器 | `~/Downloads/guanshi-check.UP36QIfT/delivery-S4/screenshots.csv` 共 1160 张，含原门禁 32、专项 202、手动 774、自动 152。程序核对文件、索引和摘要，另抽查两批合卖、旧单歧义、晚到送转、自动建仓和复盘归因画面。 |
| 增量 | `~/Downloads/guanshi-check.UP36QIfT/S4-final-policy.json` 列出 17 个修改和 51 个新增文件及摘要。新增 13 个业务模块、3 个界面脚本、24 个 Python 测试文件、9 个浏览器验收脚本和 2 份合成样例。`Dockerfile` 仅补资源清单。 |

- S4 当前证据根 `D=~/Downloads/guanshi-check.UP36QIfT`，`after-S4/summary.json` 源码 `c2a41e292b925a4e5dca612618a20566b88af65de2294e73921f79ac803483e8`。`stage.py S4 gate` 退出 0：P0 45/45、HISTORY 8/8、116 行差异 0、R6 42/42、R7 23/23+34/34、PG 27/27、迁移 10/10、UI 12+66、项目 9/9、Python 390、JS 34。`upgrade-tools/S4`、`actions-S4`、`personal-S4`、`periodic-S4`、`ui-S4` 全部退出 0，最后一项浏览器任务已自然结束。`S4-static-delta.json` 无新增告警，四条旧告警见 `S4-static-before.log`。
- 已核实的正式门禁证据见 `$D/gate-evidence-S4/`。`.venv/bin/python -IB "$D/gate-evidence.py" gate-evidence-S4` 退出 0。`gate.csv` 逐阶段列出修前及四次正式结果。`r7.csv` 按原 23 个检查键及其他 34 个检查键逐项定位。`p0-diff.csv` 对照 45 项，27 项由失败变为通过。`tests.csv` 保留各阶段全部用例名，`added-tests.csv` 给出新增 Python 179 项和 JS 1 项的首次通过日志及行号。`screenshots.csv` 索引 202 张专项截图，记录视口、文件摘要和场景日志。每个阶段的 116 行原单均与修前逐列相同。
- **S4 独立验收通过。** 恢复时重验了执行包 51 个文件，分支、HEAD、源码及 Git 状态指纹与暂停前相同。首次启动被自动审批拦截，取得本次隔离执行许可后，`.venv/bin/python -IB "$D/stage.py" S4 manual negative auto merge` 四步分别退出 0。`reconcile-S4`、`reconcile-S4-negative`、`auto-S4`、`merged-S4` 与 `after-S4` 同一指纹。`.venv/bin/python -IB "$D/collect.py" S4` 和 `.venv/bin/python -IB "$D/final-index.py"` 均退出 0。汇总日志见 `S4-collect.log`、`S4-final-index.log`。
- `reconcile-S4/reconciliation.json` 手动每端 51 个有成交的样例、142 条成交、162 次跳转，返回均自动展开原批次并恢复焦点。两端各注入 2 次预期网络中断，其他请求和控制台错误 0。API 核对 1786 个金额字段，每端 1496 个。`reconcile-S4-negative/checks.json` 识别全部 12 个反例，含 1 分差、正负抵消及未知误作 0。`auto-S4/reconciliation.json` 两库各 7 条次日首次开盘买入，首夜待执行分别 2 和 5，开盘前 0 成交。逐单净现金和余额来自数据库，界面未展示的列见 `auto-S4/visible-columns.json`。自动卖出及权益由项目专项测试覆盖。
- 事后加仓前后回看均为 −31.20 元，缺收盘证据时待估值。两批合卖 400 股，卖费 188.48 元各分 94.24 元，批次净盈 23879.76 和 3874.56 元，整单净流入 247811.52 元。晚到送转保留原单 −59077.56 元，按登记份额重构批次为 +938.04 元，余 200 股，累计 +3122.44 元。合并外部持仓前后原盈利 +23879.76 元和亏损 −4098.96 元均不变。旧单歧义样例保留账户 +33949.76 元，不推断批次先后。`upgrade-tools/S4/summary.json` 记录两次升级、迁移与重开，双库写入前后中断、两个用户和 public 隔离，19 张表的 270 个原字段差异为 0。

目标是盘后十分钟可核查的个人工作台。按交接包 `guanshi-p0-delivery-20261212` 顺序推进 P01 → P06 → P05 → P03 → P04 → P02 → P07。S1 全部验收后才进入 S2、S3、S4，每阶段独立回放。历史模拟、自动模拟、个人记录分开，上海时间，缺证据保留未知。只用临时库、本机回环和测试桩，不接触真实数据、不发布。

- 本地分支 `fix/guanshi-p0-20261212` 从干净的 `main@84fd05cc` 开始。唯一证据根目录为 `~/Downloads/guanshi-check.UP36QIfT`，命令与退出码见 `commands.log`，环境见 `environment.log`。旧 `.project-workflow` 基线属于其他分支，保留原件，本轮使用 Git、执行包指纹和 `devco-repository.json` 核对增量。
- 入场通过。清单 51 项，`replay.py --before --full` 退出 0，`before/summary.json` 前后源码指纹相同。P0 18/45，27 项待修。HISTORY 8/8，116 行原单差异 0，R6 42、R7 23+34、双库 27、迁移 10、浏览器 12+66、项目 9 组全部通过，Python 211、JS 33。仅为修前基线。
- P01：`workbench_v2.py` 按列解析、缺值留空、混合错误整批拒绝；`live_http.py` 对外导入仅合并，账户锁内复核预览，重置单独计数并二次确认。内部旧调用保留。`P01-red.log` 修前 6 个失败断言，`P01-confirm.log` 双库及旧合并 8 项通过，`P01-a` 门禁 6/6。双端、逐笔复算与最终指纹见 S1b 验收记录。
- P01 双端：`import-ui/verified/` 桌面和触控各 5 组，14 张截图，覆盖改列、取消、确认、重放、换用户及重置；模拟视口，非真机。
- P06：`market_feed.py` 事件子状态、`workbench_v2.py` 计划原价与核验历史，迁移保留 `verification_json`。目标日文字不因打开日期变化，事后时间单独呈现。`P06-red.log` 3 项失败；`P06-plan-c.log` 6 项通过，`P06-a` 4/4。来源联测见下，双端与全量结果见 S1b 验收记录。
- P05：批量解禁报告按覆盖筛选，不完整时不冻结，`v2_candidate_runs.risk_history_json` 记录失败、重试、首次成功。最近一期包含失败及有效空名单，不回退成昨日成功。`P05-red.log`、`P05-auto-red.log` 复现；两库四类快照 `P05-runs.log`、自动入口与旧胜率 `P05-auto-b.log` 通过。`P05-a` 运行期间指纹变化，作废；`P05-b` 6/6。前三项工作台与业务回归 `P01-to-P05-project.log` 53 项通过，非阶段验收。
- P03：`market_feed.py` 报价时点、`workbench_v2.py` 时段/跨日权益/提醒原子命中、`scheduler_health.py` 单用户四类任务健康。为旧行情桩提供真实模拟时钟，并令旧 SQLite 加锁代理从 SQLite 查日历，不变更锁顺序断言。`P03-red.log` 3 失败 2 错误；`P03-alerts.log` 7 通过、`P03-a` 5/5。现场为桩和临时双库。
- 来源联测 `P06-P05-P03-sources.log` 26/26；`P03-health-final.log` 18/18。`--no-schedule` 现在同时禁止日报、V2 调度及预热。
- P04：六渠道回执 `alert_channels.py`、草稿试发与订阅 `workbench_v2.py`、同事务队列/有限重试 `alert_delivery.py`、独立已读与处理 `live_http.py`。`P04-red.log` 修前 2 失败 1 错误；`P04-channels-final.log` 10/10，`P04-a` 11/11；未发真实通知。
- P02：旧舱 `legacy-v1` 只读，新舱 `open-v2` 当晚只留信号，`quant_auto.py` 冻结、`quant_open.py` 次日原始开盘撮合，SQLite/PG 同事务保护。`P02-prior.log`、`P02-red.log`、`P02-prior-red.log` 留存立即成交对照；三处旧持仓断言移到实际开盘后，保留持仓/费用/现金断言并增加首晚无成交。`P02-a` 8/8，`P02-open-integration.log` 66/66，`P02-calendar-b.log` 周末、长假、年末、风控及空仓通过。旧舱升级与逐单复算见 `upgrade-tools/S1b/` 和 `auto-S1b/`。
- P07：`ai_facts.py`、`workbench_v2.py`、`live_http.py` 对同日输入、周期、账户和模型做摘要；账户与事件事实由本地生成，工具只向模型给公开字段。`P07-cache-b.log` 6 项、`P07-chat-all.log` 8 项、`P07-horizon-green.log` 1 项、`P07-a` 5/5。P02 跨日开盘/回测对照 `P02-parity-combined.log` 50 项，`P02-open-final.log` 64 项；升级 `P02-upgrade-combined.log` 16 项。各组有交叉，不相加。
- 初演 `reconcile-trial` 非稳定指纹；`reconcile-return-red`、`reconcile-return-refresh-red` 复现原批次返回/刷新丢展开，`live.js` 已恢复批次与焦点。`S1-read-red.log` 复现量化总览和原单读取写净值，改用只读查询；`S1-integration-c.log` 暴露两项最新回撤漏算，按原资金流规则在内存计入估值，`S1-drawdown.log` 4/4。早期两次集成失败分别涉及隔离启动目录、未合并完成的助手与开盘协议。`S1-project-final.log` Python 313 项通过。快速探针 `S1-quick` 与 `S1-rapid-b` 运行期间源码变化，均不计通过。
- **S1 通过，进入 S2。** 首次整包 `after-S1` 退出 2：缓存保留可变报价导致同一股票 80→28；`S1-cache-red.log` 复现，以行情实例弱引用和评分时快照隔离，`S1-trace-green.log` 重放 84 次冻结。`stage.py S1b gate` 实际执行 `replay.py --gate --full`，`after-S1b/summary.json` 退出 0，指纹 `69434047841bfbc7edc55d1c77eca58a2a5c01bf2b21ec2eea24999b7dda465a`。45/45、HISTORY 8/8、原始 116 差 0、R6 42、R7 23+34、双库 27、迁移 10、UI 12+66、项目 9/9（Python 314、JS 34）。19 表原字段对照 `upgrade-tools/S1b/diff.json` 为空。`ui-S1b` 导入与计划通过，手机排雷启动超时保留失败记录；`ui-S1b2` 同指纹串行排雷及其余各项通过。`reconcile-S1b`、`reconcile-S1b-negative`、`auto-S1b`、`merged-S1b` 全部退出 0，156 原单/143 分摊，手动 API 1786 个、双端各 1496 个金额字段，自动初始成交两库共 14 笔，最大差均 0 分；18 笔旧卖单不猜归属。两端仅 Chrome 模拟视口，非真机。`S1b-policy.json` 工作区职责与链接、差异格式核查通过。
- **S2 隔离验收通过。** `action_center.py`、`actions.js` 行动时间线和处理选择，`plan_reminders.py` 明日计划规则，`briefings.py` 隔夜来源和任务底账，新增表按用户隔离。`S2-center-red.log`、`S2-versions-red.log`、`S2-detail-red.log`、`S2-entitlement-red.log` 留存缺失证据；改价后旧卡只可回看。`S2-versions.log` 3/30 条均 19 次 SQL，零逐条外网；`S2-upgrade-b.log` 两次迁移通过。S2 集成中修正计划评估时钟传参、晚到权益优先于旧队列重发、隔夜改计划晨报。`S2-timeline/` 十交易日 20 个窗口，8 接受、1 拒绝、1 过期、2 抑制、1 缺资料随后恢复，重复/漏报无说明/跨用户/账本差异均 0。`actions-S2/` 24 张截图，双端从首页进详情和复制各 1 次操作。`stage.py S2 gate` 退出 0，指纹 `f74dd8ad22c5453a23d6db7658612f989bc5bfb4066df73d1a3ce39a0e02a711`，Python 342、JS 34，P0 45/45、HISTORY 8/8、R6 42、R7 23+34、原单 116 零差、迁移/双库/UI 全过。`ui-S2`、`upgrade-tools/S2`、`merged-S2` 及对应双端重放通过，未做个人连续试点。
- **S3 隔离验收通过。** 独立个人凭证、计划关联与对账。`personal_records.py` 管理账户、时点和更正；`personal_statements.py` 核对原始费用与整单拆分；`personal_book.py` 回放已知凭证，不依赖模拟费率或行情。`S3-red.log`、`S3-first.log`、`S3-balance-red.log` 记录新入口、市场别名、按导入日对余额及无编号交易被误合并的反例。`S3-data-final.log` 36/36，`S3-book-proof.json` 两库原 118.39、修订 118.38、红利净增 180、入金 10000、故意少 1 分保留 -1 分差额，15 张模拟表前后指纹相同。`S3-parser-examples.log` 两份脱敏文件实测通过。`after-S3` 完整门禁退出 0，源码 `d8b03d36857b466c639b3a3da215d73028b3b903f023d7c7627af297c6205278`，Python 374、JS 34，P0 45/45，旧门禁全部通过、116 行零差。首次独立升级输出重名拒绝覆盖，使用 `upgrade-tools/S3b` 复跑通过。`personal-S3` 44 张双端截图，四步自报自动化桌面 316 ms、手机视口 359 ms，人工 30 秒未测；`actions-S3`、`ui-S3` 通过。两次独立核算浏览器启动挂起未计通过；仓库外辅助程序改用单进程多隔离上下文，原断言全部保留，`reconcile-S3d`、`auto-S3d`、负向样例及 `merged-S3` 通过，同指纹 156 单/143 分摊。
- **S4 周月复盘与归因。** `periodic_review.py` 按计划、提醒、选择、已核实凭证还原截止日，`periodic.js` 展示假设与实际差额，问答只读本地证据。`S4-review-red.log` 记录双库缺入口，`S4-evidence-red.log` 记录时间对照缺逐期依据，`S4-evidence-green.log` 8/8，`S4-cross-check.log` 36/36。`after-S4/ledger/unittest.log` 中双库 `S4_ATTRIBUTION` 均为参考毛盈 100 元、凭证净盈 70 元，买价、卖价、费用各 −10 元，残差 0 分。缺费、未平仓和不完整配对保留未知。两库 `S3_AUDIT` 凭证版本分别复算为 118.39 元和 118.38 元，`S3_RIGHTS` 余额差 −1 分未被冲销。
- **S4 预算实验。** `workday_experiment.py` 固定相同快照和日历，对照预算、排名规则和执行时间。`.venv/bin/python -IB "$D/S4-extract.py" after-S4/ledger/unittest.log S4-experiment-final-proof` 退出 0，`$D/S4-experiment-final-proof/` 保存 27 组参数、结果、滚动窗口与 6 组模拟买卖，逐笔最大差 0 分。单票上限 25% 时，3 万、5 万、10 万在固定样例中可负担 0/3、0/3、1/3。10 万留现方案次日开盘净盈 1563.38 元，迟一日 484.11 元，跳过 0 元。只有 1 个共同样本期，持仓行业未知 100%，三种规则重复相同篮子，不能据此推断策略优劣。未改默认策略。
- **S4 双端证据。** `periodic-S4/` 桌面 1440×900 与触控视口 390×844 各 13 张图，28 张保护表前后一致，外部模型调用 0。看异动、核候选、处理计划、回看成交的自动化耗时分别为桌面 88/274/198/266 ms，触控 104/398/344/375 ms，未预期错误 0。`personal-S4/` 四步自报分别为 263/354 ms。`actions-S4/` 操作前后 11 张表一致。真机、人工 30 秒与十分钟目标、真实连续试用、真实交割单、通知、行情、外部模型、镜像运行及上线均未测。

## 模拟收益与跟单明细（2026-12-12）

手动和自动模拟按同日沪深 300 指数（000300）收盘价比较。竞技图和榜单以各账户都有净值的首日为起点、末日为终点，少于两天不排名。详情展示各自累计收益，包含首日建仓费。超额以归档净值计算，最新估值单列。策略回测继续用 510300。对比在读取时计算，保留原始账本和历史基准记录。

手动收益曲线和回撤使用同一份资金流水。相邻估值间净转入按期初处理，净转出按期末处理，合并持仓按申报成本计入外部资金。周末调仓不会覆盖上个交易日的净值。调仓若会把盈余改记为本金，整笔拒绝。本金和资产同时归零时可清空持仓，保留历史净值记录。

手机成交卡片与桌面表格使用同一笔委托。复盘可跳到原单，展开说明后返回原日期。候选态度由用户标记，实际跟单由截止日内关联的买入成交确定。已有标记不追溯改写。

## 模拟跟单账本结案记录（2026-12-11）

桌面和手机的「每日复盘」均可从候选批次追到原始模拟委托，再回到原日期。账户按移动平均成本记录，候选按可卖批次分摊。收盘估值、成交截止日、公司行动及本金调整分别回放。旧单证据不足时，保留已确认的账户金额，并标出无法确定的批次或订单。

第七轮独立验收在隔离环境重放了此前失败的 23 项、同轮 34 项对照和上一轮 42 项。SQLite 与 PostgreSQL 的 27 组业务结果一致。桌面 1440 × 900 与手机触控视口 390 × 844 均走过实际页面，共核对 51 笔模拟原单、118 次订单跳转与返回。这些数字描述模拟记账验收。来源标记和到期成绩单继续用于独立评估选股表现。

公开算例包括两批合卖的费用分摊、晚到送转后的原单与批次收益，以及合并仓位时保留盈亏的本金调整。[逐笔对账说明](docs/scorecard-attribution.md) · [账本回归测试](test_workbench_v2.py)

## 观市 2.0 产品重构验收记录（2026-12-06，上海时间）

针对第一版把后台防回看审计术语堆上首屏、锁死沪深 300、无蜡烛 K 线及非前瞻窗口锁死模拟下单等核心体验缺陷，完成 2.0 全面重构并保留 PostgreSQL 15 多用户隔离与 Gemini 模型底座：
- **全 A 双源行情网关（[market_feed.py](market_feed.py)）**：接入东方财富主源 + 腾讯财经自动容灾，覆盖四大核心指数、两市成交额与涨跌家数情绪温度、领涨/领跌一级行业、全 A 5000+ 股票代码/名称/拼音联想检索、分时图与前复权日/周/月 K 线。
- **0–100 四维双周期量化引擎（[quant_v2.py](quant_v2.py)）**：计算 `MA5/10/20/60`、`MACD(12,26,9)`、`KDJ(9,3,3)`、`RSI(14)`、`ATR(14)`；支持「短线波段（5–10日）」与「中线趋势（20–60日）」双模式实时重算四维评分（趋势/量价/动量/基本面）、四档多空分级（`强势看多 / 回踩关注 / 中性观望 / 破位回避`，ST 强制封顶回避）及介入区间、压力位、破位止损位与单股历史信号回测。
- **每日复盘与 7×24 仿真实券商模拟盘（[workbench_v2.py](workbench_v2.py)、[live_http.py](live_http.py)、[db_backend.py](db_backend.py)）**：每用户独立 `v2_*` 表结构，默认 100 万可自定义/可重置初始本金，全天候支持市价单与限价单（盘中实时撮合、盘后/周末自动预埋排队并支持撤单，严格执行 T+1、科创板 200+1 股、涨跌停与真实佣金过户印花税）；复盘页串联市场综述、持仓/自选异动体检与结构化明日计划（支持一键转模拟挂单及次日自动触发核验），并接入 `llm_provider.generate_text` 实现 Gemini 个股深度诊断与复盘主笔按日缓存。
- **前端工作台与双端验证（[live.html](live.html)、[live.css](live.css)、[live.js](live.js)、[test_workbench_v2.py](test_workbench_v2.py)）**：支持现代浅色与深色盯盘一键切换（A 股红涨绿跌），通过 142 项 Python 单测、24 项 JS 单测及桌面（`1380×900`）与移动端（`390×844`）Chromium 实测（`0` 控制台错误、`0` 横向溢出）。

## 历史研发记录 · 第一版月度选股研究

**隔离实库现场实测记录（2026-12-06，上海时间）**　在 `/tmp/guanshi-live-e2e/` 隔离副本上对实时外部数据源与端到端链路完成现场实测（两座真实私库 `~/.guanshi/personal.sqlite3` 与 `research.sqlite3` 全程未动、SHA-256 前后一致，测试结束后临时副本已清除）：
- **实时中证与 BaoStock 采集**：中证官方 `000300cons.xls` 实时下载并解析通过（日期 `2026-12-04`，300 只成分股）；`2026-12-06` 盘前守卫与 `2026-12-05` 周六休市判断通过；个人库完成 `2026-12-03`（30 秒）与带当日官方名单的 `2026-12-04`（23 秒）实时增量采集、幂等复跑、季报实时拉取与缓存（生益电子 `2026-09-30` 三季报，披露日 `2026-10-30`），以及真机 HTTP 路由与安全响应头校验；使用真实 `12-03`/`12-04` 快照在模拟时钟下验证了前瞻窗口委托次日开盘成交（生益电子 91.00 元 200 股、费 18.20 元）、非回填决策日记与 `_scheduled_tick` 实时日历同步 + 漏跑自动回补 + 休市落态。
- **三年研究库续传与 Notebook 回传**：`research-update --through 2026-12-04` 用时 47 秒将研究库由 727 日续传至 729 日（321,162 行、ETF 缺报 0 日、未解释缺口 0 条，版本 `baostock-weekly-v2-...`）；`reconcile_recent_factors(lookback_days=10)` 实时核对 78.9 秒无漂移（`updated=0`）；两份 Notebook（`research_colab.ipynb` 0.50 秒训练 29,289 行 / 预测 3,294 行并经 `POST /api/research/model` 服务端复算 `ready`，样本外至 `2026-11-24` 模型扣费 `-11.85%` vs 动量 `-17.48%` vs ETF `-11.63%`；`live_colab.ipynb` 0.09 秒检出个人库精确名单成熟样本不足且 `POST /api/model` 守卫拒收）均端到端跑通。
- **现场实测发现并修复的问题**：实库 `2026-12-04` 暴露 `_closing_changes` 将「仅本期限上升且为预算递补候选、其他期限未上升」（如深南电路、软通动力）误标为「跨期限上升」；已修复 [主程序](guanshi.py) 改标为「预算递补上升 / 升入预算递补」并补充回归测试 [test_guanshi.py](test_guanshi.py)（全部 127/127 Python 单测 + 24/24 JS 测试 + `node --check live.js` 通过）。
- **外部环境阻塞项（未现场覆盖）**：当日为周日休市，首个真实自然时钟 `forward` 收盘采集需待下一个交易日（`2026-12-07`）15:00 后观测；Google Colab 云端托管虚拟机需用户本人 Google 账号在浏览器登录运行。
- **可扩展 Web 模型配置与实机 Gemini API 联调（2026-12-06，上海时间）**：新增 [llm_provider.py](llm_provider.py)（`ADAPTERS` 注册表：原生 Gemini `v1beta` `generateContent` + `parametersJsonSchema` + 多轮 `thoughtSignature`、OpenAI 兼容接口、本机 Ollama）、`#models` Web 配置页（[live.html](live.html) / [live.js](live.js) / [live.css](live.css)）与 `/api/llm-config*` 脱敏接口（密钥仅落盘同目录 `0600` 权限 `llm_providers.json`，支持热切换与测联）。已在真实 Google AI Studio `development` 项目（Ultra 月度赠金 US\$99.80/100）设 US\$80 支出上限、创建专用 `guanshi` 密钥并完成 `gemini-3.5-flash-lite` 实机测联（`998 ms`）与盘后日报真实问答验收（`截至 2024-06-28` 准确锁回 `-21.19%`、`从上次收盘起变了什么` 准确返回 `2026-12-02` 三项变化）。[模型回归测试](test_llm_provider.py)
- **独立登录注册 UI、邀请码多用户隔离与 PostgreSQL 迁移（2026-12-06，上海时间）**：新增 [db_backend.py](db_backend.py)（PostgreSQL 15 分 Schema 存储：`public` 共享归档/自动账本/认证与模型配置、`research` 三年历史研究库、`user_<id>` 每用户独立自选/十万模拟账户/公司行动/决策日记；保留 SQLite 离线单测模式）、[auth_service.py](auth_service.py)（PBKDF2-SHA256 密码哈希、30 天 `HttpOnly` 会话、`X-CSRF-Token` 防护、IP 失败滑窗限流、邀请码受控注册与管理员权限分离）、[auth.html](auth.html) / [auth.css](auth.css) / [auth.js](auth.js) 独立双栏登录注册界面、`#models` 管理员邀请码与成员管理卡片，以及 [scripts/migrate_sqlite_to_pg.py](scripts/migrate_sqlite_to_pg.py) 幂等迁移工具与 GitHub Actions `postgres:15-alpine` 实库 CI 校验。[认证与 PostgreSQL 回归测试](test_postgres_auth.py)

**三次外部只读审计整改与 Top 1–3 能力验收状态（2026-12-04，上海时间）**　在 `monthly-research` 工作线基础上，已完成第三轮只读审计确认的 **7 项正确性与工程问题（`P0-1..3`、`P1-4..6`、`P2-7`）** 及 **Top 1–3 盘后决策闭环能力（收盘变化清单、候选历史成绩单与小账户只读组合预演、决策日记与到期周复盘）** 的落地、三年实库隔离复算及双端浏览器验收。工作区位于 `仓库根目录`（分支 `codex/stock-research-prototype`，未提交）。

| 三次审计项 / 新能力 | 本轮实现与三年隔离实库实测证据 | 边界与防漂移约束 |
| --- | --- | --- |
| `P0-1` 连续除权、账户级红利税与净应收总资产 | 新增 `manual_lot_breaks` 与 `dividend_settlements`：按批次逐日核销 `ex_date` 断层（连续两日 `11-26`/`11-27` 除权只登单日仍保持不可卖/不可估值）；同一 `(code, ex_date)` 账户级红利税只扣一次（两批 100 股共用 2 元税，到账现金 `98,016.00` 而非 `98,014.00`）；净应收红利计入 `total_assets`（`ex_date` 总资产 `99,996.00`）；支持卖出后补登红利税并在 `#corp-form` 增加 `代扣税额` 输入。[账本](live_ledger.py) · [前端](live.js) | 不从复权因子反推个人税后现金 |
| `P0-2` 周档全计划连续退出与 IC 样本量 | `walk_forward_summary` 并列输出完整折条件口径（`h=5` 69 信号）与全计划连续账户口径 `all_scheduled_continuous`（79 信号，因 `sh.601989` 2025-09-05 退市缺报价标 `incomplete` 且截断于 `2025-09-04`），并拆分披露完整折 `rank_ic_by_arm`（`n=69`）与全计划 `rank_ic_all_scheduled`（`n=79`）。[滚动实验](research_model.py) | 跳过缺报价折的完整折均值不冒充全计划连续账户 |
| `P0-3` 助手第三日期覆盖与滚动起点过滤 | `local_planner._read` 在 `explicit_window=True` 时无条件锁定 `target_asof`/`target_start`（实库 `2026-12-02` 问 `截至 2024-06-28` 即便模型强传 `2026-12-01` 仍返回 `-21.19%`）；`_detect_dates` 支持同年短区间 `2026-12-01 至 12-02`，`_walk_forward_section` 按 `start` 过滤后返回 `0 期` 并标明最近到期信号 `2026-10-16`。[本地模型](local_planner.py) · [研究助手](live_agent.py) | 零样本窗口绝不做零分母计算 |
| `P1-4/5/6` 与 `P2-7` 健康检查、重启续补、全史因子与查库优化 | `daily_health` 与 `report_digest` 共用 `_collect_watchlist_statuses`（消除 4 参调用崩溃、统一 `ex_rights_unverified` 并新增 `missing_watchlist_quotes`）；新增 `pending_backfill_days` 表且 `missing_trading_days` 扫描首日至目标日缺口，服务重启后仍自动补齐旧漏跑日；`reconcile_recent_factors` 命中修订后对该股全史重算并核验左边界连续性；`walk_forward_summary` 同时暴露折均与合计成交率；`report_digest` 批量预加载账户与行业（0 现金扫 300 股 `< 40` 次 SELECT）。[主程序](guanshi.py) · [研究历史](research_history.py) | 未改动任何已冻结历史日报 |
| `Top 1` 收盘变化清单 | `report_digest["closing_changes"]` 对比相邻冻结日报（前日缺失报 `unavailable`/无法比较），首页最多展示 3 项并接入助手 `changes` 专题。实库 `2026-12-02` 月档精确复现三例：**生益电子升至第 1**（昨日第 2、连续 4 日前三、当日 `+1.91%`、20 日涨幅 `+51.73% → +36.27%`、`2026-11-04` `+13.47%` 滚出窗）、**寒武纪新进前三**（昨日第 4、拓荆科技退出、200 股需 `218,000` 元超本金）、**锐捷网络跨期限上升**（月档 `6→4`、120 日档 `19→3`、月档收盘可买递补第 2 位）。[主程序](guanshi.py) · [前端](live.js) | 连续无变化日合并为单条提醒 |
| `Top 2` 候选历史成绩单与小账户只读组合预演 | 新增 `GET /api/research/scorecard` 与 `GET /api/portfolio-preview` 并接入首页、个股详情及助手。实库 `2026-12-02` 月档（22 期已到期）：**第 1–3 名** `66/66` 席、`16/22` 期跑赢 ETF（个股 `35/66`）、期均超额中位数 **`+5.36pp`**、下四分位 Q25 **`-3.10pp`**、10 万/25% 初始上限可执行 `54/66` 笔（含可展开 22 期明细，附非概率声明）；**第 4–10 名** `15/22` 期、`+1.73pp`；**第 11–30 名** `11/22` 期、`+0.44pp`。60 日两两相关性：原始前三 **`0.706–0.728`**、可买前三 **`0.493–0.672`**；生益电子 267 股占用 **`24,956.49`** 元、单股独立跌 5% 税费前亏损 **`1,247.82`** 元（严格只读）。[滚动实验](research_model.py) · [主程序](guanshi.py) | 历史分组表现不构成明日上涨概率；预演绝不改动现金或委托 |
| `Top 3` 决策日记与到期周复盘 | 新增 `decision_notes` 表、`GET/POST /api/decisions`、`POST /api/decisions/<id>/ack` 及助手 `decisions` 专题：绑定 `report_sha256`、区分 `当晚实时` 与 `事后回填`，满观察期自动对照个股/ETF 复权收益、当时 10 万可买性与 `manual_orders` 精确到分的真实成交/费用，支持标记已复盘归档，且「跳过」「观察」严格零影响个人模拟账本盈亏。[主程序](guanshi.py) · [前端](live.js) | 仅作个人决策复盘，不自动生成委托 |

**二次外部只读审计整改与验收状态（2026-12-04，上海时间）**　在 `monthly-research` 工作线及首轮 Top 1~3 升级基础上，已完成第二轮只读审计指出的全部 **10 项问题（`P0-1..4`、`P1-5..8`、`P2-9..10`）** 与 **5 项最小收敛能力（日常健康验收、个人可买/除权对账、滚动评估共同终点与预登记挑战、助手/Ollama 统一契约）** 的落地、三年实库隔离复算及双端浏览器验收。工作区位于 `仓库根目录`（分支 `codex/stock-research-prototype`，未提交）。

- **个人库（原样保留）**　`~/.guanshi/personal.sqlite3` 保留 2026-10-26 至 12-02 共 28 份历史回填日报、0 份前瞻日报及空自选/模拟账本（SHA-256 `86c1a2336b90d747fe5063c82f129ac50b4cf56b14ad9d7dfe5d8841ee359277` 全程未变）。所有写入联调与浏览器验收均在 `/tmp` 隔离副本执行并于结束后删除。
- **研究库（原样保留）**　`~/.guanshi/research.sqlite3` 的 `research-status` 为 `ready`，数据版本 `baostock-weekly-v1-7d04b248d3e123f1442f612374bac0ade99661dca6fa36c5de297f150e595329`（`2023-12-01` 至 `2026-12-02`，727 个交易日 + 120 个预热日，156 周名单，381/381 只证券，320,406 行行情，ETF 缺口 0 日）。
- **本机入口与反范围边界**　临时验收服务已关闭，未在后台常驻盘后调度；正式运行方式见 [README.md](README.md)。六因子、10% 止损、收盘静态可买递补及 `rank_ridge_6f` 均保留为研究对照，**未**升级为默认选股规则，未按历史折微调正则或止损阈值，未按板块代码猜测行业，未用后复权因子反推个人税后现金红利。

### 日线开盘价保守模拟（`weekly-horizon-3` / `relative-momentum-4`）三年重放与滚动核对

三处开盘撮合（[账本](live_ledger.py)、[日报试算](live_quant.py)、[历史研究](research_strategy.py)）统一使用 `live_ledger.open_trade_block`（日线开盘价保守模拟：停牌、成交量、个股 ST 与按板块/历史生效日期计算的涨跌停价，含 `2026-07-06` 起沪深主板 ST `±10%` 涨跌幅，不读取日内 `high`/`low`）及统一股数步长（科创板 `200` 股起 `1` 股递增，其余 `100` 股整手）。历史已冻结日报保留原版本字段不变。

| 期限（`2023-12-01`~`2026-12-02`） | 约 75% 持有 510300（扣费 / 回撤） | 价格动量（扣费 / 回撤 / 超额 / 完成期） | 分期限规则（扣费 / 回撤 / 超额 / 完成期） |
| --- | --- | --- | --- |
| 一周（5 日） | `+18.85%` / `18.27%` | `-44.31%` / `66.05%` / `-63.16pp` / 120 期 | `-58.92%` / `68.04%` / `-77.77pp` / 120 期 |
| 一个月（20 日） | `+18.85%` / `18.27%` | `+29.27%` / `29.53%` / `+10.41pp` / 34 期 | `+8.60%` / `26.92%` / `-10.26pp` / 34 期 |
| 半年（120 日） | `+18.85%` / `18.27%` | `-32.65%` / `44.43%` / `-51.50pp` / 6 期 | `-25.72%` / `51.47%` / `-44.57pp` / 6 期 |

| 二次审计整改项 | 本轮实施与三年隔离实库实测证据 | 边界与未覆盖项 |
| --- | --- | --- |
| P0-1 滚动共同终点与未结清剔除 | `walk_forward_summary` 每折所有对照臂与退出规则严格对齐共同估值日 `common_end` 并共用同一 510300 基准；缺报价持仓返回 `status='incomplete'`（`net_return=None`）并排除出折均值与退出对照；止损首次触发经跌停顺延至到期日仍保留 `stopped_legs` 归因。实库 `2026-12-02` 月档（5 折 / 22 个独立信号）：10 个臂折均 ETF 均为 **`+1.28%`**（`full_6f -2.53%` / 成交率 `55.33%`、`rank_ridge_6f -6.95%` / `80.67%`、`affordable_6f -7.35%` / `100.00%`、`momentum_raw +15.57%` / `85.33%`；Rank IC 分别为 `-0.0838` / `-0.0721` / `+0.0331`；本地等权折均 `+0.78%`）；固定到期 vs 10% 止损对齐 `common_end=2026-11-16`（同期 ETF 均为 **`+4.26%`**，固定到期 `-10.51%` / 超额 `-14.77pp` vs 止损 `-17.08%` / 超额 `-21.35pp`，止损 20 笔、顺延 1 次）。周档（7 完整折 / 69 信号）自动识别并剔除含退市股 `sh.601989`（2025-09-05 缺报价）的第 3 折，其余 7 折全部 10 臂共享 ETF `-0.85%`。[滚动实验](research_model.py) | 实证显示六因子、`rank_ridge_6f`、收盘递补与月档 10% 止损均未胜过 20 日价格动量，均保持实验对照不升级为默认规则 |
| P0-2/P1-7 科创板 200+1、ST 规则与账户可买核对 | 统一科创板 `200` 股起 `1` 股递增与 `2026-07-06` 起沪深主板 ST `±10%` 涨跌幅；新增共享 `max_buyable_shares` 与 `/api/account` 历史日期拒绝护栏；`report_digest` 同屏展示原前三 vs 收盘静态可买递补与板块/行业来源。实库 `2026-12-02` 月档 10 万 / 25% 上限下：原前三 `3/3 科创板` 仅 **1/3** 可买（生益电子 `sh.688183` 最多 **`267` 股**，盛美上海超上限，寒武纪超现金），收盘静态可买前三为生益电子（267 股）+ 递补锐捷网络（`sz.301165`，200 股）+ 软通动力（`sz.301236`，600 股）。[账本](live_ledger.py) · [主程序](guanshi.py) | 行业分类需显式导入生效日与观测日不晚于当日的记录，缺失标为「未知」 |
| P0-3 公司行动对账与自选连续复权 | 新增 `corporate_actions` / `ledger_events` 与 `GET`/`POST /api/corporate-actions`（支持按发行人公告幂等录入现金分红、送股、转增与到账日，区分已到账/应收红利与价差/手续费拆分）；自选回撤改用连续后复权路径并在未同步复权因子时标「除权待核对」。比亚迪 `sz.002594` `2025-07-29`（10送8转12派39.74）实测单测确认：账本 `100→300` 股 + `397.40` 元红利按到账日结转，自选复权变动 `+0.37%`、回撤 `0.00%`（消除 `-66.94%` 误报）。[账本](live_ledger.py) · [主程序](guanshi.py) | 红利税差异需用户按券商交割单录入 `tax` 字段，不自动从复权因子反推 |
| P0-4 助手与 Ollama 统一日期/证据契约 | 新增 `resolve_query_window` 与共享 `execute_evidence_query`，支持显式历史日、自然月双月对比、不带「那」的策略追问继承历史截止日、今日可买与滚动样本外专题；升级 `local_planner.py` 工具模式并在用户指定历史日期时强制对齐 `as_of`/`start`。实库 `2026-12-02` 实测：问「截至 2024-06-28，价格动量扣费收益多少？」离线助手与省略 `as_of` 的合法 Ollama 工具调用均精确返回 `2024-06-28` 与 **`-21.19%`**（`weekly-horizon-3` 科创板 200+1 口径）；紧接追问「分期限规则呢？」（不带「那」）保持 `2024-06-28` 返回 **`-17.07%`**；固化 32 条中文问答回归矩阵。[研究助手](live_agent.py) · [本地模型](local_planner.py) | 实机本机 Ollama 仍待用户本机安装模型后联调 |
| P1-5/P1-6/P1-8/P2-9/P2-10 调度、修订、切分、并发与 UI 竞态 | 调度 `_scheduled_tick` 在旧漏跑日回补失败时仍优先冻结今晚 `forward` 日报、支持岁末交易日历自动重试与 SQLite `locked`/`busy` 60 秒有界退避，新增只读 `GET /api/health`（`2026-12-02` 实库 `forward_count=0`, `backfill_count=28`）；研究库 `revision` 纳入 `securities`/`gap_notes` 并新增 `revision_notes` 与 `reconcile_recent_factors`；滚动切分改 252 日锚定前缀不变（实库 `2025-05-29` `n=359` vs `2025-05-30` `n=360` 第 1 折完全一致）与事前 PE 三分位；`live_research.py` 改按查询键独立加锁；`live.js` 补全全部异步面板 `id === refreshId` 失败/收尾竞态护栏及 `#curve-jump` 键盘焦点/Escape 返回。[主程序](guanshi.py) · [研究历史](research_history.py) · [页面适配](live_research.py) · [前端交互](live.js) | 真实多日无人值守前瞻运行与 Colab 云端环境仍待实际环境观测 |

- **历史口径归因（`weekly-horizon-1` → `weekly-horizon-2` → `weekly-horizon-3`）**　首轮移除日内 `high`/`low` 前瞻使月档分期限规则由 `+47.98%` 修正为 `+8.81%`（首次分岔于 `2024-05-14`）；本轮统一科创板 `200+1` 股数步长后，月档价格动量由 `+29.24%` 微调为 `+29.27%`（截至 `2024-06-28` 为 `-21.19%`），分期限规则由 `+8.81%` 微调为 `+8.60%`（截至 `2024-06-28` 为 `-17.07%`）。

**本轮回归与门禁结果**　隔离服务浏览器验收通过桌面（`1380×900`）与移动端（`390×844`）三页检查（`#report` 健康条与原前三/收盘可买递补、`#backtest` 滚动面板共同终点/Rank IC/Rank-Ridge 及 `#curve-jump` 焦点与 `Escape` 返回、`#account` `截至 2026-12-02` / 盈亏拆分 / 公司行动表单；0 控制台报错、0 页面横向溢出）；全部 Python 单测、JS 语法/单测、乱序竞态验证与 `dev_co` 仓库门禁见命令输出。

```sh
.venv/bin/python -m unittest discover -v
node --check live.js
node --test quant.test.cjs paper.test.cjs watch.test.cjs
.venv/bin/python ~/.codex/skills/dev_co/scripts/repository_check.py check --root . --scope monthly-research
```

**阶段验收记录（2026-12-03 初版参考）**　初版 `monthly-research` 完成三年历史研究库断点续采（381/381 只、320,406 行行情）、海通证券/中国重工退市核查、28 份冻结个人日报核对、研究助手组合问答、三年自训回导网页接线与桌面/手机（390×844）零溢出实测；初版回测数值因 `weekly-horizon-1` 撮合口径已由上表 `weekly-horizon-2` 取代。

**后续产品边界与下一步**　P2（公司行动/分红送转明细账本、日内限价单）留作下一阶段，另需实测实机 Ollama、Colab 云端与首个真实前瞻收盘日。当前授权覆盖本机开发、测试与免费个人研究；Git 提交或推送、公开发布、云端部署、真实行情共享和券商下单各自需要相应授权。私有行情与账本保存在用户本机。

## 个人版研发验收 · 2026-12-03

真实个人工作台见 [live.html](live.html)，安装和命令见 [README.md](README.md)。原型页面仍是可独立运行的虚构演示。个人后台采用 Python 与 SQLite，默认免费 BaoStock，当前只供本人使用。已实现独立短中长期排名、归档问答与自选、历史回测、独立自动与手动模拟、扩展名单、对照模型训练和结果核验。自动策略的默认规则与可选预算实验分别冻结；当日无买入候选可以正常归档。

| 验收对象 | 本机证据 | 仍需观察 |
| --- | --- | --- |
| 真数据与历史范围 | 2026-10-26 至 12-02 共 28 个交易日，各 300 只。核对了 8,400 个截面、六期周名单及逐股原始价格与后复权时间窗口。12 月 2 日另与带当日日期的中证 300 只成分文件逐只对照 | 其余 27 日保留其周快照口径。样本未覆盖所有临时调样或公司行动 |
| 采集、账本与调度 | 隔离库实际跑通周日休市、12 月 2 日全池增量和同日重复运行。修复停牌空量、断档冷启动、BaoStock 匿名会话被另一进程登出。测试覆盖定时触发、回填隔离、停牌、不能确认成交、到期次日开盘退出与事务回滚 | 现有 28 份归档均为历史回填；阿里云与长期无人值守运行尚未现场验证 |
| 量化证据 | 回测与账本用同一组冻结信号交叉核对。真实归档在 5/20/120 日分别走完 4/1/0 个历史试算期。12 月 2 日三档均无「考虑买入」。模型笔记本用 8,400 行真实归档在本机跑完并报告样本不足 | 证据不足以证明未来收益。现金收益、回撤和持仓受日线撮合及研究费率假设影响；Colab 云端和实盘未验证 |
| 真实网页与研究操作 | Chromium 检查桌面、手机，原入口可进入真实工作台；图上各期涨跌与冻结理由相同。财报标明报告期、披露日、抓取时间与修订局限。自选保存、扩展整份名单等写操作在隔离数据库副本验收 | 朋友使用时的数据展示权另行确认。资料源对修订前财报的历史可得性未核实，仅用于查看 |

本轮共通过 61 项 Python 测试和 24 项原型 JavaScript 测试。联合审计发现，带前后空格的扩展名单曾在发布后反复进入待处理队列。启用与发布现使用同一套名称规则，测试覆盖 64 字上限及发布后队列清空。日报分别显示周名单快照日期、当日是否另有文件逐只核对，以及核对文件来源。独立验证区间登记后，数据库拒绝修改或删除该记录。

重启服务后，原入口和个人工作台都读回 28 份归档。用 Chromium 在 320、390、1380 像素三种宽度切换 12 月 1 日和 2 日的日报，核实两天都显示 11 月 30 日的周名单，只有 12 月 2 日展示当日文件和 300 个代码一致。agy 逐项复核修复后，同意个人版通过本机验收。

下一项实证是记录启用后的第一个真实收盘日，再与次日模拟账本核对。部署、公开发布与涉及真实资金的操作各自需要对应环境和授权。

## 第一版定案

### 真实个人版的研发顺序

个人在已有的阿里云主机上使用免费 BaoStock。默认名单为当时的沪深 300，交易日收盘后自动留档。朋友共用的真实行情展示权待核实。排名靠前进入观察；只有同期限、同策略的独立验证支持扣费正收益时，才能进入「考虑买入」。三个期限分别比较，每份日报可以没有买入候选。

| 阶段 | 已定做法 | 验收出口 |
| --- | --- | --- |
| 产品与数据 | 保留历史回测、从启用日起的自动模拟、用户手动模拟三本独立记录。个人研究预算为零 | 真实日期、当时范围、价格口径与信息可见时间可追溯 |
| 架构与技术原型 | Python 采集和计算，SQLite 原子归档；网站读取同一份日报。保留原型作为独立演示。单机个人使用优先，避免引入额外服务 | 一个真实交易日的数据能完成归档、重启后读取、重复运行不更改旧判断 |
| 逐步接入 | 先接 300 只股票、5/20/120 日价格规则及中文依据；再接独立模拟账本、期限回测、研究视图与本地导出 | 同一日可从报告追溯至原行情，非交易日、失败和没有入选各有明确状态 |
| 审计及真实验收 | agy 提出三类必须回归的反例：回填冒充前瞻、不可成交却计算盈利、演示或事后财报混入 | 自动与手动成交可复核，数据不全显示缺口，程序和真实采样分别验收；收益效果需后续真实观察期 |

Python 标准库 HTTP 服务默认只监听本机；单一 SQLite 数据库支持同一台机器上的调度程序和网页并发。选择 SQLite 是为了使快照、日报与模拟入账可以在同一个事务中提交和备份。数据供应商集中于采集模块，网页与策略无需持有数据源账户。跨设备公开服务、多人授权与云端发布属于另行核实的边界。

历史回测、自动策略模拟和个人手动模拟都作为第一版可独立使用的模块交付。历史回测和自动模拟可以运行同一版本的策略，使用相同的交易日历、费用和模拟成交规则。手动模拟沿用相同的成交规则，由用户决定每笔委托，独立记账。三个模块保留扩展接口，便于接入新策略、Colab 模型或新的模拟成交方式。具体接口形式在技术设计阶段确定。

以下保留设计阶段的演示原型记录。真实个人版的交付状态见文首验收表。

| 必做能力 | 收盘后的用户动作 | 演示原型阶段的验证结果 |
| --- | --- | --- |
| 分期限选股 | 首页选「未来一周 / 未来一个月 / 未来半年」，分别检验未来 5、20、120 个交易日相对同名单的表现，默认打开一个月。实验室保留一年期研究。预测期限、仓位退出规则分别设定 | 现有原型仍使用 5、20、250 个演示交易日。能查看池内排名、判断及改判条件，并在同一只股票上比较模型与透明规则。半年档待实现并验证 |
| 研究助手与图表 | 用中文找候选、追问理由或风险，决定是否加入自选 | 助手根据当前日期调用本地选股和回测工具。图表对照个股与样本走势。进入委托时保留研究的股票、观察期和模型，用户可以再次核对 |
| 历史回测（量化实验室） | 用历史数据检验一套规则，核对扣费后的赚亏、回撤、胜负次数和已走完的观察期数 | 比较透明规则、预测模型和等额买入持有。改变持股数与费用，核对逐笔成交、累计收益、从高点到低点的最大跌幅，以及真正走完了几期 |
| 自动策略模拟 | 启用一套策略后，每个交易日收盘自动生成并保存决定，再按事先约定的规则模拟成交。即使当天没打开观市，也能回来核对成交、未成交和盈亏。策略改版后保留旧版本记录 | 待实现从启用日起无人值守运行的独立策略账本 |
| 个人手动模拟 | 用虚拟资金自己决定买卖，与策略自动运行的结果分别复盘 | 10 万元起始资金，默认单票仓位上限 25%，可以调整。支持次日开盘或全天限价、撤单、T+1 和整手约束。按成交先后核算成本，分开显示已卖出与持仓盈亏 |
| 盘后提醒与复盘 | 忙过几天再回来，先看哪些判断已经改变或到期 | 对照加入时和现在的意见。自选存下原始理由、关键数据和改判条件，旧自选和历史推荐标明重建依据。持仓即使没加入自选也有独立的观察期 |
| 数据与自训 | 想深入时，把同一份数据带去 Colab | 导出截止当日的 CSV，用笔记本修改特征、训练和验证，再把结果导回网页，对照同日的中期排名 |

默认观察期和 25% 仓位上限都是原型的产品选择。门槛与仓位也可由后续真实数据实验检验。助手支持本地中文研究问法，外部公告检索、在线语言模型及定时推送留在真实数据阶段。

开源交付的范围定为界面、策略与账本代码、测试、训练笔记本和可复现的演示样本。接入真实行情时，把数据许可和代码许可分别说明，使用者可以配置自己有权使用的数据源。

## 怎样判断“有用”

- **对用户**，第一次打开就能找到一只候选，讲清理由和反面依据，并把决定存下来。再次打开能核对自己当时看到了什么。上述路径已经通过浏览器操作验证，真实新手能否在五分钟内完成仍需用户试用。
- **对策略**，个股的预测、组合的历史表现和个人的成交账本分别核算。个股图表用样本每日等权走势做参考，实验室用等额买入持有作基准。复盘对照同一观察期内可比较股票的平均表现，注明未扣费及无法买卖的样例。
- **对证据**，登记了多少期、到期多少期、实际赚亏多少要分别看。初始日期的长期回测共有 4 次选股计划，其中 3 期走完 250 个演示交易日。训练里的数千条股票日记录和多笔成交都不能增加已经走完的年度观察期。

## 真实 A 股版本的验收条件

1. 接入有相应使用权的行情和财务数据。用真实交易日历、当时可选的股票及公告披露时间重建样本，处理后来退市的公司、复权与分红送转。分别核对沪深等目标市场的交易约束和费用。行情、代码和模型输出各自标明来源与使用范围。[上证信息行情服务](https://www.sseinfo.com/services/assortment/market/) · [巨潮资讯公告](https://www.cninfo.com.cn/new/index)
2. 在观察期开始前冻结策略、模型版本与比较方法，按日存下全部候选和空仓决定。到期后分期限、分市场阶段核对候选结果，以及组合扣除费用、考虑滑点和未成交后的收益与回撤。保留同期简单规则和买入持有的成绩。样本不足或模型落后时，公开原结果。
3. 收盘摘要优先展示与自选和持仓有关的改判、到期及公告链接。接受检查时可以从一条提醒返回原始证据、当时的模型版本和模拟委托。真实券商下单需单独处理账户授权、交易回报与对账。

演示原型中的 12 只股票、行情与财报均为虚构。日线全天委托按触价整笔成交估算，忽略排队。同一日多个盘中触价的真实先后难从日线还原，演示中按委托顺序处理。真实市场扣费后的盈利能力仍待验证。

## 借鉴依据

- Sequoia-X 的突破策略对入选股票使用显式排序。首页因此标明排名依据，并让用户切换方法时继续查看同一家公司。[Sequoia-X 策略](https://github.com/sngyai/Sequoia-X/blob/master/sequoia_x/strategy/turtle_trade.py)
- Qlib 的样例区分训练、验证和测试时期，明确持股数、换股与费用。实验室据此展示可复核的区间、成本和成交记录。[Qlib 示例配置](https://github.com/microsoft/qlib/blob/main/examples/benchmarks/LightGBM/workflow_config_lightgbm_Alpha158.yaml)
- 东方财富的条件委托区分信号、委托和失效。Portfolio Performance 将未平仓与已结交易区分，并用先进先出核算分次卖出。这两个设计分别影响了模拟委托和个人账本。[东方财富策略文档](https://emt.18.cn/api/quant-help/ai-strategy/ai-strategy.html) · [Portfolio Performance 交易账本](https://help.portfolio-performance.info/en/reference/view/reports/performance/trades/)
- 个股研究参考 Simply Wall St 将公司分析拆成可展开的证据维度。[公司分析说明](https://support.simplywall.st/hc/en-us/articles/360001740916-How-does-the-Snowflake-work)

## 本地使用与验证

本轮定案经过三次核对。第一次按首次选股、跨日重访和成交顺序重现问题。第二次用实际浏览器核对从助手到委托再到复盘的全过程。最后由 agy 逐项复核，对比另一只股票后保留原研究对象，从持仓卖出沿用最早剩余批次，来源缺失的旧账本明确标注。两项末轮反例通过后，双方同意封版。

浏览器打开同目录的 `index.html`。也可以运行 `python3 -m http.server 8000 --bind 127.0.0.1`，再访问 `http://127.0.0.1:8000`。自选与账本保存在当前浏览器和入口中，切换浏览器或从文件切换到本地服务时会使用另一份记录。

- `node --test quant.test.cjs paper.test.cjs watch.test.cjs` 可运行 24 项回归，覆盖训练时点、模型归因、无法卖出处置、费用与 FIFO、自选快照和跨日提醒。
- 桌面与 390 像素宽 Chromium 验证了模型与规则分歧、助手到委托的股票和观察期、成交后的来源、快进后直达原始记录。年度例子还从创建自选回放了 251 个演示交易日，核对自选与模拟持仓的到期日。
- 自训笔记本已用导出数据在本地 CPU 运行，并将 `challenger.json` 导回网页。Google Colab 云端运行环境尚未实测。
