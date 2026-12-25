"""Local run log. Jira labels are the source of truth for claiming; this is for caps and history."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS runs ("
            " id INTEGER PRIMARY KEY, ticket TEXT, status TEXT, detail TEXT, pr_url TEXT, at TEXT)"
        )
        # The engine's review of an Epic (shared contracts), kept so every later run of that Epic builds
        # its stories against the same names instead of a fresh, slightly different review.
        self.db.execute("CREATE TABLE IF NOT EXISTS epic_plans (epic TEXT PRIMARY KEY, verdict TEXT, at TEXT)")
        # For `dev-bot metrics`: one row per engine call, and what GitHub last said about each PR.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS engine_calls ("
            " id INTEGER PRIMARY KEY, ticket TEXT, task TEXT, engine TEXT, model TEXT, effort TEXT, ok INTEGER,"
            " error TEXT, duration_s REAL, cost_usd REAL, turns INTEGER, input_tokens INTEGER,"
            " output_tokens INTEGER, at TEXT)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS pull_requests (url TEXT PRIMARY KEY, state TEXT, human_commits TEXT, at TEXT)"
        )
        if "duration_s" not in {row[1] for row in self.db.execute("PRAGMA table_info(runs)")}:
            self.db.execute("ALTER TABLE runs ADD COLUMN duration_s REAL")  # NULL for runs from before
        self.db.commit()

    def save_epic_plan(self, epic: str, verdict: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO epic_plans (epic, verdict, at) VALUES (?, ?, ?)",
            (epic, json.dumps(verdict), datetime.now(timezone.utc).isoformat()),
        )
        self.db.commit()

    def load_epic_plan(self, epic: str) -> dict | None:
        row = self.db.execute("SELECT verdict FROM epic_plans WHERE epic = ?", (epic,)).fetchone()
        return json.loads(row[0]) if row else None

    def forget_epic_plan(self, epic: str) -> None:
        self.db.execute("DELETE FROM epic_plans WHERE epic = ?", (epic,))
        self.db.commit()

    def record(
        self, ticket: str, status: str, detail: str = "", pr_url: str | None = None, duration_s: float | None = None
    ) -> None:
        self.db.execute(
            "INSERT INTO runs (ticket, status, detail, pr_url, at, duration_s) VALUES (?, ?, ?, ?, ?, ?)",
            (ticket, status, detail, pr_url, datetime.now(timezone.utc).isoformat(), duration_s),
        )
        self.db.commit()

    def record_call(self, **call: object) -> None:
        """Save one engine call. The keywords are the columns of `engine_calls`."""
        call["at"] = datetime.now(timezone.utc).isoformat()
        self.db.execute(
            f"INSERT INTO engine_calls ({', '.join(call)}) VALUES ({', '.join('?' * len(call))})", tuple(call.values())
        )
        self.db.commit()

    def _rows(self, table: str) -> list[dict]:
        cursor = self.db.execute(f"SELECT * FROM {table} ORDER BY id")
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def load_runs(self) -> list[dict]:
        return self._rows("runs")

    def load_calls(self) -> list[dict]:
        return self._rows("engine_calls")

    def save_pull(self, url: str, state: str, human_commits: list[str]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO pull_requests (url, state, human_commits, at) VALUES (?, ?, ?, ?)",
            (url, state, json.dumps(human_commits), datetime.now(timezone.utc).isoformat()),
        )
        self.db.commit()

    def load_pulls(self) -> dict[str, tuple[str, list[str]]]:
        rows = self.db.execute("SELECT url, state, human_commits FROM pull_requests").fetchall()
        return {url: (state, json.loads(commits)) for url, state, commits in rows}

    def count_today(self) -> int:
        today = datetime.now(timezone.utc).date().isoformat()
        row = self.db.execute("SELECT COUNT(*) FROM runs WHERE at >= ?", (today,)).fetchone()
        return int(row[0])

    def close(self) -> None:
        self.db.close()
