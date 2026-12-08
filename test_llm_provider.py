import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import guanshi
import live_http
import llm_provider
import local_planner
from test_guanshi import snapshot


class LlmProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "personal.sqlite3"
        guanshi.initialize(self.db_path)
        self.db = guanshi.connect(self.db_path)
        self.cfg_path = llm_provider.config_path_for(self.db_path)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_store_crud_permissions_masking_and_validation(self):
        # 初始状态默认走内置离线研究工具。
        init = live_http.dispatch(self.db, "GET", "/api/llm-config", {}, {})
        self.assertIsNone(init["active_id"])
        self.assertEqual(init["active_mode"], "本地研究工具")
        self.assertEqual(init["providers"], [])
        self.assertTrue(any(p["preset"] == "gemini" for p in init["presets"]))

        # 保存并启用 Gemini 配置，核验 0600 权限与 API Key 严格脱敏。
        saved = live_http.dispatch(
            self.db,
            "POST",
            "/api/llm-config/providers",
            {},
            {
                "id": "gemini-ultra",
                "label": "Gemini Ultra",
                "type": "gemini",
                "model": "gemini-2.5-flash",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "api_key": "AIzaSyTestSecretKey1234567890",
                "api_key_env": "GEMINI_API_KEY",
                "activate": True,
            },
        )
        self.assertTrue(self.cfg_path.is_file())
        self.assertEqual(stat.S_IMODE(self.cfg_path.stat().st_mode), 0o600)
        self.assertEqual(saved["active_id"], "gemini-ultra")
        self.assertEqual(saved["active_mode"], "外部 API · Gemini Ultra (gemini-2.5-flash)")
        raw_json = json.dumps(saved, ensure_ascii=False)
        self.assertNotIn("AIzaSyTestSecretKey1234567890", raw_json)
        p0 = saved["providers"][0]
        self.assertTrue(p0["has_api_key"])
        self.assertEqual(p0["api_key_masked"], "AIza••••7890")
        self.assertTrue(p0["key_ready"])

        # GET /api/status 实时反映当前激活的外部模型。
        st = live_http.dispatch(self.db, "GET", "/api/status", {}, {})
        self.assertEqual(st["assistant_mode"], "外部 API · Gemini Ultra (gemini-2.5-flash)")
        self.assertEqual(st["active_provider_id"], "gemini-ultra")

        # 编辑模型名但留空 api_key 时保留原密钥。
        edited = live_http.dispatch(
            self.db,
            "POST",
            "/api/llm-config/providers",
            {},
            {
                "id": "gemini-ultra",
                "label": "Gemini Ultra Pro",
                "type": "gemini",
                "model": "gemini-2.5-pro",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "api_key_env": "GEMINI_API_KEY",
            },
        )
        self.assertEqual(edited["providers"][0]["api_key_masked"], "AIza••••7890")
        self.assertEqual(llm_provider.get_active_provider(self.cfg_path).resolve_api_key(), "AIzaSyTestSecretKey1234567890")

        # clear_api_key=True 清除已存密钥并回退到环境变量。
        with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaEnvFallbackKey9999"}, clear=False):
            cleared = live_http.dispatch(
                self.db,
                "POST",
                "/api/llm-config/providers",
                {},
                {
                    "id": "gemini-ultra",
                    "label": "Gemini Ultra Pro",
                    "type": "gemini",
                    "model": "gemini-2.5-pro",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta",
                    "api_key_env": "GEMINI_API_KEY",
                    "clear_api_key": True,
                },
            )
            self.assertFalse(cleared["providers"][0]["has_api_key"])
            self.assertTrue(cleared["providers"][0]["env_key_present"])
            self.assertTrue(cleared["providers"][0]["key_ready"])
            self.assertEqual(llm_provider.get_active_provider(self.cfg_path).resolve_api_key(), "AIzaEnvFallbackKey9999")

        # 切回内置离线工具并删除已存配置。
        off = live_http.dispatch(self.db, "POST", "/api/llm-config/active", {}, {"id": None})
        self.assertIsNone(off["active_id"])
        self.assertEqual(off["active_mode"], "本地研究工具")
        after_del = live_http.dispatch(self.db, "DELETE", "/api/llm-config/providers/gemini-ultra", {}, {})
        self.assertEqual(after_del["providers"], [])

        # 拒绝不安全的非 HTTPS 外部接口与非本机 Ollama 地址。
        with self.assertRaisesRegex(ValueError, "https://"):
            llm_provider.upsert_provider(
                self.cfg_path,
                {"id": "bad-http", "type": "openai_compat", "model": "gpt-4", "base_url": "http://example.com/v1"},
            )
        with self.assertRaisesRegex(ValueError, "本机回环"):
            llm_provider.upsert_provider(
                self.cfg_path,
                {"id": "bad-ollama", "type": "ollama", "model": "qwen2.5:7b", "base_url": "https://remote.example.com"},
            )

    def test_gemini_adapter_preserves_thought_signature_and_enforces_date_lock(self):
        data = snapshot("2026-12-02", "2026-12-01")
        report = guanshi.persist(self.db, data, mode="backfill", at=guanshi.now(), membership=None)
        cfg = llm_provider.ProviderConfig(
            id="gemini-ultra",
            label="Gemini Ultra",
            type="gemini",
            model="gemini-2.5-flash",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="AIzaDummyKeyForUnitTest1234",
        )
        requests_seen = []

        def fake_post(url, payload, headers, timeout=90):
            requests_seen.append((url, payload, headers))
            if len(requests_seen) == 1:
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "thoughtSignature": "sig-opaque-12345",
                                        "functionCall": {
                                            "name": "read_evidence",
                                            "args": {
                                                "topic": "backtest",
                                                "horizon": 20,
                                                "method": "momentum",
                                                "as_of": "2026-12-01",
                                                "code": None,
                                                "codes": [],
                                            },
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            return {"candidates": [{"content": {"role": "model", "parts": [{"text": "完成"}]}}]}

        summary_calls = []

        def fake_sum(db, horizon, through=None, method="momentum", start=None):
            summary_calls.append((horizon, through, method, start))
            return {
                "horizon": horizon,
                "periods": 6,
                "completed": 6,
                "net_return": -0.2119,
                "max_drawdown": 0.2376,
                "description": "测试",
                "records": [],
                "comparison": {
                    "status": "ready",
                    "start": "2023-12-01",
                    "end": through,
                    "completed": 6,
                    "strategy_return": -0.2119,
                    "benchmark_return": 0.0015,
                    "excess_return": -0.2134,
                    "max_drawdown": 0.2376,
                    "benchmark_drawdown": 0.08,
                    "benchmark_name": "510300",
                    "reason": "",
                    "rankings": [],
                    "rankings_date": through,
                },
            }

        adapter = llm_provider.GeminiAdapter(cfg, http_post=fake_post)
        with patch("guanshi.summary", side_effect=fake_sum):
            res = local_planner.provider_answer(
                self.db, cfg, report, 20, "截至 2024-06-28 价格动量收益多少？", None, None, adapter=adapter
            )

        self.assertEqual(len(requests_seen), 2)
        url1, payload1, headers1 = requests_seen[0]
        self.assertEqual(url1, "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent")
        self.assertEqual(headers1["x-goog-api-key"], "AIzaDummyKeyForUnitTest1234")
        self.assertIn("parametersJsonSchema", payload1["tools"][0]["functionDeclarations"][0])

        # 第二轮请求必须原样保留 thoughtSignature，并将 functionResponse 放在 user 角色下。
        contents2 = requests_seen[1][1]["contents"]
        self.assertEqual(contents2[1]["role"], "model")
        self.assertEqual(contents2[1]["parts"][0]["thoughtSignature"], "sig-opaque-12345")
        self.assertEqual(contents2[2]["role"], "user")
        self.assertIn("functionResponse", contents2[2]["parts"][0])

        # 即便模型尝试传 2026-12-01 及 code=None / codes=[]，仍严格锁定 2024-06-28。
        self.assertEqual(summary_calls, [(20, "2024-06-28", "momentum", None)])
        self.assertEqual(res["date"], "2024-06-28")
        self.assertIn("-21.19%", res["answer"])
        self.assertIn("Gemini Ultra", res["source"])

    def test_openai_compat_adapter_and_http_test_and_ask_routing(self):
        data = snapshot("2026-12-02", "2026-12-01")
        guanshi.persist(self.db, data, mode="backfill", at=guanshi.now(), membership=None)

        live_http.dispatch(
            self.db,
            "POST",
            "/api/llm-config/providers",
            {},
            {
                "id": "deepseek-main",
                "label": "DeepSeek",
                "type": "openai_compat",
                "model": "deepseek-chat",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "sk-deepseek-unit-test-9999",
                "activate": True,
            },
        )

        # 测试连接接口（POST /api/llm-config/test）
        def fake_ping(url, payload, headers, timeout=30):
            self.assertEqual(url, "https://api.deepseek.com/v1/chat/completions")
            self.assertEqual(headers["Authorization"], "Bearer sk-deepseek-unit-test-9999")
            return {"choices": [{"message": {"role": "assistant", "content": "OK"}}]}

        with patch.object(llm_provider, "_http_json", side_effect=fake_ping):
            ping = live_http.dispatch(self.db, "POST", "/api/llm-config/test", {}, {"id": "deepseek-main"})
        self.assertTrue(ping["ok"])
        self.assertEqual(ping["model"], "deepseek-chat")
        self.assertEqual(ping["reply"], "OK")

        # POST /api/ask 在未传 CLI --local-model 时自动走网页激活的 Provider。
        turns = []

        def fake_chat(url, payload, headers, timeout=90):
            turns.append(payload)
            if len(turns) == 1:
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_ds_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_evidence",
                                            "arguments": json.dumps({"topic": "digest", "horizon": 20, "code": None}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            return {"choices": [{"message": {"role": "assistant", "content": "完成"}}]}

        with patch.object(llm_provider, "_http_json", side_effect=fake_chat):
            ans = live_http.dispatch(
                self.db,
                "POST",
                "/api/ask",
                {},
                {"date": "2026-12-02", "horizon": 20, "question": "今天10万元谁买不起？"},
            )
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["messages"][-1]["role"], "tool")
        self.assertEqual(turns[1]["messages"][-1]["tool_call_id"], "call_ds_1")
        self.assertIn("个人账户可买核对", ans["answer"])
        self.assertIn("DeepSeek", ans["source"])

    def test_public_origin_validation_and_host_origin_isolation(self):
        self.assertIsNone(live_http.parse_public_origin(None))
        self.assertIsNone(live_http.parse_public_origin("  "))
        self.assertEqual(
            live_http.parse_public_origin("https://Stock.WangJinKun333.me/"),
            ("https", "stock.wangjinkun333.me"),
        )
        for bad in ("ftp://example.com", "https://example.com/path", "https://user:pass@example.com", "example.com"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    live_http.parse_public_origin(bad)

        mapping = live_http.allowed_host_origins(8765, "https://stock.wangjinkun333.me")
        self.assertEqual(mapping["127.0.0.1:8765"], {"http://127.0.0.1:8765"})
        self.assertEqual(mapping["localhost:8765"], {"http://localhost:8765"})
        self.assertEqual(mapping["stock.wangjinkun333.me"], {"https://stock.wangjinkun333.me"})
        self.assertNotIn("http://stock.wangjinkun333.me", mapping["stock.wangjinkun333.me"])
        self.assertNotIn("evil.example.com", mapping)

    def test_gemini_4_neon_high_thinking_and_cost_estimation(self):
        # 默认 Gemini 预设必须指向 gemini-4-neon + high 思考程度。
        gemini_preset = next(p for p in llm_provider.PRESETS if p["preset"] == "gemini")
        self.assertEqual(gemini_preset["model"], "gemini-4-neon")
        self.assertEqual(gemini_preset["thinking_level"], "high")

        saved = live_http.dispatch(
            self.db,
            "POST",
            "/api/llm-config/providers",
            {},
            {
                "id": "gemini-ultra",
                "label": "Gemini 4 Neon",
                "type": "gemini",
                "model": "gemini-4-neon",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "api_key": "AIzaSyNeonTestKey1234567890",
                "activate": True,
            },
        )
        self.assertEqual(saved["providers"][0]["thinking_level"], "high")
        self.assertIn("gemini-4-neon · high", saved["active_mode"])

        seen_payloads = []

        def fake_post(url, payload, headers, timeout=90):
            seen_payloads.append((url, payload, timeout))
            return {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "内部思考草稿不应该出现在正文", "thought": True},
                                {"text": "### 1. 核心结论\n结构偏强。"},
                            ],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "cachedContentTokenCount": 200,
                    "candidatesTokenCount": 300,
                    "thoughtsTokenCount": 700,
                },
            }

        cfg = llm_provider.get_active_provider(self.cfg_path)
        adapter = llm_provider.GeminiAdapter(cfg, http_post=fake_post)
        text, usage = adapter.generate_text_with_usage("sys", [{"role": "user", "content": "分析寒武纪"}])
        self.assertEqual(text, "### 1. 核心结论\n结构偏强。")
        self.assertEqual(seen_payloads[0][1]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "HIGH"})
        self.assertEqual(seen_payloads[0][1]["generationConfig"]["maxOutputTokens"], 16384)
        self.assertEqual(seen_payloads[0][2], 110)
        self.assertFalse(usage.estimated)
        self.assertEqual(usage.prompt_tokens, 1000)
        self.assertEqual(usage.cached_tokens, 200)
        self.assertEqual(usage.output_tokens, 300)
        self.assertEqual(usage.thought_tokens, 700)

        # gemini-4-neon: (800*3 + 200*0.15 + 1000*15) / 1e6 = 0.01743
        cost = llm_provider.estimate_cost_usd("gemini", "gemini-4-neon", usage)
        self.assertAlmostEqual(cost, 0.01743, places=6)
        self.assertEqual(llm_provider.estimate_cost_usd("ollama", "qwen2.5:7b", usage), 0.0)

        # test_connection 对思考模型应使用 LOW + 2048 防止 maxOutputTokens 耗尽于思考。
        ping = adapter.test_connection()
        self.assertTrue(ping["ok"])
        self.assertEqual(seen_payloads[1][1]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "LOW"})
        self.assertEqual(seen_payloads[1][1]["generationConfig"]["maxOutputTokens"], 2048)

        # 上游缺失 usageMetadata 时走保守字数估算，防止零扣费绕过。
        def fake_no_usage(url, payload, headers, timeout=90):
            return {"candidates": [{"content": {"role": "model", "parts": [{"text": "简短答复"}]}}]}

        adapter2 = llm_provider.GeminiAdapter(cfg, http_post=fake_no_usage)
        _, est_usage = adapter2.generate_text_with_usage("系统提示", [{"role": "user", "content": "测试问题"}])
        self.assertTrue(est_usage.estimated)
        self.assertGreater(est_usage.total_tokens, 0)
        self.assertGreater(llm_provider.estimate_cost_usd("gemini", "gemini-4-neon", est_usage), 0.0)

    def test_carbon_audit_security_ssrf_env_allowlist_and_thinking_billing(self):
        # 1. 禁止通过 api_key_env 窃取非白名单环境变量（如 DATABASE_URL）。
        with self.assertRaises(ValueError):
            live_http.dispatch(
                self.db,
                "POST",
                "/api/llm-config/providers",
                {},
                {
                    "id": "evil-env",
                    "label": "Evil",
                    "type": "openai_compat",
                    "model": "gpt-4o",
                    "base_url": "https://api.openai.com/v1",
                    "api_key_env": "DATABASE_URL",
                },
            )

        # 2. 更新 provider 时若变更 base_url 或 type，严禁继承原 api_key（防止换址窃取明文密钥）。
        live_http.dispatch(
            self.db,
            "POST",
            "/api/llm-config/providers",
            {},
            {
                "id": "key-guard",
                "label": "Key Guard",
                "type": "openai_compat",
                "model": "deepseek-chat",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "sk-original-secret-1234567890",
            },
        )
        updated = live_http.dispatch(
            self.db,
            "POST",
            "/api/llm-config/providers",
            {},
            {
                "id": "key-guard",
                "label": "Key Guard Moved",
                "type": "openai_compat",
                "model": "deepseek-chat",
                "base_url": "https://other.example.com/v1",
            },
        )
        moved = next(p for p in updated["providers"] if p["id"] == "key-guard")
        self.assertFalse(moved["has_api_key"])

        # 3. 公开部署模式（GUANSHI_PUBLIC_ORIGIN 非空）禁止内网/回环地址与 ollama SSRF。
        with patch.dict(os.environ, {"GUANSHI_PUBLIC_ORIGIN": "https://stock.example.com"}, clear=False):
            for bad_url in ("http://127.0.0.1:8080/v1", "http://169.254.169.254/latest", "http://10.0.0.5/v1"):
                with self.subTest(bad_url=bad_url):
                    with self.assertRaises(ValueError):
                        llm_provider._validate_base_url(bad_url, "openai_compat")
            with self.assertRaises(ValueError):
                llm_provider._validate_base_url("http://127.0.0.1:11434", "ollama")

        # 4. 思考耗尽导致空文本截断时，ProviderError 仍携带 usage 以便照常计费，杜绝免费刷思考 Token。
        cfg = llm_provider.ProviderConfig(
            id="gemini-empty",
            label="Gemini Empty",
            type="gemini",
            model="gemini-4-neon",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="AIzaSyDummyKeyForTest12345",
            thinking_level="high",
        )

        def fake_thought_only(url, payload, headers, timeout=90):
            return {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "只思考未输出", "thought": True}]}}],
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 0, "thoughtsTokenCount": 4000},
            }

        adapter = llm_provider.GeminiAdapter(cfg, http_post=fake_thought_only)
        with self.assertRaises(llm_provider.ProviderError) as ctx:
            adapter.generate_text_with_usage("sys", [{"role": "user", "content": "hi"}])
        self.assertIsNotNone(ctx.exception.usage)
        self.assertEqual(ctx.exception.usage.thought_tokens, 4000)
        self.assertGreater(llm_provider.estimate_cost_usd("gemini", "gemini-4-neon", ctx.exception.usage), 0.0)
        # >200k 长上下文阶梯计价
        long_usage = llm_provider.UsageStats(prompt_tokens=250_000, output_tokens=1000)
        short_usage = llm_provider.UsageStats(prompt_tokens=100_000, output_tokens=1000)
        self.assertGreater(
            llm_provider.estimate_cost_usd("gemini", "gemini-4-neon", long_usage),
            llm_provider.estimate_cost_usd("gemini", "gemini-4-neon", short_usage) * 2.5,
        )



if __name__ == "__main__":
    unittest.main()
