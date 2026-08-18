import http.client
import json
import os
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gateway


class TestConfig:
    host = "127.0.0.1"
    port = 0
    gateway_api_key = "test-gateway-key"
    ollama_api_key = "test-ollama-key"
    ollama_base_url = "https://example.invalid"
    request_timeout = 1
    model_cache_seconds = 300
    keys_file = ""  # KeyPool tests point this at a temp file per-test
    exhausted_statuses = {402, 429}
    exhausted_patterns = ["quota", "limit", "usage", "insufficient", "exhausted"]
    key_cooldown_seconds = 3600
    usage_poll_seconds = 60
    usage_min_sample_gap_seconds = 30
    daily_usage_window_seconds = 24 * 3600
    max_daily_usage_fraction = 0.14
    resets_file = ""  # tests that need anchors pass a temp file per-test
    samples_file = ""  # no persistence by default; per-test tmp file when needed
    baseline_file = ""  # daily-baseline persistence (per-test tmp when needed)
    daily_reset_tz = ""  # empty = system local tz
    dynamic_cap_min = 0.02
    dynamic_cap_max = 0.5
    reset_auto_advance = True
    route_overrides = {
        "claude-sonnet-4-6": "kimi-k2.7-code",
        "claude-opus-4-8": "deepseek-v4-pro",
        "claude-haiku-4-5-20251001": "gpt-oss:20b",
    }


class FakeClient:
    def __init__(self):
        self.last_body = None

    def list_models(self, force=False, api_key=None):
        return [
            {"model": "kimi-k2.7-code", "modified_at": "2026-07-01T00:00:00Z"},
            {"model": "deepseek-v4-pro", "modified_at": "2026-07-01T00:00:00Z"},
            {"model": "gpt-oss:20b", "modified_at": "2026-07-01T00:00:00Z"},
        ]

    def chat(self, body, api_key=None):
        self.last_body = body
        return {
            "message": {"role": "assistant", "content": "hello from Ollama"},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 11,
            "eval_count": 4,
        }

    def chat_stream(self, body, api_key=None):
        self.last_body = body
        return iter(
            [
                {"message": {"role": "assistant", "content": "", "thinking": "hidden"}, "done": False},
                {"message": {"role": "assistant", "content": "hello "}, "done": False},
                {"message": {"role": "assistant", "content": "stream"}, "done": False},
                {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 7, "eval_count": 2},
            ]
        )


class GatewayHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = FakeClient()
        app = gateway.GatewayApp(TestConfig(), client=cls.client)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def request(self, method, path, payload=None, key="test-gateway-key"):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {"Authorization": "Bearer " + key}
        body = None
        if payload is not None:
            body = json.dumps(payload)
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, response.getheader("content-type"), data

    def test_health_does_not_require_auth(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request("GET", "/health")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read())["status"], "ok")
        connection.close()

    def test_models_are_anthropic_shaped_and_include_all_cloud_models(self):
        status, _, data = self.request("GET", "/v1/models")
        payload = json.loads(data)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"][0]["id"], "claude-sonnet-4-6")
        self.assertTrue(all(item["type"] == "model" for item in payload["data"]))
        self.assertTrue(all(item["anthropic_family_tier"] in ("haiku", "sonnet", "opus") for item in payload["data"]))
        self.assertTrue(all("anthropic_family_tier" in item for item in payload["data"][3:]))
        self.assertEqual(len(payload["data"]), 6)

    def test_invalid_gateway_key_is_rejected(self):
        status, _, data = self.request("GET", "/v1/models", key="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(data)["error"]["type"], "authentication_error")

    def test_nonstream_message_translation(self):
        status, _, data = self.request(
            "POST",
            "/v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 32,
                "system": [{"type": "text", "text": "Be concise"}],
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}],
            },
        )
        payload = json.loads(data)
        self.assertEqual(status, 200)
        self.assertEqual(payload["type"], "message")
        self.assertEqual(payload["content"][0]["text"], "hello from Ollama")
        self.assertEqual(self.client.last_body["model"], "kimi-k2.7-code")
        self.assertEqual(self.client.last_body["messages"][0], {"role": "system", "content": "Be concise"})
        self.assertEqual(self.client.last_body["options"]["num_predict"], 32)

    def test_stream_is_anthropic_sse(self):
        status, content_type, data = self.request(
            "POST",
            "/v1/messages",
            {
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 16,
                "stream": True,
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
        text = data.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/event-stream")
        self.assertIn("event: message_start", text)
        self.assertIn("event: ping", text)
        self.assertIn('"type":"text_delta","text":"hello "', text)
        self.assertIn("event: message_stop", text)
        # The final message_delta usage must include input_tokens (from
        # prompt_eval_count), not just output_tokens.
        self.assertIn('"input_tokens":7', text)
        self.assertIn('"output_tokens":2', text)


class TranslationTests(unittest.TestCase):
    def test_model_family_tier_does_not_misclassify_120b_as_20b(self):
        self.assertEqual(gateway.anthropic_family_tier("gpt-oss:120b"), "opus")
        self.assertEqual(gateway.anthropic_family_tier("gpt-oss:20b"), "haiku")

    def test_claude_desktop_internal_roles_are_supported(self):
        messages = [
            {"role": "system", "content": "System context"},
            {"role": "developer", "content": [{"type": "text", "text": "Developer context"}]},
            {"role": "human", "content": "Hello"},
            {"role": "ai", "content": "Hi"},
            {"role": "tool", "name": "read_file", "content": "file contents"},
        ]
        translated = gateway.translate_messages(messages)
        self.assertEqual(translated[0], {"role": "system", "content": "System context"})
        self.assertEqual(translated[1], {"role": "system", "content": "Developer context"})
        self.assertEqual(translated[2], {"role": "user", "content": "Hello"})
        self.assertEqual(translated[3], {"role": "assistant", "content": "Hi"})
        self.assertEqual(translated[4], {"role": "tool", "content": "file contents", "tool_name": "read_file"})

    def test_tool_use_and_result_round_trip_to_ollama_shape(self):
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Checking"},
                    {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Berlin"}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "24 C"}],
            },
        ]
        translated = gateway.translate_messages(messages)
        self.assertEqual(translated[0]["tool_calls"][0]["function"]["name"], "weather")
        self.assertEqual(translated[1], {"role": "tool", "content": "24 C", "tool_name": "weather"})

    def test_tool_response_becomes_anthropic_tool_use(self):
        response = gateway.anthropic_response(
            {
                "message": {"content": "", "tool_calls": [{"function": {"name": "weather", "arguments": {"city": "Berlin"}}}]},
                "done_reason": "stop",
            },
            "claude-sonnet-4-6",
        )
        self.assertEqual(response["stop_reason"], "tool_use")
        self.assertEqual(response["content"][0]["type"], "tool_use")
        self.assertEqual(response["content"][0]["input"], {"city": "Berlin"})


import tempfile


class KeyPoolTests(unittest.TestCase):
    def _pool_from(self, keys_lines, cooldown=3600, fallback_key=""):
        fd, path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as handle:
            handle.write(keys_lines)
        cfg = gateway.Config.__new__(gateway.Config)
        cfg.keys_file = path
        cfg.ollama_api_key = fallback_key
        cfg.key_cooldown_seconds = cooldown
        try:
            return gateway.KeyPool(cfg), path
        finally:
            pass

    def test_loads_keys_one_per_line_ignoring_comments_and_blanks(self):
        pool, path = self._pool_from("# comment\nollama-aaa\n\n  ollama-bbb \n")
        self.assertEqual(pool.keys, ["ollama-aaa", "ollama-bbb"])
        os.unlink(path)

    def test_falls_back_to_env_key_when_file_absent(self):
        cfg = gateway.Config.__new__(gateway.Config)
        cfg.keys_file = "/does/not/exist"
        cfg.ollama_api_key = "ollama-env"
        cfg.key_cooldown_seconds = 3600
        pool = gateway.KeyPool(cfg)
        self.assertEqual(pool.keys, ["ollama-env"])

    def test_raises_when_no_keys_configured(self):
        cfg = gateway.Config.__new__(gateway.Config)
        cfg.keys_file = "/does/not/exist"
        cfg.ollama_api_key = ""
        cfg.key_cooldown_seconds = 3600
        with self.assertRaises(gateway.GatewayError):
            gateway.KeyPool(cfg)

    def test_current_returns_active_key_and_advances_on_exhaustion(self):
        pool, path = self._pool_from("ollama-aaa\nollama-bbb\n")
        self.assertEqual(pool.current(), "ollama-aaa")
        pool.mark_exhausted(0, (402, "quota exceeded"))
        self.assertIsNone(pool.current())
        self.assertTrue(pool.advance())
        self.assertEqual(pool.current(), "ollama-bbb")
        os.unlink(path)

    def test_all_exhausted_when_no_active_key(self):
        pool, path = self._pool_from("ollama-aaa\nollama-bbb\n")
        pool.mark_exhausted(0, (402, "quota"))
        pool.mark_exhausted(1, (402, "quota"))
        self.assertFalse(pool.advance())
        self.assertTrue(pool.all_exhausted())
        os.unlink(path)

    def test_revive_expired_resets_key_past_cooldown(self):
        times = [1000.0]

        def fake_clock():
            return times[0]

        pool, path = self._pool_from("ollama-aaa\n", cooldown=60)
        pool._clock = fake_clock
        pool.mark_exhausted(0, (402, "quota"))
        # within cooldown -> not revived
        times[0] = 1030.0
        pool.revive_expired()
        self.assertIsNone(pool.current())
        # past cooldown -> revived
        times[0] = 1070.0
        pool.revive_expired()
        self.assertEqual(pool.current(), "ollama-aaa")
        os.unlink(path)

    def test_snapshot_never_exposes_key_text(self):
        pool, path = self._pool_from("ollama-aaa\nollama-bbb\n")
        pool.mark_exhausted(0, (402, "quota exceeded"))
        snap = pool.snapshot()
        self.assertEqual(snap["total"], 2)
        self.assertEqual(snap["keys"][0]["status"], "exhausted")
        self.assertEqual(snap["keys"][1]["status"], "active")
        blob = json.dumps(snap)
        self.assertNotIn("ollama-aaa", blob)
        self.assertNotIn("ollama-bbb", blob)
        os.unlink(path)

    def test_cooldown_zero_disables_revive(self):
        pool, path = self._pool_from("ollama-aaa\n", cooldown=0)
        pool.mark_exhausted(0, (402, "quota"))
        pool.revive_expired()
        self.assertIsNone(pool.current())
        self.assertTrue(pool.all_exhausted())
        os.unlink(path)


class FakeBehaviorClient:
    """A client whose chat response depends on the api_key used.

    behaviors maps key -> ("ok", response_dict) | ("exhausted", status, msg) | ("error", status, msg).
    Records the list of keys actually used in self.calls.
    """

    def __init__(self, behaviors):
        self.behaviors = behaviors
        self.calls = []

    def list_models(self, force=False, api_key=None):
        return [
            {"model": "kimi-k2.7-code", "modified_at": "2026-07-01T00:00:00Z"},
        ]

    def chat(self, body, api_key=None):
        self.calls.append(api_key)
        default_ok = {
            "message": {"role": "assistant", "content": "ok"},
            "done": True, "done_reason": "stop",
            "prompt_eval_count": 1, "eval_count": 1,
        }
        behavior = self.behaviors.get(api_key, ("ok", default_ok))
        kind = behavior[0]
        if kind == "ok":
            return behavior[1] if behavior[1] is not None else default_ok
        raise gateway.GatewayError(behavior[1], behavior[2], "upstream_api_error")

    def chat_stream(self, body, api_key=None):
        self.calls.append(api_key)
        behavior = self.behaviors.get(api_key, ("ok", None))
        kind = behavior[0]
        if kind == "ok":
            return iter([
                {"message": {"role": "assistant", "content": "ok"}, "done": False},
                {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop", "eval_count": 1},
            ])
        raise gateway.GatewayError(behavior[1], behavior[2], "upstream_api_error")


class RotationAppMixin:
    """Builds a GatewayApp with a KeyPool from a temp keys file and a given client."""

    @staticmethod
    def make_app(behaviors, keys):
        fd, path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(keys) + "\n")
        cfg = gateway.Config.__new__(gateway.Config)
        cfg.host = "127.0.0.1"
        cfg.port = 0
        cfg.gateway_api_key = "test-gateway-key"
        cfg.ollama_api_key = ""
        cfg.ollama_base_url = "https://example.invalid"
        cfg.request_timeout = 1
        cfg.model_cache_seconds = 300
        cfg.keys_file = path
        cfg.exhausted_statuses = {402, 429}
        cfg.exhausted_patterns = ["quota", "limit", "usage", "insufficient", "exhausted"]
        cfg.key_cooldown_seconds = 3600
        cfg.usage_poll_seconds = 60
        cfg.usage_min_sample_gap_seconds = 30
        cfg.daily_usage_window_seconds = 24 * 3600
        cfg.max_daily_usage_fraction = 0.14
        cfg.resets_file = ""  # no anchor by default -> fixed fallback cap
        cfg.samples_file = ""  # no persistence in rotation tests
        cfg.baseline_file = ""
        cfg.daily_reset_tz = ""
        cfg.dynamic_cap_min = 0.02
        cfg.dynamic_cap_max = 0.5
        cfg.reset_auto_advance = True
        cfg.route_overrides = {
            "claude-sonnet-4-6": "kimi-k2.7-code",
            "claude-opus-4-8": "deepseek-v4-pro",
            "claude-haiku-4-5-20251001": "gpt-oss:20b",
        }
        client = FakeBehaviorClient(behaviors)
        app = gateway.GatewayApp(cfg, client=client)
        app._keys_path = path
        app._fake_client = client
        return app


class KeyRotationTests(unittest.TestCase):
    def _request(self, app, payload):
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/v1/messages", json.dumps(payload),
                          {"Authorization": "Bearer test-gateway-key", "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            os.unlink(app._keys_path)

    def _msg_payload(self):
        return {"model": "claude-sonnet-4-6", "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}]}

    def test_first_key_exhausted_rotates_to_second(self):
        behaviors = {
            "ollama-aaa": ("exhausted", 402, "quota exceeded"),
            "ollama-bbb": ("ok", None),
        }
        app = RotationAppMixin.make_app(behaviors, ["ollama-aaa", "ollama-bbb"])
        status, data = self._request(app, self._msg_payload())
        self.assertEqual(status, 200)
        self.assertEqual(app._fake_client.calls, ["ollama-aaa", "ollama-bbb"])

    def test_all_keys_exhausted_returns_503(self):
        behaviors = {
            "ollama-aaa": ("exhausted", 402, "quota exceeded"),
            "ollama-bbb": ("exhausted", 429, "rate limit exceeded"),
        }
        app = RotationAppMixin.make_app(behaviors, ["ollama-aaa", "ollama-bbb"])
        status, data = self._request(app, self._msg_payload())
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(data)["error"]["type"], "all_keys_exhausted")

    def test_non_exhaustion_error_is_passed_through_without_rotation(self):
        behaviors = {
            "ollama-aaa": ("error", 500, "internal server error"),
            "ollama-bbb": ("ok", None),
        }
        app = RotationAppMixin.make_app(behaviors, ["ollama-aaa", "ollama-bbb"])
        status, data = self._request(app, self._msg_payload())
        self.assertEqual(status, 500)
        self.assertEqual(app._fake_client.calls, ["ollama-aaa"])  # did not burn key bbb

    def test_body_pattern_match_on_4xx_rotates(self):
        behaviors = {
            "ollama-aaa": ("exhausted", 400, "usage limit reached for this key"),
            "ollama-bbb": ("ok", None),
        }
        app = RotationAppMixin.make_app(behaviors, ["ollama-aaa", "ollama-bbb"])
        status, data = self._request(app, self._msg_payload())
        self.assertEqual(status, 200)
        self.assertEqual(app._fake_client.calls, ["ollama-aaa", "ollama-bbb"])

    def test_mark_exhausted_uses_captured_index_not_stale_active_index(self):
        # Two keys; force the active key to be exhausted and verify mark_exhausted
        # targets the index that was acquired, by checking the OTHER key stays active.
        behaviors = {"ollama-aaa": ("exhausted", 402, "quota exceeded")}
        app = RotationAppMixin.make_app(behaviors, ["ollama-aaa", "ollama-bbb"])
        # Exhaust aaa via a real request; bbb must remain active and be used next.
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/v1/messages",
                         json.dumps({"model": "claude-sonnet-4-6", "max_tokens": 8,
                                     "messages": [{"role": "user", "content": "hi"}]}),
                         {"Authorization": "Bearer test-gateway-key", "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            # aaa exhausted -> rotated to bbb (ok default) -> 200
            self.assertEqual(resp.status, 200)
            self.assertEqual(app._fake_client.calls, ["ollama-aaa", "ollama-bbb"])
            snap = app.pool.snapshot()
            self.assertEqual(snap["keys"][0]["status"], "exhausted")
            self.assertEqual(snap["keys"][1]["status"], "active")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            os.unlink(app._keys_path)

    def test_revived_key_is_used_when_active_index_points_at_exhausted_key(self):
        # Reproduces the final-review Critical bug: after staggered exhaustion
        # + partial cooldown revival, the next request must succeed using the
        # revived key, not 503.
        behaviors = {"ollama-aaa": ("ok", None), "ollama-bbb": ("ok", None)}
        app = RotationAppMixin.make_app(behaviors, ["ollama-aaa", "ollama-bbb"])
        pool = app.pool
        pool.config.key_cooldown_seconds = 60
        times = [1000.0]
        pool._clock = lambda: times[0]
        # Exhaust aaa first (t=1000); advance moves active_index to bbb.
        pool.mark_exhausted(0, (402, "quota"))
        pool.advance()  # active_index -> 1 (bbb, active)
        # Exhaust bbb (t=1020); advance fails (aaa still exhausted), active_index stays 1.
        times[0] = 1020.0
        pool.mark_exhausted(1, (402, "quota"))
        pool.advance()  # returns False; active_index stays 1 (bbb, exhausted)
        # Advance clock past aaa's cooldown (1000+60=1060) but not bbb's (1020+60=1080).
        times[0] = 1061.0
        # with_rotation calls revive_expired() itself, reviving aaa only.
        status, _ = self._request(app, self._msg_payload())
        self.assertEqual(status, 200)
        self.assertEqual(app._fake_client.calls, ["ollama-aaa"])


class KeysEndpointTests(unittest.TestCase):
    def _app(self, behaviors, keys):
        return RotationAppMixin.make_app(behaviors, keys)

    def _call(self, app, method, path, key="test-gateway-key"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request(method, path, None, {"Authorization": "Bearer " + key})
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            os.unlink(app._keys_path)

    def test_keys_snapshot_has_no_key_text(self):
        app = self._app({}, ["ollama-aaa", "ollama-bbb"])
        status, data = self._call(app, "GET", "/keys")
        self.assertEqual(status, 200)
        blob = data.decode("utf-8")
        self.assertNotIn("ollama-aaa", blob)
        self.assertNotIn("ollama-bbb", blob)
        payload = json.loads(data)
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["keys"][0]["status"], "active")

    def test_keys_requires_auth(self):
        app = self._app({}, ["ollama-aaa"])
        status, _ = self._call(app, "GET", "/keys", key="wrong")
        self.assertEqual(status, 401)

    def test_keys_reload_picks_up_new_key(self):
        app = self._app({}, ["ollama-aaa"])
        # append a new key to the file, then reload
        with open(app._keys_path, "a") as handle:
            handle.write("ollama-bbb\n")
        status, data = self._call(app, "POST", "/keys/reload")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["total"], 2)

    def test_message_uses_rotation_through_http(self):
        behaviors = {
            "ollama-aaa": ("exhausted", 402, "quota exceeded"),
            "ollama-bbb": ("ok", None),
        }
        app = self._app(behaviors, ["ollama-aaa", "ollama-bbb"])
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/v1/messages",
                         json.dumps({"model": "claude-sonnet-4-6", "max_tokens": 8,
                                     "messages": [{"role": "user", "content": "hi"}]}),
                         {"Authorization": "Bearer test-gateway-key", "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(app._fake_client.calls, ["ollama-aaa", "ollama-bbb"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            os.unlink(app._keys_path)


class FakeUsageClient:
    """A UsageClient stand-in that returns a programmable usage per key index.

    No network. ``map`` is index -> weekly usage fraction (or None for unknown).
    Records every get() call so tests can assert routing behavior.
    """

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def get(self, index, key):
        self.calls.append(index)
        return self.mapping.get(index)


class UsageRotationTests(unittest.TestCase):
    """Tests for usage-aware least-used routing and the rolling daily cap."""

    def _pool(self, keys, mapping, cap=0.14, window=24 * 3600, cooldown=3600,
              clock=None):
        fd, path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(keys) + "\n")
        cfg = gateway.Config.__new__(gateway.Config)
        cfg.keys_file = path
        cfg.ollama_api_key = ""
        cfg.key_cooldown_seconds = cooldown
        cfg.usage_poll_seconds = 60
        cfg.daily_usage_window_seconds = window
        cfg.max_daily_usage_fraction = cap
        usage = FakeUsageClient(mapping)
        if clock is not None:
            # Pass wall_clock=clock so sample timestamps follow the fake clock
            # (deterministic coalescing + aging).
            pool = gateway.KeyPool(cfg, usage_client=usage, clock=clock, wall_clock=clock)
        else:
            pool = gateway.KeyPool(cfg, usage_client=usage)
        pool._path = path
        pool._usage = usage
        return pool

    def test_routes_to_least_used_key(self):
        # key 0 at 0.30, key 1 at 0.10 -> must pick key 1
        pool = self._pool(["aaa", "bbb"], {0: 0.30, 1: 0.10})
        pool.refresh_usage()
        index, key = pool.acquire()
        self.assertEqual((index, key), (1, "bbb"))
        os.unlink(pool._path)

    def test_ties_break_to_lowest_index(self):
        pool = self._pool(["aaa", "bbb"], {0: 0.20, 1: 0.20})
        pool.refresh_usage()
        index, _ = pool.acquire()
        self.assertEqual(index, 0)
        os.unlink(pool._path)

    def test_unknown_usage_keys_are_usable_but_depreferrred(self):
        # key 0 unknown (None), key 1 known low -> prefer key 1
        pool = self._pool(["aaa", "bbb"], {0: None, 1: 0.05})
        pool.refresh_usage()
        index, _ = pool.acquire()
        self.assertEqual(index, 1)
        os.unlink(pool._path)

    def test_only_unknown_usage_still_routes(self):
        # both unknown -> must still return a key (round-robin fallback via +inf tie)
        pool = self._pool(["aaa", "bbb"], {0: None, 1: None})
        pool.refresh_usage()
        index, key = pool.acquire()
        self.assertIsNotNone(key)
        self.assertEqual(index, 0)  # lowest index wins the +inf tie
        os.unlink(pool._path)

    def test_daily_cap_locks_a_key_when_delta_exceeds_cap(self):
        # window=1000s, cap=0.14. Make key 0 daily-capped by rising it past the
        # cap, then set key 0's *absolute* usage BELOW key 1's. If the cap works,
        # the capped key 0 is skipped and the higher-usage key 1 is chosen.
        times = [1000.0]

        def fake_clock():
            return times[0]

        pool = self._pool(["aaa", "bbb"], {0: 0.10, 1: 0.50},
                          cap=0.14, window=1000, clock=fake_clock)
        pool.refresh_usage()
        # Rise key 0 from 0.10 to 0.25 -> delta 0.15 > cap -> daily-capped.
        pool._usage.mapping[0] = 0.25
        times[0] = 1100.0
        pool.refresh_usage()
        snap = pool.snapshot()
        self.assertTrue(snap["keys"][0]["daily_capped"])
        self.assertFalse(snap["keys"][1]["daily_capped"])
        # Now make the capped key 0 the lowest-usage key (0.25 < 0.50). A naive
        # least-used pick would choose key 0; the cap must force key 1 instead.
        index, _ = pool.acquire()
        self.assertEqual(index, 1)  # key 0 capped despite lower absolute usage
        os.unlink(pool._path)

    def test_daily_cap_unlocks_when_oldest_sample_rolls_out(self):
        # window=1000s, cap=0.14. Drive usage 0.10 -> 0.25 (cap it), then advance
        # time past the window and drop usage so the rolling delta < cap.
        times = [1000.0]

        def fake_clock():
            return times[0]

        pool = self._pool(["aaa", "bbb"], {0: 0.10, 1: 0.05},
                          cap=0.14, window=1000, clock=fake_clock)
        pool.refresh_usage()
        pool._usage.mapping[0] = 0.25
        times[0] = 1100.0
        pool.refresh_usage()
        self.assertTrue(pool.snapshot()["keys"][0]["daily_capped"])
        # advance past window, set usage so the in-window delta is now < cap
        times[0] = 2100.0  # the 0.10 sample at t=1000 is now outside the window
        pool._usage.mapping[0] = 0.20  # delta from 0.25->0.20 is negative
        pool.refresh_usage()
        self.assertFalse(pool.snapshot()["keys"][0]["daily_capped"])
        os.unlink(pool._path)

    def test_all_keys_capped_hard_blocks(self):
        # NEW behavior: when all active keys are daily-capped, acquire returns
        # (None, None) so with_rotation raises 503 — the cap actually enforces
        # pacing instead of falling back to a capped key.
        times = [1000.0]

        def fake_clock():
            return times[0]

        pool = self._pool(["aaa", "bbb"], {0: 0.10, 1: 0.20},
                          cap=0.05, window=1000, clock=fake_clock)
        pool.refresh_usage()
        pool._usage.mapping[0] = 0.20  # delta 0.10 > cap 0.05 -> cap key 0
        pool._usage.mapping[1] = 0.40  # delta 0.20 > cap 0.05 -> cap key 1
        times[0] = 1100.0
        pool.refresh_usage()
        snap = pool.snapshot()
        self.assertTrue(snap["keys"][0]["daily_capped"])
        self.assertTrue(snap["keys"][1]["daily_capped"])
        index, key = pool.acquire()
        self.assertIsNone(key)  # hard-block: no key served when all capped
        self.assertIsNone(index)
        os.unlink(pool._path)

    def test_usage_fetch_failure_does_not_break_routing_over_http(self):
        # Real UsageClient against an invalid upstream: refresh_usage swallows
        # the error, usage stays unknown, acquire falls back to round-robin and
        # the request still succeeds through the normal exhaustion path.
        behaviors = {
            "ollama-aaa": ("ok", None),
        }
        app = RotationAppMixin.make_app(behaviors, ["ollama-aaa"])
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/v1/messages",
                         json.dumps({"model": "claude-sonnet-4-6", "max_tokens": 8,
                                     "messages": [{"role": "user", "content": "hi"}]}),
                         {"Authorization": "Bearer test-gateway-key",
                          "Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            self.assertEqual(resp.status, 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            os.unlink(app._keys_path)

    def test_usage_endpoint_exposes_usage_and_cap_state(self):
        app = RotationAppMixin.make_app({"ollama-aaa": ("ok", None)}, ["ollama-aaa"])
        # inject a fake usage client so /usage has deterministic data
        app.pool.usage_client = FakeUsageClient({0: 0.17})
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(app))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/usage",
                         headers={"Authorization": "Bearer test-gateway-key"})
            resp = conn.getresponse()
            body = json.loads(resp.read())
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body["total"], 1)
            self.assertAlmostEqual(body["keys"][0]["weekly_usage"], 0.17)
            self.assertFalse(body["keys"][0]["daily_capped"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            os.unlink(app._keys_path)


class DynamicCapTests(unittest.TestCase):
    """Tests for the per-key dynamic daily cap and reset-anchor self-correction."""

    def _pool(self, keys, mapping, resets=None, cap_min=0.02, cap_max=0.5,
              fallback=0.14, window=24 * 3600, clock=None, wall_clock=None,
              auto_advance=True):
        fd, path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(keys) + "\n")
        resets_path = ""
        if resets is not None:
            fd2, resets_path = tempfile.mkstemp(suffix=".json")
            with os.fdopen(fd2, "w") as handle:
                json.dump({str(k): v for k, v in resets.items()}, handle)
        cfg = gateway.Config.__new__(gateway.Config)
        cfg.keys_file = path
        cfg.ollama_api_key = ""
        cfg.key_cooldown_seconds = 3600
        cfg.usage_poll_seconds = 60
        cfg.daily_usage_window_seconds = window
        cfg.max_daily_usage_fraction = fallback
        cfg.resets_file = resets_path
        cfg.samples_file = ""
        cfg.baseline_file = ""
        cfg.daily_reset_tz = ""
        cfg.dynamic_cap_min = cap_min
        cfg.dynamic_cap_max = cap_max
        cfg.reset_auto_advance = auto_advance
        usage = FakeUsageClient(mapping)
        if wall_clock is not None:
            anchor = gateway.ResetAnchor(cfg, clock=wall_clock)
        else:
            anchor = gateway.ResetAnchor(cfg)
        # Tests that drive time (clock) want the usage-sample wall clock to
        # follow the same fake clock so sample aging works deterministically.
        sample_clock = wall_clock if wall_clock is not None else clock
        kwargs = {"usage_client": usage, "reset_anchor": anchor}
        if sample_clock is not None:
            kwargs["wall_clock"] = sample_clock
        if clock is not None:
            kwargs["clock"] = clock
        pool = gateway.KeyPool(cfg, **kwargs)
        pool._path = path
        pool._resets_path = resets_path
        pool._usage = usage
        pool._anchor = anchor
        return pool

    def _cleanup(self, pool):
        os.unlink(pool._path)
        if pool._resets_path:
            os.unlink(pool._resets_path)

    def test_dynamic_cap_fresh_week_matches_fixed(self):
        # remaining ~1.0, days_left=6 (ceil of exactly 6 days) -> 1.0/6 ~ 0.167
        wall = [1786387200.0]  # arbitrary "now"
        reset_iso = _iso_days_ahead(wall[0], 6)
        pool = self._pool(["aaa"], {0: 0.0}, resets={0: reset_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        cap = pool.dynamic_cap[0]
        self.assertAlmostEqual(cap, 1.0 / 6, places=2)
        self._cleanup(pool)

    def test_dynamic_cap_your_example_90pct_remaining_2_days(self):
        # remaining 0.90, days_left=2 (Ollama shows "2 days") -> 0.90/2 = 0.45
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 2)
        pool = self._pool(["aaa"], {0: 0.10}, resets={0: reset_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        self.assertAlmostEqual(pool.dynamic_cap[0], 0.45, places=2)
        self._cleanup(pool)

    def test_dynamic_cap_tightens_late_in_week_low_remaining(self):
        # remaining 0.10, days_left=5 -> 0.10/6 ~ 0.0167 -> clamped to MIN 0.02
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 5)
        pool = self._pool(["aaa"], {0: 0.90}, resets={0: reset_iso},
                          cap_min=0.02, wall_clock=lambda: wall[0])
        pool.refresh_usage()
        self.assertEqual(pool.dynamic_cap[0], 0.02)  # clamped to min
        self._cleanup(pool)

    def test_dynamic_cap_final_hours_opens_up(self):
        # days_left=0 (reset imminent), remaining 0.40 -> 0.40/1 = 0.40
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 0)  # reset is "today"
        pool = self._pool(["aaa"], {0: 0.60}, resets={0: reset_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        self.assertAlmostEqual(pool.dynamic_cap[0], 0.40, places=2)
        self._cleanup(pool)

    def test_dynamic_cap_clamps_to_max(self):
        # remaining 1.0, days_left=0 -> 1.0/1 = 1.0 -> clamped to MAX 0.5
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 0)
        pool = self._pool(["aaa"], {0: 0.0}, resets={0: reset_iso},
                          cap_max=0.5, wall_clock=lambda: wall[0])
        pool.refresh_usage()
        self.assertEqual(pool.dynamic_cap[0], 0.5)
        self._cleanup(pool)

    def test_no_anchor_falls_back_to_fixed_cap(self):
        # no resets.json -> dynamic cap = the fixed fallback 0.14
        pool = self._pool(["aaa", "bbb"], {0: 0.50, 1: 0.10})  # no resets arg
        pool.refresh_usage()
        self.assertEqual(pool.dynamic_cap[0], 0.14)
        self.assertEqual(pool.dynamic_cap[1], 0.14)
        self._cleanup(pool)

    def test_dynamic_cap_locks_when_delta_exceeds_per_key_cap(self):
        # key 0: remaining 0.90, days_left 2 -> cap 0.30. Raise usage by 0.35
        # (> 0.30) -> daily-capped. key 1: remaining 0.95, days_left 2 -> cap
        # 0.317; raise by only 0.10 -> NOT capped. Proves the cap is per-key
        # and dynamic, not the fixed 0.14.
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 2)
        pool = self._pool(["aaa", "bbb"], {0: 0.10, 1: 0.05},
                          resets={0: reset_iso, 1: reset_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        # now bump both usages past/at their caps
        pool._usage.mapping[0] = 0.45  # delta 0.35 > cap 0.30 -> cap key 0
        pool._usage.mapping[1] = 0.15  # delta 0.10 < cap 0.317 -> leave key 1
        wall[0] += 100.0
        pool.refresh_usage()
        snap = pool.snapshot()
        self.assertTrue(snap["keys"][0]["daily_capped"])
        self.assertFalse(snap["keys"][1]["daily_capped"])
        self._cleanup(pool)

    def test_reset_anchor_self_corrects_on_early_rolloff(self):
        # Seed reset 6 days out. Observe usage drop BEFORE the anchor -> anchor
        # pulled to now+7d (auto-advance). The saved file should reflect it.
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 6)
        pool = self._pool(["aaa"], {0: 0.50}, resets={0: reset_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        pool._usage.mapping[0] = 0.20  # drop -> rolloff detected
        pool.refresh_usage()
        new_iso = pool._anchor.anchor_iso(0)
        # new anchor should be ~7 days from now, not the original 6
        self.assertIsNotNone(new_iso)
        self.assertNotEqual(new_iso, reset_iso)
        self._cleanup(pool)

    def test_reset_anchor_nudges_forward_when_reset_missed(self):
        # Seed reset in the PAST (already passed) but usage has NOT dropped ->
        # anchor pushed +1 day each observe.
        wall = [1786387200.0]
        past_iso = _iso_days_ahead(wall[0], -1)  # 1 day ago
        pool = self._pool(["aaa"], {0: 0.50}, resets={0: past_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        # usage unchanged (0.50) -> anchor should move +1 day from the past anchor
        new_iso = pool._anchor.anchor_iso(0)
        self.assertIsNotNone(new_iso)
        self.assertNotEqual(new_iso, past_iso)
        self._cleanup(pool)

    def test_reset_anchor_advances_on_rolloff_at_anchor(self):
        # Reset is "now" (days_left 0) and usage drops -> anchor advances +7d.
        wall = [1786387200.0]
        now_iso = _iso_days_ahead(wall[0], 0)
        pool = self._pool(["aaa"], {0: 0.50}, resets={0: now_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        pool._usage.mapping[0] = 0.10  # drop right at the anchor
        pool.refresh_usage()
        new_iso = pool._anchor.anchor_iso(0)
        # should be ~7 days ahead now
        self.assertIsNotNone(new_iso)
        self._cleanup(pool)

    def test_snapshot_exposes_dynamic_fields(self):
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 6)
        pool = self._pool(["aaa"], {0: 0.20}, resets={0: reset_iso},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        snap = pool.snapshot()
        k = snap["keys"][0]
        self.assertEqual(k["days_left"], 6)
        self.assertAlmostEqual(k["remaining"], 0.80, places=2)
        self.assertAlmostEqual(k["daily_cap"], 0.80 / 6, places=2)
        self.assertEqual(k["reset_at"], reset_iso)
        self._cleanup(pool)

    def test_days_left_rounds_up_to_match_ollama(self):
        # 5 days 5 hours until reset -> Ollama shows "6 days"; gateway must too.
        # (Reproduces the real 2026-08-17 19:20 -> 2026-08-23 case: 5.19 days.)
        wall = [1786387200.0]
        reset_iso = _iso_days_ahead(wall[0], 5)  # exactly 5 days
        # nudge the reset 5 hours forward so true time left = 5.21 days
        import datetime as _dt
        adjusted = _dt.datetime.utcfromtimestamp(
            wall[0] + 5 * 86400 + 5 * 3600).strftime("%Y-%m-%dT%H:%M:%SZ")
        pool = self._pool(["aaa"], {0: 0.20}, resets={0: adjusted},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        snap = pool.snapshot()
        # ceil(5.21) = 6 -> matches Ollama's "6 days", not floor's "5"
        self.assertEqual(snap["keys"][0]["days_left"], 6)
        self.assertAlmostEqual(snap["keys"][0]["daily_cap"], 0.80 / 6, places=2)
        self._cleanup(pool)

    def test_daily_usage_samples_survive_restart(self):
        # The "today" counter (daily_usage_delta) must survive a gateway restart.
        # Build a pool with baseline persistence, accumulate usage, then
        # construct a fresh pool reading the same baseline_file (simulating a
        # restart) and confirm the baseline + delta are preserved.
        fd, path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as h:
            h.write("aaa\nbbb\n")
        fd2, samples_path = tempfile.mkstemp(suffix=".json"); os.close(fd2)
        fd3, resets_path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd3, "w") as h:
            json.dump({"0": _iso_days_ahead(1786387200.0, 6),
                       "1": _iso_days_ahead(1786387200.0, 6)}, h)
        fd4, baseline_path = tempfile.mkstemp(suffix=".json"); os.close(fd4)
        wall = [1786387200.0]
        cfg = gateway.Config.__new__(gateway.Config)
        cfg.keys_file = path; cfg.ollama_api_key = ""; cfg.key_cooldown_seconds = 3600
        cfg.usage_poll_seconds = 60; cfg.daily_usage_window_seconds = 24 * 3600
        cfg.max_daily_usage_fraction = 0.14; cfg.resets_file = resets_path
        cfg.samples_file = samples_path; cfg.baseline_file = baseline_path
        cfg.daily_reset_tz = ""; cfg.dynamic_cap_min = 0.02
        cfg.dynamic_cap_max = 0.5; cfg.reset_auto_advance = True
        usage = FakeUsageClient({0: 0.10, 1: 0.10})
        anchor = gateway.ResetAnchor(cfg, clock=lambda: wall[0])
        pool = gateway.KeyPool(cfg, usage_client=usage, reset_anchor=anchor,
                               clock=lambda: wall[0], wall_clock=lambda: wall[0])
        pool.refresh_usage()  # seeds baseline at 0.10/0.10
        usage.mapping[0] = 0.18  # +0.08 today
        usage.mapping[1] = 0.15  # +0.05 today
        wall[0] += 3600
        pool.refresh_usage()
        before = pool.snapshot()
        self.assertAlmostEqual(before["keys"][0]["daily_usage_delta"], 0.08, places=3)
        # Simulate a restart: brand-new KeyPool reading the same baseline_file.
        wall[0] += 60  # one minute later, same calendar day
        anchor2 = gateway.ResetAnchor(cfg, clock=lambda: wall[0])
        pool2 = gateway.KeyPool(cfg, usage_client=FakeUsageClient(usage.mapping),
                                reset_anchor=anchor2,
                                clock=lambda: wall[0], wall_clock=lambda: wall[0])
        pool2.refresh_usage()  # populate latest_usage; baseline already loaded
        after = pool2.snapshot()
        # Baseline reloaded -> daily_delta preserved across the "restart"
        self.assertAlmostEqual(after["keys"][0]["daily_usage_delta"], 0.08, places=3)
        self.assertAlmostEqual(after["keys"][1]["daily_usage_delta"], 0.05, places=3)
        os.unlink(path); os.unlink(samples_path); os.unlink(resets_path)
        if os.path.exists(baseline_path): os.unlink(baseline_path)

    def test_daily_delta_resets_at_local_midnight(self):
        # A new calendar day -> baseline re-seeds to current usage, delta -> 0.
        wall = [1786387200.0]
        pool = self._pool(["aaa"], {0: 0.20}, resets={0: _iso_days_ahead(wall[0], 6)},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()                 # baseline 0.20
        pool._usage.mapping[0] = 0.35         # +0.15 today
        wall[0] += 3 * 3600                  # 3h later, same day
        pool.refresh_usage()
        self.assertAlmostEqual(pool.snapshot()["keys"][0]["daily_usage_delta"], 0.15, places=3)
        # Advance past local midnight (next calendar day). First refresh of the
        # new day seeds the baseline at the current usage (0.35), delta = 0.
        wall[0] += 26 * 3600
        pool.refresh_usage()
        self.assertAlmostEqual(pool.snapshot()["keys"][0]["daily_usage_delta"], 0.0, places=3)
        # Now spend a bit on the new day -> delta reflects only new-day spend.
        pool._usage.mapping[0] = 0.36
        wall[0] += 60
        pool.refresh_usage()
        snap = pool.snapshot()
        self.assertAlmostEqual(snap["keys"][0]["daily_usage_delta"], 0.01, places=3)
        self._cleanup(pool)

    def test_hard_cap_blocks_key_when_delta_exceeds_cap(self):
        # delta >= cap -> key is daily_capped and acquire skips it.
        # No reset anchor -> cap falls back to MAX_DAILY_USAGE_FRACTION (0.02).
        wall = [1786387200.0]
        pool = self._pool(["aaa", "bbb"], {0: 0.10, 1: 0.10},
                          fallback=0.02, wall_clock=lambda: wall[0])
        pool.refresh_usage()  # baseline 0.10/0.10, cap = 0.02
        pool._usage.mapping[0] = 0.20  # +0.10 > 0.02 cap -> capped
        pool._usage.mapping[1] = 0.11  # +0.01 < 0.02 -> not capped
        wall[0] += 60
        pool.refresh_usage()
        snap = pool.snapshot()
        self.assertTrue(snap["keys"][0]["daily_capped"])
        self.assertFalse(snap["keys"][1]["daily_capped"])
        index, _ = pool.acquire()
        self.assertEqual(index, 1)  # routes to the uncapped key
        self._cleanup(pool)

    def test_rolloff_reseeds_baseline_and_delta_not_negative(self):
        # weekly usage drops (rolloff) -> baseline re-seeds, delta never negative.
        wall = [1786387200.0]
        pool = self._pool(["aaa"], {0: 0.40}, resets={0: _iso_days_ahead(wall[0], 6)},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()  # baseline 0.40
        pool._usage.mapping[0] = 0.50; wall[0] += 100; pool.refresh_usage()
        self.assertGreater(pool.snapshot()["keys"][0]["daily_usage_delta"], 0.0)
        # Rolloff: usage drops well below baseline
        pool._usage.mapping[0] = 0.10; wall[0] += 100; pool.refresh_usage()
        snap = pool.snapshot()
        self.assertAlmostEqual(snap["keys"][0]["daily_usage_delta"], 0.0, places=3)  # re-seeded
        self._cleanup(pool)

    def test_snapshot_exposes_hours_until_reset(self):
        # /usage should include hours_until_daily_reset and hours_until_weekly_reset.
        wall = [1786387200.0]
        pool = self._pool(["aaa"], {0: 0.20}, resets={0: _iso_days_ahead(wall[0], 6)},
                          wall_clock=lambda: wall[0])
        pool.refresh_usage()
        snap = pool.snapshot()
        k = snap["keys"][0]
        self.assertIsNotNone(k["hours_until_daily_reset"])
        self.assertIsNotNone(k["hours_until_weekly_reset"])
        # Weekly reset is ~6 days away -> ~144 hours (ceil of 6 days).
        self.assertGreater(k["hours_until_weekly_reset"], 120)
        self.assertLess(k["hours_until_weekly_reset"], 170)
        # Daily reset is within the next 24h.
        self.assertGreater(k["hours_until_daily_reset"], 0)
        self.assertLessEqual(k["hours_until_daily_reset"], 24)
        self._cleanup(pool)


def _iso_days_ahead(epoch_now, days):
    """Return an ISO-8601 UTC timestamp `days` from epoch_now."""
    import datetime as _dt
    target = _dt.datetime.utcfromtimestamp(epoch_now + days * 86400)
    return target.strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    unittest.main()
