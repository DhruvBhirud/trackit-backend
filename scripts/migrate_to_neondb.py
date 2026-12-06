"""Copy the entire local TrackIT database (schema + all rows + sequences) to NeonDB.

Usage:
    Set NEON_DATABASE_URL in .env, then run:
    python -m scripts.migrate_to_neondb
"""

import argparse
import asyncio
import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import get_settings
from app.database import normalize_async_database_url
from app.models import Base

BATCH_SIZE = 500


def run_alembic_upgrade(target_url: str) -> None:
    backend_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["DATABASE_URL"] = target_url
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(backend_root),
        env=env,
        check=True,
    )


async def copy_database(
    source_engine: AsyncEngine,
    target_engine: AsyncEngine,
    *,
    truncate: bool = False,
) -> dict[str, tuple[int, int]]:
    tables = list(Base.metadata.sorted_tables)
    is_pg_target = target_engine.dialect.name == "postgresql"

    async with target_engine.begin() as tgt_conn:
        non_empty: list[str] = []
        for table in tables:
            count = int(
                (await tgt_conn.execute(select(func.count()).select_from(table))).scalar_one()
                or 0
            )
            if count > 0:
                non_empty.append(f"{table.name} ({count})")

        if non_empty and not truncate:
            raise RuntimeError(
                "Target database already contains data in: "
                + ", ".join(non_empty)
                + ". Re-run with --truncate to wipe target tables before copying."
            )

        if truncate:
            if is_pg_target:
                quoted = ", ".join(f'"{t.name}"' for t in reversed(tables))
                await tgt_conn.execute(text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))
            else:
                for table in reversed(tables):
                    await tgt_conn.execute(table.delete())

    summary: dict[str, tuple[int, int]] = {}
    async with source_engine.connect() as src_conn:
        for table in tables:
            src_count = int(
                (await src_conn.execute(select(func.count()).select_from(table))).scalar_one()
                or 0
            )
            if src_count == 0:
                summary[table.name] = (0, 0)
                continue

            order_cols = list(table.primary_key.columns)
            stmt = select(table).order_by(*order_cols) if order_cols else select(table)
            result = await src_conn.stream(stmt)

            copied = 0
            async with target_engine.begin() as tgt_conn:
                while True:
                    rows = await result.mappings().fetchmany(BATCH_SIZE)
                    if not rows:
                        break
                    await tgt_conn.execute(table.insert(), [dict(r) for r in rows])
                    copied += len(rows)

                if is_pg_target and "id" in table.c:
                    seq_sql = text(
                        f"SELECT setval("
                        f"pg_get_serial_sequence('\"{table.name}\"', 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM \"{table.name}\"), 1), "
                        f"COALESCE((SELECT MAX(id) IS NOT NULL FROM \"{table.name}\"), false)"
                        f")"
                    )
                    await tgt_conn.execute(seq_sql)

            async with target_engine.connect() as verify_conn:
                tgt_count = int(
                    (
                        await verify_conn.execute(select(func.count()).select_from(table))
                    ).scalar_one()
                    or 0
                )
            summary[table.name] = (src_count, tgt_count)

    return summary


async def main_async(
    source_raw: str,
    target_raw: str,
    *,
    truncate: bool,
    skip_alembic: bool,
) -> int:
    src_url, src_args = normalize_async_database_url(source_raw)
    tgt_url, tgt_args = normalize_async_database_url(target_raw)

    if src_url == tgt_url:
        print("Error: source and target database URLs are identical.", file=sys.stderr)
        return 1

    if not skip_alembic:
        print("1/3 Running Alembic migrations on target database...")
        run_alembic_upgrade(target_raw)

    src_engine = create_async_engine(src_url, connect_args=src_args)
    tgt_engine = create_async_engine(tgt_url, connect_args=tgt_args)

    try:
        print("2/3 Copying tables from local database to target...")
        summary = await copy_database(src_engine, tgt_engine, truncate=truncate)
    finally:
        await src_engine.dispose()
        await tgt_engine.dispose()

    print("\n3/3 Verification:")
    mismatch = False
    for table_name, (src_count, tgt_count) in summary.items():
        status = "OK" if src_count == tgt_count else "MISMATCH"
        if src_count != tgt_count:
            mismatch = True
        print(f"  {table_name:<28} source={src_count:<7} target={tgt_count:<7} [{status}]")

    if mismatch:
        print("\nMigration completed with row count mismatches!", file=sys.stderr)
        return 1

    print("\nMigration to NeonDB completed successfully!")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate all data from local TrackIT Postgres DB to NeonDB."
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Source DATABASE_URL (defaults to DATABASE_URL in .env)",
    )
    parser.add_argument(
        "--target",
        default=None,
        help="Target NeonDB connection string (defaults to NEON_DATABASE_URL in .env)",
    )
    parser.add_argument(
        "--truncate",
        action="store_true",
        help="Truncate target tables before copying (use when re-running migration)",
    )
    parser.add_argument(
        "--skip-alembic",
        action="store_true",
        help="Skip running alembic upgrade head on target before copying",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    settings = get_settings()
    source_url = args.source or settings.database_url
    target_url = (args.target or settings.neon_database_url).strip()
    if not target_url:
        print(
            "Error: NEON_DATABASE_URL is not set in .env (or pass --target).",
            file=sys.stderr,
        )
        return 1

    return asyncio.run(
        main_async(
            source_url,
            target_url,
            truncate=args.truncate,
            skip_alembic=args.skip_alembic,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
