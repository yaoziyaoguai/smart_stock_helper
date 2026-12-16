"""同花顺近十个交易日未复权日线，只读取指定交易日和名单。"""
import http.client
import math
from urllib.parse import urlsplit

import hithink_observation as obs
import provider_hithink as th

MAX_BYTES = 16 * 1024 * 1024
COLUMNS = ("thscode", "currency", "interval", "adjusted", "date_ms", "close_price", "volume")


def _download(url):
    # 下载地址是短时凭据。只发往已核实的文件域名，不带 API Key，不跟随跳转，不记录原始异常。
    conn = http.client.HTTPSConnection("o.thsi.cn", timeout=20)
    try:
        conn.request("GET", url.path + ("?" + url.query if url.query else ""))
        with conn.getresponse() as resp:
            if resp.status == 429:
                raise th.StopCollection("同花顺文件服务限流")
            if resp.status != 200:
                raise th.TemporarySourceError(f"日线文件 HTTP {resp.status}")
            raw = resp.read(MAX_BYTES + 1)
    except (OSError, http.client.HTTPException, UnicodeError):
        raise th.TemporarySourceError("日线文件下载中断") from None
    finally:
        conn.close()
    if len(raw) > MAX_BYTES:
        raise th.SourceError("日线文件超出大小限制")
    return raw


def _file_url(data):
    value = data.get("presigned_url")
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        raise th.SourceError("同花顺日线链接无效")
    try:
        url = urlsplit(value)
    except ValueError:
        raise th.SourceError("同花顺日线链接无效") from None
    if (url.scheme != "https" or url.netloc != "o.thsi.cn" or not url.path.startswith("/")
            or url.path.startswith("//") or url.fragment or " " in value or len(value) > 8192):
        raise th.SourceError("同花顺日线文件地址待核")
    return url


def parse(raw, codes, today):
    import pyarrow as pa
    import pyarrow.parquet as pq

    wanted = set(codes)
    midnight = int(today.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    bars = {}
    try:
        with pq.ParquetFile(pa.BufferReader(raw), thrift_string_size_limit=65536,
                            thrift_container_size_limit=8192, arrow_extensions_enabled=False) as f:
            meta = f.metadata
            if (not 0 < meta.num_rows <= 350000 or meta.num_columns > 32 or meta.num_row_groups > 128
                    or sum(meta.row_group(i).total_byte_size for i in range(meta.num_row_groups)) > 96*1024*1024):
                raise th.SourceError("日线文件数据规模异常")
            schema = f.schema_arrow
            if (len(set(schema.names)) != len(schema.names)
                    or not all(k in schema.names for k in COLUMNS)
                    or not all(pa.types.is_string(schema.field(k).type) for k in COLUMNS[:4])
                    or not pa.types.is_int64(schema.field("date_ms").type)
                    or not all(pa.types.is_float64(schema.field(k).type) for k in COLUMNS[-2:])):
                raise th.SourceError("日线文件字段或类型不符")
            for batch in f.iter_batches(8192, columns=list(COLUMNS), use_threads=False):
                for row in batch.to_pylist():
                    code = row["thscode"]
                    if code not in wanted or row["date_ms"] != midnight:
                        continue
                    if (code in bars or row["currency"] != "CNY" or row["interval"] != "1d"
                            or row["adjusted"] != "none"):
                        raise th.SourceError("日线文件重复或价格口径不符")
                    volume = row["volume"]
                    close = th._number(row["close_price"])
                    bar = {"daily_fen": obs._fen(close)}
                    if not volume or not math.isfinite(volume) or volume <= 0:
                        bar["reason"] = "无有效成交量，交易状态待核"
                    bars[code] = bar
    except (pa.ArrowException, OSError, OverflowError, UnicodeError):
        raise th.SourceError("日线文件解析失败") from None
    return bars


def daily_bars(meter, codes, started):
    data = meter("dump/market-dumps/daily-k-10d/download-url", {})
    url = _file_url(data)
    raw = meter.counted("dump/daily-k-10d-file", lambda: _download(url))
    return parse(raw, codes, started)
