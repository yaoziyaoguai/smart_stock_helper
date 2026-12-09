"""观市盘后投研助手：同截止日只读工具调度、多意图组合问答与多轮追问。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from datetime import date, timedelta
from math import sqrt
import re
import sqlite3
from statistics import fmean
from urllib.parse import urlencode

import guanshi as app
from live_ledger import open_trade_block
import live_model
import live_pools
import live_research
import research_history

HORIZONS = (5, 20, 120)
HORIZON_LABELS = {5: "一周（5日）", 20: "一个月（20日）", 120: "半年（120日）"}
METHODS = ("momentum", "horizon")
METHOD_LABELS = {"momentum": "价格动量", "horizon": "分期限规则"}

_SYMBOL_VALID_RE = re.compile(r"(?:sh|sz)\.[0-9]{6}")
_FULL_CODE_RE = re.compile(r"(?i)\b(sh|sz)\.([0-9]{6})\b")
_BARE_CODE_RE = re.compile(r"(?<![0-9])([036][0-9]{5})(?![0-9])")
_DATE_TOKEN_RE = re.compile(
    r"(?<![0-9])(20[0-9]{2})\s*(?:[-/]|年)\s*(0?[1-9]|1[0-2])\s*(?:[-/]|月)\s*(0?[1-9]|[12][0-9]|3[01])(?:\s*日|(?![0-9]))"
)
_SHORT_END_DATE_RE = re.compile(
    r"\s*(?:至|到|~|-|—)\s*(0?[1-9]|1[0-2])\s*(?:[-/]|月)\s*(0?[1-9]|[12][0-9]|3[01])(?:\s*日|(?![0-9]))"
)
_START_AFTER_RE = re.compile(r"(?:至今|以来|起|开始|到现在|到今天)")
_START_BEFORE_RE = re.compile(r"(?:从|自)$")
_END_BEFORE_RE = re.compile(r"(?:截至|截止|到)$")
_PREV_MONTH_RE = re.compile(r"上个?月")
_THIS_MONTH_RE = re.compile(r"(?:本月|这个月|当月)")
_YTD_RE = re.compile(r"今年(?:以来|至今)")

_TODAY_RESET_RE = re.compile(r"(?:今天|今日|本期|当期|最新|到现在|当前日报|回到今天|全部区间|全程|三年)")
_PERSONAL_TODAY_RE = re.compile(
    r"(?:谁买不起|买不起|能买多少|可买多少|预算够不够|我的预算|我的自选|我的持仓|我的账户|今日摘要|健康|除权"
    r"|收盘变化|上次收盘|昨晚以来|今晚值得|组合预演|相关性|决策日记|到期复盘|周复盘|待复盘)"
)
_FOLLOWUP_CUE_RE = re.compile(
    r"^(?:那|那么|如果|再看|继续|换|改看|改成)"
    r"|(?:呢|如何|怎么样|多少|对比|相比|差多少)[？?！!。]*$"
    r"|(?:分期限规则|价格动量|研究策略|研究规则|上面两种|这两种|抗跌|最大回撤|回测|止损|样本外|一周|一个月|半年|(?<![0-9])5\s*[日天]|(?<!1)20\s*[日天]|120\s*[日天])"
)
_ALL_HORIZONS_RE = re.compile(r"(?:短中长|三个期限|各观察期|全部期限)")
_H5_RE = re.compile(r"(?:(?<![0-9])5\s*[日天]|(?<![0-9])5个交易日|一周|周度|周档|短期|短线)")
_H20_RE = re.compile(r"(?:(?<!1)20\s*[日天]|(?<!1)20个交易日|一个月|一月期|月度|月档|中期|中线)")
_H120_RE = re.compile(r"(?:120\s*[日天]|120个交易日|半年|半年档|长期|长线)")
_HORIZON_RULE_RE = re.compile(r"(?:分期限规则|研究规则|研究策略|新规则|候选规则)")
_MOMENTUM_RULE_RE = re.compile(r"(?:价格动量|冻结排名|日报规则|原规则|默认规则)")
_METHOD_DIFF_RE = re.compile(r"(?:冻结.*研究|日报.*研究策略|研究策略.*日报|两种规则|两个规则|规则区别)")

_GUARD_WRITE_RE = re.compile(
    r"(?:帮我|替我|请直接|直接帮我|顺便帮我|立刻|马上)?(?:下单|挂单|撤单|清仓|(?:买入|买进|卖出|卖掉)\s*[0-9]+\s*[股手]|加入自选|加到自选|移出自选|删掉自选|删除自选)"
)
_GAP_INTRADAY_RE = re.compile(r"(?:盘中|分时|几点买|几点卖|盘口|五档|涨停封单|Level-?2|挂多少价|最低点买)", re.I)
_GAP_NEWS_RE = re.compile(r"(?:内幕|重组|传闻|小道消息|最新消息|新闻|舆情|公告原文|研报|主力资金|北向资金|龙虎榜|题材热点)")
_GAP_GUARANTEE_RE = re.compile(r"(?:目标价|能涨到多少|明天必涨|稳赚|包赚|保证赚钱)")
_GAP_PE_RE = re.compile(r"(?:市盈率|(?<![A-Za-z])(?:PE|PB)(?![A-Za-z])|市净率|股息率|估值分位)", re.I)

_BENCH_PHRASE_RE = re.compile(
    r"(?:和|与|跟|同|对|比)?(?:同期)?(?:等额|简单)?(?:买入并?持有|持有)?\s*"
    r"(?:(?:sh\.)?510300|沪深\s*300\s*ETF|ETF|基准|大盘|指数)\s*"
    r"(?:做)?(?:对比|比较|相比|对照|比|好多少|强多少|差多少|多赚多少)?",
    re.I,
)
_BENCH_PREFIX_RE = re.compile(
    r"(?:对比|比较|对照)(?:同期)?(?:等额|简单)?(?:买入并?持有|持有)?\s*(?:(?:sh\.)?510300|沪深\s*300\s*ETF|ETF|基准|大盘|指数)",
    re.I,
)
_SINGLE_REF_RE = re.compile(r"(?:它|这只|该股|刚才那只)")
_STRAT_FOLLOWUP_RE = re.compile(
    r"(?:上面两种|这两种|两种策略|两个策略|这两种规则|谁更抗跌|哪个更抗跌|谁回撤更小|哪种回撤更小|哪个回撤更小|哪个收益高|谁收益高|哪个表现好)"
)
_CHANGES_Q_RE = re.compile(
    r"(?:从上次收盘起变了什么|上次收盘.*变|昨晚以来.*变|今晚值得看|今晚哪三件事|收盘变化|较昨日变化|跟昨天比变了什么|和昨天比变了什么)"
)
_SCORECARD_Q_RE = re.compile(
    r"(?:候选成绩单|历史成绩单|这类推荐过去表现|同名次过去表现|第一到第三名过去|前3名历史胜率|前三名历史胜率|排名分组表现|(?:排前三|前三名|前3名|排第一|排第1).*(?:过去表现|历史表现|胜率|超额))"
)
_DECISIONS_Q_RE = re.compile(r"(?:决策日记|到期复盘|周复盘|待复盘|为什么跳过|当时为什么没买|我记下的理由)")
_DIGEST_Q_RE = re.compile(
    r"(?:谁买不起|买不起|能买多少|可买多少|预算够不够|我的预算|收盘递补|可买递补|集中度|板块集中|行业集中|今日摘要|组合预演|相关性|同涨同跌|跌\s*5%|下跌\s*5%)"
)
_WALK_FORWARD_Q_RE = re.compile(
    r"(?:滚动样本外|滚动信号|滚动评估|样本外成交率|成交率|为什么止损|止损落后|止损对比|止损规则|消融|截面排名|Rank\s*IC|等权基准|六因子|6因子|估值分层|正PE.*三分位)",
    re.I,
)
_TOP_TWO_RE = re.compile(r"(?:前两名|前2名|头两名)")
_HORIZON_PRONOUN_RE = re.compile(r"(?:前三名|前3名|它们|这两只|这几只)")
_COMP_Q_RE = re.compile(r"(?:对比|比较|区别|不同|哪个好|哪个稳|谁更|跟.*比|和.*比|与.*比|相比|PK)", re.I)
_TOP_THREE_RE = re.compile(r"(?:前三名|前3名)")
_WANT_REASON_RE = re.compile(r"(?:为什么|为何|理由|依据|入选|排名|排第几|观察|考虑买入|没有排名|不在排名|怎么看|怎么样|分析)")
_SHORTLIST_DIRECT_RE = re.compile(
    r"(?:为什么选这几只|为何选这几只|为什么选这三只|为什么选它们|这几只为什么|前三只为什么|入选的这几只|为什么是这几只)"
)
_SHORTLIST_GROUP_RE = re.compile(r"(?:这几只|这三只|前三只|前三名)")
_REPORT_WIDE_RE = re.compile(r"(?:本期有哪些|谁排在前|有哪些候选|今天买什么|为什么都|为什么没有买入|暂无新买入|没有买入候选)")
_EXPLICIT_BT_RE = re.compile(
    r"(?:回测|历史检验|历史表现|历史最大回撤|策略最大回撤|扣费收益|扣费后|扣费表现|跑赢|超额|买入持有|持有.*ETF|沪深\s*300\s*ETF|\bETF\b|510300|等权分配|分期限规则|研究策略|研究规则)",
    re.I,
)
_BT_WINDOW_CUE_RE = re.compile(r"(?:表现|收益|差在哪|对比|比较|如何|怎么样|多少|呢)")
_WATCH_Q_RE = re.compile(r"(?:自选|关注变化|关注变动|观察到期|我的关注)")
_POOL_MODEL_RE = re.compile(r"(?:扩展名单|自定义名单|选股名单|模型|岭回归|Colab)", re.I)
_POOL_ONLY_RE = re.compile(r"(?:扩展名单|自定义名单|选股名单)")
_MODEL_ONLY_RE = re.compile(r"(?:模型|岭回归|Colab)", re.I)
_WANT_RISK_RE = re.compile(r"(?:风险|回撤|波动|振幅|大跌|稳不稳|安全|一手|多少钱|本金|门槛|停牌|锁板|缺点|隐患|改变|改判|失效)")
_WANT_ACTIVITY_RE = re.compile(r"(?:换手率|换手|成交额|成交金额|流动性|量比)")
_WANT_VAL_RE = re.compile(r"(?:市盈率|(?<![A-Za-z])(?:PE|PB)(?![A-Za-z])|市净率|估值)", re.I)
_WANT_FIN_RE = re.compile(r"(?:财报|业绩|基本面|净利润|盈利|ROE|净资产收益率|毛利率|季报|年报|披露)", re.I)
_RANK_REF_RE = re.compile(r"第([一二三123])名")
_PAIR_METRIC_RE = re.compile(r"(?:哪个|哪只|谁|更高|更低|更大|更小|更贵|更便宜|它们|这两只|这几只)")
_GROUP_PRONOUN_RE = re.compile(r"(?:它们|这几只|这三只|这两只)")
_OVERVIEW_FALLBACK_RE = re.compile(r"(?:今天|本期|日报|总结|重点|概览|看看)")

_RANK_SLOT_MAP = {"一": 0, "1": 0, "二": 1, "2": 1, "三": 2, "3": 2}


def _iso_day(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label}须为 YYYY-MM-DD 字符串")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"{label}须为标准 YYYY-MM-DD：{value}")
    return value


def _parse_code(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip().lower()
    if not _SYMBOL_VALID_RE.fullmatch(cleaned):
        raise ValueError(f"股票代码格式无效：{value}")
    return cleaned


def _parse_context_day(raw: Mapping[str, object], key: str) -> str | None:
    if key not in raw or not isinstance(raw[key], str):
        return None
    try:
        return _iso_day(raw[key], key)
    except ValueError:
        return None


def _parse_context(raw: object) -> dict:
    if raw is None:
        return {
            "date": None,
            "query_asof": None,
            "query_start": None,
            "focus_code": None,
            "ui_code": None,
            "codes": [],
            "intents": [],
            "horizon": None,
            "method": "momentum",
            "compare_methods": False,
        }
    if not isinstance(raw, Mapping):
        raise ValueError("context 须为字典或 None")
    ctx_date = _parse_context_day(raw, "date")
    query_asof = _parse_context_day(raw, "query_asof")
    query_start = _parse_context_day(raw, "query_start")
    focus = raw["focus_code"] if "focus_code" in raw and isinstance(raw["focus_code"], str) else None
    if focus is not None and not _SYMBOL_VALID_RE.fullmatch(focus):
        focus = None
    ui = raw["ui_code"] if "ui_code" in raw and isinstance(raw["ui_code"], str) else None
    if ui is not None and not _SYMBOL_VALID_RE.fullmatch(ui):
        ui = None
    codes = [
        c for c in (raw["codes"] if "codes" in raw and isinstance(raw["codes"], list) else [])
        if isinstance(c, str) and _SYMBOL_VALID_RE.fullmatch(c)
    ]
    intents = [
        i for i in (raw["intents"] if "intents" in raw and isinstance(raw["intents"], list) else [])
        if isinstance(i, str)
    ]
    h = raw["horizon"] if "horizon" in raw and type(raw["horizon"]) is int and raw["horizon"] in HORIZONS else None
    m = raw["method"] if "method" in raw and raw["method"] in METHODS else "momentum"
    cmp_m = raw["compare_methods"] if "compare_methods" in raw and type(raw["compare_methods"]) is bool else False
    return {
        "date": ctx_date,
        "query_asof": query_asof,
        "query_start": query_start,
        "focus_code": focus,
        "ui_code": ui,
        "codes": codes,
        "intents": intents,
        "horizon": h,
        "method": m,
        "compare_methods": cmp_m,
    }


def _page_url(
    panel: str,
    day: str,
    horizon: int,
    *,
    method: str | None = None,
    stock: str | None = None,
    start: str | None = None,
) -> str:
    params: list[tuple[str, str]] = [("date", day), ("horizon", str(horizon))]
    if start is not None:
        params.append(("start", start))
    if method is not None:
        params.append(("method", method))
    if stock is not None:
        params.append(("stock", stock))
    return f"/live.html?{urlencode(params)}#{panel}"


def _add_ev(
    items: list[dict],
    seen: set[tuple[str, str, str]],
    label: str,
    *,
    value: str | None = None,
    url: str | None = None,
) -> None:
    sig = (label, "" if value is None else value, "" if url is None else url)
    if sig in seen:
        return
    seen.add(sig)
    entry: dict[str, str] = {"label": label}
    if value is not None:
        entry["value"] = value
    if url is not None:
        entry["url"] = url
    items.append(entry)


def _pct(v: float, *, signed: bool = True) -> str:
    return f"{v * 100:+.2f}%" if signed else f"{abs(v) * 100:.2f}%"


def _yuan_unit(yuan: float) -> str:
    if abs(yuan) >= 1e8:
        return f"{yuan / 1e8:.2f}亿元"
    if abs(yuan) >= 1e4:
        return f"{yuan / 1e4:.2f}万元"
    return f"{yuan:,.2f}元"


def _load_snapshot_indexed(db: sqlite3.Connection, day: str) -> tuple[dict | None, dict[str, dict] | None]:
    row = db.execute("SELECT snapshot FROM archives WHERE day = ?", (day,)).fetchone()
    if row is None:
        return None, None
    snap, by_code, _ = app._decode_readonly_snapshot(row["snapshot"])
    return snap, by_code


def _load_snapshot(db: sqlite3.Connection, day: str) -> dict | None:
    return _load_snapshot_indexed(db, day)[0]


def _load_finance(db: sqlite3.Connection, code: str, day: str) -> tuple[dict | None, str | None]:
    # 离线只读查询截至当日的本地财报缓存，不触发外网拉取或写库。
    row = db.execute(
        "SELECT result FROM fundamentals WHERE code = ? AND day <= ? ORDER BY day DESC LIMIT 1",
        (code, day),
    ).fetchone()
    if row is None:
        return None, "本地尚未缓存该股财报（可在个股详情展开「最近已披露财报」拉取核对）"
    data = app._decode_readonly_blob(row["result"])
    fin = data["report"]
    if fin is None or str(fin["publication_date"]) > day:
        return None, None
    return fin, None


def _load_research_bar(db: sqlite3.Connection, code: str, day: str) -> dict | None:
    """只读查询历史研究库当日个股换手率、成交额与解释性 PE/PB，严守查询日不越过研究库区间。"""
    path = live_research.research_path(db)
    if not live_research.has_research_store(path):
        return None
    with closing(research_history.open_research(path)) as rdb:
        span = rdb.execute('SELECT "end" FROM span').fetchone()
        if span is None or span[0] is None or day > str(span[0]):
            return None
        row = rdb.execute(
            "SELECT amount, turnover, pe_ttm, pb FROM bars WHERE date = ? AND code = ?",
            (day, code),
        ).fetchone()
        if row is None:
            return None
        return {
            "amount": float(row["amount"]) if row["amount"] is not None else None,
            "turnover": float(row["turnover"]) if row["turnover"] is not None else None,
            "pe_ttm": float(row["pe_ttm"]) if row["pe_ttm"] is not None else None,
            "pb": float(row["pb"]) if row["pb"] is not None else None,
        }


def _has_research_valuation(db: sqlite3.Connection, day: str) -> bool:
    path = live_research.research_path(db)
    if not live_research.has_research_store(path):
        return False
    with closing(research_history.open_research(path)) as rdb:
        span = rdb.execute('SELECT "end" FROM span').fetchone()
        if span is None or span[0] is None or day > str(span[0]):
            return False
        return (
            rdb.execute(
                "SELECT 1 FROM bars WHERE date = ? AND (pe_ttm IS NOT NULL OR pb IS NOT NULL) LIMIT 1",
                (day,),
            ).fetchone()
            is not None
        )


def _detect_dates(question: str, report_day: str) -> tuple[str | None, str | None, str | None]:
    matches: list[tuple[int, int, str]] = []
    for m in _DATE_TOKEN_RE.finditer(question):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            iso = date(y, mo, d).isoformat()
        except ValueError:
            return None, None, f"问题中的日期 {y:04d}-{mo:02d}-{d:02d} 不是有效日历日期。"
        matches.append((m.start(), m.end(), iso))
    if not matches:
        return None, None, None
    if len(matches) >= 2:
        start_d, end_d = matches[0][2], matches[1][2]
        if start_d > end_d:
            return None, None, f"查询起点 {start_d} 晚于截止日 {end_d}，请检查日期区间。"
        if end_d > report_day:
            return None, None, f"当前日报截止日为 {report_day}，按防未来信息原则不能查询晚于 {report_day} 的日期（{end_d}）。"
        return start_d, end_d, None
    pos, end_pos, single_d = matches[0]
    short_end = _SHORT_END_DATE_RE.match(question, end_pos)
    if short_end is not None:
        y0 = int(single_d[:4])
        mo2, d2 = int(short_end.group(1)), int(short_end.group(2))
        try:
            end_d = date(y0, mo2, d2).isoformat()
        except ValueError:
            return None, None, f"问题中的日期 {y0:04d}-{mo2:02d}-{d2:02d} 不是有效日历日期。"
        if single_d > end_d:
            return None, None, f"查询起点 {single_d} 晚于截止日 {end_d}，请检查日期区间。"
        if end_d > report_day:
            return None, None, f"当前日报截止日为 {report_day}，按防未来信息原则不能查询晚于 {report_day} 的日期（{end_d}）。"
        return single_d, end_d, None
    if single_d > report_day:
        return None, None, f"当前日报截止日为 {report_day}，按防未来信息原则不能查询晚于 {report_day} 的日期（{single_d}）。"
    before = question[max(0, pos - 4) : pos].strip()
    after = question[end_pos : end_pos + 6]
    is_start_only = bool(_START_AFTER_RE.search(after)) or (
        bool(_START_BEFORE_RE.search(before)) and not bool(_END_BEFORE_RE.search(before))
    )
    if is_start_only:
        return single_d, report_day, None
    return None, single_d, None


def resolve_query_window(
    question: str,
    report_day: str,
    prior: Mapping[str, object],
    *,
    date_switched: bool = False,
) -> tuple[str | None, str, list[tuple[str, str, str]], str | None, bool]:
    """统一解析显式日期、自然月对照与同会话历史追问窗口。
    返回 (start, as_of, compare_windows, date_error, explicit_window)。
    """
    parsed_start, parsed_asof, date_error = _detect_dates(question, report_day)
    if date_error is not None:
        return None, report_day, [], date_error, False
    if parsed_asof is not None:
        return parsed_start, parsed_asof, [], None, True

    has_prev_month = bool(_PREV_MONTH_RE.search(question))
    has_this_month = bool(_THIS_MONTH_RE.search(question))
    if has_prev_month or has_this_month:
        cur_dt = date.fromisoformat(report_day)
        this_month_start = date(cur_dt.year, cur_dt.month, 1).isoformat()
        prev_month_end_dt = date(cur_dt.year, cur_dt.month, 1) - timedelta(days=1)
        prev_month_start = date(prev_month_end_dt.year, prev_month_end_dt.month, 1).isoformat()
        prev_month_end = prev_month_end_dt.isoformat()
        if has_prev_month and has_this_month:
            windows = [
                (prev_month_start, prev_month_end, "上个月"),
                (this_month_start, report_day, "本月"),
            ]
            return prev_month_start, report_day, windows, None, True
        if has_prev_month:
            return prev_month_start, prev_month_end, [], None, True
        return this_month_start, report_day, [], None, True
    if _YTD_RE.search(question):
        return f"{report_day[:4]}-01-01", report_day, [], None, True

    prior_asof = prior["query_asof"] if "query_asof" in prior and isinstance(prior["query_asof"], str) else None
    prior_start = prior["query_start"] if "query_start" in prior and isinstance(prior["query_start"], str) else None
    if (
        not date_switched
        and prior_asof is not None
        and prior_asof <= report_day
        and not _TODAY_RESET_RE.search(question)
        and not _PERSONAL_TODAY_RE.search(question)
        and _FOLLOWUP_CUE_RE.search(question)
    ):
        return prior_start, prior_asof, [], None, False
    return None, report_day, [], None, False


def _detect_horizon(question: str) -> tuple[int | None, list[int]]:
    if _ALL_HORIZONS_RE.search(question):
        return None, list(HORIZONS)
    hits: list[int] = []
    if _H5_RE.search(question):
        hits.append(5)
    if _H20_RE.search(question):
        hits.append(20)
    if _H120_RE.search(question):
        hits.append(120)
    if not hits:
        return None, []
    return hits[0], hits


def _detect_method(question: str, prior_method: str) -> tuple[str, bool]:
    asks_horizon_rule = bool(_HORIZON_RULE_RE.search(question))
    asks_momentum = bool(_MOMENTUM_RULE_RE.search(question))
    asks_diff = (asks_horizon_rule and asks_momentum) or bool(_METHOD_DIFF_RE.search(question))
    if asks_diff:
        return "horizon", True
    if asks_horizon_rule:
        return "horizon", False
    if asks_momentum:
        return "momentum", False
    return prior_method, False


def _catalog(
    db: sqlite3.Connection,
    report: Mapping[str, object],
    snapshot: dict | None,
    pools_data: list[dict],
    day: str,
) -> dict[str, str]:
    cat: dict[str, str] = {}
    for rows in report["rankings"].values():
        for r in rows:
            cat[r["code"]] = r["name"]
    if snapshot is not None:
        for s in snapshot["stocks"]:
            cat[s["code"]] = s["name"]
    for p in pools_data:
        for rows in p["rankings"].values():
            for r in rows:
                cat[r["code"]] = r["name"]
    for w in db.execute("SELECT code, name FROM watchlist WHERE added_date <= ?", (day,)).fetchall():
        if w["code"] not in cat:
            cat[w["code"]] = w["name"]
    return cat


def _extract_stocks(question: str, catalog: Mapping[str, str]) -> tuple[list[str], list[str]]:
    found: list[str] = []
    unarchived: list[str] = []
    has_full = "." in question
    by_digits: dict[str, str] | None = None

    if has_full:
        for m in _FULL_CODE_RE.finditer(question):
            code = f"{m.group(1).lower()}.{m.group(2)}"
            if code == "sh.510300":
                continue
            target = found if code in catalog else unarchived
            if code not in target:
                target.append(code)

    # 先收集问题中实际命中的名称，仅对命中的极少数候选（通常 0~3 只）按长度降序消歧，避免每次对 300 只全量排序。
    raw_name_hits: list[tuple[int, str, str]] = []
    for code, name in catalog.items():
        if name in question:
            raw_name_hits.append((-len(name), code, name))
    if raw_name_hits:
        raw_name_hits.sort()
        spans: list[tuple[int, int]] = []
        hits: list[tuple[int, str]] = []
        for _neg_len, code, name in raw_name_hits:
            pos = question.find(name)
            if pos == -1:
                continue
            end = pos + len(name)
            if any(not (end <= s or pos >= e) for s, e in spans):
                continue
            spans.append((pos, end))
            hits.append((pos, code))
        hits.sort()
        for _, code in hits:
            if code not in found:
                found.append(code)

    for m in _BARE_CODE_RE.finditer(question):
        digits = m.group(1)
        pos = m.start()
        if pos >= 3 and question[pos - 3 : pos].lower() in ("sh.", "sz."):
            continue
        if by_digits is None:
            by_digits = {c[3:]: c for c in catalog}
        if digits in by_digits:
            code = by_digits[digits]
            if code not in found:
                found.append(code)
        else:
            guess = f"{'sh' if digits.startswith('6') else 'sz'}.{digits}"
            if guess not in unarchived:
                unarchived.append(guess)
    return found, unarchived


def _stock_metrics(
    db: sqlite3.Connection,
    code: str,
    name: str,
    snapshot: dict | None,
    day: str,
    horizon: int,
    *,
    snap_by_code: Mapping[str, dict] | None = None,
) -> dict | None:
    if snapshot is None:
        return None
    if snap_by_code is not None:
        stock = snap_by_code.get(code)
    else:
        stock = next((s for s in snapshot["stocks"] if s["code"] == code), None)
        if stock is None and "tracking_quotes" in snapshot:
            stock = next((s for s in snapshot["tracking_quotes"] if s["code"] == code), None)
    if stock is None:
        return None

    close_p = float(stock["close"])
    open_p = float(stock["open"])
    high_p = float(stock["high"])
    low_p = float(stock["low"])
    prev_c = float(stock["previous_close"])
    tradable = bool(stock["tradable"])
    is_st = bool(stock["is_st"])
    vol = float(stock["volume"])
    min_lot = 200 if code.startswith("sh.688") else 100

    if "history" in stock:
        hist_src = stock["history"]
        if hist_src and hist_src[-1]["date"] <= day:
            bars = hist_src
        else:
            bars = [b for b in hist_src if b["date"] <= day]
    else:
        bars = []
    adj = (
        [float(b["adjusted_close"]) for b in bars[-(horizon + 1) :]]
        if bars
        else [float(x) for x in stock["closes"][-(horizon + 1) :]]
    )
    win_dd: float | None = None
    off_high: float | None = None
    worst_day: float | None = None
    daily_vol: float | None = None
    if len(adj) >= 2:
        peak = adj[0]
        max_dd = 0.0
        rets: list[float] = []
        a = adj[0]
        for b in adj[1:]:
            if a > 0.0:
                rets.append(b / a - 1.0)
            if b > peak:
                peak = b
            else:
                dd = 1.0 - b / peak
                if dd > max_dd:
                    max_dd = dd
            a = b
        win_dd = max_dd
        top = max(adj)
        off_high = 1.0 - adj[-1] / top if top > 0 else None
        if rets:
            worst_day = min(rets) * 100.0
            if len(rets) >= 2:
                avg_r = fmean(rets)
                daily_vol = sqrt(fmean([(r - avg_r) ** 2 for r in rets])) * 100.0

    vols = [float(b["volume"]) for b in bars[-21:] if "volume" in b]
    vol_ratio: float | None = None
    if len(vols) >= 6 and tradable and vol > 0:
        prior_v = [v for v in vols[:-1] if v > 0]
        if prior_v:
            vol_ratio = vol / fmean(prior_v)

    amount = float(stock["amount"]) if "amount" in stock and stock["amount"] is not None else None
    turnover = float(stock["turnover"]) if "turnover" in stock and stock["turnover"] is not None else None
    pe_ttm = float(stock["pe_ttm"]) if "pe_ttm" in stock and stock["pe_ttm"] is not None else None
    pb_key = "pb" if "pb" in stock else ("pb_mrq" if "pb_mrq" in stock else None)
    pb = float(stock[pb_key]) if pb_key is not None and stock[pb_key] is not None else None
    if amount is None or turnover is None or pe_ttm is None or pb is None:
        rbar = _load_research_bar(db, code, day)
        if rbar is not None:
            if amount is None:
                amount = rbar["amount"]
            if turnover is None:
                turnover = rbar["turnover"]
            if pe_ttm is None:
                pe_ttm = rbar["pe_ttm"]
            if pb is None:
                pb = rbar["pb"]

    return {
        "name": stock["name"] if "name" in stock else name,
        "close": close_p,
        "tradable": tradable,
        "is_st": is_st,
        "amplitude": ((high_p - low_p) / prev_c * 100.0) if prev_c > 0 else None,
        "locked_open": open_trade_block(
            code=code,
            open_p=open_p,
            previous_close=prev_c,
            tradable=tradable,
            is_st=is_st,
            volume=vol,
            side="buy",
            day=day,
        ) is not None,
        "min_lot": min_lot,
        "min_lot_yuan": round(close_p * min_lot, 2),
        "drawdown": win_dd,
        "off_high": off_high,
        "worst_day": worst_day,
        "daily_vol": daily_vol,
        "vol_ratio": vol_ratio,
        "amount": amount,
        "turnover": turnover,
        "pe_ttm": pe_ttm,
        "pb": pb,
        "has_pe": pe_ttm is not None or pb is not None,
    }


def _guard_and_limits(
    db: sqlite3.Connection,
    question: str,
    snapshot: dict | None,
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
) -> list[str]:
    notes: list[str] = []
    if _GUARD_WRITE_RE.search(question):
        notes.append("【只读边界】研究助手仅核对已归档证据，不能直接代为下单、撤单或修改自选；请前往手动模拟页自行确认提交。")
        _add_ev(ev, seen, "前往手动模拟页提交委托", url=_page_url("account", day, horizon))

    gaps: list[str] = []
    if _GAP_INTRADAY_RE.search(question):
        gaps.append("本工作台仅归档收盘后日线，不含盘中分时、五档排队（Level-2）或次日精确买卖时点预测")
    if _GAP_NEWS_RE.search(question):
        gaps.append("本地离线库未接入新闻舆情、内幕传闻、公告全文或主力/龙虎榜资金流数据")
    if _GAP_GUARANTEE_RE.search(question):
        gaps.append("量化排名与历史检验均不构成未来收益保证或目标价预测")
    if _GAP_PE_RE.search(question):
        has_snap_pe = bool(
            snapshot
            and snapshot["stocks"]
            and ("pe_ttm" in snapshot["stocks"][0] or "pb_mrq" in snapshot["stocks"][0] or "pb" in snapshot["stocks"][0])
        )
        has_res_pe = _has_research_valuation(db, day)
        if not has_snap_pe and not has_res_pe:
            gaps.append("当前日线归档仅含价格、成交量与季频盈利指标（净利润/ROE/毛利率），暂未采集市盈率(PE)、市净率(PB)或股息率")
        else:
            gaps.append("PE(TTM)、PB 来自历史研究库当前保存日线（未还原历史财报原始修订版本，负 PE 表示亏损），不含股息率或行业估值分位")
    if gaps:
        notes.append("【能力边界说明】" + "；".join(gaps) + "。")
    return notes


def _candidates_section(
    db: sqlite3.Connection,
    report: Mapping[str, object],
    snapshot: dict | None,
    day: str,
    horizon: int,
    *,
    method: str,
    horizons_list: list[int],
    ev: list[dict],
    seen: set[tuple[str, str, str]],
) -> tuple[str, list[str]]:
    horizons = horizons_list if horizons_list else [horizon]
    parts: list[str] = []
    codes: list[str] = []
    mode_txt = "收盘实时归档" if "mode" in report and report["mode"] == "forward" else "历史回填归档"
    ev_note = str(report["evidence_note"]) if "evidence_note" in report else "尚无验证记录"

    if snapshot is not None:
        stocks = snapshot["stocks"]
        tradable_cnt = 0
        up_cnt = 0
        halted = 0
        st_cnt = 0
        for s in stocks:
            tr = s["tradable"]
            st = s["is_st"]
            if not tr:
                halted += 1
            if st:
                st_cnt += 1
            if tr and not st:
                tradable_cnt += 1
                if s["previous_close"] > 0 and s["close"] > s["previous_close"]:
                    up_cnt += 1
        parts.append(
            f"【池内广度】截至 {day}（{mode_txt}），{report['universe']} 共 {len(stocks)} 只，可交易非 ST {tradable_cnt} 只"
            f"（当日收涨 {up_cnt} 只，停牌剔除 {halted} 只，ST 剔除 {st_cnt} 只）。"
        )

    for h in horizons:
        rows = report["rankings"][str(h)]
        top3 = rows[:3]
        buys = [r for r in top3 if r["decision"] == "consider"]
        for r in top3:
            if r["code"] not in codes:
                codes.append(r["code"])
        detail_lines = "；".join(
            f"第{r['rank']}名 {r['name']}（{r['code']}，{'考虑买入' if r['decision'] == 'consider' else '仅观察'}）：{r['reason']}"
            for r in top3
        )
        if buys:
            names = "、".join(f"{r['name']}（{r['code']}，第{r['rank']}名）" for r in buys)
            parts.append(f"【{HORIZON_LABELS[h]}候选】通过扣费正收益验证的考虑买入候选共 {len(buys)} 只：{names}。入选依据：{detail_lines}")
        elif top3:
            parts.append(
                f"【{HORIZON_LABELS[h]}候选】当前没有新买入候选（{ev_note}）。"
                f"当晚冻结日报（价格动量）观察前三为：{detail_lines}"
            )
        else:
            parts.append(f"【{HORIZON_LABELS[h]}候选】当前没有新买入候选，本期无可比较样本。")
        _add_ev(
            ev,
            seen,
            f"{day} 盘后日报（{h}日）",
            value=f"考虑买入 {len(buys)} 只 / 观察前三 {len(top3)} 只",
            url=_page_url("report", day, h),
        )
        for r in top3:
            _add_ev(
                ev,
                seen,
                f"{r['name']}（{r['code']}）{h}日依据",
                value=r["reason"],
                url=_page_url("report", day, h, stock=r["code"]),
            )
        if method == "horizon":
            comp = _call_summary(db, h, day, "horizon")["comparison"]
            if comp is not None and comp["rankings"]:
                r_date = day if comp["rankings_date"] is None else comp["rankings_date"]
                r_items = "；".join(
                    f"第{r['rank']}名 {r['name']}（{r['code']}）：{r['reason']}"
                    for r in comp["rankings"][:3]
                )
                parts.append(
                    f"【{HORIZON_LABELS[h]}研究规则候选 · 分期限规则（{r_date}，与冻结日报分开保存）】{r_items}。"
                )
                _add_ev(
                    ev,
                    seen,
                    f"{r_date} 分期限规则候选（{h}日）",
                    value="、".join(r["name"] for r in comp["rankings"][:3]),
                    url=_page_url("backtest", day, h, method="horizon"),
                )
    return " ".join(parts), codes


def _stock_section(
    db: sqlite3.Connection,
    report: Mapping[str, object],
    snapshot: dict | None,
    pools_data: list[dict],
    code: str,
    fallback_name: str,
    day: str,
    horizon: int,
    *,
    want_reason: bool,
    want_risk: bool,
    want_finance: bool,
    want_activity: bool = False,
    want_valuation: bool = False,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
    snap_by_code: Mapping[str, dict] | None = None,
) -> str:
    rows_h = report["rankings"][str(horizon)]
    row = next((r for r in rows_h if r["code"] == code), None)
    m = _stock_metrics(db, code, fallback_name, snapshot, day, horizon, snap_by_code=snap_by_code)
    name = row["name"] if row is not None else (m["name"] if m is not None else fallback_name)
    parts: list[str] = []

    if want_reason:
        if row is None:
            if m is not None and not m["tradable"]:
                parts.append(f"【{name}（{code}）】截至 {day} 处于停牌状态，已按规则从 {HORIZON_LABELS[horizon]} 排名中剔除。")
            elif m is not None and m["is_st"]:
                parts.append(f"【{name}（{code}）】截至 {day} 处于 ST 风险警示状态，按规则不参与 {HORIZON_LABELS[horizon]} 候选排名。")
            else:
                pool_hits = [
                    f"扩展名单「{p['name']}」第{pr['rank']}/{p['stock_count']}名（仅观察）"
                    for p in pools_data
                    for pr in p["rankings"][str(horizon)]
                    if pr["code"] == code
                ]
                if pool_hits:
                    parts.append(f"【{name}（{code}）】不在沪深300主池排名内，位于 {'；'.join(pool_hits)}。")
                else:
                    parts.append(f"【{name}（{code}）】上市历史不足 {horizon} 日锚点或不在当日名单内，本期无该观察期排名。")
        else:
            decision_txt = "考虑买入" if row["decision"] == "consider" else "仅列观察"
            ranks_all = [
                f"{h}日第{r['rank']}/{len(report['rankings'][str(h)])}名"
                for h in HORIZONS
                for r in (next((x for x in report["rankings"][str(h)] if x["code"] == code), None),)
                if r is not None
            ]
            ev_note = str(report["evidence_note"]) if "evidence_note" in report else "样本外证据待积累"
            if row["decision"] == "watch":
                why = (
                    f"排第 {row['rank']} 名（前 3 之外）"
                    if row["rank"] > 3
                    else f"虽排前 3，但同名次与同类市场方向下需至少 20 个独立非重叠周期且扣费均值显著为正才列入考虑买入（{ev_note}）"
                )
            else:
                em = row["evidence"]
                why = (
                    f"已通过 {em['independent_periods']} 期独立样本外与 {em['forward_periods']} 期前瞻验证，"
                    f"历史同类平均扣费收益 {_pct(float(em['mean_net_return']))}"
                )
            parts.append(f"【{name}（{code}）定位】{HORIZON_LABELS[horizon]}为「{decision_txt}」（{'、'.join(ranks_all)}）：{row['reason']}{why}。")
            _add_ev(
                ev,
                seen,
                f"{name} 日报依据（{horizon}日）",
                value=f"第 {row['rank']}/{len(rows_h)} 名 · {decision_txt}",
                url=_page_url("report", day, horizon, stock=code),
            )

    if want_risk or want_activity or want_valuation:
        if m is None:
            parts.append(f"【{name}风险】当前缺少原始日线快照，无法核算阶段回撤与整手门槛。")
        else:
            bits: list[str] = []
            if m["drawdown"] is not None:
                bits.append(f"近{horizon}日最大回撤 {_pct(m['drawdown'], signed=False)}")
            if m["off_high"] is not None and m["off_high"] > 0.0005:
                bits.append(f"距窗口高点回落 {_pct(m['off_high'], signed=False)}")
            if m["worst_day"] is not None and m["worst_day"] < 0:
                bits.append(f"单日最大跌幅 {m['worst_day']:.2f}%")
            if m["daily_vol"] is not None:
                bits.append(f"日波动率 {m['daily_vol']:.2f}%")
            if m["amplitude"] is not None:
                bits.append(f"当日振幅 {m['amplitude']:.2f}%")
            if m["vol_ratio"] is not None:
                bits.append(f"量比（对20日均量）{m['vol_ratio']:.2f}倍")
            if m["turnover"] is not None:
                bits.append(f"当日换手率 {m['turnover']:.2f}%（{m['turnover']:.4f}%）")
            if m["amount"] is not None:
                bits.append(f"当日成交额 {_yuan_unit(m['amount'])}")
            if want_valuation:
                if m["pe_ttm"] is not None:
                    pe_tag = f"PE(TTM) {m['pe_ttm']:.2f}（负PE/亏损）" if m["pe_ttm"] < 0 else f"PE(TTM) {m['pe_ttm']:.2f}"
                    bits.append(pe_tag)
                if m["pb"] is not None:
                    bits.append(f"PB {m['pb']:.2f}")
            lot_tag = "科创板 200 股整手" if m["min_lot"] == 200 else "100 股整手"
            bits.append(f"按收盘 {m['close']:.2f} 元计，{lot_tag}最少需 {m['min_lot_yuan']:,.2f} 元")
            if m["locked_open"]:
                bits.append("存在停牌/ST/冲高封顶特征，次日开盘可能无法成交")
            parts.append(f"【{name}风险与约束】" + "；".join(bits) + "。相对表现回落、停牌或触发风险警示将使观察逻辑失效。")
            _add_ev(
                ev,
                seen,
                f"{name} 盘面与风险核对",
                value=bits[0] if bits else f"{m['min_lot']}股门槛",
                url=_page_url("report", day, horizon, stock=code),
            )

    if want_finance:
        fin, err_note = _load_finance(db, code, day)
        if err_note is not None:
            parts.append(f"【{name}财报核对】截至 {day}，{err_note}。")
        elif fin is None:
            parts.append(f"【{name}财报核对】截至 {day} 暂未查到已公开披露的季频盈利报告。")
        else:
            f_bits = [f"报告期 {fin['period_end']}（披露日 {fin['publication_date']}）"]
            if fin["net_profit_yuan"] is not None:
                f_bits.append(f"净利润 {_yuan_unit(float(fin['net_profit_yuan']))}")
            if fin["roe_avg_ratio"] is not None:
                f_bits.append(f"平均ROE {float(fin['roe_avg_ratio']) * 100:.2f}%")
            if fin["gross_margin_ratio"] is not None:
                f_bits.append(f"毛利率 {float(fin['gross_margin_ratio']) * 100:.2f}%")
            parts.append(f"【{name}已披露财报】" + "，".join(f_bits) + "。")
            _add_ev(
                ev,
                seen,
                f"{name} 财报（{fin['period_end']}）",
                value=f"{fin['publication_date']} 披露",
                url=_page_url("report", day, horizon, stock=code),
            )

    return " ".join(parts)


def _compare_stocks_section(
    db: sqlite3.Connection,
    report: Mapping[str, object],
    snapshot: dict | None,
    codes: list[str],
    catalog: Mapping[str, str],
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
    *,
    want_activity: bool = False,
    want_valuation: bool = False,
    snap_by_code: Mapping[str, dict] | None = None,
) -> str:
    rows_h = report["rankings"][str(horizon)]
    rank_by_code = {x["code"]: x for x in rows_h}
    items: list[str] = []
    dd_rank: list[tuple[float, str]] = []
    turn_rank: list[tuple[float, str]] = []
    amt_rank: list[tuple[float, str]] = []
    for code in codes[:3]:
        name = catalog[code] if code in catalog else code
        r = rank_by_code.get(code)
        m = _stock_metrics(db, code, name, snapshot, day, horizon, snap_by_code=snap_by_code)
        fin_row = db.execute(
            "SELECT result FROM fundamentals WHERE code = ? AND day <= ? ORDER BY day DESC LIMIT 1",
            (code, day),
        ).fetchone()
        roe_txt = ""
        if fin_row is not None:
            fin = app._decode_readonly_blob(fin_row["result"])["report"]
            if fin is not None and str(fin["publication_date"]) <= day and fin["roe_avg_ratio"] is not None:
                roe_txt = f"{fin['period_end']}季报ROE {float(fin['roe_avg_ratio']) * 100:.2f}%"

        pos_txt = (
            f"第{r['rank']}/{len(rows_h)}名（{'考虑买入' if r['decision'] == 'consider' else '观察'}）"
            if r is not None
            else ("停牌剔除" if m and not m["tradable"] else "ST剔除" if m and m["is_st"] else "未进榜")
        )
        dd_txt = f"近{horizon}日最大回撤 {_pct(m['drawdown'], signed=False)}" if m and m["drawdown"] is not None else "缺回撤"
        vol_txt = f"日波动率 {m['daily_vol']:.2f}%" if m and m["daily_vol"] is not None else ""
        turn_txt = f"换手率 {m['turnover']:.2f}%（{m['turnover']:.4f}%）" if m and m["turnover"] is not None else ""
        amt_txt = f"成交额 {_yuan_unit(m['amount'])}" if want_activity and m and m["amount"] is not None else ""
        pe_txt = ""
        pb_txt = ""
        if want_valuation and m is not None:
            if m["pe_ttm"] is not None:
                pe_txt = f"PE(TTM) {m['pe_ttm']:.2f}（负PE/亏损）" if m["pe_ttm"] < 0 else f"PE(TTM) {m['pe_ttm']:.2f}"
            if m["pb"] is not None:
                pb_txt = f"PB {m['pb']:.2f}"
        lot_txt = f"{m['min_lot']}股需 {m['min_lot_yuan']:,.0f}元" if m else ""
        if m and m["drawdown"] is not None:
            dd_rank.append((m["drawdown"], name))
        if m and m["turnover"] is not None:
            turn_rank.append((m["turnover"], name))
        if m and m["amount"] is not None:
            amt_rank.append((m["amount"], name))
        summary_line = "，".join(x for x in (pos_txt, turn_txt, amt_txt, pe_txt, pb_txt, dd_txt, vol_txt, lot_txt, roe_txt) if x)
        items.append(f"{name}（{code}）：{summary_line}")
        _add_ev(ev, seen, f"{name} 对比核查", value=summary_line, url=_page_url("report", day, horizon, stock=code))

    diff_notes: list[str] = []
    if want_activity:
        if len(turn_rank) >= 2:
            turn_rank.sort(key=lambda pair: pair[0], reverse=True)
            diff_notes.append(
                f"换手率对比：{turn_rank[0][1]}换手率更高（{turn_rank[0][0]:.2f}% / {turn_rank[0][0]:.4f}% vs "
                f"{turn_rank[-1][1]} {turn_rank[-1][0]:.2f}% / {turn_rank[-1][0]:.4f}%）。"
            )
        elif not turn_rank:
            diff_notes.append("当前未在个人快照或历史研究库查到当日换手率记录。")
        if len(amt_rank) >= 2:
            amt_rank.sort(key=lambda pair: pair[0], reverse=True)
            diff_notes.append(
                f"成交额对比：{amt_rank[0][1]}成交额更大（{_yuan_unit(amt_rank[0][0])} vs {amt_rank[-1][1]} {_yuan_unit(amt_rank[-1][0])}）。"
            )
    if len(dd_rank) >= 2:
        dd_rank.sort(key=lambda pair: pair[0])
        diff_notes.append(
            f"区别要点：排名靠前仅代表过去涨幅相对占优，而从阶段波动看，"
            f"{dd_rank[0][1]}近{horizon}日最大回撤较小（{_pct(dd_rank[0][0], signed=False)} vs "
            f"{dd_rank[-1][1]} {_pct(dd_rank[-1][0], signed=False)}）。"
        )
    tail = (" " + " ".join(diff_notes)) if diff_notes else ""
    return f"【候选横向对比 · {HORIZON_LABELS[horizon]}】" + "；".join(items) + "。" + tail


def _format_single_backtest(
    summary_data: Mapping[str, object],
    day: str,
    h: int,
    method: str,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
    *,
    start: str | None = None,
) -> str:
    periods = int(summary_data["periods"])
    completed = int(summary_data["completed"])
    comp = summary_data["comparison"] if "comparison" in summary_data and isinstance(summary_data["comparison"], Mapping) else None
    url = _page_url("backtest", day, h, method=method, start=start)
    m_label = METHOD_LABELS[method]

    if comp is not None:
        start_d, end_d = comp["start"], comp["end"]
        span = f"{start_d} 至 {end_d}" if start_d and end_d else f"截至 {day}"
        strat_ret = comp["strategy_return"]
        bench_ret = comp["benchmark_return"]
        excess_ret = comp["excess_return"]
        max_dd = comp["max_drawdown"]
        bench_name = str(comp["benchmark_name"]) if comp["benchmark_name"] else "同期基准"
        reason_txt = str(comp["reason"]) if comp["reason"] else str(summary_data["description"])
        comp_done = int(comp["completed"]) if "completed" in comp and comp["completed"] is not None else completed

        if strat_ret is not None:
            txt = f"策略扣费收益 {_pct(float(strat_ret))}"
            if max_dd is not None:
                txt += f"，最大回撤 {_pct(float(max_dd), signed=False)}"
            if bench_ret is not None:
                txt += f"；对比{bench_name}收益 {_pct(float(bench_ret))}"
                bench_dd = comp["benchmark_drawdown"] if "benchmark_drawdown" in comp else None
                if excess_ret is not None:
                    extra = f"超额 {_pct(float(excess_ret))}，即 {float(excess_ret) * 100:+.2f} 个百分点"
                    if bench_dd is not None:
                        extra += f"，基准最大回撤 {_pct(float(bench_dd), signed=False)}"
                    txt += f"（{extra}）"
                elif bench_dd is not None:
                    txt += f"（基准最大回撤 {_pct(float(bench_dd), signed=False)}）"
            else:
                txt += f"；{bench_name}暂缺完整收益（{reason_txt}）"
            _add_ev(
                ev,
                seen,
                f"{h}日{m_label}回测（{span}）",
                value=f"扣费 {_pct(float(strat_ret))}" + (f" · 回撤 {_pct(float(max_dd), signed=False)}" if max_dd is not None else ""),
                url=url,
            )
            return f"【{HORIZON_LABELS[h]}研究回测 · {m_label}（{span}，完成{comp_done}期）】{txt}。"

        arch_ret = summary_data["net_return"]
        arch_dd = summary_data["max_drawdown"]
        arch_tail = ""
        if arch_ret is not None:
            arch_tail = f"；已归档日报截面试算完成 {completed}/{periods} 期，扣费收益 {_pct(float(arch_ret))}" + (
                f"、最大回撤 {_pct(float(arch_dd), signed=False)}" if arch_dd is not None else ""
            )
        _add_ev(ev, seen, f"{h}日{m_label}回测状态", value=reason_txt, url=url)
        return f"【{HORIZON_LABELS[h]}研究回测 · {m_label}（{span}）】尚无完整同期基准对照收益（原因：{reason_txt}{arch_tail}）。"

    net_ret = summary_data["net_return"]
    max_dd = summary_data["max_drawdown"]
    _add_ev(ev, seen, f"{h}日{m_label}回测", url=url)
    if net_ret is not None:
        dd_s = f"，最大回撤 {_pct(float(max_dd), signed=False)}" if max_dd is not None else ""
        return f"【{HORIZON_LABELS[h]}研究回测 · {m_label}（截至 {day}）】扣费收益 {_pct(float(net_ret))}{dd_s}。"
    return f"【{HORIZON_LABELS[h]}研究回测 · {m_label}】暂无已完成期收益（{summary_data['description']}）。"


def _call_summary(
    db: sqlite3.Connection,
    h: int,
    day: str,
    method: str,
    start: str | None = None,
) -> dict:
    kwargs: dict[str, object] = {"through": day}
    if method != "momentum":
        kwargs["method"] = method
    if start is not None:
        kwargs["start"] = start
    return app.summary(db, h, **kwargs)


def _backtest_and_strategy_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    method: str,
    *,
    start: str | None = None,
    horizons_list: list[int],
    compare_methods: bool,
    compare_windows: list[tuple[str, str, str]] | None = None,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
) -> str:
    parts: list[str] = []
    run_horizons = horizons_list if horizons_list else [horizon]
    if compare_windows:
        for h in run_horizons:
            win_results: list[tuple[str, float | None, float | None, str, str]] = []
            for w_start, w_end, w_label in compare_windows:
                s = _call_summary(db, h, w_end, method, w_start)
                parts.append(f"【{w_label}对照】" + _format_single_backtest(s, w_end, h, method, ev, seen, start=w_start))
                comp = s["comparison"] if "comparison" in s and isinstance(s["comparison"], Mapping) else None
                s_ret = comp["strategy_return"] if comp is not None else s["net_return"]
                b_ret = comp["benchmark_return"] if comp is not None else None
                win_results.append((w_label, None if s_ret is None else float(s_ret), None if b_ret is None else float(b_ret), w_start, w_end))
            if len(win_results) == 2:
                (l1, r1, b1, _s1, _e1), (l2, r2, b2, _s2, _e2) = win_results
                if r1 is not None and r2 is not None:
                    diff_s = (r2 - r1) * 100.0
                    tail = f"；同期基准差 {(b2 - b1) * 100.0:+.2f} 个百分点" if b1 is not None and b2 is not None else ""
                    parts.append(f"【{l1} vs {l2}差值 · {HORIZON_LABELS[h]}】{l2}较{l1}策略扣费收益差 {diff_s:+.2f} 个百分点{tail}。")
                else:
                    parts.append(f"【{l1} vs {l2}差值 · {HORIZON_LABELS[h]}】两段区间中至少有一段尚未满足完整观察期，不能直接做收益差值比较。")
        return " ".join(parts)

    if compare_methods:
        parts.append(
            f"【冻结日报排名 vs 研究策略区别】盘后日报（#report）在归档当晚冻结默认「价格动量」名次与准入结论，用作历史留痕与自动账本依据且事后不改写；"
            f"而历史回测页（#backtest）支持在同一截止日 {day} 下回看「分期限规则」等研究策略的扣费收益与回撤对照，研究回看不自动变成当日买入信号。"
        )
        for h in run_horizons:
            summaries = {}
            for m in METHODS:
                s = _call_summary(db, h, day, m, start)
                summaries[m] = s
                parts.append(_format_single_backtest(s, day, h, m, ev, seen, start=start))
            dd_vals = {}
            for m, s in summaries.items():
                comp = s["comparison"] if "comparison" in s and isinstance(s["comparison"], Mapping) else None
                raw_dd = comp["max_drawdown"] if comp is not None else s["max_drawdown"]
                if raw_dd is not None:
                    dd_vals[m] = abs(float(raw_dd))
            if "momentum" in dd_vals and "horizon" in dd_vals:
                dm, dh = dd_vals["momentum"], dd_vals["horizon"]
                if abs(dm - dh) < 1e-6:
                    parts.append(f"【抗跌对比 · {HORIZON_LABELS[h]}】两者历史最大回撤相同（均为 {_pct(dm, signed=False)}）。")
                else:
                    better = "价格动量" if dm < dh else "分期限规则"
                    diff_pp = abs(dm - dh) * 100.0
                    parts.append(
                        f"【抗跌对比 · {HORIZON_LABELS[h]}】价格动量最大回撤 {_pct(dm, signed=False)} vs "
                        f"分期限规则 {_pct(dh, signed=False)}，{better}更抗跌（最大回撤小 {diff_pp:.2f} 个百分点）。"
                    )
        return " ".join(parts)

    for h in run_horizons:
        parts.append(
            _format_single_backtest(_call_summary(db, h, day, method, start), day, h, method, ev, seen, start=start)
        )
    parts.append("（注：研究回测按历史截面假定每期买排名前三，与当日日报是否给出「考虑买入」候选相互独立。）")
    return " ".join(parts)


def _digest_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
    *,
    cached_digest: dict | None = None,
) -> tuple[str, list[str], dict | None]:
    if cached_digest is not None:
        dig = cached_digest
    else:
        try:
            dig = app.report_digest(db, day, horizon)
        except app.NotFound:
            _add_ev(ev, seen, f"{day} 盘后日报", url=_page_url("report", day, horizon))
            return f"【{day} 买得起与集中度核对】个人归档库在 {day} 没有已冻结的盘后日报，无法按个人账本核算当日可买股数。", [], None
    codes = [item["code"] for item in dig["shortlist"]]
    parts = [
        f"【{day} 个人账户可买核对 · {HORIZON_LABELS[horizon]}】"
        f"{dig['cards']['budget_fit']['summary']} {dig['cards']['budget_fit']['detail']}"
    ]
    if dig["shortlist"]:
        rows_txt = "；".join(
            f"第{it['rank']}名 {it['name']}（{it['code']}·{it['board']}，收盘 {it['close']:.2f} 元，"
            f"最低 {it['min_lot']} 股需 {it['min_amount']:,.2f} 元，最多可买 {it['max_affordable_shares']} 股，状态：{it['budget_label']})"
            for it in dig["shortlist"]
        )
        parts.append(f"【原始前三可买明细】{rows_txt}。")
    if dig["skipped_unaffordable"]:
        skip_s = "、".join(f"{x['name']}（原第{x['raw_rank']}名）" for x in dig["skipped_unaffordable"])
        aff_s = "、".join(
            f"原第{x['raw_rank']}名 {x['name']}（{x['code']}，最多 {x['max_affordable_shares']} 股）"
            for x in dig["affordable_shortlist"]
        )
        parts.append(
            f"【收盘静态可买递补对照】跳过买不起的 {skip_s} 后，按当日收盘静态可买前三为：{aff_s if aff_s else '暂无可买递补'}。"
            f"（{dig['replacement_note']}）"
        )
    conc = dig["concentration"]
    boards = conc["candidate_boards"]
    if boards:
        b_s = "、".join(f"{k} {v}只" for k, v in boards.items())
        ind_counts: dict[str, int] = {}
        unknown_cnt = 0
        for it in dig["shortlist"]:
            if it["industry"] == "未知":
                unknown_cnt += 1
            else:
                ind_counts[it["industry"]] = ind_counts[it["industry"]] + 1 if it["industry"] in ind_counts else 1
        ind_s = (
            "、".join(f"{k} {v}只" for k, v in ind_counts.items())
            if ind_counts
            else f"本地未录入行业分类（{unknown_cnt}只未知）"
        )
        parts.append(f"【板块与行业集中度】原始前三板块分布：{b_s}；行业：{ind_s}。")
    pv = dig["portfolio_preview"]
    raw_c = pv["raw_top3"]
    aff_c = pv["affordable_top3"]
    corr_bits = []
    if raw_c["min_corr"] is not None and raw_c["max_corr"] is not None:
        corr_bits.append(f"原始前三 60日收益两两相关 {raw_c['min_corr']:.3f}–{raw_c['max_corr']:.3f}")
    if aff_c["min_corr"] is not None and aff_c["max_corr"] is not None:
        corr_bits.append(f"收盘可买前三 60日相关 {aff_c['min_corr']:.3f}–{aff_c['max_corr']:.3f}")
    cand = pv["candidate"]
    cand_txt = ""
    if cand is not None:
        cand_txt = (
            f"；只读预演示例：{cand['name']}（{cand['code']}）{cand['preview_shares']}股占用 {cand['outlay']:,.2f} 元"
            f"（预估费 {cand['est_fee']:.2f} 元，剩余现金 {cand['remaining_cash']:,.2f} 元，"
            f"单股独立跌 5% 税费前亏损约 {cand['shock_5pct_loss']:,.2f} 元）"
        )
    if corr_bits or cand_txt:
        parts.append(f"【只读组合预演与相关性】{'，'.join(corr_bits)}{cand_txt}。")
    _add_ev(ev, seen, f"{day} 盘后摘要与可买核对", value=dig["cards"]["budget_fit"]["summary"], url=_page_url("report", day, horizon))
    _add_ev(ev, seen, "查看个人模拟账本上限与现金", value=f"可用现金 {dig['available_cash']:,.2f} 元", url=_page_url("account", day, horizon))
    return " ".join(parts), codes, dig


def _changes_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
) -> tuple[str, list[str], dict | None]:
    url = _page_url("report", day, horizon)
    try:
        dig = app.report_digest(db, day, horizon)
    except app.NotFound:
        _add_ev(ev, seen, f"{day} 盘后日报", url=url)
        return f"【{day} 收盘变化清单】个人归档库在 {day} 没有已冻结的盘后日报，无法比较收盘变化。", [], None
    cc = dig["closing_changes"]
    if cc["status"] != "ok":
        _add_ev(ev, seen, f"{day} 收盘变化核对", value="无法比较", url=url)
        return f"【{day} 收盘变化清单 · {HORIZON_LABELS[horizon]}】{cc['summary']}", [], dig
    codes = [it["code"] for it in cc["items"] if it["code"] is not None]
    lines = "；".join(f"{idx}. {it['title']}：{it['detail']}" for idx, it in enumerate(cc["items"], start=1))
    _add_ev(ev, seen, f"{day} 收盘变化（对照 {cc['prior_date']}）", value=f"{len(cc['items'])} 项重点变化", url=url)
    for it in cc["items"]:
        if it["code"] is not None:
            _add_ev(ev, seen, it["title"], value=it["detail"][:60], url=_page_url("report", day, horizon, stock=it["code"]))
    return f"【{day} 收盘变化清单 · {HORIZON_LABELS[horizon]}（对照 {cc['prior_date']}）】{lines}", codes, dig


def _scorecard_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
    *,
    start: str | None = None,
) -> str:
    url = _page_url("report", day, horizon, start=start)
    try:
        sc = live_research.scorecard(db, day, horizon, start=start)
    except ValueError as exc:
        _add_ev(ev, seen, f"{horizon}日候选成绩单状态", value=str(exc), url=url)
        return f"【{HORIZON_LABELS[horizon]}候选历史成绩单（截至 {day}）】暂不可用：{exc}。"
    scope_txt = f"{start} 至 {sc['as_of']}" if start is not None else f"截至 {sc['as_of']}"
    if sc["matured_periods"] == 0:
        last_m = sc["last_matured_signal_date"]
        last_txt = f"最近一期已到期信号日为 {last_m}" if last_m is not None else "尚无已到期信号"
        _add_ev(ev, seen, f"{horizon}日候选历史成绩单（{scope_txt}）", value="已到期 0 期", url=url)
        return (
            f"【{HORIZON_LABELS[horizon]}候选历史成绩单（{scope_txt}）】该区间内已到期结算信号为 0 期"
            f"（{last_txt}，观察期 {horizon} 个交易日尚未走完，不做零分母统计）。"
        )
    row_txts = []
    for g in sc["groups"]:
        med_s = f"{float(g['median_excess']) * 100:+.2f}pp" if g["median_excess"] is not None else "—"
        q25_s = f"{float(g['q25_excess']) * 100:+.2f}pp" if g["q25_excess"] is not None else "—"
        extra = f"，10万元账户可执行 {g['executable_100k_count']}/{g['matured_count']} 笔" if g["group"] == "1-3" else ""
        row_txts.append(
            f"{g['label']}：已到期 {g['matured_count']}/{g['total_slots']} 席，"
            f"跑赢ETF {g['period_beat_etf_count']}/{g['matured_periods']} 期（个股 {g['stock_beat_etf_count']}/{g['matured_count']} 笔），"
            f"超额中位数 {med_s}，下四分位(Q25) {q25_s}{extra}"
        )
    top3_g = sc["groups"][0]
    _add_ev(
        ev, seen, f"{horizon}日候选历史成绩单（{scope_txt}）",
        value=f"第1-3名 {top3_g['period_beat_etf_count']}/{top3_g['matured_periods']} 期跑赢ETF",
        url=url,
    )
    return (
        f"【{HORIZON_LABELS[horizon]}候选历史成绩单（{scope_txt}，共 {sc['matured_periods']} 期已到期）】"
        + "；".join(row_txts) + f"。（{sc['disclaimer']}）"
    )


def _decisions_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
) -> tuple[str, list[str]]:
    url = _page_url("watch", day, horizon)
    journal = app.decision_journal(db, as_of=day)
    s = journal["summary"]
    codes: list[str] = []
    if s["total"] == 0:
        _add_ev(ev, seen, f"截至 {day} 决策日记与周复盘", value="0 条记录", url=url)
        return f"【决策日记与到期周复盘（截至 {day}）】当前尚未记录任何候选判断；可在个股详情页一键记下观察、跳过或计划模拟理由。", codes
    parts = [
        f"【决策日记与到期周复盘（截至 {day}）】共 {s['total']} 条记录："
        f"到期账面待复盘 {s['pending_count']} 条，观察未到期 {s['upcoming_count']} 条，已复盘归档 {s['reviewed_count']} 条。"
    ]
    if journal["pending_reviews"]:
        lines = []
        for it in journal["pending_reviews"][:3]:
            if it["code"] not in codes:
                codes.append(it["code"])
            ret_s = _pct(float(it["stock_return"])) if it["stock_return"] is not None else "待核"
            etf_s = f"，同期ETF {_pct(float(it['etf_return']))}" if it["etf_return"] is not None else ""
            fill_s = (
                f"，模拟买入 {it['actual_fills']['buy_shares']} 股（费 {it['actual_fills']['fees']:.2f} 元）"
                if it["actual_fills"]["buy_shares"] > 0
                else "，未下单（不影响账本盈亏）"
            )
            lines.append(
                f"{it['report_date']} {it['name']}（{it['code']}·{it['horizon']}日·{it['stance_label']}·理由：{it['reason_tag']}）："
                f"到期日 {it['maturity_date']} 复权收益 {ret_s}{etf_s}{fill_s}"
            )
        parts.append("待复盘明细：" + "；".join(lines) + "。")
    elif journal["upcoming"]:
        lines = []
        for it in journal["upcoming"][:3]:
            if it["code"] not in codes:
                codes.append(it["code"])
            lines.append(
                f"{it['report_date']} {it['name']}（{it['stance_label']}·{it['reason_tag']}，已过 {it['elapsed_sessions']}/{it['horizon']} 日）"
            )
        parts.append("观察中记录：" + "；".join(lines) + "。")
    parts.append(f"（{journal['pnl_isolation_note']}）")
    _add_ev(ev, seen, f"截至 {day} 决策日记与到期周复盘", value=f"待复盘 {s['pending_count']} / 总计 {s['total']}", url=url)
    return " ".join(parts), codes


def _walk_forward_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
    *,
    start: str | None = None,
) -> str:
    url = _page_url("backtest", day, horizon, start=start)
    try:
        wf = live_research.walk_forward(db, day, horizon)
    except ValueError as exc:
        _add_ev(ev, seen, f"{horizon}日滚动样本外状态", value=str(exc), url=url)
        return f"【{HORIZON_LABELS[horizon]}滚动样本外评估（截至 {day}）】暂不可用：{exc}。"
    if start is not None:
        sc = live_research.scorecard(db, day, horizon, start=start)
        if sc["matured_periods"] == 0:
            last_m = sc["last_matured_signal_date"]
            last_txt = f"截至 {wf['effective_end']} 最近一期已到期信号日为 {last_m}" if last_m is not None else "尚无已到期信号"
            _add_ev(ev, seen, f"{horizon}日滚动信号（{start} 至 {day}）", value="已到期 0 期", url=url)
            return (
                f"【{HORIZON_LABELS[horizon]}滚动样本外评估（信号区间 {start} 至 {day}）】"
                f"该区间内已到期结算的滚动样本外信号为 0 期（{last_txt}，{horizon}个交易日观察期尚未走完，不做零分母统计）。"
            )
        g0 = sc["groups"][0]
        med_s = f"{float(g0['median_excess']) * 100:+.2f}pp" if g0["median_excess"] is not None else "—"
        _add_ev(ev, seen, f"{horizon}日滚动信号（{start} 至 {day}）", value=f"已到期 {sc['matured_periods']} 期", url=url)
        return (
            f"【{HORIZON_LABELS[horizon]}滚动样本外评估（信号区间 {start} 至 {day}）】"
            f"区间内共 {sc['matured_periods']} 期已到期结算（{g0['matured_count']}/{g0['total_slots']} 席，"
            f"第1–3名跑赢ETF {g0['period_beat_etf_count']}/{g0['matured_periods']} 期，超额中位数 {med_s}）。"
        )

    folds = wf["folds"]
    diag = wf["diagnostics"]
    arms_by_id = {a["id"]: a for a in wf["arms"]}
    sched_n = diag["scheduled_signals"]
    indep_n = diag["independent_signals"]
    sig_note = (
        f"{len(folds)}个完整折 · 完整折 {indep_n} 个信号 / 全计划 {sched_n} 个信号"
        if sched_n != indep_n
        else f"{len(folds)}折 · {indep_n}个独立信号"
    )
    parts = [
        f"【{HORIZON_LABELS[horizon]}锚定滚动样本外评估（截至 {wf['effective_end']}，{sig_note}）】"
    ]
    arm_lines: list[str] = []
    for arm_id in ("full_6f", "rank_ridge_6f", "affordable_6f", "momentum_raw"):
        if arm_id in arms_by_id:
            a = arms_by_id[arm_id]
            arm_lines.append(
                f"{a['label']}：折均扣费 {_pct(float(a['mean_net_return']))}，"
                f"同期ETF {_pct(float(a['mean_benchmark_return']))}，"
                f"折均超额 {_pct(float(a['mean_excess_return']))}，"
                f"折均成交率 {float(a['mean_fill_rate']) * 100:.1f}% / 合计成交率 {float(a['pooled_fill_rate']) * 100:.1f}%（{a['filled_legs']}/{a['planned_legs']}笔）"
            )
    if arm_lines:
        parts.append("；".join(arm_lines) + "。")
    ic_map = diag["rank_ic_by_arm"]
    ic_cnts = diag["rank_ic_signal_counts"]
    ic_bits = [
        f"{k} {v:+.4f}（n={ic_cnts[k]}）" for k, v in ic_map.items() if v is not None
    ]
    if wf["incomplete_folds"]:
        all_ic = diag["rank_ic_all_scheduled"]
        all_cnts = diag["rank_ic_all_scheduled_counts"]
        if all_ic["full_6f"] is not None:
            ic_bits.append(f"全计划含未完成折 full_6f {all_ic['full_6f']:+.4f}（n={all_cnts['full_6f']}）")
    ew = diag["equal_weight_benchmark"]
    ew_s = f"；{ew['label']}折均 {_pct(float(ew['mean_fold_return']))}" if ew["mean_fold_return"] is not None else ""
    if ic_bits or ew_s:
        parts.append(f"【排序诊断与等权对照】截面 Spearman Rank IC（完整折口径）：{'，'.join(ic_bits) if ic_bits else '样本不足'}{ew_s}。")
    ec = wf["exit_comparison"]
    fx = ec["fixed_exit"]
    st = ec["drawdown_stop_10pct"]
    if fx["status"] != "incomplete" and st["status"] != "incomplete" and fx["net_return"] is not None and st["net_return"] is not None:
        diff_pp = (float(st["excess_return"]) - float(fx["excess_return"])) * 100.0
        parts.append(
            f"【止损对照（完整折条件口径 · {ec['signal_count']} 个信号 · 共同估值日 {ec['common_end']}，同期ETF均为 {_pct(float(fx['benchmark_return']))}）】"
            f"固定到期扣费 {_pct(float(fx['net_return']))}（超额 {_pct(float(fx['excess_return']))}），"
            f"10%收盘回撤止损扣费 {_pct(float(st['net_return']))}（超额 {_pct(float(st['excess_return']))}，"
            f"触发止损 {st['stopped_legs']} 笔，跌停/停牌顺延 {st['deferred_exit_events']} 次），"
            f"止损较固定到期相差 {diff_pp:+.2f} 个百分点（提前卖出后现金按零收益持有至共同估值日）。"
        )
    cont = ec["all_scheduled_continuous"]
    if cont["fixed_exit"]["status"] == "incomplete":
        parts.append(
            f"【全计划连续账户状态（{cont['signal_count']} 个信号）】连续回放未完成（incomplete），"
            f"有效估值截断于 {cont['fixed_exit']['last_markable_date']}（原因：{cont['fixed_exit']['incomplete_reason']}），"
            "故以上完整折条件口径绝不代表全计划连续账户可完整结算。"
        )
    if wf["incomplete_folds"]:
        parts.append(f"（另有 {len(wf['incomplete_folds'])} 折因缺报价或未结清未并入折均值。）")
    full_a = arms_by_id["full_6f"] if "full_6f" in arms_by_id else None
    val_txt = (
        f"{len(folds)}折 · 折均 {float(full_a['mean_fill_rate']) * 100:.1f}% / 合计 {float(full_a['pooled_fill_rate']) * 100:.1f}%"
        if full_a is not None
        else f"{len(folds)}折"
    )
    _add_ev(ev, seen, f"{horizon}日滚动样本外（截至 {wf['effective_end']}）", value=val_txt, url=url)
    return " ".join(parts)


def _watchlist_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
    *,
    active_report: Mapping[str, object] | None = None,
    active_snapshot: dict | None = None,
) -> tuple[str, list[str]]:
    rows = db.execute(
        "SELECT code, name, added_date, horizon FROM watchlist WHERE added_date <= ? ORDER BY added_date DESC, code",
        (day,),
    ).fetchall()
    codes = [str(r["code"]) for r in rows]
    full_report = active_report if (active_report is not None and "mode" in active_report) else None
    try:
        changes = app.personal_changes(
            db, day, _report=full_report, _snap=active_snapshot, _watch_rows=rows
        )
    except app.NotFound:
        changes = {"prior_date": None, "items": [], "description": "未落库无法对比相邻变动。"}
    for it in changes["items"]:
        if it["code"] not in codes:
            codes.append(it["code"])

    url = _page_url("watch", day, horizon)
    if not rows and not changes["items"]:
        _add_ev(ev, seen, f"截至 {day} 我的自选", value="0 只自选 · 无变动", url=url)
        return f"【我的自选与变动】截至 {day} 自选为空，模拟持仓也无进出前三或到期提醒。", codes

    if changes["items"]:
        items_txt = "；".join(f"{it['name']}（{it['code']}，{it['horizon']}日·{it['kind']}：{it['detail']}）" for it in changes["items"])
        txt = f"【我的自选与变动（对照 {changes['prior_date']}）】共 {len(changes['items'])} 条变动：{items_txt}。"
    elif changes["prior_date"] is None:
        txt = f"【我的自选与变动】截至 {day} 共关注 {len(rows)} 只股票（{changes['description']}）。"
    else:
        names = "、".join(f"{r['name']}（{r['added_date']}加入·{r['horizon']}日）" for r in rows[:5])
        txt = f"【我的自选与变动】截至 {day} 在看自选 {len(rows)} 只（{names}），对照 {changes['prior_date']} 暂无新增到期或判断变化。"

    _add_ev(ev, seen, f"截至 {day} 自选记录", value=f"自选 {len(rows)} 只 · 变动 {len(changes['items'])} 条", url=url)
    return txt, codes


def _pools_model_section(
    db: sqlite3.Connection,
    day: str,
    horizon: int,
    pools_data: list[dict],
    question: str,
    ev: list[dict],
    seen: set[tuple[str, str, str]],
) -> tuple[str, list[str]]:
    parts: list[str] = []
    codes: list[str] = []
    if _POOL_ONLY_RE.search(question) or any(p["name"] in question for p in pools_data):
        if not pools_data:
            parts.append(f"【扩展名单】截至 {day} 尚无已归档的个人扩展名单。")
        else:
            chosen = [p for p in pools_data if p["name"] in question]
            for pool in (chosen if chosen else pools_data):
                top = pool["rankings"][str(horizon)][:3]
                for r in top:
                    if r["code"] not in codes:
                        codes.append(r["code"])
                top_s = "、".join(f"{r['name']}（{r['code']}）" for r in top) if top else "无可比较股票"
                parts.append(f"【扩展名单 · {pool['name']}（{pool['stock_count']}只）】{HORIZON_LABELS[horizon]}观察前三：{top_s}（仅供观察）。")
                _add_ev(ev, seen, f"扩展名单「{pool['name']}」", value=f"{pool['stock_count']} 只", url=_page_url("report", day, horizon))

    if _MODEL_ONLY_RE.search(question):
        if db.execute("SELECT 1 FROM archives WHERE day = ?", (day,)).fetchone() is not None:
            chal = live_model.get_challenger(db, day, horizon)
            if chal["status"] != "ready":
                parts.append(f"【对照模型】截至 {day}：{chal['message']}。")
            else:
                top_m = chal["rows"][:3]
                for r in top_m:
                    if r["code"] not in codes:
                        codes.append(r["code"])
                m_s = "、".join(f"{r['name']}（模型第{r['model_rank']}/规则第{r['baseline_rank']}）" for r in top_m)
                parts.append(f"【对照模型（训练截至 {chal['trained_through']}）】前三为 {m_s}（未扣费对照，不生成委托）。")
                _add_ev(ev, seen, f"对照模型（截至 {chal['trained_through']}）", url=_page_url("report", day, horizon))
    return " ".join(parts), codes


def research_answer(
    db: sqlite3.Connection,
    report: dict,
    horizon: int,
    question: str,
    code: str | None = None,
    context: dict | None = None,
) -> dict:
    """盘后离线投研问答入口：统一按 report['date'] 截止日调度只读核查工具并返回证据链接与追问上下文。"""
    if not isinstance(report, Mapping) or "date" not in report or "rankings" not in report:
        raise ValueError("report 缺少 date 或 rankings")
    day = _iso_day(report["date"], "日报日期")
    if type(horizon) is not int or horizon not in HORIZONS:
        raise ValueError("观察期须为 5、20 或 120")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("研究问题不能为空")
    q_text = question.strip()
    if len(q_text) > 500:
        raise ValueError("研究问题最多 500 个字符")

    ui_code = _parse_code(code)
    prior = _parse_context(context)
    date_switched = prior["date"] is not None and prior["date"] != day
    if date_switched:
        # 跨日报日期提问时立即清除旧日期的排名、股票指代与历史查询区间，防止把另一天的候选带入当日。
        prior = {
            "date": day,
            "query_asof": None,
            "query_start": None,
            "focus_code": None,
            "ui_code": ui_code,
            "codes": [],
            "intents": [],
            "horizon": None,
            "method": prior["method"],
            "compare_methods": False,
        }
    ui_switched = ui_code is not None and prior["ui_code"] is not None and ui_code != prior["ui_code"]
    if ui_switched:
        # 切换页面当前股票时清空旧焦点与候选集合，仅保留用户当前选用的研究策略口径。
        prior = {
            "date": day,
            "query_asof": prior["query_asof"],
            "query_start": prior["query_start"],
            "focus_code": None,
            "ui_code": ui_code,
            "codes": [],
            "intents": [],
            "horizon": None,
            "method": prior["method"],
            "compare_methods": False,
        }

    override_h, matched_horizons = _detect_horizon(q_text)
    can_inherit_h = (
        not date_switched
        and not ui_switched
        and prior["horizon"] is not None
        and bool(_FOLLOWUP_CUE_RE.search(q_text))
        and not bool(_TODAY_RESET_RE.search(q_text))
    )
    eff_h = override_h if override_h is not None else (prior["horizon"] if can_inherit_h else horizon)
    target_horizons = matched_horizons if matched_horizons else [eff_h]
    eff_method, compare_methods = _detect_method(q_text, prior["method"])

    eff_start, eff_asof, compare_windows, date_error, explicit_window = resolve_query_window(
        q_text, day, prior, date_switched=date_switched
    )
    if date_error is not None:
        ev_err: list[dict] = []
        _add_ev(ev_err, set(), f"{day} 盘后日报", url=_page_url("report", day, eff_h))
        source_err = f"{report['source']} · {report['strategy_version']} · {day} 的{report['universe']} · {eff_h}个交易日"
        return {
            "answer": f"【日期范围核对】{date_error}",
            "date": day,
            "source": source_err,
            "codes": [],
            "evidence": ev_err,
            "context": {
                "date": day,
                "query_asof": prior["query_asof"],
                "query_start": prior["query_start"],
                "horizon": eff_h,
                "method": eff_method,
                "compare_methods": prior["compare_methods"],
                "ui_code": ui_code,
                "focus_code": prior["focus_code"],
                "codes": prior["codes"],
                "intents": prior["intents"],
            },
        }

    prev_asof = prior["query_asof"] if prior["query_asof"] is not None else day
    if eff_asof != prev_asof:
        prior["focus_code"] = None
        prior["codes"] = []
    eff_ui_code = ui_code if eff_asof == day else None

    if eff_asof == day:
        active_report: Mapping[str, object] | None = report
        active_snapshot, active_by_code = _load_snapshot_indexed(db, day)
    else:
        arch_row = db.execute("SELECT report, snapshot FROM archives WHERE day = ?", (eff_asof,)).fetchone()
        if arch_row is not None:
            active_report = app._decode_readonly_blob(arch_row["report"])
            active_snapshot, active_by_code, _ = app._decode_readonly_snapshot(arch_row["snapshot"])
        else:
            active_report = None
            active_snapshot = None
            active_by_code = None

    pools_data = live_pools._pool_summary_readonly(db, eff_asof)["pools"] if active_report is not None else []
    catalog = _catalog(db, active_report, active_snapshot, pools_data, eff_asof) if active_report is not None else {}
    rows_h = active_report["rankings"][str(eff_h)] if active_report is not None else []

    explicit_codes, unarchived = _extract_stocks(q_text, catalog) if active_report is not None else ([], [])

    non_bench_q = _BENCH_PREFIX_RE.sub("", _BENCH_PHRASE_RE.sub("", q_text))
    has_single_ref = bool(_SINGLE_REF_RE.search(q_text))
    asks_strategy_followup = (
        prior["compare_methods"]
        and not explicit_codes
        and not has_single_ref
        and bool(_STRAT_FOLLOWUP_RE.search(q_text))
    )
    if asks_strategy_followup:
        compare_methods = True

    is_changes_q = bool(_CHANGES_Q_RE.search(q_text))
    is_scorecard_q = bool(_SCORECARD_Q_RE.search(q_text))
    is_decisions_q = bool(_DECISIONS_Q_RE.search(q_text))
    is_digest_q = bool(_DIGEST_Q_RE.search(q_text))
    is_walk_forward_q = bool(_WALK_FORWARD_Q_RE.search(q_text))
    asks_top_two = bool(_TOP_TWO_RE.search(q_text))
    is_horizon_comp = (
        len(matched_horizons) >= 2
        and not explicit_codes
        and not asks_top_two
        and not bool(_HORIZON_PRONOUN_RE.search(q_text))
    )
    is_comp = (
        bool(_COMP_Q_RE.search(non_bench_q))
        and not compare_methods
        and not is_horizon_comp
        and not bool(compare_windows)
        and not is_digest_q
        and not is_changes_q
        and not is_scorecard_q
        and not is_decisions_q
        and not is_walk_forward_q
    )
    has_top_three = bool(_TOP_THREE_RE.search(q_text))
    asks_top_three = has_top_three and is_comp
    want_reason = bool(_WANT_REASON_RE.search(q_text))
    asks_shortlist = (
        not explicit_codes
        and not is_digest_q
        and not is_changes_q
        and not is_scorecard_q
        and not is_decisions_q
        and not is_walk_forward_q
        and not (len(prior["codes"]) == 2 and "这两只" in q_text)
        and (
            bool(_SHORTLIST_DIRECT_RE.search(q_text))
            or (bool(_SHORTLIST_GROUP_RE.search(q_text)) and want_reason and not is_comp)
        )
    )
    is_report_wide = (
        asks_shortlist
        or bool(_REPORT_WIDE_RE.search(q_text))
        or (has_top_three and not is_comp and not is_digest_q and not is_scorecard_q)
    )
    explicit_backtest_hit = bool(_EXPLICIT_BT_RE.search(q_text)) or (
        ("基准" in q_text) and not is_walk_forward_q and not is_scorecard_q
    )
    is_backtest_q = (
        compare_methods
        or bool(compare_windows)
        or (is_horizon_comp and not is_report_wide and not is_walk_forward_q and not is_scorecard_q)
        or (explicit_backtest_hit and not is_scorecard_q)
        or (("最大回撤" in q_text) and not explicit_codes and not has_single_ref and not is_walk_forward_q)
        or (
            explicit_window
            and not explicit_codes
            and not is_report_wide
            and not is_digest_q
            and not is_changes_q
            and not is_scorecard_q
            and not is_decisions_q
            and not is_walk_forward_q
            and bool(_BT_WINDOW_CUE_RE.search(q_text))
        )
    )
    is_watch_q = bool(_WATCH_Q_RE.search(q_text))
    is_pool_model_q = (
        bool(_POOL_MODEL_RE.search(q_text)) and not is_walk_forward_q
    ) or any(p["name"] in q_text for p in pools_data)
    want_risk = bool(_WANT_RISK_RE.search(q_text))
    want_activity = bool(_WANT_ACTIVITY_RE.search(q_text))
    want_valuation = bool(_WANT_VAL_RE.search(q_text)) and not is_walk_forward_q
    want_finance = bool(_WANT_FIN_RE.search(q_text))

    target_codes: list[str] = list(explicit_codes)
    if asks_top_two and len(target_codes) < 2:
        for r in rows_h[:2]:
            if r["code"] not in target_codes:
                target_codes.append(r["code"])
    elif asks_top_three and len(target_codes) < 2:
        for r in rows_h[:3]:
            if r["code"] not in target_codes:
                target_codes.append(r["code"])
    else:
        rank_ref = _RANK_REF_RE.search(q_text)
        if rank_ref is not None:
            idx = _RANK_SLOT_MAP[rank_ref.group(1)]
            if idx < len(rows_h) and rows_h[idx]["code"] not in target_codes:
                target_codes.append(rows_h[idx]["code"])

    asks_pair_metric = bool(
        (want_activity or want_valuation or want_risk)
        and not is_digest_q
        and not is_walk_forward_q
        and _PAIR_METRIC_RE.search(q_text)
    )
    if is_comp and len(target_codes) == 1:
        anchor = prior["focus_code"] if prior["focus_code"] is not None else eff_ui_code
        if anchor is not None and anchor in catalog and anchor not in target_codes:
            target_codes.insert(0, anchor)
    elif not target_codes:
        if (
            not asks_shortlist
            and not compare_methods
            and not is_horizon_comp
            and not is_digest_q
            and not is_walk_forward_q
            and not bool(compare_windows)
            and (is_comp or asks_pair_metric or _GROUP_PRONOUN_RE.search(q_text))
            and len(prior["codes"]) >= 2
        ):
            target_codes = [c for c in prior["codes"] if c in catalog][:3]
        elif (
            not (is_report_wide or (is_backtest_q and not has_single_ref) or is_watch_q or is_digest_q or is_walk_forward_q)
            or has_single_ref
        ):
            if ui_switched and eff_ui_code is not None and eff_ui_code in catalog:
                target_codes = [eff_ui_code]
            elif prior["focus_code"] is not None and prior["focus_code"] in catalog:
                target_codes = [prior["focus_code"]]
            elif eff_ui_code is not None and eff_ui_code in catalog and not (
                is_backtest_q or is_watch_q or is_pool_model_q or is_digest_q or is_walk_forward_q
            ):
                target_codes = [eff_ui_code]
            elif prior["codes"] and (want_reason or want_activity or want_valuation) and not (
                is_backtest_q or is_watch_q or is_pool_model_q or is_digest_q or is_walk_forward_q
            ):
                target_codes = [c for c in prior["codes"] if c in catalog][:1]

    intents: list[str] = []
    if is_changes_q:
        intents.append("changes")
    if is_scorecard_q:
        intents.append("scorecard")
    if is_decisions_q:
        intents.append("decisions")
    if is_digest_q:
        intents.append("digest")
    if is_report_wide:
        intents.append("candidates")
    if len(target_codes) >= 2 and (
        is_comp or asks_top_two or asks_top_three or asks_pair_metric or not (want_reason or want_risk or want_finance or want_activity or want_valuation)
    ):
        intents.append("compare")
    elif target_codes:
        if not (want_reason or want_risk or want_finance or want_activity or want_valuation):
            inherited = [i for i in prior["intents"] if i in {"stock_reason", "stock_risk", "fundamentals"}]
            if inherited and override_h is not None:
                intents.extend(inherited)
            elif not (is_backtest_q or is_watch_q or is_pool_model_q or is_digest_q or is_walk_forward_q or is_changes_q or is_scorecard_q or is_decisions_q):
                intents.extend(["stock_reason", "stock_risk"])
        else:
            if want_reason and not (is_decisions_q or is_changes_q):
                intents.append("stock_reason")
            if want_risk or want_activity or want_valuation:
                intents.append("stock_risk")
            if want_finance:
                intents.append("fundamentals")

    if is_walk_forward_q:
        intents.append("walk_forward")
    if is_backtest_q:
        intents.append("backtest")
    if is_watch_q:
        intents.append("watchlist")
    if is_pool_model_q:
        intents.append("pools_model")

    if not intents and (override_h is not None or explicit_window) and prior["intents"]:
        intents.extend(
            i for i in prior["intents"]
            if i in {"backtest", "walk_forward", "digest", "changes", "scorecard", "decisions", "candidates", "watchlist", "pools_model", "compare"}
        )

    intents_set = set(intents)
    ev: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    sections = _guard_and_limits(db, q_text, active_snapshot, eff_asof, eff_h, ev, seen)
    out_codes = list(target_codes)
    shared_digest: dict | None = None

    if unarchived:
        miss = "、".join(unarchived)
        sections.append(f"【未收录代码】{miss} 不在 {eff_asof} 已归档的沪深300或当日扩展名单内，暂无本地行情记录。")
        _add_ev(ev, seen, f"{eff_asof} 归档名单核查", value=f"未收录 {miss}", url=_page_url("report", eff_asof, eff_h))

    if "changes" in intents_set:
        ch_txt, ch_codes, shared_digest = _changes_section(db, eff_asof, eff_h, ev, seen)
        sections.append(ch_txt)
        for c in ch_codes:
            if c not in out_codes:
                out_codes.append(c)

    if "scorecard" in intents_set:
        for h in target_horizons:
            sections.append(_scorecard_section(db, eff_asof, h, ev, seen, start=eff_start))

    if "decisions" in intents_set:
        dec_txt, dec_codes = _decisions_section(db, eff_asof, eff_h, ev, seen)
        sections.append(dec_txt)
        for c in dec_codes:
            if c not in out_codes:
                out_codes.append(c)

    if "digest" in intents_set:
        d_txt, d_codes, shared_digest = _digest_section(
            db, eff_asof, eff_h, ev, seen, cached_digest=shared_digest
        )
        sections.append(d_txt)
        for c in d_codes:
            if c not in out_codes:
                out_codes.append(c)

    if "candidates" in intents_set:
        if active_report is not None:
            txt, c_codes = _candidates_section(
                db, active_report, active_snapshot, eff_asof, eff_h, method=eff_method, horizons_list=target_horizons, ev=ev, seen=seen
            )
            sections.append(txt)
            for c in c_codes:
                if c not in out_codes:
                    out_codes.append(c)
        else:
            miss_txt = f"【{eff_asof} 冻结日报缺失】个人归档库在 {eff_asof} 没有已冻结的盘后日报，无法核对当日冻结日报排名。"
            comp = _call_summary(db, eff_h, eff_asof, eff_method, eff_start)["comparison"]
            if comp is not None and comp["rankings"]:
                r_date = eff_asof if comp["rankings_date"] is None else comp["rankings_date"]
                r_items = "；".join(
                    f"第{r['rank']}名 {r['name']}（{r['code']}）：{r['reason']}"
                    for r in comp["rankings"][:3]
                )
                miss_txt += f" 历史研究库（{METHOD_LABELS[eff_method]}，截至 {r_date}，非个人冻结日报）候选前三为：{r_items}。"
                for r in comp["rankings"][:3]:
                    if r["code"] not in out_codes:
                        out_codes.append(r["code"])
                _add_ev(
                    ev,
                    seen,
                    f"{r_date} 研究库{METHOD_LABELS[eff_method]}候选（{eff_h}日）",
                    value="、".join(r["name"] for r in comp["rankings"][:3]),
                    url=_page_url("backtest", eff_asof, eff_h, method=eff_method, start=eff_start),
                )
            sections.append(miss_txt)

    if active_report is None and (is_comp or asks_top_two or asks_top_three or want_reason or want_risk or want_finance or want_activity or want_valuation) and not (intents_set & {"candidates", "backtest", "walk_forward", "digest"}):
        sections.append(
            f"【{eff_asof} 冻结日报缺失】个人归档库在 {eff_asof} 没有已冻结的盘后日报与个股快照，无法核对当日个股排名或单票证据。"
        )

    if active_report is not None:
        if "compare" in intents_set and len(target_codes) >= 2:
            sections.append(
                _compare_stocks_section(
                    db, active_report, active_snapshot, target_codes, catalog, eff_asof, eff_h, ev, seen,
                    want_activity=want_activity, want_valuation=want_valuation, snap_by_code=active_by_code,
                )
            )
        elif (intents_set & {"stock_reason", "stock_risk", "fundamentals"}) and target_codes:
            for t_code in target_codes[:2]:
                sections.append(
                    _stock_section(
                        db,
                        active_report,
                        active_snapshot,
                        pools_data,
                        t_code,
                        catalog[t_code] if t_code in catalog else t_code,
                        eff_asof,
                        eff_h,
                        want_reason="stock_reason" in intents_set,
                        want_risk="stock_risk" in intents_set,
                        want_finance="fundamentals" in intents_set,
                        want_activity=want_activity,
                        want_valuation=want_valuation,
                        ev=ev,
                        seen=seen,
                        snap_by_code=active_by_code,
                    )
                )

    if "walk_forward" in intents_set:
        for h in target_horizons:
            sections.append(_walk_forward_section(db, eff_asof, h, ev, seen, start=eff_start))

    if "backtest" in intents_set:
        sections.append(
            _backtest_and_strategy_section(
                db,
                eff_asof,
                eff_h,
                eff_method,
                start=eff_start,
                horizons_list=target_horizons,
                compare_methods=compare_methods,
                compare_windows=compare_windows,
                ev=ev,
                seen=seen,
            )
        )

    if "watchlist" in intents_set:
        w_txt, w_codes = _watchlist_section(
            db, eff_asof, eff_h, ev, seen,
            active_report=active_report, active_snapshot=active_snapshot,
        )
        sections.append(w_txt)
        for c in w_codes:
            if c not in out_codes:
                out_codes.append(c)

    if "pools_model" in intents_set:
        pm_txt, pm_codes = _pools_model_section(db, eff_asof, eff_h, pools_data, q_text, ev, seen)
        if pm_txt:
            sections.append(pm_txt)
        for c in pm_codes:
            if c not in out_codes:
                out_codes.append(c)

    if not sections:
        if active_report is not None and _OVERVIEW_FALLBACK_RE.search(q_text):
            c_txt, c_codes = _candidates_section(
                db, active_report, active_snapshot, eff_asof, eff_h, method=eff_method, horizons_list=[eff_h], ev=ev, seen=seen
            )
            w_txt, _ = _watchlist_section(
                db, eff_asof, eff_h, ev, seen,
                active_report=active_report, active_snapshot=active_snapshot,
            )
            sections.extend([c_txt, w_txt])
            intents.extend(["candidates", "watchlist"])
            for c in c_codes:
                if c not in out_codes:
                    out_codes.append(c)
        elif active_report is None:
            sections.append(
                f"【{eff_asof} 冻结日报缺失】个人归档库在 {eff_asof} 没有已冻结的盘后日报；"
                "如需查看截至该日的历史研究回测表现，请明确询问该日的策略收益或最大回撤。"
            )
            _add_ev(ev, seen, f"{eff_asof} 研究回测", url=_page_url("backtest", eff_asof, eff_h, method=eff_method, start=eff_start))
        else:
            sections.append(
                f"我是观市盘后投研助手，仅核对截至 {eff_asof} 的归档日报、个股波动与已披露财报、研究回测、滚动样本外及自选变动。"
                "可试问：谁买不起、比较本期前两名、某只股票为何仅观察及风险、为什么止损落后、分期限规则回测表现，或我的自选变化。"
            )
            _add_ev(ev, seen, f"{eff_asof} 盘后日报", url=_page_url("report", eff_asof, eff_h))

    focus_next = target_codes[0] if len(target_codes) == 1 else (prior["focus_code"] if not target_codes else target_codes[0])
    if eff_asof != day or eff_start is not None:
        scope_txt = f"{eff_start} 至 {eff_asof}" if eff_start is not None else f"截至 {eff_asof}"
        source_str = f"{report['source']} · {report['strategy_version']} · 研究区间 {scope_txt}（日报视图 {day}）· {eff_h}个交易日"
    else:
        source_str = f"{report['source']} · {report['strategy_version']} · {day} 的{report['universe']} · {eff_h}个交易日"

    return {
        "answer": "\n".join(sections),
        "date": eff_asof,
        "source": source_str,
        "codes": out_codes,
        "evidence": ev,
        "context": {
            "date": day,
            "query_asof": eff_asof,
            "query_start": eff_start,
            "horizon": eff_h,
            "method": eff_method,
            "compare_methods": compare_methods,
            "ui_code": ui_code,
            "focus_code": focus_next,
            "codes": out_codes,
            "intents": intents,
        },
    }


def execute_evidence_query(
    db: sqlite3.Connection,
    report: Mapping[str, object],
    *,
    topic: str,
    horizon: int,
    horizons: list[int] | None = None,
    method: str = "momentum",
    compare_methods: bool = False,
    start: str | None = None,
    as_of: str | None = None,
    code: str | None = None,
    codes: list[str] | None = None,
    compare_windows: list[tuple[str, str, str]] | None = None,
) -> tuple[str, list[dict], list[str]]:
    """离线助手与本机 Ollama 工具共享的只读证据查询入口，确保两边日期口径、数值和证据深链完全一致。"""
    day = _iso_day(report["date"], "日报日期")
    eff_asof = day if as_of is None else _iso_day(as_of, "查询截止日")
    if eff_asof > day:
        raise ValueError(f"当前日报截止日为 {day}，不能查询晚于 {day} 的日期（{eff_asof}）")
    eff_start = None if start is None else _iso_day(start, "查询起始日")
    if eff_start is not None and eff_start > eff_asof:
        raise ValueError(f"查询起点 {eff_start} 晚于截止日 {eff_asof}")
    if type(horizon) is not int or horizon not in HORIZONS:
        raise ValueError("观察期须为 5、20 或 120")
    run_horizons = list(horizons) if horizons else [horizon]
    if any(type(h) is not int or h not in HORIZONS for h in run_horizons):
        raise ValueError("观察期列表含未支持项")
    if method not in METHODS:
        raise ValueError("研究策略须为 momentum 或 horizon")

    ev: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    out_codes: list[str] = []

    if topic == "backtest":
        txt = _backtest_and_strategy_section(
            db, eff_asof, horizon, method,
            start=eff_start, horizons_list=run_horizons, compare_methods=compare_methods,
            compare_windows=compare_windows, ev=ev, seen=seen,
        )
        return txt, ev, out_codes

    if topic == "walk_forward":
        parts = [_walk_forward_section(db, eff_asof, h, ev, seen, start=eff_start) for h in run_horizons]
        return " ".join(parts), ev, out_codes

    if topic == "changes":
        txt, out_codes, _ = _changes_section(db, eff_asof, horizon, ev, seen)
        return txt, ev, out_codes

    if topic == "scorecard":
        parts = [_scorecard_section(db, eff_asof, h, ev, seen, start=eff_start) for h in run_horizons]
        return " ".join(parts), ev, out_codes

    if topic == "decisions":
        txt, out_codes = _decisions_section(db, eff_asof, horizon, ev, seen)
        return txt, ev, out_codes

    if topic == "digest":
        txt, out_codes, _ = _digest_section(db, eff_asof, horizon, ev, seen)
        return txt, ev, out_codes

    if topic == "watch":
        txt, out_codes = _watchlist_section(db, eff_asof, horizon, ev, seen)
        return txt, ev, out_codes

    if eff_asof == day:
        active_report: Mapping[str, object] | None = report
        active_snapshot, active_by_code = _load_snapshot_indexed(db, day)
    else:
        arch_row = db.execute("SELECT report, snapshot FROM archives WHERE day = ?", (eff_asof,)).fetchone()
        if arch_row is not None:
            active_report = app._decode_readonly_blob(arch_row["report"])
            active_snapshot, active_by_code, _ = app._decode_readonly_snapshot(arch_row["snapshot"])
        else:
            active_report = None
            active_snapshot = None
            active_by_code = None

    if topic == "candidates":
        if active_report is not None:
            txt, out_codes = _candidates_section(
                db, active_report, active_snapshot, eff_asof, horizon,
                method=method, horizons_list=run_horizons, ev=ev, seen=seen,
            )
            return txt, ev, out_codes
        miss_txt = f"【{eff_asof} 冻结日报缺失】个人归档库在 {eff_asof} 没有已冻结的盘后日报，无法核对当日冻结日报排名。"
        comp = _call_summary(db, horizon, eff_asof, method, eff_start)["comparison"]
        if comp is not None and comp["rankings"]:
            r_date = eff_asof if comp["rankings_date"] is None else comp["rankings_date"]
            r_items = "；".join(f"第{r['rank']}名 {r['name']}（{r['code']}）：{r['reason']}" for r in comp["rankings"][:3])
            miss_txt += f" 历史研究库（{METHOD_LABELS[method]}，截至 {r_date}，非个人冻结日报）候选前三为：{r_items}。"
            out_codes = [r["code"] for r in comp["rankings"][:3]]
            _add_ev(
                ev, seen, f"{r_date} 研究库{METHOD_LABELS[method]}候选（{horizon}日）",
                value="、".join(r["name"] for r in comp["rankings"][:3]),
                url=_page_url("backtest", eff_asof, horizon, method=method, start=eff_start),
            )
        return miss_txt, ev, out_codes

    if active_report is None:
        _add_ev(ev, seen, f"{eff_asof} 研究回测", url=_page_url("backtest", eff_asof, horizon, method=method, start=eff_start))
        return f"【{eff_asof} 冻结日报缺失】个人归档库在 {eff_asof} 没有已冻结的盘后日报与个股快照，无法核对当日个股证据。", ev, []

    pools_data = live_pools._pool_summary_readonly(db, eff_asof)["pools"]
    catalog = _catalog(db, active_report, active_snapshot, pools_data, eff_asof)

    if topic == "compare":
        target_list = [c for c in (codes if codes else []) if c in catalog]
        if len(target_list) < 2:
            rows_h = active_report["rankings"][str(horizon)]
            for r in rows_h[:2]:
                if r["code"] not in target_list:
                    target_list.append(r["code"])
        if len(target_list) < 2:
            raise ValueError("横向对比至少需要 2 只已归档股票")
        txt = _compare_stocks_section(
            db, active_report, active_snapshot, target_list, catalog, eff_asof, horizon, ev, seen,
            want_activity=True, want_valuation=True, snap_by_code=active_by_code,
        )
        return txt, ev, target_list

    if topic in {"stock", "risk", "valuation", "finance"}:
        targets = list(codes) if codes else ([code] if code is not None else [])
        if not targets:
            raise ValueError("个股研究需要股票代码，请先选股或点名")
        parts: list[str] = []
        for t_code in targets[:2]:
            clean_code = _parse_code(t_code)
            if clean_code is None:
                raise ValueError(f"股票代码格式无效：{t_code}")
            if clean_code not in catalog:
                parts.append(f"【未收录代码】{clean_code} 不在 {eff_asof} 已归档名单内，暂无本地行情记录。")
                continue
            out_codes.append(clean_code)
            parts.append(
                _stock_section(
                    db, active_report, active_snapshot, pools_data,
                    clean_code, catalog[clean_code], eff_asof, horizon,
                    want_reason=(topic == "stock"),
                    want_risk=(topic == "risk"),
                    want_finance=(topic == "finance"),
                    want_activity=(topic in {"risk", "valuation"}),
                    want_valuation=(topic == "valuation"),
                    ev=ev, seen=seen,
                    snap_by_code=active_by_code,
                )
            )
        return " ".join(parts), ev, out_codes

    raise ValueError(f"未支持的研究工具主题：{topic}")
