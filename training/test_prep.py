#!/usr/bin/env python3
"""training/test_prep.py: which collected steps become training targets."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from training.prep import clean_run, failed, without_notes  # noqa: E402


def run(*steps: tuple[dict, str]) -> list[dict]:
    """(action, the message it was answering) per step."""
    return [{"step": i, "task": "t", "run": 0, "completion": json.dumps(a),
             "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": seen}]}
            for i, (a, seen) in enumerate(steps)]


READ = {"action": "read_file", "args": {"path": "a.txt"}}
EDIT = {"action": "edit_file", "args": {"path": "a.txt", "old_string": "x", "new_string": "y"}}
DONE = {"action": "finish", "message": "Changed x to y."}


def actions(steps: list[dict]) -> list[str]:
    return [json.loads(e["completion"])["action"] for e in clean_run(steps)[0]]


def test_a_clean_run_is_kept_whole() -> None:
    assert actions(run((READ, "change x"), (EDIT, "Tool output:\nx"), (DONE, "Tool output:\nEdited"))) == [
        "read_file", "edit_file", "finish"]


def test_an_answer_the_harness_sent_back_is_not_a_target() -> None:
    assert actions(run((DONE, "change x"), (READ, "You changed nothing."), (EDIT, "Tool output:\nx"),
                       ({**DONE, "message": "Now changed."}, "Tool output:\nEdited"))) == [
        "read_file", "edit_file", "finish"]


def test_a_failed_call_is_dropped_and_the_recovery_kept() -> None:
    bad = {"action": "read_file", "args": {"path": "b.txt"}}
    assert actions(run((bad, "change x"), (READ, "Tool output:\nError: no b.txt"),
                       (DONE, "Tool output:\nx"))) == ["read_file", "finish"]


def test_a_repeat_is_dropped() -> None:
    assert actions(run((READ, "q"), (READ, "Tool output:\nx"), (DONE, "Tool output:\nx"))) == ["read_file", "finish"]


def test_a_nested_message_is_written_in_the_documented_form() -> None:
    good, _why = clean_run(run(({"action": "finish", "args": {"message": "42"}}, "how many")))
    assert good[0]["completion"] == '{"action":"finish","message":"42"}'


def test_an_answer_that_only_describes_an_action_is_dropped() -> None:
    assert actions(run(({"action": "finish", "message": 'I will fix it. {"action":"edit_file"}'}, "fix it"))) == []


def test_a_note_is_kept_and_does_not_hide_a_repeat() -> None:
    good, why = clean_run(run(({"note": "a  look", **READ}, "q"), ({"note": "again", **READ}, "Tool output:\nx"),
                              ({"note": "x is y", **DONE}, "Tool output:\nx")))
    assert [json.loads(e["completion"])["note"] for e in good] == ["a look", "x is y"] and why["repeated"] == 1
    assert good[0]["completion"].startswith('{"note":"a look","action"')


def test_without_notes_is_the_lean_prompt_exactly() -> None:
    from hexcli import prompts
    fill = {"date": "d", "cwd": "c", "max_steps": 15}
    note = {"messages": [{"role": "system", "content": prompts._NOTE_TEMPLATE.format(**fill)},
                         {"role": "user", "content": 'say {"note":"mine"}'},
                         {"role": "assistant", "content": json.dumps({"note": "n", **READ})},
                         {"role": "user", "content": "Tool output:\nx"}], "completion": json.dumps({"note": "n", **DONE})}
    lean = without_notes(note)
    assert lean["messages"][0]["content"] == prompts._LEAN_TEMPLATE.format(**fill)
    assert lean["messages"][1] == note["messages"][1] and '"note"' not in lean["messages"][2]["content"]
    assert json.loads(lean["completion"]) == DONE


def test_steps_naming_the_machine_are_dropped() -> None:
    assert actions(run((DONE, r"C:\Temp\hexeval_ab12\a.txt"))) == []


def test_running_again_after_an_edit_is_kept_and_a_plain_repeat_is_not() -> None:
    run, edit = '{"action":"run_code","args":{"path":"a.py"}}', '{"action":"edit_file","args":{"path":"a.py","old_string":"a","new_string":"b"}}'
    read, done = '{"action":"read_file","args":{"path":"a.py"}}', '{"action":"finish","message":"ok"}'
    acts = [read, run, edit, run, run, read, done]
    steps = [{"step": i, "completion": a, "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "x"}]}
             for i, a in enumerate(acts)]
    assert [json.loads(e["completion"])["action"] for e in clean_run(steps)[0]] == \
        ["read_file", "run_code", "edit_file", "run_code", "finish"]


def test_wrapped_error_is_a_failed_call() -> None:
    assert failed("<tool_response>\nTool output:\nError: no such file\n</tool_response>")
    assert not failed("<tool_response>\nTool output:\nfine\n</tool_response>")


def test_replies_after_the_last_question_keep_their_opening() -> None:
    """Qwen3.5's template, checked against the official file on 3,000 examples (2026-12-25)."""
    from training.train_lora import NO_THINK, render
    call, plain = {"role": "assistant", "content": "{}"}, "Tool output:\nx"
    ask = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}, call]
    wrapped = render([*ask, {"role": "user", "content": f"<tool_response>\n{plain}\n</tool_response>"}], NO_THINK)
    assert wrapped.startswith(render(ask[:2], NO_THINK) + "{}"), "each step extends the prompt before it"
    assert render([*ask, {"role": "user", "content": plain}], NO_THINK).count(NO_THINK) == 1
    assert NO_THINK not in render(ask)


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"  FAIL  {t.__name__}: {exc}")
    print(f"{len(tests) - failures}/{len(tests)} passed")
    raise SystemExit(1 if failures else 0)
