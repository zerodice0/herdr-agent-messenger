"""Bounded host-local retry state for clearing a border HAM left on a shell.

Stored in ``ledger_meta`` like the display repair queue, so no schema change.
An entry is written only on the sweep that turns an agent row inactive while
its terminal stays open without an agent, and it names the exact label to clear.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from ham.ledger.display_repair import MAX_ATTEMPTS, MAX_PANES, RETRY_SECONDS
from ham.ledger.store import json_text

KEY = "display_clear"


def load(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    row = connection.execute("SELECT value FROM ledger_meta WHERE key=?", (KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def save(connection: sqlite3.Connection, entries: Mapping[str, Any]) -> None:
    if entries:
        connection.execute("INSERT INTO ledger_meta VALUES (?,?) ON CONFLICT(key) "
                           "DO UPDATE SET value=excluded.value", (KEY, json_text(entries)))
    else:
        connection.execute("DELETE FROM ledger_meta WHERE key=?", (KEY,))


def record(connection: sqlite3.Connection, pane_id: str, terminal_id: str,
           agent_id: str, label: str, now: float) -> None:
    """Remember one just-released HAM border; a newer release of the pane replaces it."""
    entries = load(connection)
    if pane_id not in entries and len(entries) >= MAX_PANES:
        return
    entries[pane_id] = {"terminal_id": terminal_id, "agent_id": agent_id, "label": label,
                        "attempts": 0, "next_try_at": now}
    save(connection, entries)


def same_request(left: Mapping[str, Any] | None, right: Mapping[str, Any]) -> bool:
    return left is not None and all(
        left.get(key) == right.get(key) for key in ("terminal_id", "agent_id", "label"))


def failed_attempt(entry: dict[str, Any], now: float) -> bool:
    """Spend one attempt and schedule the next; return whether the budget is exhausted."""
    entry["attempts"] += 1
    entry["next_try_at"] = now + RETRY_SECONDS * 2 ** (entry["attempts"] - 1)
    return entry["attempts"] >= MAX_ATTEMPTS
