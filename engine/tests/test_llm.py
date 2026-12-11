import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from mtc import llm


def reply(text, prompt_tokens=10, completion_tokens=5):
    return {"choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}}


class FakeTransport:
    """Scripted endpoint: `answers` is a list of str | Exception | callable(body), used in order
    (the last one repeats). `down` is a set of base URLs that always refuse connections."""

    def __init__(self, answers=("ok",), down=()):
        self.answers, self.down, self.calls = list(answers), set(down), []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, body, timeout))
        base = url.rsplit("/chat/completions", 1)[0]
        if base in self.down:
            raise ConnectionRefusedError(f"{base} is down")
        served = len([c for c in self.calls if c[0].rsplit("/chat/completions", 1)[0] not in self.down])
        a = self.answers[min(served - 1, len(self.answers) - 1)]
        if isinstance(a, Exception):
            raise a
        return reply(a(body) if callable(a) else a)


def make(answers=("ok",), urls=("http://a/v1",), down=(), cache_dir=None, **kw):
    t = FakeTransport(answers, down)
    return llm.Client(urls=list(urls), key="k", transport=t, cache_dir=cache_dir, sleep=lambda s: None, **kw), t


class ClientTest(unittest.TestCase):
    def test_request_shape(self):
        c, t = make(["hello"])
        self.assertEqual(c.ask("hi", model="big", system="be brief", temperature=0.3, max_tokens=7), "hello")
        url, headers, body, timeout = t.calls[0]
        self.assertEqual(url, "http://a/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer k")
        self.assertEqual(body, {"model": "big", "temperature": 0.3, "max_tokens": 7, "messages": [
            {"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]})

    def test_round_robin(self):
        c, t = make(urls=["http://a/v1", "http://b/v1", "http://c/v1/"])
        for _ in range(6):
            c.ask("x")
        hosts = [u.split("/")[2] for u, *_ in t.calls]
        self.assertEqual(hosts, ["a", "b", "c", "a", "b", "c"])

    def test_failover_to_live_endpoint(self):
        c, t = make(urls=["http://a/v1", "http://b/v1"], down={"http://a/v1"})
        self.assertEqual([c.ask("x") for _ in range(4)], ["ok"] * 4)
        s = c.stats()
        self.assertEqual(s["by_endpoint"]["http://b/v1"]["ok"], 4)
        self.assertEqual(s["by_endpoint"]["http://a/v1"]["errors"], 2)   # tried first on 2 of 4 calls
        self.assertEqual(s["failovers"], 2)

    def test_retries_then_succeeds(self):
        c, t = make([TimeoutError("slow"), TimeoutError("slow"), "fine"], retries=2)
        self.assertEqual(c.ask("x"), "fine")
        self.assertEqual(len(t.calls), 3)
        self.assertEqual(c.stats()["retries"], 2)

    def test_gives_up_with_llm_error(self):
        c, t = make([TimeoutError("slow")], urls=["http://a/v1", "http://b/v1"], retries=1)
        with self.assertRaises(llm.LLMError):
            c.ask("x")
        self.assertEqual(len(t.calls), 4)                    # 2 endpoints x 2 passes
        self.assertEqual(c.stats()["failed_calls"], 1)

    def test_client_error_is_not_retried(self):
        bad = urllib.error.HTTPError("http://a/v1", 401, "bad key", None, None)
        c, t = make([bad], urls=["http://a/v1", "http://b/v1"], retries=3)
        with self.assertRaises(llm.LLMError):
            c.ask("x")
        self.assertEqual(len(t.calls), 1)

    def test_malformed_reply_counts_as_failure(self):
        t = lambda url, headers, body, timeout: {"error": "model not loaded"}
        c = llm.Client(urls=["http://a/v1"], key="", transport=t, cache_dir=None, retries=0, sleep=lambda s: None)
        with self.assertRaises(llm.LLMError):
            c.ask("x")

    def test_timeout_is_passed_to_transport(self):
        c, t = make(timeout=12.5)
        c.ask("x")
        self.assertEqual(t.calls[0][3], 12.5)

    def test_cache_only_at_temperature_zero(self):
        with tempfile.TemporaryDirectory() as d:
            c, t = make(["first", "second", "third"], cache_dir=d)
            self.assertEqual(c.ask("p", temperature=0), "first")
            self.assertEqual(c.ask("p", temperature=0.0), "first")          # served from disk
            self.assertEqual(len(t.calls), 1)
            self.assertEqual(c.ask("p", temperature=0.7), "second")         # never cached
            self.assertEqual(c.ask("p", temperature=0.7), "third")
            self.assertEqual(c.stats()["cache_hits"], 1)
            # a new client (new process) sees the same answer
            c2, t2 = make(["different"], cache_dir=d)
            self.assertEqual(c2.ask("p", temperature=0), "first")
            self.assertEqual(t2.calls, [])

    def test_cache_key_covers_model_system_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            c, t = make([lambda b: f"{b['model']}|{b['messages'][0]['content']}|{b['messages'][-1]['content']}"],
                        cache_dir=d)
            a = c.ask("p", model="m1", system="s1", temperature=0)
            self.assertNotEqual(a, c.ask("p", model="m2", system="s1", temperature=0))
            self.assertNotEqual(a, c.ask("p", model="m1", system="s2", temperature=0))
            self.assertNotEqual(a, c.ask("q", model="m1", system="s1", temperature=0))
            self.assertEqual(a, c.ask("p", model="m1", system="s1", temperature=0))
            self.assertEqual(len(t.calls), 4)

    def test_failures_are_not_cached(self):
        with tempfile.TemporaryDirectory() as d:
            c, t = make([TimeoutError("x"), "good"], cache_dir=d, retries=0)
            with self.assertRaises(llm.LLMError):
                c.ask("p", temperature=0)
            self.assertEqual(c.ask("p", temperature=0), "good")

    def test_stats_tokens(self):
        c, _ = make()
        c.ask("a"); c.ask("b")
        s = c.stats()
        self.assertEqual((s["calls"], s["requests"], s["prompt_tokens"], s["completion_tokens"]), (2, 2, 20, 10))
        c.reset_stats()
        self.assertEqual(c.stats()["calls"], 0)


class JsonTest(unittest.TestCase):
    def test_extract_first_object(self):
        self.assertEqual(llm.extract_json('Sure! ```json\n{"a": 1, "b": {"c": "}"}}\n``` and {"z": 2}'),
                         {"a": 1, "b": {"c": "}"}})
        self.assertEqual(llm.extract_json('note {not json} then {"ok": true}'), {"ok": True})
        self.assertEqual(llm.extract_json('<think>maybe {"a": 0}</think>{"a": 1}'), {"a": 1})
        self.assertIsNone(llm.extract_json("no json here"))
        self.assertIsNone(llm.extract_json("[1, 2, 3]"))

    def test_ask_json_valid_first_time(self):
        c, t = make(['Here you go: {"sentiment": 0.5, "reason": "beat"}'])
        out = c.ask_json("score it", {"sentiment": float, "reason": str})
        self.assertEqual(out, {"sentiment": 0.5, "reason": "beat"})
        self.assertEqual(len(t.calls), 1)
        self.assertIn('"sentiment": <number>', t.calls[0][2]["messages"][-1]["content"])

    def test_ask_json_retries_once_with_nudge(self):
        c, t = make(["I think it is positive.", '{"sentiment": 1}'])
        self.assertEqual(c.ask_json("score it", {"sentiment": float}), {"sentiment": 1})
        self.assertEqual(len(t.calls), 2)
        second = t.calls[1][2]["messages"][-1]["content"]
        self.assertIn("ONLY one JSON object", second)
        self.assertNotIn("ONLY one JSON object", t.calls[0][2]["messages"][-1]["content"])
        self.assertEqual(c.stats()["json_retries"], 1)

    def test_ask_json_validates_keys_and_types(self):
        c, t = make(['{"sentiment": "high"}', '{"other": 1}'])
        with self.assertRaises(llm.LLMError):
            c.ask_json("score it", {"sentiment": float})
        self.assertEqual(len(t.calls), 2)                    # exactly one retry
        self.assertEqual(c.stats()["json_failures"], 1)

    def test_validate_json(self):
        self.assertIsNone(llm.validate_json({"a": 1, "b": [1]}, {"a": float, "b": list}))
        self.assertIsNone(llm.validate_json({"a": None}, {"a": None}))
        self.assertIsNone(llm.validate_json({"a": "x"}, {"a": (str, float)}))
        self.assertIn("missing", llm.validate_json({}, {"a": float}))
        self.assertIn("number", llm.validate_json({"a": True}, {"a": float}))
        self.assertIsNone(llm.validate_json({"anything": 1}, "free-form hint"))

    def test_string_hint_goes_in_prompt(self):
        c, t = make(['{"x": 1}'])
        c.ask_json("q", '{"x": 0 or 1}')
        self.assertIn('{"x": 0 or 1}', t.calls[0][2]["messages"][-1]["content"])


class ModuleApiTest(unittest.TestCase):
    """ask() keeps its old signature and reads the environment (mtc/signals/score.py uses it)."""

    def test_ask_uses_env_and_fails_over(self):
        t = FakeTransport(["pong"], down={"http://dead:1/v1"})
        env = {"MTC_LLM_URLS": "http://dead:1/v1, http://live:2/v1", "MTC_LLM_KEY": "sekrit",
               "MTC_LLM_CACHE": "off", "MTC_LLM_RETRIES": "0"}
        with mock.patch.dict(os.environ, env), mock.patch.object(llm, "http_transport", t):
            llm._default = None
            self.assertEqual(llm.ask("ping", model="default", system="s", temperature=0.0, max_tokens=5), "pong")
            self.assertEqual(llm.ask("ping"), "pong")
            self.assertEqual(llm.stats()["calls"], 2)
            self.assertEqual(t.calls[-1][1]["Authorization"], "Bearer sekrit")
            self.assertTrue(all(u.startswith(("http://dead:1/v1/", "http://live:2/v1/")) for u, *_ in t.calls))
        llm._default = None

    def test_single_url_env_still_works(self):
        t = FakeTransport(["one"])
        with mock.patch.dict(os.environ, {"MTC_LLM_URL": "http://solo:4000/v1/", "MTC_LLM_CACHE": "off"}), \
                mock.patch.object(llm, "http_transport", t):
            os.environ.pop("MTC_LLM_URLS", None)
            llm._default = None
            self.assertEqual(llm.ask("x"), "one")
            self.assertEqual(t.calls[0][0], "http://solo:4000/v1/chat/completions")
        llm._default = None


INFRA = Path(__file__).resolve().parents[2] / "infra" / "llm"


@unittest.skipUnless((INFRA / "gen_litellm.py").exists(), "infra/llm not present")
class InfraTest(unittest.TestCase):
    """infra/llm: inventory -> router config, and the health check (against a fake server)."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(INFRA))
        import gen_litellm, healthcheck, inventory
        cls.gen, cls.health, cls.inventory = gen_litellm, healthcheck, inventory

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(INFRA))

    def inv(self, machines, fallbacks=None):
        return {"router": {"host": "r1", "port": 4000, "fallbacks": fallbacks or {}},
                "models": {"default": {"mlx": "org/Big-4bit", "ollama": "big:32b", "memory_gb": 24},
                           "fast": {"mlx": "org/Small-4bit", "ollama": "small:7b", "memory_gb": 7}},
                "machines": machines}

    def test_shipped_inventory_generates(self):
        inv = self.inventory.load()
        text = self.gen.render(inv)
        self.assertIn("master_key: os.environ/LITELLM_MASTER_KEY", text)
        self.assertNotIn("sk-", text)
        for s in self.inventory.servers(inv):
            self.assertIn(s["api_base"], text)
        shipped = INFRA / "litellm.yaml"
        if shipped.exists():
            self.assertEqual(shipped.read_text(), text, "run infra/llm/gen_litellm.py after editing machines.toml")

    def test_same_alias_on_two_minis_is_load_balanced(self):
        inv = self.inv([{"host": "a", "memory_gb": 64, "backend": "mlx", "models": ["default", "fast"]},
                        {"host": "b", "memory_gb": 64, "backend": "ollama", "models": ["default"]}],
                       fallbacks={"default": ["fast", "missing"], "missing": ["default"]})
        s = self.inventory.servers(inv)
        self.assertEqual([(x["host"], x["alias"], x["port"], x["model"]) for x in s],
                         [("a", "default", 8080, "org/Big-4bit"), ("a", "fast", 8081, "org/Small-4bit"),
                          ("b", "default", 11434, "big:32b")])
        text = self.gen.render(inv)
        self.assertEqual(text.count("- model_name: default"), 2)
        self.assertIn("api_base: http://a:8080/v1", text)
        self.assertIn("api_base: http://b:11434/v1", text)
        self.assertIn('- {"default": ["fast"]}', text)          # unknown aliases are dropped
        self.assertNotIn("missing", text)

    def test_inventory_errors(self):
        with self.assertRaises(ValueError):                      # does not fit in memory
            self.inventory.servers(self.inv([{"host": "a", "memory_gb": 16, "models": ["default"]}]))
        with self.assertRaises(ValueError):
            self.inventory.servers(self.inv([{"host": "a", "memory_gb": 64, "models": ["nope"]}]))
        with self.assertRaises(ValueError):
            self.inventory.servers(self.inv([{"host": "a", "memory_gb": 64, "backend": "vllm", "models": ["fast"]}]))
        with self.assertRaises(ValueError):
            self.inventory.servers(self.inv([{"host": "a", "memory_gb": 64, "models": ["fast"]},
                                             {"host": "a", "memory_gb": 64, "models": ["fast"]}]))

    # ---- PCs: NVIDIA GPU nodes next to the Macs -------------------------------------------------
    def mixed(self, machines, fallbacks=None):
        inv = self.inv(machines, fallbacks)
        inv["models"]["default"].update(vllm={"id": "org/Big-AWQ", "quantization": "awq"}, llamacpp="big-q4.gguf")
        inv["models"]["fast"].update(vllm="org/Small-AWQ", llamacpp={"file": "small-q4.gguf", "vram_gb": 6})
        return inv

    def test_mixed_mac_and_pc_inventory(self):
        inv = self.mixed([
            {"host": "mac", "memory_gb": 64, "models": ["default", "fast"]},                       # mlx by default
            {"host": "pc-a", "os": "linux", "memory_gb": 64, "gpus": 1, "vram_gb": 16, "models": ["fast"]},   # vllm by default
            {"host": "pc-b", "os": "linux", "memory_gb": 128, "gpus": 2, "vram_gb": 48, "backend": "vllm",
             "models": ["default", "fast"]},
            {"host": "pc-c", "os": "windows", "memory_gb": 32, "gpus": 1, "vram_gb": 16, "models": ["fast"]},  # ollama
            {"host": "pc-d", "os": "wsl2", "memory_gb": 64, "gpus": [24, 16], "backend": "llamacpp",
             "models": ["default", "fast"]}])
        by = {(x["host"], x["alias"]): x for x in self.inventory.servers(inv)}
        self.assertEqual((by["mac", "default"]["backend"], by["mac", "fast"]["port"]), ("mlx", 8081))
        self.assertNotIn("gpu_ids", by["mac", "default"])                  # unified memory: no GPU placement
        a = by["pc-a", "fast"]
        self.assertEqual((a["backend"], a["model"], a["gpu_ids"], a["tensor_parallel"]), ("vllm", "org/Small-AWQ", [0], 1))
        self.assertEqual(a["gpu_memory_utilization"], 0.44)                 # 7 of 16 GB
        # 24 GB does not fit one 24 GB card after the 1 GB reserve: both GPUs of the SAME machine.
        b = by["pc-b", "default"]
        self.assertEqual((b["gpu_ids"], b["tensor_parallel"], b["gpu_memory_utilization"], b["quantization"]),
                         ([0, 1], 2, 0.5, "awq"))
        self.assertEqual((by["pc-b", "fast"]["tensor_parallel"], by["pc-b", "fast"]["port"]), (1, 8081))
        self.assertLessEqual(b["gpu_memory_utilization"] + by["pc-b", "fast"]["gpu_memory_utilization"], 0.98)
        self.assertEqual((by["pc-c", "fast"]["backend"], by["pc-c", "fast"]["port"], by["pc-c", "fast"]["os"]),
                         ("ollama", 11434, "windows"))
        d = by["pc-d", "default"]
        self.assertEqual((d["os"], d["model"], d["gpu_ids"]), ("linux", "big-q4.gguf", [0, 1]))   # 24 > 23: spills over
        self.assertEqual((by["pc-d", "fast"]["vram_gb"], by["pc-d", "fast"]["port"]), (6.0, 8081))
        text = self.gen.render(inv)
        self.assertEqual(text.count("- model_name: fast"), 5)
        self.assertEqual(text.count("- model_name: default"), 3)
        self.assertIn("vllm on pc-b, GPU 0,1 (tensor-parallel 2)", text)
        self.assertIn("api_base: http://pc-c:11434/v1", text)
        env = self.inventory.launch_env(b)
        self.assertEqual((env["LLM_MODEL"], env["LLM_GPUS"], env["LLM_TENSOR_PARALLEL"], env["LLM_GPU_MEMORY_UTILIZATION"],
                          env["LLM_QUANTIZATION"]), ("org/Big-AWQ", "0,1", "2", "0.50", "awq"))
        self.assertIn("LLM_GPUS=0,1", self.gen.render_env(inv, "pc-b"))
        self.assertIn('LLM_OLLAMA_MODELS="small:7b"', self.gen.render_env(inv, "pc-c"))
        with self.assertRaises(ValueError):
            self.gen.render_env(inv, "nobody")

    def test_placement_that_does_not_fit_is_refused(self):
        def bad(machine, word):
            with self.assertRaises(ValueError) as cm:
                self.gen.render(self.mixed([{"host": "mac", "memory_gb": 64, "models": ["fast"]}, machine]))
            self.assertIn(word, str(cm.exception))
        pc = {"host": "pc", "os": "linux", "memory_gb": 256, "backend": "vllm"}
        # VRAM decides on a GPU node, however much system memory it has.
        bad({**pc, "gpus": 1, "vram_gb": 16, "models": ["default"]}, "VRAM")
        bad({**pc, "gpus": 1, "vram_gb": 16, "backend": "llamacpp", "models": ["default"]}, "never split across machines")
        bad({**pc, "gpus": 1, "vram_gb": 16, "backend": "ollama", "models": ["default"]}, "VRAM")
        bad({**pc, "gpus": 3, "vram_gb": 48, "models": ["default", "default"]}, "VRAM")       # second copy has no room
        bad({**pc, "gpus": 2, "vram_gb": 48, "models": ["default", "default", "fast"]}, "VRAM")
        # ... and unified memory on a Mac, as before.
        bad({"host": "mac2", "memory_gb": 24, "models": ["default"]}, "24 GB minus 8 GB reserve")
        # Three 16 GB cards: vLLM splits evenly over 2, 4 or 8 GPUs, so 24 GB goes on two of them.
        ok = self.inventory.servers(self.mixed([{**pc, "gpus": 3, "vram_gb": 48, "models": ["default"]}]))
        self.assertEqual((ok[0]["tensor_parallel"], len(ok[0]["gpu_ids"])), (2, 2))
        # Wrong backend for the OS, or hardware that makes no sense.
        bad({"host": "w", "os": "windows", "gpus": 1, "vram_gb": 24, "backend": "vllm", "models": ["fast"]}, "WSL2")
        bad({"host": "l", "os": "linux", "gpus": 1, "vram_gb": 24, "backend": "mlx", "models": ["fast"]}, "does not run")
        bad({"host": "l", "os": "linux", "memory_gb": 64, "backend": "vllm", "models": ["fast"]}, "needs NVIDIA")
        bad({"host": "l", "os": "linux", "gpus": 2, "models": ["fast"]}, "needs vram_gb")
        bad({"host": "l", "os": "linux", "gpus": [24, 24], "vram_gb": 40, "models": ["fast"]}, "adds up")
        bad({"host": "m", "os": "macos", "memory_gb": 64, "gpus": 1, "vram_gb": 16, "models": ["fast"]}, "unified")
        bad({"host": "l", "os": "beos", "models": ["fast"]}, "os must be")
        # A CPU-only PC is checked against system memory, like a Mac.
        bad({"host": "l", "os": "linux", "memory_gb": 16, "backend": "llamacpp", "models": ["default"]}, "reserve")
        cpu = self.inventory.servers(self.mixed([{"host": "l", "os": "linux", "memory_gb": 64, "backend": "llamacpp",
                                                  "models": ["default"]}]))
        self.assertNotIn("gpu_ids", cpu[0])

    def test_healthcheck_labels_show_gpu_placement(self):
        inv = self.mixed([{"host": "pc", "os": "linux", "gpus": 2, "vram_gb": 48, "models": ["default"]}])
        s = self.inventory.servers(inv)[0]
        self.assertEqual(self.health.label_for(s), "default @ pc:8080 (vllm, GPU 0,1)")

    def test_healthcheck(self):
        ticks = iter([10.0, 14.0])
        seen = []

        def fetch(url, body, key, timeout):
            seen.append((url, body, key))
            if body is None:
                return {"data": [{"id": "m"}]}
            return {"choices": [{"message": {"content": "1 2 3"}}], "usage": {"completion_tokens": 80}}

        r = self.health.check("http://a:8080/v1", "m", key="k", fetch=fetch, clock=lambda: next(ticks))
        self.assertTrue(r["ok"] and r["models_ok"])
        self.assertEqual((r["latency_s"], r["completion_tokens"], r["tokens_per_sec"]), (4.0, 80, 20.0))
        self.assertEqual([u for u, *_ in seen], ["http://a:8080/v1/models", "http://a:8080/v1/chat/completions"])
        self.assertEqual(seen[1][1]["model"], "m")
        self.assertIn("20.0 tok/s", self.health.fmt("x", r))

        def down(url, body, key, timeout):
            raise ConnectionRefusedError("nope")
        r = self.health.check("http://a:8080/v1", "m", fetch=down)
        self.assertFalse(r["ok"])
        self.assertIn("DOWN", self.health.fmt("x", r))


if __name__ == "__main__":
    unittest.main()
