import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.database import normalize_async_database_url
from app.models import Base, Movie, User, WatchHistory
from scripts.migrate_to_neondb import copy_database


def test_normalize_neondb_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "NEON_DATABASE_URL",
        "postgresql://user:pass@ep-cool-123.us-east-2.aws.neon.tech/neondb?sslmode=require",
    )
    s = Settings(_env_file=None)
    assert "neon.tech" in s.neon_database_url
    url, args = normalize_async_database_url(
        "postgresql://user:pass@ep-cool-123.us-east-2.aws.neon.tech/neondb"
        "?sslmode=require&channel_binding=require"
    )
    assert url == "postgresql+asyncpg://user:pass@ep-cool-123.us-east-2.aws.neon.tech/neondb"
    assert args == {"ssl": "require"}

    url2, args2 = normalize_async_database_url(
        "postgres://u:p@localhost:5432/trackit?application_name=trackit"
    )
    assert url2 == "postgresql+asyncpg://u:p@localhost:5432/trackit?application_name=trackit"
    assert args2 == {}

    s_url, s_args = normalize_async_database_url("sqlite+aiosqlite:///:memory:")
    assert s_url == "sqlite+aiosqlite:///:memory:"
    assert s_args == {}


async def test_copy_database_and_truncate() -> None:
    src_engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tgt_engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        async with src_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with tgt_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with src_engine.begin() as conn:
            await conn.execute(
                User.__table__.insert().values(
                    id=1,
                    username="testuser",
                    email="user@example.com",
                    hashed_password="hash",
                )
            )
            await conn.execute(
                Movie.__table__.insert().values(
                    id=10,
                    tmdb_id=278,
                    slug="the-shawshank-redemption",
                    title="The Shawshank Redemption",
                )
            )
            await conn.execute(
                WatchHistory.__table__.insert().values(
                    id=5,
                    user_id=1,
                    item_type="movie",
                    movie_id=10,
                    action="watch",
                )
            )

        summary = await copy_database(src_engine, tgt_engine)
        assert summary["users"] == (1, 1)
        assert summary["movies"] == (1, 1)
        assert summary["watch_history"] == (1, 1)

        with pytest.raises(RuntimeError, match="--truncate"):
            await copy_database(src_engine, tgt_engine, truncate=False)

        summary2 = await copy_database(src_engine, tgt_engine, truncate=True)
        assert summary2["watch_history"] == (1, 1)
    finally:
        await src_engine.dispose()
        await tgt_engine.dispose()


async def test_ensure_runtime_schema_skips_ddl_when_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.database as db_mod

    executed: list[str] = []

    class _FakeConn:
        async def execute(self, stmt, *_args, **_kwargs):
            executed.append(str(stmt))

            class _Res:
                def scalar_one(self):
                    return True

            return _Res()

    class _FakeCtx:
        async def __aenter__(self):
            return _FakeConn()

        async def __aexit__(self, *_args):
            return False

    class _FakeDialect:
        name = "postgresql"

    class _FakeEngine:
        dialect = _FakeDialect()

        def connect(self):
            return _FakeCtx()

        def begin(self):
            raise AssertionError("DDL transaction must not start when schema is ready")

    monkeypatch.setattr(db_mod, "engine", _FakeEngine())
    monkeypatch.setattr(db_mod, "_schema_ensured", False)

    await db_mod.ensure_runtime_schema()
    assert db_mod._schema_ensured is True
    assert len(executed) == 1
    assert "information_schema.columns" in executed[0]

    # When schema is missing, acquire advisory lock then run DDL once
    begin_statements: list[str] = []
    ready_checks = 0

    class _MissingEngine:
        dialect = _FakeDialect()

        def connect(self):
            return _MissingCtx()

        def begin(self):
            return _BeginCtx()

    class _MissingCtx:
        async def __aenter__(self):
            return _MissingConn(is_begin=False)

        async def __aexit__(self, *_args):
            return False

    class _BeginCtx:
        async def __aenter__(self):
            return _MissingConn(is_begin=True)

        async def __aexit__(self, *_args):
            return False

    class _MissingConn:
        def __init__(self, *, is_begin: bool) -> None:
            self.is_begin = is_begin

        async def execute(self, stmt, *_args, **_kwargs):
            nonlocal ready_checks
            sql = str(stmt)
            if self.is_begin:
                begin_statements.append(sql)
            if "information_schema.columns" in sql:
                ready_checks += 1

                class _FalseRes:
                    def scalar_one(self):
                        return False

                return _FalseRes()
            return None

    monkeypatch.setattr(db_mod, "engine", _MissingEngine())
    monkeypatch.setattr(db_mod, "_schema_ensured", False)
    await db_mod.ensure_runtime_schema()
    assert db_mod._schema_ensured is True
    assert ready_checks == 2
    assert "pg_advisory_xact_lock" in begin_statements[0]
    assert len(begin_statements) == 2 + len(db_mod._DDL_STATEMENTS)
