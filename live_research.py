"""将私有历史研究库接到同一日期的回测页面和研究问答。"""
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from statistics import fmean
from threading import Lock
import hashlib
import json

import db_backend
import research_history
import research_strategy


METHODS = {"momentum": "momentum", "horizon": "candidate"}
LABELS = {"momentum": "价格动量", "horizon": "分期限规则"}
BENCHMARK_LABEL = "约75%买入持有沪深300ETF（510300），其余留现金"
_locks_guard = Lock()
_key_locks = {}


def _lock_for(key):
    with _locks_guard:
        lock = _key_locks.get(key)
        if lock is None:
            lock = Lock()
            _key_locks[key] = lock
        return lock


def research_path(account_db):
    if db_backend.is_postgres_conn(account_db):
        return account_db.dsn
    filename = account_db.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()[0]
    return Path(filename).with_name("research.sqlite3") if filename else None


def has_research_store(target) -> bool:
    if target is None:
        return False
    if db_backend.is_postgres_target(target):
        with closing(research_history.open_research(target)) as db:
            return db_backend.has_table(db, "span")
    return Path(target).is_file()


def status(path):
    if not has_research_store(path):
        return {"status": "missing", "start": None, "end": None, "revision": None}
    with closing(research_history.open_research(path)) as db:
        return research_history.coverage(db)


def comparison(path, info, through, horizon, method, start=None):
    if method not in METHODS:
        raise ValueError("研究方法应为 momentum 或 horizon")
    if start is not None and through is not None and start > through:
        raise ValueError("研究起点不能晚于截止日期")
    state = info["status"]
    if state == "ready" and through is not None:
        # 按研究版本与查询键独立加锁，已缓存的普通回测不会被另一个日期或期限的冷滚动计算阻塞。
        lock_key = ("replay", str(path), info["revision"], research_strategy.RULE_VERSION, through, horizon, start)
        with _lock_for(lock_key):
            return _published(path, info["revision"], through, horizon, method, start)
    if state == "missing":
        reason = "尚未建立历史研究库。可用 research-history 采集当时成分及同期 ETF 行情。"
    elif state in {"collecting", "paused", "interrupted", "incomplete", "empty"}:
        reason = "历史研究数据仍未采集完整，暂时无法给出同期对照。"
    else:
        reason = "当前没有可供比较的研究日期。"
    return dict(status="unavailable", start=None, end=None, strategy_return=None, benchmark_return=None,
                excess_return=None, max_drawdown=None, completed=0, benchmark_name=BENCHMARK_LABEL,
                method=method, method_label=LABELS[method], reason=reason, curve=[], periods=[], rankings=[],
                source="BaoStock 历史周名单、日线及 ETF 行情", assumptions=[], data_notes=[], rule=None, revision=None)


@lru_cache(maxsize=18)
def _replay_pair(path, revision, rule_version, through, horizon, start):
    with closing(research_history.open_research(path)) as db:
        db.execute("BEGIN")
        # 追加行情可能刚发布；页面标注与这一事务实际读取的版本一致。
        observed = db.execute("SELECT revision FROM build_state WHERE id=1").fetchone()[0]
        result = research_strategy.evaluate(db, as_of=through, horizon=horizon,
                                            start=start, strategy="candidate")
    return observed, result


def _published(path, revision, through, horizon, method, start):
    observed, result = _replay_pair(path, revision, research_strategy.RULE_VERSION, through, horizon, start)
    strategy_key = METHODS[method]
    metric = result["metrics"]
    selected, benchmark = metric[strategy_key], metric["benchmark"]
    initial = result["initial_equity"]
    equity_key = strategy_key + "_equity"
    curve = [dict(date=p["date"], strategy=p[equity_key]/initial-1,
                  benchmark=p["benchmark_equity"]/initial-1) for p in result["curve"]]
    strategy_bundle = result["by_strategy"][strategy_key]
    periods = [dict(signal_date=p["signal_date"], entry_date=p["entry_date"], end_date=p["exit_date"],
                    status=p["status"], net_return=p["net_return"], picks=p["legs"])
               for p in strategy_bundle["periods"]]
    excess = (
        (result["curve"][-1][equity_key] - result["curve"][-1]["benchmark_equity"]) / initial
        if selected is not None and benchmark is not None and result["curve"]
        else None
    )
    return dict(status=result["status"], source=result["source"], start=result["start"], end=result["end"],
                method=method, method_label=LABELS[method], rule=result["rules"][strategy_key],
                assumptions=[result["assumptions"]], data_notes=result["data_notes"], revision=observed,
                rule_version=result["rule_version"],
                completed=selected["completed"] if selected is not None else 0,
                strategy_return=selected["marked_net_return"] if selected is not None else None,
                benchmark_return=benchmark["marked_net_return"] if benchmark is not None else None,
                max_drawdown=selected["max_drawdown"] if selected is not None else None,
                benchmark_drawdown=benchmark["max_drawdown"] if benchmark is not None else None,
                realized_return=selected["realized_net_return"] if selected is not None else None,
                excess_return=excess, reason=" ".join(result["issues"]),
                benchmark_name=BENCHMARK_LABEL, benchmark_trade=result["benchmark_trade"], curve=curve,
                periods=periods, rankings=strategy_bundle["rankings"], rankings_date=result["rankings_date"],
                membership_date=result["membership_date"], rank_coverage=result["rank_coverage"])


def model_bundle(account, day, horizon):
    import research_model
    path = research_path(account)
    if not has_research_store(path):
        raise ValueError("请先使用 research-history 建立历史研究库")
    with closing(research_history.open_research(path)) as market:
        market.execute("BEGIN")
        return research_model.export_bundle(market, as_of=day, horizon=horizon)


@lru_cache(maxsize=12)
def _walk_forward_cached(path, revision, rule_version, day, horizon):
    import research_model
    with closing(research_history.open_research(path)) as market:
        market.execute("BEGIN")
        observed = market.execute("SELECT revision FROM build_state WHERE id=1").fetchone()[0]
        result = research_model.walk_forward_summary(market, as_of=day, horizon=horizon)
    return dict(result, revision=observed)


def walk_forward(account, day, horizon):
    path = research_path(account)
    info = status(path)
    if info["status"] != "ready":
        raise ValueError("历史研究库尚未采集完成，暂无法执行滚动样本外评估")
    lock_key = ("walk_forward", str(path), info["revision"], research_strategy.RULE_VERSION, day, horizon)
    with _lock_for(lock_key):
        return _walk_forward_cached(path, info["revision"], research_strategy.RULE_VERSION, day, horizon)


def scorecard(account, day, horizon, start=None):
    """按信号日原始动量排名分组返回历史成绩单，可选按起始信号日过滤且绝不修改缓存副本。"""
    import research_model
    wf = walk_forward(account, day, horizon)
    sc = wf["rank_scorecard"]
    if start is None:
        return dict(sc, revision=wf["revision"], rule_version=wf["rule_version"])
    if start > day:
        raise ValueError("起始信号日不能晚于截止日期")
    filtered_periods = [p for p in sc["periods"] if p["signal_date"] >= start]
    matured_periods = [p for p in filtered_periods if p["matured_count"] > 0]
    excess_vals = [
        float(pk["excess_return"])
        for p in filtered_periods
        for pk in p["picks"]
        if pk["matured"] and pk["excess_return"] is not None
    ]
    period_means = [float(p["mean_excess"]) for p in matured_periods if p["mean_excess"] is not None]
    q25 = research_model._q25(period_means)
    top3_filtered = dict(
        group="1-3",
        label="第 1–3 名",
        rank_min=1,
        rank_max=3,
        scheduled_periods=len(filtered_periods),
        matured_periods=len(matured_periods),
        unmatured_periods=len(filtered_periods) - len(matured_periods),
        total_slots=sum(p["total_slots"] for p in filtered_periods),
        matured_count=len(excess_vals),
        period_beat_etf_count=sum(1 for p in matured_periods if p["beat_etf"]),
        stock_beat_etf_count=sum(1 for v in excess_vals if v > 0.0),
        executable_100k_count=sum(p["executable_100k_count"] for p in filtered_periods),
        median_excess=round(research_model._fast_median(period_means), 6) if period_means else None,
        q25_excess=round(q25, 6) if q25 is not None else None,
        mean_excess=round(fmean(period_means), 6) if period_means else None,
    )
    return dict(
        as_of=sc["as_of"],
        horizon=sc["horizon"],
        start=start,
        revision=wf["revision"],
        rule_version=wf["rule_version"],
        scheduled_periods=len(filtered_periods),
        matured_periods=len(matured_periods),
        last_matured_signal_date=sc["last_matured_signal_date"],
        groups=[top3_filtered],
        periods=filtered_periods,
        disclaimer=sc["disclaimer"],
    )


def record_scores(account, payload):
    import guanshi
    import research_model
    path = research_path(account)
    if not has_research_store(path):
        raise ValueError("本机缺少核对这些预测所用的研究库")
    with closing(research_history.open_research(path)) as market:
        market.execute("BEGIN")
        evaluated = research_model.evaluate_predictions(market, payload)
    run_id = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False,
                                       separators=(",", ":")).encode()).hexdigest()
    with guanshi.transaction(account):
        account.execute("""INSERT INTO research_experiments(id,asof,horizon,model_name,created,result)
            VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
            (run_id, evaluated["as_of"], evaluated["horizon"], evaluated["model_name"],
             guanshi.now().isoformat(), guanshi.encoded(evaluated)))
    return model_result(account, evaluated["as_of"], evaluated["horizon"], run_id)


def model_result(account, day, horizon, requested=None):
    import guanshi
    runs = [dict(row) for row in account.execute(
        """SELECT id,model_name,created FROM research_experiments WHERE asof=? AND horizon=?
           ORDER BY created DESC,id""", (day, horizon))]
    if not runs and requested is None:
        return dict(status="missing", as_of=day, horizon=horizon, runs=[], run_id=None)
    run_id = requested if requested is not None else runs[0]["id"]
    row = account.execute("SELECT result FROM research_experiments WHERE id=? AND asof=? AND horizon=?",
                          (run_id, day, horizon)).fetchone()
    if row is None:
        raise guanshi.NotFound("所选日期和期限下没有这次模型实验")
    return dict(guanshi.decoded(row[0]), run_id=run_id, runs=runs)
