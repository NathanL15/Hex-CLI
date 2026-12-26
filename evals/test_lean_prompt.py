#!/usr/bin/env python3
"""evals/test_lean_prompt.py: the short prompt (prompt_shape) and the check that follows an edit (auto_verify).

Offline: no model server is needed.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hexcli import agent as sa  # noqa: E402
from hexcli import parsing  # noqa: E402

LEAN = {**sa.DEFAULT_CONFIG, "prompt_shape": "lean"}


def prompt(config: dict, query: str = "fix app.py") -> str:
    sa.set_active_config(config)
    try:
        return sa.build_autopilot_prompt("C:/x", 15, query)
    finally:
        sa.set_active_config(None)


def test_full_prompt_is_the_default() -> None:
    assert prompt(sa.DEFAULT_CONFIG) == prompt({**sa.DEFAULT_CONFIG, "prompt_shape": "full", "drop_rules": []})
    assert "RULES:" in prompt(sa.DEFAULT_CONFIG)


def test_lean_prompt_is_short_and_every_example_is_a_valid_call() -> None:
    text = prompt(LEAN)
    assert sa.estimate_tokens(text) < 450, sa.estimate_tokens(text)
    calls = [json.loads(x) for x in text.splitlines() if x.startswith("{")]
    assert calls[0]["action"] == "finish" and len(calls) == 8
    assert all(c["action"] in parsing.TOOL_NAMES for c in calls[1:])


def test_lean_stable_prompt_does_not_change_with_the_folder() -> None:
    config = {**LEAN, "prompt_stable_prefix": True}
    sa.set_active_config(config)
    try:
        assert sa.build_autopilot_prompt("C:/a", 15, "x") == sa.build_autopilot_prompt("C:/b", 15, "x")
    finally:
        sa.set_active_config(None)


def test_dropped_rules_leave_the_others() -> None:
    kept = re.findall(r"(?m)^   (\d+)\. ", prompt({**sa.DEFAULT_CONFIG, "drop_rules": [8, 13]}))
    assert kept == [str(n) for n in range(1, 15) if n not in (8, 13)], kept


def _run(replies: list[dict], files: dict[str, str] | None = None, query: str = "make a file", session=None,  # noqa: ANN001
         **config) -> tuple[str, list[str], dict[str, str]]:  # noqa: ANN003
    """One turn with scripted replies: the answer, the last message before each model call, the files after."""
    seen: list[str] = []
    script = iter(replies)

    def llm(_config, messages, _key, **_kw):  # noqa: ANN001, ANN003, ANN202
        seen.append(messages[-1]["content"])
        reply = next(script)
        if isinstance(reply, BaseException):
            raise reply
        return json.dumps(reply), 0
    here = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        tmp = str(Path(tmp).resolve())
        for name, text in (files or {}).items():
            (Path(tmp) / name).write_text(text, encoding="utf-8", newline="\n")
        os.chdir(tmp)
        try:
            with unittest.mock.patch.object(sa, "call_llm", llm):
                out = sa.run_autopilot({**sa.DEFAULT_CONFIG, "prompt_split": False, "live_streaming": False,
                                        "memory_enabled": False, "chat_log_enabled": False, **config},
                                       [], query, "powershell.exe", session=session)
        except sa.UserCancelled:
            out = "cancelled"
        finally:
            os.chdir(here)
        after = {p.name: p.read_text(encoding="utf-8") for p in Path(tmp).iterdir() if p.is_file()}
        return out.replace(tmp, "<cwd>"), [m.replace(tmp, "<cwd>") for m in seen], after


def _write(name: str, body: str) -> dict:
    return {"action": "write_file", "args": {"path": name, "content": body}}


def _edit(name: str, old: str, new: str) -> dict:
    return {"action": "edit_file", "args": {"path": name, "old_string": old, "new_string": new}}


def _done(message: str = "Done.") -> dict:
    return {"action": "finish", "message": message}


def test_edit_reports_its_own_check_and_needs_no_second_one() -> None:
    out, seen, _ = _run([_write("a.py", "x = 1\n"), _done()], auto_verify=True)
    assert seen[1].endswith("Syntax check: OK"), seen[1]
    assert out == "Done." and len(seen) == 2


def test_failed_check_is_shown_and_still_blocks_the_finish() -> None:
    _out, seen, _ = _run([_write("a.py", "def f(:\n"), _done(), _done("It does not parse.")], auto_verify=True)
    assert "Syntax check: FAIL" in seen[1], seen[1]
    assert len(seen) == 3, "a finish over a broken file goes back once"


def test_a_notes_edit_shows_the_line_and_needs_no_second_look() -> None:
    _out, seen, _ = _run([_edit("n.md", "eggs", "bread"), _done()], {"n.md": "milk\neggs\ntea\nrice\n"},
                         auto_verify=True)
    assert seen[1].endswith("The file now reads:\nmilk\nbread\ntea"), seen[1]
    assert "Syntax check" not in seen[1] and len(seen) == 2


def test_checks_are_off_by_default() -> None:
    _out, seen, _ = _run([_write("a.py", "x = 1\n"), _done(), _done()])
    assert "Syntax check" not in seen[1] and len(seen) == 3


def test_lean_messages_name_files_relative_to_the_folder() -> None:
    _out, seen, _ = _run([_edit("a.txt", "one", "two"), _done(), _done()], {"a.txt": "one\n"}, prompt_shape="lean")
    assert seen[1] == "Tool output:\nEdited a.txt", seen[1]
    root = r"C:\Users\me\proj"
    assert sa._relative_paths(rf"Error: File not found: {root}\x.py", root) == "Error: File not found: x.py"
    kept = rf"a.py:3: home = '{root}\data'"
    assert sa._relative_paths(kept, root) == kept, "text from inside a file is never rewritten"


def test_a_note_before_the_action_is_read_and_never_shown() -> None:
    from hexcli import prompts
    out, seen, _ = _run([{"note": "a.txt is named", "action": "read_file", "args": {"path": "a.txt"}},
                         {"note": 'x is 41, so "yes"', "action": "finish", "message": "Yes, 41."}],
                        {"a.txt": "x"}, prompt_shape="note")
    assert out == "Yes, 41." and "x" in seen[1], (out, seen)
    assert prompts._NOTE_TEMPLATE.count('{{"note":"...","action"') == prompts._LEAN_TEMPLATE.count('{{"action"')


def test_tool_result_wrapper_is_what_the_chat_template_looks_for() -> None:
    _out, seen, _ = _run([{"action": "list_directory", "args": {"path": "."}}, _done()], {"a.txt": "x"},
                         tool_result_tag=True)
    assert seen[1].startswith("<tool_response>\nTool output:\n") and seen[1].endswith("\n</tool_response>"), seen[1]


def test_named_file_is_read_before_the_first_reply() -> None:
    _out, seen, _ = _run([_done()], {"a.py": "x = 41\n"}, "what is x in a.py", prefetch_named=True)
    assert len(seen) == 1 and "x = 41" in seen[0], seen
    _out, seen, _ = _run([_done()], {"a.py": "x = 41\n"}, "what is x in b.py", prefetch_named=True)
    assert "x = 41" not in seen[0] and "Request: what is x in b.py" in seen[0]
    _out, seen, _ = _run([_done()], {"a.py": "x = 41\n"}, "what is x in a.py")
    assert "x = 41" not in seen[0], "off by default"


def test_explaining_code_is_not_a_claim_to_have_run_it() -> None:
    out, seen, _ = _run([_done("This works because sum() starts at zero.")], query="why does sum([]) give 0")
    assert len(seen) == 1 and out.startswith("This works"), seen


def test_undo_entry_for_every_turn() -> None:
    session = {"id": "undo-every-turn"}
    sa._SESSION_UNDO_STACK.pop("undo-every-turn", None)
    _run([_edit("a.txt", "one", "two"), _done(), _done()], {"a.txt": "one\n"}, session=session)
    _run([], query="hi", session=session)
    assert sa.pop_undo_snapshots(session) == {}, "the greeting changed nothing, so undoing it restores nothing"
    assert list(sa.pop_undo_snapshots(session).values()) == ["one\n"]


def test_cancelled_turn_keeps_its_undo_and_its_own_entry() -> None:
    session = {"id": "undo-cancelled"}
    sa._SESSION_UNDO_STACK.pop("undo-cancelled", None)
    out, _seen, after = _run([_edit("a.txt", "one", "two"), sa.UserCancelled()], {"a.txt": "one\n"}, session=session)
    assert out == "cancelled" and after["a.txt"] == "two\n"
    assert sa.last_turn_unsaved(session)
    assert list(sa.pop_undo_snapshots(session).values()) == ["one\n"]
    _run([sa.UserCancelled()], session=session)
    assert not sa.last_turn_unsaved(session), "a cancelled turn that changed nothing leaves nothing to undo"


def test_a_page_fits_the_limit_with_its_header() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "long.txt"
        path.write_text("\n".join(f"line {n} of a long file" for n in range(1, 900)), encoding="utf-8")
        for args in ((), (40, 400)):
            page = sa.tools.read_file_tool(str(path), 4000, *args)
            assert len(page) <= 4000, len(page)
            last = int(re.search(r"lines \d+-(\d+) of", page)[1])
            assert page.splitlines()[-1] == f"line {last} of a long file", page[-80:]


TESTS = [v for k, v in list(globals().items()) if k.startswith("test_")]


def main() -> int:
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL  {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
