"""
In-memory SQLite database manager.
Isolated per episode — no state leaks between resets.
"""
import sqlite3
import json
import time
from typing import List, Dict, Optional, Tuple
from .security import is_query_safe, create_sandbox_authorizer

# Hard cap on returned rows — prevents memory exhaustion via huge result sets
MAX_ROWS = 5000


class DatabaseManager:
    """
    Creates a fresh in-memory SQLite database for each task.
    Runs the agent's query and returns results or error messages.
    """
    
    def __init__(self):
        self._conn: Optional[sqlite3.Connection] = None
    
    def setup(self, schema_ddl: str, seed_data_sql: str) -> None:
        """
        Initialize a fresh in-memory database with the given schema and data.
        Called by environment.reset().
        """
        self.teardown()

        # check_same_thread=False is safe here: every DatabaseManager is owned
        # by a single SQLQueryEnv, and all access is serialized by the
        # per-session lock in server/session_manager.py.
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            # executescript handles multi-statement DDL/DML correctly, including
            # semicolons inside string literals (naive ';' splitting does not).
            cursor.executescript(schema_ddl)
            cursor.executescript(seed_data_sql)
            conn.commit()
            self._conn = conn
        except Exception:
            conn.close()
            self._conn = None
            raise
    
    def execute_query_with_columns(
        self, query: str, timeout_seconds: int = 5
    ) -> Tuple[Optional[List[Dict]], List[str], Optional[str]]:
        """
        Execute the agent's query safely and return (results, columns, error_message).
        Preserves explicit column names from cursor.description even on 0-row results.
        """
        if not self._conn:
            return None, [], "Database not initialized. Call setup() first."

        # Layer 1: AST-based validation
        is_safe, security_error = is_query_safe(query)
        if not is_safe:
            return None, [], security_error

        # Layer 2: SQLite authorizer for runtime protection
        authorizer = create_sandbox_authorizer()

        # Layer 3: Real timeout with progress handler
        start_time = time.monotonic()
        timeout_triggered = False

        def progress_handler():
            nonlocal timeout_triggered
            if time.monotonic() - start_time > timeout_seconds:
                timeout_triggered = True
                return 1  # Interrupt execution
            return 0

        self._conn.set_authorizer(authorizer)
        self._conn.set_progress_handler(progress_handler, 1000)

        try:
            cursor = self._conn.cursor()
            cursor.execute(query)
            columns = [col[0] for col in (cursor.description or [])]
            rows = cursor.fetchmany(MAX_ROWS + 1)
            if len(rows) > MAX_ROWS:
                return None, [], f"Result set exceeds maximum of {MAX_ROWS} rows."
            result = [dict(row) for row in rows]
            return result, columns, None
        except sqlite3.Error as e:
            err_msg = str(e)
            if "not authorized" in err_msg.lower():
                return None, [], "Action is not permitted. Only SELECT queries allowed."
            if "interrupted" in err_msg.lower() or timeout_triggered:
                return None, [], f"Query execution exceeded {timeout_seconds}s timeout."
            return None, [], err_msg
        except Exception as e:
            return None, [], f"Unexpected error: {str(e)}"
        finally:
            self._conn.set_authorizer(None)
            self._conn.set_progress_handler(None, 0)

    def execute_query(
        self, query: str, timeout_seconds: int = 5
    ) -> Tuple[Optional[List[Dict]], Optional[str]]:
        """
        Execute the agent's query safely with defense-in-depth security.
        Returns (results, None) on success, (None, error_message) on failure.
        """
        results, _columns, error = self.execute_query_with_columns(
            query, timeout_seconds=timeout_seconds
        )
        return results, error

    def get_reference_result_with_columns(
        self, ground_truth_query: str
    ) -> Tuple[List[Dict], List[str]]:
        """
        Execute the ground truth query and return (results, columns),
        preserving column names even when the result set has 0 rows.
        """
        results, columns, error = self.execute_query_with_columns(ground_truth_query)
        if error:
            raise ValueError(
                f"Ground truth query failed — check task definition: {error}"
            )
        return results or [], columns

    def get_reference_result(self, ground_truth_query: str) -> List[Dict]:
        """
        Execute the ground truth query to get the expected result.
        Called during task initialization, not exposed to agent.
        """
        results, _columns = self.get_reference_result_with_columns(ground_truth_query)
        return results
    
    def teardown(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            conn.close()