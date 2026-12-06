<p align="center">
  <img src="docs/images/hero-banner.jpg" alt="观市 · A 股盘后投研工作台主视觉" width="100%">
</p>

<h1 align="center">观市 · Guanshi</h1>

<p align="center">
  <strong>面向白天上班的 A 股个人投资者：盘后自动留档、三年历史对照、多用户隔离模拟盘与可核对证据链的开源投研工作台。</strong>
</p>

<p align="center">
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-245cdb?style=flat-square&logo=python&logoColor=white">
  <img alt="PostgreSQL 15 & SQLite" src="https://img.shields.io/badge/Storage-PostgreSQL%2015%20%7C%20SQLite-14213e?style=flat-square&logo=postgresql&logoColor=white">
  <img alt="LLM Providers" src="https://img.shields.io/badge/Assistant-Offline%20%7C%20Gemini%20%7C%20OpenAI%20%7C%20Ollama-295de0?style=flat-square">
  <img alt="License MIT" src="https://img.shields.io/badge/License-MIT-157257?style=flat-square">
  <a href="https://stock.wangjinkun333.me/"><img alt="Live Workbench" src="https://img.shields.io/badge/Live-stock.wangjinkun333.me-b97926?style=flat-square"></a>
</p>

---

## 为什么做观市

收盘后打开工作台，先回答三个最实际的问题：**今天看哪只、为什么看、自己的资金买不买得起。** 每个交易日收盘后将名单、行情、排名理由与委托计划原子冻结，过一周、一个月或一年仍能回到当时的原始日报逐笔核对结果，避免事后美化记忆。

| 核心模块 | 解决的问题 | 关键设计 |
| :--- | :--- | :--- |
| **盘后冻结日报** | 避免回看改写与漏跑断档 | 每日 `20:30`（上海时间）自动采集沪深 300 与中证当日成分并封存；支持漏跑日自动补存为「历史回填」而不补算模拟成交 |
| **三年历史对照** | 区分策略表现与大盘 Beta | 独立保留 `2023-12-01` 起的周成分快照、原始/后复权日线与 `510300` ETF 基准，支持 252 日锚定滚动样本外检验与候选成绩单 |
| **多用户隔离账本** | 团队/亲友共用行情但账本独立 | PostgreSQL 分 Schema 隔离（`user_<id>`），每人独享自选股、10 万元手动模拟账户、公司行动/红利税台账与决策日记 |
| **可核对研究助手** | 杜绝模型编造数字与未来穿越 | 默认内置零延迟离线工具；网页支持热切换 **Gemini API / OpenAI 兼容 / 本机 Ollama**，模型只做只读工具编排，页面直出工具数值与证据链接 |
| **受控准入安全** | 公开部署防止外部滥用额度 | 独立登录与受邀注册界面、PBKDF2 密码哈希、30 天 `HttpOnly` 会话、`X-CSRF-Token`、IP 限流及管理员邀请码轮换 |

---

## 界面预览

### 1. 独立登录与受邀注册（桌面端 & 移动端）

内置深靛蓝双栏认证页与手机端自适应布局，新成员凭管理员发放的 `XXXX-XXXX-XXXX` 邀请码即可自助开通独立个人空间。

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/ui-auth-login.png" alt="观市桌面端登录页" width="100%">
      <br><sub>桌面端登录界面（1380×900）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/ui-auth-register.png" alt="观市桌面端受邀注册页" width="100%">
      <br><sub>桌面端受邀注册界面（自动分段邀请码校验）</sub>
    </td>
  </tr>
</table>

<details>
  <summary>查看移动端（390×844）自适应登录效果</summary>
  <p align="center">
    <img src="docs/images/ui-auth-mobile.png" alt="观市手机端登录页" width="320">
  </p>
</details>

---

### 2. 盘后日报、收盘变化清单与小账户预算核对

顶部提供一行盘后健康状态条（区分前瞻与回填份数、核对当日名单、除权状态与下一交易日历）及「今晚值得知道的变化」，直观标出 10 万元 / 单票 25% 上限下的整手可买股数、收盘可买递补与 60 日相关性。

<p align="center">
  <img src="docs/images/ui-report.png" alt="观市盘后日报、健康状态条与收盘变化清单" width="100%">
</p>

---

### 3. 带可追溯证据链的多模型研究助手

支持围绕当前日报、显式历史截止日/自然月区间、收盘变化、候选成绩单、滚动样本外与个人决策日记做中文多轮追问；用户显式指定历史日期时无条件锁死时间窗口，所有回答均附工作台直达查证链接。

<p align="center">
  <img src="docs/images/ui-assistant.png" alt="观市研究助手与可核对证据链接" width="100%">
</p>

---

### 4. 三年历史回测与同期 ETF 基准对照

以 10 万元起步、单票上限 25%、日线开盘价保守撮合（考虑停牌、成交量、ST、板块涨跌停及科创板 200+1 股数步长）对比策略扣费净值与约 75% 买入持有 `510300` ETF，并支持滑块逐日查看与一键跳转当期持仓明细。

<p align="center">
  <img src="docs/images/ui-backtest.png" alt="观市三年历史回测与沪深300ETF对照曲线" width="100%">
</p>

---

### 5. 独立十万模拟账户与公司行动对账

每位注册用户拥有独立模拟账本：基于最新前瞻日报在下一交易日 `09:15` 前提交开盘模拟委托，严格执行 T+1 与整手约束，完整拆分未实现价差、已到账红利、净应收红利、账户级红利税与累计手续费。

<p align="center">
  <img src="docs/images/ui-account.png" alt="观市独立十万手动模拟账户与公司行动对账" width="100%">
</p>

---

### 6. 模型 Provider 热切换与成员准入管理

管理员可在 `#models` 一站式配置 **Google Gemini（支持 AI Studio / Ultra 赠金）**、**DeepSeek / OpenAI / 通义千问 / OpenRouter / 自定义 OpenAI 兼容接口** 与 **本机 Ollama**，并随时测试连接、热切换当前模型、复制/轮换注册邀请码或一键暂停新注册。

<p align="center">
  <img src="docs/images/ui-models.png" alt="观市模型配置与成员准入邀请码管理面板" width="100%">
</p>

---

## 系统架构与存储设计

<p align="center">
  <img src="docs/images/architecture-visual.jpg" alt="观市多用户 PostgreSQL 分层存储与 AI 投研架构概念图" width="100%">
</p>

```mermaid
flowchart LR
    subgraph Sources["免费公开数据源（每晚 20:30 零 Token 采集）"]
        BS["BaoStock 日线 / 复权 / 日历 / 财报"]
        CSI["中证指数 当日沪深300成分 XLS"]
    end

    subgraph Runtime["观市容器服务（Python 3.12）"]
        SCHED["guanshi.py 盘后调度与原子归档"]
        HTTP["live_http.py + auth_service.py\nHttpOnly Session / CSRF / 限流"]
        AGENT["local_planner.py + live_agent.py\n只读证据工具编排"]
    end

    subgraph PG["PostgreSQL 15（guanshi_prod）"]
        PUB["public Schema\n共享日报 / 日历 / 自动账本 / 认证 / 模型配置"]
        RES["research Schema\n三年周名单 / 32万+ 日线 / 510300 基准"]
        USR["user_1 .. user_N Schema\n独立自选 / 10万模拟账户 / 公司行动 / 决策日记"]
    end

    subgraph LLM["可扩展研究助手引擎"]
        OFF["内置离线研究工具（默认）"]
        API["Gemini / OpenAI 兼容 / 本机 Ollama"]
    end

    BS --> SCHED
    CSI --> SCHED
    SCHED -->|"单事务原子推进共享与全部用户账本"| PUB
    SCHED -->|"按交易日增量续传"| RES
    SCHED -->|"SET LOCAL search_path"| USR
    HTTP -->|"按登录态切换 search_path"| PUB
    HTTP --> RES
    HTTP --> USR
    HTTP --> AGENT
    AGENT --> OFF
    AGENT --> API
```

### PostgreSQL 分 Schema 隔离与离线双后端

- **`public` Schema**：存储共享的不可变盘后日报（`archives`，附防改删触发器）、交易所开休市日历、三期限自动模拟账本（`auto_*`）、账户会话表（`auth_*`）与脱敏模型配置（`llm_settings`）。
- **`research` Schema**：存储独立的历史研究库（周名单快照、381 只历史成分证券元数据、32 万+ 行原始与后复权日线及 `510300` ETF）。
- **`user_<id>` Schema**：每位成员注册即自动分配独立 Schema 并同步历史归档时间线，自选股、模拟持仓/委托、公司行动与决策日记物理级隔离，互不可见。
- **本机 SQLite 兼容**：未设置 `DATABASE_URL` 时自动回落至本地 SQLite（默认 `~/.guanshi/personal.sqlite3` 与同目录 `research.sqlite3`），本机开发与 138 项离线回归测试无需启动外部数据库。

---

## 快速开始

### 方式一：本机快速启动（SQLite 零依赖模式）

需要 Python 3.11+ 以及可访问 BaoStock / 中证指数的网络环境：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python guanshi.py serve
```

浏览器打开 `http://127.0.0.1:8765/`。首次启动尚无归档时，可先拉取一段历史回填与三年历史研究库：

```sh
# 补采一段近期历史交易日
.venv/bin/python guanshi.py backfill --start 2026-10-26 --end 2026-12-04
.venv/bin/python guanshi.py status

# 建立独立三年历史研究库（支持断点续采）
.venv/bin/python guanshi.py research-history --start 2023-12-01 --end 2026-12-04
.venv/bin/python guanshi.py research-status
```

常用运行参数：
- `serve --after 19:30`：调整每日上海时间盘后检查起点（默认 `20:30`）。
- `serve --no-schedule`：仅启动网页查看历史归档，不运行后台采集。
- `--db /path/to/personal.sqlite3`：指定独立 SQLite 数据库路径。
- `serve --local-model qwen2.5:7b`：命令行强制使用本机 Ollama 工具调用模型（仅限本机 `11434` 端口）。

### 方式二：PostgreSQL 多用户生产部署（Docker + Nginx + CI/CD）

当配置 `DATABASE_URL`（例如 `postgresql://guanshi_app:<password>@postgres_prod:5432/guanshi_prod`）时，服务自动启用 PostgreSQL 多用户模式：

```sh
# 1. 从现有 SQLite 归档、三年研究库与 llm_providers.json 幂等迁入 PostgreSQL 并初始化管理员
DATABASE_URL="postgresql://guanshi_app:<password>@127.0.0.1:5432/guanshi_prod" \
  .venv/bin/python scripts/migrate_sqlite_to_pg.py \
    --sqlite-dir /opt/guanshi/data \
    --admin-email admin@example.com \
    --admin-name 管理员 \
    --password-stdin

# 2. 启动带反向代理来源校验与会话认证的服务
DATABASE_URL="postgresql://..." \
GUANSHI_AUTH_REQUIRED=1 \
GUANSHI_PUBLIC_ORIGIN="https://stock.wangjinkun333.me" \
  .venv/bin/python guanshi.py serve --host 0.0.0.0 --port 8765 --after 20:30
```

生产交付与自动化流水线文件一览：
- 容器镜像：[Dockerfile](Dockerfile)（Python 3.12 Slim 非 root 用户运行，内置 `/api/livez` 健康探活）
- 迁移脚本：[scripts/migrate_sqlite_to_pg.py](scripts/migrate_sqlite_to_pg.py)（基于 `COPY FROM STDIN`，32 万行日线十余秒内幂等迁入并核验行数与版本指纹）
- 原子发布与热备：[scripts/deploy-guanshi.sh](scripts/deploy-guanshi.sh)（发版前自动 `pg_dump -Fc` 热备、探活失败自动回滚旧镜像）
- 反向代理模板：[deploy/nginx-stock.wangjinkun333.me.conf](deploy/nginx-stock.wangjinkun333.me.conf)（HTTPS 终止与安全响应头，由应用层统一接管会话认证）
- CI/CD 流水线：[.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml)（内置 `postgres:15-alpine` 实库集成测试、`linux/amd64` 镜像离线冒烟测试与一键发布）

---

## 核心研究边界与方法约定

- **保守开盘撮合**：回测、自动模拟与手动模拟统一采用 `live_ledger.open_trade_block` 日线开盘价保守模拟（校验停牌、零成交量、个股 ST 与按板块/历史生效日计算的涨跌停，含 `2026-07-06` 起沪深主板 ST `±10%` 调整，绝不偷看日内最高/最低价；科创板按 `200` 股起 `1` 股递增，其余板块 `100` 股整手）。
- **严格防回看与不可变归档**：`archives`、`holdouts`、`ledger_days`、`pool_archives` 均配置数据库级防修改/防删除触发器；普通历史补算标为「历史回填」，绝不补记模拟成交。
- **公司行动与红利税**：支持按发行人公告幂等录入现金分红、送转股与账户级红利税；连续除权按批次逐日核销，绝不从后复权因子反推个人税后现金。
- **独立验证与扩展名单**：运行 `register-holdout --start YYYY-MM-DD --end YYYY-MM-DD` 可在观测前锁定策略代码指纹；支持上传 UTF-8 CSV（`date,code,name`）启用扩展名单独立排名，以及在首份前瞻日报前通过 `configure-auto --budget 0.40` 设定自动策略总仓位上限；同时提供 [live_colab.ipynb](live_colab.ipynb)、[research_colab.ipynb](research_colab.ipynb) 与 [live_model.py](live_model.py) 用于外部自训模型回传核验。
- **数据来源与虚构演示**：默认行情与日历来自 [BaoStock](https://www.baostock.com/)，当日实时成分来自 [中证指数](https://www.csindex.com.cn/)（周内临时调样、日线排队与财报修订口径局限均在页面明示）。免后端交互演示入口见 [index.html](index.html)（含 12 只虚构股票与纯浏览器账本）。

---

## 本地测试与验证

```sh
# 1. 运行全部 Python 单元测试（SQLite 模式；设置 TEST_DATABASE_URL 同步运行 PostgreSQL 15 实库回归）
.venv/bin/python -m unittest discover -v

# 2. 运行前端语法校验与量化/账本/自选 JavaScript 回归
node --check live.js && node --check auth.js
node --test quant.test.cjs paper.test.cjs watch.test.cjs

# 3. 校验发布脚本语法
bash -n scripts/deploy-guanshi.sh
```

完整产品决定、审计整改记录与阶段实测证据见 [PRODUCT.md](PRODUCT.md)，界面设计规范见 [DESIGN.md](DESIGN.md)。

---

## 许可证

本项目代码、文档与随附的虚构演示按 [MIT 许可证](LICENSE) 开源提供。原始行情、第三方财务数据及其展示权另依对应数据来源协议约定。
