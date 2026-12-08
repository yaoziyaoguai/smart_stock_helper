"""模型驱动的只读研究工具调用（支持 Gemini、OpenAI 兼容接口与本机 Ollama，数值均由共享查询契约生成）。"""
from contextlib import nullcontext
from datetime import date as _date
import json
from http.client import HTTPConnection, HTTPException
import time

import auth_service
import live_agent
import llm_provider


class LocalModelError(llm_provider.ProviderError):
    pass


VALID_TOPICS = frozenset({
    "candidates", "digest", "changes", "scorecard", "decisions", "stock", "risk", "valuation",
    "finance", "compare", "backtest", "walk_forward", "watch",
})
ALLOWED_TOOL_KEYS = frozenset({
    "topic", "start", "as_of", "horizon", "horizons", "method", "methods", "code", "codes",
})


def _post(endpoint, payload):
    connection = HTTPConnection("127.0.0.1", 11434, timeout=90)
    try:
        connection.request("POST", endpoint, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read()
        if response.status != 200:
            raise LocalModelError(f"本机 Ollama 返回 HTTP {response.status}，请核对已安装的模型")
        return json.loads(data)
    except (OSError, HTTPException, json.JSONDecodeError) as exc:
        raise LocalModelError("本机模型服务暂不可用，请检查 Ollama 及所选模型") from exc
    finally:
        connection.close()


def configure_model(name):
    details = _post("/api/show", {"model": name})
    if not isinstance(details, dict):
        raise LocalModelError("本机 Ollama /api/show 返回格式无效")
    has_remote_host = "remote_host" in details and bool(details["remote_host"])
    has_remote_model = "remote_model" in details and bool(details["remote_model"])
    if has_remote_host or has_remote_model or name.endswith("-cloud") or name.endswith(":cloud"):
        raise LocalModelError("个人模式需选择已下载到本机的模型")
    capabilities = details["capabilities"] if "capabilities" in details else None
    if not isinstance(capabilities, list) or "tools" not in capabilities:
        raise LocalModelError("所选模型没有声明支持工具调用")
    return name


TOOL = {
    "type": "function",
    "function": {
        "name": "read_evidence",
        "description": "读取截至所选归档日（或用户指定的历史截止日/区间）可核对的真实证据，支持多轮补充核查。",
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "enum": [
                        "candidates", "digest", "changes", "scorecard", "decisions", "stock", "risk", "valuation",
                        "finance", "compare", "backtest", "walk_forward", "watch",
                    ],
                    "description": (
                        "必填，单个查询主题："
                        "candidates=当日候选前三与池内广度；"
                        "digest=个人账户10万元预算/谁买不起/能买多少/可买递补/组合相关性预演；"
                        "changes=较上一交易日收盘变化清单；"
                        "scorecard=排名前三/4-10/11-30名历史分组表现成绩单；"
                        "decisions=个人决策日记与到期周复盘；"
                        "stock=单只股票综合档案；risk=单只股票波动与回撤风险；"
                        "valuation=单只股票估值(PE/PB)与换手；finance=单只股票已披露季报；"
                        "compare=多只股票横向对比；"
                        "backtest=策略历史回测扣费收益/回撤/多月或指定区间对比（价格动量momentum vs 分期限规则horizon）；"
                        "walk_forward=锚定逐折滚动样本外评估/6因子/Rank-Ridge/止损对比/Rank IC；"
                        "watch=我的自选股与变动。"
                    ),
                },
                "start": {"type": "string", "description": "可选查询起始日 YYYY-MM-DD；不需要时省略"},
                "as_of": {"type": "string", "description": "可选查询截止日 YYYY-MM-DD，不得晚于当前日报日期；不需要时省略"},
                "horizon": {"type": "integer", "enum": [5, 20, 120], "description": "观察期：5=一周，20=一个月，120=半年"},
                "horizons": {"type": "array", "items": {"type": "integer", "enum": [5, 20, 120]}, "description": "需同时查多个观察期时使用"},
                "method": {
                    "type": "string",
                    "enum": ["momentum", "horizon"],
                    "description": "研究策略：momentum=价格动量，horizon=分期限规则",
                },
                "methods": {"type": "array", "items": {"type": "string", "enum": ["momentum", "horizon"]}, "description": "同时对比两种研究策略时使用"},
                "code": {"type": "string", "description": "个股问题的沪深代码，如 sh.688183；非个股问题省略"},
                "codes": {"type": "array", "items": {"type": "string"}, "description": "多只股票对比或查询时的代码列表；不需要时省略"},
            },
            "required": ["topic"],
            "additionalProperties": False,
        },
    },
}


def _check_iso(value, label):
    if not isinstance(value, str):
        raise LocalModelError(f"模型传入的 {label} 须为 YYYY-MM-DD 字符串")
    try:
        parsed = _date.fromisoformat(value)
    except ValueError as exc:
        raise LocalModelError(f"模型传入的 {label} 日期格式无效：{value}") from exc
    if parsed.isoformat() != value:
        raise LocalModelError(f"模型传入的 {label} 日期格式无效：{value}")
    return value


def _read(
    db,
    report,
    term,
    selected,
    arguments,
    *,
    default_start=None,
    default_asof=None,
    explicit_window=False,
    compare_windows=None,
):
    if not set(arguments).issubset(ALLOWED_TOOL_KEYS):
        raise LocalModelError("模型请求了未支持的工具参数")
    topic = arguments["topic"] if "topic" in arguments else None
    if not isinstance(topic, str) or topic not in VALID_TOPICS:
        raise LocalModelError("模型请求了未支持的工具")

    horizon = arguments["horizon"] if ("horizon" in arguments and arguments["horizon"] is not None) else term
    if type(horizon) is not int or horizon not in (5, 20, 120):
        raise LocalModelError("模型请求了未支持的观察期")

    horizons = None
    if "horizons" in arguments and arguments["horizons"] is not None:
        raw_hs = arguments["horizons"]
        if not isinstance(raw_hs, list):
            raise LocalModelError("模型请求的观察期列表无效")
        if raw_hs:
            if any(type(h) is not int or h not in (5, 20, 120) for h in raw_hs):
                raise LocalModelError("模型请求的观察期列表无效")
            horizons = list(dict.fromkeys(raw_hs))
            horizon = horizons[0]

    method = arguments["method"] if ("method" in arguments and arguments["method"] is not None) else "momentum"
    if not isinstance(method, str) or method not in ("momentum", "horizon"):
        raise LocalModelError("模型请求了未支持的研究策略")

    compare_methods = False
    if "methods" in arguments and arguments["methods"] is not None:
        raw_ms = arguments["methods"]
        if not isinstance(raw_ms, list):
            raise LocalModelError("模型请求的研究策略列表无效")
        if raw_ms:
            if any(not isinstance(m, str) or m not in ("momentum", "horizon") for m in raw_ms):
                raise LocalModelError("模型请求的研究策略列表无效")
            uniq_ms = list(dict.fromkeys(raw_ms))
            if len(uniq_ms) >= 2:
                compare_methods = True
                method = "horizon"
            else:
                method = uniq_ms[0]

    code_arg = None
    if "code" in arguments and arguments["code"] is not None:
        if not isinstance(arguments["code"], str):
            raise LocalModelError("模型传入的股票代码格式无效")
        if arguments["code"].strip():
            code_arg = arguments["code"].strip()

    codes_arg = None
    if "codes" in arguments and arguments["codes"] is not None:
        raw_cs = arguments["codes"]
        if not isinstance(raw_cs, list) or any(not isinstance(c, str) for c in raw_cs):
            raise LocalModelError("模型传入的股票代码列表格式无效")
        if raw_cs:
            codes_arg = raw_cs

    day = report["date"]
    arg_asof = _check_iso(arguments["as_of"], "as_of") if ("as_of" in arguments and arguments["as_of"] is not None) else None
    arg_start = _check_iso(arguments["start"], "start") if ("start" in arguments and arguments["start"] is not None) else None
    if arg_asof is not None and arg_asof > day:
        raise LocalModelError(f"模型请求了晚于当前日报 {day} 的未来日期（{arg_asof}）")

    target_asof = default_asof if default_asof is not None else day
    target_start = default_start
    # 用户在问题中显式指定了历史日期或自然月窗口时，无条件锁定到用户区间，禁止模型传入任意其他日期覆盖。
    if explicit_window:
        eff_asof = target_asof
        eff_start = target_start
    else:
        eff_asof = arg_asof if arg_asof is not None else target_asof
        eff_start = arg_start if arg_start is not None else (target_start if arg_asof is None else None)
    if eff_asof > day:
        raise LocalModelError(f"查询截止日 {eff_asof} 晚于当前日报 {day}")
    if eff_start is not None and eff_start > eff_asof:
        raise LocalModelError(f"查询起点 {eff_start} 晚于截止日 {eff_asof}")

    target_code = code_arg if code_arg is not None else selected
    if topic in {"stock", "risk", "valuation", "finance"} and not codes_arg:
        if target_code is None or not isinstance(target_code, str):
            raise LocalModelError("个股研究需要股票代码，请先选股或点名")

    try:
        answer, links, stocks = live_agent.execute_evidence_query(
            db,
            report,
            topic=topic,
            horizon=horizon,
            horizons=horizons,
            method=method,
            compare_methods=compare_methods,
            start=eff_start,
            as_of=eff_asof,
            code=target_code if topic in {"stock", "risk", "valuation", "finance"} else None,
            codes=codes_arg,
            compare_windows=compare_windows if topic == "backtest" else None,
        )
    except ValueError as exc:
        raise LocalModelError(str(exc)) from exc

    meta = dict(
        as_of=eff_asof,
        start=eff_start,
        horizon=horizon,
        method=method,
        compare_methods=compare_methods,
        topic=topic,
    )
    return answer, links, stocks, meta


SYSTEM_PROMPT = (
    "你是观市研究员。只调用 read_evidence 取个人工作台证据，绝不编造数字。"
    "规则：1) 每次调用必须提供单个合法 topic（不可省略，不可用逗号拼接多个 topic）；"
    "问题包含多个子需求（如既问候选又问预算、既问风险又问估值）时，分多次调用 read_evidence。"
    "2) 仅传需要的参数，不要传 null 或空数组。"
    "3) 历史收益/扣费收益/回测/双月对比用 topic=backtest；逐折滚动样本外/6因子/止损/Rank IC 用 topic=walk_forward；"
    "排名前三过去表现/胜率用 topic=scorecard；10万元能买多少/买不起/预算用 topic=digest；决策日记/到期复盘用 topic=decisions。"
    "4) 追问简短策略名（如「分期限规则呢」）时继承 previous_topics 与 query_asof；若问题指定历史日期/区间，按 query_asof 与 query_start 原样填入。"
    "5) 取齐工具结果后，只回复「完成」两个字结束，不要复述或总结数据（前端直接展示原始证据）。"
)


def provider_answer(db, provider_cfg, report, horizon, question, code, context, *, adapter=None, user=None):
    """使用任意已注册的 Provider（Gemini / OpenAI 兼容 / Ollama）执行多轮只读研究工具调用。"""
    day = report["date"]
    source_prefix = provider_cfg.source_prefix()
    prior = live_agent._parse_context(context)
    date_switched = prior["date"] is not None and prior["date"] != day
    default_start, default_asof, compare_windows, date_error, explicit_window = live_agent.resolve_query_window(
        question, day, prior, date_switched=date_switched
    )
    if date_error is not None:
        return dict(
            date=day,
            source=f"{source_prefix} · {day}",
            codes=[],
            answer=f"【日期范围核对】{date_error}",
            evidence=[{"label": f"{day} 盘后日报", "url": live_agent._page_url("report", day, horizon)}],
            context=dict(
                date=day,
                query_asof=prior["query_asof"],
                query_start=prior["query_start"],
                horizon=horizon,
                method=prior["method"],
                compare_methods=prior["compare_methods"],
                ui_code=code,
                focus_code=prior["focus_code"],
                codes=prior["codes"],
                intents=prior["intents"],
            ),
        )

    prior_codes = prior["codes"][:3] if (not date_switched and prior["horizon"] == horizon) else []
    prior_topics = list(prior["intents"]) if not date_switched else []
    user_payload = dict(
        date=day,
        query_asof=default_asof,
        query_start=default_start,
        horizon=horizon,
        selected_stock=code,
        previous_stocks=prior_codes,
        previous_topics=prior_topics,
        previous_method=prior["method"],
        question=question,
    )
    if compare_windows:
        user_payload["compare_windows"] = [w[2] for w in compare_windows]

    active_adapter = adapter if adapter is not None else llm_provider.build_adapter(provider_cfg)
    metered = llm_provider.is_metered_provider(active_adapter.config.type)
    session_max_out = (
        (8192 if active_adapter.config.effective_thinking_level() is not None else 4096)
        if active_adapter.config.type == "gemini"
        else 4096
    )
    reserve_usd = llm_provider.estimate_max_call_cost_usd(
        active_adapter.config,
        input_chars=len(SYSTEM_PROMPT) + len(json.dumps(user_payload, ensure_ascii=False)),
        max_output_tokens=session_max_out,
        max_turns=3,
    )
    guard = (
        auth_service.ai_quota_guard(db, int(user["id"]), metered=metered, reserve_usd=reserve_usd)
        if user is not None
        else nullcontext()
    )

    evidence, answers, codes, seen = [], [], [], set()
    used_asof = default_asof
    used_start = default_start
    used_horizon = horizon
    used_method = prior["method"]
    used_cmp = False
    used_topics = []

    deadline = time.monotonic() + 105.0
    with guard as quota_lease:
        session = active_adapter.start_session(SYSTEM_PROMPT, json.dumps(user_payload, ensure_ascii=False), [TOOL])
        try:
            for turn_idx in range(3):
                if turn_idx > 0 and time.monotonic() >= deadline:
                    break
                try:
                    calls = session.step()
                except llm_provider.ProviderError as exc:
                    raise LocalModelError(exc.public_message) from exc
                if not calls:
                    break
                count = len(seen)
                turn_results = []
                for call in calls[:6]:
                    if call.name != "read_evidence" or not isinstance(call.arguments, dict):
                        raise LocalModelError("模型未返回有效的研究工具调用")
                    key = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
                    if key in seen or len(seen) == 6:
                        continue
                    seen.add(key)
                    answer, links, stocks, meta = _read(
                        db,
                        report,
                        horizon,
                        code,
                        call.arguments,
                        default_start=default_start,
                        default_asof=default_asof,
                        explicit_window=explicit_window,
                        compare_windows=compare_windows,
                    )
                    used_asof = meta["as_of"]
                    used_start = meta["start"]
                    used_horizon = meta["horizon"]
                    used_method = meta["method"]
                    used_cmp = used_cmp or meta["compare_methods"]
                    if meta["topic"] not in used_topics:
                        used_topics.append(meta["topic"])
                    answers.append(answer)
                    evidence.extend(links)
                    codes.extend(stocks)
                    turn_results.append((call, dict(answer=answer, codes=stocks, as_of=used_asof)))
                if turn_results:
                    session.add_tool_results(turn_results)
                if len(seen) == count or len(seen) >= 6:
                    break
        finally:
            if user is not None and metered and session.total_usage.total_tokens > 0:
                usage = session.total_usage
                cost_usd = llm_provider.estimate_cost_usd(active_adapter.config.type, active_adapter.config.model, usage)
                if quota_lease is not None:
                    quota_lease.record_usage(
                        provider_type=active_adapter.config.type,
                        model=active_adapter.config.model,
                        endpoint="ask",
                        prompt_tokens=usage.prompt_tokens,
                        output_tokens=usage.output_tokens,
                        thought_tokens=usage.thought_tokens,
                        cached_tokens=usage.cached_tokens,
                        cost_usd=cost_usd,
                    )
                else:
                    auth_service.record_user_ai_usage(
                        db,
                        int(user["id"]),
                        provider_type=active_adapter.config.type,
                        model=active_adapter.config.model,
                        endpoint="ask",
                        prompt_tokens=usage.prompt_tokens,
                        output_tokens=usage.output_tokens,
                        thought_tokens=usage.thought_tokens,
                        cached_tokens=usage.cached_tokens,
                        cost_usd=cost_usd,
                    )

    uniq_codes = list(dict.fromkeys(codes))
    if used_asof != day or used_start is not None:
        scope_txt = f"{used_start} 至 {used_asof}" if used_start is not None else f"截至 {used_asof}"
        source_txt = f"{source_prefix} · {scope_txt}（日报视图 {day}）"
    else:
        source_txt = f"{source_prefix} · {day}"
    return dict(
        date=used_asof,
        source=source_txt,
        codes=uniq_codes,
        answer="\n\n".join(answers) if answers else "模型没有找到可核对的归档工具结果。",
        evidence=evidence,
        context=dict(
            date=day,
            query_asof=used_asof,
            query_start=used_start,
            horizon=used_horizon,
            method=used_method,
            compare_methods=used_cmp,
            ui_code=code,
            focus_code=uniq_codes[0] if uniq_codes else prior["focus_code"],
            codes=uniq_codes[:3],
            intents=used_topics,
        ),
    )


def model_answer(db, model, report, horizon, question, code, context, *, chat=_post, user=None):
    cfg = llm_provider.ProviderConfig(
        id="cli-ollama",
        label="本机 Ollama",
        type="ollama",
        model=model,
        base_url="http://127.0.0.1:11434",
    )

    def _compat_post(_url, payload, _headers, timeout=90):
        return chat("/api/chat", payload)

    adapter = llm_provider.OllamaAdapter(cfg, http_post=_compat_post)
    return provider_answer(db, cfg, report, horizon, question, code, context, adapter=adapter, user=user)
