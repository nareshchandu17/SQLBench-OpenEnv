"""
Deterministic graders that score agent SQL output against ground truth.

Design: state scoring is strictly separated from step reward (reward.py).
  - grade_result_set / compute_task_score measure how close THIS query's
    result is to ground truth, in [0, 1].
  - reward.py converts those scores into a high-water-mark delta reward,
    so repeating or oscillating queries can never farm reward.

All graders are deterministic: no randomness, no LLM calls.
"""
import math
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

_NAN_SENTINEL = ("__NAN__",)


def _normalize_val(v: Any) -> Any:
    """
    Normalize a single value for comparison.

    - None            -> NULL sentinel (distinct from the string "NULL"/"None")
    - bool            -> tagged tuple (True != 1)
    - int / float     -> tagged numeric tuple rounded to 6 decimals,
                         NaN hashed via a sentinel
    - everything else -> tagged string tuple, stripped but NOT coerced
                         (so "001" != 1 and "1" != 1)
    """
    if v is None:
        return ("__NONE__",)
    if isinstance(v, bool):
        return ("bool", v)
    if isinstance(v, (int, float)):
        if isinstance(v, float) and math.isnan(v):
            return _NAN_SENTINEL
        return ("num", round(float(v), 6))
    # Do NOT coerce numeric strings like "001" into float
    return ("str", str(v).strip())


def _normalize_row(row: Sequence[Any]) -> Tuple[Any, ...]:
    return tuple(_normalize_val(v) for v in row)


def _normalize_cols(cols: Sequence[str]) -> Tuple[str, ...]:
    return tuple(c.strip().lower() for c in cols)


def _has_top_level_order_by(sql: str) -> bool:
    """Detect ORDER BY outside parentheses (subqueries/window functions)."""
    depth = 0
    top_level_chars = []
    for ch in sql:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            top_level_chars.append(ch)
    top_level = "".join(top_level_chars)
    return bool(re.search(r"\bORDER\s+BY\b", top_level, re.IGNORECASE))


def grade_result_set(
    pred_cols: Sequence[str],
    pred_rows: Sequence[Sequence[Any]],
    gt_cols: Sequence[str],
    gt_rows: Sequence[Sequence[Any]],
    require_order: bool,
) -> Tuple[float, float, float]:
    """
    Returns (result_score, column_f1, row_f1) all in [0.0, 1.0].

    Exact match == 1.0 requires exact column count/match, exact row multiset
    (and exact order when require_order=True). Row comparison uses multiset
    F1, so returning a superset of the expected rows is penalized, not
    rewarded.
    """
    p_cols = _normalize_cols(pred_cols)
    g_cols = _normalize_cols(gt_cols)

    # 1. Column F1 (multiset)
    p_col_c, g_col_c = Counter(p_cols), Counter(g_cols)
    col_inter = sum((p_col_c & g_col_c).values())
    col_denom = len(p_cols) + len(g_cols)
    col_f1 = (2.0 * col_inter / col_denom) if col_denom > 0 else 1.0

    # If column count mismatches, rows cannot align 1-to-1;
    # cap strictly by col_f1 * 0.25
    if len(p_cols) != len(g_cols):
        return round(0.25 * col_f1, 6), round(col_f1, 6), 0.0

    p_norm = [_normalize_row(r) for r in pred_rows]
    g_norm = [_normalize_row(r) for r in gt_rows]

    # Empty-set exact match
    if not g_norm and not p_norm:
        exact_cols = p_cols == g_cols
        return (1.0 if exact_cols else round(0.85 * col_f1, 6)), round(col_f1, 6), 1.0
    if not g_norm or not p_norm:
        return round(0.15 * col_f1, 6), round(col_f1, 6), 0.0

    # 2. Row multiset F1 (eliminates the superset reward hack)
    p_row_c, g_row_c = Counter(p_norm), Counter(g_norm)
    row_inter = sum((p_row_c & g_row_c).values())
    row_f1 = (2.0 * row_inter) / (len(p_norm) + len(g_norm))

    # 3. Order check (only when the task requires order)
    if require_order:
        if p_norm == g_norm:
            order_factor = 1.0
        else:
            # Penalize wrong ordering even if the multiset matches
            matches_in_pos = sum(1 for a, b in zip(p_norm, g_norm) if a == b)
            pos_acc = matches_in_pos / max(len(p_norm), len(g_norm))
            order_factor = 0.70 + 0.25 * pos_acc  # max 0.95 if out of order
    else:
        order_factor = 1.0

    # Combine: 85% row F1 (scaled by order), 15% column F1
    score = (0.85 * row_f1 * order_factor) + (0.15 * col_f1)

    # Exact solve check
    is_exact_rows = (p_norm == g_norm) if require_order else (p_row_c == g_row_c)
    if is_exact_rows and p_cols == g_cols:
        return 1.0, 1.0, 1.0

    # Never round a near-miss up to 1.0
    return round(min(score, 0.99), 6), round(col_f1, 6), round(row_f1, 6)


def grade_efficiency(query: str) -> float:
    """
    Bounded in [0.0, 1.0]. Call ONLY when result_score == 1.0 —
    efficiency is a tiebreaker among correct answers, never a reward
    for wrong ones.
    """
    score = 1.0
    # Catch SELECT *, SELECT  *, SELECT t.*
    if re.search(r"\bSELECT\s+(?:[A-Za-z_]\w*\.)?\*", query, re.IGNORECASE):
        score -= 0.35
    # Count actual SELECT keywords, not substrings like 'selected'
    select_count = len(re.findall(r"\bSELECT\b", query, re.IGNORECASE))
    if select_count > 3:
        score -= min(0.35, 0.10 * (select_count - 3))
    if re.search(r"\bCROSS\s+JOIN\b", query, re.IGNORECASE):
        score -= 0.30
    return max(0.0, round(score, 6))


def compute_task_score(
    query: str,
    pred_cols: Sequence[str],
    pred_rows: Sequence[Sequence[Any]],
    gt_query: str,
    gt_cols: Sequence[str],
    gt_rows: Sequence[Sequence[Any]],
    error_message: Optional[str] = None,
    require_order: Optional[bool] = None,
) -> dict:
    """
    Score one agent query against ground truth.

    Returns a dict with:
      task_score / result_score : strict correctness in [0, 1] (1.0 == solved)
      column_f1 / row_f1         : diagnostic multiset F1 components
      efficiency_score           : query-shape quality, nonzero ONLY when solved
      is_solved                  : result_score == 1.0
    """
    # Strict zero on any execution/syntax/security error
    if error_message:
        return {
            "task_score": 0.0,
            "result_score": 0.0,
            "column_f1": 0.0,
            "row_f1": 0.0,
            "efficiency_score": 0.0,
            "is_solved": False,
        }

    ordered = _has_top_level_order_by(gt_query) if require_order is None else require_order
    result_score, col_f1, row_f1 = grade_result_set(
        pred_cols, pred_rows, gt_cols, gt_rows, require_order=ordered
    )
    is_solved = result_score == 1.0
    # Gate efficiency strictly on exact correctness
    eff_score = grade_efficiency(query) if is_solved else 0.0

    return {
        "task_score": result_score,
        "result_score": result_score,
        "column_f1": col_f1,
        "row_f1": row_f1,
        "efficiency_score": eff_score,
        "is_solved": is_solved,
    }


# ── Adapters for the environment's list-of-dicts result format ────────────────

def result_to_table(
    result: Optional[Sequence[Dict[str, Any]]],
    columns: Optional[Sequence[str]] = None,
) -> Tuple[List[str], List[List[Any]]]:
    """
    Convert a list-of-dicts query result into (columns, rows).
    When explicit `columns` are provided, preserves them even for 0-row results.
    """
    if not result:
        return (list(columns) if columns is not None else []), []
    cols = list(columns) if columns is not None else list(result[0].keys())
    rows = [[row.get(c) for c in cols] for row in result]
    return cols, rows


def _align_pred_to_gt(
    pred_cols: Sequence[str],
    pred_rows: Sequence[Sequence[Any]],
    gt_cols: Sequence[str],
    require_order: bool,
) -> Tuple[List[str], List[List[Any]]]:
    """
    For unordered tasks whose column multisets match, permute the prediction
    into ground-truth column order so positional row comparison is fair.
    Ordered tasks keep strict positional semantics.
    """
    if require_order or not pred_rows or not pred_cols or not gt_cols:
        return list(pred_cols), [list(r) for r in pred_rows]
    if len(pred_cols) != len(gt_cols):
        return list(pred_cols), [list(r) for r in pred_rows]

    p_norm = _normalize_cols(pred_cols)
    g_norm = _normalize_cols(gt_cols)
    if p_norm == g_norm or Counter(p_norm) != Counter(g_norm):
        return list(pred_cols), [list(r) for r in pred_rows]

    # Greedy name matching (safe for duplicate column names)
    used = [False] * len(pred_cols)
    mapping = []
    for gc in g_norm:
        for i, pc in enumerate(p_norm):
            if not used[i] and pc == gc:
                used[i] = True
                mapping.append(i)
                break
        else:
            return list(pred_cols), [list(r) for r in pred_rows]

    aligned_rows = [[row[i] for i in mapping] for row in pred_rows]
    return list(gt_cols), aligned_rows


def compute_task_score_dicts(
    agent_result: Optional[Sequence[Dict[str, Any]]],
    expected_result: Optional[Sequence[Dict[str, Any]]],
    error_message: Optional[str] = None,
    query: str = "",
    ground_truth_query: str = "",
    require_order: Optional[bool] = None,
    pred_cols: Optional[Sequence[str]] = None,
    gt_cols: Optional[Sequence[str]] = None,
) -> dict:
    """
    Adapter around compute_task_score for DatabaseManager's list-of-dicts
    result format. Accepts optional explicit `pred_cols` / `gt_cols` so
    0-row result schemas are preserved (falls back to dict-key inference).
    """
    resolved_pred_cols, pred_rows = result_to_table(agent_result, columns=pred_cols)
    resolved_gt_cols, gt_rows = result_to_table(expected_result, columns=gt_cols)
    ordered = (
        _has_top_level_order_by(ground_truth_query)
        if require_order is None
        else require_order
    )
    resolved_pred_cols, pred_rows = _align_pred_to_gt(
        resolved_pred_cols, pred_rows, resolved_gt_cols, ordered
    )
    return compute_task_score(
        query=query,
        pred_cols=resolved_pred_cols,
        pred_rows=pred_rows,
        gt_query=ground_truth_query,
        gt_cols=resolved_gt_cols,
        gt_rows=gt_rows,
        error_message=error_message,
        require_order=ordered,
    )


# ── Backward-compatible wrappers ──────────────────────────────────────────────

def grade_result_match(
    agent_result: List[Dict],
    expected_result: List[Dict],
    ground_truth_query: str = "",
) -> float:
    """
    Legacy entry point returning only the strict result_score in [0, 1].
    Delegates to the multiset-F1 grader — the old superset/partial-credit
    loopholes no longer exist.
    """
    grade = compute_task_score_dicts(
        agent_result=agent_result,
        expected_result=expected_result,
        error_message="",
        query="",
        ground_truth_query=ground_truth_query,
    )
    return grade["result_score"]


def grade_syntax(error_message: str) -> float:
    return 0.0 if error_message else 1.0
