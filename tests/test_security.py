"""
tests/test_security.py

SQL sandbox hardening tests: SELECT/WITH allowlist, dangerous-operation
blocking, memory-abuse function blocking, row cap, and execution timeout.
"""
import sys, os, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from sql_query_env.database import DatabaseManager
from sql_query_env.security import is_query_safe, validate_sql_ast


@pytest.fixture
def db():
    d = DatabaseManager()
    d.setup(
        schema_ddl="CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
        seed_data_sql="INSERT INTO t VALUES (1, 'alpha'); INSERT INTO t VALUES (2, 'beta')",
    )
    yield d
    d.teardown()


# ── SELECT / WITH allowlist ───────────────────────────────────────────────────

class TestStatementAllowlist:

    @pytest.mark.parametrize("query", [
        "SELECT * FROM t",
        "SELECT id, name FROM t WHERE id = 1",
        "WITH x AS (SELECT * FROM t) SELECT * FROM x",
        "SELECT * FROM t; -- trailing comment",
        "SELECT * FROM t; /* multi\nline\ncomment */",
        "SELECT REPLACE(name, 'a', 'z') FROM t",   # function, not DDL
        "SELECT * FROM t WHERE name = 'DELETE'",    # string literal
    ])
    def test_allowed_queries(self, db, query):
        safe, err = is_query_safe(query)
        assert safe, f"should be allowed: {query} ({err})"
        rows, exec_err = db.execute_query(query)
        assert exec_err is None, f"execution failed: {exec_err}"

    @pytest.mark.parametrize("query", [
        "INSERT INTO t VALUES (3, 'gamma')",
        "UPDATE t SET name = 'x' WHERE id = 1",
        "DELETE FROM t WHERE id = 1",
        "DROP TABLE t",
        "ALTER TABLE t ADD COLUMN x INTEGER",
        "CREATE TABLE evil (x INTEGER)",
        "PRAGMA schema_version = 0",
        "ATTACH DATABASE 'evil.db' AS evil",
        "BEGIN TRANSACTION",
        "COMMIT",
        "SELECT * FROM t; DROP TABLE t",
        "SELECT * FROM t; SELECT * FROM t",
        "WITH x AS (SELECT 1) DELETE FROM t",
        "SELECT * FROM (DELETE FROM t)",
        "/* comment */ DROP TABLE t",
        # NOTE: load_extension/zeroblob/randomblob pass AST validation and
        # are blocked at the authorizer layer — see TestBlockedFunctions.
    ])
    def test_blocked_queries(self, db, query):
        safe, err = is_query_safe(query)
        assert not safe, f"should be blocked: {query}"
        rows, exec_err = db.execute_query(query)
        assert exec_err is not None


# ── Memory-abuse functions ────────────────────────────────────────────────────

class TestBlockedFunctions:

    @pytest.mark.parametrize("query", [
        "SELECT zeroblob(1000000000)",
        "SELECT randomblob(999999999)",
        "SELECT load_extension('x')",
    ])
    def test_memory_abuse_blocked(self, db, query):
        rows, err = db.execute_query(query)
        assert err is not None
        assert "not permitted" in err.lower()

    def test_ordinary_functions_allowed(self, db):
        rows, err = db.execute_query("SELECT length(name), upper(name) FROM t")
        assert err is None
        assert len(rows) == 2


# ── Row cap ───────────────────────────────────────────────────────────────────

def test_row_cap_enforced(db):
    rows, err = db.execute_query(
        "WITH RECURSIVE r(x) AS ("
        "  SELECT 1 UNION ALL SELECT x + 1 FROM r WHERE x < 6000"
        ") SELECT * FROM r"
    )
    assert rows is None
    assert err is not None
    assert "exceeds maximum" in err.lower()


def test_row_cap_allows_exactly_max(db):
    rows, err = db.execute_query(
        "WITH RECURSIVE r(x) AS ("
        "  SELECT 1 UNION ALL SELECT x + 1 FROM r WHERE x < 5000"
        ") SELECT * FROM r"
    )
    assert err is None
    assert len(rows) == 5000


# ── Timeout ───────────────────────────────────────────────────────────────────

def test_timeout_terminates_runaway_query(db):
    """count(*) forces full evaluation inside execute(); the progress
    handler must interrupt well before the query could finish."""
    start = time.monotonic()
    rows, err = db.execute_query(
        "WITH RECURSIVE r AS (SELECT 1 UNION ALL SELECT 1 FROM r) "
        "SELECT count(*) FROM r",
        timeout_seconds=0.1,
    )
    elapsed = time.monotonic() - start
    assert rows is None
    assert err is not None
    assert "timeout" in err.lower()
    assert elapsed < 2.0


# ── AST validator edge cases ──────────────────────────────────────────────────

class TestASTValidator:

    def test_empty_query_rejected(self):
        safe, err = validate_sql_ast("   ")
        assert not safe

    def test_parenthesized_select_rejected(self):
        # Strict allowlist: statement must BEGIN with SELECT/WITH
        safe, _ = validate_sql_ast("(SELECT 1)")
        assert not safe

    def test_replace_function_not_dangerous(self):
        safe, err = validate_sql_ast("SELECT REPLACE(name, 'a', 'b') FROM t")
        assert safe, err

    def test_with_delete_hidden_blocked(self):
        safe, err = validate_sql_ast("WITH x AS (SELECT 1) DELETE FROM t")
        assert not safe
        assert "DELETE" in err
