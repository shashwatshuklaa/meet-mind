from __future__ import annotations

import ipaddress
import json
import logging
import math
import re
import uuid
from contextvars import ContextVar, Token
from typing import Any, Literal

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import ORMExecuteState, Session
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import visitors as sql_visitors
from sqlalchemy.sql.dml import Delete, Insert, Update
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.sql.selectable import CTE, Select

from app.core.rate_limit import SlidingWindowRateLimiter
from app.models.audit import AuditEvent

logger = logging.getLogger(__name__)

ActorType = Literal["user", "system", "anonymous"]
AuditOutcome = Literal["succeeded", "failed", "denied"]

_VALID_ACTOR_TYPES: frozenset[str] = frozenset({"user", "system", "anonymous"})
_VALID_OUTCOMES: frozenset[str] = frozenset({"succeeded", "failed", "denied"})

_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
_RESOURCE_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_METADATA_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Replace ASCII C0 whitespace/controls with spaces; strip DEL, C1 controls,
# zero-width/format chars, and Unicode bidirectional override/isolate controls.
_ASCII_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_INVISIBLE_OR_BIDI_CTRL_RE = re.compile(
    r"[\x80-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]+"
)

_EMAIL_VALUE_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_BEARER_VALUE_RE = re.compile(r"\bbearer\s+\S+", re.IGNORECASE)
_BASIC_AUTH_VALUE_RE = re.compile(r"\bbasic\s+[A-Za-z0-9+/=]{4,}", re.IGNORECASE)
_JWT_VALUE_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s@]+@", re.IGNORECASE)
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"([?&](?:token|access_token|refresh_token|id_token|password|passwd|pwd|"
    r"secret|client_secret|api_key|apikey|key|auth|signature|sig|session|"
    r"session_id|csrf)=)[^&#\s]*",
    re.IGNORECASE,
)

MAX_METADATA_KEYS = 32
MAX_METADATA_LIST_ITEMS = 20
MAX_METADATA_DEPTH = 1
MAX_METADATA_STR_LEN = 128
MAX_METADATA_BYTES = 4096
# Bound integer values within signed 64-bit range so serialization never hits
# Python's integer-to-string digit limit (AUD-4C-04).
_MIN_METADATA_INT = -(2**63)
_MAX_METADATA_INT = 2**63 - 1

# Reserved envelope keys stored inside metadata_json (no schema migration required).
RESERVED_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {"actor_type", "outcome", "request_id", "ai_generated"}
)

# Boolean-only presence indicators allowed despite containing sensitive token names.
_SAFE_BOOL_INDICATOR_KEYS: frozenset[str] = frozenset(
    {"has_note", "has_email", "has_role_label", "has_participant"}
)

# Exact keys strictly disallowed inside audit metadata (write-time and read-time).
_BLOCKED_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "audio",
        "audio_base64",
        "audio_bytes",
        "audio_content",
        "audio_data",
        "auth_header",
        "authorization",
        "authorization_header",
        "basic_auth",
        "body",
        "client_pass",
        "client_secret",
        "content",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "csrf",
        "csrf_token",
        "deadline_raw",
        "description",
        "display_name",
        "display_text",
        "email",
        "error_detail",
        "exception",
        "file_path",
        "filename",
        "filepath",
        "host_path",
        "label",
        "meeting_title",
        "note",
        "notes",
        "original_filename",
        "original_overview",
        "original_statement",
        "original_task",
        "overview",
        "owner_raw",
        "passwd",
        "password",
        "password_hash",
        "payload",
        "private_key",
        "prompt",
        "pwd",
        "query",
        "quote",
        "quote_snapshot",
        "raw_audio",
        "raw_text",
        "response_body",
        "search_query",
        "secret",
        "session_id",
        "session_token",
        "snippet",
        "speaker_label",
        "stacktrace",
        "statement",
        "storage_key",
        "task",
        "text",
        "title",
        "token",
        "traceback",
        "transcript",
        "transcript_content",
        "transcript_snippet",
        "transcript_text",
        "user_agent",
    }
)

# Underscore-delimited tokens that mark a key as sensitive regardless of prefix/suffix.
_BLOCKED_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "apikey",
        "authorization",
        "bearer",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "csrf",
        "email",
        "emails",
        "exception",
        "filename",
        "filepath",
        "label",
        "note",
        "notes",
        "overview",
        "pass",
        "passwd",
        "password",
        "passwords",
        "prompt",
        "prompts",
        "pwd",
        "quote",
        "quotes",
        "secret",
        "secrets",
        "snippet",
        "stacktrace",
        "statement",
        "title",
        "token",
        "tokens",
        "traceback",
        "transcript",
    }
)

_request_id_var: ContextVar[str | None] = ContextVar("meetmind_audit_request_id", default=None)

# Track whether a Session or Connection has executed any write or unclassifiable
# SQL in its current top-level transaction so security-denial audit events can
# safely reuse a provably clean request connection (avoiding pool self-deadlock,
# AUD-4C-02) without ever committing unrelated pending writes (R4C-01).
_TX_HAS_WRITES_KEY = "_meetmind_audit_tx_has_writes"
_CONN_HAS_WRITES_KEY = "_meetmind_audit_conn_has_writes"
_FALLBACK_CONNECT_TIMEOUT_S = 2

_PSYCOPG_BIND_RE = re.compile(r"%\([A-Za-z_][A-Za-z0-9_]*\)s")
_SQL_READ_START_RE = re.compile(r"^SELECT\b", re.IGNORECASE)
_SQL_LOCK_CLAUSE_RE = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE)\b", re.IGNORECASE)
_SQL_UNSAFE_KEYWORD_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|MERGE|REPLACE|TRUNCATE|ALTER|DROP|CREATE|"
    r"GRANT|REVOKE|COPY|VACUUM|ANALYZE|REINDEX|LOCK|LISTEN|NOTIFY|SET|RESET|"
    r"DISCARD|DO|CALL|EXECUTE|PREPARE|DEALLOCATE|COMMENT|SECURITY|CLUSTER|"
    r"REFRESH|INTO|WITH|RETURNING|SETVAL|NEXTVAL|CURRVAL|LASTVAL|"
    r"PG_ADVISORY_\w*|PG_TRY_ADVISORY_\w*|PG_SLEEP\w*|LO_\w*|DBLINK\w*|"
    r"TXID_CURRENT|PG_CANCEL_BACKEND|PG_TERMINATE_BACKEND)\b",
    re.IGNORECASE,
)


def _is_confident_read_only_sql(statement: str, context: Any = None) -> bool:
    """Return True only for provably simple, side-effect-free single SELECT statements.

    Fail-closed: data-modifying CTEs, ``SELECT ... FOR UPDATE/SHARE``, ``DO``,
    ``CALL``, multi-statement SQL, comments, dollar-quoting, quotes/function
    calls inside raw ``TextClause`` / driver SQL, and unclassifiable statements
    all return False so the connection is treated as dirty.
    """
    is_verified_select_ast = False
    if context is not None:
        compiled = getattr(context, "compiled", None)
        stmt_ast = getattr(compiled, "statement", None) if compiled is not None else None
        if stmt_ast is not None:
            if not isinstance(stmt_ast, Select):
                # Any non-Select AST (Insert/Update/Delete/DDL) is dirty; TextClause
                # falls through to the strict textual classifier below.
                if not isinstance(stmt_ast, TextClause):
                    return False
            else:
                if getattr(stmt_ast, "_for_update_arg", None) is not None:
                    return False
                for node in sql_visitors.iterate(stmt_ast):
                    if isinstance(node, (Insert, Update, Delete, CTE, TextClause)):
                        return False
                is_verified_select_ast = True

    if not isinstance(statement, str):
        return False
    cleaned = statement.strip()
    if not cleaned:
        return False
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned or ";" in cleaned:
        return False
    if "--" in cleaned or "/*" in cleaned or "*/" in cleaned or "$" in cleaned:
        return False
    if not _SQL_READ_START_RE.match(cleaned):
        return False
    if _SQL_LOCK_CLAUSE_RE.search(cleaned):
        return False
    if _SQL_UNSAFE_KEYWORD_RE.search(cleaned):
        return False

    if not is_verified_select_ast:
        # For TextClause / exec_driver_sql, also reject quotes and function calls
        # (after removing psycopg %(param)s placeholders) so opaque expressions
        # and mutating PostgreSQL functions are treated conservatively as writes.
        if "'" in cleaned or '"' in cleaned:
            return False
        without_binds = _PSYCOPG_BIND_RE.sub("", cleaned)
        if "(" in without_binds or ")" in without_binds:
            return False
    return True


@event.listens_for(Engine, "begin")
def _clear_conn_dirty_on_begin(conn: Connection) -> None:
    conn.info[_CONN_HAS_WRITES_KEY] = False


@event.listens_for(Engine, "rollback")
def _clear_conn_dirty_on_rollback(conn: Connection) -> None:
    conn.info[_CONN_HAS_WRITES_KEY] = False


@event.listens_for(Engine, "before_cursor_execute")
def _mark_conn_dirty_before_cursor_execute(
    conn: Connection,
    _cursor: Any,
    statement: str,
    _parameters: Any,
    context: Any,
    _executemany: bool,
) -> None:
    if conn.info.get(_CONN_HAS_WRITES_KEY, False):
        return
    if not _is_confident_read_only_sql(statement, context):
        conn.info[_CONN_HAS_WRITES_KEY] = True


@event.listens_for(Session, "after_flush")
def _mark_session_dirty_after_flush(session: Session, _flush_context: Any) -> None:
    session.info[_TX_HAS_WRITES_KEY] = True


@event.listens_for(Session, "do_orm_execute")
def _mark_session_dirty_on_write_stmt(execute_state: ORMExecuteState) -> None:
    if (
        execute_state.is_insert
        or execute_state.is_update
        or execute_state.is_delete
        or (
            isinstance(execute_state.statement, TextClause)
            and not _is_confident_read_only_sql(execute_state.statement.text)
        )
    ):
        execute_state.session.info[_TX_HAS_WRITES_KEY] = True


@event.listens_for(Session, "after_transaction_end")
def _clear_session_dirty_flag(session: Session, transaction: Any) -> None:
    if transaction.parent is None and not session.in_transaction():
        session.info[_TX_HAS_WRITES_KEY] = False


def _session_is_clean_for_audit_commit(db: Session) -> bool:
    if not isinstance(db.get_bind(), Engine):
        return False
    if db.in_nested_transaction():
        return False
    if db.new or db.dirty or db.deleted:
        return False
    if bool(db.info.get(_TX_HAS_WRITES_KEY, False)):
        return False
    if db.in_transaction():
        conn = db.connection()
        if bool(conn.info.get(_CONN_HAS_WRITES_KEY, False)):
            return False
    return True


# Protect audit_events from flooding during repeated 403/CSRF failures.
_security_audit_limiter = SlidingWindowRateLimiter(
    max_attempts=10,
    window_seconds=60,
    max_keys=4096,
)


def reset_security_audit_rate_limiter() -> None:
    """Clear in-memory security-audit flood limiter (used by automated tests)."""
    _security_audit_limiter.reset()


def sanitize_request_id(value: str | None) -> str | None:
    """Accept only bounded, safe ASCII correlation identifiers."""
    if not value:
        return None
    cleaned = value.strip()
    if not _REQUEST_ID_RE.fullmatch(cleaned):
        return None
    return cleaned


def set_audit_request_id(request_id: str | None) -> Token[str | None]:
    return _request_id_var.set(sanitize_request_id(request_id))


def reset_audit_request_id(token: Token[str | None]) -> None:
    _request_id_var.reset(token)


def get_audit_request_id() -> str | None:
    return _request_id_var.get()


def sanitize_ip_address(value: str | None) -> str | None:
    """Persist only valid IPv4/IPv6 addresses; drop malformed or spoofed strings."""
    if not value:
        return None
    if len(value) > 64 or _ASCII_CTRL_RE.search(value) or _INVISIBLE_OR_BIDI_CTRL_RE.search(value):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        return None


def _is_sensitive_key(key: str) -> bool:
    if key in _BLOCKED_EXACT_KEYS:
        return True
    if key.startswith("raw_"):
        return True
    tokens = set(key.split("_"))
    if tokens & _BLOCKED_KEY_TOKENS:
        return True
    return (
        "api_key" in key
        or "api_keys" in key
        or "private_key" in key
        or "private_keys" in key
        or "storage_key" in key
    )


def _sanitize_string(value: str) -> str:
    cleaned = _INVISIBLE_OR_BIDI_CTRL_RE.sub("", value)
    cleaned = _ASCII_CTRL_RE.sub(" ", cleaned).strip()
    if (
        _BEARER_VALUE_RE.search(cleaned)
        or _BASIC_AUTH_VALUE_RE.search(cleaned)
        or _JWT_VALUE_RE.search(cleaned)
    ):
        return "[REDACTED]"
    cleaned = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _SENSITIVE_QUERY_PARAM_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _EMAIL_VALUE_RE.sub("[REDACTED]", cleaned)
    if len(cleaned) > MAX_METADATA_STR_LEN:
        return cleaned[:MAX_METADATA_STR_LEN]
    return cleaned


def _sanitize_value(
    value: Any,
    *,
    depth: int,
    stats: dict[str, int],
) -> tuple[bool, Any]:
    """Return ``(keep, sanitized_value)`` for JSON-safe, bounded metadata values."""
    if value is None or isinstance(value, bool):
        return True, value
    if isinstance(value, int):
        if value < _MIN_METADATA_INT or value > _MAX_METADATA_INT:
            stats["dropped"] += 1
            return False, None
        return True, value
    if isinstance(value, float):
        if not math.isfinite(value):
            stats["dropped"] += 1
            return False, None
        return True, value
    if isinstance(value, uuid.UUID):
        return True, str(value)
    if isinstance(value, str):
        return True, _sanitize_string(value)
    if isinstance(value, (list, tuple)):
        if depth >= MAX_METADATA_DEPTH:
            stats["dropped"] += 1
            return False, None
        items: list[Any] = []
        for entry in value[:MAX_METADATA_LIST_ITEMS]:
            keep, sanitized = _sanitize_value(entry, depth=depth + 1, stats=stats)
            if keep:
                items.append(sanitized)
        if len(value) > MAX_METADATA_LIST_ITEMS:
            stats["truncated"] = 1
        return True, items
    if isinstance(value, dict):
        if depth >= MAX_METADATA_DEPTH:
            stats["dropped"] += 1
            return False, None
        nested: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            if len(nested) >= MAX_METADATA_KEYS:
                stats["truncated"] = 1
                break
            if not isinstance(raw_k, str):
                stats["dropped"] += 1
                continue
            key = raw_k.strip().lower()
            if not _METADATA_KEY_RE.fullmatch(key):
                stats["dropped"] += 1
                continue
            if not (
                key in _SAFE_BOOL_INDICATOR_KEYS and isinstance(raw_v, bool)
            ) and _is_sensitive_key(key):
                stats["redacted"] += 1
                continue
            keep, sanitized = _sanitize_value(raw_v, depth=depth + 1, stats=stats)
            if keep:
                nested[key] = sanitized
        return True, nested
    stats["dropped"] += 1
    return False, None


def _encoded_size(data: dict[str, Any]) -> int:
    return len(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def sanitize_audit_metadata(
    metadata: dict[str, Any] | None,
    *,
    reserved: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, redact sensitive keys/values, and bound JSON size for audit metadata."""
    result: dict[str, Any] = {}
    if reserved:
        for k, v in reserved.items():
            if v is not None:
                result[k] = v

    stats = {"redacted": 0, "dropped": 0, "truncated": 0}
    if metadata is not None:
        for raw_k, raw_v in metadata.items():
            if not isinstance(raw_k, str):
                stats["dropped"] += 1
                continue
            key = raw_k.strip().lower()
            if key in RESERVED_ENVELOPE_KEYS:
                continue
            if not _METADATA_KEY_RE.fullmatch(key):
                stats["dropped"] += 1
                continue
            if not (
                key in _SAFE_BOOL_INDICATOR_KEYS and isinstance(raw_v, bool)
            ) and _is_sensitive_key(key):
                stats["redacted"] += 1
                continue
            if len(result) >= MAX_METADATA_KEYS:
                stats["truncated"] = 1
                continue
            keep, sanitized = _sanitize_value(raw_v, depth=0, stats=stats)
            if keep:
                result[key] = sanitized

    if stats["redacted"]:
        result["redacted_field_count"] = stats["redacted"]
    if stats["dropped"]:
        result["dropped_field_count"] = stats["dropped"]
    if stats["truncated"]:
        result["truncated"] = True

    if _encoded_size(result) > MAX_METADATA_BYTES:
        # Preserve reserved envelope keys; drop optional keys until within budget.
        removable = [
            k for k in list(result.keys()) if k not in RESERVED_ENVELOPE_KEYS and k != "truncated"
        ]
        result["truncated"] = True
        for k in reversed(removable):
            if _encoded_size(result) <= MAX_METADATA_BYTES:
                break
            result.pop(k, None)

    return result


def sanitize_audit_metadata_for_read(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Defense-in-depth read-time sanitizer for legacy or out-of-band audit rows."""
    if metadata is None:
        return None
    preserved: dict[str, Any] = {}
    for key in RESERVED_ENVELOPE_KEYS:
        if key in metadata:
            val = metadata[key]
            if (key == "actor_type" and val in _VALID_ACTOR_TYPES) or (
                key == "outcome" and val in _VALID_OUTCOMES
            ):
                preserved[key] = val
            elif key == "request_id" and isinstance(val, str):
                sanitized_rid = sanitize_request_id(val)
                if sanitized_rid is not None:
                    preserved[key] = sanitized_rid
            elif key == "ai_generated" and isinstance(val, bool):
                preserved[key] = val
    return sanitize_audit_metadata(metadata, reserved=preserved)


def validate_event_type(event_type: str) -> str:
    cleaned = event_type.strip()
    if len(cleaned) > 80 or not _EVENT_TYPE_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid audit event_type: {event_type!r}")
    return cleaned


def validate_resource_type(resource_type: str) -> str:
    cleaned = resource_type.strip()
    if not _RESOURCE_TYPE_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid audit resource_type: {resource_type!r}")
    return cleaned


def resolve_audit_envelope(row: AuditEvent) -> tuple[ActorType, AuditOutcome, str | None]:
    """Derive standardized ``(actor_type, outcome, request_id)`` for new and legacy rows."""
    meta = row.metadata_json or {}
    raw_actor_type = meta.get("actor_type")
    if isinstance(raw_actor_type, str) and raw_actor_type in _VALID_ACTOR_TYPES:
        actor_type: ActorType = raw_actor_type  # type: ignore[assignment]
    elif row.actor_id is not None:
        actor_type = "user"
    elif row.event_type == "auth.login_failed":
        actor_type = "anonymous"
    else:
        actor_type = "system"

    raw_outcome = meta.get("outcome")
    if isinstance(raw_outcome, str) and raw_outcome in _VALID_OUTCOMES:
        outcome: AuditOutcome = raw_outcome  # type: ignore[assignment]
    elif row.event_type in {"auth.login_failed", "job.failed", "job.retry_scheduled"}:
        outcome = "failed"
    elif row.event_type in {"security.access_denied", "security.csrf_failed"}:
        outcome = "denied"
    else:
        outcome = "succeeded"

    raw_req_id = meta.get("request_id")
    request_id = sanitize_request_id(raw_req_id) if isinstance(raw_req_id, str) else None
    return actor_type, outcome, request_id


def record_audit_event(
    db: Session,
    *,
    event_type: str,
    resource_type: str,
    workspace_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    actor_type: ActorType | None = None,
    outcome: AuditOutcome = "succeeded",
    request_id: str | None = None,
    ai_generated: bool = False,
    resource_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append a sanitized, bounded audit event within the caller's transaction.

    Never commits on the caller's session so audit entries roll back atomically
    whenever the surrounding mutation transaction fails.
    """
    validated_event_type = validate_event_type(event_type)
    validated_resource_type = validate_resource_type(resource_type)
    if outcome not in _VALID_OUTCOMES:
        raise ValueError(f"Invalid audit outcome: {outcome!r}")

    resolved_actor_type: ActorType
    if actor_type is not None:
        if actor_type not in _VALID_ACTOR_TYPES:
            raise ValueError(f"Invalid audit actor_type: {actor_type!r}")
        resolved_actor_type = actor_type
    else:
        resolved_actor_type = "user" if actor_id is not None else "system"

    resolved_request_id = (
        sanitize_request_id(request_id) if request_id is not None else get_audit_request_id()
    )
    reserved: dict[str, Any] = {
        "actor_type": resolved_actor_type,
        "outcome": outcome,
    }
    if resolved_request_id is not None:
        reserved["request_id"] = resolved_request_id
    if ai_generated:
        reserved["ai_generated"] = True

    sanitized_meta = sanitize_audit_metadata(metadata, reserved=reserved)
    event = AuditEvent(
        workspace_id=workspace_id,
        actor_id=actor_id,
        event_type=validated_event_type,
        resource_type=validated_resource_type,
        resource_id=resource_id,
        ip_address=sanitize_ip_address(ip_address),
        metadata_json=sanitized_meta,
    )
    db.add(event)
    return event


def record_security_audit_event(
    db: Session,
    *,
    event_type: str,
    resource_type: str,
    rate_limit_key: str,
    workspace_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    actor_type: ActorType | None = None,
    outcome: AuditOutcome = "denied",
    resource_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Persist a flood-bounded denial/failure audit event without pool deadlock.

    Transaction/session lifecycle (AUD-4C-02):
    - **Clean read-only session (normal auth/authz path):** Reuses the caller's
      existing ``db`` connection directly and commits only the audit event.
      This avoids acquiring a second connection from the same pool, eliminating
      self-deadlock under concurrent 403 responses.
    - **Dirty or nested-transaction session:** Never commits or rolls back the
      caller's session. Uses a short-lived unpooled ``NullPool`` connection to
      avoid touching either pending domain writes or the exhausted main pool.

    Audit persistence errors are caught and logged by exception type only so
    logging failures never convert a 403/401 response into HTTP 500.
    """
    allowed, _retry_after = _security_audit_limiter.check_and_record(rate_limit_key)
    if not allowed:
        return

    try:
        bind = db.get_bind()
        if isinstance(bind, Connection):
            engine: Engine | None = bind.engine
        elif isinstance(bind, Engine):
            engine = bind
        else:
            return
        if engine is None:
            return

        if _session_is_clean_for_audit_commit(db):
            try:
                record_audit_event(
                    db,
                    event_type=event_type,
                    resource_type=resource_type,
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    actor_type=actor_type,
                    outcome=outcome,
                    resource_id=resource_id,
                    ip_address=ip_address,
                    metadata=metadata,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            return

        fallback_engine = create_engine(
            engine.url,
            poolclass=NullPool,
            connect_args={"connect_timeout": _FALLBACK_CONNECT_TIMEOUT_S},
        )
        try:
            with Session(bind=fallback_engine, autoflush=False, autocommit=False) as audit_db:
                record_audit_event(
                    audit_db,
                    event_type=event_type,
                    resource_type=resource_type,
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    actor_type=actor_type,
                    outcome=outcome,
                    resource_id=resource_id,
                    ip_address=ip_address,
                    metadata=metadata,
                )
                audit_db.commit()
        finally:
            fallback_engine.dispose()
    except Exception as exc:
        logger.warning("Failed to record security audit event (%s).", type(exc).__name__)
