<p align="center">
  <img src="docs/images/hero-banner.jpg" alt="观市 2.0 · A 股全流程 AI 投研工作台主视觉" width="100%">
</p>

<h1 align="center">观市 2.0 · Guanshi</h1>

<p align="center">
  <strong>看盘、选股、复盘、模拟，一屏闭环 —— 面向个人投资者的全 A 实时 K 线、四维量化评分与 AI 投研工作台。</strong>
</p>

<p align="center">
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-245cdb?style=flat-square&logo=python&logoColor=white">
  <img alt="PostgreSQL 15 & SQLite" src="https://img.shields.io/badge/Storage-PostgreSQL%2015%20%7C%20SQLite-14213e?style=flat-square&logo=postgresql&logoColor=white">
  <img alt="AI Engine" src="https://img.shields.io/badge/AI-Gemini%20%7C%20OpenAI%20%7C%20Ollama-295de0?style=flat-square">
  <img alt="License MIT" src="https://img.shields.io/badge/License-MIT-157257?style=flat-square">
  <a href="https://stock.wangjinkun333.me/"><img alt="Live Workbench" src="https://img.shields.io/badge/Live-stock.wangjinkun333.me-d92d3a?style=flat-square"></a>
</p>

---

## 核心理念：按真实股民的每日动线设计

观市 2.0 以个人投资者的真实交易闭环为中心，将全 A 股实时行情、可解释多维量化打分、盘后异动复盘与 7×24 仿真实券商模拟盘整合进清爽现代的四步工作台：

| 核心闭环 | 解决的核心痛点 | 关键能力 |
| :--- | :--- | :--- |
| **① 看盘（一屏三栏终端）** | 看盘缺全局感、搜不到全 A、图表简陋 | 顶部四大指数 + 市场涨跌温度条 + 领涨行业；支持全 A 5000+ 股票代码/名称/拼音秒搜；高清前复权日/周/月蜡烛 K 线与分时图（`MA5/10/20/60`、`MACD/KDJ/RSI`），主图自动标绘**压力位 / 支撑位 / 破位止损线** |
| **② 选股 · 预测（四维雷达）** | 排名缺少明确结论与买卖参考点位 | 覆盖 `沪深 300 / 中证 500 / 科创创业 / 全 A 活跃 / 我的自选`；支持**短线波段（5–10日）**与**中线趋势（20–60日）**双模式一键切换，实时输出 `0–100` 总分与四维拆解（趋势 / 量价 / 动量 / 基本面）、四档评级（`强势看多 / 回踩关注 / 中性观望 / 破位回避`）及介入区间 |
| **③ 每日复盘（盘后三步流）** | 复盘碎片化、明日计划难以核验闭环 | 一页串联 **今日盘面温度综述（支持 Gemini 深度主笔） → 持仓与自选破位/放量异动体检 → 结构化明日交易计划卡**（支持一键转为模拟挂单，次日自动核验是否触及目标价或止损线） |
| **④ 模拟交易（7×24 仿真盘）** | 非交易时段锁死无法挂单、本金与仓位死板 | 默认 **100 万**初始资金（可随时自定义金额或一键重置）；全 A 股 7×24 小时可下市价/限价单（盘中实时撮合，盘后/周末自动进入下一交易日待成交队列并支持撤单）；严格遵循 **A 股 T+1、科创板 200 股起、涨跌停与真实佣金印花税** |

---

## 界面实拍预览

### 1. 看盘终端：现代清爽浅色 & 沉浸深色盯盘双主题

右上角一键切换浅色/深色看盘模式（严格遵循 **A 股红涨绿跌**），左栏在「自选 / 持仓 / 活跃榜」间一点即切，中栏展示前复权蜡烛 K 线与自动支撑压力线，右栏同步呈现四维量化评分、快捷模拟委托与 Gemini AI 深度研判。

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/ui-watch-light.png" alt="观市 2.0 看盘终端浅色模式" width="100%">
      <br><sub>浅色模式 · 日K前复权 + 成交量 + 支撑压力止损线</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/ui-watch-dark.png" alt="观市 2.0 看盘终端深色模式" width="100%">
      <br><sub>深色盯盘模式 · 日K + MACD(12,26,9) 副图</sub>
    </td>
  </tr>
</table>

<details>
  <summary>查看移动端（390×844）自适应看盘效果</summary>
  <p align="center">
    <img src="docs/images/ui-watch-mobile.png" alt="观市 2.0 手机端看盘自适应界面" width="320">
  </p>
</details>

---

### 2. 选股 · 预测：0–100 多维量化打分与双周期点位

在五大股票池间毫秒级切换，按综合评分与四档多空分级筛选，直接给出每只股票的参考关注区间、上方目标压力位与下方破位止损位。

<p align="center">
  <img src="docs/images/ui-screener.png" alt="观市 2.0 四维量化选股雷达" width="100%">
</p>

---

### 3. 每日复盘：盘面综述 → 持仓/自选异动体检 → 明日交易计划卡

自动扫描模拟持仓与自选股的放量走强、回踩支撑或止损警戒状态；结构化填写明日计划后，可一键推送为模拟盘预埋挂单，并在目标交易日自动核对触发结果。

<p align="center">
  <img src="docs/images/ui-review.png" alt="观市 2.0 每日复盘三步闭环" width="100%">
</p>

---

### 4. 模拟交易：7×24 仿真实券商账户与净值基准对比

支持任意 A 股全天候预埋限价单或市价单，冻结资金与 T+1 锁仓清晰可查，随时可撤单或自定义初始本金重开一局，并实时对照沪深 300 基准收益曲线。

<p align="center">
  <img src="docs/images/ui-trade.png" alt="观市 2.0 仿真实券商模拟账户" width="100%">
</p>

---

### 5. 独立认证门户与多模型热切换管理

内置双栏登录与受邀注册界面（PBKDF2 密码哈希、30 天 `HttpOnly` 会话、`X-CSRF-Token`、IP 限流），管理员可在设置页热切换 **Google Gemini / DeepSeek / OpenAI / 通义千问 / 本机 Ollama** 并管理注册邀请码。

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/ui-auth-login.png" alt="观市桌面端登录页" width="100%">
      <br><sub>独立双栏登录界面</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/ui-auth-register.png" alt="观市受邀注册界面" width="100%">
      <br><sub>受邀注册与分段邀请码校验</sub>
    </td>
  </tr>
</table>

---

## 系统架构与多租户隔离设计

<p align="center">
  <img src="docs/images/architecture-visual.jpg" alt="观市 PostgreSQL 多用户隔离与双源行情 AI 架构" width="100%">
</p>

```mermaid
flowchart LR
    subgraph Feed["双源实时与复权行情网关（market_feed.py）"]
        EM["东方财富实时盘口 / 前复权K线 / 行业冷热"]
        QQ["腾讯财经极速行情 / 分时 / 拼音检索容灾"]
    end

    subgraph Engine["观市 2.0 核心服务（Python 3.12）"]
        HTTP["live_http.py + auth_service.py\nHttpOnly Session / CSRF / 限流"]
        QUANT["quant_v2.py\n0-100四维双周期评分 / 支撑压力止损 / 回测"]
        WB["workbench_v2.py\n自选体检 / 每日复盘计划 / 7×24模拟撮合"]
    end

    subgraph PG["PostgreSQL 15 多租户存储（db_backend.py）"]
        PUB["public Schema\n用户会话 / 邀请码 / 模型配置"]
        USR["user_1 .. user_N 独立 Schema\nv2_watchlist / v2_account / v2_positions\nv2_orders / v2_trade_plans / v2_ai_cache"]
    end

    subgraph AI["混合 AI 投研引擎（llm_provider.py）"]
        GEM["Google Gemini / OpenAI 兼容 / 本机 Ollama"]
    end

    EM --> HTTP
    QQ --> HTTP
    HTTP --> QUANT
    HTTP --> WB
    WB -->|"SET search_path TO user_N, public"| USR
    HTTP --> PUB
    WB -->|"按股票+交易日缓存"| GEM
```

- **物理级个人空间隔离**：PostgreSQL 模式下每位注册用户独享 `user_<id>` Schema，自选股、100 万模拟盘持仓/委托、净值曲线、复盘计划与 AI 诊断缓存互不可见。
- **双源高可用行情网关**：[market_feed.py](market_feed.py) 以东方财富实时盘口、一级行业板块与前复权日/周/月 K 线为主源，内置短周期内存缓存，并在网络超时或波动时自动切换至腾讯财经接口无缝兜底。
- **零依赖本机开发模式**：未配置 `DATABASE_URL` 时自动使用本地 SQLite，单条命令即可在本机启动完整工作台或运行全套回归测试。

---

## 快速开始

### 1. 本机零配置启动（SQLite 模式）

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python guanshi.py serve
```

浏览器访问 `http://127.0.0.1:8765/` 即可进入看盘终端。

### 2. PostgreSQL 多用户生产部署（Docker + Nginx + GitHub Actions）

```sh
DATABASE_URL="postgresql://guanshi_app:<password>@postgres_prod:5432/guanshi_prod" \
GUANSHI_AUTH_REQUIRED=1 \
GUANSHI_PUBLIC_ORIGIN="https://stock.wangjinkun333.me" \
  .venv/bin/python guanshi.py serve --host 0.0.0.0 --port 8765 --after 20:30
```

生产运维与持续交付文件：
- 容器构建：[Dockerfile](Dockerfile)（Python 3.12 Slim 非 root 运行，内置 `/api/livez` 探活）
- 原子发布与数据库热备：[scripts/deploy-guanshi.sh](scripts/deploy-guanshi.sh)（发版前自动 `pg_dump -Fc` 热备，健康检查失败自动回滚）
- 反向代理配置：[deploy/nginx-stock.wangjinkun333.me.conf](deploy/nginx-stock.wangjinkun333.me.conf)
- 自动化流水线：[.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml)（PostgreSQL 15 实库单测 + Docker 冒烟测试 + 阿里云自动发布）

---

## 本地测试与质量校验

```sh
# 1. 运行全量 Python 单元测试（含 2.0 行情容灾、四维双周期评分、7×24 模拟撮合与 T+1 回归）
.venv/bin/python -m unittest discover -v

# 2. 校验前端脚本语法与 JS 量化测试
node --check live.js && node --check auth.js
node --test quant.test.cjs paper.test.cjs watch.test.cjs
```

完整产品演进与验收记录见 [PRODUCT.md](PRODUCT.md)。

---

## 许可证

本项目按 [MIT 许可证](LICENSE) 开源提供。实时行情与财务指标仅供个人投研学习与模拟演练参考，不构成任何投资建议。
