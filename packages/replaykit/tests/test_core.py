"""核心数据结构：事件归一化、脱敏、cassette 完整性、fork。"""
from __future__ import annotations

import json
import unittest

from support import SRC, make_cassette  # noqa: F401  (导入即注入 sys.path)

from replaykit.cassette import (
    Cassette,
    CassetteError,
    build_cassette,
    load_cassette,
    redact_payload,
    save_cassette,
)
from replaykit.fork import describe_fork, fork_cassette, fork_file
from replaykit.schema import (
    E_LLM,
    canonical,
    normalize_message,
    normalize_text,
    normalize_tools,
    parse_jsonl,
    request_fingerprint,
    semanticize,
    state_hash,
    strip_volatile,
    truncate,
)


class SchemaTest(unittest.TestCase):
    def test_canonical_is_key_sorted(self) -> None:
        self.assertEqual(canonical({"b": 1, "a": 2}), '{"a":2,"b":1}')

    def test_normalize_text_drops_ansi_and_reflow(self) -> None:
        raw = "\x1b[31merror\x1b[0m:   two   spaces\n\n\n\nend  "
        self.assertEqual(normalize_text(raw), "error: two spaces\n\nend")

    def test_strip_volatile_removes_noise_only(self) -> None:
        event = {"model": "m", "tokens": 12, "latency_ms": 3, "nested": {"trace_id": "x", "k": 1}}
        self.assertEqual(strip_volatile(event), {"model": "m", "nested": {"k": 1}})

    def test_truncate_marks_cut(self) -> None:
        out = truncate("x" * 20, limit=5)
        self.assertTrue(out.startswith("xxxxx"))
        self.assertIn("truncated 15 chars", out)

    def test_normalize_message_parses_tool_arguments(self) -> None:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "function": {"name": "write_file",
                                          "arguments": '{"path": "a.py"}'}}
            ],
        }
        out = normalize_message(message)
        self.assertEqual(out["text"], "")
        self.assertEqual(out["tool_calls"][0]["name"], "write_file")
        self.assertEqual(out["tool_calls"][0]["arguments"], {"path": "a.py"})

    def test_normalize_tools_sorted_with_required(self) -> None:
        tools = [
            {"type": "function", "function": {"name": "b", "parameters": {"properties": {}}}},
            {"type": "function", "function": {
                "name": "a",
                "parameters": {"properties": {"x": {"type": "string"}}, "required": ["x"]}}},
        ]
        out = normalize_tools(tools)
        self.assertEqual([t["name"] for t in out], ["a", "b"])
        self.assertEqual(out[0]["params"], ["x", "x!"])

    def test_fingerprint_stable_and_sensitive(self) -> None:
        body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        first = request_fingerprint("openai", body)
        self.assertEqual(first, request_fingerprint("openai", dict(body)))
        changed = {"model": "m", "messages": [{"role": "user", "content": "hi!"}]}
        self.assertNotEqual(first, request_fingerprint("openai", changed))

    def test_fingerprint_relax_model(self) -> None:
        a = {"model": "m1", "messages": [{"role": "user", "content": "hi"}]}
        b = {"model": "m2", "messages": [{"role": "user", "content": "hi"}]}
        self.assertNotEqual(request_fingerprint("openai", a), request_fingerprint("openai", b))
        self.assertEqual(
            request_fingerprint("openai", a, ["model"]),
            request_fingerprint("openai", b, ["model"]),
        )

    def test_semanticize_llm_extracts_decision(self) -> None:
        event = {
            "event": E_LLM,
            "provider": "openai",
            "request": {"model": "m", "messages": [{"role": "user", "content": "go"}]},
            "response": {"status": 200, "body": {
                "choices": [{"message": {"role": "assistant", "content": "ok",
                                         "tool_calls": [{"function": {
                                             "name": "read_file",
                                             "arguments": '{"path": "a"}'}}]},
                             "finish_reason": "tool_calls"}]}},
        }
        sem = semanticize(event)
        self.assertEqual(sem["name"], "openai:m")
        self.assertEqual(sem["response"]["tool_calls"][0]["name"], "read_file")
        self.assertEqual(sem["response"]["tool_calls"][0]["arguments"], {"path": "a"})
        self.assertEqual(sem["response"]["finish"], "tool_calls")

    def test_state_hash_changes_after_event(self) -> None:
        stream = [{"kind": "llm.call", "name": "a"}, {"kind": "tool.call", "name": "b"}]
        self.assertNotEqual(state_hash(stream, 1), state_hash(stream, 2))
        self.assertEqual(state_hash(stream, 1), state_hash(stream, 1))

    def test_parse_jsonl_ignores_garbage(self) -> None:
        text = '{"a": 1}\nnot json\n\n{"b": 2}\n'
        self.assertEqual([e.get("a", e.get("b")) for e in parse_jsonl(text)], [1, 2])


class RedactionTest(unittest.TestCase):
    def test_key_and_value_rules(self) -> None:
        payload = {
            "api_key": "sk-abcdefghijklmnopqrstuvwxyz",
            "headers": {"Authorization": "Bearer abcdefghijklmnop"},
            "note": "联系 me@example.com 或 13800138000",
            "nested": [{"password": "hunter2"}],
        }
        hits: dict[str, int] = {}
        out = redact_payload(payload, hits)
        self.assertEqual(out["api_key"], "<rk:key:" + out["api_key"].split(":")[2])
        self.assertIn("<rk:email:", out["note"])
        self.assertIn("<rk:phone-cn:", out["note"])
        self.assertEqual(out["nested"][0]["password"][:8], "<rk:key:")
        self.assertGreater(sum(hits.values()), 3)

    def test_structure_preserved(self) -> None:
        payload = {"a": [1, 2, {"b": "ghp_" + "a" * 20}], "c": None}
        out = redact_payload(payload)
        self.assertEqual(len(out["a"]), 3)
        self.assertIsNone(out["c"])
        json.dumps(out)  # 必须仍是合法 JSON（OrcaReplay #139 的教训）

    def test_same_secret_same_placeholder(self) -> None:
        once = redact_payload({"k": "sk-" + "z" * 24})["k"]
        twice = redact_payload({"k": "sk-" + "z" * 24})["k"]
        self.assertEqual(once, twice)
        other = redact_payload({"k": "sk-" + "y" * 24})["k"]
        self.assertNotEqual(once, other)


class CassetteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cassette = make_cassette()

    def test_build_and_validate(self) -> None:
        self.assertEqual(len(self.cassette.interactions), 1)
        self.assertEqual(self.cassette.validate(), [])
        self.assertTrue(self.cassette.data["digest"].startswith("sha256:"))

    def test_roundtrip(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            save_cassette(self.cassette, path)
            again = load_cassette(path)
            self.assertEqual(again.data["digest"], self.cassette.data["digest"])
            self.assertEqual(again.interactions[0].seq, 1)

    def test_tamper_is_detected(self) -> None:
        data = json.loads(json.dumps(self.cassette.to_dict()))
        data["interactions"][0]["response"]["body"]["choices"][0]["message"]["content"] = "hacked"
        broken = Cassette.from_dict(data)
        problems = broken.validate()
        self.assertTrue(any("完整性" in p for p in problems), problems)

    def test_dropping_interaction_breaks_digest(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            data = self.cassette.to_dict()
            data["interactions"].append(dict(data["interactions"][0], seq=2))
            path.write_text(json.dumps(data), encoding="utf-8")
            # digest 只覆盖原有一条，新增一条必然对不上
            with self.assertRaises(CassetteError):
                load_cassette(path)

    def test_bad_schema_rejected(self) -> None:
        with self.assertRaises(CassetteError):
            Cassette.from_dict({"schema": "nope", "interactions": []})

    def test_seq_order_enforced(self) -> None:
        data = self.cassette.to_dict()
        data["interactions"] = [dict(data["interactions"][0], seq=5),
                                dict(data["interactions"][0], seq=2)]
        with self.assertRaises(CassetteError):
            Cassette.from_dict(data)

    def test_empty_trace_rejected(self) -> None:
        with self.assertRaises(CassetteError):
            build_cassette([{"event": "session.start"}])

    def test_relaxed_index_matches_other_model(self) -> None:
        relaxed = fork_cassette(self.cassette, model="other-model")
        index = relaxed.index()
        from replaykit.schema import request_fingerprint

        body = {"model": "another-model",
                "messages": [{"role": "user", "content": "hi"}]}
        self.assertIn(("openai", request_fingerprint("openai", body, ["model"])), index)


class ForkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cassette = make_cassette()

    def test_model_swap_reseals_and_relaxes(self) -> None:
        forked = fork_cassette(self.cassette, model="gpt-5")
        self.assertEqual(forked.validate(), [])
        self.assertIn("model", forked.relax)
        self.assertEqual(forked.interactions[0].request["model"], "gpt-5")
        self.assertIn("model=gpt-5", describe_fork(forked))

    def test_drop_step_renumbers(self) -> None:
        # 只有一条 interaction，全删掉必须报错而不是产出空 cassette
        with self.assertRaises(ValueError):
            fork_cassette(self.cassette, drop_steps=[1])
        two = make_cassette()
        two.interactions.append(
            type(two.interactions[0]).from_dict(
                dict(two.interactions[0].to_dict(), seq=2)
            )
        )
        two.interactions[1].integrity = two.interactions[1].recompute_integrity()
        two.sealed()
        forked = fork_cassette(two, drop_steps=[1])
        self.assertEqual(len(forked.interactions), 1)
        self.assertEqual(forked.interactions[0].seq, 1)

    def test_patch_step_changes_response_and_drops_chunks(self) -> None:
        forked = fork_cassette(
            self.cassette,
            patches={1: {"choices": [{"message": {"role": "assistant", "content": "patched"},
                                      "finish_reason": "stop"}]}},
        )
        body = forked.interactions[0].response["body"]
        self.assertEqual(body["choices"][0]["message"]["content"], "patched")
        self.assertEqual(forked.interactions[0].response["chunks"], [])
        self.assertEqual(forked.validate(), [])

    def test_fork_file_roundtrip(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "a.json"
            dst = Path(tmp) / "b.json"
            save_cassette(self.cassette, src)
            fork_file(src, dst, model="m2", note="实验")
            loaded = load_cassette(dst)
            self.assertEqual(loaded.interactions[0].request["model"], "m2")
            self.assertIn("实验", describe_fork(loaded))


class CompactTest(unittest.TestCase):
    """长任务的 messages 是 O(n²) 增长，cassette 必须折叠后才敢进 git。"""

    @staticmethod
    def _long_events(steps: int = 12) -> list[dict]:
        from replaykit.schema import E_LLM

        msgs = [{"role": "system", "content": "S" * 400}]
        events = [{"event": "session.start", "goal": "long"}]
        for _ in range(steps):
            msgs = msgs + [
                {"role": "assistant", "content": "A" * 300},
                {"role": "tool", "content": "T" * 300},
            ]
            body = {"model": "m", "messages": list(msgs), "stream": False}
            events.append({
                "event": E_LLM, "provider": "openai",
                "request": {"raw": body, "model": "m", "messages": msgs},
                "response": {"status": 200, "body": {"choices": [
                    {"message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}]}},
            })
        return events

    def test_compaction_shrinks_and_stays_valid(self) -> None:
        events = self._long_events()
        plain = build_cassette(events, compact=False)
        packed = build_cassette(events, compact=True)
        plain_bytes = len(json.dumps(plain.to_dict(), ensure_ascii=False))
        packed_bytes = len(json.dumps(packed.to_dict(), ensure_ascii=False))
        self.assertLess(packed_bytes, plain_bytes * 0.5, "折叠应该至少省一半")
        self.assertEqual(packed.validate(), [])
        self.assertGreater(packed.metrics()["compacted"], 0)
        # 折叠后仍然能还原成完整消息列表
        last = packed.interactions[-1]
        self.assertEqual(
            packed.expanded_messages(last),
            plain.expanded_messages(plain.interactions[-1]),
        )

    def test_compacted_raw_body_is_reconstructable(self) -> None:
        packed = build_cassette(self._long_events(), compact=True)
        last = packed.interactions[-1]
        self.assertIsInstance(last.request["raw"]["messages"], dict)
        restored = packed.raw_body(last)
        self.assertIsInstance(restored["messages"], list)
        # 指纹必须能被同一个请求体复现
        from replaykit.schema import request_fingerprint

        self.assertEqual(last.fingerprint, request_fingerprint("openai", restored))

    def test_fork_works_on_compacted_cassette(self) -> None:
        packed = build_cassette(self._long_events(), compact=True)
        forked = fork_cassette(packed, model="other")
        self.assertEqual(forked.validate(), [])
        self.assertEqual(len(forked.expanded_messages(forked.interactions[0])),
                         len(packed.expanded_messages(packed.interactions[0])))
        self.assertEqual(forked.interactions[0].request["model"], "other")


if __name__ == "__main__":
    unittest.main()
