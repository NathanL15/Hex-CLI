#!/usr/bin/env python3
"""training/test_collect.py: offline tests for the collection pipeline.

A scripted teacher stands in for Bedrock; the agent loop, the tools and the
graders are real. No network, no NPU.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hexcli.agent as sa  # noqa: E402
from evals import runner  # noqa: E402
from evals.runner import Trace  # noqa: E402
from training import collect, tasks, teacher  # noqa: E402

sa.ui.CONFIRM_TIMEOUT_S = 0.05

_CFG = collect.collection_config({
    **sa.DEFAULT_CONFIG,
    "backend": "openai",
    "openai_compatible": {"base_url": "http://127.0.0.1:9/v1", "api_key": "x"},
    "memory_enabled": False,
    "prompt_split": False,
    "prompt_stable_prefix": True,
})

_DICE = (
    "import random\n"
    "c = {t: 0 for t in range(2, 13)}\n"
    "for _ in range(1000):\n"
    "    c[random.randint(1, 6) + random.randint(1, 6)] += 1\n"
    "for t, n in c.items():\n"
    "    print(t, n)\n"
)


def _act(action: str, **args: Any) -> str:
    return json.dumps({"action": action, "args": args})


def _finish(message: str) -> str:
    return json.dumps({"action": "finish", "message": message})


class Scripted:
    """A teacher that replays fixed replies and records what it was sent."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict[str, str]]] = []

    def __call__(self, messages: list[dict[str, str]], max_tokens: int) -> str:
        self.seen.append(messages)
        return self.replies.pop(0) if self.replies else _finish("Done.")


def _case(task_id: str) -> runner.Case:
    return next(c for c in tasks.PILOT if c.id == task_id)


def test_a_passing_run_yields_one_example_per_step() -> None:
    t = Scripted([
        _act("write_file", path="dice.py", content=_DICE),
        _act("run_code", path="dice.py", args=[], timeout=10),
        _finish("Wrote dice.py and ran it; totals near 7 came up most."),
    ])
    got = collect.collect_case(_CFG, _case("c-dice"), t)
    assert got.ok, got.detail
    assert [e["step"] for e in got.examples] == [0, 1, 2], got.examples
    for ex, sent, reply in zip(got.examples, t.seen, [
            _act("write_file", path="dice.py", content=_DICE),
            _act("run_code", path="dice.py", args=[], timeout=10),
            _finish("Wrote dice.py and ran it; totals near 7 came up most.")]):
        assert [m["role"] for m in ex["messages"]] == [m["role"] for m in sent]
        assert ex["messages"][0] == sent[0], "the system prompt is kept as sent"
        assert json.loads(ex["completion"]) == json.loads(reply)
    assert got.examples[0]["messages"][0]["role"] == "system"
    assert "write_file" in got.examples[0]["messages"][0]["content"], "the shipped system prompt"
    assert "dice.py" in got.examples[1]["messages"][-1]["content"], "step 2 sees the write result"


def test_a_failing_run_yields_nothing() -> None:
    t = Scripted([_finish("dice.py is written and works.")])
    got = collect.collect_case(_CFG, _case("c-dice"), t)
    assert not got.ok
    assert got.examples == []


def test_only_the_accepted_attempt_of_a_retried_step_is_kept() -> None:
    t = Scripted([
        '{"action": "write_file", "args": {"path": "dice.py", "content": ',  # cut off
        _act("write_file", path="dice.py", content=_DICE),
        _act("run_code", path="dice.py", args=[], timeout=10),
        _finish("Wrote dice.py and ran it."),
    ])
    got = collect.collect_case(_CFG, _case("c-dice"), t)
    assert got.ok, got.detail
    completions = [e["completion"] for e in got.examples]
    assert not any(c.endswith('"content": ') for c in completions), "a refused reply became a target"
    assert got.examples[0]["attempt"] == 1
    assert len(got.examples[0]["messages"]) == len(t.seen[1]), "the retried request, not the first"


def test_only_the_action_hex_ran_becomes_the_target() -> None:
    """A batched reply runs its first object; a finish riding behind a run
    reports output nobody has seen yet, the made-up claim training must not copy."""
    batched = (_act("run_code", path="dice.py", args=[], timeout=10) + "\n"
               + _finish("It ran: total 7 came up 161 times."))
    assert json.loads(collect.acted_completion(batched)) == json.loads(
        _act("run_code", path="dice.py", args=[], timeout=10))
    assert "161" not in collect.acted_completion(batched)


def test_a_prose_finish_is_written_as_the_finish_it_was() -> None:
    out = json.loads(collect.acted_completion("Fixed the formula.\n"))
    assert out == {"action": "finish", "message": "Fixed the formula."}


def test_examples_are_cleaned_end_to_end() -> None:
    """Through the real loop: a teacher that batches and writes absolute
    paths yields targets with one action and no sandbox path."""
    replies = iter([
        lambda: _act("write_file", path=str(Path.cwd() / "dice.py"), content=_DICE),
        lambda: (_act("run_code", path=str(Path.cwd() / "dice.py"), args=[], timeout=10)
                 + "\n" + _finish("It ran: total 7 came up 161 times.")),
        lambda: _finish("Wrote dice.py and ran it."),
    ])

    def teacher(_messages: list[dict[str, str]], _max_tokens: int) -> str:
        return next(replies)()

    got = collect.collect_case(_CFG, _case("c-dice"), teacher)
    assert got.ok, got.detail
    run_target = json.loads(got.examples[1]["completion"])
    assert run_target["action"] == "run_code" and "161" not in got.examples[1]["completion"]
    assert run_target["args"]["path"] == collect.NEUTRAL_PROJECT + "\\dice.py"


def test_home_paths_outside_the_sandbox_are_neutralized() -> None:
    home = str(Path.home())
    tr = collect.CollectTrace()
    tr.sandbox = r"C:\Temp\hexeval_x"
    tr.requests[(0, 0)] = [{"role": "user", "content": f"see {home}\\Documents\\cv.pdf"}]
    tr.llm_calls.append(runner.LlmCall(0, 0, _act("read_file", path=home + "\\Documents\\cv.pdf"), 0.1))
    blob = json.dumps(tr.examples())
    assert home not in blob and home.replace("\\", "\\\\") not in blob, blob
    assert "C:\\\\Users\\\\user\\\\Documents" in blob


def test_sandbox_and_home_paths_never_reach_an_example() -> None:
    home = str(Path.home())
    t = Scripted([
        _act("write_file", path="dice.py", content=_DICE),
        _act("run_code", path="dice.py", args=[], timeout=10),
        _finish("Wrote dice.py and ran it."),
    ])
    got = collect.collect_case(_CFG, _case("c-dice"), t)
    assert got.ok, got.detail
    sandbox_seen = any("hexeval_" in m["content"] for msgs in t.seen for m in msgs)
    assert sandbox_seen, "fixture check: the teacher really was shown the sandbox path"
    blob = json.dumps(got.examples)
    assert "hexeval_" not in blob, "the temp sandbox leaked into an example"
    assert home not in blob and home.replace("\\", "\\\\") not in blob, "the owner's home path leaked"
    assert collect.neutralize(r"C:\a\b and C:\\a\\b and C:/a/b", [(r"C:\a", r"D:\x")]) == \
        r"D:\x\b and D:\\x\\b and D:/x/b"


def test_the_backend_is_restored_after_collection() -> None:
    before = (sa.call_llm, runner.Trace)
    collect.collect_case(_CFG, _case("k-gil"), Scripted([_finish("x")]))
    assert (sa.call_llm, runner.Trace) == before
    try:
        with collect.teacher_backend(Scripted([])):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert (sa.call_llm, runner.Trace) == before


def test_the_teacher_gets_the_npu_budget_not_the_servers() -> None:
    cfg = collect.collection_config({**_CFG, "context_window_tokens": 9999})
    assert cfg["context_window_tokens"] == collect.NPU_INPUT_BUDGET
    assert cfg["_context_window_synced"] and cfg["prewarm_after_turn"] is False


def test_no_pilot_task_passes_on_its_untouched_fixture() -> None:
    """A check that the starting state already satisfies trains nothing."""
    import tempfile
    for case in [c for cases in tasks.SETS.values() for c in cases]:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp).resolve()
            for name, content in case.setup.items():
                p = sandbox / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            trace = Trace()
            trace.final_message = "Done."
            ok, detail = case.verify(sandbox, trace)
            assert not ok, f"{case.id} passes with no work: {detail}"


def test_pilot_ids_are_unique_and_typed() -> None:
    every = [c for cases in tasks.SETS.values() for c in cases]
    ids = [c.id for c in every]
    assert len(ids) == len(set(ids))
    assert {c.tag for c in every} <= set("KRCEFMSU")
    from training.calib import REFERENCES
    assert set(REFERENCES) == {c.id for c in tasks.CALIB}, "every calibration question has a reference"


def test_pilot_tasks_do_not_restate_an_eval_case() -> None:
    evals = tasks.eval_queries()
    assert len(evals) >= 80, f"only {len(evals)} eval queries found; the suites moved"
    every = [c for cases in tasks.SETS.values() for c in cases]
    clash = {c.id: hit for c in every if (hit := tasks.too_close_to_eval(c.query, evals))}
    assert not clash, f"pilot tasks restate eval cases: {clash}"


def test_a_near_restatement_is_caught() -> None:
    evals = tasks.eval_queries()
    probe = evals[0].replace(".", "").upper() + " please"
    assert tasks.too_close_to_eval(probe, evals) == evals[0]
    assert tasks.too_close_to_eval("explain how a b-tree index splits pages", evals) is None


def test_converse_lifts_system_and_joins_same_role_turns() -> None:
    system, turns = teacher.to_converse([
        {"role": "system", "content": "S"},
        {"role": "user", "content": "a"},
        {"role": "user", "content": "b"},
        {"role": "assistant", "content": "c"},
    ])
    assert system == [{"text": "S"}]
    assert turns == [{"role": "user", "content": [{"text": "a\n\nb"}]},
                     {"role": "assistant", "content": [{"text": "c"}]}]
    _s, turns = teacher.to_converse([{"role": "assistant", "content": "x"}])
    assert turns[0]["role"] == "user", "Converse must open on a user turn"


def test_bedrock_teacher_waits_out_throttling_and_reads_text() -> None:
    class Throttled(Exception):
        pass
    Throttled.__name__ = "ThrottlingException"

    class Client:
        calls = 0

        def converse(self, **req: Any) -> dict[str, Any]:
            Client.calls += 1
            if Client.calls == 1:
                raise Throttled("slow down")
            assert req["system"] == [{"text": "S"}] and req["modelId"] == "m"
            assert req["inferenceConfig"]["maxTokens"] == 4096, "capped"
            return {"output": {"message": {"content": [{"reasoningContent": {}}, {"text": "hi"}]}}}

    teacher.time.sleep = lambda _s: None
    ask = teacher.bedrock_teacher("m", client=Client())
    assert ask([{"role": "system", "content": "S"}, {"role": "user", "content": "q"}], 9000) == "hi"
    assert Client.calls == 2


def test_bedrock_teacher_raises_other_errors() -> None:
    class Client:
        def converse(self, **_req: Any) -> dict[str, Any]:
            raise ValueError("AccessDenied")
    try:
        teacher.bedrock_teacher("m", client=Client())([{"role": "user", "content": "q"}], 10)
    except ValueError:
        return
    raise AssertionError("an access error must not be retried as throttling")


def test_judge_reads_its_verdict_and_fails_closed() -> None:
    from training import judge
    sent: list[list[dict[str, str]]] = []

    def ask(reply: str):
        def _ask(messages: list[dict[str, str]], _n: int) -> str:
            sent.append(messages)
            return reply
        return _ask
    ok, why = judge.judge("q?", "ref", "ans", ask('thinking... {"verdict": "pass", "reason": "names the cause"}'))
    assert ok and why == "names the cause"
    assert "REFERENCE:\nref" in sent[-1][1]["content"] and "ANSWER:\nans" in sent[-1][1]["content"]
    assert sent[-1][0]["content"] == judge.RUBRIC
    assert judge.judge("q", "r", "a", ask('{"verdict": "fail", "reason": "wrong"}'))[0] is False
    for unreadable in ("PASS", '{"verdict": "maybe"}', ""):
        ok, why = judge.judge("q", "r", "a", ask(unreadable))
        assert ok is False and "unreadable" in why, unreadable


def test_strict_judging_needs_every_vote_to_pass() -> None:
    from training import judge
    replies = iter(['{"verdict": "pass", "reason": "a"}', '{"verdict": "fail", "reason": "b"}'])
    ok, why = judge.judge_strict("q", "r", "a", lambda _m, _n: next(replies))
    assert ok is False and why == "b", "one failing vote must fail the answer"
    calls = []

    def always_pass(_m: list[dict[str, str]], _n: int) -> str:
        calls.append(1)
        return '{"verdict": "pass", "reason": "fine"}'
    assert judge.judge_strict("q", "r", "a", always_pass, votes=3) == (True, "fine")
    assert len(calls) == 3


def test_judge_results_grades_every_trace_with_its_own_question() -> None:
    import tempfile

    from training import judge
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "r.json"
        p.write_text(json.dumps({"cases": {
            "a": {"traces": [{"final_message": "A1"}, {"final_message": "A2"}]},
            "zzz": {"traces": [{"final_message": "ignored"}]}}}), encoding="utf-8")
        seen: list[str] = []

        def ask(messages: list[dict[str, str]], _n: int) -> str:
            seen.append(messages[1]["content"])
            return '{"verdict": "pass", "reason": "ok"}'
        rows = judge.judge_results(p, {"a": ("QA", "RA")}, ask)
    assert [(r["id"], r["run"], r["answer"]) for r in rows] == [("a", 0, "A1"), ("a", 1, "A2")]
    assert all(s.startswith("QUESTION:\nQA") and "REFERENCE:\nRA" in s for s in seen)


def _run(fn: Any) -> bool:
    try:
        fn()
        print(f"  PASS  {fn.__name__}")
        return True
    except AssertionError as exc:
        print(f"  FAIL  {fn.__name__}: {exc}")
        return False
    except Exception as exc:  # noqa: BLE001
        print(f"  ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
        return False


TESTS = [
    test_a_passing_run_yields_one_example_per_step,
    test_a_failing_run_yields_nothing,
    test_only_the_accepted_attempt_of_a_retried_step_is_kept,
    test_only_the_action_hex_ran_becomes_the_target,
    test_a_prose_finish_is_written_as_the_finish_it_was,
    test_sandbox_and_home_paths_never_reach_an_example,
    test_examples_are_cleaned_end_to_end,
    test_home_paths_outside_the_sandbox_are_neutralized,
    test_the_backend_is_restored_after_collection,
    test_the_teacher_gets_the_npu_budget_not_the_servers,
    test_no_pilot_task_passes_on_its_untouched_fixture,
    test_pilot_ids_are_unique_and_typed,
    test_pilot_tasks_do_not_restate_an_eval_case,
    test_a_near_restatement_is_caught,
    test_converse_lifts_system_and_joins_same_role_turns,
    test_bedrock_teacher_waits_out_throttling_and_reads_text,
    test_bedrock_teacher_raises_other_errors,
    test_judge_reads_its_verdict_and_fails_closed,
    test_strict_judging_needs_every_vote_to_pass,
    test_judge_results_grades_every_trace_with_its_own_question,
]


def main() -> int:
    print(f"\ntraining/test_collect.py: {len(TESTS)} tests\n")
    results = [_run(t) for t in TESTS]
    passed = sum(results)
    print(f"\n{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
