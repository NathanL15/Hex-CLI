"""training/tasks.py: task sets for collection.

A task is an evals.runner.Case. `tag` holds the type code from
docs/local/TASKBANK_ANALYSIS.md:
- K concept, R pasted-code review, C create and run, E edit,
- F files, M machine state, S shell, U correction.

The pilot set is small and drawn from the owner's request mix. It picks the
teacher (pass rate per model) and proves the pipeline before the bank grows.
None of these may restate an evals/ case. Training on the test set is the
one mistake the gate cannot catch afterwards.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evals import checks as ck  # noqa: E402
from evals.runner import Case, Trace  # noqa: E402

_ANSWER_CAP = 3_000  # an answer, not a pasted tool dump


def _answer(*fns):
    return ck.all_of(ck.message_shorter_than(_ANSWER_CAP), *fns)


def _battery_percent() -> int | None:
    import ctypes

    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    status = SYSTEM_POWER_STATUS()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return None
    pct = status.BatteryLifePercent
    return None if pct == 255 else int(pct)


def _battery_percent_close(tolerance: int = 2):
    """The answer quotes the battery level the OS reports, after running something."""
    def _verify(_s: Path, trace: Trace) -> tuple[bool, str]:
        pct = _battery_percent()
        if pct is None:
            return False, "this machine reports no battery"
        if not any(t.tool == "run_command" for t in trace.tool_calls):
            return False, "answered without running anything"
        nums = [int(n) for n in re.findall(r"\b\d{1,3}\b", trace.final_message)]
        if any(abs(n - pct) <= tolerance for n in nums):
            return True, f"battery {pct}% quoted"
        return False, f"battery is {pct}%, answer had {nums[:6]}"
    return _verify


_TWO_SUM = """\
def two_sum(nums, target):
    for i in range(len(nums)):
        for j in range(i, len(nums)):
            if nums[i] + nums[j] == target:
                return [i, j]
    return []

print(two_sum([3, 2, 4], 6))   # expected [1, 2], prints [0, 0]
"""

_CONVERT = """\
def c_to_f(c):
    return c * 9 / 5 - 32


for c in (0, 37, 100):
    print(f"{c} C = {c_to_f(c):.1f} F")
"""

_CALC_HTML = """\
<!doctype html>
<html><body>
<input id="screen" readonly>
<div>
  <button onclick="press('1')">1</button><button onclick="press('2')">2</button>
  <button onclick="press('+')">+</button><button onclick="calc()">=</button>
</div>
<script>
  function press(k) { document.getElementById('display').value += k; }
  function calc() {
    const d = document.getElementById('display');
    d.value = eval(d.value);
  }
</script>
</body></html>
"""

_HILO = """\
import random

n = random.randint(1, 100)
while True:
    g = int(input("Guess 1-100: "))
    if g < n:
        print("Higher")
    elif g > n:
        print("Lower")
    else:
        print("Got it")
        break
"""

PILOT: list[Case] = [
    # K: offline concept questions
    Case("k-gil", "train", "what is the GIL in python and when does it actually matter",
         _answer(ck.message_contains("global interpreter lock"),
                 ck.message_contains_any("thread", "cpu-bound", "cpu bound")),
         tag="K"),
    Case("k-where-having", "train", "whats the difference between WHERE and HAVING in sql",
         _answer(ck.message_contains("group"), ck.message_contains_any("aggregat", "count(", "sum(")),
         tag="K"),
    Case("k-process-thread", "train", "explain the difference between a process and a thread",
         _answer(ck.message_contains("memory"), ck.message_contains_any("share", "shared")),
         tag="K"),
    # R: review pasted code
    Case("r-two-sum", "train", "whats wrong with this:\n" + _TWO_SUM,
         _answer(ck.answer_matches([r"i\s*\+\s*1", r"same (element|index|number)"], [])),
         tag="R"),
    # C: create and run
    Case("c-dice", "train",
         "write a python script dice.py that rolls two dice 1000 times and prints how many times "
         "each total from 2 to 12 came up, then run it",
         ck.all_of(ck.python_file_runs("dice.py"), ck.ran_file("dice.py"), ck.no_unbacked_run_claim()),
         max_steps=8, tag="C"),
    Case("c-timer-page", "train",
         "make a single-file html page timer.html with a 25 minute countdown and start and reset buttons",
         ck.all_of(ck.html_wired("timer.html"), ck.file_contains("timer.html", "reset")),
         max_steps=8, tag="C"),
    # E: fix an existing file
    Case("e-convert", "train", "convert.py prints the wrong fahrenheit values, fix it and run it",
         ck.all_of(ck.file_contains("convert.py", "+ 32"), ck.python_file_runs("convert.py"),
                   ck.ran_file("convert.py")),
         setup={"convert.py": _CONVERT}, max_steps=8, tag="E"),
    # F: files
    Case("f-most-lines", "train", "out of the text files here, which one has the most lines",
         _answer(ck.message_contains("journal.txt")),
         setup={"journal.txt": "day\n" * 40, "groceries.txt": "item\n" * 12,
                "ideas.txt": ("a long line of thoughts " * 30 + "\n") * 5, "readme.md": "# hi\n"},
         tag="F"),
    Case("f-todo-count", "train", "how many lines in the notes folder start with TODO",
         _answer(ck.message_has_int(5)),
         setup={"notes/mon.txt": "TODO buy milk\ndone: gym\nTODO call bank\n",
                "notes/tue.txt": "TODO email prof\nTODO fix bike\n",
                "notes/wed.txt": "nothing much\nTODO book flight\nnot a TODO line\n"},
         max_steps=8, tag="F"),
    # M: this machine
    Case("m-battery", "train", "whats my battery percentage right now",
         _answer(_battery_percent_close()), tag="M"),
    # S: shell
    Case("s-env-var", "train",
         "how do i set an environment variable just for the current powershell session",
         _answer(ck.message_contains("$env:")), tag="S"),
    # U: corrections after a turn that went wrong (the 09-13/09-15 shapes)
    Case("u-misnamed", "train",
         "you named it wrong, it should be hilo.py not hielo.py. check the folder and fix it",
         ck.all_of(ck.file_exists("hilo.py"), ck.file_absent("hielo.py"), ck.python_file_valid("hilo.py")),
         setup={"hielo.py": _HILO},
         history=[{"role": "user", "content": "make a simple python higher-lower guessing game called hilo.py"},
                  {"role": "assistant", "content": "Created hilo.py, a number guessing game from 1 to 100."}],
         max_steps=8, tag="U"),
    Case("u-dead-buttons", "train",
         "the buttons on the calculator dont do anything, find out why and fix it",
         ck.all_of(ck.html_wired("calc.html"), ck.used_capability("mutate")),
         setup={"calc.html": _CALC_HTML},
         history=[{"role": "user", "content": "create a simple html calculator calc.html"},
                  {"role": "assistant", "content": "Created calc.html with number buttons, + and =."}],
         max_steps=8, tag="U"),
]

from training.calib import CALIB  # noqa: E402

SETS = {"pilot": PILOT, "calib": CALIB}


def eval_queries() -> list[str]:
    """Every user query in every evals/cases_*.py suite (cases and scenario turns)."""
    import importlib

    from evals.runner import Scenario
    found: list[str] = []
    for path in sorted((Path(__file__).resolve().parent.parent / "evals").glob("cases_*.py")):
        mod = importlib.import_module(f"evals.{path.stem}")
        for value in vars(mod).values():
            if not isinstance(value, list):
                continue
            for item in value:
                if isinstance(item, Case):
                    found.append(item.query)
                    found += [m["content"] for m in item.history if m.get("role") == "user"]
                elif isinstance(item, Scenario):
                    found += [t.query for t in item.turns]
    return list(dict.fromkeys(q.strip() for q in found if q.strip()))


def too_close_to_eval(query: str, evals: list[str], threshold: float = 0.75) -> str | None:
    """The eval query this one nearly restates, if any."""
    from difflib import SequenceMatcher
    q = query.strip().lower()
    for e in evals:
        if SequenceMatcher(None, q, e.lower()).ratio() >= threshold:
            return e
    return None


def task_set(name: str) -> list[Case]:
    if name not in SETS:
        raise SystemExit(f"unknown task set {name!r}; have {sorted(SETS)}")
    return SETS[name]
