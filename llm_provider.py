"""可扩展的模型 Provider 适配与安全配置存储（支持 Gemini、OpenAI 兼容接口与本机 Ollama）。"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import http.client
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

import db_backend


class ProviderError(RuntimeError):
    """模型 Provider 配置、鉴权、协议或连通性异常；可附带已产生的上游用量与脱敏提示。"""

    def __init__(
        self,
        message: str,
        *,
        usage: "UsageStats | None" = None,
        public_message: str | None = None,
    ):
        super().__init__(message)
        self.usage = usage
        self.public_message = public_message if public_message is not None else message


PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
# 严格白名单限制可绑定的密钥环境变量，彻底阻断 DATABASE_URL 等敏感容器环境变量外泄。
ALLOWED_API_KEY_ENVS = frozenset({
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "DASHSCOPE_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "MOONSHOT_API_KEY",
    "ZHIPU_API_KEY",
})
PROVIDER_TYPES = ("gemini", "openai_compat", "ollama")
THINKING_LEVELS = ("", "low", "medium", "high", "xhigh")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_HTTP_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_HTTP_ERROR_BYTES = 65536
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_LLM_SSL_CTX = ssl.create_default_context()

DEFAULT_BASE_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openai_compat": "https://api.openai.com/v1",
    "ollama": "http://127.0.0.1:11434",
}

PRESETS = (
    {
        "preset": "gemini",
        "id": "gemini-ultra",
        "label": "Google Gemini 4 Neon (High Thinking)",
        "type": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-4-neon",
        "thinking_level": "high",
        "api_key_env": "GEMINI_API_KEY",
    },
    {
        "preset": "deepseek",
        "id": "deepseek",
        "label": "DeepSeek",
        "type": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    {
        "preset": "openai",
        "id": "openai",
        "label": "OpenAI",
        "type": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4.1-mini",
        "api_key_env": "OPENAI_API_KEY",
    },
    {
        "preset": "qwen",
        "id": "qwen-dashscope",
        "label": "通义千问 (DashScope)",
        "type": "openai_compat",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "api_key_env": "DASHSCOPE_API_KEY",
    },
    {
        "preset": "openrouter",
        "id": "openrouter",
        "label": "OpenRouter",
        "type": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "google/gemini-2.5-flash",
        "api_key_env": "OPENROUTER_API_KEY",
    },
    {
        "preset": "ollama",
        "id": "ollama-local",
        "label": "本机 Ollama",
        "type": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "model": "qwen2.5:7b",
        "api_key_env": "",
    },
    {
        "preset": "custom",
        "id": "custom-llm",
        "label": "自定义 OpenAI 兼容接口",
        "type": "openai_compat",
        "base_url": "",
        "model": "",
        "api_key_env": "",
    },
)


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict


@dataclass(frozen=True, slots=True)
class UsageStats:
    """单次或累计模型调用的 Token 消耗明细（用于按用户核算 Gemini / 外部 API 美元额度）。"""

    prompt_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    cached_tokens: int = 0
    estimated: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.output_tokens + self.thought_tokens

    def __add__(self, other: "UsageStats") -> "UsageStats":
        return UsageStats(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            thought_tokens=self.thought_tokens + other.thought_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            estimated=self.estimated or other.estimated,
        )


def is_metered_provider(provider_type: str) -> bool:
    """仅外部按量计费协议计入美元配额；本机 Ollama 不消耗外部美元额度。"""
    return provider_type != "ollama"


def _pricing_per_million_usd(provider_type: str, model: str) -> tuple[float, float, float]:
    """返回 (input_usd, output_usd, cached_input_usd) 每百万 Token 保守单价（覆盖直连与 OpenRouter 等兼容网关）。"""
    if provider_type == "ollama":
        return (0.0, 0.0, 0.0)
    m = model.strip().lower()
    if "gemini-4-carbon" in m or "gemini-4-argon" in m:
        return (4.00, 20.00, 0.20)
    if "gemini-4-neon" in m or "neon" in m:
        return (3.00, 15.00, 0.15)
    if "gemini-4-hydrogen" in m:
        return (1.50, 7.50, 0.075)
    if "o1-pro" in m or "o3-pro" in m:
        return (150.00, 600.00, 15.00)
    if "gpt-4.5" in m:
        return (75.00, 150.00, 37.50)
    if "claude-opus" in m or "opus-5" in m or "opus-4" in m:
        return (15.00, 75.00, 1.50)
    if "claude-sonnet" in m or "sonnet-5" in m or "sonnet-4" in m:
        return (3.00, 15.00, 0.30)
    if "flash-lite" in m:
        return (0.25, 1.50, 0.025)
    if "flash" in m:
        return (0.50, 3.00, 0.05)
    if "gemini" in m and "pro" in m:
        return (2.50, 15.00, 0.25)
    if provider_type == "gemini":
        return (3.00, 15.00, 0.15)
    if "deepseek" in m:
        return (0.50, 2.00, 0.05)
    if "mini" in m or "haiku" in m:
        return (0.50, 2.00, 0.05)
    return (2.00, 10.00, 0.20)


def estimate_cost_usd(provider_type: str, model: str, usage: UsageStats) -> float:
    """按保守单价估算本次调用的美元成本；Gemini 思考 Token 按输出价计费，超 200k 长上下文按 2× 保守计费。"""
    if not is_metered_provider(provider_type):
        return 0.0
    in_rate, out_rate, cache_rate = _pricing_per_million_usd(provider_type, model)
    if ("gemini" in model.strip().lower() or provider_type == "gemini") and usage.prompt_tokens > 200_000:
        in_rate *= 2.0
        out_rate *= 2.0
        cache_rate *= 2.0
    cached = min(max(0, usage.cached_tokens), max(0, usage.prompt_tokens))
    billable_prompt = max(0, usage.prompt_tokens) - cached
    billable_output = max(0, usage.output_tokens) + max(0, usage.thought_tokens)
    cost = (
        billable_prompt * in_rate
        + cached * cache_rate
        + billable_output * out_rate
    ) / 1_000_000.0
    if cost <= 0.0 and usage.total_tokens > 0:
        return 0.000001
    return round(cost, 6)


def estimate_steps_cost_usd(provider_type: str, model: str, steps: list[UsageStats]) -> float:
    """按每轮独立 API 请求分别计算美元成本并汇总，避免多轮合并 prompt_tokens 误触发单请求 >200k 的 2× 长上下文费率。"""
    if not is_metered_provider(provider_type) or not steps:
        return 0.0
    return round(sum(estimate_cost_usd(provider_type, model, u) for u in steps), 6)


def estimate_max_call_cost_usd(
    config: "ProviderConfig",
    *,
    input_chars: int = 8000,
    tool_schema_chars: int = 0,
    max_output_tokens: int | None = None,
    max_turns: int = 1,
) -> float:
    """按模型单价、工具 Schema 开销与实际最大输出 Token 上限计算单次请求的并发预扣上限（美元）。"""
    if not is_metered_provider(config.type):
        return 0.0
    if max_output_tokens is None:
        if config.type == "gemini":
            max_output_tokens = 16384 if config.effective_thinking_level() is not None else 4096
        else:
            max_output_tokens = 4096
    turns = max(1, int(max_turns))
    per_turn_prompt = max(500, int(input_chars) + max(0, int(tool_schema_chars)))
    est_prompt = per_turn_prompt * turns
    est_out = max(256, int(max_output_tokens)) * turns
    in_rate, out_rate, _ = _pricing_per_million_usd(config.type, config.model)
    if ("gemini" in config.model.strip().lower() or config.type == "gemini") and per_turn_prompt > 200_000:
        in_rate *= 2.0
        out_rate *= 2.0
    return round(max(0.05, (est_prompt * in_rate + est_out * out_rate) / 1_000_000.0), 4)


def _nonneg_int(raw: object) -> int:
    if type(raw) is int and raw > 0:
        return raw
    return 0


def _conservative_tokens(text: str) -> int:
    # 中文场景约 0.7-1.0 token/字，上游缺省 usageMetadata 时按 0.75 token/字符保守封顶估算，防止零扣费绕过。
    if not text:
        return 0
    return max(1, (len(text) * 3 + 3) // 4)


def _extract_gemini_usage(data: dict, input_text: str, output_text: str) -> UsageStats:
    meta = data.get("usageMetadata")
    if isinstance(meta, dict):
        prompt = _nonneg_int(meta.get("promptTokenCount"))
        cached = min(prompt, _nonneg_int(meta.get("cachedContentTokenCount")))
        output = _nonneg_int(meta.get("candidatesTokenCount"))
        thoughts = _nonneg_int(meta.get("thoughtsTokenCount"))
        if prompt > 0 or output > 0 or thoughts > 0:
            return UsageStats(
                prompt_tokens=prompt,
                output_tokens=output,
                thought_tokens=thoughts,
                cached_tokens=cached,
                estimated=False,
            )
    return UsageStats(
        prompt_tokens=_conservative_tokens(input_text),
        output_tokens=_conservative_tokens(output_text),
        estimated=True,
    )


def _extract_openai_usage(data: dict, input_text: str, output_text: str) -> UsageStats:
    meta = data.get("usage")
    if isinstance(meta, dict):
        prompt = _nonneg_int(meta.get("prompt_tokens"))
        output = _nonneg_int(meta.get("completion_tokens"))
        # OpenAI 协议的 completion_tokens 已包含 reasoning_tokens，不再重复叠加。
        prompt_details = meta.get("prompt_tokens_details")
        cached = min(prompt, _nonneg_int(prompt_details.get("cached_tokens"))) if isinstance(prompt_details, dict) else 0
        if prompt > 0 or output > 0:
            return UsageStats(
                prompt_tokens=prompt,
                output_tokens=output,
                thought_tokens=0,
                cached_tokens=cached,
                estimated=False,
            )
    return UsageStats(
        prompt_tokens=_conservative_tokens(input_text),
        output_tokens=_conservative_tokens(output_text),
        estimated=True,
    )


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    id: str
    label: str
    type: str
    model: str
    base_url: str
    api_key: str = ""
    api_key_env: str = ""
    thinking_level: str = ""

    def resolve_api_key(self) -> str:
        """优先读取配置中保存的密钥，其次读取白名单内的指定环境变量；绝不在日志或响应中回显明文。"""
        if self.api_key:
            return self.api_key
        if self.api_key_env and self.api_key_env in ALLOWED_API_KEY_ENVS:
            return os.environ.get(self.api_key_env, "").strip()
        return ""

    def effective_thinking_level(self) -> str | None:
        """解析 Gemini 实际请求的思考程度（Gemini 4 默认 HIGH）。"""
        if self.type != "gemini":
            return None
        if self.thinking_level:
            return self.thinking_level.upper()
        if "gemini-4" in self.model.lower():
            return "HIGH"
        return None

    def display_mode(self) -> str:
        if self.type == "ollama":
            return f"本机模型 · {self.model}"
        suffix = f" · {self.thinking_level}" if self.thinking_level else ""
        return f"外部 API · {self.label} ({self.model}{suffix})"

    def source_prefix(self) -> str:
        if self.type == "ollama":
            return f"本机 Ollama · {self.model}"
        return f"外部 API · {self.label} · {self.model}"


def mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "••••"
    return f"{secret[:4]}••••{secret[-4:]}"


def _is_public_ssrf_guarded() -> bool:
    return bool(os.environ.get("GUANSHI_PUBLIC_ORIGIN", "").strip()) and (
        os.environ.get("GUANSHI_ALLOW_LOCAL_LLM", "").strip() != "1"
    )


def _is_forbidden_ip_obj(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_forbidden_ip_obj(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_forbidden_ip_obj(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            srv_ip, cli_ip = ip_obj.teredo
            if _is_forbidden_ip_obj(srv_ip) or _is_forbidden_ip_obj(cli_ip):
                return True
        if ip_obj in _NAT64_NET or ip_obj in _NAT64_LOCAL_NET:
            emb_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            if _is_forbidden_ip_obj(emb_v4):
                return True
    elif ip_obj in _CGNAT_NET:
        return True
    return (
        (not ip_obj.is_global)
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_forbidden_ip(ip_str: str) -> bool:
    raw = str(ip_str or "").strip()
    if not raw or "%" in raw:
        return True
    try:
        ip_obj = ipaddress.ip_address(raw)
    except ValueError:
        return True
    return _is_forbidden_ip_obj(ip_obj)


def _check_public_host_lexical(raw_host: str) -> tuple[str, bool]:
    if any(ch in raw_host for ch in ("\u3002", "\uff0e", "\uff61")):
        raise ValueError("公网部署禁止接口地址包含全角分隔符")
    norm_host = raw_host.rstrip(".")
    if (
        not norm_host
        or "%" in raw_host
        or ".." in raw_host
        or norm_host in _LOOPBACK_HOSTS
        or norm_host == "localhost.localdomain"
        or norm_host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
    ):
        raise ValueError("公网部署禁止将外部模型地址指向本机或内网域名")
    try:
        ipaddress.ip_address(norm_host)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False
    if is_literal_ip:
        if _is_forbidden_ip(norm_host):
            raise ValueError("公网部署禁止将外部模型地址指向本机、内网或保留 IP")
        return norm_host, True
    if "." not in norm_host:
        raise ValueError("公网部署禁止将外部模型地址指向单段内网主机名或整数编码 IP")
    host_labels = [lb for lb in norm_host.split(".") if lb]
    if not host_labels or all(
        lb.isdigit() or (lb.startswith("0x") and len(lb) > 2 and all(c in "0123456789abcdef" for c in lb[2:]))
        for lb in host_labels
    ):
        raise ValueError("公网部署禁止使用非标准进制、简写或整数编码的 IP 地址")
    return norm_host, False


def _resolve_public_host(raw_host: str, port: int) -> tuple[str, list[str]]:
    norm_host, is_literal_ip = _check_public_host_lexical(raw_host)
    if is_literal_ip:
        return norm_host, [norm_host]
    try:
        infos = socket.getaddrinfo(norm_host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise ValueError(f"无法解析外部模型地址域名 {norm_host}") from exc
    if not infos:
        raise ValueError(f"外部模型地址域名 {norm_host} 未返回有效 IP")
    pinned_ips: list[str] = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        if _is_forbidden_ip(addr):
            raise ValueError("公网部署禁止将外部模型地址解析到本机、内网或保留 IP")
        if addr not in pinned_ips:
            pinned_ips.append(addr)
    return norm_host, pinned_ips


def _validate_base_url(
    raw: str,
    provider_type: str,
    *,
    resolve_dns: bool = True,
    enforce_public_guard: bool = True,
) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        if provider_type in DEFAULT_BASE_URLS:
            url = DEFAULT_BASE_URLS[provider_type]
        else:
            raise ValueError("请填写接口地址（base_url）")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
        raise ValueError("接口地址包含空白或非法控制字符")
    parsed = urlsplit(url)
    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise ValueError("接口地址端口格式无效") from exc
    raw_host = (parsed.hostname or "").strip().lower()
    norm_host = raw_host.rstrip(".")
    is_loopback = norm_host in _LOOPBACK_HOSTS
    guarded = enforce_public_guard and _is_public_ssrf_guarded()
    if provider_type == "ollama":
        if guarded:
            raise ValueError("公网部署已禁用本机回环 Ollama 接口（如需启用请由运维设置 GUANSHI_ALLOW_LOCAL_LLM=1）")
        if parsed.scheme != "http" or not is_loopback:
            raise ValueError("本机 Ollama 接口地址仅允许本机回环 http://127.0.0.1 或 http://localhost")
    else:
        if parsed.scheme == "https" and norm_host:
            if guarded:
                if resolve_dns:
                    _resolve_public_host(raw_host, parsed_port or 443)
                else:
                    _check_public_host_lexical(raw_host)
        elif parsed.scheme == "http" and is_loopback:
            if guarded:
                raise ValueError("公网部署禁止使用本机回环 http:// 地址，请改用 https:// 外部接口")
        else:
            raise ValueError("外部接口地址必须使用 https://（仅本机回环服务允许 http://）")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("接口地址不应包含账号、查询参数或片段")
    return url


def normalize_provider_payload(
    payload: dict,
    *,
    existing: ProviderConfig | None = None,
    require_id: bool = True,
    resolve_dns: bool = True,
    enforce_public_guard: bool = True,
) -> ProviderConfig:
    if not isinstance(payload, dict):
        raise ValueError("模型配置须为 JSON 对象")
    ptype = payload.get("type")
    if not isinstance(ptype, str) or ptype not in PROVIDER_TYPES:
        raise ValueError(f"不支持的协议类型，可选：{', '.join(PROVIDER_TYPES)}")
    raw_id = payload.get("id")
    if raw_id is None or not str(raw_id).strip():
        if require_id:
            raise ValueError("请填写配置标识（仅限小写字母、数字、-、_）")
        pid = existing.id if existing is not None else f"{ptype}-preview"
    else:
        pid = str(raw_id).strip().lower()
        if not PROVIDER_ID_RE.fullmatch(pid):
            raise ValueError("配置标识须以小写字母或数字开头，长度 1–40，仅含 a-z、0-9、-、_")
    raw_model = payload.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip() or len(raw_model.strip()) > 120:
        raise ValueError("请填写有效的模型名称（1–120 字符）")
    model = raw_model.strip()
    if ptype == "ollama" and (model.endswith("-cloud") or model.endswith(":cloud")):
        raise ValueError("本机 Ollama 模式不接受云端后缀模型")
    raw_label = payload.get("label")
    label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else f"{ptype} / {model}"
    if len(label) > 60:
        raise ValueError("显示名称最多 60 个字符")
    raw_url = payload.get("base_url")
    if raw_url is not None and not isinstance(raw_url, str):
        raise ValueError("接口地址须为字符串")
    base_url = _validate_base_url(
        raw_url or "",
        ptype,
        resolve_dns=resolve_dns,
        enforce_public_guard=enforce_public_guard,
    )

    raw_env = payload.get("api_key_env")
    if raw_env is None:
        # 仅当接口地址与协议类型未变更时继承既有环境变量绑定，防止改址把宿主密钥转发至第三方。
        api_key_env = (
            existing.api_key_env
            if (
                existing is not None
                and base_url == existing.base_url
                and ptype == existing.type
                and existing.api_key_env in ALLOWED_API_KEY_ENVS
            )
            else ""
        )
    elif not isinstance(raw_env, str):
        raise ValueError("环境变量名须为字符串")
    else:
        api_key_env = raw_env.strip()
        if api_key_env:
            if not ENV_NAME_RE.fullmatch(api_key_env) or api_key_env not in ALLOWED_API_KEY_ENVS:
                allowed_txt = "、".join(sorted(ALLOWED_API_KEY_ENVS))
                raise ValueError(f"环境变量名仅支持受控模型密钥变量：{allowed_txt}")

    clear_key = payload.get("clear_api_key") is True
    raw_key = payload.get("api_key")
    if raw_key is not None and not isinstance(raw_key, str):
        raise ValueError("API Key 须为字符串")
    if clear_key:
        api_key = ""
    elif isinstance(raw_key, str) and raw_key.strip():
        api_key = raw_key.strip()
    elif existing is not None and base_url == existing.base_url and ptype == existing.type:
        # 仅当目标接口地址与协议未改变时复用既有密钥，防止改写 base_url 外泄已存 API Key。
        api_key = existing.api_key
    else:
        api_key = ""

    if ptype == "gemini":
        if "thinking_level" in payload:
            raw_level = payload.get("thinking_level")
            if raw_level is None:
                thinking_level = ""
            elif isinstance(raw_level, str):
                thinking_level = raw_level.strip().lower()
                if thinking_level not in THINKING_LEVELS:
                    raise ValueError("思考程度仅支持 low / medium / high / xhigh 或留空")
            else:
                raise ValueError("思考程度须为字符串")
        elif existing is not None and existing.thinking_level:
            thinking_level = existing.thinking_level
        elif "gemini-4" in model.lower():
            thinking_level = "high"
        else:
            thinking_level = ""
    else:
        thinking_level = ""

    return ProviderConfig(
        id=pid,
        label=label,
        type=ptype,
        model=model,
        base_url=base_url,
        api_key=api_key,
        api_key_env=api_key_env,
        thinking_level=thinking_level,
    )


@dataclass(frozen=True)
class PgConfigStore:
    dsn: str
    db: object = field(default=None, repr=False, compare=False)


def config_path_for(db_path: Path | str | None) -> Path | None:
    if db_path is None:
        return None
    return Path(db_path).with_name("llm_providers.json")


def db_config_path(db) -> Path | PgConfigStore | None:
    if db_backend.is_postgres_conn(db):
        return PgConfigStore(db.dsn, db=db)
    row = db.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2]:
        return None
    return config_path_for(Path(row[2]))


def _reusable_pg_conn(path: PgConfigStore, db) -> db_backend.PgConnection | None:
    cand = db if db is not None else path.db
    if cand is not None and db_backend.is_postgres_conn(cand) and not getattr(cand, "_closed", False):
        return cand
    return None


def _parse_store_dict(raw: object, label: str) -> tuple[str | None, list[ProviderConfig]]:
    if not isinstance(raw, dict):
        raise ProviderError(f"模型配置 {label} 顶层须为 JSON 对象")
    items = raw.get("providers", [])
    if not isinstance(items, list):
        raise ProviderError(f"模型配置 {label} 的 providers 字段格式无效")
    providers: list[ProviderConfig] = []
    seen = set()
    for entry in items:
        # 读已落盘配置不做外部 DNS 查询，也不因后续开启公网 SSRF 守卫而阻断引导读取或管理员清理历史条目；
        # 写入、激活、测试与真实外发请求路径分别执行完整的公网 SSRF 与 DNS/IP 钉扎校验。
        cfg = normalize_provider_payload(entry, resolve_dns=False, enforce_public_guard=False)
        if cfg.id not in seen:
            seen.add(cfg.id)
            providers.append(cfg)
    active = raw.get("active_id")
    if active is not None and active not in seen:
        active = None
    return active, providers


def _read_pg_llm_settings(conn: db_backend.PgConnection) -> tuple[str | None, list[ProviderConfig]]:
    has_tbl = conn.execute(
        "SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = ? LIMIT 1",
        ("llm_settings",),
    ).fetchone()
    if has_tbl is None:
        return None, []
    row = conn.execute("SELECT payload FROM public.llm_settings WHERE id = 1").fetchone()
    if row is None or not row[0]:
        return None, []
    try:
        raw = json.loads(row[0])
    except json.JSONDecodeError as exc:
        raise ProviderError("PostgreSQL 中的模型配置 JSON 格式损坏") from exc
    return _parse_store_dict(raw, "public.llm_settings")


def _load_raw_store(path: Path | PgConfigStore | None, *, db=None) -> tuple[str | None, list[ProviderConfig]]:
    if path is None:
        return None, []
    if isinstance(path, PgConfigStore):
        reuse = _reusable_pg_conn(path, db)
        if reuse is not None:
            return _read_pg_llm_settings(reuse)
        with closing(db_backend.connect(path.dsn)) as conn:
            return _read_pg_llm_settings(conn)
    if not path.is_file():
        return None, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProviderError(f"模型配置文件 {path.name} 无法读取或格式损坏") from exc
    return _parse_store_dict(raw, path.name)


def _save_raw_store(
    path: Path | PgConfigStore,
    active_id: str | None,
    providers: list[ProviderConfig],
    *,
    db=None,
) -> None:
    payload = {
        "schema": 1,
        "active_id": active_id,
        "providers": [
            {
                "id": p.id,
                "label": p.label,
                "type": p.type,
                "model": p.model,
                "base_url": p.base_url,
                "api_key": p.api_key,
                "api_key_env": p.api_key_env,
                "thinking_level": p.thinking_level,
            }
            for p in providers
        ],
    }
    if isinstance(path, PgConfigStore):
        encoded_json = json.dumps(payload, ensure_ascii=False)
        stamp = datetime.now(timezone.utc).isoformat()
        upsert_sql = """
            INSERT INTO public.llm_settings(id, payload, updated_at) VALUES(1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at
        """
        reuse = _reusable_pg_conn(path, db)
        if reuse is not None:
            with db_backend.transaction(reuse):
                reuse.execute(upsert_sql, (encoded_json, stamp))
            return
        with closing(db_backend.connect(path.dsn)) as conn, db_backend.transaction(conn):
            conn.execute(upsert_sql, (encoded_json, stamp))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _public_provider(cfg: ProviderConfig, active_id: str | None) -> dict:
    env_val = os.environ.get(cfg.api_key_env, "").strip() if cfg.api_key_env else ""
    has_key = bool(cfg.api_key)
    env_present = bool(env_val)
    return {
        "id": cfg.id,
        "label": cfg.label,
        "type": cfg.type,
        "model": cfg.model,
        "base_url": cfg.base_url,
        "api_key_env": cfg.api_key_env,
        "thinking_level": cfg.thinking_level,
        "has_api_key": has_key,
        "api_key_masked": mask_secret(cfg.api_key) if has_key else "",
        "env_key_present": env_present,
        "key_ready": cfg.type == "ollama" or has_key or env_present,
        "is_active": cfg.id == active_id,
    }


def get_active_provider(path: Path | PgConfigStore | None, *, db=None) -> ProviderConfig | None:
    active_id, providers = _load_raw_store(path, db=db)
    if active_id is None:
        return None
    for cfg in providers:
        if cfg.id == active_id:
            return cfg
    return None


def public_config(path: Path | PgConfigStore | None, *, cli_model: str | None = None, db=None) -> dict:
    active_id, providers = _load_raw_store(path, db=db)
    active_cfg = next((p for p in providers if p.id == active_id), None)
    if cli_model is not None:
        active_mode = f"本机模型 · {cli_model}"
    elif active_cfg is not None:
        active_mode = active_cfg.display_mode()
    else:
        active_mode = "本地研究工具"
    is_pg = isinstance(path, PgConfigStore)
    return {
        "active_id": active_id,
        "active_mode": active_mode,
        "cli_override": cli_model,
        "config_file": "postgresql:public.llm_settings" if is_pg else (path.name if path is not None else None),
        "providers": [_public_provider(p, active_id) for p in providers],
        "presets": list(PRESETS),
        "provider_types": list(PROVIDER_TYPES),
        "privacy_note": (
            "密钥存于私有 PostgreSQL 数据库，接口响应与日志仅展示脱敏值；启用外部 API 时仅发送当前问题与工具只读摘要。"
            if is_pg
            else "密钥仅存于本机 0600 配置文件，绝不写入数据库或代码仓库；启用外部 API 时仅发送当前问题与工具只读摘要。"
        ),
    }


def upsert_provider(path: Path | PgConfigStore, payload: dict, *, cli_model: str | None = None, db=None) -> dict:
    active_id, providers = _load_raw_store(path, db=db)
    existing_map = {p.id: p for p in providers}
    raw_id = str(payload.get("id", "")).strip().lower()
    existing = existing_map.get(raw_id) if raw_id else None
    cfg = normalize_provider_payload(payload, existing=existing, require_id=True)
    updated = [cfg if p.id == cfg.id else p for p in providers]
    if cfg.id not in existing_map:
        updated.append(cfg)
    if payload.get("activate") is True:
        active_id = cfg.id
    _save_raw_store(path, active_id, updated, db=db)
    return public_config(path, cli_model=cli_model, db=db)


def delete_provider(path: Path | PgConfigStore, provider_id: str, *, cli_model: str | None = None, db=None) -> dict:
    active_id, providers = _load_raw_store(path, db=db)
    if not any(p.id == provider_id for p in providers):
        raise KeyError(f"未找到模型配置 {provider_id}")
    remaining = [p for p in providers if p.id != provider_id]
    if active_id == provider_id:
        active_id = None
    _save_raw_store(path, active_id, remaining, db=db)
    return public_config(path, cli_model=cli_model, db=db)


def set_active_provider(
    path: Path | PgConfigStore,
    provider_id: str | None,
    *,
    cli_model: str | None = None,
    db=None,
) -> dict:
    _, providers = _load_raw_store(path, db=db)
    if provider_id is not None:
        target = next((p for p in providers if p.id == provider_id), None) if isinstance(provider_id, str) else None
        if target is None:
            raise ValueError("所选模型配置不存在")
        _validate_base_url(target.base_url, target.type, resolve_dns=True, enforce_public_guard=True)
    _save_raw_store(path, provider_id, providers, db=db)
    return public_config(path, cli_model=cli_model, db=db)


def resolve_test_config(path: Path | PgConfigStore | None, payload: dict, *, db=None) -> ProviderConfig:
    if not isinstance(payload, dict):
        raise ValueError("测试参数须为 JSON 对象")
    _, providers = _load_raw_store(path, db=db)
    by_id = {p.id: p for p in providers}
    raw_id = payload.get("id")
    existing = by_id.get(str(raw_id).strip().lower()) if isinstance(raw_id, str) and raw_id.strip() else None
    if existing is not None and "type" not in payload and "model" not in payload:
        _validate_base_url(existing.base_url, existing.type, resolve_dns=True, enforce_public_guard=True)
        return existing
    return normalize_provider_payload(payload, existing=existing, require_id=False)


class _NoRedirectHandler(HTTPRedirectHandler):
    """禁用 3xx 重定向跟随，防止 x-goog-api-key / Authorization 跨主机外泄或绕过 SSRF 防护。"""

    def _reject_redirect(self, req, fp, code, msg, headers):
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass
        raise ProviderError(
            f"模型服务返回未允许的重定向（HTTP {code}），已拒绝跟随以防密钥外泄",
            public_message="外部 AI 模型服务返回异常重定向，已拒绝连接",
        )

    http_error_301 = _reject_redirect
    http_error_302 = _reject_redirect
    http_error_303 = _reject_redirect
    http_error_307 = _reject_redirect
    http_error_308 = _reject_redirect

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._reject_redirect(req, fp, code, msg, headers)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """直连已校验公网 IP 并以原始域名完成 TLS SNI 与证书校验，阻断 DNS Rebinding 与代理绕过。"""

    def __init__(self, host: str, port: int | None = None, *, orig_host: str, pinned_ips: list[str], **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._orig_host = orig_host
        self._pinned_ips = pinned_ips

    def connect(self) -> None:
        last_err: OSError | None = None
        for ip_addr in self._pinned_ips[:4]:
            raw_sock = None
            try:
                raw_sock = socket.create_connection((ip_addr, self.port), self.timeout)
                raw_sock.settimeout(self.timeout)
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._orig_host)
                self.sock.settimeout(self.timeout)
                return
            except OSError as exc:
                if raw_sock is not None:
                    try:
                        raw_sock.close()
                    except OSError:
                        pass
                last_err = exc
        raise last_err if last_err is not None else OSError("无法连接到已校验的公网地址")


class _PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, orig_host: str, pinned_ips: list[str], ssl_context: ssl.SSLContext):
        super().__init__(context=ssl_context)
        self._orig_host = orig_host
        self._pinned_ips = pinned_ips

    def https_open(self, req):
        def _factory(host, **kwargs):
            kwargs.pop("context", None)
            return _PinnedHTTPSConnection(
                host,
                orig_host=self._orig_host,
                pinned_ips=self._pinned_ips,
                context=self._context,
                **kwargs,
            )

        return self.do_open(_factory, req)


def _http_json(url: str, payload: dict, headers: dict[str, str], timeout: int = 90) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    if _is_public_ssrf_guarded():
        parsed = urlsplit(url)
        try:
            parsed_port = parsed.port
        except ValueError as exc:
            raise ProviderError("模型服务地址端口格式无效", public_message="外部 AI 模型服务地址无效") from exc
        if parsed.scheme != "https" or parsed.username or parsed.password:
            raise ProviderError(
                "公网部署仅允许使用不含凭据的 https:// 外部模型接口",
                public_message="外部 AI 模型服务地址未通过安全校验，已拒绝连接",
            )
        try:
            norm_host, pinned_ips = _resolve_public_host((parsed.hostname or "").strip().lower(), parsed_port or 443)
        except ValueError as exc:
            raise ProviderError(str(exc), public_message="外部 AI 模型服务地址未通过安全校验，已拒绝连接") from exc
        opener = build_opener(
            ProxyHandler({}),
            _NoRedirectHandler(),
            _PinnedHTTPSHandler(norm_host, pinned_ips, _LLM_SSL_CTX),
        )
    else:
        opener = build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_HTTP_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            raise ProviderError(
                f"模型服务返回未允许的重定向（HTTP {exc.code}），已拒绝跟随以防密钥外泄",
                public_message="外部 AI 模型服务返回异常重定向，已拒绝连接",
            ) from exc
        detail = ""
        try:
            err_body = exc.read(_MAX_HTTP_ERROR_BYTES).decode("utf-8", errors="replace")
            parsed_err = json.loads(err_body)
            if isinstance(parsed_err, dict):
                err_obj = parsed_err.get("error")
                if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str):
                    detail = err_obj["message"]
                elif isinstance(err_obj, str):
                    detail = err_obj
        except (OSError, json.JSONDecodeError):
            pass
        suffix = f"：{detail[:180]}" if detail else ""
        raise ProviderError(
            f"模型服务返回 HTTP {exc.code}{suffix}",
            public_message=f"外部 AI 模型服务暂时返回 HTTP {exc.code}，请稍后重试或联系管理员检查模型配置",
        ) from exc
    except (URLError, OSError, HTTPException) as exc:
        raise ProviderError(
            f"无法连接模型服务：{exc}",
            public_message="暂时无法连接外部 AI 模型服务，请稍后重试",
        ) from exc
    if len(raw) > _MAX_HTTP_RESPONSE_BYTES:
        raise ProviderError(
            f"模型服务响应体超过 {_MAX_HTTP_RESPONSE_BYTES // (1024 * 1024)} MiB 上限",
            public_message="外部 AI 模型服务响应体过大，已中止读取",
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProviderError("模型服务返回了非 JSON 响应") from exc
    if not isinstance(data, dict):
        raise ProviderError("模型服务响应结构无效")
    return data


def sanitize_chat_history(
    history: list[dict] | None,
    *,
    max_turns: int | None = None,
    max_chars: int | None = None,
) -> list[dict]:
    """清洗外部多轮对话历史：严格白名单角色过滤（丢弃 system/tool 等注入），支持单条长度与轮数截断并保持严格交替。"""
    if not isinstance(history, (list, tuple)):
        return []
    char_cap = int(max_chars) if (type(max_chars) is int and max_chars > 0) else None
    turn_cap = int(max_turns) if (type(max_turns) is int and max_turns > 0) else None
    cleaned: list[dict] = []
    for m in history:
        if not isinstance(m, dict):
            continue
        raw_role = m.get("role")
        if raw_role == "user":
            role = "user"
        elif raw_role in ("assistant", "model"):
            role = "assistant"
        else:
            continue
        raw_content = m.get("content")
        if not isinstance(raw_content, str):
            continue
        text = raw_content.strip()
        if not text:
            continue
        if char_cap is not None and len(text) > char_cap:
            text = text[:char_cap]
        if not cleaned and role == "assistant":
            continue
        if cleaned and cleaned[-1]["role"] == role:
            merged = f"{cleaned[-1]['content']}\n\n{text}"
            cleaned[-1]["content"] = merged[:char_cap] if char_cap is not None else merged
        else:
            cleaned.append({"role": role, "content": text})
    while cleaned and cleaned[-1]["role"] == "user":
        cleaned.pop()
    if turn_cap is not None and len(cleaned) > turn_cap * 2:
        cleaned = cleaned[-(turn_cap * 2):]
        while cleaned and cleaned[0]["role"] == "assistant":
            cleaned.pop(0)
    return cleaned


class ChatSession:
    """单次多轮工具调用会话，按各家协议原样保留轮次状态（如 Gemini thoughtSignature）与逐轮计费明细。"""

    total_usage: UsageStats = UsageStats()
    last_step_usage: UsageStats = UsageStats()
    step_usages: list[UsageStats]
    last_text: str = ""

    def step(self) -> list[ToolCall]:
        raise NotImplementedError

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        raise NotImplementedError


class ProviderAdapter:
    def __init__(self, config: ProviderConfig, *, http_post=None):
        self.config = config
        self.http_post = http_post if http_post is not None else _http_json

    def start_session(
        self,
        system_prompt: str,
        user_text: str,
        tools: list[dict],
        *,
        history: list[dict] | None = None,
    ) -> ChatSession:
        raise NotImplementedError

    def generate_text_with_usage(
        self, system_prompt: str, messages: list[dict], *, temperature: float = 0.25
    ) -> tuple[str, UsageStats]:
        raise NotImplementedError

    def generate_text(self, system_prompt: str, messages: list[dict], *, temperature: float = 0.25) -> str:
        text, _ = self.generate_text_with_usage(system_prompt, messages, temperature=temperature)
        return text

    def test_connection(self) -> dict:
        raise NotImplementedError


class _GeminiSession(ChatSession):
    def __init__(
        self,
        adapter: "GeminiAdapter",
        system_prompt: str,
        user_text: str,
        tools: list[dict],
        *,
        history: list[dict] | None = None,
    ):
        self.adapter = adapter
        self.system_prompt = system_prompt
        prior = [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": m["content"]}],
            }
            for m in sanitize_chat_history(history)
        ]
        self.contents: list[dict] = [*prior, {"role": "user", "parts": [{"text": user_text}]}]
        self.total_usage = UsageStats()
        self.last_step_usage = UsageStats()
        self.step_usages = []
        self.last_text = ""
        self._explicit_call_ids: set[str] = set()
        self.declarations = [
            {
                "name": t["function"]["name"],
                "description": t["function"]["description"],
                "parametersJsonSchema": t["function"]["parameters"],
            }
            for t in tools
        ]

    def step(self) -> list[ToolCall]:
        api_key = self.adapter.require_key()
        endpoint = f"{self.adapter.config.base_url}/models/{quote(self.adapter.config.model, safe='')}:generateContent"
        level = self.adapter.config.effective_thinking_level()
        # 显式限制单轮 maxOutputTokens，避免默认 65k 输出/思考把单次工具问答成本放大到配额之外。
        gen_cfg: dict = {"temperature": 0, "maxOutputTokens": 8192 if level is not None else 4096}
        if level is not None:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": level}
        payload: dict = {
            "systemInstruction": {"parts": [{"text": self.system_prompt}]},
            "contents": self.contents,
            "generationConfig": gen_cfg,
        }
        if self.declarations:
            payload["tools"] = [{"functionDeclarations": self.declarations}]
        data = self.adapter.http_post(endpoint, payload, {"x-goog-api-key": api_key})
        input_est = self.system_prompt + json.dumps(self.contents, ensure_ascii=False)
        step_u = _extract_gemini_usage(
            data, input_est, json.dumps(data.get("candidates", []), ensure_ascii=False)
        )
        self.last_step_usage = step_u
        self.step_usages.append(step_u)
        self.total_usage = self.total_usage + step_u
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            raise ProviderError("Gemini 未返回有效候选响应", usage=self.total_usage)
        content = candidates[0].get("content")
        if not isinstance(content, dict) or not isinstance(content.get("parts"), list):
            self.last_text = ""
            return []
        # 复制回填 content 并确保 role='model'，原样保留 parts（含 Gemini 2.5/3 多轮必需的 thoughtSignature）。
        content_copy = dict(content)
        if not content_copy.get("role"):
            content_copy["role"] = "model"
        self.contents.append(content_copy)
        self.last_text = "".join(
            str(p.get("text") or "")
            for p in content["parts"]
            if isinstance(p, dict) and "text" in p and p.get("thought") is not True
        ).strip()
        calls: list[ToolCall] = []
        for idx, part in enumerate(content["parts"]):
            if not isinstance(part, dict) or "functionCall" not in part:
                continue
            fc = part["functionCall"]
            if not isinstance(fc, dict) or not isinstance(fc.get("name"), str):
                raise ProviderError("Gemini 返回的工具调用格式无效", usage=self.total_usage)
            args = fc.get("args")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ProviderError("Gemini 返回的工具参数不是 JSON 对象", usage=self.total_usage)
            raw_fc_id = fc.get("id")
            fc_id = raw_fc_id.strip() if isinstance(raw_fc_id, str) and raw_fc_id.strip() else None
            cid = fc_id if fc_id is not None else f"gemini_{len(self.contents)}_{idx}"
            if fc_id is not None:
                self._explicit_call_ids.add(fc_id)
            calls.append(ToolCall(call_id=cid, name=fc["name"], arguments=args))
        return calls

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        parts = []
        for tc, result in results:
            fn_resp: dict = {"name": tc.name, "response": result}
            if tc.call_id in self._explicit_call_ids:
                fn_resp["id"] = tc.call_id
            parts.append({"functionResponse": fn_resp})
        self.contents.append({"role": "user", "parts": parts})


class GeminiAdapter(ProviderAdapter):
    def require_key(self) -> str:
        key = self.config.resolve_api_key()
        if not key:
            hint = f"或设置环境变量 {self.config.api_key_env}" if self.config.api_key_env else ""
            raise ProviderError(f"未配置 Gemini API Key，请在模型配置中填写密钥{hint}")
        return key

    def start_session(
        self,
        system_prompt: str,
        user_text: str,
        tools: list[dict],
        *,
        history: list[dict] | None = None,
    ) -> ChatSession:
        return _GeminiSession(self, system_prompt, user_text, tools, history=history)

    def generate_text_with_usage(
        self, system_prompt: str, messages: list[dict], *, temperature: float = 0.25
    ) -> tuple[str, UsageStats]:
        api_key = self.require_key()
        endpoint = f"{self.config.base_url}/models/{quote(self.config.model, safe='')}:generateContent"
        contents = [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": str(m["content"])}],
            }
            for m in messages
        ]
        level = self.config.effective_thinking_level()
        # Gemini 4 的 maxOutputTokens 同时覆盖思考 Token 与可见正文，开启深度思考时须给足上限防止正文截断。
        gen_cfg: dict = {"temperature": temperature, "maxOutputTokens": 16384 if level is not None else 2048}
        if level is not None:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": level}
        data = self.http_post(
            endpoint,
            {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "generationConfig": gen_cfg,
            },
            {"x-goog-api-key": api_key},
            timeout=110 if level is not None else 45,
        )
        input_est = system_prompt + "".join(str(m["content"]) for m in messages)
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            usage = _extract_gemini_usage(data, input_est, "")
            raise ProviderError("Gemini 未返回有效文本响应", usage=usage)
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(
            str(p.get("text", ""))
            for p in parts
            if isinstance(p, dict) and "text" in p and p.get("thought") is not True
        ).strip()
        usage = _extract_gemini_usage(data, input_est, text)
        if not text:
            # 思考耗尽 maxOutputTokens 导致无可见正文时，仍附带真实用量以便上层准确计费。
            raise ProviderError("Gemini 返回了空文本", usage=usage)
        return text, usage

    def test_connection(self) -> dict:
        api_key = self.require_key()
        endpoint = f"{self.config.base_url}/models/{quote(self.config.model, safe='')}:generateContent"
        level = self.config.effective_thinking_level()
        gen_cfg: dict = {"temperature": 0, "maxOutputTokens": 2048 if level is not None else 64}
        if level is not None:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
        t0 = time.monotonic()
        data = self.http_post(
            endpoint,
            {
                "contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
                "generationConfig": gen_cfg,
            },
            {"x-goog-api-key": api_key},
            timeout=45,
        )
        latency_ms = round((time.monotonic() - t0) * 1000)
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ProviderError("Gemini 返回了空响应")
        parts = candidates[0].get("content", {}).get("parts", []) if isinstance(candidates[0], dict) else []
        reply = "".join(
            str(p.get("text", ""))
            for p in parts
            if isinstance(p, dict) and "text" in p and p.get("thought") is not True
        ).strip()
        return {
            "ok": True,
            "type": "gemini",
            "model": self.config.model,
            "thinking_level": self.config.thinking_level,
            "latency_ms": latency_ms,
            "reply": reply[:80] or "OK",
        }


class _OpenAICompatSession(ChatSession):
    def __init__(
        self,
        adapter: "OpenAICompatAdapter",
        system_prompt: str,
        user_text: str,
        tools: list[dict],
        *,
        history: list[dict] | None = None,
    ):
        self.adapter = adapter
        self.tools = tools
        self.total_usage = UsageStats()
        self.last_step_usage = UsageStats()
        self.step_usages = []
        self.last_text = ""
        prior = sanitize_chat_history(history)
        self.messages: list[dict] = [
            {"role": "system", "content": system_prompt},
            *prior,
            {"role": "user", "content": user_text},
        ]

    def step(self) -> list[ToolCall]:
        headers = self.adapter.auth_headers()
        endpoint = f"{self.adapter.config.base_url}/chat/completions"
        payload: dict = {
            "model": self.adapter.config.model,
            "messages": self.messages,
            "temperature": 0,
            "max_tokens": 4096,
        }
        if self.tools:
            payload["tools"] = self.tools
        data = self.adapter.http_post(endpoint, payload, headers)
        step_u = _extract_openai_usage(
            data,
            json.dumps(self.messages, ensure_ascii=False),
            json.dumps(data.get("choices", []), ensure_ascii=False),
        )
        self.last_step_usage = step_u
        self.step_usages.append(step_u)
        self.total_usage = self.total_usage + step_u
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError("模型服务未返回有效的 choices 结构", usage=self.total_usage)
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ProviderError("模型服务返回的 message 结构无效", usage=self.total_usage)
        self.last_text = str(message.get("content") or "").strip()
        raw_calls = message.get("tool_calls")
        if not raw_calls:
            return []
        if not isinstance(raw_calls, list):
            raise ProviderError("模型服务返回的 tool_calls 结构无效", usage=self.total_usage)
        next_msg_idx = len(self.messages) + 1
        calls: list[ToolCall] = []
        norm_raw_calls: list[dict] = []
        for idx, item in enumerate(raw_calls):
            if not isinstance(item, dict) or not isinstance(item.get("function"), dict):
                raise ProviderError("模型服务返回的工具调用格式无效", usage=self.total_usage)
            fn = item["function"]
            name = fn.get("name")
            raw_args = fn.get("arguments")
            if raw_args is None:
                args = {}
            elif isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError as exc:
                    raise ProviderError("模型返回的工具参数 JSON 无效", usage=self.total_usage) from exc
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                raise ProviderError("模型返回的工具参数格式无效", usage=self.total_usage)
            if not isinstance(name, str) or not isinstance(args, dict):
                raise ProviderError("模型未返回有效的研究工具调用", usage=self.total_usage)
            raw_id = item.get("id")
            cid = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else f"call_{next_msg_idx}_{idx}"
            item_copy = dict(item)
            item_copy["id"] = cid
            if "type" not in item_copy:
                item_copy["type"] = "function"
            fn_copy = dict(fn)
            if isinstance(raw_args, str) and raw_args.strip():
                fn_copy["arguments"] = raw_args
            else:
                fn_copy["arguments"] = json.dumps(args, ensure_ascii=False)
            item_copy["function"] = fn_copy
            norm_raw_calls.append(item_copy)
            calls.append(ToolCall(call_id=cid, name=name, arguments=args))
        msg_copy = dict(message)
        if not msg_copy.get("role"):
            msg_copy["role"] = "assistant"
        if msg_copy.get("content") is None:
            msg_copy["content"] = ""
        msg_copy["tool_calls"] = norm_raw_calls
        self.messages.append(msg_copy)
        return calls

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        for tc, result in results:
            self.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.call_id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )


class OpenAICompatAdapter(ProviderAdapter):
    def auth_headers(self) -> dict[str, str]:
        key = self.config.resolve_api_key()
        host = (urlsplit(self.config.base_url).hostname or "").lower()
        is_loopback = host in {"127.0.0.1", "localhost", "::1"}
        if not key and not is_loopback:
            hint = f"或设置环境变量 {self.config.api_key_env}" if self.config.api_key_env else ""
            raise ProviderError(f"未配置 API Key，请在模型配置中填写密钥{hint}")
        return {"Authorization": f"Bearer {key}"} if key else {}

    def start_session(
        self,
        system_prompt: str,
        user_text: str,
        tools: list[dict],
        *,
        history: list[dict] | None = None,
    ) -> ChatSession:
        return _OpenAICompatSession(self, system_prompt, user_text, tools, history=history)

    def generate_text_with_usage(
        self, system_prompt: str, messages: list[dict], *, temperature: float = 0.25
    ) -> tuple[str, UsageStats]:
        headers = self.auth_headers()
        endpoint = f"{self.config.base_url}/chat/completions"
        full_msgs = [{"role": "system", "content": system_prompt}, *messages]
        data = self.http_post(
            endpoint,
            {"model": self.config.model, "messages": full_msgs, "temperature": temperature, "max_tokens": 1200},
            headers,
            timeout=45,
        )
        input_est = system_prompt + "".join(str(m.get("content") or "") for m in messages)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            usage = _extract_openai_usage(data, input_est, "")
            raise ProviderError("模型服务返回了空响应", usage=usage)
        msg = choices[0].get("message")
        text = str(msg.get("content") or "").strip() if isinstance(msg, dict) else ""
        usage = _extract_openai_usage(data, input_est, text)
        if not text:
            raise ProviderError("模型服务返回了空文本", usage=usage)
        return text, usage

    def test_connection(self) -> dict:
        headers = self.auth_headers()
        endpoint = f"{self.config.base_url}/chat/completions"
        t0 = time.monotonic()
        data = self.http_post(
            endpoint,
            {
                "model": self.config.model,
                "messages": [{"role": "user", "content": "Reply OK"}],
                "temperature": 0,
                "max_tokens": 16,
            },
            headers,
            timeout=30,
        )
        latency_ms = round((time.monotonic() - t0) * 1000)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError("接口返回了空响应")
        msg = choices[0].get("message", {})
        reply = str(msg.get("content") or "").strip() if isinstance(msg, dict) else ""
        return {
            "ok": True,
            "type": "openai_compat",
            "model": self.config.model,
            "latency_ms": latency_ms,
            "reply": reply[:80] or "OK",
        }


class _OllamaSession(ChatSession):
    def __init__(
        self,
        adapter: "OllamaAdapter",
        system_prompt: str,
        user_text: str,
        tools: list[dict],
        *,
        history: list[dict] | None = None,
    ):
        self.adapter = adapter
        self.tools = tools
        self.total_usage = UsageStats()
        self.last_step_usage = UsageStats()
        self.step_usages = []
        self.last_text = ""
        prior = sanitize_chat_history(history)
        self.messages: list[dict] = [
            {"role": "system", "content": system_prompt},
            *prior,
            {"role": "user", "content": user_text},
        ]

    def step(self) -> list[ToolCall]:
        endpoint = f"{self.adapter.config.base_url}/api/chat"
        data = self.adapter.http_post(
            endpoint,
            {
                "model": self.adapter.config.model,
                "messages": self.messages,
                "tools": self.tools,
                "stream": False,
                "options": {"temperature": 0},
            },
            {},
        )
        if not isinstance(data, dict) or not isinstance(data.get("message"), dict):
            raise ProviderError("本机模型返回的响应结构无效")
        message = data["message"]
        self.last_text = str(message.get("content") or "").strip()
        prompt_tok = _nonneg_int(data.get("prompt_eval_count"))
        output_tok = _nonneg_int(data.get("eval_count"))
        step_u = UsageStats(prompt_tokens=prompt_tok, output_tokens=output_tok, estimated=False)
        self.last_step_usage = step_u
        self.step_usages.append(step_u)
        self.total_usage = self.total_usage + step_u
        raw_calls = message.get("tool_calls")
        if raw_calls is None:
            return []
        if not isinstance(raw_calls, list):
            raise ProviderError("本机模型返回的 tool_calls 结构无效", usage=self.total_usage)
        if not raw_calls:
            return []
        self.messages.append(message)
        calls: list[ToolCall] = []
        for idx, item in enumerate(raw_calls):
            if not isinstance(item, dict) or not isinstance(item.get("function"), dict):
                raise ProviderError("本机模型返回的工具调用格式无效", usage=self.total_usage)
            fn = item["function"]
            name = fn.get("name")
            raw_args = fn.get("arguments")
            if raw_args is None:
                args = {}
            elif isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError as exc:
                    raise ProviderError("本机模型返回的工具参数 JSON 无效", usage=self.total_usage) from exc
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                raise ProviderError("本机模型未返回有效的研究工具调用", usage=self.total_usage)
            if not isinstance(name, str) or not isinstance(args, dict):
                raise ProviderError("本机模型未返回有效的研究工具调用", usage=self.total_usage)
            calls.append(ToolCall(call_id=f"ollama_{len(self.messages)}_{idx}", name=name, arguments=args))
        return calls

    def add_tool_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        for tc, result in results:
            self.messages.append(
                {
                    "role": "tool",
                    "tool_name": tc.name,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )


class OllamaAdapter(ProviderAdapter):
    def start_session(
        self,
        system_prompt: str,
        user_text: str,
        tools: list[dict],
        *,
        history: list[dict] | None = None,
    ) -> ChatSession:
        return _OllamaSession(self, system_prompt, user_text, tools, history=history)

    def generate_text_with_usage(
        self, system_prompt: str, messages: list[dict], *, temperature: float = 0.25
    ) -> tuple[str, UsageStats]:
        endpoint = f"{self.config.base_url}/api/chat"
        full_msgs = [{"role": "system", "content": system_prompt}, *messages]
        data = self.http_post(
            endpoint,
            {"model": self.config.model, "messages": full_msgs, "stream": False, "options": {"temperature": temperature}},
            {},
            timeout=45,
        )
        msg = data.get("message") if isinstance(data, dict) else None
        text = str(msg.get("content") or "").strip() if isinstance(msg, dict) else ""
        if not text:
            raise ProviderError("本机模型返回了空文本")
        prompt = _nonneg_int(data.get("prompt_eval_count")) if isinstance(data, dict) else 0
        output = _nonneg_int(data.get("eval_count")) if isinstance(data, dict) else 0
        return text, UsageStats(prompt_tokens=prompt, output_tokens=output, estimated=False)

    def test_connection(self) -> dict:
        t0 = time.monotonic()
        details = self.http_post(f"{self.config.base_url}/api/show", {"model": self.config.model}, {}, timeout=15)
        latency_ms = round((time.monotonic() - t0) * 1000)
        has_remote_host = "remote_host" in details and bool(details["remote_host"])
        has_remote_model = "remote_model" in details and bool(details["remote_model"])
        if has_remote_host or has_remote_model or self.config.model.endswith(("-cloud", ":cloud")):
            raise ProviderError("个人模式需选择已下载到本机的模型")
        capabilities = details.get("capabilities")
        if not isinstance(capabilities, list) or "tools" not in capabilities:
            raise ProviderError("所选模型没有声明支持工具调用")
        return {
            "ok": True,
            "type": "ollama",
            "model": self.config.model,
            "latency_ms": latency_ms,
            "reply": "工具调用能力校验通过",
        }


ADAPTERS: dict[str, type[ProviderAdapter]] = {
    "gemini": GeminiAdapter,
    "openai_compat": OpenAICompatAdapter,
    "ollama": OllamaAdapter,
}


def build_adapter(config: ProviderConfig, *, http_post=None) -> ProviderAdapter:
    cls = ADAPTERS.get(config.type)
    if cls is None:
        raise ProviderError(f"未注册的模型协议类型：{config.type}")
    return cls(config, http_post=http_post)
