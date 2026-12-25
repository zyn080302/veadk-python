"""Exercise the deployed example's database choice and durable identity scope."""

import asyncio
import os
import time
import uuid

import httpx
import pytest


def configure(monkeypatch, tmp_path):
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("AIOPS_STATE_DIR", str(tmp_path))
    for name in tuple(os.environ):
        if name.startswith(("DATABASE_POSTGRESQL_", "AIOPS_DATABASE_POSTGRESQL_")):
            monkeypatch.delenv(name)


@pytest.mark.parametrize("backend", ["unknown", "postgresql"])
def test_storage_selection_does_not_silently_fall_back(monkeypatch, tmp_path, backend):
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", backend)
    from examples.codex_ops_assistant.harness_app import create_app

    with pytest.raises(ValueError):
        create_app()
    assert not (tmp_path / "sessions.db").exists()


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["socket", "tls"])
async def test_postgresql_history_survives_app_recreation_and_is_isolated(
    monkeypatch, tmp_path, transport
):
    from sqlalchemy.engine import make_url

    variable = (
        "VEADK_TEST_POSTGRES_TLS_URL"
        if transport == "tls"
        else "VEADK_TEST_POSTGRES_URL"
    )
    configured = os.getenv(variable)
    if not configured:
        pytest.skip(variable + " is required")
    url = make_url(configured)
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "postgresql")
    monkeypatch.setenv(
        "DATABASE_POSTGRESQL_HOST", url.query.get("host") or url.host or ""
    )
    monkeypatch.setenv("DATABASE_POSTGRESQL_PORT", str(url.port or 5432))
    monkeypatch.setenv("DATABASE_POSTGRESQL_USER", url.username or "")
    monkeypatch.setenv("DATABASE_POSTGRESQL_PASSWORD", url.password or "fixture")
    monkeypatch.setenv("DATABASE_POSTGRESQL_DATABASE", url.database or "")
    monkeypatch.setenv("DATABASE_POSTGRESQL_SCHEMA", "aiops_" + uuid.uuid4().hex)
    monkeypatch.setenv(
        "DATABASE_POSTGRESQL_SSLMODE", "require" if transport == "tls" else "disable"
    )
    from examples.codex_ops_assistant.harness_app import create_app

    for number in (1, 2):
        app = create_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://fixture",
                timeout=10,
            ) as client:
                root = "/apps/storage_fixture/users/user_a/sessions"
                if number == 1:
                    created = await client.post(
                        root,
                        json={
                            "id": "persist",
                            "state": {
                                "known_fact": "CPU 94%; SQL profile not provided"
                            },
                        },
                    )
                    assert created.status_code == 200
                restored = await client.get(root + "/persist")
                assert restored.status_code == 200
                assert (
                    restored.json()["state"]["known_fact"]
                    == "CPU 94%; SQL profile not provided"
                )
                for path in [
                    "/apps/storage_fixture/users/user_b/sessions",
                    "/apps/other_app/users/user_a/sessions",
                ]:
                    result = await client.get(path + "/persist")
                    assert result.status_code == 404
    assert not (tmp_path / "sessions.db").exists()


def configure_postgresql(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "postgresql")
    for name, value in {
        "HOST": "127.0.0.1",
        "USER": "fixture",
        "PASSWORD": "fixture_only",
        "DATABASE": "fixture",
        "SCHEMA": "aiops_fixture",
    }.items():
        monkeypatch.setenv("DATABASE_POSTGRESQL_" + name, value)


@pytest.mark.parametrize(
    "name,value",
    [
        ("PORT", "0"),
        ("PORT", "65536"),
        ("PORT", "nonnumeric"),
        ("SCHEMA", "public"),
        ("SCHEMA", 'aiops_x";--'),
        ("SSLMODE", "disable"),
        ("SSLMODE", "unknown"),
    ],
)
def test_storage_rejects_invalid_configuration(monkeypatch, tmp_path, name, value):
    from examples.codex_ops_assistant.session_storage import create_memory

    configure_postgresql(monkeypatch, tmp_path)
    monkeypatch.setenv("DATABASE_POSTGRESQL_" + name, value)
    with pytest.raises(ValueError):
        create_memory()
    assert not (tmp_path / "sessions.db").exists()


@pytest.mark.asyncio
async def test_postgresql_real_connection_timeout_has_safe_error(monkeypatch, tmp_path):
    from examples.codex_ops_assistant.session_storage import (
        create_memory,
        storage_lifespan,
    )

    configure_postgresql(monkeypatch, tmp_path)
    connections = []
    accepted = asyncio.Event()

    async def blackhole(reader, writer):
        connections.append(writer)
        accepted.set()
        await reader.read()

    server = await asyncio.start_server(blackhole, "127.0.0.1", 0)
    monkeypatch.setenv(
        "DATABASE_POSTGRESQL_PORT", str(server.sockets[0].getsockname()[1])
    )
    monkeypatch.setenv("DATABASE_POSTGRESQL_SSLMODE", "require")
    memory, schema = create_memory()
    started = time.monotonic()
    try:
        with pytest.raises(
            RuntimeError,
            match=r"^AI OPS PostgreSQL initialization failed "
            r"\[phase=connect; category=timeout; sqlstate=none\]$",
        ):
            async with storage_lifespan(memory, schema):
                pytest.fail(
                    "A connection that never responds cannot initialize storage"
                )
        assert accepted.is_set()
        assert 4 <= time.monotonic() - started < 10
        assert str(memory.session_service.db_engine.url) == "postgresql+asyncpg://"
    finally:
        server.close()
        # Python 3.12 waits for accepted transports too. Close them before
        # waiting for the listening server, including a stalled TLS handshake.
        for writer in connections:
            writer.close()
        async with asyncio.timeout(5):
            for writer in connections:
                await writer.wait_closed()
            await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,category,sqlstate",
    [
        ("permission", "permission_denied", "42501"),
        ("authentication", "authentication_failed", "28P01"),
        ("database", "database_missing", "3D000"),
        ("certificate", "tls_certificate", "none"),
    ],
)
async def test_postgresql_real_tls_failure_is_classified(
    monkeypatch, tmp_path, failure, category, sqlstate
):
    from sqlalchemy.engine import make_url

    from examples.codex_ops_assistant.session_storage import (
        create_memory,
        storage_lifespan,
    )

    configured = os.getenv("VEADK_TEST_POSTGRES_TLS_URL")
    if not configured:
        pytest.skip("VEADK_TEST_POSTGRES_TLS_URL is required")
    url = make_url(configured)
    configure_postgresql(monkeypatch, tmp_path)
    for name, value in {
        "HOST": url.host,
        "PORT": str(url.port),
        "USER": "aiops_restricted" if failure == "permission" else url.username,
        "PASSWORD": "incorrect_fixture"
        if failure == "authentication"
        else url.password,
        "DATABASE": "missing_fixture_database"
        if failure == "database"
        else url.database,
        "SSLMODE": "verify-full" if failure == "certificate" else "require",
        "SCHEMA": "aiops_" + uuid.uuid4().hex,
    }.items():
        monkeypatch.setenv("DATABASE_POSTGRESQL_" + name, value)
    memory, schema = create_memory()
    phase = "create_schema" if failure == "permission" else "connect"
    expected = (
        "AI OPS PostgreSQL initialization failed "
        f"[phase={phase}; category={category}; sqlstate={sqlstate}]"
    )
    with pytest.raises(RuntimeError) as caught:
        async with storage_lifespan(memory, schema):
            pytest.fail("The failing database configuration must not start")
    assert str(caught.value) == expected
    assert caught.value.__suppress_context__
    assert not (tmp_path / "sessions.db").exists()


@pytest.mark.asyncio
async def test_postgresql_tls_connection_and_schema_separation(monkeypatch, tmp_path):
    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    from examples.codex_ops_assistant.session_storage import (
        create_memory,
        storage_lifespan,
    )

    configured = os.getenv("VEADK_TEST_POSTGRES_TLS_URL")
    if not configured:
        pytest.skip("VEADK_TEST_POSTGRES_TLS_URL is required")
    url = make_url(configured)
    configure_postgresql(monkeypatch, tmp_path)
    for name, value in {
        "HOST": url.host,
        "PORT": str(url.port),
        "USER": url.username,
        "PASSWORD": url.password,
        "DATABASE": url.database,
        "SSLMODE": "require",
    }.items():
        monkeypatch.setenv("DATABASE_POSTGRESQL_" + name, value)
    original_schema = "aiops_" + uuid.uuid4().hex
    other_schema = "aiops_" + uuid.uuid4().hex
    for index, selected in enumerate([original_schema, other_schema, original_schema]):
        monkeypatch.setenv("DATABASE_POSTGRESQL_SCHEMA", selected)
        memory, schema = create_memory()
        async with storage_lifespan(memory, schema):
            service = memory.session_service
            async with service.db_engine.connect() as connection:
                assert (
                    await connection.scalar(
                        text("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
                    )
                    is True
                )
                assert (
                    await connection.scalar(text("SELECT current_schema()")) == schema
                )
            scope = {"app_name": "fixture", "user_id": "user", "session_id": "persist"}
            if index == 0:
                await service.create_session(**scope, state={"fact": "retained"})
            restored = await service.get_session(**scope)
            if index == 1:
                assert restored is None
            else:
                assert restored.state["fact"] == "retained"


@pytest.mark.asyncio
@pytest.mark.parametrize("primary", ["startup", "cancel", "none"])
async def test_storage_cleanup_does_not_replace_primary_failure(
    monkeypatch, tmp_path, primary
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from sqlalchemy.exc import DBAPIError
    from asyncpg import InsufficientPrivilegeError

    from examples.codex_ops_assistant.session_storage import (
        create_memory,
        storage_lifespan,
    )

    configure_postgresql(monkeypatch, tmp_path)
    memory, schema = create_memory()

    @asynccontextmanager
    async def fail_begin():
        if primary == "cancel":
            raise asyncio.CancelledError()
        raise DBAPIError(
            "synthetic_private_sql",
            {},
            InsufficientPrivilegeError("synthetic_private_data"),
        )
        yield  # pragma: no cover

    async def fail_close():
        raise ValueError("synthetic_private_cleanup")

    monkeypatch.setattr(
        memory.session_service, "db_engine", SimpleNamespace(begin=fail_begin)
    )
    monkeypatch.setattr(memory.session_service, "close", fail_close)
    expected_type = asyncio.CancelledError if primary == "cancel" else RuntimeError
    with pytest.raises(expected_type) as caught:
        async with storage_lifespan(memory, None if primary == "none" else schema):
            pass
    if primary == "startup":
        assert str(caught.value) == (
            "AI OPS PostgreSQL initialization failed "
            "[phase=connect; category=permission_denied; sqlstate=42501]"
        )
    elif primary == "none":
        assert str(caught.value) == (
            "AI OPS session storage cleanup failed "
            "[phase=close; category=unknown; sqlstate=none]"
        )
    import traceback

    rendered = "".join(traceback.format_exception(caught.value))
    assert "synthetic_private_data" not in rendered
    assert "synthetic_private_cleanup" not in rendered
    assert "synthetic_private_sql" not in rendered


def configure_alias(monkeypatch, tmp_path, keep_legacy=False):
    configure_postgresql(monkeypatch, tmp_path)
    for name, value in tuple(os.environ.items()):
        if name.startswith("DATABASE_POSTGRESQL_"):
            monkeypatch.setenv("AIOPS_" + name, value)
            if not keep_legacy:
                monkeypatch.delenv(name)


def schema_fixture_memory(monkeypatch, tmp_path, mixed_case=False):
    from sqlalchemy.engine import make_url

    from examples.codex_ops_assistant.session_storage import create_memory

    configured = os.getenv("VEADK_TEST_POSTGRES_TLS_URL")
    if not configured:
        pytest.skip("VEADK_TEST_POSTGRES_TLS_URL is required")
    url = make_url(configured)
    configure_alias(monkeypatch, tmp_path)
    for field, value in {
        "HOST": "localhost",
        "PORT": str(url.port),
        "USER": url.username,
        "PASSWORD": url.password,
        "DATABASE": url.database,
        "SCHEMA": "aiops_" + ("Mixed_" if mixed_case else "") + uuid.uuid4().hex,
        "SSLMODE": "verify-full",
    }.items():
        monkeypatch.setenv("AIOPS_DATABASE_POSTGRESQL_" + field, value)
    return create_memory()


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["absent", "public", "other"])
async def test_pg_schema_startup_setting_override(monkeypatch, tmp_path, override):
    from sqlalchemy import event, text

    from examples.codex_ops_assistant.session_storage import storage_lifespan

    memory, schema = schema_fixture_memory(monkeypatch, tmp_path)
    service = memory.session_service

    @event.listens_for(service.db_engine.sync_engine, "do_connect")
    def changed_startup_setting(dialect, record, args, kwargs):
        # Reproduce a missing/replaced setting on the real driver boundary.
        # This is a mechanism fixture, not proof of the cloud fault's origin.
        settings = dict(kwargs["server_settings"])
        if override == "absent":
            settings.pop("search_path")
        else:
            settings["search_path"] = "public" if override == "public" else "pg_catalog"
        kwargs["server_settings"] = settings

    async with storage_lifespan(memory, schema):
        async with service.db_engine.connect() as connection:
            assert await connection.scalar(text("SELECT current_schema()")) == schema
            assert await connection.scalar(text("SHOW search_path")) == f'"{schema}"'
            assert await connection.scalar(
                text("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
            )
        scope = {"app_name": "schema_fixture", "user_id": "a", "session_id": "same"}
        await service.create_session(**scope, state={"fact": "persisted"})
        assert (await service.get_session(**scope)).state["fact"] == "persisted"
        assert await service.get_session(**dict(scope, user_id="b")) is None
    assert service.db_engine.pool.checkedout() == 0
    assert not (tmp_path / "sessions.db").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_pg_schema_each_transaction_and_pool_connection(
    monkeypatch, tmp_path, end
):
    from contextlib import AsyncExitStack

    from sqlalchemy import text

    from examples.codex_ops_assistant.session_storage import storage_lifespan

    memory, schema = schema_fixture_memory(monkeypatch, tmp_path)
    engine = memory.session_service.db_engine
    async with storage_lifespan(memory, schema):
        async with engine.connect() as connection:
            # Persist an incorrect session default, as a pooler/session reset can.
            await connection.execute(text("SET SESSION search_path TO public"))
            await connection.commit()
            assert await connection.scalar(text("SELECT current_schema()")) == schema
            await connection.execute(text("SET LOCAL search_path TO public"))
            await getattr(connection, end)()
            assert await connection.scalar(text("SELECT current_schema()")) == schema
        # Hold all five connections at once; a first-connection-only fix fails.
        async with AsyncExitStack() as stack:
            connections = [
                await stack.enter_async_context(engine.connect()) for _ in range(5)
            ]
            pids = set()
            for connection in connections:
                assert (
                    await connection.scalar(text("SELECT current_schema()")) == schema
                )
                pids.add(await connection.scalar(text("SELECT pg_backend_pid()")))
                await connection.execute(text("SET SESSION search_path TO public"))
                await connection.commit()
            assert len(pids) == 5
        # Pool checkout must not retain the previous session's namespace.
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT current_schema()")) == schema
    assert engine.pool.checkedout() == 0


@pytest.mark.asyncio
async def test_pg_schema_preserves_case(monkeypatch, tmp_path):
    from sqlalchemy import text

    from examples.codex_ops_assistant.session_storage import storage_lifespan

    memory, schema = schema_fixture_memory(monkeypatch, tmp_path, mixed_case=True)
    async with storage_lifespan(memory, schema):
        service = memory.session_service
        await service.create_session(app_name="fixture", user_id="a", session_id="same")
        async with service.db_engine.connect() as connection:
            assert await connection.scalar(text("SELECT current_schema()")) == schema
            assert await connection.scalar(text("SELECT count(*) FROM sessions")) == 1


@pytest.mark.asyncio
async def test_pg_schema_missing_namespace_never_reads_public(monkeypatch, tmp_path):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from examples.codex_ops_assistant.session_storage import storage_lifespan

    memory, schema = schema_fixture_memory(monkeypatch, tmp_path)
    engine = memory.session_service.db_engine
    table = "schema_sentinel_" + uuid.uuid4().hex
    async with storage_lifespan(memory, schema):
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE TABLE public.{table} (id integer)"))
            await connection.execute(text(f"INSERT INTO public.{table} VALUES (7)"))
            await connection.execute(text("SET SESSION search_path TO public"))
            await connection.execute(text(f'DROP SCHEMA "{schema}"'))
        async with engine.connect() as connection:
            with pytest.raises(DBAPIError):
                await connection.scalar(text(f"SELECT id FROM {table}"))
            await connection.rollback()
            await connection.execute(text(f"DROP TABLE public.{table}"))
            await connection.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "cancel", "sql_error"])
async def test_pg_schema_selection_failure_is_bounded(monkeypatch, tmp_path, failure):
    from sqlalchemy import event, text

    from examples.codex_ops_assistant import session_storage as storage

    memory, schema = schema_fixture_memory(monkeypatch, tmp_path)
    engine = memory.session_service.db_engine
    reached = asyncio.Event()
    if failure == "timeout":
        monkeypatch.setattr(storage, "STARTUP_TIMEOUT_SECONDS", 0.5)

    @event.listens_for(engine.sync_engine, "before_cursor_execute", retval=True)
    def fail_selection(connection, cursor, statement, parameters, context, many):
        if "set_config" in statement and "search_path" in statement:
            reached.set()
            # Retain the bind so this reaches PostgreSQL, including cancellation.
            statement = (
                "SELECT CAST('invalid_fixture' AS integer) WHERE $1::text IS NOT NULL"
                if failure == "sql_error"
                else "SELECT pg_sleep(30) WHERE $1::text IS NOT NULL"
            )
        return statement, parameters

    async def start():
        async with storage.storage_lifespan(memory, schema):
            pytest.fail("A failed schema selection must not start the application")

    started = time.monotonic()
    task = asyncio.create_task(start())
    try:
        if failure == "cancel":
            async with asyncio.timeout(2):
                await reached.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            category = (
                "timeout; sqlstate=none"
                if failure == "timeout"
                else "database_error; sqlstate=22P02"
            )
            with pytest.raises(RuntimeError, match="category=" + category):
                await task
        assert reached.is_set()
        assert time.monotonic() - started < 5
        assert engine.pool.checkedout() == 0
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        event.remove(engine.sync_engine, "before_cursor_execute", fail_selection)
    # A failed/cancelled initialization does not poison a later application.
    async with storage.storage_lifespan(memory, schema):
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT current_schema()")) == schema


@pytest.mark.parametrize("field", ["HOST", "USER", "PASSWORD", "DATABASE", "SCHEMA"])
@pytest.mark.parametrize("missing", [True, False], ids=["missing", "empty"])
def test_pg_alias_never_borrows_legacy_fields(monkeypatch, tmp_path, field, missing):
    from examples.codex_ops_assistant.session_storage import create_memory

    configure_alias(monkeypatch, tmp_path, keep_legacy=True)
    name = "AIOPS_DATABASE_POSTGRESQL_" + field
    if missing:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, "")
    with pytest.raises(ValueError) as error:
        create_memory()
    assert name in str(error.value)
    assert "fixture_only" not in str(error.value)
    assert not (tmp_path / "sessions.db").exists()


@pytest.mark.parametrize("backend", [None, "local", "sqlite", "unknown"])
def test_pg_alias_requires_explicit_postgresql(monkeypatch, tmp_path, backend):
    from examples.codex_ops_assistant.session_storage import create_memory

    configure_alias(monkeypatch, tmp_path)
    if backend is None:
        monkeypatch.delenv("SHORT_TERM_MEMORY_TYPE")
    else:
        monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", backend)
    with pytest.raises(ValueError):
        create_memory()
    assert not (tmp_path / "sessions.db").exists()


def test_pg_alias_unknown_field_selects_dedicated_group(monkeypatch, tmp_path):
    from examples.codex_ops_assistant.session_storage import create_memory

    configure_postgresql(monkeypatch, tmp_path)
    monkeypatch.setenv("AIOPS_DATABASE_POSTGRESQL_HSOT", "")
    with pytest.raises(ValueError, match="AIOPS_DATABASE_POSTGRESQL_HOST"):
        create_memory()


@pytest.mark.parametrize(
    "field", ["HOST", "USER", "PASSWORD", "DATABASE", "SCHEMA", "PORT", "SSLMODE"]
)
def test_pg_alias_rejects_conflicting_legacy_values(monkeypatch, tmp_path, field):
    from examples.codex_ops_assistant.session_storage import create_memory

    configure_alias(monkeypatch, tmp_path, keep_legacy=True)
    monkeypatch.setenv("DATABASE_POSTGRESQL_" + field, "synthetic_conflict")
    with pytest.raises(ValueError) as error:
        create_memory()
    assert field in str(error.value)
    assert "synthetic_conflict" not in str(error.value)
    assert "fixture_only" not in str(error.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("PORT", "0"),
        ("PORT", "65536"),
        ("PORT", "NaN"),
        ("SCHEMA", "public"),
        ("SSLMODE", "disable"),
        ("SSLMODE", "unknown"),
    ],
)
def test_pg_alias_validation_matches_legacy(monkeypatch, tmp_path, field, value):
    from examples.codex_ops_assistant.session_storage import create_memory

    configure_alias(monkeypatch, tmp_path)
    monkeypatch.setenv("AIOPS_DATABASE_POSTGRESQL_" + field, value)
    with pytest.raises(ValueError):
        create_memory()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "dedicated", "identical"])
async def test_pg_alias_effective_driver_defaults(monkeypatch, tmp_path, mode):
    from sqlalchemy import event

    from examples.codex_ops_assistant.session_storage import (
        create_memory,
        storage_lifespan,
    )

    if mode == "legacy":
        configure_postgresql(monkeypatch, tmp_path)
    else:
        configure_alias(monkeypatch, tmp_path, keep_legacy=mode == "identical")
        if mode == "identical":
            monkeypatch.setenv("DATABASE_POSTGRESQL_PORT", "5432")
            monkeypatch.setenv("DATABASE_POSTGRESQL_SSLMODE", "verify-full")
    memory, schema = create_memory()
    sent = {}

    @event.listens_for(memory.session_service.db_engine.sync_engine, "do_connect")
    def capture(dialect, record, args, kwargs):
        sent.update(kwargs)
        raise RuntimeError("synthetic_stop_before_io")

    async with storage_lifespan(memory, None):
        with pytest.raises(RuntimeError, match="synthetic_stop_before_io"):
            async with memory.session_service.db_engine.connect():
                pass
    assert schema == "aiops_fixture"
    assert sent == {
        "host": "127.0.0.1",
        "user": "fixture",
        "password": "fixture_only",
        "database": "fixture",
        "port": 5432,
        "ssl": "verify-full",
        "timeout": 5,
        "command_timeout": 10,
        "server_settings": {
            "search_path": "aiops_fixture",
            "statement_timeout": "10000",
            "lock_timeout": "5000",
        },
    }


@pytest.mark.asyncio
async def test_pg_alias_platform_stripped_tls_history(monkeypatch, tmp_path):
    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    from examples.codex_ops_assistant.harness_app import create_app

    configured = os.getenv("VEADK_TEST_POSTGRES_TLS_URL")
    if not configured:
        pytest.skip("VEADK_TEST_POSTGRES_TLS_URL is required")
    url = make_url(configured)
    configure_alias(monkeypatch, tmp_path)
    original_schema = "aiops_" + uuid.uuid4().hex
    for field, value in {
        "HOST": "localhost",
        "PORT": str(url.port),
        "USER": url.username,
        "PASSWORD": url.password,
        "DATABASE": url.database,
        "SCHEMA": original_schema,
        "SSLMODE": "verify-full",
    }.items():
        monkeypatch.setenv("AIOPS_DATABASE_POSTGRESQL_" + field, value)
        if field not in {"HOST", "USER", "DATABASE"}:
            monkeypatch.setenv("DATABASE_POSTGRESQL_" + field, value)
    for index in range(3):
        selected = "aiops_" + uuid.uuid4().hex if index == 1 else original_schema
        monkeypatch.setenv("AIOPS_DATABASE_POSTGRESQL_SCHEMA", selected)
        monkeypatch.setenv("DATABASE_POSTGRESQL_SCHEMA", selected)
        app = create_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://fixture",
                timeout=10,
            ) as client:
                path = "/apps/alias_fixture/users/user_a/sessions/persist"
                if index == 0:
                    result = await client.post(
                        path.rsplit("/", 1)[0],
                        json={
                            "id": "persist",
                            "state": {"fact": "reviewed_fact_retained"},
                        },
                    )
                    assert result.status_code == 200
                result = await client.get(path)
                if index == 1:
                    assert result.status_code == 404
                else:
                    assert result.status_code == 200
                    assert result.json()["state"]["fact"] == "reviewed_fact_retained"
                for other in [
                    path.replace("user_a", "user_b"),
                    path.replace("alias_fixture", "other_app"),
                ]:
                    assert (await client.get(other)).status_code == 404
        from examples.codex_ops_assistant.session_storage import (
            create_memory,
            storage_lifespan,
        )

        memory, schema = create_memory()
        async with storage_lifespan(memory, schema):
            async with memory.session_service.db_engine.connect() as conn:
                assert (
                    await conn.scalar(
                        text("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
                    )
                    is True
                )
                assert await conn.scalar(text("SELECT current_schema()")) == selected
    assert not (tmp_path / "sessions.db").exists()


@pytest.mark.parametrize("dedicated", [False, True], ids=["legacy", "dedicated"])
def test_apm_alias_actual_subprocess_resource_and_export(tmp_path, dedicated):
    import json
    from pathlib import Path
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG"}}
    env.update(
        PYTHON_DOTENV_DISABLED="1",
        LITELLM_LOCAL_MODEL_COST_MAP="True",
        MODEL_AGENT_NAME="synthetic-model",
        MODEL_AGENT_API_BASE="http://127.0.0.1:1/v1",
        MODEL_AGENT_API_KEY="synthetic",
        ENABLE_APMPLUS="true",
        OTEL_SERVICE_NAME="platform-service",
        OTEL_RESOURCE_ATTRIBUTES="apmplus.business_carrier=platform,platform.tag=kept",
        OTEL_EXPORTER_OTLP_TIMEOUT="1",
        OTEL_METRIC_EXPORT_INTERVAL="3600000",
        OTEL_BSP_SCHEDULE_DELAY="3600000",
    )
    if dedicated:
        env.update(
            AIOPS_OTEL_SERVICE_NAME="aiops-fixture-service",
            AIOPS_OTEL_RESOURCE_ATTRIBUTES="cloud.account.id=fixture-account,cloud.region=fixture-region,agentkit.runtime.name=aiops-fixture,agentkit.runtime.id=fixture-runtime",
        )
    script = r"""
import sys, os, json, threading
from concurrent.futures import ThreadPoolExecutor
import grpc
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc
from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2, metrics_service_pb2_grpc
seen=[]
class Collector(trace_service_pb2_grpc.TraceServiceServicer):
    def Export(self, request, context):
        for resource in request.resource_spans:
            seen.append({a.key: a.value.string_value for a in resource.resource.attributes})
        return trace_service_pb2.ExportTraceServiceResponse()
class Metrics(metrics_service_pb2_grpc.MetricsServiceServicer):
    def Export(self, request, context):
        return metrics_service_pb2.ExportMetricsServiceResponse()
server=grpc.server(ThreadPoolExecutor(max_workers=2))
trace_service_pb2_grpc.add_TraceServiceServicer_to_server(Collector(),server)
metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(Metrics(),server)
port=server.add_insecure_port('127.0.0.1:0'); server.start()
os.environ['OBSERVABILITY_OPENTELEMETRY_APMPLUS_ENDPOINT']='http://127.0.0.1:'+str(port)
os.environ['OBSERVABILITY_OPENTELEMETRY_APMPLUS_API_KEY']='synthetic'
os.environ['OBSERVABILITY_OPENTELEMETRY_APMPLUS_SERVICE_NAME']='platform-service'
os.environ['OTEL_EXPORTER_OTLP_HEADERS']='x-byteapm-appkey=synthetic'
sys.path.insert(0, sys.argv[1])
from examples.codex_ops_assistant.harness_app import build_agent
agent=build_agent()
from opentelemetry import trace, metrics
provider=trace.get_tracer_provider()
with trace.get_tracer('alias-fixture').start_as_current_span('configured'):
    pass
assert provider.force_flush(timeout_millis=3000)
expected='aiops-fixture-service' if sys.argv[2]=='1' else 'platform-service'
assert provider.resource.attributes['service.name']==expected
assert seen and all(row['service.name']==expected for row in seen)
for row in [dict(provider.resource.attributes), *seen]:
    assert row['apmplus.business_carrier']=='platform' and row['platform.tag']=='kept'
    if sys.argv[2]=='1':
        assert row['cloud.account.id']=='fixture-account'
        assert row['cloud.region']=='fixture-region'
        assert row['agentkit.runtime.name']=='aiops-fixture'
        assert row['agentkit.runtime.id']=='fixture-runtime'
provider.shutdown()
metrics.get_meter_provider().shutdown(timeout_millis=3000)
server.stop(0).wait(3)
print('RESULT '+json.dumps({'resource_and_export':True, 'model_calls':0}))
"""
    source = str(Path(__file__).resolve().parents[3])
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, source, "1" if dedicated else "0"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=25,
    )
    # The child only contains synthetic fixtures; do not copy general SDK logs.
    assert result.returncode == 0, (
        "Telemetry subprocess failed (inspect isolated fixture)"
    )
    rows = [
        json.loads(line[7:])
        for line in result.stdout.splitlines()
        if line.startswith("RESULT ")
    ]
    assert rows == [{"resource_and_export": True, "model_calls": 0}]


@pytest.mark.parametrize(
    "field,value",
    [
        ("SERVICE_NAME", ""),
        ("SERVICE_NAME", "bad\nname"),
        ("RESOURCE_ATTRIBUTES", "bad"),
        ("RESOURCE_ATTRIBUTES", "cloud.region=a,cloud.region=b"),
    ],
)
def test_apm_alias_invalid_configuration_is_atomic(monkeypatch, field, value):
    from examples.codex_ops_assistant import harness_app

    monkeypatch.setenv("OTEL_SERVICE_NAME", "platform-service")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "apmplus.business_carrier=kept")
    monkeypatch.setenv("AIOPS_OTEL_SERVICE_NAME", "valid-service")
    monkeypatch.setenv("AIOPS_OTEL_RESOURCE_ATTRIBUTES", "cloud.region=fixture")
    monkeypatch.setenv("AIOPS_OTEL_" + field, value)
    with pytest.raises(ValueError) as error:
        harness_app.configure_telemetry_environment()
    assert "bad" not in str(error.value)
    assert os.environ["OTEL_SERVICE_NAME"] == "platform-service"
    assert os.environ["OTEL_RESOURCE_ATTRIBUTES"] == "apmplus.business_carrier=kept"
