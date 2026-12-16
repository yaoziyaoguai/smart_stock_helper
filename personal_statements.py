"""离线解析人民币交割单。只返回白名单字段及摘要，不接触账户、行情或模拟费率。"""

import csv
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import re

import market_feed


VERSION = "cn-statement-v1"
_COLUMNS = {
    "日期": "date",
    "成交日期": "date",
    "交易日期": "date",
    "发生日期": "date",
    "时间": "time",
    "成交时间": "time",
    "方向": "direction",
    "买卖方向": "direction",
    "业务名称": "direction",
    "市场": "market",
    "交易市场": "market",
    "证券代码": "code",
    "股票代码": "code",
    "代码": "code",
    "委托编号": "order_ref",
    "委托号": "order_ref",
    "合同编号": "order_ref",
    "成交编号": "trade_ref",
    "成交号": "trade_ref",
    "流水号": "trade_ref",
    "股数": "quantity",
    "成交数量": "quantity",
    "数量": "quantity",
    "成交价": "price",
    "成交价格": "price",
    "价格": "price",
    "成交额": "amount",
    "成交金额": "amount",
    "金额": "amount",
    "佣金": "commission",
    "过户费": "transfer",
    "印花税": "stamp",
    "其他费用": "other",
    "费用合计": "fee",
    "总费用": "fee",
    "净发生额": "net",
    "发生金额": "net",
}
_MARKETS = {
    "沪": "sh",
    "沪A": "sh",
    "沪市": "sh",
    "上海": "sh",
    "上交所": "sh",
    "SH": "sh",
    "深": "sz",
    "深A": "sz",
    "深市": "sz",
    "深圳": "sz",
    "深交所": "sz",
    "SZ": "sz",
    "京": "bj",
    "京A": "bj",
    "京市": "bj",
    "北市": "bj",
    "北A": "bj",
    "北京": "bj",
    "北交所": "bj",
    "BJ": "bj",
}
_FEES = ("commission", "transfer", "stamp", "other")
_DIRECTIONS = {
    "买入": "buy",
    "卖出": "sell",
    "证券买入": "buy",
    "证券卖出": "sell",
    "合计": "total",
    "送转": "bonus",
    "分红": "dividend",
    "补税": "tax",
    "入金": "deposit",
    "出金": "withdrawal",
    "红利入账": "dividend",
    "股息红利税补缴": "tax",
    "银证转入": "deposit",
    "银证转出": "withdrawal",
}


def _hash(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _fingerprint(row: dict) -> str:
    facts = {k: v for k, v in row.items() if k != "line"}
    if facts["price"] is not None:
        facts["price"] = format(Decimal(facts["price"]).normalize(), "f")
    return _hash(facts)


def _number(text: str) -> Decimal:
    if not re.fullmatch(r"[+-]?(?:[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4})(?:\.[0-9]{1,12})?", text):
        raise ValueError("请提供十进制数，不能包含公式或科学计数法")
    return Decimal(text.replace(",", ""))


def _fen(text: str, *, signed=False) -> int | None:
    if not text:
        return None
    fen = _number(text) * 100
    if int(fen) != fen or (not signed and fen < 0):
        raise ValueError("金额或费用须为整分，只有净发生额可带负号")
    return int(fen)


def _business_at(day: str, time: str) -> str:
    try:
        day = date.fromisoformat(day.replace("/", "-")).isoformat()
        if not time:
            return day
        clock = datetime.strptime(time, "%H:%M:%S" if ":" in time else "%H%M%S")
    except ValueError:
        raise ValueError("日期或时间无效，日期用 YYYY-MM-DD，时间用 HH:MM:SS") from None
    return f"{day} {clock:%H:%M:%S}"


def _symbol(text, market):
    if re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", text, re.I):
        text = text[7:] + "." + text[:6]
    try:
        code = market_feed.normalize_symbol(text)
    except ValueError:
        raise ValueError("请核对六位证券代码，保留前导零") from None
    if market and _MARKETS.get(market.upper()) != code[:2]:
        raise ValueError("市场无法识别或与证券代码不符")
    return code


def _reference(text):
    return None if text in ("", "-", "--", "无", "无编号") else _hash(text)


def _cash(row, side):
    gross = row["amount_fen"] * (1 if side == "sell" else -1)
    fee, net = row["fee_fen"], row["net_cash_fen"]
    if net is not None:
        if fee is None:
            fee = gross - net
        if fee < 0 or gross - fee != net:
            raise ValueError("净发生额与买卖方向、成交额或费用不符")
    if fee is not None:
        if fee < sum(v for v in row["fees"].values() if v is not None):
            raise ValueError("已知费用分项超过实际总费")
        row.update(fee_fen=fee, net_cash_fen=gross - fee)


def check_cash(row):
    amount, net, fee = row["amount_fen"], row["net_cash_fen"], row["fee_fen"]
    sign = 1 if row["kind"] in ("deposit", "dividend") else -1
    if net is None or sign * net <= 0:
        raise ValueError("资金方向或净发生额待核")
    parts = sum(v for v in row["fees"].values() if v is not None)
    implied = sign * amount - net if amount is not None else None
    if ((implied is not None and (implied < parts or fee is not None and fee != implied))
            or (fee is not None and fee < parts)):
        raise ValueError(f"金额 {amount} 分与净发生额 {net} 分不符，隐含费用 {implied} 分，请核对费用及税前税后口径")
    return implied if fee is None and implied else None


def _parse_row(fields: dict, line: int) -> dict:
    direction = _DIRECTIONS.get(fields["direction"])
    if direction is None:
        raise ValueError("方向无效，请对照交割单示例核对买卖、分红、补税或资金方向")
    moment = _business_at(fields["date"], fields.get("time", ""))
    code = None
    if fields.get("code") or direction not in ("deposit", "withdrawal"):
        code = _symbol(fields.get("code", ""), fields.get("market", ""))
    order = _reference(fields.get("order_ref", ""))
    trade = _reference(fields.get("trade_ref", ""))
    market = code[:2] if code is not None else "cash"
    identity = None if trade is None else _hash([moment[:10], market, order, trade])
    qty = None
    if fields.get("quantity"):
        n = _number(fields["quantity"])
        if int(n) != n or n <= 0:
            raise ValueError("股数须为正整数")
        qty = int(n)
    fees = {name: _fen(fields.get(name, "")) for name in _FEES}
    fee = _fen(fields.get("fee", ""))
    if None not in fees.values():
        if fee is not None and sum(fees.values()) != fee:
            raise ValueError("费用分项与费用合计不符")
        fee = sum(fees.values())
    row = dict(
        line=line,
        business_at=moment,
        code=code,
        order_ref=order,
        trade_ref=trade,
        identity=identity,
        quantity=qty,
        amount_fen=_fen(fields.get("amount", "")),
        fee_fen=fee,
        net_cash_fen=_fen(fields.get("net", ""), signed=True),
        fees=fees,
    )
    if direction == "total":
        if order is None:
            raise ValueError("费用合计必须有对应的委托编号")
        return dict(row, kind="total")
    if direction == "bonus":
        if qty is None or any(
            v not in (None, 0) for v in (row["amount_fen"], row["net_cash_fen"], fee, *fees.values())
        ):
            raise ValueError("送转须列新增股数，现金红利或补税请另列")
        return dict(row, kind=direction, side=None, price=None, net_cash_fen=0)
    if direction in ("deposit", "withdrawal", "dividend", "tax"):
        sign = 1 if direction in ("deposit", "dividend") else -1
        amount, net = row["amount_fen"], row["net_cash_fen"]
        if net is None and amount is None:
            raise ValueError("缺少资金发生额")
        if net is None:
            net = sign * amount - (0 if fee is None else fee)
        if sign * net <= 0 or qty is not None:
            raise ValueError("请核对资金方向、净发生额，股数变动请另列")
        row.update(kind=direction, side=None, price=None, net_cash_fen=net)
        check_cash(row)
        return row
    if qty is None or not fields.get("price") or row["amount_fen"] is None:
        raise ValueError("成交缺少股数、成交价或成交额")
    price = _number(fields["price"])
    if (
        price <= 0
        or row["amount_fen"] <= 0
        or (price * qty * 100).to_integral_value(rounding=ROUND_HALF_UP) != row["amount_fen"]
    ):
        raise ValueError("成交价、股数与成交额不符。若为舍入后的汇总均价，请改用券商分笔明细，保留原始成交额")
    row.update(kind="trade", side=direction, price=format(price, "f"))
    _cash(row, direction)
    return row


def _share_fees(total: dict, details: list[dict]) -> None:
    # 同一可信成交键只能分一次费用，原始行仍全部交给预览分类；无编号行不做此推断。
    indexed, trades, repeats = {}, [], []
    for detail in details:
        identity = detail["identity"]
        if identity is None:
            trades.append(detail)
        elif identity not in indexed:
            indexed[identity] = detail
            trades.append(detail)
        elif _fingerprint(indexed[identity]) == _fingerprint(detail):
            repeats.append((indexed[identity], detail))
        else:
            raise ValueError("同一委托内成交编号冲突，不能分摊费用")
    if len({r["side"] for r in trades}) != 1:
        raise ValueError("合计与成交明细无法唯一对应")
    amount = sum(t["amount_fen"] for t in trades)
    if total["amount_fen"] is not None and total["amount_fen"] != amount:
        raise ValueError("合计成交额与明细不符")
    if total["quantity"] is not None and total["quantity"] != sum(t["quantity"] for t in trades):
        raise ValueError("合计股数与明细不符")
    total["amount_fen"] = amount
    _cash(total, trades[0]["side"])
    if total["fee_fen"] is None:
        raise ValueError("缺少可核对的整单费用")
    unknown = [t for t in trades if t["fee_fen"] is None]
    left = total["fee_fen"] - sum(t["fee_fen"] for t in trades if t["fee_fen"] is not None)
    if left < 0 or (not unknown and left):
        raise ValueError("整单费用与分笔费用不符")
    # 已列明的分笔实费不再分配。其余按成交金额比例，余数大的先分一分，同余按成交键稳定排序。
    weight = sum(t["amount_fen"] for t in unknown)
    allocations = []
    for trade in unknown:
        floor, rem = divmod(left * trade["amount_fen"], weight)
        allocations.append((rem, trade, floor))
    allocations.sort(key=lambda a: (-a[0], a[1]["business_at"], _fingerprint(a[1])))
    cents = left - sum(a[2] for a in allocations)
    for index, (_, trade, floor) in enumerate(allocations):
        trade["fee_fen"] = floor + int(index < cents)
        _cash(trade, trade["side"])
    for original, duplicate in repeats:
        duplicate.update(fee_fen=original["fee_fen"], net_cash_fen=original["net_cash_fen"])


def _decode(raw_text: str | bytes) -> str:
    if isinstance(raw_text, str):
        return raw_text.removeprefix("﻿")
    if not isinstance(raw_text, bytes):
        raise ValueError("请提供 CSV 或 TSV 文本")
    try:
        return raw_text.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw_text.decode("gb18030")
        except UnicodeDecodeError:
            raise ValueError("仅支持 UTF-8 或 GB18030 编码") from None


def _read_rows(text: str, mapping: dict, errors: list) -> list[dict]:
    lines = text.splitlines()
    if not lines:
        raise ValueError("请提供交割单表头和明细")
    reader = csv.reader(lines, delimiter="\t" if "\t" in lines[0] else ",", strict=True)
    header = [s.strip() for s in next(reader)]
    for column in header:
        if column not in _COLUMNS:
            continue
        field = _COLUMNS[column]
        if field in mapping.values():
            raise ValueError("表头存在重复或冲突列")
        mapping[column] = field
    if not {"date", "direction"}.issubset(mapping.values()):
        raise ValueError("必须有日期、方向列")

    rows, groups, totals = [], {}, {}
    try:
        for values in reader:
            if not any(v.strip() for v in values):
                continue
            line = reader.line_num
            if len(values) != len(header):
                errors.append(dict(line=line, reason="列数与表头不一致"))
                continue
            fields = {mapping[k]: v.strip() for k, v in zip(header, values, strict=True) if k in mapping}
            try:
                row = _parse_row(fields, line)
                key = (row["business_at"][:10], row["code"], row["order_ref"])
                if row["kind"] == "total":
                    if key in totals:
                        raise ValueError("同一委托出现多条合计，请核实")
                    totals[key] = row
                else:
                    rows.append(row)
                    if row["kind"] == "trade":
                        groups.setdefault(key, []).append(row)
            except ValueError as exc:
                errors.append(dict(line=line, reason=str(exc)))
    except csv.Error:
        errors.append(dict(line=reader.line_num, reason="请检查分隔符、引号和列长度"))
    for key, total in totals.items():
        try:
            if key not in groups:
                raise ValueError("合计缺少同日同证券同委托的成交明细")
            _share_fees(total, groups[key])
        except ValueError as exc:
            errors.append(dict(line=total["line"], reason=str(exc)))
    if not rows and not errors:
        raise ValueError("没有交割单明细")
    return rows


def parse(raw_text: str | bytes) -> dict:
    """输出可预览的合法行；errors 非空时调用方必须拒绝整批记账。"""
    rows, errors, mapping = [], [], {}
    try:
        rows = _read_rows(_decode(raw_text), mapping, errors)
    except csv.Error:
        errors.append(dict(line=1, reason="请检查表头格式"))
    except ValueError as exc:
        errors.append(dict(line=1, reason=str(exc)))
    for row in rows:
        row["fingerprint"] = _fingerprint(row)
    # 保留无编号同秒成交的重数。文件顺序、编码和额外身份列不属于交易事实。
    digest = _hash([VERSION, sorted(r["fingerprint"] for r in rows), sorted(e["reason"] for e in errors)])
    return dict(rows=rows, errors=errors, mapping=mapping, version=VERSION, digest=digest)
