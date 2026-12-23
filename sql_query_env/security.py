"""
SQL security validation using AST-based parsing and SQLite authorizer.
Provides defense-in-depth against SQL injection and unauthorized operations.
"""
import sqlparse
from sqlparse import tokens as T
from typing import List, Tuple, Optional
import sqlite3


# Dangerous SQL operation types that are never allowed
DANGEROUS_STATEMENT_TYPES = {
    'INSERT',
    'UPDATE',
    'DELETE',
    'DROP',
    'ALTER',
    'CREATE',  # Allow only during setup, not during agent queries
    'TRUNCATE',
    'REPLACE',
    'MERGE',
    'CALL',
    'EXECUTE',
    'EXEC',
    'GRANT',
    'REVOKE',
    'ANALYZE',
    'VACUUM',
    'DETACH',
}

# Only these statement types may begin a query
ALLOWED_FIRST_KEYWORDS = {"SELECT", "WITH"}

# SQLite functions that enable memory abuse or extension loading
BLOCKED_SQLITE_FUNCTIONS = {
    "zeroblob",
    "randomblob",
    "load_extension",
}


def is_comment_token(token) -> bool:
    """Check if a token is a comment."""
    return token.ttype in (T.Comment.Single, T.Comment.Multiline, T.Comment.Special)


def is_whitespace_token(token) -> bool:
    """Check if a token is whitespace."""
    return token.ttype in (T.Whitespace, T.Whitespace.Newline, T.Whitespace.Space)


def _meaningful_tokens(statement) -> list:
    """All non-whitespace, non-comment tokens in a parsed statement."""
    return [
        t for t in statement.flatten()
        if not is_whitespace_token(t) and not is_comment_token(t)
    ]


def validate_sql_ast(query: str) -> Tuple[bool, Optional[str]]:
    """
    Validate SQL using strict AST-based allowlist parsing.

    Rules:
      - Exactly one real statement (trailing comments/semicolons allowed)
      - First keyword must be SELECT or WITH
      - No dangerous DML/DDL keyword anywhere unless it is a function
        call (e.g. REPLACE(...)) or a column alias (preceded by AS)

    This eliminates false positives on REPLACE() while still catching
    dangerous operations hidden inside CTEs/subqueries.

    Returns:
        (is_valid, error_message)
    """
    if not query or not query.strip():
        return False, "Empty query"

    try:
        # Keep only statements that contain real tokens — this lets
        # trailing SQL comments after a single ';' pass validation.
        statements = [
            s for s in sqlparse.parse(query)
            if _meaningful_tokens(s)
        ]

        if len(statements) == 0:
            return False, "Invalid SQL syntax"
        if len(statements) > 1:
            return False, "Multiple statements not permitted"

        tokens = _meaningful_tokens(statements[0])
        if not tokens:
            return False, "Empty query"

        # Strict top-level allowlist: SELECT or WITH only
        first_keyword = tokens[0].value.upper()
        if first_keyword not in ALLOWED_FIRST_KEYWORDS:
            return False, (
                f"Operation not permitted: only SELECT/WITH queries allowed, "
                f"got: {first_keyword}"
            )

        # Scan every keyword token for dangerous operations. A keyword is
        # allowed when used as a function name (next token is '(') or as a
        # column alias (previous token is AS).
        for i, token in enumerate(tokens):
            if token.ttype not in T.Keyword:
                continue
            word = token.value.upper()

            if word == "PRAGMA":
                return False, "PRAGMA operations are not permitted"

            if word in DANGEROUS_STATEMENT_TYPES:
                nxt = tokens[i + 1] if i + 1 < len(tokens) else None
                prv = tokens[i - 1] if i > 0 else None
                if nxt is not None and nxt.value == "(":
                    continue  # function call, e.g. REPLACE(a, b, c)
                if prv is not None and prv.value.upper() == "AS":
                    continue  # column alias, e.g. SELECT x AS delete
                return False, f"Dangerous operation not permitted: {word}"

        return True, None

    except Exception as e:
        return False, f"SQL parsing error: {str(e)}"


def create_sandbox_authorizer() -> callable:
    """
    Create a SQLite authorizer callback for runtime protection.
    
    This is the second line of defense - validates at the SQLite execution level.
    Even if AST validation is bypassed, this will block unauthorized operations.
    """
    def authorizer(action: int, arg1: str, arg2: str, dbname: str, source: str) -> int:
        """
        SQLite authorizer callback.
        
        Returns SQLITE_DENY for unauthorized operations, SQLITE_OK otherwise.
        """
        # Block memory-abuse / extension-loading functions by name.
        # For SQLITE_FUNCTION the function name arrives in arg2 (arg1 is None).
        if action == sqlite3.SQLITE_FUNCTION:
            func_name = (arg2 or arg1 or "").lower()
            if func_name in BLOCKED_SQLITE_FUNCTIONS:
                return sqlite3.SQLITE_DENY

        # Define safe operations
        safe_actions = {
            sqlite3.SQLITE_SELECT,           # SELECT statements
            sqlite3.SQLITE_READ,             # Reading from tables/views
            sqlite3.SQLITE_FUNCTION,         # SQL functions (filtered above)
            # Recursive CTEs require this
            getattr(sqlite3, "SQLITE_RECURSIVE", 33),
        }

        # Allow these specific actions for CTEs and subqueries
        if action in safe_actions:
            return sqlite3.SQLITE_OK
        
        # Block all write operations
        if action in {
            sqlite3.SQLITE_INSERT,
            sqlite3.SQLITE_UPDATE,
            sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_CREATE_TABLE,
            sqlite3.SQLITE_CREATE_TEMP_TABLE,
            sqlite3.SQLITE_CREATE_VIEW,
            sqlite3.SQLITE_CREATE_TEMP_VIEW,
            sqlite3.SQLITE_CREATE_INDEX,
            sqlite3.SQLITE_CREATE_TRIGGER,
            sqlite3.SQLITE_DROP_TABLE,
            sqlite3.SQLITE_DROP_TEMP_TABLE,
            sqlite3.SQLITE_DROP_VIEW,
            sqlite3.SQLITE_DROP_TEMP_VIEW,
            sqlite3.SQLITE_DROP_INDEX,
            sqlite3.SQLITE_DROP_TRIGGER,
            sqlite3.SQLITE_ALTER_TABLE,
            sqlite3.SQLITE_REINDEX,
            sqlite3.SQLITE_ANALYZE,
            sqlite3.SQLITE_CREATE_VTABLE,
            sqlite3.SQLITE_DROP_VTABLE,
            sqlite3.SQLITE_DETACH,
            sqlite3.SQLITE_ATTACH,
        }:
            return sqlite3.SQLITE_DENY
        
        # Block PRAGMA operations (except safe ones)
        if action == sqlite3.SQLITE_PRAGMA:
            # Allow read-only pragmas
            if arg1 and arg1.lower() in ('table_info', 'table_list', 'column_list'):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        
        # Block ALL transaction control — read-only SELECT queries never
        # need BEGIN/COMMIT/ROLLBACK, and transactions are a write vector.
        if action == sqlite3.SQLITE_TRANSACTION:
            return sqlite3.SQLITE_DENY
        
        # Default: deny unknown actions (fail-safe)
        return sqlite3.SQLITE_DENY
    
    return authorizer


def is_query_safe(query: str) -> Tuple[bool, Optional[str]]:
    """
    Comprehensive safety check combining AST validation and execution-time protection.
    
    Args:
        query: SQL query to validate
        
    Returns:
        (is_safe, error_message)
    """
    # Layer 1: AST-based validation
    is_valid, error = validate_sql_ast(query)
    if not is_valid:
        return False, error
    
    # Layer 2: Check for multiple statements (potential for injection).
    # Comment-only "statements" (e.g. trailing SQL comments) don't count.
    statements = [
        s for s in sqlparse.parse(query)
        if _meaningful_tokens(s)
    ]
    if len(statements) > 1:
        return False, "Multiple statements not permitted"

    return True, None


def is_security_block(query: str, error_message: str) -> bool:
    """
    Classify whether a failed query was blocked by the security layer
    (unsafe/blocked query -> heavier penalty) versus an ordinary
    SQL syntax/runtime error.
    """
    if not error_message:
        return False
    is_safe, _ = is_query_safe(query)
    if not is_safe:
        return True
    err = error_message.lower()
    return (
        "not permitted" in err
        or "not authorized" in err
        or "dangerous" in err
    )
