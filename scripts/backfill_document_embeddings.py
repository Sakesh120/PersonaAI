#!/usr/bin/env python3
"""Backfill missing document chunk embeddings through the local AI service."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen


DEFAULT_ENDPOINT = "http://127.0.0.1:8000/api/memory/embed"
MAX_BATCH_SIZE = 40


def database_uri(path: Path, mode: str) -> str:
    return f"{path.resolve().as_uri()}?mode={mode}"


def verify_schema(connection: sqlite3.Connection) -> None:
    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(document_chunks)")
    }
    required = {"id", "text", "embedding_json"}
    if not required.issubset(columns):
        missing = ", ".join(sorted(required - columns))
        raise RuntimeError(f"document_chunks is missing required columns: {missing}")

    counts = connection.execute(
        """
        SELECT COUNT(*) - COUNT(DISTINCT id) AS duplicate_ids,
               COALESCE(SUM(id IS NULL OR trim(id) = ''), 0) AS invalid_ids
        FROM document_chunks
        """
    ).fetchone()
    if counts["duplicate_ids"] or counts["invalid_ids"]:
        raise RuntimeError(
            "document_chunks contains duplicate or missing chunk IDs; "
            "no rows were changed"
        )


def backup_database(database_path: Path, backup_path: Path) -> None:
    if backup_path.resolve() == database_path.resolve():
        raise ValueError("Backup path must differ from the database path")
    if backup_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing backup: {backup_path}")
    if not backup_path.parent.is_dir():
        raise FileNotFoundError(f"Backup directory does not exist: {backup_path.parent}")

    source = sqlite3.connect(database_uri(database_path, "ro"), uri=True)
    destination = None
    try:
        destination = sqlite3.connect(backup_path)
        source.backup(destination)
        integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"Backup integrity check failed: {integrity}")
    except (OSError, sqlite3.Error, RuntimeError):
        if destination is not None:
            destination.close()
        source.close()
        if backup_path.exists():
            backup_path.unlink()
        raise
    else:
        destination.close()
        source.close()


def request_embeddings(
    endpoint: str,
    texts: list[str],
    timeout: float,
) -> list[list[float]]:
    request = Request(
        endpoint,
        data=json.dumps({"texts": texts}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read())

    vectors = payload.get("embeddings") if isinstance(payload, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise ValueError("Embedding response count does not match the submitted texts")

    validated: list[list[float]] = []
    dimension: int | None = None
    for vector in vectors:
        if not isinstance(vector, list) or not vector:
            raise ValueError("Embedding response contains an empty or invalid vector")
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in vector
        ):
            raise ValueError("Embedding response contains a non-finite or non-numeric value")
        if dimension is None:
            dimension = len(vector)
        elif len(vector) != dimension:
            raise ValueError("Embedding vectors in the response have inconsistent dimensions")
        validated.append(vector)
    return validated


def load_missing_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT id, text
        FROM document_chunks
        WHERE embedding_json IS NULL
        ORDER BY id
        """
    ).fetchall()


def remaining_rows(connection: sqlite3.Connection) -> int:
    return connection.execute(
        "SELECT COUNT(*) FROM document_chunks WHERE embedding_json IS NULL"
    ).fetchone()[0]


def run_backfill(
    database_path: Path,
    endpoint: str,
    batch_size: int,
    timeout: float,
    backup_path: Path | None,
) -> int:
    database_path = database_path.resolve()
    if not database_path.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {database_path}")

    readonly = sqlite3.connect(database_uri(database_path, "ro"), uri=True)
    readonly.row_factory = sqlite3.Row
    try:
        verify_schema(readonly)
        initial_missing = len(load_missing_rows(readonly))
    finally:
        readonly.close()

    if backup_path is None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = database_path.with_name(
            f"{database_path.stem}.backup-{timestamp}{database_path.suffix}"
        )
    else:
        backup_path = backup_path.resolve()
    backup_database(database_path, backup_path)
    print(f"Database backup: {backup_path}")

    connection = sqlite3.connect(
        database_uri(database_path, "rw"), uri=True, timeout=5
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    successful = 0
    failed = 0
    expected_dimension: int | None = None
    try:
        verify_schema(connection)
        rows = load_missing_rows(connection)
        for batch_number, start in enumerate(range(0, len(rows), batch_size), start=1):
            batch = rows[start : start + batch_size]
            try:
                vectors = request_embeddings(
                    endpoint, [row["text"] for row in batch], timeout
                )
                batch_dimension = len(vectors[0])
                if expected_dimension is not None and batch_dimension != expected_dimension:
                    raise ValueError(
                        f"Embedding dimension changed from {expected_dimension} "
                        f"to {batch_dimension}"
                    )

                connection.execute("BEGIN IMMEDIATE")
                for row, vector in zip(batch, vectors, strict=True):
                    result = connection.execute(
                        """
                        UPDATE document_chunks
                        SET embedding_json = ?
                        WHERE id = ? AND embedding_json IS NULL
                        """,
                        (json.dumps(vector, allow_nan=False), row["id"]),
                    )
                    if result.rowcount != 1:
                        raise RuntimeError(
                            f"Chunk {row['id']} was changed or removed during backfill"
                        )
                connection.commit()
                successful += len(batch)
                expected_dimension = batch_dimension
                print(
                    f"Batch {batch_number}: updated {len(batch)} chunks "
                    f"({batch_dimension}-dimensional vectors)"
                )
            except (
                URLError,
                TimeoutError,
                OSError,
                ValueError,
                RuntimeError,
                sqlite3.Error,
            ) as error:
                if connection.in_transaction:
                    connection.rollback()
                failed += len(batch)
                chunk_ids = ", ".join(row["id"] for row in batch)
                print(
                    f"Batch {batch_number} failed; left {len(batch)} chunks unchanged "
                    f"(IDs: {chunk_ids}): {error}",
                    file=sys.stderr,
                )

        remaining = remaining_rows(connection)
    finally:
        connection.close()

    print(
        json.dumps(
            {
                "database": str(database_path),
                "backup": str(backup_path),
                "initial_missing": initial_missing,
                "successful_rows": successful,
                "failed_rows": failed,
                "remaining_rows": remaining,
            },
            indent=2,
        )
    )
    return 1 if failed or remaining else 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        required=True,
        type=Path,
        help="Existing PersonaAI SQLite database path (must already exist)",
    )
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--batch-size", type=int, default=MAX_BATCH_SIZE)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument(
        "--backup",
        type=Path,
        help="Backup path (defaults to a timestamped sibling of the database)",
    )
    args = parser.parse_args()
    if not 1 <= args.batch_size <= MAX_BATCH_SIZE:
        parser.error(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    return args


if __name__ == "__main__":
    arguments = parse_args()
    try:
        exit_code = run_backfill(
            arguments.database,
            arguments.endpoint,
            arguments.batch_size,
            arguments.timeout,
            arguments.backup,
        )
    except (FileNotFoundError, FileExistsError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"Backfill stopped before completion: {error}", file=sys.stderr)
        exit_code = 1
    raise SystemExit(exit_code)
