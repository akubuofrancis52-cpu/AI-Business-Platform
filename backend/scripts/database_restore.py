#!/usr/bin/env python3
"""Explicitly gated restore utility. Always takes a safety backup first."""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

from database_backup import (
    create_backup,
    _pg_common_args,
    _pg_environment,
    _sha256,
    _sqlite_source_path,
)


def restore(backup_file: Path, *, apply: bool, confirmed_database: str):
    backup_file = backup_file.expanduser().resolve()
    if not backup_file.is_file():
        raise RuntimeError("Backup file does not exist.")
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    raw_url = os.environ.get("DATABASE_URL", "").strip()
    if not raw_url:
        raise RuntimeError("DATABASE_URL is not configured.")
    url = make_url(raw_url)
    database_identity = (
        Path(url.database).name
        if url.get_backend_name() == "sqlite" and url.database
        else (url.database or "")
    )
    if confirmed_database != database_identity:
        raise RuntimeError("Confirmation database name does not match DATABASE_URL.")

    expected_suffix = ".sqlite3" if url.get_backend_name() == "sqlite" else ".dump"
    if backup_file.suffix != expected_suffix:
        raise RuntimeError(f"{url.get_backend_name()} restore requires a {expected_suffix} backup file.")

    manifest_file = backup_file.with_suffix(backup_file.suffix + ".json")
    if manifest_file.is_file():
        import json
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if manifest.get("backup_file") != backup_file.name:
            raise RuntimeError("Backup manifest does not match the selected file.")
        if manifest.get("sha256") != _sha256(backup_file):
            raise RuntimeError("Backup checksum verification failed.")

    if url.get_backend_name() == "sqlite":
        target = _sqlite_source_path(url)
        source_conn = sqlite3.connect(f"file:{backup_file}?mode=ro", uri=True)
        try:
            check = source_conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError("Restore source failed SQLite integrity check.")
        finally:
            source_conn.close()
    elif url.get_backend_name() == "postgresql":
        if not shutil.which("pg_restore"):
            raise RuntimeError("pg_restore is required for PostgreSQL restores but is not installed.")
    else:
        raise RuntimeError(f"Unsupported database type: {url.get_backend_name()}")

    if not apply:
        return "Dry run only; backup, target name, checksum, and restore tooling validated. No database changes were made."

    safety_backup, _ = create_backup(database_url=url)
    if url.get_backend_name() == "sqlite":
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".restore.partial")
        temporary.unlink(missing_ok=True)
        source_conn = sqlite3.connect(f"file:{backup_file}?mode=ro", uri=True)
        target_conn = sqlite3.connect(temporary)
        try:
            source_conn.backup(target_conn)
            check = target_conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError("Restored SQLite database failed integrity check.")
        finally:
            target_conn.close()
            source_conn.close()
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    else:
        executable = shutil.which("pg_restore")
        args = [
            executable, "--clean", "--if-exists", "--single-transaction",
            "--no-owner", "--no-privileges", *_pg_common_args(url),
            str(backup_file),
        ]
        result = subprocess.run(
            args, env=_pg_environment(url), capture_output=True, text=True, timeout=3600
        )
        if result.returncode:
            raise RuntimeError(
                f"pg_restore failed with exit code {result.returncode}; safety backup: {safety_backup}"
            )

    return f"Restore completed. Safety backup: {safety_backup}"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("backup_file")
    parser.add_argument("--confirm-database", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(restore(Path(args.backup_file), apply=args.apply, confirmed_database=args.confirm_database))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Restore failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
