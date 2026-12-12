"""个人盘后核账。快照仅用于比较，不参与成本和成交重放。"""

from collections import Counter, defaultdict
from itertools import groupby
import json
import secrets

import market_feed


def checkpoint(db, account, body, stamp):
    from personal_records import _hash, _note, _number, _time

    aid = account["id"]
    at = _time(body.get("as_at"), stamp)
    source = _note(body.get("source"), 48)
    scope = body.get("scope")
    positions = body.get("positions")
    rev = body.get("revision")
    if (
        len(at) != 19
        or not source
        or scope not in ("partial", "full")
        or type(rev) is not int
        or rev < 0
        or not isinstance(positions, dict)
        or len(positions) > 500
    ):
        raise ValueError("请填写核对时点、来源、版本与清单范围")
    rows = {}
    for code, qty in positions.items():
        symbol = market_feed.normalize_symbol(code)
        if type(qty) is not int or not 0 <= qty <= 100000000 or symbol in rows:
            raise ValueError("股数应为非负整数，证券不能重复")
        rows[symbol] = qty
    raw = body.get("cash")
    cash = None if raw in ("", None) else int(_number(raw, 2, True) * 100)
    if cash is None and not rows and scope == "partial":
        raise ValueError("请提供余额或持仓，空仓须明确选择完整清单")
    digest = _hash(at, scope, source, cash, rows)
    cid = body.get("id")
    if rev:
        if not isinstance(cid, str):
            raise ValueError("请选择原核对凭证")
        prev = db.execute(
            """SELECT * FROM personal_checkpoints WHERE account_id=? AND id=?
                                ORDER BY revision DESC LIMIT 1""",
            (aid, cid),
        ).fetchone()
        if not prev or (
            prev["revision"] != rev and (prev["revision"] != rev + 1 or prev["source_digest"] != digest)
        ):
            raise ValueError("核对凭证已变化，请重新核实")
        if prev["source_digest"] == digest:
            return dict(id=cid, revision=prev["revision"], duplicate=True)
    else:
        if cid is not None:
            raise ValueError("更正需要原件版本")
        prev = db.execute(
            """SELECT id,revision FROM personal_checkpoints c WHERE account_id=? AND source_digest=?
                AND NOT EXISTS (SELECT 1 FROM personal_checkpoints n WHERE n.account_id=c.account_id
                                AND n.id=c.id AND n.revision>c.revision)""",
            (aid, digest),
        ).fetchone()
        if prev:
            return dict(id=prev[0], revision=prev[1], duplicate=True)
        cid = secrets.token_hex(16)
    db.execute(
        """INSERT INTO personal_checkpoints(account_id,id,revision,scope,as_at,recorded_at,source,source_digest,cash_fen,positions_json)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (aid, cid, rev + 1, scope, at, stamp, source, digest, cash, json.dumps(rows, sort_keys=True)),
    )
    return dict(id=cid, revision=rev + 1)


def compare(entries, history, summary):
    latest = {r["id"]: r for r in history}
    checks = sorted(latest.values(), key=lambda r: (r["as_at"], r["id"]))
    amounts = Counter()
    unknown = set()
    cursor = 0
    for at, group in groupby(checks, key=lambda c: c["as_at"]):
        same = list(group)
        while cursor < len(entries) and entries[cursor]["business_at"] <= at:
            r = entries[cursor]
            cursor += 1
            code = r["code"]
            if r["kind"] not in ("trade", "bonus", "snapshot"):
                continue
            if r.get("problem"):
                unknown.add(code)
            elif r["kind"] == "snapshot":
                amounts[code] = r["quantity"]
            else:
                amounts[code] += r["quantity"] * (-1 if r["side"] == "sell" else 1)
                if amounts[code] < 0:
                    unknown.add(code)
        codes = set(amounts) | unknown
        for c in same:
            c["positions"] = json.loads(c["positions_json"])
            codes.update(c["positions"])
        seen = defaultdict(set)
        for c in same:
            given = dict.fromkeys(codes, 0) if c["scope"] == "full" else {}
            given.update(c["positions"])
            diff = {}
            for code, qty in sorted(given.items()):
                seen[code].add(qty)
                diff[code] = None if code in unknown else qty - amounts[code]
                if diff[code] != 0:
                    label = "待核" if diff[code] is None else f"{diff[code]:+d} 股"
                    summary["gaps"].append(f"{at} {code} 券商与凭证数量差 {label}")
            c["differences"] = diff
        for c in same:
            c["conflicts"] = [code for code in c["differences"] if len(seen[code]) > 1]
            if c["conflicts"]:
                summary["gaps"].append(f"{at} 同一时点持仓冲突")
    if any(c["conflicts"] or any(n != 0 for n in c["differences"].values()) for c in checks):
        summary["realized_pnl_fen"] = None
    return checks


def issues(book, rules):
    account = book["account"]
    items = []

    def add(kind, reason, target, event_id=None):
        items.append(
            dict(
                kind=kind,
                reason=reason,
                target=target,
                event_id=event_id,
                account_id=account["id"],
                alias=account["alias"],
            )
        )

    reports = {r["event_id"]: r for r in book["reports"]}
    linked = defaultdict(list)
    for link in book["links"]:
        linked[link["event_id"]].append(link)
    bad = {r["event_id"] for r in book["invalid_links"]}
    for e in book["pending"]:
        eid = e["id"]
        r = reports.get(eid)
        rule = rules.get(eid)
        qty = sum(link["quantity"] for link in linked[eid])
        size = r["quantity"] if r and r["quantity"] is not None else rule and rule["quantity"]
        if eid in bad:
            add("来源冲突", "先解除冲突关联，再核对原件", "pr-entries", eid)
        elif not qty:
            add(
                "待补凭证",
                f"{e['code'] or '行动'} · 登记自报并关联交割单",
                "pr-entries" if r else "pr-reports",
                eid,
            )
        elif (
            not size
            or qty != size
            or not rule["code"]
            or rule["quality"] != "verified"
            or rule["quantity"] is not None
            and size != rule["quantity"]
            or (rule["evidence_ref"].startswith("plan:") and not rule["plan_id"])
            or any(link["fee_fen"] is None or link["amount_fen"] is None for link in linked[eid])
        ):
            add(
                "部分匹配",
                f"{e['code'] or '行动'} · 已配 {qty} / {size or '未知'} 股，核对数量和费用",
                "pr-entries",
                eid,
            )
    for key, reason in book["conflicts"].items():
        add("来源冲突", reason, key)
    summary = book["summary"]
    for span in summary["balance_intervals"]:
        if span["status"] in ("difference", "missing"):
            n = span["difference_fen"]
            label = "现金未知" if n is None else f"{n:+d} 分"
            add("现金差异", span["end_at"] + " · " + label, span["source_ids"][-1])
    for at in summary["balance_conflicts"]:
        source = next(
            (c["id"] for c in book["checkpoints"] if c["as_at"] == at and c["cash_fen"] is not None),
            "pr-versions",
        )
        add("来源冲突", at + " · 核对同一时点的余额", source)
    for c in book["checkpoints"]:
        for code, n in c["differences"].items():
            if code in c["conflicts"]:
                add("来源冲突", code + " · 同一时点持仓不一致", c["id"])
            elif n != 0:
                add("证券数量差异", code + (" 数量待核" if n is None else f" {n:+d} 股"), c["id"])
    return items


def authorize(db, account, body, stamp):
    enabled, online, version = body.get("enabled"), body.get("allow_query"), body.get("version")
    if (
        type(enabled) is not bool
        or type(online) is not bool
        or type(version) is not int
        or online
        and not enabled
    ):
        raise ValueError("请明确选择账户检查和代码查询范围")
    aid = account["id"]
    previous = db.execute("SELECT MAX(version) FROM personal_coverage WHERE account_id=?", (aid,)).fetchone()[0]
    if version != (previous or 0):
        raise ValueError("个人检查授权已变更，请重新核对")
    db.execute(
        """INSERT INTO personal_coverage(account_id,version,enabled,allow_query,recorded_at)
                   VALUES(?,?,?,?,?)""",
        (aid, version + 1, int(enabled), int(online), stamp),
    )
    return dict(version=version + 1, enabled=enabled, allow_query=online)


def _expected_day(db, stamp):
    from datetime import date, timedelta
    import workbench_v2 as w

    day = date.fromisoformat(stamp[:10])
    if stamp[11:] < "15:00:00":
        day -= timedelta(days=1)
    calendar = w._load_db_calendar_state(db, (day - timedelta(days=30)).isoformat())
    for _ in range(30):
        opened, confirmed = w._classify_calendar_day(day, *calendar)
        if not confirmed:
            return None
        if opened:
            return day.isoformat()
        day -= timedelta(days=1)
    return None


def coverage(db, books, stamp):
    selected = [b for b in books if b["coverage"]["enabled"]]
    expected = _expected_day(db, stamp) if selected else None
    accounts = []
    for book in selected:
        consent = book["coverage"]
        account = book["account"]
        checks = {}
        for c in book["checkpoints"]:
            for code in c["differences"]:
                checks[code] = c
        changed = {}
        for r in book["entries"]:
            if r["kind"] in ("trade", "snapshot", "bonus"):
                changed[r["code"]] = r["business_at"]
        unresolved = {r["event_id"] for r in book["issues"] if r.get("event_id")}
        sales = {r["code"] for r in book["reports"] if r["event_id"] in unresolved and r["side"] == "sell"}
        holdings = {p["code"] for p in book["summary"]["positions"] if p["quantity"] > 0}
        holdings.update(book["summary"].get("pending_codes", []))
        holdings.update(
            code
            for code, c in checks.items()
            if c["differences"][code] != 0 and c["as_at"] >= changed.get(code, "")
        )
        items = []
        for code in sorted(holdings):
            c = checks.get(code)
            problem = None
            if not c:
                problem = "缺持仓核对证据"
            elif c["differences"][code] != 0 or code in c["conflicts"]:
                problem = "数量或来源冲突"
            elif code in sales:
                problem = "卖出待核"
            elif not expected or c["as_at"] < expected + " 15:00:00" or c["as_at"] < changed.get(code, ""):
                problem = "持仓核对过期或日历待核"
            items.append(dict(code=code, as_at=c["as_at"] if c else None, problem=problem, events=[]))
        accounts.append(
            dict(
                id=account["id"],
                alias=account["alias"],
                revision=account["revision"],
                version=consent["version"],
                allow_query=bool(consent["allow_query"]),
                items=items,
            )
        )
    return dict(accounts=accounts, expected_day=expected)


def totals(scope):
    codes = {i["code"] for a in scope["accounts"] for i in a["items"]}
    missing = {i["code"] for a in scope["accounts"] for i in a["items"] if i["problem"]}
    scope.update(total=len(codes), verified=len(codes - missing))
    return scope


def save_inspections(db, scope, stamp):
    # 查询期间账户、核对证据或授权有变时放弃旧结果。专属来源从不入外发队列。
    import db_backend

    if not scope["accounts"]:
        return
    lock = " FOR UPDATE" if db_backend.is_postgres_conn(db) else ""
    revisions = dict(
        db.execute(
            "SELECT id,revision FROM personal_accounts WHERE owner=? ORDER BY id" + lock, (scope["owner"],)
        )
    )
    values = []
    for a in scope["accounts"]:
        if revisions.get(a["id"]) == a["revision"]:
            values.append(
                (
                    a["id"],
                    a["version"],
                    stamp,
                    scope["expected_day"],
                    json.dumps(a["items"], ensure_ascii=False),
                )
            )
    if values:
        db.executemany(
            """INSERT INTO personal_inspections(account_id,version,checked_at,expected_day,items_json)
                       VALUES(?,?,?,?,?) ON CONFLICT(account_id,version,checked_at) DO NOTHING""",
            values,
        )


def latest(db, books, stamp):
    scope = coverage(db, books, stamp)
    if not scope["accounts"]:
        return totals(scope)
    owner = books[0]["account"]["owner"]
    saved = {}
    for r in db.execute(
        """SELECT i.* FROM personal_inspections i JOIN personal_accounts a ON a.id=i.account_id
            WHERE a.owner=? AND i.checked_at<=? AND NOT EXISTS (
                SELECT 1 FROM personal_inspections n WHERE n.account_id=i.account_id AND n.version=i.version
                AND n.checked_at>i.checked_at AND n.checked_at<=?)""",
        (owner, stamp, stamp),
    ):
        saved[(r["account_id"], r["version"])] = r
    for account in scope["accounts"]:
        row = saved.get((account["id"], account["version"]))
        account["checked_at"] = row["checked_at"] if row else None
        previous = {i["code"]: i for i in json.loads(row["items_json"])} if row else {}
        for item in account["items"]:
            old = previous.get(item["code"])
            if item["problem"]:
                continue
            if old and old["as_at"] == item["as_at"] and row["expected_day"] == scope["expected_day"]:
                item.update(old)
            else:
                item["problem"] = "等待下次检查"
    return totals(scope)
