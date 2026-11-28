#!/usr/bin/env python3
"""Create private, checksummed SQLite or PostgreSQL backups from DATABASE_URL."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _database_url():
    from dotenv import load_dotenv
    load_dotenv(BACKEND_DIR / ".env", override=False)
    raw = os.environ.get("DATABASE_URL", "").strip()
    if not raw:
        raise RuntimeError("DATABASE_URL is not configured.")
    return make_url(raw)


def _sqlite_source_path(url):
    if url.database in (None, "", ":memory:"):
        raise RuntimeError("In-memory SQLite databases cannot be backed up by this utility.")
    path = Path(url.database)
    return path if path.is_absolute() else (BACKEND_DIR / path).resolve()


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pg_environment(url):
    env = os.environ.copy()
    if url.password is not None:
        env["PGPASSWORD"] = unquote(str(url.password))
    env["PGCONNECT_TIMEOUT"] = str(url.query.get("connect_timeout", "10"))
    if url.query.get("sslmode"):
        env["PGSSLMODE"] = str(url.query.get("sslmode"))
    return env


def _pg_common_args(url):
    args = [
        "--host", str(url.host or ""),
        "--port", str(url.port or 5432),
        "--username", unquote(str(url.username or "")),
        "--dbname", unquote(str(url.database or "")),
        "--no-password",
    ]
    return args


def create_backup(database_url=None, backup_dir=None):
    url = make_url(database_url) if database_url else _database_url()
    target_dir = Path(
        backup_dir or os.environ.get("BACKUP_DIR", BACKEND_DIR / "instance" / "backups")
    ).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target_dir, 0o700)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if url.get_backend_name() == "sqlite":
        source = _sqlite_source_path(url)
        if not source.is_file():
            raise RuntimeError("SQLite database file does not exist.")
        final_path = target_dir / f"elyro-db-{stamp}.sqlite3"
        partial_path = final_path.with_suffix(final_path.suffix + ".partial")
        source_conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        target_conn = sqlite3.connect(partial_path)
        try:
            source_conn.backup(target_conn)
            integrity = target_conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise RuntimeError("SQLite backup integrity check failed.")
        finally:
            target_conn.close()
            source_conn.close()
        os.chmod(partial_path, 0o600)
        os.replace(partial_path, final_path)
        database_kind = "sqlite"
    elif url.get_backend_name() == "postgresql":
        executable = shutil.which("pg_dump")
        if not executable:
            raise RuntimeError("pg_dump is required for PostgreSQL backups but is not installed.")
        final_path = target_dir / f"elyro-db-{stamp}.dump"
        partial_path = final_path.with_suffix(final_path.suffix + ".partial")
        args = [
            executable, "--format=custom", "--no-owner", "--no-privileges",
            "--file", str(partial_path), *_pg_common_args(url),
        ]
        result = subprocess.run(
            args, env=_pg_environment(url), capture_output=True, text=True, timeout=1800
        )
        if result.returncode:
            partial_path.unlink(missing_ok=True)
            raise RuntimeError(f"pg_dump failed with exit code {result.returncode}.")
        os.chmod(partial_path, 0o600)
        os.replace(partial_path, final_path)
        database_kind = "postgresql"
    else:
        raise RuntimeError(f"Unsupported database type: {url.get_backend_name()}")

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "database_type": database_kind,
        "database_name": url.database,
        "backup_file": final_path.name,
        "size_bytes": final_path.stat().st_size,
        "sha256": _sha256(final_path),
    }
    manifest_path = final_path.with_suffix(final_path.suffix + ".json")
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    return final_path, manifest_path


def prune_backups(backup_dir, retention_days=14, now=None):
    directory = Path(backup_dir)
    cutoff = (now or datetime.now(timezone.utc)).timestamp() - retention_days * 86400
    pattern = re.compile(r"^elyro-db-\d{8}T\d{6}Z\.(?:dump|sqlite3)(?:\.json)?$")
    removed = []
    for candidate in directory.iterdir() if directory.exists() else ():
        if candidate.is_file() and pattern.fullmatch(candidate.name) and candidate.stat().st_mtime < cutoff:
            candidate.unlink()
            removed.append(candidate.name)
    return removed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backup-dir")
    parser.add_argument("--retention-days", type=int, default=14)
    parser.add_argument("--no-prune", action="store_true")
    args = parser.parse_args()
    if args.retention_days < 1:
        parser.error("--retention-days must be at least 1")
    backup, manifest = create_backup(backup_dir=args.backup_dir)
    print(f"Backup created: {backup}")
    print(f"Manifest created: {manifest}")
    if not args.no_prune:
        removed = prune_backups(backup.parent, args.retention_days)
        print(f"Old backups pruned: {len(removed)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Backup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
