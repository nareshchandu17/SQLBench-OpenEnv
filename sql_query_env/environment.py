"""
SQL Query Debugging Environment — OpenEnv compliant implementation.

An RL environment where an agent receives a broken SQL query and
must produce a corrected version. The grader executes both the
agent's query and the ground truth against a live SQLite database
and scores the result match.
"""
import random
from typing import Any, Dict, List, Optional, Tuple

from .database import DatabaseManager
from .models import SQLObservation, SQLAction, SQLReward, TaskState, PublicTaskState
from .tasks import TASKS, TASK_INDEX
from .reward import compute_step_reward
from .graders import compute_task_score_dicts
from .security import is_security_block


class SQLQueryEnv:
    """
    OpenEnv-compliant SQL debugging environment.
    
    Episode lifecycle:
    1. reset(task_id?) → loads a task, seeds DB, returns initial observation
    2. step(action) → executes query, grades result, returns (obs, reward, done, info)
    3. state() → returns full internal state (includes ground truth — for debugging)
    
    The agent never sees the ground truth query or expected result directly.
    It only sees the schema, the broken query, error messages, and its own attempts.
    """
    
    def __init__(self, seed: int = 42):
        self._db = DatabaseManager()
        self._rng = random.Random(seed)
        self._state: Optional[TaskState] = None
        self._expected_columns: List[str] = []
        self._high_water_mark: float = 0.0
    
    # ── Public API (OpenEnv spec) ─────────────────────────────────────────────
    
    def reset(
        self,
        task_id: Optional[str] = None,
        seed: Optional[int] = None,
    ) -> SQLObservation:
        """
        Start a new episode.
        
        Args:
            task_id: Specific task to load. If None, picks randomly.
            seed: Random seed for reproducibility.
        
        Returns:
            Initial observation containing schema, broken query, and task description.
        """
        if seed is not None:
            self._rng = random.Random(seed)
        
        # Select task
        if task_id:
            task = TASK_INDEX.get(task_id)
            if not task:
                raise ValueError(
                    f"Unknown task_id: '{task_id}'. "
                    f"Available: {list(TASK_INDEX.keys())}"
                )
        else:
            task = self._rng.choice(TASKS)
        
        # Initialize database with dynamic or static data
        if "data_factory" in task:
            seed_data_sql = task["data_factory"](self._rng)
        else:
            seed_data_sql = task.get("seed_data_sql", "")
            
        self._db.setup(
            schema_ddl=task["schema_ddl"],
            seed_data_sql=seed_data_sql,
        )
        
        # Pre-compute ground truth result and column schema (hidden from agent)
        expected_result, expected_columns = self._db.get_reference_result_with_columns(
            task["ground_truth_query"]
        )
        self._expected_columns = expected_columns
        
        # Initialize episode state
        self._state = TaskState(
            task_id=task["id"],
            schema_ddl=task["schema_ddl"].strip(),
            broken_query=task["broken_query"].strip(),
            ground_truth_query=task["ground_truth_query"].strip(),
            expected_result=expected_result,
            step_count=0,
            max_steps=task["max_steps"],
            done=False,
            cumulative_reward=0.0,
            previous_attempts=[],
        )
        self._high_water_mark = 0.0
        
        return self._make_observation(error_message="", last_result=None)
    
    def step(
        self, action: SQLAction
    ) -> Tuple[SQLObservation, SQLReward, bool, Dict[str, Any]]:
        """
        Execute one step: run the agent's query and grade the result.
        
        Args:
            action: SQLAction with the agent's query string.
        
        Returns:
            (observation, reward, done, info)
        """
        if not self._state:
            raise RuntimeError("Call reset() before step().")
        if self._state.done:
            raise RuntimeError("Episode is done. Call reset() to start a new one.")
        
        s = self._state
        s.step_count += 1
        s.previous_attempts.append(action.query)
        
        is_final = s.step_count >= s.max_steps
        
        # Execute agent's query (preserving column names on 0-row results)
        agent_result, agent_columns, error_message = self._db.execute_query_with_columns(action.query)
        if agent_result is None:
            agent_result = []

        # State scoring: how close is THIS query to ground truth (strict, [0,1])
        grade = compute_task_score_dicts(
            agent_result=agent_result,
            expected_result=s.expected_result,
            error_message=error_message or "",
            query=action.query,
            ground_truth_query=s.ground_truth_query,
            pred_cols=agent_columns,
            gt_cols=self._expected_columns,
        )

        # Step reward: only net new progress past the high-water mark pays out
        breakdown = compute_step_reward(
            grade=grade,
            prev_high_water_mark=self._high_water_mark,
            is_security_violation=is_security_block(action.query, error_message or ""),
            has_error=bool(error_message),
            difficulty=TASK_INDEX[s.task_id]["difficulty"],
        )
        self._high_water_mark = breakdown.new_high_water_mark

        solved = bool(grade["is_solved"])
        done = solved or is_final
        reward = SQLReward(
            value=breakdown.total,
            breakdown=breakdown,
            done=done,
            success=solved,
        )

        # Update state
        s.done = done
        s.cumulative_reward += reward.value
        
        # Build next observation
        obs = self._make_observation(
            error_message=error_message or "",
            last_result=agent_result,
        )
        
        info = {
            "task_id": s.task_id,
            "step": s.step_count,
            "cumulative_reward": s.cumulative_reward,
            "episode_score": grade["result_score"],
            "solved": solved,
            "grade": grade,
        }
        
        # CRITICAL: Ensure ground truth is never exposed in info dict
        # Remove any potential ground truth data from info before returning
        info = {k: v for k, v in info.items() if k not in ("ground_truth_query", "expected_result")}
        
        return obs, reward, reward.done, info
    
    def state(self) -> PublicTaskState:
        """
        Return public internal state (without ground truth to prevent leakage).
        
        This is the ONLY method that should be used to expose state to agents.
        It explicitly excludes ground_truth_query and expected_result.
        """
        if not self._state:
            raise RuntimeError("Call reset() first.")
        
        # Return a redacted state safe for agents
        public_state = PublicTaskState(**self._state.model_dump(exclude={"ground_truth_query", "expected_result"}))
        
        # SECURITY: Verify no ground truth in public state
        state_dict = public_state.model_dump()
        if "ground_truth_query" in state_dict or "expected_result" in state_dict:
            raise RuntimeError("SECURITY VIOLATION: Ground truth data leaked to public state!")
        
        return public_state

    def close(self):
        """Cleanup resources."""
        if hasattr(self, "_db"):
            self._db.teardown()
    
    # ── Private helpers ───────────────────────────────────────────────────────
    
    def _make_observation(
        self,
        error_message: str,
        last_result: Optional[List[Dict]],
    ) -> SQLObservation:
        s = self._state
        task_def = TASK_INDEX[s.task_id]
        
        obs = SQLObservation(
            task_id=s.task_id,
            schema_ddl=s.schema_ddl,
            broken_query=s.broken_query,
            error_message=error_message,
            expected_description=task_def["expected_description"],
            step_count=s.step_count,
            max_steps=s.max_steps,
            previous_attempts=s.previous_attempts.copy(),
            last_execution_result=(
                str(last_result[:5]) if last_result else None
            ),  # Show first 5 rows only to keep context short
        )
        
        # SECURITY: Verify observation does not contain ground truth
        # This is a runtime check to prevent accidental leakage
        obs_dict = obs.model_dump()
        if "ground_truth_query" in obs_dict or "expected_result" in obs_dict:
            raise RuntimeError("SECURITY VIOLATION: Ground truth data leaked to agent observation!")
        
        return obs