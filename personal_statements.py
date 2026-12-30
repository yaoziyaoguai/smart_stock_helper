"""离线解析人民币交割单。只返回白名单字段及摘要，不接触账户、行情或模拟费率。"""

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
import hashlib
from html.parser import HTMLParser
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile

import market_feed


VERSION = "cn-statement-v2"
_COLUMNS = {
    "日期": "date",
    "成交日期": "date",
    "交易日期": "date",
    "发生日期": "date",
    "交收日期": "date",
    "时间": "time",
    "成交时间": "time",
    "委托时间": "time",
    "方向": "direction",
    "买卖方向": "direction",
    "业务名称": "direction",
    "市场": "market",
    "交易市场": "market",
    "股东市场": "market",
    "板块": "market",
    "证券代码": "code",
    "股票代码": "code",
    "代码": "code",
    "商品代码": "code",
    "委托编号": "order_ref",
    "委托号": "order_ref",
    "合同编号": "order_ref",
    "报单编号": "order_ref",
    "成交编号": "trade_ref",
    "成交号": "trade_ref",
    "流水号": "trade_ref",
    "交割编号": "trade_ref",
    "股数": "quantity",
    "成交数量": "quantity",
    "数量": "quantity",
    "发生数量": "quantity",
    "成交股数": "quantity",
    "变动数量": "quantity",
    "成交价": "price",
    "成交价格": "price",
    "价格": "price",
    "成交均价": "price",
    "均价": "price",
    "成交额": "amount",
    "成交金额": "amount",
    "金额": "amount",
    "佣金": "commission",
    "手续费": "commission",
    "净佣金": "commission",
    "佣金净额": "commission",
    "过户费": "transfer",
    "印花税": "stamp",
    "其他费用": "other",
    "其他杂费": "other",
    "规费": "reg_fee",
    "经手费": "handling",
    "证管费": "regulation",
    "费用合计": "fee",
    "总费用": "fee",
    "税费合计": "fee",
    "净发生额": "net",
    "发生金额": "net",
    "清算金额": "net",
    "交收金额": "net",
    "实收付": "net",
    "资金发生数": "net",
}
# 次级别名列：仅当主表头未命中对应目标字段时补充映射，避免真实券商同时导出「业务名称+摘要」时误报冲突。
_SECONDARY_COLUMNS = {
    "摘要": "direction",
    "业务摘要": "direction",
    "操作": "direction",
    "买卖标志": "direction",
    "委托类别": "direction",
    "业务类型": "direction",
}
_MARKETS = {
    "沪": "sh",
    "沪A": "sh",
    "沪市": "sh",
    "沪市A股": "sh",
    "上海": "sh",
    "上海A股": "sh",
    "上交所": "sh",
    "科创板": "sh",
    "沪市科创板": "sh",
    "上海科创板": "sh",
    "SH": "sh",
    "SSE": "sh",
    "深": "sz",
    "深A": "sz",
    "深市": "sz",
    "深市A股": "sz",
    "深圳": "sz",
    "深圳A股": "sz",
    "深交所": "sz",
    "创业板": "sz",
    "深市创业板": "sz",
    "深圳创业板": "sz",
    "SZ": "sz",
    "SZSE": "sz",
    "京": "bj",
    "京A": "bj",
    "京市": "bj",
    "北市": "bj",
    "北A": "bj",
    "北京": "bj",
    "北京A股": "bj",
    "北交所": "bj",
    "北证": "bj",
    "北证A股": "bj",
    "股转": "bj",
    "股转A": "bj",
    "BJ": "bj",
    "BSE": "bj",
}
_BASE_FEES = ("commission", "transfer", "stamp")
_EXTRA_FEE_COLS = ("other", "reg_fee", "handling", "regulation")
_FEES = ("commission", "transfer", "stamp", "other")
_DIRECTIONS = {
    "买入": "buy",
    "卖出": "sell",
    "证券买入": "buy",
    "证券卖出": "sell",
    "普通买入": "buy",
    "普通卖出": "sell",
    "限价买入": "buy",
    "限价卖出": "sell",
    "市价买入": "buy",
    "市价卖出": "sell",
    "合计": "total",
    "送转": "bonus",
    "红股入账": "bonus",
    "股份转增": "bonus",
    "送股入账": "bonus",
    "转增股入账": "bonus",
    "红股派发": "bonus",
    "分红": "dividend",
    "红利入账": "dividend",
    "股息入账": "dividend",
    "现金红利": "dividend",
    "红利发放": "dividend",
    "派息": "dividend",
    "补税": "tax",
    "股息红利税补缴": "tax",
    "差异化红利税": "tax",
    "红利税补缴": "tax",
    "股息红利税": "tax",
    "入金": "deposit",
    "出金": "withdrawal",
    "银证转入": "deposit",
    "银证转出": "withdrawal",
    "银行转证券": "deposit",
    "证券转银行": "withdrawal",
    "银证入金": "deposit",
    "银证出金": "withdrawal",
}
# 上班族券商月度账单常见非股票现金管理/逆回购/打新配号流水：自动跳过并透明留痕，不阻断整月股票与分红入账。
_IGNORED_DIRECTIONS = frozenset({
    "质押回购拆出",
    "质押回购到期",
    "拆出质押购回",
    "质押购回",
    "国债逆回购",
    "逆回购",
    "逆回购拆出",
    "逆回购到期",
    "报价回购",
    "报价回购到期",
    "基金申购",
    "基金赎回",
    "货币基金申购",
    "货币基金赎回",
    "天添利申购",
    "天添利赎回",
    "天天发",
    "金自来",
    "现金宝",
    "现金宝申购",
    "现金宝赎回",
    "保证金理财",
    "理财申购",
    "理财赎回",
    "利息归本",
    "批量利息归本",
    "结息",
    "活期结息",
    "新股申购",
    "市值申购",
    "申购配号",
    "配号",
    "放弃认购",
    "撤单",
})
_IGNORED_DIRECTION_KEYWORDS = (
    "逆回购",
    "质押回购",
    "报价回购",
    "拆出质押",
    "质押购回",
    "天添利",
    "天天发",
    "现金宝",
    "保证金理财",
    "货币基金",
    "新股申购",
    "申购配号",
    "中签摇号",
    "市值申购",
    "利息归本",
    "活期结息",
)


def _is_ignored_direction(raw_dir: str) -> bool:
    s = (raw_dir or "").strip()
    if not s:
        return False
    if s in _IGNORED_DIRECTIONS:
        return True
    if any(b in s for b in ("股票", "证券买", "证券卖", "红利", "分红", "派息", "送股", "转增", "补税", "银证")):
        return False
    return any(k in s for k in _IGNORED_DIRECTION_KEYWORDS)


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


def _unwrap_excel_text(text: str) -> str:
    """仅剥离券商导出防丢前导零的严格引号字面量 ="000001"，绝不放行裸公式 =000001 或 =SUM(...)。"""
    s = text.strip()
    m = re.fullmatch(r'="([^"=\r\n]{1,32})"', s)
    if m:
        return m.group(1).strip()
    return s


def _norm_market_name(market: str) -> str:
    s = _unwrap_excel_text(market).translate(str.maketrans("ＡＢａｂ", "ABab"))
    return re.sub(r"[\s\u3000]+", "", s).upper()


def _business_at(day: str, time: str) -> str:
    day = _unwrap_excel_text(day).replace(".", "-").replace("/", "-")
    time = _unwrap_excel_text(time)
    if not time and " " in day:
        parts = day.split(None, 1)
        if len(parts) == 2:
            day, time = parts[0], parts[1]
    try:
        day = date.fromisoformat(day).isoformat()
        if not time:
            return day
        if ":" not in time and time.isdigit() and len(time) == 5:
            time = "0" + time
        clock = datetime.strptime(time, "%H:%M:%S" if ":" in time else "%H%M%S")
    except ValueError:
        raise ValueError("日期或时间无效，日期用 YYYY-MM-DD，时间用 HH:MM:SS") from None
    return f"{day} {clock:%H:%M:%S}"


def _symbol(text, market):
    text = _unwrap_excel_text(text)
    if re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", text, re.I):
        text = text[7:] + "." + text[:6]
    try:
        code = market_feed.normalize_symbol(text)
    except ValueError:
        raise ValueError("请核对六位证券代码，保留前导零") from None
    if market and _MARKETS.get(_norm_market_name(market)) != code[:2]:
        raise ValueError("市场无法识别或与证券代码不符")
    return code


def _reference(text):
    text = _unwrap_excel_text(text)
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


def _resolve_fee_breakdown(
    fields: dict,
    *,
    mapped_fields: set[str],
    direction: str,
    amount_fen: int | None,
    fee: int | None,
    net_fen: int | None,
) -> tuple[dict[str, int | None], int | None]:
    """区分独立收费分项（经手费/证管费）与可能汇总列（规费/其他费用），在无总费/净额依据时拒绝含混组合。"""
    base = {name: _fen(fields.get(name, "")) for name in _BASE_FEES}
    v_other = _fen(fields.get("other", ""))
    v_reg = _fen(fields.get("reg_fee", ""))
    v_hand = _fen(fields.get("handling", ""))
    v_csrc = _fen(fields.get("regulation", ""))
    mapped_extra = mapped_fields & set(_EXTRA_FEE_COLS)
    extra_vals = {
        k: v
        for k, v in (("other", v_other), ("reg_fee", v_reg), ("handling", v_hand), ("regulation", v_csrc))
        if k in mapped_extra
    }
    has_any_extra = any(v is not None for v in extra_vals.values())
    extra_complete = bool(mapped_extra) and all(extra_vals[k] is not None for k in mapped_extra)
    base_complete = None not in base.values()

    known_total: int | None = fee
    if known_total is None and net_fen is not None and amount_fen is not None and direction in ("buy", "sell", "total"):
        gross = amount_fen * (1 if direction == "sell" else -1)
        if direction != "total":
            implied = gross - net_fen
            if implied >= 0:
                known_total = implied

    has_summary_col = ("other" in mapped_extra and v_other is not None) or ("reg_fee" in mapped_extra and v_reg is not None)
    has_sub_col = ("handling" in mapped_extra and v_hand is not None) or ("regulation" in mapped_extra and v_csrc is not None)
    has_two_summaries = ("other" in mapped_extra and v_other is not None) and ("reg_fee" in mapped_extra and v_reg is not None)

    sub_sum = (v_hand or 0) + (v_csrc or 0)
    both_subs_present = (v_hand is not None) and (v_csrc is not None)

    # 构造所有合法的第四项（杂费/规费）候选值：独立相加 vs 规费汇总经手+证管 vs 其他费用汇总子项
    candidates: list[int] = []
    if has_any_extra:
        cand_add = (v_other or 0) + (v_reg or 0) + sub_sum
        candidates.append(cand_add)
        if v_reg is not None and has_sub_col:
            if (both_subs_present and v_reg == sub_sum) or (not both_subs_present and v_reg >= sub_sum):
                candidates.append((v_other or 0) + v_reg)
        if v_other is not None and (v_reg is not None or has_sub_col):
            inner = v_reg if (v_reg is not None and (not has_sub_col or v_reg >= sub_sum)) else ( (v_reg or 0) + sub_sum )
            full_inner_known = (v_reg is not None and not has_sub_col) or (v_reg is None and both_subs_present) or (v_reg is not None and both_subs_present and v_reg == sub_sum)
            if (full_inner_known and v_other == inner) or (not full_inner_known and v_other >= inner):
                candidates.append(v_other)
            if v_reg is not None and has_sub_col and v_other >= v_reg + sub_sum:
                candidates.append(v_other)
    unique_cands = sorted(set(candidates))

    other_eff: int | None = None
    if not has_any_extra:
        other_eff = None
    elif not has_summary_col or (not has_sub_col and not has_two_summaries):
        # 仅含独立明细列（经手费、证管费之一或两者）或仅含单一汇总列（其他费用或规费）
        if extra_complete or known_total is not None:
            other_eff = (v_other or 0) + (v_reg or 0) + sub_sum
        else:
            # 部分明细列留空且无总费时：不将其冒充完整总费，仅保留已知下界用于校验
            other_eff = None
    else:
        # 同时出现汇总列（其他费用/规费）与子项列（经手费/证管费）或双汇总列
        if known_total is not None and base_complete and extra_complete:
            need_extra = known_total - sum(v for v in base.values() if v is not None)
            if need_extra in unique_cands:
                other_eff = need_extra
            else:
                raise ValueError("费用分项与费用合计不符")
        elif len(unique_cands) == 1 and extra_complete:
            # 例如其中一组全为 0，相加与包含结果完全一致
            other_eff = unique_cands[0]
        elif known_total is None:
            raise ValueError("同时存在其他费用/规费与经手费/证管费且缺少费用合计或净发生额，无法判定包含关系")
        else:
            other_eff = min(unique_cands) if unique_cands else None

    fees = {
        "commission": base["commission"],
        "transfer": base["transfer"],
        "stamp": base["stamp"],
        "other": other_eff,
    }
    if base_complete and extra_complete and other_eff is not None:
        parts_total = sum(v for v in fees.values() if v is not None)
        if fee is not None and parts_total != fee:
            raise ValueError("费用分项与费用合计不符")
        fee = parts_total
    elif fee is not None and has_any_extra and other_eff is None:
        min_extra = min(unique_cands) if unique_cands else 0
        known_parts = sum(v for v in base.values() if v is not None) + min_extra
        if fee < known_parts:
            raise ValueError("已知费用分项超过实际总费")
    return fees, fee


def _parse_row(
    fields: dict,
    line: int,
    *,
    allow_rounded_avg: bool = False,
    mapped_fields: set[str] | None = None,
) -> dict:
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
    amount_fen = _fen(fields.get("amount", ""))
    raw_fee = _fen(fields.get("fee", ""))
    net_fen = _fen(fields.get("net", ""), signed=True)
    eff_mapped = mapped_fields if mapped_fields is not None else {k for k, v in fields.items() if v != ""}
    fees, fee = _resolve_fee_breakdown(
        fields,
        mapped_fields=eff_mapped,
        direction=direction,
        amount_fen=amount_fen,
        fee=raw_fee,
        net_fen=net_fen,
    )
    row = dict(
        line=line,
        business_at=moment,
        code=code,
        order_ref=order,
        trade_ref=trade,
        identity=identity,
        quantity=qty,
        amount_fen=amount_fen,
        fee_fen=fee,
        net_cash_fen=net_fen,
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
    raw_px_str = _unwrap_excel_text(fields["price"])
    price = _number(raw_px_str)
    if price <= 0 or row["amount_fen"] <= 0:
        raise ValueError("成交价、股数与成交额不符。若为舍入后的汇总均价，请改用券商分笔明细，保留原始成交额")
    exact_fen = (price * qty * 100).to_integral_value(rounding=ROUND_HALF_UP)
    if exact_fen != row["amount_fen"]:
        if not allow_rounded_avg:
            raise ValueError("成交价、股数与成交额不符。若为舍入后的汇总均价，请改用券商分笔明细，保留原始成交额")
        # 用户显式启用券商合并均价兼容时：仅当成交额/股数按该价格小数位（2~4位）舍入后严格等于成交价时放行，保持成交额整分不变；任意 0.01 元错价仍严格拦截。
        dot_idx = raw_px_str.find(".")
        dec_places = min(4, max(2, len(raw_px_str) - dot_idx - 1)) if dot_idx >= 0 else 2
        q_unit = Decimal(10) ** (-dec_places)
        implied_px = Decimal(row["amount_fen"]) / (Decimal(qty) * Decimal(100))
        matches_rounded_avg = (
            implied_px.quantize(q_unit, rounding=ROUND_HALF_UP) == price
            or implied_px.quantize(q_unit, rounding=ROUND_HALF_EVEN) == price
        )
        if not matches_rounded_avg:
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


class _HtmlTableExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t == "tr":
            self._cur_row = []
        elif t in ("td", "th") and self._cur_row is not None:
            self._cur_cell = []

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None:
            self._cur_cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._cur_row is not None and self._cur_cell is not None:
            cell = re.sub(r"[\r\n\t]+", " ", "".join(self._cur_cell)).strip()
            self._cur_row.append(cell)
            self._cur_cell = None
        elif t == "tr" and self._cur_row is not None:
            if any(c for c in self._cur_row):
                self.rows.append(self._cur_row)
            self._cur_row = None


def _col_ref_to_idx(cell_ref: str) -> int:
    idx = 0
    for ch in cell_ref:
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
        elif "a" <= ch <= "z":
            idx = idx * 26 + (ord(ch) - ord("a") + 1)
        else:
            break
    return max(0, idx - 1)


def _safe_xml_root(xml_bytes: bytes) -> ET.Element:
    upper_head = xml_bytes[:4096].upper()
    if b"<!DOCTYPE" in upper_head or b"<!ENTITY" in upper_head:
        raise ValueError("拒绝包含外部实体的表格文件")
    return ET.fromstring(xml_bytes)


_OOXML_DATE_NUMFMTS = frozenset({14, 15, 16, 17, 27, 28, 29, 30, 31, 36, 50, 51, 52, 53, 54, 57, 58})
_OOXML_TIME_NUMFMTS = frozenset({18, 19, 20, 21, 32, 33, 34, 35, 45, 46, 47, 55, 56})
_OOXML_DATETIME_NUMFMTS = frozenset({22})


def _classify_ooxml_format_code(fmt_code: str) -> tuple[str | None, int]:
    """识别 OOXML 自定义格式：返回 ('date'|'time'|'datetime'|'zeropad'|None, 零填充宽度)。"""
    if not fmt_code:
        return None, 0
    primary = fmt_code.split(";", 1)[0]
    cleaned = re.sub(r'"[^"]*"', "", primary)
    cleaned = re.sub(r"\\.", "", cleaned)
    cleaned = re.sub(r"_.", "", cleaned)
    has_elapsed_time = bool(re.search(r"\[[hmsHMS]+\]", cleaned))
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned).strip()
    if re.fullmatch(r"0{2,12}", cleaned):
        return "zeropad", len(cleaned)
    low = cleaned.lower()
    if not low or "general" in low or any(ch in low for ch in ("#", "?", "@")):
        return None, 0
    # 若含有 0 且并非分秒小数（如 .000），则为普通数值格式
    low_no_subsec = re.sub(r"s\.0+", "s", low)
    if "0" in low_no_subsec:
        return None, 0
    has_date = any(tok in low for tok in ("y", "d", "年", "日")) or bool(re.search(r"(?:y[^h]*m|m[^s]*d|月)", low))
    has_time = has_elapsed_time or any(tok in low for tok in ("h", "s", "am/pm", "a/p", "时", "秒"))
    if has_date and has_time:
        return "datetime", 0
    if has_date:
        return "date", 0
    if has_time:
        return "time", 0
    return None, 0


def _parse_xlsx_styles(zf: zipfile.ZipFile, names: set[str]) -> list[tuple[str | None, int]]:
    """解析 xl/styles.xml 中每个 cellXfs 样式索引对应的日期/时间/前导零格式类型。"""
    if "xl/styles.xml" not in names:
        return []
    root = _safe_xml_root(zf.read("xl/styles.xml"))
    custom_fmts: dict[int, str] = {}
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "numFmt":
            raw_id = el.attrib.get("numFmtId", "")
            if raw_id.isdigit():
                custom_fmts[int(raw_id)] = el.attrib.get("formatCode", "")
    xfs_styles: list[tuple[str | None, int]] = []
    for parent in root.iter():
        if parent.tag.rsplit("}", 1)[-1] == "cellXfs":
            for xf in parent:
                if xf.tag.rsplit("}", 1)[-1] != "xf":
                    continue
                raw_id = xf.attrib.get("numFmtId", "0")
                fmt_id = int(raw_id) if raw_id.isdigit() else 0
                apply_raw = xf.attrib.get("applyNumberFormat")
                if apply_raw in ("0", "false"):
                    xfs_styles.append((None, 0))
                    continue
                if fmt_id in _OOXML_DATE_NUMFMTS:
                    xfs_styles.append(("date", 0))
                elif fmt_id in _OOXML_TIME_NUMFMTS:
                    xfs_styles.append(("time", 0))
                elif fmt_id in _OOXML_DATETIME_NUMFMTS:
                    xfs_styles.append(("datetime", 0))
                elif fmt_id in custom_fmts:
                    xfs_styles.append(_classify_ooxml_format_code(custom_fmts[fmt_id]))
                else:
                    xfs_styles.append((None, 0))
            break
    return xfs_styles


def _excel_serial_to_iso(raw_v: str, kind: str, *, is_1904: bool, sheet_label: str, cell_ref: str) -> str:
    try:
        serial = Decimal(raw_v.strip())
    except Exception:
        raise ValueError(f"工作表「{sheet_label}」单元格 {cell_ref} 日期或时间数值无效") from None
    if not serial.is_finite() or serial < 0 or serial > Decimal("2958465"):
        raise ValueError(f"工作表「{sheet_label}」单元格 {cell_ref} 日期序号超出合法范围")
    days_int = int(serial)
    frac = serial - Decimal(days_int)
    total_sec = int((frac * Decimal(86400)).to_integral_value(rounding=ROUND_HALF_UP))
    if total_sec >= 86400:
        days_int += 1
        total_sec -= 86400
    hh, rem = divmod(total_sec, 3600)
    mm, ss = divmod(rem, 60)
    if kind == "time" or (days_int == 0 and kind != "date"):
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    if is_1904:
        base_d = date(1904, 1, 1) + timedelta(days=days_int)
    else:
        if days_int == 0 or days_int == 60:
            raise ValueError(f"工作表「{sheet_label}」单元格 {cell_ref} 含无效的 1900 闰年日期序号 {days_int}")
        if days_int < 60:
            base_d = date(1899, 12, 31) + timedelta(days=days_int)
        else:
            base_d = date(1899, 12, 30) + timedelta(days=days_int)
    if kind == "datetime" or total_sec > 0:
        return f"{base_d.isoformat()} {hh:02d}:{mm:02d}:{ss:02d}"
    return base_d.isoformat()


def _decode_xlsx_workbook(
    raw: bytes,
    *,
    sheet_name: str | None = None,
    allow_multi_default: bool = False,
) -> tuple[str, list[dict], str | None]:
    if len(raw) > 262_144:
        raise ValueError("表格文件超过 256 KB 上限，请按月拆分后导入")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
            if len(infos) > 64 or sum(i.file_size for i in infos) > 4 * 1024 * 1024:
                raise ValueError("xlsx 文件结构超出安全限制")
            names = set(zf.namelist())
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                sroot = _safe_xml_root(zf.read("xl/sharedStrings.xml"))
                for si in sroot.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        parts = [
                            (node.text or "")
                            for node in si.iter()
                            if node.tag.endswith("}t") or node.tag == "t"
                        ]
                        shared.append("".join(parts))

            xfs_styles = _parse_xlsx_styles(zf, names)
            is_1904 = False
            sheet_entries: list[tuple[str, str, bool]] = []
            if "xl/workbook.xml" in names:
                wb_root = _safe_xml_root(zf.read("xl/workbook.xml"))
                rels_map: dict[str, str] = {}
                if "xl/_rels/workbook.xml.rels" in names:
                    rel_root = _safe_xml_root(zf.read("xl/_rels/workbook.xml.rels"))
                    for rel_el in rel_root.iter():
                        if rel_el.tag.rsplit("}", 1)[-1] == "Relationship":
                            rid = rel_el.attrib.get("Id", "")
                            tgt = rel_el.attrib.get("Target", "").lstrip("/")
                            if tgt and not tgt.startswith("xl/"):
                                tgt = "xl/" + tgt
                            if rid and tgt:
                                rels_map[rid] = tgt
                for el in wb_root.iter():
                    tname = el.tag.rsplit("}", 1)[-1]
                    if tname == "workbookPr":
                        if el.attrib.get("date1904", "").lower() in ("1", "true"):
                            is_1904 = True
                    elif tname == "sheet":
                        s_title = (el.attrib.get("name") or "").strip() or f"Sheet{len(sheet_entries) + 1}"
                        state = (el.attrib.get("state") or "visible").strip()
                        is_hidden = state in ("hidden", "veryHidden")
                        rid = ""
                        for ak, av in el.attrib.items():
                            if ak == "r:id" or ak.endswith("}id"):
                                rid = av
                                break
                        zpath = rels_map.get(rid, f"xl/worksheets/sheet{len(sheet_entries) + 1}.xml")
                        if zpath in names:
                            sheet_entries.append((s_title, zpath, is_hidden))

            if not sheet_entries:
                xml_sheets = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
                if "xl/worksheets/sheet1.xml" in xml_sheets:
                    xml_sheets = ["xl/worksheets/sheet1.xml", *[x for x in xml_sheets if x != "xl/worksheets/sheet1.xml"]]
                sheet_entries = [(f"Sheet{idx + 1}", zp, False) for idx, zp in enumerate(xml_sheets)]

            if not sheet_entries:
                raise ValueError("xlsx 文件未找到工作表")

            def _extract_sheet_lines(s_title: str, zpath: str) -> list[str]:
                wroot = _safe_xml_root(zf.read(zpath))
                out_lines: list[str] = []
                for r_el in wroot.iter():
                    if not (r_el.tag.endswith("}row") or r_el.tag == "row"):
                        continue
                    cells: dict[int, str] = {}
                    next_col = 0
                    for c_el in r_el:
                        if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                            continue
                        ref = c_el.attrib.get("r", "")
                        col_idx = _col_ref_to_idx(ref) if ref else next_col
                        next_col = col_idx + 1
                        ctype = c_el.attrib.get("t", "")
                        s_attr = c_el.attrib.get("s", "")
                        style_kind, pad_w = (
                            xfs_styles[int(s_attr)]
                            if (s_attr.isdigit() and 0 <= int(s_attr) < len(xfs_styles))
                            else (None, 0)
                        )
                        val_str = ""
                        if ctype == "inlineStr":
                            parts = [
                                (n.text or "")
                                for n in c_el.iter()
                                if n.tag.endswith("}t") or n.tag == "t"
                            ]
                            val_str = "".join(parts)
                        else:
                            v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                            raw_v = (v_el.text or "") if v_el is not None else ""
                            if ctype == "s" and raw_v.isdigit():
                                s_idx = int(raw_v)
                                val_str = shared[s_idx] if 0 <= s_idx < len(shared) else ""
                            elif ctype == "e":
                                raise ValueError(f"工作表「{s_title}」单元格 {ref or f'列{col_idx + 1}'} 包含公式错误值 {raw_v}")
                            elif ctype in ("", "n") and raw_v.strip():
                                if style_kind in ("date", "time", "datetime"):
                                    val_str = _excel_serial_to_iso(
                                        raw_v,
                                        style_kind,
                                        is_1904=is_1904,
                                        sheet_label=s_title,
                                        cell_ref=ref or f"列{col_idx + 1}",
                                    )
                                elif style_kind == "zeropad" and re.fullmatch(r"\d+(?:\.0+)?", raw_v.strip()):
                                    val_str = raw_v.strip().split(".", 1)[0].zfill(pad_w)
                                else:
                                    val_str = raw_v
                            else:
                                val_str = raw_v
                        cells[col_idx] = re.sub(r"[\r\n\t]+", " ", val_str).strip()
                    if cells:
                        max_c = max(cells)
                        row_vals = [cells.get(i, "") for i in range(max_c + 1)]
                        if any(row_vals):
                            out_lines.append("\t".join(row_vals))
                return out_lines

            decoded_by_name: dict[str, list[str]] = {}
            sheet_meta: list[dict] = []
            for idx_s, (s_title, zpath, is_hidden) in enumerate(sheet_entries):
                s_lines = _extract_sheet_lines(s_title, zpath)
                decoded_by_name[s_title] = s_lines
                if s_lines:
                    sheet_meta.append(
                        {
                            "name": s_title,
                            "index": idx_s,
                            "hidden": is_hidden,
                            "row_count": len(s_lines),
                        }
                    )

            req_sheet = (sheet_name or "").strip() or None
            if req_sheet is not None:
                if req_sheet not in decoded_by_name:
                    avail = "、".join(s["name"] for s in sheet_meta) or "无非空工作表"
                    raise ValueError(f"未找到工作表「{req_sheet}」（可选：{avail}）")
                return "\n".join(decoded_by_name[req_sheet]), sheet_meta, req_sheet

            if len(sheet_meta) > 1 and not allow_multi_default:
                desc = "、".join(
                    f"{s['name']}（{'隐藏，' if s['hidden'] else ''}{s['row_count']}行）"
                    for s in sheet_meta
                )
                raise ValueError(
                    f"检测到多张非空工作表：{desc}。为避免漏记分表成交或重复计入汇总与明细，请选择要导入的工作表或拆分后分别导入"
                )
            chosen_name = (
                next((s["name"] for s in sheet_meta if not s["hidden"]), sheet_meta[0]["name"])
                if sheet_meta
                else sheet_entries[0][0]
            )
            return "\n".join(decoded_by_name.get(chosen_name, [])), sheet_meta, chosen_name
    except (zipfile.BadZipFile, ET.ParseError) as exc:
        raise ValueError("xlsx 表格文件损坏或格式无效") from exc


def _decode_xlsx_bytes(raw: bytes, *, sheet_name: str | None = None) -> str:
    text, _, _ = _decode_xlsx_workbook(raw, sheet_name=sheet_name, allow_multi_default=sheet_name is None)
    return text


def _decode_xls_workbook(
    raw: bytes,
    *,
    sheet_name: str | None = None,
    allow_multi_default: bool = False,
) -> tuple[str, list[dict], str | None]:
    if len(raw) > 262_144:
        raise ValueError("表格文件超过 256 KB 上限，请按月拆分后导入")
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=raw)
        if book.nsheets < 1:
            raise ValueError("xls 文件未找到工作表")
        vis_list = getattr(book, "sheet_visibility", None) or [0] * book.nsheets
        decoded_by_name: dict[str, list[str]] = {}
        sheet_meta: list[dict] = []
        for s_idx in range(book.nsheets):
            sheet = book.sheet_by_index(s_idx)
            s_title = (sheet.name or "").strip() or f"Sheet{s_idx + 1}"
            is_hidden = bool(s_idx < len(vis_list) and vis_list[s_idx] != 0)
            out_lines: list[str] = []
            for r_idx in range(sheet.nrows):
                row_vals: list[str] = []
                for c_idx in range(sheet.ncols):
                    cell = sheet.cell(r_idx, c_idx)
                    val = cell.value
                    if cell.ctype == xlrd.XL_CELL_EMPTY or val is None:
                        row_vals.append("")
                    elif cell.ctype == xlrd.XL_CELL_DATE:
                        y, m, d, hh, mm, ss = xlrd.xldate_as_tuple(float(val), book.datemode)
                        if y == 0:
                            row_vals.append(f"{hh:02d}:{mm:02d}:{ss:02d}")
                        elif hh == 0 and mm == 0 and ss == 0:
                            row_vals.append(f"{y:04d}-{m:02d}-{d:02d}")
                        else:
                            row_vals.append(f"{y:04d}-{m:02d}-{d:02d} {hh:02d}:{mm:02d}:{ss:02d}")
                    elif cell.ctype == xlrd.XL_CELL_NUMBER:
                        fval = float(val)
                        if fval.is_integer():
                            row_vals.append(str(int(fval)))
                        else:
                            row_vals.append(format(Decimal(str(val)), "f"))
                    elif cell.ctype == xlrd.XL_CELL_ERROR:
                        raise ValueError(f"工作表「{s_title}」第 {r_idx + 1} 行第 {c_idx + 1} 列包含公式错误")
                    else:
                        row_vals.append(re.sub(r"[\r\n\t]+", " ", str(val)).strip())
                if any(row_vals):
                    out_lines.append("\t".join(row_vals))
            decoded_by_name[s_title] = out_lines
            if out_lines:
                sheet_meta.append(
                    {
                        "name": s_title,
                        "index": s_idx,
                        "hidden": is_hidden,
                        "row_count": len(out_lines),
                    }
                )

        req_sheet = (sheet_name or "").strip() or None
        if req_sheet is not None:
            if req_sheet not in decoded_by_name:
                avail = "、".join(s["name"] for s in sheet_meta) or "无非空工作表"
                raise ValueError(f"未找到工作表「{req_sheet}」（可选：{avail}）")
            return "\n".join(decoded_by_name[req_sheet]), sheet_meta, req_sheet

        if len(sheet_meta) > 1 and not allow_multi_default:
            desc = "、".join(
                f"{s['name']}（{'隐藏，' if s['hidden'] else ''}{s['row_count']}行）"
                for s in sheet_meta
            )
            raise ValueError(
                f"检测到多张非空工作表：{desc}。为避免漏记分表成交或重复计入汇总与明细，请选择要导入的工作表或拆分后分别导入"
            )
        chosen_name = (
            next((s["name"] for s in sheet_meta if not s["hidden"]), sheet_meta[0]["name"])
            if sheet_meta
            else (book.sheet_by_index(0).name or "Sheet1")
        )
        return "\n".join(decoded_by_name.get(chosen_name, [])), sheet_meta, chosen_name
    except xlrd.biffh.XLRDError as exc:
        raise ValueError("xls 表格文件解析失败，请另存为 CSV 或 TSV") from exc


def _decode_xls_bytes(raw: bytes, *, sheet_name: str | None = None) -> str:
    text, _, _ = _decode_xls_workbook(raw, sheet_name=sheet_name, allow_multi_default=sheet_name is None)
    return text


def _maybe_extract_html_table(text: str) -> str:
    head = text[:2048].lower()
    if "<table" in head and "<tr" in head and ("<td" in head or "<th" in head):
        parser = _HtmlTableExtractor()
        parser.feed(text)
        if parser.rows:
            return "\n".join("\t".join(r) for r in parser.rows)
    return text


def _decode_with_sheets(
    raw_text: str | bytes,
    *,
    sheet_name: str | None = None,
) -> tuple[str, list[dict], str | None]:
    if isinstance(raw_text, str):
        return _maybe_extract_html_table(raw_text.removeprefix("﻿")), [], None
    if not isinstance(raw_text, bytes):
        raise ValueError("请提供 CSV、TSV 或 Excel 交割单文件")
    if raw_text[:4] == b"PK\x03\x04":
        return _decode_xlsx_workbook(raw_text, sheet_name=sheet_name, allow_multi_default=False)
    if raw_text[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return _decode_xls_workbook(raw_text, sheet_name=sheet_name, allow_multi_default=False)
    try:
        decoded = raw_text.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            decoded = raw_text.decode("gb18030")
        except UnicodeDecodeError:
            raise ValueError("仅支持 UTF-8、GB18030 或标准 .xls/.xlsx 表格") from None
    return _maybe_extract_html_table(decoded), [], None


def _decode(raw_text: str | bytes) -> str:
    if isinstance(raw_text, str):
        return _maybe_extract_html_table(raw_text.removeprefix("﻿"))
    if not isinstance(raw_text, bytes):
        raise ValueError("请提供 CSV、TSV 或 Excel 交割单文件")
    if raw_text[:4] == b"PK\x03\x04":
        return _decode_xlsx_bytes(raw_text)
    if raw_text[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return _decode_xls_bytes(raw_text)
    try:
        decoded = raw_text.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            decoded = raw_text.decode("gb18030")
        except UnicodeDecodeError:
            raise ValueError("仅支持 UTF-8、GB18030 或标准 .xls/.xlsx 表格") from None
    return _maybe_extract_html_table(decoded)


def _norm_header_col(col: str) -> str:
    return re.sub(r"[\s\u3000]+", "", _unwrap_excel_text(col.removeprefix("﻿")))


def _map_header_columns(header: list[str], mapping: dict) -> bool:
    """将表头映射为标准字段；若该行同时具备日期与方向列则锁定为表头（遇到重复主列立即报错）。"""
    temp_map: dict[str, str] = {}
    used_fields: set[str] = set()
    duplicate_err = False
    for raw_col in header:
        norm_col = _norm_header_col(raw_col)
        if norm_col in _COLUMNS:
            field = _COLUMNS[norm_col]
            if field in used_fields:
                duplicate_err = True
            used_fields.add(field)
            temp_map[raw_col.strip()] = field
    for raw_col in header:
        norm_col = _norm_header_col(raw_col)
        if raw_col.strip() in temp_map:
            continue
        if norm_col in _SECONDARY_COLUMNS:
            field = _SECONDARY_COLUMNS[norm_col]
            if field not in used_fields:
                used_fields.add(field)
                temp_map[raw_col.strip()] = field
    if not {"date", "direction"}.issubset(used_fields):
        return False
    if duplicate_err:
        raise ValueError("表头存在重复或冲突列")
    mapping.update(temp_map)
    return True


def _read_rows(text: str, mapping: dict, errors: list, ignored: list | None = None, *, allow_rounded_avg: bool = False) -> list[dict]:
    lines = text.splitlines()
    if not lines:
        raise ValueError("请提供交割单表头和明细")

    # 自动在前 15 个非空行内扫描定位真实表头（跳过券商导出的账号/查询区间前言行），保留原始文件真实行号。
    header_line_idx = 0
    chosen_delim = "\t" if "\t" in lines[0] else ","
    header: list[str] | None = None
    non_empty_seen = 0
    for idx, line_text in enumerate(lines):
        if not line_text.strip():
            continue
        non_empty_seen += 1
        if non_empty_seen > 15:
            break
        cand_delims = ["\t", ",", ";"] if "\t" in line_text else ([",", "\t", ";"] if "," in line_text else [";", ",", "\t"])
        for delim in cand_delims:
            try:
                parsed_hdr = [s.strip() for s in next(csv.reader([line_text], delimiter=delim, strict=True))]
            except csv.Error:
                continue
            if _map_header_columns(parsed_hdr, mapping):
                header_line_idx = idx
                chosen_delim = delim
                header = parsed_hdr
                break
        if header is not None:
            break

    if header is None:
        # 保留首行严格语法检查契约，以便未闭合引号等格式错误按表头错误报告。
        first_reader = csv.reader([lines[0]], delimiter="\t" if "\t" in lines[0] else ",", strict=True)
        _ = next(first_reader)
        raise ValueError("必须有日期、方向列")

    # 跳过前置元数据行并保持 reader.line_num 与原始文件行号严格一致
    tail_lines = lines[header_line_idx + 1 :]
    reader = csv.reader(tail_lines, delimiter=chosen_delim, strict=True)
    line_offset = header_line_idx + 1

    mapped_field_set = set(mapping.values())
    rows, groups, totals = [], {}, {}
    try:
        for values in reader:
            if not any(v.strip() for v in values):
                continue
            line = line_offset + reader.line_num
            # 跳过券商表尾「合计/总计/制表时间」说明行（仅当无方向或日期列本身为汇总词且非分摊合计行时跳过）
            first_cell = _unwrap_excel_text(values[0]) if values else ""
            if len(values) != len(header):
                if (rows or errors or ignored) and any(first_cell.startswith(p) for p in ("合计", "总计", "小计", "制表", "打印", "说明", "注：")):
                    if ignored is not None:
                        ignored.append(dict(line=line, reason="已跳过表尾汇总或备注行"))
                    continue
                errors.append(dict(line=line, reason="列数与表头不一致"))
                continue
            fields = {mapping[k]: _unwrap_excel_text(v) for k, v in zip(header, values, strict=True) if k in mapping}
            raw_dir = fields.get("direction", "")
            raw_date = fields.get("date", "")
            if raw_date in ("合计", "总计", "小计") and not fields.get("code") and raw_dir in ("", "-", "--"):
                if ignored is not None:
                    ignored.append(dict(line=line, reason="已跳过表尾汇总行"))
                continue
            if _is_ignored_direction(raw_dir):
                if ignored is not None:
                    ignored.append(dict(line=line, reason=f"已自动跳过非股票流水（{raw_dir}）"))
                continue
            try:
                row = _parse_row(
                    fields,
                    line,
                    allow_rounded_avg=allow_rounded_avg,
                    mapped_fields=mapped_field_set,
                )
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
        errors.append(dict(line=line_offset + reader.line_num, reason="请检查分隔符、引号和列长度"))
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


def parse(
    raw_text: str | bytes,
    *,
    allow_rounded_avg: bool = False,
    sheet_name: str | None = None,
) -> dict:
    """输出可预览的合法行；errors 非空时调用方必须拒绝整批记账。"""
    rows, errors, mapping, ignored = [], [], {}, []
    sheets_meta: list[dict] = []
    selected_sheet: str | None = None
    try:
        if isinstance(raw_text, bytes) and raw_text[:4] == b"PK\x03\x04":
            try:
                _, sheets_meta, _ = _decode_xlsx_workbook(raw_text, allow_multi_default=True)
            except ValueError:
                sheets_meta = []
        elif isinstance(raw_text, bytes) and raw_text[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            try:
                _, sheets_meta, _ = _decode_xls_workbook(raw_text, allow_multi_default=True)
            except ValueError:
                sheets_meta = []
        decoded_txt, sheets_from_dec, selected_sheet = _decode_with_sheets(raw_text, sheet_name=sheet_name)
        if sheets_from_dec:
            sheets_meta = sheets_from_dec
        rows = _read_rows(decoded_txt, mapping, errors, ignored, allow_rounded_avg=allow_rounded_avg)
    except csv.Error:
        errors.append(dict(line=1, reason="请检查表头格式"))
    except ValueError as exc:
        reason = str(exc)
        if selected_sheet:
            reason = f"工作表「{selected_sheet}」：{reason}"
        errors.append(dict(line=1, reason=reason))
    if selected_sheet and errors:
        for err in errors:
            msg = str(err.get("reason") or "")
            if not msg.startswith(f"工作表「{selected_sheet}」") and not msg.startswith("检测到多张非空工作表"):
                err["reason"] = f"工作表「{selected_sheet}」：{msg}"
    for row in rows:
        row["fingerprint"] = _fingerprint(row)
    # 保留无编号同秒成交的重数。文件顺序、编码和额外身份列不属于交易事实。
    digest = _hash([VERSION, sorted(r["fingerprint"] for r in rows), sorted(e["reason"] for e in errors)])
    out = dict(rows=rows, errors=errors, mapping=mapping, version=VERSION, digest=digest)
    if ignored:
        out["ignored"] = ignored
    if sheets_meta:
        out["sheets"] = sheets_meta
    if selected_sheet:
        out["selected_sheet"] = selected_sheet
    return out
