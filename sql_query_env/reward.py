"""
Step reward: high-water-mark delta reward.

State scoring (graders.py) is kept strictly separate from step reward.
The progress term telescopes across an episode:

    sum_t (H_t - H_{t-1}) = H_T - H_0 = H_T <= 1.0

so total progress reward is bounded by the best score ever achieved.
Repeating a query earns zero progress; oscillating earns zero progress;
only net new high scores pay out. Combined with the per-step penalty,
reward hacking (farming partial credit) is mathematically dominated by
actually solving the task.
"""
from dataclasses import dataclass
from typing import Any, Dict

STEP_PENALTY = 0.02
SYNTAX_ERROR_PENALTY = 0.05
SECURITY_VIOLATION_PENALTY = 0.15
SOLVE_BONUS = 0.10
MAX_EFFICIENCY_BONUS = 0.10


@dataclass
class RewardBreakdown:
    progress_delta: float = 0.0
    step_penalty: float = 0.0
    error_penalty: float = 0.0
    solve_bonus: float = 0.0
    efficiency_bonus: float = 0.0
    new_high_water_mark: float = 0.0

    @property
    def total(self) -> float:
        return round(
            self.progress_delta
            + self.step_penalty
            + self.error_penalty
            + self.solve_bonus
            + self.efficiency_bonus,
            6,
        )


def compute_step_reward(
    grade: Dict[str, Any],
    prev_high_water_mark: float,
    is_security_violation: bool = False,
    has_error: bool = False,
    difficulty: str = "medium",
) -> RewardBreakdown:
    """
    Compute the reward for a single step from a grader score dict
    (see graders.compute_task_score).

    Args:
        grade: dict with keys task_score, is_solved, efficiency_score.
        prev_high_water_mark: best task_score achieved so far this episode.
        is_security_violation: query was blocked by the security layer.
        has_error: query failed to execute (syntax/runtime error).
        difficulty: task difficulty — efficiency bonus only on medium/hard.
    """
    task_score = float(grade["task_score"])
    new_hwm = max(prev_high_water_mark, task_score)
    progress_delta = round(new_hwm - prev_high_water_mark, 6)

    if is_security_violation:
        err_pen = -SECURITY_VIOLATION_PENALTY
    elif has_error:
        err_pen = -SYNTAX_ERROR_PENALTY
    else:
        err_pen = 0.0

    solve_bonus = SOLVE_BONUS if grade["is_solved"] else 0.0
    # Efficiency bonus only on solved medium/hard tasks, never on wrong queries
    eff_bonus = (
        round(MAX_EFFICIENCY_BONUS * float(grade["efficiency_score"]), 6)
        if grade["is_solved"] and difficulty in ("medium", "hard")
        else 0.0
    )

    return RewardBreakdown(
        progress_delta=progress_delta,
        step_penalty=-STEP_PENALTY,
        error_penalty=err_pen,
        solve_bonus=solve_bonus,
        efficiency_bonus=eff_bonus,
        new_high_water_mark=new_hwm,
    )
