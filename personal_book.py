"""按业务时点重放服务端已选定的个人凭证版本，所有金额均以分记。"""

from decimal import Decimal, ROUND_HALF_UP
from itertools import groupby


def _portion(cost: int, sold: int, held: int) -> int:
    # 按移动平均分配含费成本，分以下四舍五入，余仓保留尾差。
    return (cost * sold * 2 + held) // (2 * held)


def _position(code: str, quantity: int, cost: int | None) -> dict:
    avg = None
    if cost is not None:
        avg = str((Decimal(cost) / (quantity * 100)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
    return dict(code=code, quantity=quantity, cost_fen=cost, avg_cost=avg)


def _snapshot_cost(row: dict) -> int | None:
    if row["amount_fen"] is not None:
        return row["amount_fen"]
    if row["price"] is None:
        return None
    return int((Decimal(row["price"]) * row["quantity"] * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _total(values) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


def _trade_cash(row, gaps):
    if row["side"] not in ("buy", "sell"):
        raise ValueError("成交方向须为买或卖")
    net, amount, fee = row["net_cash_fen"], row["amount_fen"], row["fee_fen"]
    if amount is not None and fee is not None:
        expected = (amount if row["side"] == "sell" else -amount) - fee
        if net is None:
            net = expected
        elif net != expected:
            # 单据列出了现金事实，但冲突解决前不能以它推出精确净收益。
            gaps.append(f"{row['entry_key']}：净发生额与成交额、费用相差 {net - expected:+d} 分")
            return net, None
    if net is None:
        gaps.append(f"{row['entry_key']}：缺少可核验的净发生额或成交额与费用")
    return net, net


def _moments(movements):
    # 同一证券有单据只记到日时，编号、录入先后均不能提供日内顺序。
    movements.sort(key=lambda r: (r["business_at"][:10], r["code"], r["business_at"], r["entry_key"]))
    for (day, code), records in groupby(movements, key=lambda r: (r["business_at"][:10], r["code"])):
        rows = list(records)
        if rows[0]["business_at"] == day:
            yield code, day, rows
        else:
            for at, same_time in groupby(rows, key=lambda r: r["business_at"]):
                yield code, at, list(same_time)


def _dispose(sales, held, basis, closed):
    total_qty = sum(row["quantity"] for row in sales)
    total_cost = _portion(basis, total_qty, held) if basis is not None else None
    for row in sales:
        size = row["quantity"]
        reason = None
        allocated = total_cost
        if basis is None:
            reason = "原始持仓成本或交易顺序待核验"
        elif len(sales) > 1:
            # 同时卖出可核算合计，不能指定哪一笔吸收最后一分。
            allocated, remainder = divmod(basis * size, held)
            if remainder:
                allocated = None
                reason = "同时卖出，无法唯一分配含费成本尾差"
        verified = row["verified_net"]
        if verified is None:
            reason = "卖出净收待核验"
        pnl = verified - allocated if verified is not None and allocated is not None else None
        closed.append(
            dict(
                entry_key=row["entry_key"],
                code=row["code"],
                quantity=size,
                cost_fen=allocated,
                business_at=row["business_at"],
                net_cash_fen=row["net_cash_fen"],
                realized_pnl_fen=pnl,
                reason=reason,
            )
        )
    net = _total(row["verified_net"] for row in sales)
    pnl = net - total_cost if net is not None and total_cost is not None else None
    remaining = basis - total_cost if total_cost is not None else None
    return remaining, pnl


def _replay(movements, gaps):
    holdings, closed, realized = {}, [], []
    for code, at, rows in _moments(movements):
        qty, basis = holdings.get(code, (0, 0))
        buys = [r for r in rows if r["kind"] == "trade" and r["side"] == "buy"]
        sales = [r for r in rows if r["kind"] == "trade" and r["side"] == "sell"]
        granted = sum(r["quantity"] for r in rows if r["kind"] == "bonus")
        marks = {(r["quantity"], _snapshot_cost(r)) for r in rows if r["kind"] == "snapshot"}
        label = f"{code} {at}"
        if granted and not qty:
            gaps.append(f"{label}：送转前持仓待核验")
            basis = None
        if qty is not None:
            qty += granted + sum(r["quantity"] for r in buys)
        purchase = _total(r["verified_net"] for r in buys)
        basis = basis - purchase if basis is not None and purchase is not None else None
        if sales:
            sold = sum(r["quantity"] for r in sales)
            if buys or granted or marks:
                gaps.append(f"{label}：卖出和持仓变动先后不明")
                basis = None
            if qty is not None and sold > qty:
                gaps.append(f"{label}：卖出前缺少 {sold - qty} 股的持仓凭证")
                qty, basis = None, None
            basis, pnl = _dispose(sales, qty, basis, closed)
            realized.append(pnl)
            if qty is not None:
                qty -= sold
        if len(marks) > 1:
            gaps.append(f"{label}：同一时点的持仓快照冲突")
            sizes = {size for size, _ in marks}
            qty = sizes.pop() if len(sizes) == 1 else None
            basis = None
        elif marks:
            observed, cost = marks.pop()
            # 快照只提供新的持仓锚点，不产生现金，也不把已覆盖的买入再加一次。
            if qty is not None and (code in holdings or buys or granted):
                if observed != qty:
                    gaps.append(f"{label}：快照与凭证数量差 {observed - qty:+d} 股")
                elif cost is not None and basis is not None and cost != basis:
                    gaps.append(f"{label}：快照与凭证成本差 {cost - basis:+d} 分")
            if observed and cost is None:
                gaps.append(f"{label}：快照无可核验的持仓成本")
            qty, basis = observed, cost
        holdings[code] = qty, 0 if qty == 0 else basis
    positions = [
        _position(code, qty, cost) for code, (qty, cost) in sorted(holdings.items()) if qty is not None and qty > 0
    ]
    return positions, closed, _total(realized)


def summarize(entries: list[dict]) -> dict:
    """现金含外部流，已实现收益含已入现金的红利与补扣税，不含入出金或未售浮盈。"""
    movements, gaps, cash, incomes = [], [], [], []
    external = 0
    for row in entries:
        kind = row["kind"]
        if kind in ("snapshot", "bonus"):
            movements.append(row)
        elif kind == "trade":
            net, verified = _trade_cash(row, gaps)
            cash.append(net)
            movements.append(dict(row, net_cash_fen=net, verified_net=verified))
        elif kind in ("deposit", "withdrawal", "dividend", "tax"):
            net = row["net_cash_fen"]
            if net is None and row["amount_fen"] is not None:
                net = row["amount_fen"] if kind in ("deposit", "dividend") else -row["amount_fen"]
            cash.append(net)
            if kind in ("deposit", "withdrawal"):
                if net is None:
                    raise ValueError("入出金凭证缺少金额")
                external += net
            else:
                if net is None:
                    gaps.append(f"{row['entry_key']}：缺少权益或税款到账金额")
                incomes.append(net)
        else:
            raise ValueError("未知的个人凭证类型")
    positions, closed, trade_pnl = _replay(movements, gaps)
    income = _total(incomes)
    realized = _total((trade_pnl, income)) if cash and not gaps else None
    return dict(
        cash_delta_fen=_total(cash) if cash else None,
        external_flow_fen=external,
        realized_pnl_fen=realized,
        trade_pnl_fen=trade_pnl,
        income_fen=income,
        closed=closed,
        positions=positions,
        gaps=sorted(gaps),
    )
