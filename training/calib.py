"""training/calib.py: 20 concept and code-review questions for the judge.

Drawn from the owner's own request mix (docs/local/TASKBANK_ANALYSIS.md:
14 concept, 6 pasted-code review) and generalised. Each has a reference
answer: the judge grades against it, and the owner grades the same answers
blind, so the judge is used only if the two agree (FINETUNE_PLAN.md stage 2).
The tasks' own check only asks for a non-empty answer; the verdict is the judge's.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evals import checks as ck  # noqa: E402
from evals.runner import Case  # noqa: E402

_THREE_SUM = """\
def three_sum(nums):
    sorted_nums = nums.sort()
    res = []
    for i in range(len(sorted_nums)):
        l, r = i + 1, len(sorted_nums) - 1
        while l < r:
            s = sorted_nums[i] + sorted_nums[l] + sorted_nums[r]
            if s == 0:
                res.append([sorted_nums[i], sorted_nums[l], sorted_nums[r]])
                l += 1
            elif s < 0:
                l += 1
            else:
                r -= 1
    return res
"""

_PALINDROME = """\
def is_palindrome(s):
    l, r = 0, len(s) - 1
    while l < r:
        if not s[l].isalnum():
            l += 1
        elif not s[r].isalnum():
            r -= 1
        elif s[l].lower() != s[r].lower():
            return False
    return True
"""

_SQLITE_MONTH = """\
SELECT date_trunc('month', created_at) AS month, SUM(amount)
FROM orders
GROUP BY month;
-- sqlite error: no such function: date_trunc
"""

_WHERE_COUNT = """\
SELECT city, COUNT(*)
FROM orders
WHERE status = 'cancelled' AND COUNT(*) >= 2
GROUP BY city;
"""

_STOCK = """\
def max_profit(prices):
    best = 0
    for i in range(len(prices)):
        for j in range(i, len(prices)):
            best = max(best, prices[i] - prices[j])
    return best

print(max_profit([7, 1, 5, 3, 6, 4]))   # expected 5
"""

_BSEARCH = """\
def find(a, x):
    lo, hi = 0, len(a) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if a[mid] < x:
            lo = mid
        else:
            hi = mid
    return lo if a and a[lo] == x else -1
"""

# (id, type, question, reference answer)
QUESTIONS: list[tuple[str, str, str, str]] = [
    ("cal-pip-purge", "K", "what does pip cache purge do",
     "It deletes everything in pip's cache directory (downloaded wheels and HTTP cache) to free disk "
     "space. It does not uninstall any installed packages; later installs just download again."),
    ("cal-modern-standby", "K",
     "whats the difference between modern standby (S0) and regular sleep (S3) on a windows laptop",
     "S3 sleep powers down the CPU and most devices and keeps only RAM powered, so nothing runs. "
     "Modern standby (S0 low-power idle) keeps the system in a very low-power on state, so it can "
     "keep network connectivity, do background work and wake almost instantly, which can also use "
     "more battery. Many newer laptops support only S0."),
    ("cal-pg-round", "K",
     "in postgres why do i need ::numeric to use round with a number of decimal places",
     "round(value, n) with a decimal-places argument is only defined for numeric. A double precision "
     "or real value has no round(double, int), so it must be cast to numeric first. round(double) "
     "without places does exist."),
    ("cal-pg-datetrunc-text", "K", "does date_trunc work if my date column is stored as text in postgres",
     "No. date_trunc takes a timestamp, timestamptz, date (via cast) or interval, not text. A text "
     "column has to be cast first, e.g. date_trunc('month', col::timestamp) or col::date."),
    ("cal-bland", "K", "when should blands rule be used in the simplex method and what does it prevent",
     "Bland's rule prevents cycling, which can happen when a problem is degenerate (ties in the ratio "
     "test, basic variables at zero). It picks the lowest-indexed improving variable to enter and, "
     "among tied rows, the lowest-indexed variable to leave, which guarantees the method terminates. "
     "Use it when degeneracy or cycling is a risk; it can take more iterations than the usual rule."),
    ("cal-l1-l2", "K", "why is L1 loss more robust to outliers than L2 loss",
     "L2 (squared error) squares each residual, so one large residual dominates the total and pulls "
     "the fit toward the outlier. L1 (absolute error) grows linearly, so an outlier has much less "
     "influence; L1 estimates the median while L2 estimates the mean."),
    ("cal-jax", "K", "when is jax more useful than numpy or pytorch",
     "JAX gives a NumPy-like API plus composable transformations: grad (autodiff), jit (XLA "
     "compilation), vmap (automatic vectorisation) and multi-device parallelism, running on CPU, GPU "
     "and TPU. It suits research code that needs custom gradients, heavy vectorisation or TPUs and "
     "fits a pure-functional style. NumPy has no autodiff or accelerator support; PyTorch has the "
     "larger ecosystem and is easier for typical deep-learning work."),
    ("cal-pass-continue", "K", "pass vs continue in a loop in python",
     "pass does nothing; it is a placeholder and execution carries on with the next statement in the "
     "same iteration. continue skips the rest of the current iteration and jumps to the next one."),
    ("cal-eq-is", "K", "in python whats the difference between == and is",
     "== compares values (calls __eq__). is checks identity: whether both names refer to the same "
     "object. Use is for singletons such as None; two equal lists are == but not is."),
    ("cal-isdigit", "K", "how do i check if a character is a number or a letter in python",
     "Use str methods: c.isdigit() for a digit, c.isalpha() for a letter, and c.isalnum() for either "
     "one in a single call."),
    ("cal-npu", "K", "what is an npu and how is it different from a cpu and a gpu",
     "An NPU (neural processing unit) is a chip block specialised for the matrix and tensor maths of "
     "neural networks, usually at low precision (int8/int4), and it does that work at much lower "
     "power. A CPU is general-purpose with a few fast cores; a GPU has thousands of parallel cores "
     "for graphics and general compute and draws more power."),
    ("cal-lock-screen", "K",
     "if i lock windows and turn the screen off do my background programs keep running",
     "Yes. Locking the session and turning off the display do not stop programs; they keep running. "
     "Only sleep or hibernate suspends them, and Windows may still go to sleep after the idle timeout "
     "in the power settings unless something keeps it awake."),
    ("cal-second-cte", "K", "how do i write a second cte that uses the first one in sql",
     "Use one WITH clause and separate the CTEs with commas; a later CTE can select from an earlier "
     "one: WITH a AS (SELECT ...), b AS (SELECT ... FROM a) SELECT ... FROM b;"),
    ("cal-git-merge-diff", "K", "how do i see what a git merge commit actually changed",
     "Diff the merge against its first parent: git diff <merge>^1 <merge> (or git show -m "
     "--first-parent <merge>). Plain git show on a merge prints a combined diff, which is often empty "
     "for a clean merge."),
    # R: review pasted code; the answer must name the cause, not only the symptom
    ("cal-r-three-sum", "R", "whats wrong with this:\n" + _THREE_SUM,
     "nums.sort() sorts in place and returns None, so sorted_nums is None and len(sorted_nums) raises "
     "TypeError. Use sorted_nums = sorted(nums), or call nums.sort() and use nums."),
    ("cal-r-palindrome", "R", "why does this loop forever:\n" + _PALINDROME,
     "When both characters are alphanumeric and equal, neither pointer moves, so the loop never ends. "
     "After the comparison it needs l += 1 and r -= 1."),
    ("cal-r-sqlite-month", "R", "how do i fix this:\n" + _SQLITE_MONTH,
     "SQLite has no date_trunc function. Group by month with strftime('%Y-%m', created_at) or "
     "date(created_at, 'start of month')."),
    ("cal-r-where-count", "R", "whats the problem with this query:\n" + _WHERE_COUNT,
     "An aggregate like COUNT(*) cannot be used in WHERE, which filters rows before grouping. Keep "
     "status = 'cancelled' in WHERE and move the count condition to HAVING COUNT(*) >= 2 after "
     "GROUP BY."),
    ("cal-r-stock", "R", "is this right:\n" + _STOCK,
     "No. It computes prices[i] - prices[j] (sell before buy), so it returns 6 here, not 5. It should "
     "be prices[j] - prices[i] for j > i. The double loop is also O(n^2); one pass tracking the "
     "minimum price so far is O(n)."),
    ("cal-r-bsearch", "R", "why does this binary search hang sometimes:\n" + _BSEARCH,
     "With lo = mid, when hi == lo + 1 and a[mid] < x, mid equals lo again and lo never advances, so "
     "the loop never ends. It should be lo = mid + 1."),
]

REFERENCES: dict[str, str] = {qid: ref for qid, _t, _q, ref in QUESTIONS}

CALIB: list[Case] = [
    Case(qid, "calib", question, ck.message_nonempty(20), tag=kind)
    for qid, kind, question, _ref in QUESTIONS
]
