"""个人凭证的账户边界。只读行动来源，绝不向模拟盘写入成交。"""

from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import hmac
import io
import json
import re
import secrets

import action_center
import db_backend
import guanshi
import market_feed
import personal_book
import personal_checks
import personal_statements


TABLES = {
    "personal_accounts": ("id", "owner", "alias", "created_at", "revision"),
    "personal_batches": (
        "account_id",
        "digest",
        "kind",
        "mapping_json",
        "parser_version",
        "recorded_at",
        "balance_at",
        "balance_fen",
        "row_count",
    ),
    "personal_entries": (
        "account_id",
        "entry_key",
        "version",
        "batch_digest",
        "business_at",
        "recorded_at",
        "status",
        "record_json",
        "reason",
    ),
    "personal_reports": (
        "account_id",
        "event_id",
        "version",
        "code",
        "side",
        "business_at",
        "recorded_at",
        "status",
        "quantity",
        "price",
        "note",
    ),
    "personal_links": (
        "account_id",
        "entry_key",
        "entry_version",
        "event_id",
        "quantity",
        "amount_fen",
        "fee_fen",
        "created_at",
        "retired_at",
        "version",
    ),
    "personal_coverage": ("account_id", "version", "enabled", "allow_query", "recorded_at"),
    "personal_inspections": ("account_id", "version", "checked_at", "expected_day", "items_json"),
    "personal_checkpoints": (
        "account_id",
        "id",
        "revision",
        "scope",
        "as_at",
        "recorded_at",
        "source",
        "source_digest",
        "cash_fen",
        "positions_json",
    ),
    "personal_deletions": ("receipt_id", "owner", "deleted_at", "counts_json"),
}
KEYS = {
    "personal_accounts": "id",
    "personal_batches": "account_id,digest",
    "personal_entries": "account_id,entry_key,version",
    "personal_reports": "account_id,event_id,version",
    "personal_links": "account_id,entry_key,entry_version,event_id,version",
    "personal_coverage": "account_id,version",
    "personal_inspections": "account_id,version,checked_at",
    "personal_checkpoints": "account_id,id,revision",
    "personal_deletions": "receipt_id",
}
_PREVIEW_KEY = secrets.token_bytes(32)


def ddl(p):
    account = f"account_id TEXT NOT NULL REFERENCES {p}personal_accounts(id) ON DELETE CASCADE"
    return (
        f"""CREATE TABLE IF NOT EXISTS {p}personal_accounts(
                id TEXT PRIMARY KEY,owner TEXT NOT NULL,alias TEXT NOT NULL,created_at TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0, UNIQUE(owner,alias))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_batches(
                {account},digest TEXT NOT NULL,kind TEXT NOT NULL,mapping_json TEXT NOT NULL,parser_version TEXT NOT NULL,
                recorded_at TEXT NOT NULL,balance_at TEXT,balance_fen BIGINT,row_count INTEGER NOT NULL, PRIMARY KEY(account_id,digest))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_entries(
                {account},entry_key TEXT NOT NULL,version INTEGER NOT NULL,batch_digest TEXT NOT NULL,
                business_at TEXT NOT NULL,recorded_at TEXT NOT NULL,status TEXT NOT NULL,record_json TEXT NOT NULL,
                reason TEXT NOT NULL,PRIMARY KEY(account_id,entry_key,version))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_reports(
                {account},event_id TEXT NOT NULL,version INTEGER NOT NULL,code TEXT NOT NULL,side TEXT NOT NULL,
                business_at TEXT NOT NULL,recorded_at TEXT NOT NULL,status TEXT NOT NULL,quantity BIGINT,price TEXT,
                note TEXT NOT NULL,PRIMARY KEY(account_id,event_id,version))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_links(
                {account},entry_key TEXT NOT NULL,entry_version INTEGER NOT NULL,event_id TEXT NOT NULL,
                quantity BIGINT NOT NULL CHECK(quantity>0),amount_fen BIGINT,fee_fen BIGINT,created_at TEXT NOT NULL,
                retired_at TEXT,version INTEGER NOT NULL,PRIMARY KEY(account_id,entry_key,entry_version,event_id,version))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_coverage(
                {account},version INTEGER NOT NULL,enabled INTEGER NOT NULL,allow_query INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,PRIMARY KEY(account_id,version))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_inspections(
                {account},version INTEGER NOT NULL,checked_at TEXT NOT NULL,expected_day TEXT,items_json TEXT NOT NULL,
                PRIMARY KEY(account_id,version,checked_at))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_checkpoints(
                {account},id TEXT NOT NULL,revision INTEGER NOT NULL,scope TEXT NOT NULL,as_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,source TEXT NOT NULL,source_digest TEXT NOT NULL,cash_fen BIGINT,
                positions_json TEXT NOT NULL,PRIMARY KEY(account_id,id,revision))""",
        f"""CREATE TABLE IF NOT EXISTS {p}personal_deletions(
                receipt_id TEXT PRIMARY KEY,owner TEXT NOT NULL,deleted_at TEXT NOT NULL,counts_json TEXT NOT NULL)""",
    )


def _ensure(db):
    if not db_backend.has_table(db, "personal_checkpoints", current_schema_only=True):
        prefix = db.current_schema + "." if db_backend.is_postgres_conn(db) else ""
        for sql in ddl(prefix):
            db.execute(sql)


def _hash(*parts):
    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _token(account, operation, digest, parser_version=""):
    value = _hash(account["id"], account["owner"], account["revision"], operation, digest, parser_version)
    return hmac.new(_PREVIEW_KEY, value.encode(), hashlib.sha256).hexdigest()


def _require_preview(payload, token):
    value = payload.get("preview_token")
    if not isinstance(value, str) or not hmac.compare_digest(value.encode(), token.encode()):
        raise ValueError("个人账户、输入或版本已变化，请重新预览")


def _time(raw, now):
    if not isinstance(raw, str):
        raise ValueError("请提供业务日期或上海时间")
    if len(raw) == 10:
        value = date.fromisoformat(raw).isoformat()
    else:
        value = datetime.strptime(raw.replace("T", " "), "%Y-%m-%d %H:%M:%S").isoformat(sep=" ")
    if value > now:
        raise ValueError("不能记入未来凭证")
    return value


def _number(raw, scale, signed=False):
    value = str(raw)
    pattern = r"\d{1,12}(?:\.\d{1," + str(scale) + "})?"
    if not re.fullmatch(("-?" if signed else "") + pattern, value):
        raise ValueError("数值或精度无效")
    return Decimal(value)


def _note(raw, limit=240):
    if (
        not isinstance(raw, str)
        or len(raw) > limit
        or re.search(r"[\x00-\x1f]|\d{8,}|@|https?://|(?:token|密码|账号|密钥)[:：=]", raw, re.I)
    ):
        raise ValueError("请使用简短描述，不要输入账号、链接、凭据或联系方式")
    return raw.strip()


def _account(db, owner, account_id, *, lock=False):
    if not isinstance(account_id, str) or not account_id:
        raise ValueError("请选择个人记录账户")
    suffix = " FOR UPDATE" if lock and db_backend.is_postgres_conn(db) else ""
    row = db.execute(
        "SELECT * FROM personal_accounts WHERE owner=? AND id=?" + suffix, (owner, account_id)
    ).fetchone()
    if row is None:
        raise guanshi.NotFound("个人账户不存在")
    return dict(row)


def _history(db, account_id, cutoff):
    history = []
    for row in db.execute(
        """SELECT * FROM personal_entries WHERE account_id=? AND recorded_at<=? AND business_at<=?
                             ORDER BY entry_key,version""",
        (account_id, cutoff, cutoff),
    ):
        data = dict(row)
        history.append(json.loads(data.pop("record_json")) | data)
    return history


def _active(history):
    latest = {row["entry_key"]: row for row in history}
    return {key: row for key, row in latest.items() if row["status"] != "revoked"}


def _pending(db, owner, cutoff):
    if not db_backend.has_table(db, "v2_action_events", current_schema_only=True):
        return []
    return [
        dict(r)
        for r in db.execute(
            """SELECT e.id,e.code,e.kind,e.source_id,e.source_version,e.observed_at,e.reason
            FROM v2_action_events e JOIN v2_action_decisions d ON d.event_id=e.id
            WHERE e.owner=? AND e.observed_at<=? AND d.action='pending_reconcile' AND d.created_at<=?
              AND NOT EXISTS (SELECT 1 FROM v2_action_decisions next_choice WHERE next_choice.event_id=d.event_id
                              AND next_choice.version>d.version AND next_choice.action!='read' AND next_choice.created_at<=?) ORDER BY e.observed_at DESC""",
            (owner, cutoff, cutoff, cutoff),
        )
    ]


def _candidate(row):
    # 同一账户的交割来源内按交易日、市场和成交号寻找候选，旧键仍是关联依据。
    if not row["trade_ref"]:
        return None
    return (row["business_at"][:10], (row["code"] or "cash")[:2], row["trade_ref"])


def _differences(a, b):
    labels = {
        "code": "证券",
        "kind": "类型",
        "business_at": "时间",
        "side": "方向",
        "quantity": "股数",
        "amount_fen": "金额",
        "fee_fen": "费用",
        "net_cash_fen": "净额",
        "fees": "分项",
    }
    fields = [label for key, label in labels.items() if a[key] != b[key]]
    if any(r["price"] is None for r in (a, b)):
        price_changed = a["price"] != b["price"]
    else:
        price_changed = Decimal(a["price"]) != Decimal(b["price"])
    if price_changed:
        fields.append("价格")
    if a["order_ref"] and b["order_ref"] and a["order_ref"] != b["order_ref"]:
        fields.append("委托编号")
    return fields


def _conflicts(active):
    groups = defaultdict(list)
    problems = {}
    for row in active.values():
        if row["kind"] in ("deposit", "withdrawal", "tax", "dividend"):
            try:
                row["unexplained_fen"] = personal_statements.check_cash(row)
            except ValueError as exc:
                problems[row["entry_key"]] = str(exc)
        candidate = _candidate(row)
        if candidate:
            groups[candidate].append(row)
    for group in groups.values():
        if len(group) > 1:
            for row in group:
                problems[row["entry_key"]] = "同日同市场成交编号重复，请核实原批次后撤销错误凭证"
    return problems


def _balance_key(at: str) -> str:
    # 无时间锚点（10 位日期）按该日日终口径参与排序与区间边界比较，避免同日带时间戳流水被重复扣减或漏计。
    return at + " 23:59:59" if len(at) == 10 else at


def _balances(summary, entries, anchors):
    # 每一笔现金只推进一次。相同时间的余额仅在数值相同的情况下合并；10 位无时间锚点按日终口径统一归并。
    groups = defaultdict(dict)
    labels = {}
    for at, cash, source in anchors:
        bound = _balance_key(at)
        groups[bound][source] = cash
        if bound not in labels or len(at) > len(labels[bound]):
            labels[bound] = at
    times = sorted(groups)
    conflicts = {at for at, values in groups.items() if len(set(values.values())) > 1}
    spans = []
    summary.update(
        balance_difference_fen=None,
        balance_intervals=spans,
        balance_conflicts=[labels[at] for at in sorted(conflicts)],
    )
    for at in sorted(conflicts):
        summary["gaps"].append(f"{labels[at]} 同一时点余额冲突，需核对原件")
    i, total, complete = 0, 0, True
    for start, end in zip(times, times[1:]):
        delta = 0
        missing = False
        while i < len(entries) and entries[i]["business_at"] <= end:
            r = entries[i]
            i += 1
            if r["business_at"] <= start or r["kind"] == "snapshot":
                continue
            if r["net_cash_fen"] is None or r.get("problem"):
                missing = True
                complete = False
            else:
                delta += r["net_cash_fen"]
        total += delta
        diff = None
        if start in conflicts or end in conflicts:
            status = "conflict"
        elif missing:
            status = "missing"
            summary["gaps"].append(f"{labels[start]} 至 {labels[end]} 区间现金凭证不全")
        else:
            diff = next(iter(groups[end].values())) - next(iter(groups[start].values())) - delta
            status = "difference" if diff else "balanced"
            if diff:
                summary["gaps"].append(f"{labels[end]} 余额待查差额 {diff:+d} 分，未创建调整流水")
        spans.append(
            dict(
                start_at=labels[start],
                end_at=labels[end],
                difference_fen=diff,
                status=status,
                source_ids=[*groups[start], *groups[end]],
            )
        )
    if spans and complete and times[0] not in conflicts and times[-1] not in conflicts:
        summary["balance_difference_fen"] = (
            next(iter(groups[times[-1]].values())) - next(iter(groups[times[0]].values())) - total
        )
    if conflicts or any(s["status"] != "balanced" for s in spans):
        summary["realized_pnl_fen"] = None


def _rules(db, owner, cutoff):
    import workbench_v2 as w

    rules = {}
    for r in db.execute(
        """SELECT e.id,e.code,e.kind,e.observed_at,e.quality,e.evidence_ref,m.code AS plan_code,
             m.direction,m.target_date,m.retired_at,p.quantity,m.plan_id,m.version
             FROM v2_action_events e """
        + action_center._RULE_JOIN
        + """
             LEFT JOIN v2_trade_plans p ON p.id=m.plan_id
             WHERE e.owner=? AND e.observed_at<=? AND (m.created_at IS NULL OR m.created_at<=?)""",
        (owner, cutoff, cutoff),
    ):
        rule = dict(r)
        rule["side"] = w.PLAN_DIRECTIONS.get(rule["direction"], {}).get("side")
        rules[r["id"]] = rule
    return rules


def _mismatch(rule, report, entry=None):
    if not rule or not report or rule["code"] not in (None, report["code"]):
        return "行动与自报证券不一致"
    day = report["business_at"][:10]
    # 历史行动可能只有旧引用，没有留存的计划版本。可独立登记，但不能据此归因。
    if rule["plan_id"] is not None:
        if rule["evidence_ref"] != f"plan:{rule['plan_id']}:{rule['version']}":
            return "计划引用与规则版本不符"
        if (
            rule["plan_code"] != report["code"]
            or rule["side"] not in (None, report["side"])
            or not rule["target_date"]
            or day < rule["target_date"]
        ):
            return "计划版本、标的、方向或日期不一致"
    if entry is not None:
        if rule["plan_id"] and (
            rule["kind"] != "price"
            or rule["quality"] != "verified"
            or entry["business_at"] < rule["observed_at"]
        ):
            return "缺少本版计划在成交前触及的证据"
        if (
            entry.get("problem")
            or entry["kind"] != "trade"
            or report["status"] not in ("reported", "partial")
            or entry["code"] != report["code"]
            or entry["side"] != report["side"]
            or entry["business_at"][:10] != day
        ):
            return "成交与有效自报的标的、方向或日期不一致"
    return None


def _validated(active, reports, rules, links):
    allocated = Counter()
    totals = defaultdict(Counter)
    for link in links:
        allocated[link["event_id"]] += link["quantity"]
        for key in ("quantity", "amount_fen", "fee_fen"):
            if link[key] is not None:
                totals[link["entry_key"]][key] += link[key]
    valid, invalid = [], []
    for link in links:
        eid = link["event_id"]
        trade = active[link["entry_key"]]
        report = reports.get(eid)
        rule = rules.get(eid)
        problem = _mismatch(rule, report, trade)
        if rule and rule["retired_at"] and link["created_at"] >= rule["retired_at"]:
            problem = "关联时计划版本已失效"
        if not problem:
            limit = report["quantity"] if report["quantity"] is not None else rule["quantity"]
            if limit is not None and allocated[eid] > limit:
                problem = "关联股数超过自报或计划数量"
            sums = totals[link["entry_key"]]
            for key in ("quantity", "amount_fen", "fee_fen"):
                if (
                    (trade[key] is None) != (link[key] is None)
                    or trade[key] is not None
                    and (
                        sums[key] > trade[key]
                        or sums["quantity"] == trade["quantity"]
                        and sums[key] != trade[key]
                    )
                ):
                    problem = "凭证分摊与原单数量或金额不符"
        if problem:
            invalid.append(dict(link, problem=problem))
        else:
            valid.append(link)
    return valid, invalid


def _books(db, owner, cutoff, account=None):
    pending = _pending(db, owner, cutoff)
    if not db_backend.has_table(db, "personal_accounts", current_schema_only=True):
        return [], pending
    accounts = (
        [account]
        if account
        else [
            dict(a)
            for a in db.execute(
                "SELECT * FROM personal_accounts WHERE owner=? AND created_at<=? ORDER BY alias",
                (owner, cutoff),
            )
        ]
    )
    if not accounts:
        return [], pending
    rules = _rules(db, owner, cutoff)
    data = defaultdict(lambda: defaultdict(list))

    # 各表一次批读。只查个人页面时再收窄账户，整个行动摘要不逐账户或逐股查库。
    def rows(table, where, args, order, *, all_reports=False):
        sql = f"SELECT t.* FROM {table} t JOIN personal_accounts a ON a.id=t.account_id WHERE a.owner=? AND {where}"
        if account and not all_reports:
            sql += " AND a.id=?"
            args = (*args, account["id"])
        return db.execute(sql + " ORDER BY t.account_id," + order, (owner, *args))

    assigned = set()
    for row in rows(
        "personal_reports",
        "t.recorded_at<=? AND t.business_at<=?",
        (cutoff, cutoff),
        "t.event_id,t.version",
        all_reports=True,
    ):
        assigned.add(row["event_id"])
        data[row["account_id"]]["reports"].append(dict(row))
    for table, where, args, order in (
        (
            "personal_entries",
            "t.recorded_at<=? AND t.business_at<=?",
            (cutoff, cutoff),
            "t.entry_key,t.version",
        ),
        (
            "personal_links",
            "t.created_at<=? AND (t.retired_at IS NULL OR t.retired_at>?)",
            (cutoff, cutoff),
            "t.created_at,t.event_id",
        ),
        ("personal_batches", "t.recorded_at<=?", (cutoff,), "t.recorded_at,t.digest"),
        ("personal_coverage", "t.recorded_at<=?", (cutoff,), "t.version"),
        ("personal_checkpoints", "t.recorded_at<=? AND t.as_at<=?", (cutoff, cutoff), "t.id,t.revision"),
    ):
        if table in ("personal_coverage", "personal_checkpoints") and not db_backend.has_table(
            db, table, current_schema_only=True
        ):
            continue
        for row in rows(table, where, args, order):
            data[row["account_id"]][table].append(dict(row))
    books = []
    for a in accounts:
        values = data[a["id"]]
        reported = {r["event_id"] for r in values["reports"]}
        selected = [e for e in pending if e["id"] not in assigned or e["id"] in reported]
        books.append(_derive(a, cutoff, values, selected, rules))
    return books, pending


def overview(db, owner, cutoff, *, observing=False):
    books, pending = _books(db, owner, cutoff)
    scope = (
        personal_checks.coverage(db, books, cutoff) if observing else personal_checks.latest(db, books, cutoff)
    )
    items = []
    seen = set()
    for data in books:
        for item in data["issues"]:
            eid = item["event_id"]
            if eid and eid in seen:
                continue
            items.append(item)
            if eid:
                seen.add(eid)
    if not books:
        items = [
            dict(
                kind="待补凭证",
                event_id=e["id"],
                reason="选择个人账户核对原件",
                target="pr-reports",
                account_id=None,
                alias="",
            )
            for e in pending
        ]
    return dict(
        coverage=scope, total=len(items), counts=dict(Counter(i["kind"] for i in items)), items=items[:3]
    )


def resolve_local_stock_names(db, codes) -> dict[str, str]:
    """严格只读、零外联解析股票代码对应的中文简称（本地账本表 -> 只读研究库 -> 内存已缓存行情）。"""
    clean_codes = sorted({str(c).strip() for c in (codes or ()) if c and "." in str(c)})
    if not clean_codes:
        return {}
    names: dict[str, str] = {}
    for tbl in ("v2_watchlist", "v2_positions", "v2_trade_plans", "v2_candidate_snapshots"):
        missing = [c for c in clean_codes if c not in names]
        if not missing or not db_backend.has_table(db, tbl):
            continue
        ph = ",".join("?" for _ in missing)
        try:
            for code_v, name_v in db.execute(
                f"SELECT code, MAX(name) FROM {tbl} WHERE code IN ({ph}) AND name IS NOT NULL AND TRIM(name) != '' GROUP BY code",
                tuple(missing),
            ).fetchall():
                if code_v and name_v and str(name_v).strip() != str(code_v).strip():
                    names[str(code_v)] = str(name_v).strip()
        except (*db_backend.OperationalError, ValueError):
            pass

    missing = [c for c in clean_codes if c not in names]
    if missing:
        try:
            import live_research
            import research_history

            res_t = live_research.research_path(db)
            if res_t is not None and live_research.has_research_store(res_t):
                with closing(research_history.open_research(res_t)) as rdb:
                    ph = ",".join("?" for _ in missing)
                    if db_backend.has_table(rdb, "securities"):
                        for code_v, name_v in rdb.execute(
                            f"SELECT code, name FROM securities WHERE code IN ({ph})",
                            tuple(missing),
                        ).fetchall():
                            if code_v and name_v and str(name_v).strip() != str(code_v).strip():
                                names[str(code_v)] = str(name_v).strip()
                    still = [c for c in missing if c not in names]
                    if still and db_backend.has_table(rdb, "members"):
                        ph2 = ",".join("?" for _ in still)
                        for code_v, name_v in rdb.execute(
                            f"SELECT code, MAX(name) FROM members WHERE code IN ({ph2}) GROUP BY code",
                            tuple(still),
                        ).fetchall():
                            if code_v and name_v and str(name_v).strip() != str(code_v).strip():
                                names[str(code_v)] = str(name_v).strip()
        except (*db_backend.OperationalError, OSError, ValueError):
            pass

    missing = [c for c in clean_codes if c not in names]
    if missing:
        try:
            import market_feed

            feed = market_feed.default_feed()
            q_dict = getattr(feed, "quotes", None)
            if isinstance(q_dict, dict):
                for c in missing:
                    q_it = q_dict.get(c)
                    if isinstance(q_it, dict) and q_it.get("name") and str(q_it["name"]).strip() != c:
                        names[c] = str(q_it["name"]).strip()
            cache_obj = getattr(feed, "_cache", None)
            if cache_obj is not None and hasattr(cache_obj, "inspect"):
                for c in [x for x in missing if x not in names]:
                    st_q, q_it = cache_obj.inspect(f"q:{c}")
                    if st_q in ("fresh", "stale") and isinstance(q_it, dict) and q_it.get("name") and str(q_it["name"]).strip() != c:
                        names[c] = str(q_it["name"]).strip()
        except (AttributeError, TypeError, ValueError, KeyError):
            pass
    return names


def book(db, account, cutoff):
    books, _ = _books(db, account["owner"], cutoff, account)
    out = books[0]
    all_codes = {
        *(e.get("code") for e in out.get("entries", ())),
        *(e.get("code") for e in out.get("history", ())),
        *(p.get("code") for p in out.get("summary", {}).get("positions", ())),
        *(r.get("code") for r in out.get("reports", ())),
    }
    out["code_names"] = resolve_local_stock_names(db, all_codes)
    return out


def _derive(account, cutoff, values, pending, rules):
    history = []
    for record in values["personal_entries"]:
        history.append(json.loads(record.pop("record_json")) | record)
    active = _active(history)
    conflicts = _conflicts(active)
    for key, reason in conflicts.items():
        active[key]["problem"] = reason
    reports = values["reports"]
    links = []
    for row in active.values():
        row.update(
            remaining_qty=row["quantity"],
            remaining_amount_fen=row["amount_fen"],
            remaining_fee_fen=row["fee_fen"],
        )
    for row in values["personal_links"]:
        trade = active.get(row["entry_key"])
        if trade is None or trade["version"] != row["entry_version"]:
            continue
        links.append(dict(row, retired_at=None))
    latest_reports = {r["event_id"]: r for r in reports}
    # 过期通知只读，补记的凭证核对限于实际登记账户，不依赖原卡仍有待办。
    pending_ids = {e["id"] for e in pending}
    for eid, report in latest_reports.items():
        if (eid not in pending_ids and report["status"] in ("reported", "partial")
                and eid in rules and rules[eid]["kind"] == "price"):
            pending.append(dict(rules[eid], late=True, reason="已补记，核对实际交割凭证"))
    links, invalid = _validated(active, latest_reports, rules, links)
    for row in links:
        trade = active[row["entry_key"]]
        trade["remaining_qty"] -= row["quantity"]
        for col in ("amount_fen", "fee_fen"):
            if trade[col] is not None:
                trade["remaining_" + col] -= row[col]
    entries = sorted(active.values(), key=lambda r: (r["business_at"], r["entry_key"]))
    summary = personal_book.summarize([r for r in entries if not r.get("problem")])
    if conflicts:
        summary["gaps"].extend(sorted(set(conflicts.values())))
        summary.update(realized_pnl_fen=None, cash_delta_fen=None)
        if any(active[k]["kind"] in ("dividend", "tax") for k in conflicts):
            summary["income_fen"] = None
        if any(active[k]["kind"] in ("deposit", "withdrawal") for k in conflicts):
            summary["external_flow_fen"] = None
        uncertain = {active[k]["code"] for k in conflicts if active[k]["kind"] in ("trade", "bonus")}
        if uncertain:
            summary["trade_pnl_fen"] = None
        summary["positions"] = [r for r in summary["positions"] if r["code"] not in uncertain]
        summary["closed"] = [r for r in summary["closed"] if r["code"] not in uncertain]
        summary["pending_codes"] = sorted(uncertain - {None})
    batches = values["personal_batches"]
    versions = values["personal_checkpoints"]
    checks = personal_checks.compare(entries, versions, summary)
    anchors = [
        (b["balance_at"], b["balance_fen"], b["digest"])
        for b in batches
        if b["balance_fen"] is not None and b["balance_at"] <= cutoff
    ]
    anchors.extend((c["as_at"], c["cash_fen"], c["id"]) for c in checks if c["cash_fen"] is not None)
    _balances(summary, entries, anchors)
    summary["gaps"].extend(sorted({r["problem"] for r in invalid}))
    result = dict(
        account=account,
        as_of=cutoff,
        coverage=values["personal_coverage"][-1]
        if values["personal_coverage"]
        else dict(enabled=0, allow_query=0, version=0),
        coverage_history=values["personal_coverage"],
        checkpoints=checks,
        checkpoint_history=versions,
        entries=entries,
        conflicts=conflicts,
        history=history,
        batches=batches,
        links=links,
        reports=list(latest_reports.values()),
        invalid_links=invalid,
        report_history=reports,
        pending=pending,
        summary=summary,
    )
    result["issues"] = personal_checks.issues(result, rules)
    return result


def _snapshot(text, body, now):
    from workbench_v2 import _position_rows

    as_of = _time(body.get("as_of"), now)
    basis = body.get("cost_basis")
    if basis not in ("inclusive", "unknown"):
        raise ValueError("请声明快照成本口径：含费成本或未知")
    mapping, parsed, errors = _position_rows(text, require_cost=basis == "inclusive")
    rows = []
    for code, item in parsed.items():
        price = None if basis == "unknown" else item["avg_cost"]
        amount = (
            None
            if price is None
            else int((Decimal(str(price)) * item["quantity"] * 100).to_integral_value(rounding=ROUND_HALF_UP))
        )
        identity = _hash("snapshot", code, as_of)
        rows.append(
            dict(
                line=item["line"],
                identity=identity,
                fingerprint=_hash(identity, item["quantity"], basis, price),
                business_at=as_of,
                kind="snapshot",
                cost_basis=basis,
                code=code,
                quantity=item["quantity"],
                price=str(price) if price is not None else None,
                side=None,
                amount_fen=amount,
                fee_fen=None,
                net_cash_fen=None,
                fees={},
                order_ref=None,
                trade_ref=None,
            )
        )
    return dict(
        rows=rows,
        errors=[dict(line=None, reason=msg) for msg in errors],
        mapping=mapping,
        version="snapshot-1",
        digest=_hash(sorted(r["fingerprint"] for r in rows)),
    )


def _preview(db, account, body, now):
    import base64
    import binascii

    kind, text, raw_b64 = body.get("kind"), body.get("raw_text"), body.get("raw_base64")
    allow_rounded = body.get("allow_rounded_avg") is True
    sheet_name = body.get("sheet_name")
    if sheet_name is not None:
        if not isinstance(sheet_name, str) or len(sheet_name) > 128:
            raise ValueError("工作表名称无效")
        sheet_name = sheet_name.strip() or None
    if kind == "statement" and isinstance(raw_b64, str) and raw_b64.strip():
        if len(raw_b64) > 360_000:
            raise ValueError("表格文件超过 256 KB 上限，请拆分后导入")
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=True)
        except binascii.Error as exc:
            raise ValueError("二进制交割单文件编码无效") from exc
        if not raw_bytes or len(raw_bytes) > 262_144:
            raise ValueError("请提供有效的交割单表格文件，最大 256 KB")
        parsed = personal_statements.parse(
            raw_bytes,
            allow_rounded_avg=allow_rounded,
            sheet_name=sheet_name,
        )
    else:
        if (
            kind not in ("statement", "snapshot")
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > 204800
        ):
            raise ValueError("请提供有效的持仓或交割文本，最长 204800 字符")
        parsed = personal_statements.parse(text, allow_rounded_avg=allow_rounded) if kind == "statement" else _snapshot(text, body, now)
    aid = account["id"]
    balance = body.get("balance")
    fen = None if balance in (None, "") else int(_number(balance, 2, True) * 100)
    digest = _hash(kind, parsed["digest"], fen)
    prior = _history(db, aid, now)
    latest = {r["entry_key"]: r for r in prior}
    positions = personal_book.summarize(list(_active(prior).values()))["positions"]
    sizes = {p["code"]: p["quantity"] for p in positions}
    repeated = (
        db.execute("SELECT 1 FROM personal_batches WHERE account_id=? AND digest=?", (aid, digest)).fetchone()
        is not None
    )
    errors = list(parsed["errors"])
    items = []
    seen = {}
    candidates = defaultdict(dict)
    for saved in latest.values():
        if _candidate(saved):
            candidates[_candidate(saved)][saved["entry_key"]] = saved
    counts = Counter()
    for row in parsed["rows"]:
        if row["kind"] in ("deposit", "withdrawal", "tax", "dividend"):
            row["unexplained_fen"] = personal_statements.check_cash(row)
        identity = row["identity"]
        if identity is None:
            counts[row["fingerprint"]] += 1
            # 缺少可信单号时，只认同一份归一化文件；其他文件即使同秒同价也不能自动合并。
            identity = _hash("unidentified", digest, row["fingerprint"], counts[row["fingerprint"]])
        key = _hash(aid, identity)
        candidate = _candidate(row)
        group = candidates[candidate] if candidate else {}
        live = {k: v for k, v in group.items() if v.get("status") != "revoked"}
        if live:
            matches = live
            match = matches.get(key) or next(iter(matches.values()), None)
        else:
            # 同成交编号旧凭证均已撤销时，仅拦与已撤销记录内容完全一致的原样重传防误复活，放行修改字段后的更正单。
            rev_same_key = group.get(key)
            if rev_same_key is not None and not _differences(row, rev_same_key):
                same_revoked = rev_same_key
            else:
                same_revoked = next((v for v in group.values() if not _differences(row, v)), None)
            matches = {same_revoked["entry_key"]: same_revoked} if same_revoked is not None else {}
            match = same_revoked
        if match:
            fields = _differences(row, match)
            row["candidate_batch"] = match.get("batch_digest", digest)
            row["changes"] = fields
            if (
                len(matches) > 1
                or "证券" in fields
                or "类型" in fields
                or "方向" in fields
                or (match["entry_key"] != key and fields)
            ):
                errors.append(
                    dict(line=row["line"], reason="疑似重复，需核实原件：" + ("、".join(fields) or "多个候选"))
                )
            elif match["entry_key"] != key or not fields:
                key = match["entry_key"]
                row["same_fill"] = True
        if candidate and not match:
            group[key] = dict(row, entry_key=key)
        existing = latest.get(key)
        if row["business_at"] > now:
            errors.append(dict(line=row["line"], reason="业务日期不能在未来"))
        if key in seen and seen[key] != row["fingerprint"] and not row.get("same_fill"):
            errors.append(dict(line=row["line"], reason="同一文件中的成交编号冲突，需先核对"))
        if (
            row.get("same_fill")
            or repeated
            or key in seen
            or existing is not None
            and existing["fingerprint"] == row["fingerprint"]
        ):
            classification = "duplicate"
        elif existing is not None and existing["status"] != "revoked":
            classification = "conflict"
        elif row["identity"] is None:
            classification = "unidentified"
        else:
            classification = "new"
        seen.setdefault(key, row["fingerprint"])
        items.append(
            dict(
                row,
                entry_key=key,
                version=1 if existing is None else existing["version"] + 1,
                classification=classification,
                before_qty=sizes.get(row["code"]),
                matched=False,
            )
        )
    out_preview = dict(
        account=account,
        items=items,
        errors=errors,
        mapping=parsed["mapping"],
        parser_version=parsed["version"],
        digest=digest,
        kind=kind,
        balance_fen=fen,
        repeated=repeated,
        unmatched=sum(r["kind"] == "trade" and r["classification"] != "duplicate" for r in items),
        preview_token=None if errors or not items else _token(account, kind, digest, parsed["version"]),
        code_names=resolve_local_stock_names(db, {r.get("code") for r in items}),
    )
    if parsed.get("ignored"):
        out_preview["ignored"] = list(parsed["ignored"])
    if parsed.get("sheets"):
        out_preview["sheets"] = list(parsed["sheets"])
    if parsed.get("selected_sheet"):
        out_preview["selected_sheet"] = parsed["selected_sheet"]
    return out_preview


def _append(db, aid, row, digest, stamp, status, reason):
    data = {
        k: row[k]
        for k in (
            "identity",
            "fingerprint",
            "kind",
            "code",
            "side",
            "quantity",
            "price",
            "amount_fen",
            "fee_fen",
            "net_cash_fen",
            "fees",
            "order_ref",
            "trade_ref",
        )
    }
    if row["kind"] == "snapshot":
        data["cost_basis"] = row["cost_basis"]
    db.execute(
        """INSERT INTO personal_entries(account_id,entry_key,version,batch_digest,business_at,
                  recorded_at,status,record_json,reason) VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            aid,
            row["entry_key"],
            row["version"],
            digest,
            row["business_at"],
            stamp,
            status,
            json.dumps(data, ensure_ascii=False),
            reason,
        ),
    )
    if row["version"] > 1:
        db.execute(
            "UPDATE personal_links SET retired_at=? WHERE account_id=? AND entry_key=? AND retired_at IS NULL",
            (stamp, aid, row["entry_key"]),
        )


def _confirm(db, account, body, stamp):
    preview = _preview(db, account, body, stamp)
    if preview["errors"] or not preview["items"]:
        raise ValueError("交割或快照存在未修正的错误")
    rows = [r for r in preview["items"] if r["classification"] != "duplicate"]
    if not rows and (preview["repeated"] or preview["balance_fen"] is None):
        return dict(ok=True, imported=0, duplicate=True)
    _require_preview(body, preview["preview_token"])
    if any(r["classification"] == "conflict" for r in rows) and body.get("accept_conflicts") is not True:
        raise ValueError("存在同一成交编号的更正，请核对后明确确认")
    if any(r["classification"] == "unidentified" for r in rows) and body.get("accept_unidentified") is not True:
        raise ValueError("缺可信成交编号，请逐笔核实数量后确认")
    aid = account["id"]
    cutoff = max(r["business_at"] for r in preview["items"]) if preview["balance_fen"] is not None else None
    db.execute(
        """INSERT INTO personal_batches(account_id,digest,kind,mapping_json,parser_version,recorded_at,balance_at,balance_fen,row_count)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            aid,
            preview["digest"],
            preview["kind"],
            json.dumps(preview["mapping"], ensure_ascii=False),
            preview["parser_version"],
            stamp,
            cutoff,
            preview["balance_fen"],
            len(rows),
        ),
    )
    for row in rows:
        reason = (
            "本人确认更正，旧关联须复核"
            if row["version"] > 1
            else "快照不证明成交"
            if row["kind"] == "snapshot"
            else "按交割凭证登记"
        )
        _append(
            db,
            aid,
            row,
            preview["digest"],
            stamp,
            "snapshot" if row["kind"] == "snapshot" else "verified",
            reason,
        )
    return dict(ok=True, imported=len(rows), digest=preview["digest"])


def receipt_account(db, owner, event_id, stamp):
    if not db_backend.has_table(db, "personal_reports", current_schema_only=True):
        return None
    row = db.execute(
        """SELECT r.account_id FROM personal_reports r JOIN personal_accounts a ON a.id=r.account_id
           WHERE a.owner=? AND r.event_id=? AND r.recorded_at<=? AND r.status<>'revoked'
           AND NOT EXISTS (SELECT 1 FROM personal_reports n WHERE n.account_id=r.account_id
               AND n.event_id=r.event_id AND n.version>r.version AND n.recorded_at<=?)
           ORDER BY r.recorded_at DESC LIMIT 1""", (owner, event_id, stamp, stamp)
    ).fetchone()
    return row[0] if row else None


def _report(db, account, body, stamp):
    aid = account["id"]
    event_id = body.get("event_id")
    if not isinstance(event_id, str):
        raise ValueError("请选择行动来源")
    code = market_feed.normalize_symbol(body.get("code"))
    side, status = body.get("side"), body.get("status")
    if side not in ("buy", "sell") or status not in (
        "reported",
        "skipped",
        "partial",
        "changed_mind",
        "busy",
        "unfilled",
        "revoked",
    ):
        raise ValueError("请选择方向和操作状态")
    current = db.execute(
        "SELECT * FROM personal_reports WHERE account_id=? AND event_id=? ORDER BY version DESC LIMIT 1",
        (aid, event_id),
    ).fetchone()
    if current is None or (current["status"] == "revoked" and status != "revoked"):
        events = _pending(db, account["owner"], stamp)
        pending = any(e["id"] == event_id and e["code"] in (code, None) for e in events)
        # 正常待对账行动可在多个独立账户分别登记。仅过期通知的独立补记需锁定归属。
        if not pending and (body.get("late_receipt") is True or current is not None):
            if db_backend.is_postgres_conn(db):
                db.execute("SELECT id FROM v2_action_events WHERE owner=? AND id=? FOR UPDATE",
                           (account["owner"], event_id)).fetchone()
            source = action_center.read(db, {"id": event_id}, stamp, owner=account["owner"])["items"][0]
            pending = (source.get("receipt_only") and source["kind"] == "price" and source["code"] == code
                       and (source.get("decision") or {}).get("action") != "skip")
            if pending and source.get("receipt_account") not in (None, aid):
                raise ValueError("该行动已登记在另一个个人账户，请在原账户核对")
        if not pending or status == "revoked":
            raise ValueError("没有可关联的待对账行动")
    version = 0 if current is None else current["version"]
    if type(body.get("version")) is not int or version != body["version"]:
        raise ValueError("自报状态已变化，请刷新后重试")
    quantity = body.get("quantity")
    if quantity is not None and (type(quantity) is not int or not 0 < quantity <= 100000000):
        raise ValueError("自报股数须为正整数")
    price = body.get("price")
    if price is not None and _number(price, 8) <= 0:
        raise ValueError("实际价格须为正数，未知时请留空")
    business = _time(body.get("business_at"), stamp)
    if status != "revoked":
        rule = _rules(db, account["owner"], stamp).get(event_id)
        candidate = dict(code=code, side=side, business_at=business)
        problem = _mismatch(rule, candidate)
        if problem:
            raise ValueError(problem)
        if current and status in ("reported", "partial"):
            used = db.execute(
                """SELECT SUM(quantity) FROM personal_links WHERE account_id=? AND event_id=?
                                  AND retired_at IS NULL""",
                (aid, event_id),
            ).fetchone()[0]
            limit = quantity if quantity is not None else rule["quantity"]
            if used and (
                limit is not None
                and limit < used
                or current["business_at"][:10] != business[:10]
                or current["side"] != side
                or current["code"] != code
            ):
                raise ValueError("更正与现有关联冲突，请先解除关联")
    db.execute(
        """INSERT INTO personal_reports(account_id,event_id,version,code,side,business_at,recorded_at,status,quantity,price,note)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            aid,
            event_id,
            version + 1,
            code,
            side,
            business,
            stamp,
            status,
            quantity,
            None if price is None else str(price),
            _note(body.get("note", "")),
        ),
    )
    if current is not None and (
        status not in ("reported", "partial") or code != current["code"] or side != current["side"]
    ):
        db.execute(
            "UPDATE personal_links SET retired_at=? WHERE account_id=? AND event_id=? AND retired_at IS NULL",
            (stamp, aid, event_id),
        )
    return dict(ok=True, version=version + 1, status=status)


def _match(db, account, op, body, stamp):
    aid = account["id"]
    key = body.get("entry_key")
    if not isinstance(key, str):
        raise ValueError("请提供凭证编号")
    data = book(db, account, stamp)
    entry = next((r for r in data["entries"] if r["entry_key"] == key), None)
    if entry is None:
        raise guanshi.NotFound("凭证不存在或已撤销")
    if op == "revoke":
        if type(body.get("version")) is not int or body["version"] != entry["version"]:
            raise ValueError("凭证已变化，请重新核对")
        reason = _note(body.get("reason"))
        if not reason:
            raise ValueError("撤销需要填写原因")
        _append(
            db, aid, dict(entry, version=entry["version"] + 1), entry["batch_digest"], stamp, "revoked", reason
        )
        return dict(ok=True)
    eid = body.get("event_id")
    if not isinstance(eid, str):
        raise ValueError("请选择自报行动")
    report = next((r for r in data["reports"] if r["event_id"] == eid), None)
    if op == "unlink":
        cur = db.execute(
            "UPDATE personal_links SET retired_at=? WHERE account_id=? AND entry_key=? AND event_id=? AND retired_at IS NULL",
            (stamp, aid, key, eid),
        )
        if not cur.rowcount:
            raise ValueError("原配对已失效")
        return dict(ok=True)
    rule = _rules(db, account["owner"], stamp).get(eid)
    if rule and rule["retired_at"] and rule["retired_at"] <= stamp:
        raise ValueError("计划版本已失效，不能新增配对")
    problem = _mismatch(rule, report, entry)
    if problem:
        raise ValueError(problem)
    if any(link["entry_key"] == key or link["event_id"] == eid for link in data["invalid_links"]):
        raise ValueError("请先解除有冲突的配对")
    limit = report["quantity"] if report["quantity"] is not None else rule["quantity"]
    used = sum(link["quantity"] for link in data["links"] if link["event_id"] == eid)
    qty = body.get("quantity")
    if (
        type(qty) is not int
        or not 0 < qty <= entry["remaining_qty"]
        or limit is not None
        and used + qty > limit
        or report["status"] not in ("reported", "partial")
    ):
        raise ValueError("剩余可关联股数不足，或已撤销自报")
    if any(r["entry_key"] == key and r["event_id"] == eid for r in data["links"]):
        raise ValueError("已有配对，变更请先撤销")

    def share(field):
        total = entry["remaining_" + field]
        return (
            None
            if total is None
            else (total * qty * 2 + entry["remaining_qty"]) // (2 * entry["remaining_qty"])
        )

    db.execute(
        """INSERT INTO personal_links(account_id,entry_key,entry_version,event_id,quantity,amount_fen,fee_fen,created_at,version)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            aid,
            key,
            entry["version"],
            eid,
            qty,
            share("amount_fen"),
            share("fee_fen"),
            stamp,
            account["revision"] + 1,
        ),
    )
    return dict(ok=True)


def _delete(db, account, body, stamp):
    aid = account["id"]
    tables = (
        "personal_inspections",
        "personal_coverage",
        "personal_checkpoints",
        "personal_links",
        "personal_reports",
        "personal_entries",
        "personal_batches",
    )
    counts = {
        table: db.execute(f"SELECT COUNT(*) FROM {table} WHERE account_id=?", (aid,)).fetchone()[0]
        for table in tables
    }
    token = _token(account, "delete", _hash(counts))
    if body.get("dry_run") is True:
        return dict(counts=counts, preview_token=token)
    _require_preview(body, token)
    if body.get("confirm_delete") is not True:
        raise ValueError("需明确确认删除该个人账户的记录")
    for table in tables:
        db.execute(f"DELETE FROM {table} WHERE account_id=?", (aid,))
    db.execute("DELETE FROM personal_accounts WHERE id=?", (aid,))
    receipt = secrets.token_hex(16)
    db.execute(
        "INSERT INTO personal_deletions(receipt_id,owner,deleted_at,counts_json) VALUES(?,?,?,?)",
        (receipt, account["owner"], stamp, json.dumps(counts)),
    )
    return dict(receipt_id=receipt, deleted_at=stamp, counts=counts)


def _export(data):
    buf = io.StringIO()
    writer = csv.writer(buf)
    fields = (
        "record_type",
        "entry_key",
        "event_id",
        "version",
        "kind",
        "code",
        "business_at",
        "recorded_at",
        "status",
        "side",
        "quantity",
        "price",
        "amount_fen",
        "fee_fen",
        "net_cash_fen",
        "reason",
        "note",
        "start_at",
        "end_at",
        "difference_fen",
        "source_ids",
        "batch_digest",
        "balance_at",
        "balance_fen",
        "problem",
        "id",
        "enabled",
        "allow_query",
        "scope",
        "revision",
        "as_at",
        "source",
        "cash_fen",
        "positions_json",
        "differences",
        "target",
    )
    writer.writerow(fields)
    for group in (
        "history",
        "report_history",
        "links",
        "invalid_links",
        "checkpoint_history",
        "issues",
        "coverage_history",
        "balance_intervals",
        "batches",
    ):
        for item in data["summary"][group] if group == "balance_intervals" else data[group]:
            row = dict(record_type=group, **item)
            if group == "batches":
                row["batch_digest"] = item["digest"]
            values = []
            for key in fields:
                value = row.get(key)
                if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
                values.append(value)
            writer.writerow(values)
    return dict(csv=buf.getvalue())


def dispatch(db, method, op, params, stamp, user):
    owner = action_center.workspace(db, user)
    if op == "accounts" and method == "GET":
        if not db_backend.has_table(db, "personal_accounts", current_schema_only=True):
            return dict(accounts=[])
        return dict(
            accounts=[
                dict(r)
                for r in db.execute(
                    "SELECT id,alias,created_at FROM personal_accounts WHERE owner=? ORDER BY created_at,alias",
                    (owner,),
                )
            ]
        )
    if op == "accounts" and method == "POST":
        alias = _note(params.get("alias"), 32)
        if not alias:
            raise ValueError("请填写个人账户别名，不要使用券商账号")
        account = dict(id=secrets.token_hex(16), alias=alias, created_at=stamp)
        with db_backend.transaction(db):
            _ensure(db)
            cur = db.execute(
                """INSERT INTO personal_accounts(id,owner,alias,created_at) VALUES(?,?,?,?)
                              ON CONFLICT(owner,alias) DO NOTHING""",
                (account["id"], owner, alias, stamp),
            )
            if not cur.rowcount:
                raise ValueError("已有相同别名的账户")
        return dict(account=account)
    if not db_backend.has_table(db, "personal_accounts", current_schema_only=True):
        raise guanshi.NotFound("个人账户不存在")
    if method == "GET" and op in ("book", "export"):
        cutoff = _time(params["as_of"], stamp) if "as_of" in params else stamp
        if len(cutoff) == 10:
            cutoff = min(stamp, cutoff + " 23:59:59")
        with db_backend.read_snapshot(db):
            data = book(db, _account(db, owner, params.get("account_id")), cutoff)
        return data if op == "book" else _export(data)
    if method != "POST" or op not in (
        "preview",
        "confirm",
        "report",
        "link",
        "unlink",
        "revoke",
        "delete",
        "checkpoint",
        "coverage",
    ):
        raise guanshi.NotFound("未知个人记录操作")
    preview = op == "preview" or op == "delete" and params.get("dry_run") is True
    with db_backend.read_snapshot(db) if preview else db_backend.transaction(db):
        account = _account(db, owner, params.get("account_id"), lock=not preview)
        if not preview:
            _ensure(db)
        if "account_revision" in params and (
            type(params["account_revision"]) is not int or params["account_revision"] != account["revision"]
        ):
            raise ValueError("账户或凭证版本已变化，请刷新后重试")
        if op == "preview":
            return _preview(db, account, params, stamp)
        if op == "delete":
            return _delete(db, account, params, stamp)
        if op == "coverage":
            result = personal_checks.authorize(db, account, params, stamp)
        elif op == "checkpoint":
            result = personal_checks.checkpoint(db, account, params, stamp)
            if result.get("duplicate"):
                return result
        elif op == "confirm":
            result = _confirm(db, account, params, stamp)
            if result.get("duplicate") is True:
                return result
        elif op == "report":
            result = _report(db, account, params, stamp)
        else:
            result = _match(db, account, op, params, stamp)
        db.execute("UPDATE personal_accounts SET revision=revision+1 WHERE id=?", (account["id"],))
        return result
