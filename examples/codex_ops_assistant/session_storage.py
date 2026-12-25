"""Select durable AI OPS storage through the installed public ADK interface."""

import asyncio
import os
import re
import socket
import ssl
from contextlib import asynccontextmanager
from pathlib import Path

from asyncpg import PostgresError
from google.adk.sessions import DatabaseSessionService
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError

from veadk.memory.short_term_memory import ShortTermMemory

STARTUP_TIMEOUT_SECONDS = 20
CLOSE_TIMEOUT_SECONDS = 5
CONNECT_TIMEOUT_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 10
POOL_TIMEOUT_SECONDS = 10


class _SchemaSelectionError(RuntimeError):
    """The connection did not select the requested private namespace."""


def _failure_details(error: BaseException) -> str:
    """Inspect a bounded driver chain without rendering exception data."""
    pending = [error]
    seen: set[int] = set()
    category = "unknown"
    while pending and len(seen) < 8:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, PostgresError):
            state = current.sqlstate
            if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state):
                category = {
                    "42501": "permission_denied",
                    "28P01": "authentication_failed",
                    "28000": "authentication_failed",
                    "3D000": "database_missing",
                    "3F000": "schema_missing",
                    "0A000": "unsupported_feature",
                    "22023": "invalid_parameter",
                    "53300": "connection_capacity",
                    "57014": "query_cancelled",
                    "55P03": "lock_unavailable",
                }.get(state, "database_error")
                return f"category={category}; sqlstate={state}"
        # Only fixed labels are emitted, never arbitrary class names or messages.
        if category == "unknown":
            for kind, label in (
                (_SchemaSelectionError, "schema_selection"),
                (ssl.SSLCertVerificationError, "tls_certificate"),
                (ssl.SSLError, "tls_error"),
                (TimeoutError, "timeout"),
                (PoolTimeoutError, "pool_timeout"),
                (socket.gaierror, "name_resolution"),
                (ConnectionRefusedError, "connection_refused"),
                (ConnectionError, "connection_error"),
                (OSError, "io_error"),
            ):
                if isinstance(current, kind):
                    category = label
                    break
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        elif not current.__suppress_context__ and current.__context__ is not None:
            pending.append(current.__context__)
        if isinstance(current, DBAPIError) and isinstance(current.orig, BaseException):
            pending.append(current.orig)
    return f"category={category}; sqlstate=none"


def create_memory() -> tuple[ShortTermMemory, str | None]:
    """Select one complete PG group; never mix dedicated and legacy fields.

    Any AIOPS_DATABASE_POSTGRESQL_* variable selects the dedicated group and
    requires SHORT_TERM_MEMORY_TYPE=postgresql. HOST, USER, PASSWORD, DATABASE
    and SCHEMA are mandatory; PORT defaults to 5432 and SSLMODE to verify-full.
    Existing legacy fields must match the dedicated group's effective values.
    With no dedicated variables, legacy configuration remains unchanged.
    """
    backend = os.getenv("SHORT_TERM_MEMORY_TYPE", "local")
    legacy_prefix = "DATABASE_POSTGRESQL_"
    prefix = "AIOPS_" + legacy_prefix
    dedicated = any(name.startswith(prefix) for name in os.environ)
    if dedicated and backend != "postgresql":
        raise ValueError(
            "AI OPS dedicated PostgreSQL requires SHORT_TERM_MEMORY_TYPE=postgresql"
        )
    if not dedicated:
        prefix = legacy_prefix
    if backend in {"local", "sqlite"}:
        directory = Path(os.getenv("AIOPS_STATE_DIR", ".aiops-state")).resolve()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        return ShortTermMemory(
            backend="sqlite", local_database_path=str(directory / "sessions.db")
        ), None
    if backend != "postgresql":
        raise ValueError("Unsupported AI OPS session storage backend")

    selected = {}
    required = ("HOST", "USER", "PASSWORD", "DATABASE")
    if dedicated:
        required += ("SCHEMA",)
    for parameter in required:
        name = prefix + parameter
        value = os.getenv(name)
        if not value:
            raise ValueError("Missing AI OPS session storage configuration: " + name)
        selected[parameter] = value
    selected.update(
        PORT=os.getenv(prefix + "PORT", "5432"),
        SCHEMA=os.getenv(prefix + "SCHEMA", ""),
        SSLMODE=os.getenv(prefix + "SSLMODE", "verify-full"),
    )
    if dedicated:
        for parameter, value in selected.items():
            legacy = os.getenv(legacy_prefix + parameter)
            if legacy is not None and legacy != value:
                raise ValueError(
                    "Conflicting AI OPS PostgreSQL configuration: " + parameter
                )
    connect_args: dict[str, object] = {
        parameter.lower(): selected[parameter]
        for parameter in ("HOST", "USER", "PASSWORD", "DATABASE")
    }
    host = str(connect_args["host"])
    port = selected["PORT"]
    if host.count(":") == 1:
        host, port = host.rsplit(":", 1)
    if (
        not host
        or not port.isascii()
        or not port.isdecimal()
        or not 1 <= int(port) <= 65535
    ):
        raise ValueError("Invalid AI OPS PostgreSQL host or port configuration")
    schema = selected["SCHEMA"]
    # Keep a separate namespace: ADK must never inspect or migrate r8's tables.
    if not re.fullmatch(r"aiops_[A-Za-z0-9_]{1,57}", schema):
        raise ValueError("AI OPS PostgreSQL requires a dedicated aiops_ schema")
    ssl_mode = selected["SSLMODE"]
    if ssl_mode not in {"verify-full", "verify-ca", "require", "disable"}:
        raise ValueError("Invalid AI OPS PostgreSQL TLS mode")
    if ssl_mode == "disable" and not host.startswith("/"):
        raise ValueError("AI OPS PostgreSQL TCP connections require TLS")
    connect_args.update(
        host=host,
        port=int(port),
        ssl=ssl_mode,
        timeout=CONNECT_TIMEOUT_SECONDS,
        command_timeout=COMMAND_TIMEOUT_SECONDS,
        server_settings={
            "search_path": schema,
            "statement_timeout": "10000",
            "lock_timeout": "5000",
        },
    )
    # Credentials remain driver parameters, never a URL or exception message.
    memory = ShortTermMemory(
        db_url="postgresql+asyncpg://",
        db_kwargs={
            "connect_args": connect_args,
            "hide_parameters": True,
            "pool_timeout": POOL_TIMEOUT_SECONDS,
            "pool_size": 5,
            "max_overflow": 0,
        },
    )

    @event.listens_for(memory.session_service.db_engine.sync_engine, "begin")
    def select_schema(connection):
        # Startup parameters can be replaced by a gateway or a pooled session.
        # Select the namespace on the actual transaction's connection, including
        # new transactions on reused connections. LOCAL cannot leak to the next
        # transaction; quoting also preserves case. Do not add a public fallback.
        connection.execute(
            text("SELECT set_config('search_path', :schema, true)"),
            {"schema": f'"{schema}"'},
        )

    return memory, schema


@asynccontextmanager
async def storage_lifespan(memory: ShortTermMemory, schema: str | None):
    """Initialize only our schema and close pooled connections within bounds."""
    service = memory.session_service
    if not isinstance(service, DatabaseSessionService):
        raise TypeError("AI OPS requires a durable database session service")
    primary_error: BaseException | None = None
    try:
        if schema is not None:
            phase = "connect"
            try:

                async def initialize():
                    nonlocal phase
                    async with service.db_engine.begin() as connection:
                        phase = "create_schema"
                        await connection.execute(
                            text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
                        )
                        phase = "verify_schema"
                        actual = await connection.scalar(
                            text("SELECT current_schema()")
                        )
                        if actual != schema:
                            raise _SchemaSelectionError()
                        phase = "commit_schema"

                await asyncio.wait_for(initialize(), STARTUP_TIMEOUT_SECONDS)
            except Exception as error:
                # Driver errors can carry credentials or private connection data.
                raise RuntimeError(
                    "AI OPS PostgreSQL initialization failed "
                    f"[phase={phase}; {_failure_details(error)}]"
                ) from None
        yield
    except BaseException as error:
        primary_error = error
        raise
    finally:
        try:
            await asyncio.wait_for(service.close(), CLOSE_TIMEOUT_SECONDS)
        except Exception as error:
            message = (
                "AI OPS session storage cleanup failed "
                f"[phase=close; {_failure_details(error)}]"
            )
            if primary_error is None:
                raise RuntimeError(message) from None
            # Preserve the startup failure or cancellation when cleanup also fails.
            primary_error.add_note(message)
