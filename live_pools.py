"""观市整份扩展股票名单：带日期成员校验、完整行情覆盖核验、独立排序与按日不可变归档。"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
import csv
from datetime import date, datetime, timezone
import hashlib
import io
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
import threading
import zlib

import live_quant

_SYMBOL_RE = re.compile(r"^(?:sh|sz)\.[0-9]{6}$")
_DATE_IN_NAME_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
RESERVED_UNIVERSE_NAMES = frozenset({"沪深300"})
_POOL_JSON_ENCODE = json.JSONEncoder(
    ensure_ascii=False, allow_nan=False, separators=(",", ":")
).encode
_POOL_CACHE_LOCK = threading.Lock()
_POOL_RO_CACHE: OrderedDict[bytes, dict] = OrderedDict()
_POOL_RO_MAX = 64


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_day(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label}须为 YYYY-MM-DD 字符串")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label}格式无效：{value}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{label}须为标准 YYYY-MM-DD：{value}")
    return value


def _parse_symbol(value: object) -> str:
    if not isinstance(value, str) or not _SYMBOL_RE.fullmatch(value.strip()):
        raise ValueError(f"股票代码须为 sh.600000 或 sz.000001 格式：{value}")
    return value.strip()


def normalize_pool_name(name: object, main_universe: str | None = None) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("扩展名单名称不能为空")
    cleaned = name.strip()
    if len(cleaned) > 64:
        raise ValueError("扩展名单名称长度不能超过 64 个字符")
    if cleaned in RESERVED_UNIVERSE_NAMES or (main_universe is not None and cleaned == main_universe):
        raise ValueError(f"扩展名单名称不能与默认基准名单「{cleaned}」重名")
    return cleaned


def _encode_payload(data: dict) -> bytes:
    raw = _POOL_JSON_ENCODE(data).encode("utf-8")
    return zlib.compress(raw, 3)


def _decode_payload(blob: bytes) -> dict:
    raw = blob if isinstance(blob, (bytes, bytearray, memoryview)) else bytes(blob)
    return json.loads(zlib.decompress(raw))


def _decode_readonly_pool(blob: bytes) -> dict:
    key = blob if type(blob) is bytes else bytes(blob)
    with _POOL_CACHE_LOCK:
        hit = _POOL_RO_CACHE.get(key)
        if hit is not None:
            _POOL_RO_CACHE.move_to_end(key)
            return hit
    parsed = json.loads(zlib.decompress(key))
    with _POOL_CACHE_LOCK:
        _POOL_RO_CACHE[key] = parsed
        _POOL_RO_CACHE.move_to_end(key)
        while len(_POOL_RO_CACHE) > _POOL_RO_MAX:
            _POOL_RO_CACHE.popitem(last=False)
    return parsed


def _parse_bool_token(value: object, label: str) -> bool:
    if type(value) is bool:
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true"}:
            return True
        if token in {"0", "false"}:
            return False
    raise ValueError(f"{label}须为布尔值或 0/1/true/false：{value}")


def _parse_number(raw: Mapping[str, object], key: str, code: str, *, allow_zero: bool = False) -> float:
    if key not in raw:
        raise ValueError(f"{code} 缺少行情字段 {key}")
    val = raw[key]
    if type(val) is bool:
        raise ValueError(f"{code} 字段 {key} 不能为布尔值")
    if isinstance(val, (int, float)):
        num = float(val)
    elif isinstance(val, str) and val.strip():
        try:
            num = float(val.strip())
        except ValueError as exc:
            raise ValueError(f"{code} 字段 {key} 数值无效：{val}") from exc
    else:
        raise ValueError(f"{code} 字段 {key} 须为有效数值")
    if not isfinite(num) or (num < 0.0 if allow_zero else num <= 0.0):
        raise ValueError(f"{code} 字段 {key} 超出有效正数范围：{val}")
    return num


def read_pool_csv(source: str | bytes | os.PathLike[str], expected_day: str) -> dict[str, str]:
    """解析带日期的个人股票名单 CSV（支持 date,code,name 列或文件名标注 YYYY-MM-DD 的 code,name）。"""
    day = _parse_iso_day(expected_day, "目标快照日期")
    filename_dates: list[str] = []
    if isinstance(source, os.PathLike):
        path = Path(source)
        filename_dates = [_parse_iso_day(m, "名单文件名日期") for m in _DATE_IN_NAME_RE.findall(path.name)]
        text = path.read_text(encoding="utf-8-sig")
    elif isinstance(source, bytes):
        text = source.decode("utf-8-sig")
    elif isinstance(source, str):
        text = source.lstrip("\ufeff")
    else:
        raise ValueError("不支持的个人名单 CSV 输入类型")

    if len(set(filename_dates)) > 1:
        raise ValueError("名单文件名包含多个不同日期，无法唯一定位生效日")
    file_day = filename_dates[0] if filename_dates else None
    if file_day is not None and file_day != day:
        raise ValueError(f"名单文件日期 {file_day} 与快照日期 {day} 不一致，禁止跨日回套成员")

    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ValueError("个人名单 CSV 缺少表头")
    field_map = {field.strip(): field for field in reader.fieldnames if field is not None and field.strip()}
    if "code" not in field_map or "name" not in field_map:
        raise ValueError("个人名单 CSV 须包含 code,name 列")
    has_date_col = "date" in field_map
    if not has_date_col and file_day is None:
        raise ValueError("个人名单 CSV 须包含 date 列或以 YYYY-MM-DD 文件名标明生效日，禁止无日期回套成员")

    code_col = field_map["code"]
    name_col = field_map["name"]
    date_col = field_map["date"] if has_date_col else None

    members: dict[str, str] = {}
    seen_dates: set[str] = set()
    for raw_row in reader:
        if all(v is None or not str(v).strip() for v in raw_row.values()):
            continue
        if date_col is not None:
            row_day = _parse_iso_day(raw_row[date_col].strip() if isinstance(raw_row[date_col], str) else raw_row[date_col], "名单行日期")
            seen_dates.add(row_day)
        code_raw = raw_row[code_col]
        name_raw = raw_row[name_col]
        code = _parse_symbol(code_raw)
        if not isinstance(name_raw, str) or not name_raw.strip():
            raise ValueError(f"{code} 缺少有效股票名称")
        if code in members:
            raise ValueError(f"个人名单存在重复股票代码：{code}")
        members[code] = name_raw.strip()

    if has_date_col:
        if len(seen_dates) > 1:
            raise ValueError(f"个人名单内混杂多个日期：{sorted(seen_dates)}")
        if seen_dates and seen_dates != {day}:
            actual = next(iter(seen_dates))
            raise ValueError(f"个人名单日期为 {actual}，与当前快照日期 {day} 不一致，禁止回套成员")

    if not members:
        raise ValueError("个人名单不能为空")
    return members


def _normalize_members(members: object, expected_day: str) -> dict[str, str]:
    if isinstance(members, (str, bytes, os.PathLike)):
        return read_pool_csv(members, expected_day)

    if isinstance(members, Mapping):
        if "date" in members and "members" in members and len(members) == 2:
            wrapper_day = _parse_iso_day(members["date"], "名单日期")
            if wrapper_day != expected_day:
                raise ValueError(f"个人名单日期为 {wrapper_day}，与当前快照日期 {expected_day} 不一致")
            return _normalize_members(members["members"], expected_day)
        parsed_map: dict[str, str] = {}
        for raw_code, raw_name in members.items():
            code = _parse_symbol(raw_code)
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ValueError(f"{code} 缺少有效股票名称")
            if code in parsed_map:
                raise ValueError(f"个人名单存在重复股票代码：{code}")
            parsed_map[code] = raw_name.strip()
        if not parsed_map:
            raise ValueError("个人名单不能为空")
        return parsed_map

    if isinstance(members, Iterable):
        parsed_seq: dict[str, str] = {}
        has_any_date = False
        has_missing_date = False
        for item in members:
            if isinstance(item, Mapping):
                if "code" not in item or "name" not in item:
                    raise ValueError("名单条目须包含 code 与 name")
                if "date" in item and item["date"] is not None:
                    has_any_date = True
                    item_day = _parse_iso_day(item["date"], "名单条目日期")
                    if item_day != expected_day:
                        raise ValueError(f"个人名单日期为 {item_day}，与当前快照日期 {expected_day} 不一致")
                else:
                    has_missing_date = True
                raw_code, raw_name = item["code"], item["name"]
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                has_missing_date = True
                raw_code, raw_name = item
            else:
                raise ValueError("名单序列元素须为包含 code/name 的字典或二元组")
            code = _parse_symbol(raw_code)
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ValueError(f"{code} 缺少有效股票名称")
            if code in parsed_seq:
                raise ValueError(f"个人名单存在重复股票代码：{code}")
            parsed_seq[code] = raw_name.strip()
        if has_any_date and has_missing_date:
            raise ValueError("名单条目日期列不完整")
        if not parsed_seq:
            raise ValueError("个人名单不能为空")
        return parsed_seq

    raise ValueError("不支持的 members 输入格式")


def _validate_stock_quote_dict(raw: Mapping[str, object], expected_day: str, *, require_history: bool) -> dict:
    if "code" not in raw or "tradable" not in raw or "is_st" not in raw:
        raise ValueError("股票行情缺少 code、tradable 或 is_st 字段")
    code = _parse_symbol(raw["code"])
    if "date" in raw and raw["date"] is not None:
        q_day = _parse_iso_day(raw["date"], f"{code} 行情日期")
        if q_day != expected_day:
            raise ValueError(f"{code} 当日报价日期 {q_day} 与快照日期 {expected_day} 不一致")

    open_p = _parse_number(raw, "open", code)
    high_p = _parse_number(raw, "high", code)
    low_p = _parse_number(raw, "low", code)
    close_p = _parse_number(raw, "close", code)
    prev_close = _parse_number(raw, "previous_close", code, allow_zero=True)
    volume = _parse_number(raw, "volume", code, allow_zero=True)
    if low_p > min(open_p, close_p) or high_p < max(open_p, close_p):
        raise ValueError(f"{code} 高开低收价格关系矛盾")
    tradable = _parse_bool_token(raw["tradable"], f"{code} tradable")
    is_st = _parse_bool_token(raw["is_st"], f"{code} is_st")

    cleaned: dict = {
        "code": code,
        "date": expected_day,
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "close": close_p,
        "previous_close": prev_close,
        "volume": volume,
        "tradable": tradable,
        "is_st": is_st,
    }
    if "name" in raw and isinstance(raw["name"], str) and raw["name"].strip():
        cleaned["name"] = raw["name"].strip()
    if "adjusted_close" in raw and raw["adjusted_close"] is not None:
        cleaned["adjusted_close"] = _parse_number(raw, "adjusted_close", code)

    has_history = "history" in raw and raw["history"] is not None
    if require_history and not has_history:
        raise ValueError(f"{code} 缺少按交易日对齐的 history 复权序列（单日跟踪报价不可充当完整历史）")

    if has_history:
        raw_hist = raw["history"]
        if not isinstance(raw_hist, list) or not raw_hist:
            raise ValueError(f"{code} history 不能为空")
        norm_hist: list[dict] = []
        prev_bar_day: str | None = None
        for bar in raw_hist:
            if not isinstance(bar, Mapping) or "date" not in bar or "adjusted_close" not in bar:
                raise ValueError(f"{code} history 条目缺少 date 或 adjusted_close")
            b_day = _parse_iso_day(bar["date"], f"{code} 历史K线日期")
            if prev_bar_day is not None and b_day <= prev_bar_day:
                raise ValueError(f"{code} history 日期未严格递增或存在重复：{b_day}")
            if b_day > expected_day:
                raise ValueError(f"{code} history 混入未来日期行情：{b_day} > {expected_day}")
            adj_c = _parse_number(bar, "adjusted_close", code)
            norm_hist.append({"date": b_day, "adjusted_close": adj_c})
            prev_bar_day = b_day
        if norm_hist[-1]["date"] != expected_day:
            raise ValueError(f"{code} history 最新日期为 {norm_hist[-1]['date']}，缺少 {expected_day} 当日收盘")
        cleaned["history"] = norm_hist
        cleaned["closes"] = [item["adjusted_close"] for item in norm_hist]
    elif "closes" in raw and raw["closes"] is not None:
        raw_closes = raw["closes"]
        if not isinstance(raw_closes, list) or not raw_closes:
            raise ValueError(f"{code} closes 不能为空")
        closes: list[float] = []
        for val in raw_closes:
            if type(val) is bool or not isinstance(val, (int, float)) or not isfinite(float(val)) or float(val) <= 0.0:
                raise ValueError(f"{code} closes 含无效价格：{val}")
            closes.append(float(val))
        cleaned["closes"] = closes
    else:
        raise ValueError(f"{code} 缺少可用于独立排序的历史价格序列")

    return cleaned


def _parse_quotes_csv_text(text: str, expected_day: str, *, require_history: bool) -> dict[str, dict]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if reader.fieldnames is None:
        raise ValueError("外部历史行情 CSV 缺少表头")
    fields = {f.strip(): f for f in reader.fieldnames if f is not None and f.strip()}
    required_cols = ("code", "date", "open", "high", "low", "close", "adjusted_close", "volume", "tradable", "is_st")
    missing_cols = [col for col in required_cols if col not in fields]
    if missing_cols:
        raise ValueError(f"外部历史行情 CSV 缺少必要列：{missing_cols}")
    has_prev_close = "previous_close" in fields
    has_asof = "asof" in fields
    has_name = "name" in fields

    grouped_rows: dict[str, list[dict]] = {}
    for raw_row in reader:
        if all(v is None or not str(v).strip() for v in raw_row.values()):
            continue
        if has_asof:
            asof_day = _parse_iso_day(str(raw_row[fields["asof"]]).strip(), "行情文件 asof 日期")
            if asof_day != expected_day:
                raise ValueError(f"行情文件 asof 日期 {asof_day} 与快照日期 {expected_day} 不符")
        code = _parse_symbol(raw_row[fields["code"]])
        b_day = _parse_iso_day(str(raw_row[fields["date"]]).strip(), f"{code} 行情日期")
        if b_day > expected_day:
            raise ValueError(f"{code} 外部行情文件混入未来日期：{b_day} > {expected_day}")
        open_p = _parse_number(raw_row, fields["open"], code)
        high_p = _parse_number(raw_row, fields["high"], code)
        low_p = _parse_number(raw_row, fields["low"], code)
        close_p = _parse_number(raw_row, fields["close"], code)
        adj_c = _parse_number(raw_row, fields["adjusted_close"], code)
        vol = _parse_number(raw_row, fields["volume"], code, allow_zero=True)
        tradable = _parse_bool_token(raw_row[fields["tradable"]], f"{code} tradable")
        is_st = _parse_bool_token(raw_row[fields["is_st"]], f"{code} is_st")
        prev_c = _parse_number(raw_row, fields["previous_close"], code, allow_zero=True) if has_prev_close else None
        name_val = str(raw_row[fields["name"]]).strip() if has_name and raw_row[fields["name"]] is not None else code
        grouped_rows.setdefault(code, []).append(
            {
                "code": code,
                "name": name_val,
                "date": b_day,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "previous_close": prev_c,
                "adjusted_close": adj_c,
                "volume": vol,
                "tradable": tradable,
                "is_st": is_st,
            }
        )

    parsed: dict[str, dict] = {}
    for code, bars in grouped_rows.items():
        bars.sort(key=lambda item: item["date"])
        for idx in range(len(bars)):
            if idx > 0 and bars[idx]["date"] == bars[idx - 1]["date"]:
                raise ValueError(f"{code} 外部行情存在重复日期：{bars[idx]['date']}")
            if bars[idx]["previous_close"] is None:
                bars[idx]["previous_close"] = bars[idx - 1]["close"] if idx > 0 else bars[idx]["close"]
        last = bars[-1]
        if last["date"] != expected_day:
            raise ValueError(f"{code} 外部行情缺少 {expected_day} 当日收盘记录")
        candidate = dict(
            last,
            history=[{"date": b["date"], "adjusted_close": b["adjusted_close"]} for b in bars],
            closes=[b["adjusted_close"] for b in bars],
        )
        parsed[code] = _validate_stock_quote_dict(candidate, expected_day, require_history=require_history)
    return parsed


def load_extra_quotes(
    extra_quotes: object,
    expected_day: str,
    *,
    require_history: bool,
) -> dict[str, dict]:
    """加载并校验池外独立行情（支持字典序列、映射，或本地授权 CSV / JSON 历史行情文件）。"""
    if extra_quotes is None:
        return {}

    if isinstance(extra_quotes, (str, bytes, os.PathLike)):
        if isinstance(extra_quotes, os.PathLike):
            path = Path(extra_quotes)
            file_dates = [_parse_iso_day(m, "行情文件名日期") for m in _DATE_IN_NAME_RE.findall(path.name)]
            if len(set(file_dates)) > 1:
                raise ValueError("外部行情文件名包含多个不同日期")
            if file_dates and file_dates[0] != expected_day:
                raise ValueError(f"外部行情文件日期 {file_dates[0]} 与快照日期 {expected_day} 不一致")
            text = path.read_text(encoding="utf-8-sig")
            is_json = path.suffix.lower() == ".json" or text.lstrip().startswith(("{", "["))
        elif isinstance(extra_quotes, bytes):
            text = extra_quotes.decode("utf-8-sig")
            is_json = text.lstrip().startswith(("{", "["))
        else:
            text = extra_quotes.lstrip("\ufeff")
            is_json = text.lstrip().startswith(("{", "["))

        if is_json:
            decoded = json.loads(text)
            if isinstance(decoded, Mapping):
                if "date" in decoded:
                    j_day = _parse_iso_day(decoded["date"], "外部行情 JSON 日期")
                    if j_day != expected_day:
                        raise ValueError(f"外部行情 JSON 日期 {j_day} 与快照日期 {expected_day} 不一致")
                if "stocks" not in decoded or not isinstance(decoded["stocks"], list):
                    raise ValueError("外部行情 JSON 对象须包含 stocks 列表")
                return load_extra_quotes(decoded["stocks"], expected_day, require_history=require_history)
            if isinstance(decoded, list):
                return load_extra_quotes(decoded, expected_day, require_history=require_history)
            raise ValueError("外部行情 JSON 顶层须为列表或含 stocks 的对象")
        return _parse_quotes_csv_text(text, expected_day, require_history=require_history)

    if isinstance(extra_quotes, Mapping):
        by_code: dict[str, dict] = {}
        for key, val in extra_quotes.items():
            if not isinstance(val, Mapping):
                raise ValueError("extra_quotes 映射值须为行情字典")
            q = _validate_stock_quote_dict(val, expected_day, require_history=require_history)
            if _parse_symbol(key) != q["code"]:
                raise ValueError(f"extra_quotes 键 {key} 与内部代码 {q['code']} 不一致")
            by_code[q["code"]] = q
        return by_code

    if isinstance(extra_quotes, Iterable):
        result: dict[str, dict] = {}
        for item in extra_quotes:
            if not isinstance(item, Mapping):
                raise ValueError("extra_quotes 序列元素须为行情字典")
            q = _validate_stock_quote_dict(item, expected_day, require_history=require_history)
            if q["code"] in result:
                raise ValueError(f"extra_quotes 存在重复股票代码：{q['code']}")
            result[q["code"]] = q
        return result

    raise ValueError("不支持的 extra_quotes 输入格式")


def init_pools(db: sqlite3.Connection) -> None:
    """在调用方事务内幂等初始化整份扩展名单按日归档表及防篡改触发器。"""
    statements = (
        """
        CREATE TABLE IF NOT EXISTS pool_archives(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            day TEXT NOT NULL,
            stock_count INTEGER NOT NULL CHECK (stock_count > 0),
            members_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            payload BLOB NOT NULL,
            UNIQUE(name, day)
        )
        """,
        """
        CREATE TRIGGER IF NOT EXISTS trg_pool_archives_immutable_upd
        BEFORE UPDATE ON pool_archives
        BEGIN
            SELECT RAISE(ABORT, '已归档扩展名单快照不可覆盖修改');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS trg_pool_archives_immutable_del
        BEFORE DELETE ON pool_archives
        BEGIN
            SELECT RAISE(ABORT, '已归档扩展名单快照不可删除');
        END
        """,
    )
    for sql in statements:
        db.execute(sql)


def _members_digest(members: Mapping[str, str]) -> str:
    canonical = json.dumps(sorted(members.items()), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def publish_pool(
    db: sqlite3.Connection,
    name: str,
    snapshot: dict,
    members: object,
    extra_quotes: object = (),
) -> dict:
    """校验整份扩展名单在当日的完整行情覆盖，生成仅含观察意见（watch）的独立池内排名并按日封存。"""
    if not isinstance(snapshot, Mapping) or "date" not in snapshot or "stocks" not in snapshot:
        raise ValueError("主快照缺少 date 或 stocks")
    day = _parse_iso_day(snapshot["date"], "主快照日期")
    main_universe = str(snapshot["universe"]) if "universe" in snapshot and snapshot["universe"] is not None else None
    pool_name = normalize_pool_name(name, main_universe)

    has_market_dates = "market_dates" in snapshot and snapshot["market_dates"] is not None
    market_dates: list[str] | None = None
    if has_market_dates:
        raw_dates = snapshot["market_dates"]
        if not isinstance(raw_dates, list) or not raw_dates:
            raise ValueError("主快照 market_dates 须为非空日期列表")
        market_dates = [_parse_iso_day(d, "主快照交易日历") for d in raw_dates]
        if market_dates[-1] != day:
            raise ValueError(f"主快照 market_dates 末尾日期 {market_dates[-1]} 与快照日 {day} 不符")

    raw_main_stocks = snapshot["stocks"]
    if not isinstance(raw_main_stocks, list):
        raise ValueError("主快照 stocks 须为列表")
    main_by_code: dict[str, dict] = {}
    for item in raw_main_stocks:
        if not isinstance(item, Mapping):
            raise ValueError("主快照股票条目须为字典")
        validated = _validate_stock_quote_dict(item, day, require_history=has_market_dates)
        if validated["code"] in main_by_code:
            raise ValueError(f"主快照存在重复股票代码：{validated['code']}")
        main_by_code[validated["code"]] = validated

    parsed_members = _normalize_members(members, day)
    digest = _members_digest(parsed_members)

    extra_by_code = load_extra_quotes(extra_quotes, day, require_history=has_market_dates)

    min_anchor_day = market_dates[-min(live_quant.HORIZONS) - 1] if market_dates is not None and len(market_dates) > min(live_quant.HORIZONS) else None
    for code, ext_bar in extra_by_code.items():
        if code in main_by_code and abs(ext_bar["close"] - main_by_code[code]["close"]) > 1e-4:
            raise ValueError(f"{code} 外部报价收盘价与当日主快照不一致，拒绝混淆行情来源")
        if min_anchor_day is not None:
            hist_dates = {b["date"] for b in ext_bar["history"]}
            if min_anchor_day not in hist_dates:
                raise ValueError(f"{code} 外部历史行情缺少至少 5 日回看锚点 {min_anchor_day}，拒绝静默漏排")
        elif len(ext_bar["closes"]) <= min(live_quant.HORIZONS):
            raise ValueError(f"{code} 外部历史行情长度不足 6 个交易日，无法计算最短观察期涨幅")

    missing_codes: list[str] = []
    pool_stocks: list[dict] = []
    for code, member_name in sorted(parsed_members.items()):
        if code in main_by_code:
            stock_entry = dict(main_by_code[code], name=member_name)
            pool_stocks.append(stock_entry)
        elif code in extra_by_code:
            stock_entry = dict(extra_by_code[code], name=member_name)
            pool_stocks.append(stock_entry)
        else:
            missing_codes.append(code)

    if missing_codes:
        raise ValueError(
            f"扩展名单「{pool_name}」在 {day} 行情覆盖不完整（严禁静默删票），缺少代码：{missing_codes}"
        )

    source_label = str(snapshot["source"]) if "source" in snapshot and snapshot["source"] is not None else "快照行情"
    pool_snapshot: dict = {
        "date": day,
        "universe": pool_name,
        "source": source_label,
        "stocks": pool_stocks,
    }
    if market_dates is not None:
        pool_snapshot["market_dates"] = market_dates

    # 扩展名单绝不传入主池验证证据（evidence=None），所有名次仅作独立观察（decision == 'watch'）。
    raw_rankings = live_quant.rank_day(pool_snapshot, evidence=None)
    for horizon_rows in raw_rankings.values():
        for row in horizon_rows:
            if row["decision"] != "watch" or row["evidence"] is not None:
                raise RuntimeError("扩展名单未完成独立样本外验证，严禁输出考虑买入信号")

    record = {
        "name": pool_name,
        "date": day,
        "stock_count": len(pool_stocks),
        "rankings": raw_rankings,
    }
    packed = _encode_payload(record)
    normalized_record = _decode_payload(packed)

    existing = db.execute(
        "SELECT members_sha256, payload FROM pool_archives WHERE name = ? AND day = ?",
        (pool_name, day),
    ).fetchone()
    if existing is not None:
        stored = _decode_payload(existing["payload"])
        if str(existing["members_sha256"]) != digest or stored != normalized_record:
            raise ValueError(f"扩展名单「{pool_name}」在 {day} 已归档，保留既有快照禁止覆盖")
        return stored

    db.execute(
        """
        INSERT INTO pool_archives(name, day, stock_count, members_sha256, created_at, payload)
        VALUES(?, ?, ?, ?, ?, ?)
        """,
        (pool_name, day, len(pool_stocks), digest, _utc_now_iso(), packed),
    )
    return normalized_record


def _pool_summary_readonly(db: sqlite3.Connection, day: str) -> dict:
    """内部只读快速路径：返回进程级缓存的不可变假定扩展名单字典（严禁调用方原地修改）。"""
    target_day = _parse_iso_day(day, "查询日期")
    rows = db.execute(
        "SELECT payload FROM pool_archives WHERE day = ? ORDER BY id ASC",
        (target_day,),
    ).fetchall()
    return {"pools": [_decode_readonly_pool(row["payload"]) for row in rows]}


def pool_summary(db: sqlite3.Connection, day: str) -> dict:
    """按指定交易日读取当日已完整归档的全部扩展名单及各自独立排序；返回隔离副本防跨库/跨请求污染。"""
    target_day = _parse_iso_day(day, "查询日期")
    rows = db.execute(
        "SELECT payload FROM pool_archives WHERE day = ? ORDER BY id ASC",
        (target_day,),
    ).fetchall()
    return {"pools": [_decode_payload(row["payload"]) for row in rows]}
