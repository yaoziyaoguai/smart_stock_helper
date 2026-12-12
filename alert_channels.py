"""业务回执只证明渠道接收，不代表已读；不保留渠道返回的自由文本。"""
import json


_NUMERIC = {'feishu': ('code', 0), 'wecom': ('errcode', 0), 'dingtalk': ('errcode', 0), 'bark': ('code', 200)}
_UNKNOWN = ('unknown', '未取得可核验的业务回执，请先在渠道侧核对')


def receipt(channel: str, http_code: int, body: str) -> tuple[str, str]:
    """通用 JSON Webhook 约定以布尔值 ok 明确确认是否接收。"""
    if http_code in (429, 503):
        return 'retry', f'HTTP {http_code}，渠道限流或暂不可用'
    if not 200 <= http_code < 300:
        return 'failed', f'HTTP {http_code}，请检查目标地址和渠道权限'
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return _UNKNOWN
    if not isinstance(data, dict):
        return _UNKNOWN
    if channel in ('telegram', 'webhook'):
        if data.get('ok') is True:
            return 'accepted', ''
        if data.get('ok') is not False:
            return _UNKNOWN
        code = data.get('error_code')
    else:
        field, success = _NUMERIC[channel]
        code = data.get(field)
        if type(code) is not int:
            return _UNKNOWN
        if code == success:
            return 'accepted', ''
    if channel == 'feishu' and code == 19024:
        return 'failed', '飞书拒绝（19024），请核对机器人关键词设置'
    label = f'（{code}）' if type(code) is int and 0 <= code < 10**10 else ''
    return 'failed', f'渠道拒绝{label}，请检查目标、密钥及安全设置'
