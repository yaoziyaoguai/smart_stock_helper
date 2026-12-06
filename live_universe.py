"""读取中证发布的带日期沪深 300 名单。"""
import hashlib
import re
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

CSI_URL = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/000300cons.xls"


def read_members(data, day):
    import xlrd

    book = xlrd.open_workbook(file_contents=data)
    sheet = book.sheet_by_index(0)
    headers = [str(name).replace(" ", "") for name in sheet.row_values(0)]
    headers = [re.split(r"[^\u4e00-\u9fff]", field, maxsplit=1)[0] for field in headers]
    keys = ("日期", "指数代码", "成份券代码", "成份券名称", "交易所")
    cols = []
    for key in keys:
        matches = [i for i, field in enumerate(headers) if field == key]
        if len(matches) != 1:
            raise ValueError(f"中证名单应有且仅有一列 {key}")
        cols.append(matches[0])
    markets = {"上海证券交易所": "sh", "深圳证券交易所": "sz"}
    members = {}
    file_dates = set()
    if sheet.nrows != 301:
        raise ValueError("中证名单应包含 300 只股票")
    for idx in range(1, sheet.nrows):
        raw_date, index_code, ticker, name, exchange = [sheet.cell_value(idx, i) for i in cols]
        day_str = datetime.strptime(str(raw_date).split(".")[0], "%Y%m%d").date().isoformat()
        file_dates.add(day_str)
        code = str(ticker).split(".")[0].zfill(6)
        if str(index_code).split(".")[0].zfill(6) != "000300" or not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("名单中的指数或股票代码无效")
        if exchange not in markets:
            raise ValueError(f"沪深300名单含未知交易所 {exchange}")
        symbol = markets[exchange] + "." + code
        if symbol in members or not str(name).strip():
            raise ValueError("名单中有重复代码或缺少名称")
        members[symbol] = str(name).strip()
    if len(file_dates) != 1:
        raise ValueError("名单内日期不一致")
    if file_dates != {day}:
        raise ValueError(f"名单日期为 {next(iter(file_dates))}，请求的是 {day}")
    return members


def load_members(day, path=None):
    if path is None:
        request = Request(CSI_URL, headers={"User-Agent": "Guanshi/1.0"})
        with urlopen(request, timeout=25) as response:
            raw = response.read(2_000_001)
        source = CSI_URL
    else:
        raw = Path(path).read_bytes()
        source = "本地指定的带日期中证格式文件"
    if len(raw) > 2_000_000:
        raise ValueError("名单文件超出预期大小")
    return read_members(raw, day), {"source": source, "date": day, "sha256": hashlib.sha256(raw).hexdigest()}
