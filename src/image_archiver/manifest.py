from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .constants import ARCHIVE_FORMAT, ARCHIVE_FORMAT_VERSION, MANIFEST_SCHEMA_VERSION
from .util import json_text


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = DELETE;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS archive_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tools (
    name TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    architecture TEXT NOT NULL,
    executable TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    parameters_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    path TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('file', 'dir')),
    size INTEGER NOT NULL,
    sha256 TEXT,
    creation_ns INTEGER NOT NULL,
    access_ns INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    attributes INTEGER NOT NULL,
    dacl_sddl TEXT,
    reparse_tag INTEGER,
    link_target TEXT
);

CREATE TABLE IF NOT EXISTS streams (
    entry_path TEXT NOT NULL,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY(entry_path, name),
    FOREIGN KEY(entry_path) REFERENCES entries(path) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS stages (
    name TEXT PRIMARY KEY,
    ordinal INTEGER NOT NULL,
    status TEXT NOT NULL,
    started_ns INTEGER,
    finished_ns INTEGER,
    elapsed_ms INTEGER,
    command_json TEXT,
    input_name TEXT,
    input_size INTEGER,
    input_sha256 TEXT,
    output_name TEXT,
    output_size INTEGER,
    output_sha256 TEXT,
    exit_code INTEGER,
    error TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ns INTEGER NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_entries_kind ON entries(kind);
CREATE INDEX IF NOT EXISTS idx_stages_ordinal ON stages(ordinal);
"""


@dataclass(frozen=True)
class EntryRecord:
    path: str
    kind: str
    size: int
    sha256: str | None
    creation_ns: int
    access_ns: int
    mtime_ns: int
    attributes: int
    dacl_sddl: str | None = None
    reparse_tag: int | None = None
    link_target: str | None = None


@dataclass(frozen=True)
class StreamRecord:
    entry_path: str
    name: str
    size: int
    sha256: str
    data: bytes


class Manifest:
    def __init__(self, path: Path):
        self.path = path

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def session(self):
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create(self, *, archive_id: str, root_name: str, options: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.session() as connection:
            connection.executescript(SCHEMA_SQL)
            values = {
                "manifest_schema_version": str(MANIFEST_SCHEMA_VERSION),
                "archive_format": ARCHIVE_FORMAT,
                "archive_format_version": ARCHIVE_FORMAT_VERSION,
                "archive_id": archive_id,
                "root_name": root_name,
                "created_ns": str(time.time_ns()),
                "options_json": json_text(options),
                "archive_status": "building",
            }
            connection.executemany(
                "INSERT OR REPLACE INTO archive_info(key, value) VALUES(?, ?)", values.items()
            )

    def validate_schema(self) -> None:
        info = self.info()
        actual = int(info.get("manifest_schema_version", "-1"))
        if actual != MANIFEST_SCHEMA_VERSION:
            raise ValueError(f"Unsupported manifest schema {actual}; expected {MANIFEST_SCHEMA_VERSION}")

    def set_info(self, key: str, value: Any) -> None:
        if not isinstance(value, str):
            value = json_text(value)
        with self.session() as connection:
            connection.execute("INSERT OR REPLACE INTO archive_info(key, value) VALUES(?, ?)", (key, value))

    def info(self) -> dict[str, str]:
        with self.session() as connection:
            return {row["key"]: row["value"] for row in connection.execute("SELECT key, value FROM archive_info")}

    def replace_tools(self, tools: Iterable[dict[str, Any]]) -> None:
        with self.session() as connection:
            connection.execute("DELETE FROM tools")
            connection.executemany(
                """
                INSERT INTO tools(name, version, architecture, executable, sha256, parameters_json)
                VALUES(:name, :version, :architecture, :executable, :sha256, :parameters_json)
                """,
                list(tools),
            )

    def tools(self) -> list[dict[str, Any]]:
        with self.session() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM tools ORDER BY name")]

    def replace_entries(self, entries: list[EntryRecord], streams: list[StreamRecord]) -> None:
        with self.session() as connection:
            connection.execute("DELETE FROM streams")
            connection.execute("DELETE FROM entries")
            connection.executemany(
                """
                INSERT INTO entries(
                    path, kind, size, sha256, creation_ns, access_ns, mtime_ns,
                    attributes, dacl_sddl, reparse_tag, link_target
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        item.path,
                        item.kind,
                        item.size,
                        item.sha256,
                        item.creation_ns,
                        item.access_ns,
                        item.mtime_ns,
                        item.attributes,
                        item.dacl_sddl,
                        item.reparse_tag,
                        item.link_target,
                    )
                    for item in entries
                ],
            )
            connection.executemany(
                "INSERT INTO streams(entry_path, name, size, sha256, data) VALUES(?, ?, ?, ?, ?)",
                [(item.entry_path, item.name, item.size, item.sha256, item.data) for item in streams],
            )

    def entries(self) -> list[sqlite3.Row]:
        with self.session() as connection:
            return list(connection.execute("SELECT * FROM entries ORDER BY path"))

    def streams(self) -> list[sqlite3.Row]:
        with self.session() as connection:
            return list(connection.execute("SELECT * FROM streams ORDER BY entry_path, name"))

    def entry_summary(self) -> dict[str, int]:
        with self.session() as connection:
            row = connection.execute(
                """
                SELECT
                    SUM(CASE WHEN kind='file' THEN 1 ELSE 0 END) AS files,
                    SUM(CASE WHEN kind='dir' THEN 1 ELSE 0 END) AS directories,
                    SUM(CASE WHEN kind='file' THEN size ELSE 0 END) AS bytes
                FROM entries
                """
            ).fetchone()
            streams = connection.execute("SELECT COUNT(*) AS count, COALESCE(SUM(size), 0) AS bytes FROM streams").fetchone()
            return {
                "files": int(row["files"] or 0),
                "directories": int(row["directories"] or 0),
                "bytes": int(row["bytes"] or 0),
                "streams": int(streams["count"] or 0),
                "stream_bytes": int(streams["bytes"] or 0),
            }

    def stage_start(
        self,
        *,
        name: str,
        ordinal: int,
        command: list[str] | None,
        input_name: str | None = None,
        input_size: int | None = None,
        input_sha256: str | None = None,
        output_name: str | None = None,
    ) -> int:
        started = time.time_ns()
        with self.session() as connection:
            connection.execute(
                """
                INSERT INTO stages(
                    name, ordinal, status, started_ns, command_json,
                    input_name, input_size, input_sha256, output_name
                ) VALUES(?, ?, 'running', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    ordinal=excluded.ordinal, status='running', started_ns=excluded.started_ns,
                    finished_ns=NULL, elapsed_ms=NULL, command_json=excluded.command_json,
                    input_name=excluded.input_name, input_size=excluded.input_size,
                    input_sha256=excluded.input_sha256, output_name=excluded.output_name,
                    output_size=NULL, output_sha256=NULL, exit_code=NULL, error=NULL
                """,
                (
                    name,
                    ordinal,
                    started,
                    json_text(command) if command is not None else None,
                    input_name,
                    input_size,
                    input_sha256,
                    output_name,
                ),
            )
        return started

    def stage_finish(
        self,
        name: str,
        *,
        started_ns: int,
        status: str,
        output_size: int | None = None,
        output_sha256: str | None = None,
        exit_code: int | None = None,
        error: str | None = None,
    ) -> None:
        finished = time.time_ns()
        elapsed_ms = max(0, (finished - started_ns) // 1_000_000)
        with self.session() as connection:
            connection.execute(
                """
                UPDATE stages SET status=?, finished_ns=?, elapsed_ms=?, output_size=?,
                    output_sha256=?, exit_code=?, error=? WHERE name=?
                """,
                (status, finished, elapsed_ms, output_size, output_sha256, exit_code, error, name),
            )

    def stage(self, name: str) -> sqlite3.Row | None:
        with self.session() as connection:
            return connection.execute("SELECT * FROM stages WHERE name=?", (name,)).fetchone()

    def stages(self) -> list[dict[str, Any]]:
        with self.session() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM stages ORDER BY ordinal, name")]

    def event(self, level: str, message: str, details: dict[str, Any] | None = None) -> None:
        with self.session() as connection:
            connection.execute(
                "INSERT INTO events(at_ns, level, message, details_json) VALUES(?, ?, ?, ?)",
                (time.time_ns(), level, message, json_text(details) if details else None),
            )

    def finalize_for_embedding(self) -> None:
        with self.session() as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("PRAGMA optimize")
        with self.session() as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise ValueError(f"manifest.sqlite integrity_check failed: {result}")

    def summary(self) -> dict[str, Any]:
        info = self.info()
        return {
            "archive": info,
            "entries": self.entry_summary(),
            "tools": self.tools(),
            "stages": self.stages(),
        }
