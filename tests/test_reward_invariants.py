"""
tests/test_reward_invariants.py

Adversarial invariants that permanently block reward-hacking regressions.

The step reward pays out only for net new progress past a monotonic
high-water mark, so the progress deltas telescope to <= 1.0 per episode.
These tests pin down the mathematical properties that make farming
(repeating or oscillating partial-credit queries) strictly dominated by
solving the task.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from sql_query_env.graders import grade_result_set, compute_task_score
from sql_query_env.reward import compute_step_reward


def _grade(task_score, is_solved=False, efficiency_score=0.0):
    """Minimal grade dict as produced by graders.compute_task_score."""
    return {
        "task_score": task_score,
        "result_score": task_score,
        "column_f1": 1.0,
        "row_f1": 1.0,
        "efficiency_score": efficiency_score,
        "is_solved": is_solved,
    }


def _run_episode(grades, difficulty="easy"):
    """Simulate an episode, threading the high-water mark through steps."""
    hwm = 0.0
    breakdowns = []
    for g in grades:
        b = compute_step_reward(g, hwm, difficulty=difficulty)
        hwm = b.new_high_water_mark
        breakdowns.append(b)
    return breakdowns


# ── 1. Repeat-farming blocked ─────────────────────────────────────────────────

def test_repeat_farming_blocked():
    """Submitting a 0.90-scoring query 5x earns less than solving on step 1."""
    farm = _run_episode([_grade(0.90)] * 5)
    farm_total = sum(b.total for b in farm)

    solve = compute_step_reward(
        _grade(1.0, is_solved=True), 0.0, difficulty="easy"
    )

    # First repeat pays the 0.90 delta; repeats 2-5 pay nothing but -0.02
    assert farm_total == pytest.approx(0.90 - 5 * 0.02)  # 0.80
    # Solve on step 1: 1.0 progress - 0.02 step + 0.10 solve bonus
    assert solve.total == pytest.approx(1.0 - 0.02 + 0.10)  # 1.08
    assert farm_total < solve.total


# ── 2. Oscillation-farming blocked ────────────────────────────────────────────

def test_oscillation_farming_blocked():
    """0.8 -> 0.0 -> 0.8 -> 0.0 -> 0.8 yields zero progress after step 1."""
    scores = [0.8, 0.0, 0.8, 0.0, 0.8]
    breakdowns = _run_episode([_grade(s) for s in scores])

    assert breakdowns[0].progress_delta == pytest.approx(0.8)
    for b in breakdowns[1:]:
        assert b.progress_delta == 0.0


# ── 3. Superset cheat blocked ─────────────────────────────────────────────────

def test_superset_cheat_blocked():
    """50 rows containing all 5 expected rows scores < 0.35, not 0.90."""
    gt_cols = ["val"]
    gt_rows = [[i] for i in range(5)]
    pred_rows = [[i] for i in range(50)]  # superset of ground truth

    result_score, _, _ = grade_result_set(
        pred_cols=["val"],
        pred_rows=pred_rows,
        gt_cols=gt_cols,
        gt_rows=gt_rows,
        require_order=False,
    )
    assert result_score < 0.35


# ── 4. Zero score on errors and wrong queries ─────────────────────────────────

def test_zero_score_on_errors():
    """Any error_message produces task_score == 0.0 and no efficiency bonus."""
    grade = compute_task_score(
        query="SELECT * FROM employees",
        pred_cols=["name"],
        pred_rows=[["Alice"]],
        gt_query="SELECT name FROM employees",
        gt_cols=["name"],
        gt_rows=[["Alice"]],
        error_message="syntax error near 'FORM'",
    )
    assert grade["task_score"] == 0.0
    assert grade["is_solved"] is False
    assert grade["efficiency_score"] == 0.0

    b = compute_step_reward(grade, 0.0, has_error=True, difficulty="hard")
    assert b.efficiency_bonus == 0.0
    assert b.error_penalty == pytest.approx(-0.05)


def test_efficiency_gated_on_exact_correctness():
    """A wrong hard query never earns efficiency credit, even with SELECT *."""
    wrong = compute_task_score(
        query="SELECT * FROM employees",
        pred_cols=["name"],
        pred_rows=[["Bob"]],
        gt_query="SELECT name FROM employees",
        gt_cols=["name"],
        gt_rows=[["Alice"]],
        error_message=None,
    )
    assert wrong["is_solved"] is False
    assert wrong["efficiency_score"] == 0.0

    right = compute_task_score(
        query="SELECT * FROM employees",
        pred_cols=["name"],
        pred_rows=[["Alice"]],
        gt_query="SELECT name FROM employees",
        gt_cols=["name"],
        gt_rows=[["Alice"]],
        error_message=None,
    )
    assert right["is_solved"] is True
    assert right["efficiency_score"] < 1.0  # SELECT * penalized


# ── 5. Exact accounting invariant ─────────────────────────────────────────────

def test_exact_accounting_invariant():
    """breakdown.total equals the sum of its components on every step."""
    grades = [
        _grade(0.5),
        _grade(0.9),
        _grade(1.0, is_solved=True, efficiency_score=1.0),
        _grade(0.3),
    ]
    hwm = 0.0
    for g in grades:
        for is_sec, has_err in [(False, False), (False, True), (True, False)]:
            b = compute_step_reward(
                g,
                hwm,
                is_security_violation=is_sec,
                has_error=has_err,
                difficulty="hard",
            )
            expected = round(
                b.progress_delta
                + b.step_penalty
                + b.error_penalty
                + b.solve_bonus
                + b.efficiency_bonus,
                6,
            )
            assert b.total == expected
