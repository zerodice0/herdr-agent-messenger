"""Replicated repository settings and host-local Herdr workspace coordination."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import subprocess
import time
from collections.abc import Callable, Sequence
from typing import Any, Mapping

from ham.ledger.store import LedgerError, LedgerStore, json_text, queue_outbox

DEFAULT_THRESHOLDS = {"idle_minutes": 3, "coalesce_seconds": 60, "wakes_per_hour": 4, "max_hop": 10}
REPO_FIELDS = frozenset({"home", "mode", "thresholds"})
WORKSPACE_FIELDS = frozenset({"main", "members"})
LEGACY_FIELDS = WORKSPACE_FIELDS | {"computed_main"}
FIELDS = REPO_FIELDS | LEGACY_FIELDS
MAX_SETTING_VERSION = (1 << 53) - 1
MAX_PEER_VERSION_STEP = 64
LOGGER = logging.getLogger(__name__)
# A session's own main claim, made from its user's direct prompt (host-local pin).
SESSION_CLAIM = "session"
MAIN_CLAIM_LOG_FIELD = "main_claim"
MAIN_CLAIM_CONFIRM_SECONDS = 600
MAIN_CLAIM_QUOTE_CHARS = 500
READY_TURN_STATES = ("idle", "done")


def _target(value: Any) -> bool:
    return value is None or (isinstance(value, dict) and set(value) == {"host", "terminal_id"}
                             and all(isinstance(v, str) and v for v in value.values()))


def validate_setting(value: Mapping[str, Any], *, allow_oversized_version: bool = False) -> dict[str, Any]:
    required = {"repo_id", "field", "value", "version", "origin_host", "changed_by", "changed_at"}
    if set(value) not in (required, required | {"expected_main"}) or value.get("field") not in FIELDS:
        raise LedgerError("invalid_setting", "Setting fields do not match protocol 1.")
    result = dict(value)
    if (not isinstance(result["repo_id"], str) or not result["repo_id"] or
            not isinstance(result["origin_host"], str) or
            (result["origin_host"] != "!default" and
             re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", result["origin_host"]) is None) or
            not isinstance(result["version"], int) or isinstance(result["version"], bool) or
            result["version"] < 1 or
            (not allow_oversized_version and result["version"] > MAX_SETTING_VERSION)):
        raise LedgerError("invalid_setting", "Setting repository, valid origin and bounded positive version are required.")
    field, data = result["field"], result["value"]
    valid = True
    if field == "home":
        valid = result["version"] == 1 and data == result["origin_host"]
    elif field == "mode":
        valid = isinstance(data, str) and data in {"off", "manual", "auto"}
    elif field == "main":
        valid = _target(data)
    elif field == "members":
        valid = isinstance(data, list) and all(item is not None and _target(item) for item in data)
        if valid:
            valid = len({json_text(item) for item in data}) == len(data)
    elif field == "thresholds":
        valid = isinstance(data, dict) and set(data) == set(DEFAULT_THRESHOLDS) and all(
            isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10000 for v in data.values())
    elif field == "computed_main":
        valid = (isinstance(data, dict) and set(data) == {"target", "home_stamp"} and _target(data["target"])
                 and isinstance(data["home_stamp"], dict) and set(data["home_stamp"]) == {"version", "origin_host", "value"})
    if "expected_main" in result:
        expected = result["expected_main"]
        valid = (valid and field == "main" and data is None and result["changed_by"] == "main_host" and
                 isinstance(expected, dict) and set(expected) == {"version", "origin_host", "value"} and
                 isinstance(expected["value"], dict) and expected["value"].get("host") == result["origin_host"])
    changed_by = result["changed_by"]
    if not valid or not (changed_by in {"user", "home", "main_host"} or
                         (changed_by == "restore" and field in WORKSPACE_FIELDS) or
                         (changed_by == SESSION_CLAIM and field == "main" and data is not None)):
        raise LedgerError("invalid_setting", f"Invalid value for {field}.")
    if not isinstance(result["changed_at"], (int, float)):
        raise LedgerError("invalid_setting", "Setting timestamp is required.")
    return result


class RepoSettings:
    def __init__(self, store: LedgerStore, *,
                 environment: Mapping[str, str] | None = None,
                 display_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None) -> None:
        self.store = store
        self.environment = environment
        self.display_runner = display_runner

    def _refresh_display(self, environment: Mapping[str, str] | None = None) -> dict[str, list[str]]:
        from ham.ledger.status import AgentRegistry
        registry = AgentRegistry(self.store, display_runner=self.display_runner)
        panes = {agent["pane_id"] for agent in registry.list() if agent["host"] == self.store.host}
        return registry._refresh_display(
            panes, environment=self.environment if environment is None else environment)

    def _display_result(self, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
        display = self._refresh_display(environment)
        result: dict[str, Any] = {"display": display}
        if display["failed"]:
            result["warnings"] = [{"code": "display_refresh_failed", "panes": display["failed"]}]
        return result

    @staticmethod
    def fields(connection: Any, repo_id: str) -> dict[str, dict[str, Any]]:
        return {row["field"]: {**dict(row), "value": json.loads(row["value"])} for row in connection.execute(
            "SELECT * FROM repo_settings WHERE repo_id=?", (repo_id,))}

    @staticmethod
    def scope_workspace(connection: Any, repo_id: str, host: str, workspace_id: str) -> str:
        """Resolve only Herdr's host-local linked-worktree metadata, never Git paths."""
        workspace = connection.execute(
            "SELECT repo_key,is_linked_worktree FROM workspaces WHERE host=? AND workspace_id=?",
            (host, workspace_id)).fetchone()
        if workspace is None or not workspace["repo_key"] or not workspace["is_linked_worktree"]:
            return workspace_id
        anchor = connection.execute(
            "SELECT workspace_id FROM workspaces WHERE host=? AND repo_key=? AND is_linked_worktree=0 "
            "ORDER BY workspace_id LIMIT 1", (host, workspace["repo_key"])).fetchone()
        return anchor["workspace_id"] if anchor is not None else workspace_id

    @staticmethod
    def scope_agents(connection: Any, repo_id: str, host: str, workspace_id: str) -> list[dict[str, Any]]:
        anchor = RepoSettings.scope_workspace(connection, repo_id, host, workspace_id)
        return [dict(row) for row in connection.execute(
            "SELECT * FROM agents WHERE repo_id=? AND host=? AND active=1 ORDER BY workspace_id,terminal_id",
            (repo_id, host))
            if RepoSettings.scope_workspace(connection, repo_id, host, row["workspace_id"]) == anchor]

    @staticmethod
    def workspace_fields(connection: Any, repo_id: str, host: str,
                         workspace_id: str) -> dict[str, dict[str, Any]]:
        workspace_id = RepoSettings.scope_workspace(connection, repo_id, host, workspace_id)
        return {row["field"]: {**dict(row), "value": json.loads(row["value"])} for row in connection.execute(
            "SELECT * FROM workspace_settings WHERE repo_id=? AND host=? AND workspace_id=?",
            (repo_id, host, workspace_id))}

    @staticmethod
    def _target_agent(connection: Any, target: Mapping[str, str]) -> Any:
        """Prefer the active binding, otherwise the terminal's latest generation."""
        return connection.execute(
            "SELECT active,repo_id,workspace_id,pane_id,client,alias FROM agents WHERE host=? AND terminal_id=? "
            "ORDER BY active DESC,generation DESC LIMIT 1",
            (target["host"], target["terminal_id"])).fetchone()

    @staticmethod
    def _missing_target(connection: Any, target: Mapping[str, str]) -> dict[str, Any] | None:
        agent = RepoSettings._target_agent(connection, target)
        if agent is not None and agent["active"]:
            return None
        return {**target, "pane_id": agent["pane_id"] if agent is not None else None}

    def show(self, repo_id: str, host: str | None = None, workspace_id: str | None = None) -> dict[str, Any]:
        requested_workspace_id = workspace_id
        with self.store.read() as connection:
            fields = self.fields(connection, repo_id)
            if host is not None and workspace_id is not None:
                workspace_id = self.scope_workspace(connection, repo_id, host, workspace_id)
            scoped = self.workspace_fields(connection, repo_id, host, workspace_id) if host is not None and workspace_id is not None else {}
            conflicts = [dict(row) for row in connection.execute(
                "SELECT * FROM setting_conflicts WHERE repo_id=? ORDER BY seq", (repo_id,))]
            pending = connection.execute("SELECT count(*) FROM outbox WHERE kind='setting' AND state='pending' "
                                         "AND json_extract(payload,'$.repo_id')=?", (repo_id,)).fetchone()[0]
            mode = fields.get("mode", {}).get("value", "off")
            main = main_source = computed = None
            pin = scoped.get("main", {}).get("value")
            members = scoped.get("members", {}).get("value", [])
            main_missing = self._missing_target(connection, pin) if pin else None
            members_missing = [missing for target in members
                               if (missing := self._missing_target(connection, target)) is not None]
            if host is not None and workspace_id is not None:
                main, main_source, computed = self._election(connection, repo_id, host, workspace_id, mode)
        return {"repo_id": repo_id, "host": host, "workspace_id": workspace_id,
                "requested_workspace_id": requested_workspace_id,
                "home_host": fields.get("home", {}).get("value"),
                "mode": fields.get("mode", {}).get("value", "off"), "settings": {**fields, **scoped},
                "main": main, "main_source": main_source,
                "main_pinned_by": scoped.get("main", {}).get("changed_by") if pin else None,
                "members": members, "computed_main": computed,
                "main_missing": main_missing, "members_missing": members_missing,
                "conflicts": conflicts, "propagation_pending": pending}

    @staticmethod
    def _next_version(connection: Any, repo_id: str) -> int:
        current = connection.execute("SELECT coalesce(max(version),0) FROM repo_settings WHERE repo_id=?",
                                     (repo_id,)).fetchone()[0]
        if not isinstance(current, int) or current >= MAX_SETTING_VERSION:
            raise LedgerError("setting_version_exhausted", "Repository setting version has reached its safe integer limit.")
        return current + 1

    def _publish(self, connection: Any, value: Mapping[str, Any], *, exclude: str | None = None) -> None:
        if value["repo_id"].startswith("local:") or value["field"] not in REPO_FIELDS:
            return
        for peer in connection.execute("SELECT canonical_name FROM peers ORDER BY canonical_name").fetchall():
            if peer[0] != exclude:
                queue_outbox(connection, peer[0], "setting", value)

    def _apply(self, connection: Any, value: Mapping[str, Any], *, source: str | None = None) -> bool:
        incoming = validate_setting(value, allow_oversized_version=source is not None)
        repo_id, field = incoming["repo_id"], incoming["field"]
        if source is not None and field not in LEGACY_FIELDS:
            peers = {row[0] for row in connection.execute("SELECT canonical_name FROM peers")}
            origin = incoming["origin_host"]
            seeded_default = (origin == "!default" and field == "mode" and incoming["value"] == "auto"
                              and incoming["version"] == 1 and incoming["changed_by"] == "home")
            if source not in peers or (origin == "!default" and not seeded_default):
                raise LedgerError("wrong_origin", "Settings require a configured source and a valid origin host.")
            if field == "thresholds":
                limits = incoming["value"]
                if (limits["idle_minutes"] < 1 or limits["coalesce_seconds"] < 1 or
                        limits["wakes_per_hour"] > 60 or limits["max_hop"] > DEFAULT_THRESHOLDS["max_hop"]):
                    raise LedgerError("unsafe_peer_thresholds", "Peer thresholds cannot disable wake and loop safeguards.")
            ignored = None
            if incoming["version"] > MAX_SETTING_VERSION:
                ignored = "unsafe_version"
            elif origin == self.store.host:
                retained = self.fields(connection, repo_id).get(field)
                if retained is None or any(retained[key] != incoming[key] for key in
                                           ("version", "origin_host", "value", "changed_by", "changed_at")):
                    ignored = "self_origin_mismatch"
            if ignored is None:
                current = connection.execute("SELECT coalesce(max(version),0) FROM repo_settings WHERE repo_id=?",
                                             (repo_id,)).fetchone()[0]
                if incoming["version"] > current + MAX_PEER_VERSION_STEP:
                    ignored = "version_step"
            if ignored is not None:
                LOGGER.warning("Ignoring peer setting: reason=%s source=%s repo=%s field=%s",
                               ignored, source, repo_id, field)
                return False
        # Protocol-1 peers may still publish their old repository-wide roles.
        # Acknowledge without storing or forwarding them.
        if field in LEGACY_FIELDS:
            return False
        old = self.fields(connection, repo_id).get(field)
        if old is not None:
            if (old["version"], old["origin_host"]) == (incoming["version"], incoming["origin_host"]):
                if old["value"] != incoming["value"]:
                    raise LedgerError("setting_conflict", "A setting stamp cannot identify two values.")
                return False
            incoming_wins = (incoming["version"], incoming["origin_host"]) > (old["version"], old["origin_host"])
            if old["version"] == incoming["version"] and old["value"] != incoming["value"]:
                winner, loser = (incoming, old) if incoming_wins else (old, incoming)
                exists = connection.execute(
                    "SELECT 1 FROM setting_conflicts WHERE repo_id=? AND field=? AND version=? AND winner_host=? "
                    "AND loser_host=? AND winner_value=? AND loser_value=?",
                    (repo_id, field, incoming["version"], winner["origin_host"], loser["origin_host"],
                     json_text(winner["value"]), json_text(loser["value"]))).fetchone()
                if not exists:
                    connection.execute("INSERT INTO setting_conflicts(repo_id,field,version,winner_host,loser_host,winner_value,loser_value,at) "
                                       "VALUES (?,?,?,?,?,?,?,?)", (repo_id, field, incoming["version"], winner["origin_host"],
                                       loser["origin_host"], json_text(winner["value"]), json_text(loser["value"]), time.time()))
            if not incoming_wins:
                return False
        connection.execute("INSERT OR IGNORE INTO repos VALUES (?,NULL,?)", (repo_id, time.time()))
        connection.execute("INSERT INTO repo_settings VALUES (?,?,?,?,?,?,?) ON CONFLICT(repo_id,field) DO UPDATE SET "
                           "value=excluded.value,version=excluded.version,origin_host=excluded.origin_host,"
                           "changed_by=excluded.changed_by,changed_at=excluded.changed_at",
                           (repo_id, field, json_text(incoming["value"]), incoming["version"], incoming["origin_host"],
                            incoming["changed_by"], incoming["changed_at"]))
        if field == "home":
            connection.execute("UPDATE repos SET home_host=? WHERE repo_id=?", (incoming["value"], repo_id))
        self._publish(connection, incoming, exclude=source)
        return True

    def _seed_new_repo(self, connection: Any, repo_id: str, at: float) -> None:
        """Called only after registry insertion, never for already-known repositories."""
        if self.fields(connection, repo_id):
            return
        for field, value, origin in (("home", self.store.host, self.store.host),
                                     ("mode", "auto", "!default")):
            self._apply(connection, {"repo_id": repo_id, "field": field, "value": value,
                                     "version": 1, "origin_host": origin,
                                     "changed_by": "home", "changed_at": at})

    def _mutate_workspace(self, connection: Any, repo_id: str, field: str, value: Any,
                          host: str | None, workspace_id: str | None) -> None:
        if host != self.store.host or not isinstance(workspace_id, str) or not workspace_id:
            raise LedgerError("invalid_scope", "Workspace settings require a local host and workspace ID.")
        workspace_id = self.scope_workspace(connection, repo_id, host, workspace_id)
        validate_setting({"repo_id": repo_id, "field": field, "value": value, "version": 1,
                          "origin_host": host, "changed_by": "user", "changed_at": time.time()})
        scoped = self.workspace_fields(connection, repo_id, host, workspace_id)
        existing = scoped.get("members", {}).get("value", [])
        for target in ([value] if value else []) if field == "main" else value:
            agent = connection.execute(
                "SELECT repo_id,workspace_id FROM agents WHERE host=? AND terminal_id=? AND active=1",
                (target["host"], target["terminal_id"])).fetchone()
            if (target["host"] != host or
                    (agent is not None and (agent["repo_id"] != repo_id or
                     self.scope_workspace(connection, repo_id, host, agent["workspace_id"]) != workspace_id)) or
                    (agent is None and (field == "main" or target not in existing))):
                raise LedgerError("target_out_of_scope", f"Target must be an active agent in role scope {workspace_id} on {host}.")
        connection.execute("INSERT OR IGNORE INTO repos VALUES (?,NULL,?)", (repo_id, time.time()))
        self._write_workspace_setting(connection, repo_id, host, workspace_id, field, value, "user", time.time())

    @staticmethod
    def _write_workspace_setting(connection: Any, repo_id: str, host: str, workspace_id: str,
                                 field: str, value: Any, changed_by: str, at: float) -> None:
        version = connection.execute(
            "SELECT coalesce(max(version),0)+1 FROM workspace_settings WHERE repo_id=? AND host=? AND workspace_id=?",
            (repo_id, host, workspace_id)).fetchone()[0]
        connection.execute("INSERT INTO workspace_settings VALUES (?,?,?,?,?,?,?,?) "
                           "ON CONFLICT(repo_id,host,workspace_id,field) DO UPDATE SET "
                           "value=excluded.value,version=excluded.version,changed_by=excluded.changed_by,changed_at=excluded.changed_at",
                           (repo_id, host, workspace_id, field, json_text(value), version, changed_by, at))

    def mutate(self, repo_id: str, field: str, value: Any, *, host: str | None = None,
               workspace_id: str | None = None) -> dict[str, Any]:
        """Local user-TUI service, reached through an inherited one-use job capability."""
        if field not in {"mode", "main", "members", "thresholds"}:
            raise LedgerError("invalid_setting", "Only user settings can be changed here.")
        terminals: list[str] = []
        with self.store.transaction(terminals) as connection:
            if field in WORKSPACE_FIELDS:
                self._mutate_workspace(connection, repo_id, field, value, host, workspace_id)
                terminals.extend(agent["terminal_id"] for agent in
                                 self.scope_agents(connection, repo_id, host, workspace_id))
            else:
                fields = self.fields(connection, repo_id)
                if field == "mode" and value != "off" and "home" not in fields:
                    self._apply(connection, {"repo_id": repo_id, "field": "home", "value": self.store.host,
                                             "version": 1, "origin_host": self.store.host, "changed_by": "user", "changed_at": time.time()})
                self._apply(connection, {"repo_id": repo_id, "field": field, "value": value,
                                         "version": self._next_version(connection, repo_id), "origin_host": self.store.host,
                                         "changed_by": "user", "changed_at": time.time()})
                terminals.extend(row["terminal_id"] for row in connection.execute(
                    "SELECT terminal_id FROM agents WHERE repo_id=? AND host=? AND active=1",
                    (repo_id, self.store.host)))
        return {**self.show(repo_id, host, workspace_id), **self._display_result()}

    @staticmethod
    def _address(connection: Any, target: Mapping[str, str] | None) -> str | None:
        if not target:
            return None
        agent = RepoSettings._target_agent(connection, target)
        label = (agent["alias"] if agent is not None and agent["alias"] else None) or target["terminal_id"]
        return f"{target['host']}/{label}"

    def _resolve_scope_target(self, connection: Any, address: str, agents: Sequence[Mapping[str, Any]]) -> dict[str, str]:
        if not isinstance(address, str) or not address.strip():
            raise LedgerError("invalid_target", "--replace needs the current main's HOST/LABEL.")
        host, _, label = address.strip().rpartition("/")
        host = host or self.store.host
        if host != self.store.host:
            raise LedgerError("target_out_of_scope", "Main roles are host-local; name a main on this host.")
        matches = [agent for agent in agents if label in (agent["alias"], agent["terminal_id"])]
        if len(matches) != 1:
            raise LedgerError("main_changed", f"{address} is not an active agent in this role group.")
        return {"host": host, "terminal_id": matches[0]["terminal_id"]}

    @staticmethod
    def _claim_quote(user_quote: Any) -> str:
        from ham.ledger.status import sanitize_status_text
        quote = sanitize_status_text(user_quote, MAIN_CLAIM_QUOTE_CHARS) if isinstance(user_quote, str) else ""
        if not quote:
            raise LedgerError("user_quote_required",
                              "Quote the user's direct request in this session with --user-quote.")
        return quote

    @staticmethod
    def _log_claim(connection: Any, agent: Mapping[str, Any], value: Mapping[str, Any], at: float) -> None:
        connection.execute("INSERT INTO status_log(agent_id,field,value,at) VALUES (?,?,?,?)",
                           (agent["agent_id"], MAIN_CLAIM_LOG_FIELD, json_text(dict(value)), at))

    def claim_main(self, agent: Mapping[str, Any], *, user_quote: str | None = None,
                   replace: str | None = None, confirm: str | None = None) -> dict[str, Any]:
        """Make the calling session the main of its own role group.

        Only for a user's direct prompt to this session; HAM cannot prove that
        origin, so the quote is an audit record. Without ``replace`` it only
        fills an empty role group. ``replace`` names the current main and first
        returns a one-time code; a later call with ``confirm`` applies only if
        that main is unchanged and this session has finished a turn since
        (Herdr reported idle/done). The code limits one-turn mistakes; it does
        not authenticate the user.
        """
        from ham.ledger.status import check_generation
        if confirm is not None and replace is None:
            raise LedgerError("invalid_request", "--confirm completes a --replace request.")
        terminals: list[str] = []
        result: dict[str, Any] = {}
        return_error: LedgerError | None = None
        with self.store.transaction(terminals) as connection:
            caller = check_generation(connection, self.store.host, agent["terminal_id"],
                                      agent["agent_id"], agent["generation"])
            if not caller["active"]:
                raise LedgerError("stale_session", "The calling agent is no longer active.")
            repo_id, host = caller["repo_id"], caller["host"]
            mode = self.fields(connection, repo_id).get("mode", {}).get("value", "off")
            if mode == "off":
                raise LedgerError("mode_off", "HAM roles are off for this repository; the user enables them in Settings.")
            anchor = self.scope_workspace(connection, repo_id, host, caller["workspace_id"])
            agents = self.scope_agents(connection, repo_id, host, anchor)
            me = {"host": host, "terminal_id": caller["terminal_id"]}
            current = self._election(connection, repo_id, host, anchor, mode)[0]
            current_address = self._address(connection, current)
            now = time.time()
            if current == me:
                return {"outcome": "already_main", "main_address": current_address}
            if replace is None:
                if current is not None:
                    raise LedgerError("main_exists",
                                      f"This role group already has main {current_address}. Replacing it needs the "
                                      f"user's direct request: repo main claim --replace {current_address}.")
                quote = self._claim_quote(user_quote)
                self._write_workspace_setting(connection, repo_id, host, anchor, "main", me, SESSION_CLAIM, now)
                self._log_claim(connection, caller, {"state": "claimed", "repo_id": repo_id, "anchor": anchor,
                                                     "previous": None, "quote": quote}, now)
                result = {"outcome": "claimed", "main_address": self._address(connection, me), "previous_main": None,
                          "role_workspace_id": anchor}
            else:
                target = self._resolve_scope_target(connection, replace, agents)
                if current is None or target != current:
                    raise LedgerError("main_changed", f"{replace} is not the current main "
                                      f"(current: {current_address or 'none'}).")
                if confirm is None:
                    quote = self._claim_quote(user_quote)
                    code = f"{secrets.randbelow(1_000_000):06d}"
                    self._log_claim(connection, caller, {
                        "state": "pending", "repo_id": repo_id, "anchor": anchor, "generation": caller["generation"],
                        "expected": current, "quote": quote, "expires_at": now + MAIN_CLAIM_CONFIRM_SECONDS,
                        "code_sha256": hashlib.sha256(code.encode()).hexdigest()}, now)
                    return {"outcome": "confirm_required", "current_main": current_address, "code": code,
                            "expires_in_seconds": MAIN_CLAIM_CONFIRM_SECONDS,
                            "next": ("Show the code to the user and end this turn. Apply only when the user's "
                                     f"next prompt gives the code: repo main claim --replace {current_address} "
                                     "--confirm CODE.")}
                row = connection.execute(
                    "SELECT value,at FROM status_log WHERE agent_id=? AND field=? ORDER BY seq DESC LIMIT 1",
                    (caller["agent_id"], MAIN_CLAIM_LOG_FIELD)).fetchone()
                pending = json.loads(row["value"]) if row is not None else {}
                if (pending.get("state") != "pending" or pending.get("generation") != caller["generation"]
                        or pending.get("repo_id") != repo_id or pending.get("anchor") != anchor):
                    raise LedgerError("confirm_missing", "No pending main replacement for this session; start with --replace.")
                if now >= pending.get("expires_at", 0):
                    raise LedgerError("confirm_expired", "The replacement code expired; start again with --replace.")
                if pending.get("expected") != current:
                    raise LedgerError("main_changed", f"The main changed to {current_address} since the request.")
                if not isinstance(confirm, str) or not hmac.compare_digest(
                        hashlib.sha256(confirm.strip().encode()).hexdigest(), str(pending.get("code_sha256"))):
                    # Commit the cancellation; the error is raised after the transaction.
                    self._log_claim(connection, caller, {"state": "rejected", "repo_id": repo_id, "anchor": anchor}, now)
                    return_error = LedgerError("confirm_mismatch",
                                               "Wrong code; the request is cancelled. Start again with --replace.")
                if return_error is None:
                    self._apply_replacement(connection, caller, repo_id, host, anchor, me, current, pending,
                                            row["at"], now)
                    result = {"outcome": "replaced", "main_address": self._address(connection, me),
                              "previous_main": current_address, "previous": current, "role_workspace_id": anchor}
            if return_error is None:
                connection.execute("INSERT OR IGNORE INTO repos VALUES (?,NULL,?)", (repo_id, now))
                terminals.extend(item["terminal_id"] for item in agents)
        if return_error is not None:
            raise return_error
        return {**result, **self._display_result()}

    def _apply_replacement(self, connection: Any, caller: Mapping[str, Any], repo_id: str, host: str, anchor: str,
                           me: dict[str, str], current: dict[str, str], pending: Mapping[str, Any],
                           requested_at: float, now: float) -> None:
        turn_ended = connection.execute(
            "SELECT 1 FROM status_log WHERE agent_id=? AND field='turn_state' AND value IN (?,?) AND at>? LIMIT 1",
            (caller["agent_id"], *READY_TURN_STATES, requested_at)).fetchone()
        if turn_ended is None:
            raise LedgerError("confirm_same_turn",
                              "No finished turn was seen since the request. End this turn and confirm from the "
                              "user's next prompt; the request stays pending until it expires.")
        self._write_workspace_setting(connection, repo_id, host, anchor, "main", me, SESSION_CLAIM, now)
        self._log_claim(connection, caller, {"state": "replaced", "repo_id": repo_id, "anchor": anchor,
                                             "previous": current, "quote": pending.get("quote")}, now)

    def accept(self, setting: Mapping[str, Any], source: str) -> dict[str, Any]:
        from ham.ledger import display_repair
        from ham.ledger.display import LedgerDisplay
        from ham.ledger.status import AgentRegistry

        incoming = validate_setting(setting, allow_oversized_version=True)
        if incoming["field"] in LEGACY_FIELDS:
            return {"applied": False, "ignored": "workspace_local", **self.show(incoming["repo_id"])}
        if incoming["repo_id"].startswith("local:"):
            raise LedgerError("local_repo", "Host-local repositories do not propagate settings.")
        terminals: list[str] = []
        failed: list[str] = []
        with self.store.transaction(terminals) as connection:
            changed = self._apply(connection, incoming, source=source)
            if changed:
                registry = AgentRegistry(self.store)
                display = LedgerDisplay(self.store)
                entries = display_repair.load(connection)
                at = time.time()
                for agent in registry.list(incoming["repo_id"], connection=connection):
                    if agent["host"] != self.store.host:
                        continue
                    if incoming["field"] in {"mode", "thresholds"}:
                        terminals.append(agent["terminal_id"])
                    projection = display.projection(agent, connection=connection)
                    display_repair.defer(entries, agent["pane_id"],
                                         display_repair.fingerprint(agent, projection), at)
                    if agent["pane_id"] not in entries:
                        failed.append(agent["pane_id"])
                display_repair.save(connection, entries)
        result = {"applied": changed, **self.show(incoming["repo_id"])}
        if failed:
            for pane_id in failed:
                registry._display_failure("Display repair queue full; projection deferred for " + pane_id)
            result["warnings"] = [{"code": "display_refresh_failed", "panes": failed}]
        return result

    @staticmethod
    def _computed_from(agents: Sequence[Mapping[str, Any]], host: str, anchor: str) -> dict[str, str] | None:
        # An open empty anchor never elects a linked worktree, even if it is the
        # sole active agent. Ordinary ungrouped workspaces keep the sole-agent rule.
        candidates = (agents if len(agents) == 1 else [agent for agent in agents if agent["is_main_checkout"]])
        candidates = [agent for agent in candidates if agent["workspace_id"] == anchor]
        return {"host": host, "terminal_id": candidates[0]["terminal_id"]} if len(candidates) == 1 else None

    @staticmethod
    def _pin_from(connection: Any, repo_id: str, host: str, anchor: str,
                  agents: Sequence[Mapping[str, Any]]) -> dict[str, str] | None:
        explicit = RepoSettings.workspace_fields(connection, repo_id, host, anchor).get("main", {}).get("value")
        if explicit and explicit in [{"host": agent["host"], "terminal_id": agent["terminal_id"]} for agent in agents]:
            return explicit
        return None

    @staticmethod
    def _incumbent_from(connection: Any, repo_id: str, host: str, anchor: str,
                        agents: Sequence[Mapping[str, Any]]) -> dict[str, str] | None:
        row = connection.execute(
            "SELECT terminal_id FROM auto_main_incumbents WHERE repo_id=? AND host=? AND anchor_workspace_id=?",
            (repo_id, host, anchor)).fetchone()
        if row and any(agent["terminal_id"] == row["terminal_id"] and agent["workspace_id"] == anchor
                       for agent in agents):
            return {"host": host, "terminal_id": row["terminal_id"]}
        return None

    @staticmethod
    def _election(connection: Any, repo_id: str, host: str, workspace_id: str,
                  mode: str) -> tuple[dict[str, str] | None, str | None, dict[str, str] | None]:
        """Return (main, source, computed) from one scope scan; computed exists only in auto mode."""
        if mode == "off":
            return None, None, None
        anchor = RepoSettings.scope_workspace(connection, repo_id, host, workspace_id)
        agents = RepoSettings.scope_agents(connection, repo_id, host, anchor)
        computed = RepoSettings._computed_from(agents, host, anchor) if mode == "auto" else None
        pin = RepoSettings._pin_from(connection, repo_id, host, anchor, agents)
        if pin:
            return pin, "pinned", computed
        if mode != "auto":
            return None, None, None
        elected = RepoSettings._incumbent_from(connection, repo_id, host, anchor, agents) or computed
        return elected, "auto" if elected else None, computed

    def reconcile_restored_targets(self, connection: Any, at: float,
                                   live_terminals: set[str]) -> set[tuple[str, str, str]]:
        """Recover host-local settings only from an authoritative pane/agent sweep."""
        host = self.store.host
        changed: set[tuple[str, str, str]] = set()
        rows = connection.execute(
            "SELECT repo_id,workspace_id,field,value FROM workspace_settings WHERE host=? "
            "ORDER BY repo_id,workspace_id,field", (host,)).fetchall()
        for row in rows:
            repo_id, anchor, field = row["repo_id"], row["workspace_id"], row["field"]
            value = json.loads(row["value"])
            if not value:
                continue
            if field == "main":
                updated = self._restored_target(connection, repo_id, anchor, value, live_terminals)
            else:
                restored = {}
                for target in value:
                    replacement = self._restored_target(connection, repo_id, anchor, target, live_terminals)
                    restored[(replacement["host"], replacement["terminal_id"])] = replacement
                updated = list(restored.values())
            if updated == value:
                continue
            validate_setting({"repo_id": repo_id, "field": field, "value": updated, "version": 1,
                              "origin_host": host, "changed_by": "restore", "changed_at": at})
            self._write_workspace_setting(connection, repo_id, host, anchor, field, updated, "restore", at)
            changed.add((repo_id, host, anchor))
        return changed

    def reconcile_restored_incumbents(self, connection: Any, at: float,
                                      live_terminals: set[str]) -> set[tuple[str, str, str]]:
        """Carry an auto-elected main across a Herdr restore of the same pane.

        Herdr restore reissues terminal IDs. The incumbent follows only when its
        old terminal is gone and exactly one active agent of the same client now
        occupies the same repo, workspace and pane; otherwise the ordinary auto
        election decides, and no other session is picked in its place.
        """
        host = self.store.host
        changed: set[tuple[str, str, str]] = set()
        rows = connection.execute(
            "SELECT repo_id,anchor_workspace_id,terminal_id FROM auto_main_incumbents WHERE host=? "
            "ORDER BY repo_id,anchor_workspace_id", (host,)).fetchall()
        for row in rows:
            repo_id, anchor = row["repo_id"], row["anchor_workspace_id"]
            target = {"host": host, "terminal_id": row["terminal_id"]}
            replacement = self._restored_target(connection, repo_id, anchor, target, live_terminals)
            if replacement == target:
                continue
            old = self._target_agent(connection, target)
            new = self._target_agent(connection, replacement)
            if old is None or new is None or old["client"] != new["client"] or new["workspace_id"] != anchor:
                continue
            connection.execute("UPDATE auto_main_incumbents SET terminal_id=?,recorded_at=? "
                               "WHERE repo_id=? AND host=? AND anchor_workspace_id=?",
                               (replacement["terminal_id"], at, repo_id, host, anchor))
            changed.add((repo_id, host, anchor))
        return changed

    def _restored_target(self, connection: Any, repo_id: str, anchor: str, target: dict[str, str],
                         live_terminals: set[str]) -> dict[str, str]:
        host, terminal = target["host"], target["terminal_id"]
        if host != self.store.host or terminal in live_terminals or connection.execute(
                "SELECT 1 FROM terminal_slots WHERE host=? AND terminal_id=? AND present=1",
                (host, terminal)).fetchone():
            return target
        old = self._target_agent(connection, target)
        if (old is None or old["active"] or old["repo_id"] != repo_id
                or not old["workspace_id"] or not old["pane_id"]
                or self.scope_workspace(connection, repo_id, host, old["workspace_id"]) != anchor):
            return target
        candidates = connection.execute(
            "SELECT terminal_id FROM agents WHERE host=? AND repo_id=? AND workspace_id=? AND pane_id=? "
            "AND active=1 AND terminal_id<>? LIMIT 2",
            (host, repo_id, old["workspace_id"], old["pane_id"], terminal)).fetchall()
        return {"host": host, "terminal_id": candidates[0]["terminal_id"]} if len(candidates) == 1 else target

    def reconcile_auto_main(self, connection: Any, at: float, *,
                            authoritative: bool = True) -> set[tuple[str, str, str]]:
        """Maintain local election memory only inside the authoritative registry transaction.

        A caller-only refresh cannot tell a Herdr restore from a departure, so it
        leaves a stale incumbent (and its scope) for the next full sweep, which
        may carry it to the restored pane first.
        """
        host = self.store.host
        stored = {(row["repo_id"], row["anchor_workspace_id"]): row["terminal_id"] for row in connection.execute(
            "SELECT repo_id,anchor_workspace_id,terminal_id FROM auto_main_incumbents WHERE host=?", (host,))}
        anchors: dict[str, str] = {}
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # One pass gives each active scope the same agent order as scope_agents().
        for row in connection.execute("SELECT * FROM agents WHERE host=? AND active=1 ORDER BY workspace_id,terminal_id", (host,)):
            anchor = anchors.get(row["workspace_id"])
            if anchor is None:
                anchor = anchors[row["workspace_id"]] = self.scope_workspace(
                    connection, row["repo_id"], host, row["workspace_id"])
            groups.setdefault((row["repo_id"], anchor), []).append(dict(row))
        modes: dict[str, str] = {}
        changed: set[tuple[str, str, str]] = set()
        for key in groups.keys() | stored.keys():
            repo_id, anchor = key
            agents = groups.get(key, [])
            terminal = stored.get(key)
            valid = terminal is not None and any(
                agent["terminal_id"] == terminal and agent["workspace_id"] == anchor for agent in agents)
            if terminal is not None and not valid and not authoritative:
                continue
            if terminal is not None and not valid:
                connection.execute("DELETE FROM auto_main_incumbents WHERE repo_id=? AND host=? "
                                   "AND anchor_workspace_id=?", (repo_id, host, anchor))
                changed.add((repo_id, host, anchor))
            if valid or not agents:
                continue
            if repo_id not in modes:
                modes[repo_id] = self.fields(connection, repo_id).get("mode", {}).get("value", "off")
            if modes[repo_id] != "auto" or self._pin_from(connection, repo_id, host, anchor, agents):
                continue
            candidate = self._computed_from(agents, host, anchor)
            if candidate is not None:
                connection.execute("INSERT INTO auto_main_incumbents VALUES (?,?,?,?,?)",
                                   (repo_id, host, anchor, candidate["terminal_id"], at))
                changed.add((repo_id, host, anchor))
        return changed

    def main(self, connection: Any, repo_id: str, host: str, workspace_id: str) -> dict[str, str] | None:
        mode = self.fields(connection, repo_id).get("mode", {}).get("value", "off")
        return self._election(connection, repo_id, host, workspace_id, mode)[0]

    def role(self, agent: Mapping[str, Any], connection: Any = None) -> str | None:
        if connection is None:
            with self.store.read() as current:
                return self.role(agent, connection=current)
        fields = self.fields(connection, agent["repo_id"])
        mode = fields.get("mode", {}).get("value", "off")
        if mode == "off" or not agent["active"]:
            return None
        target = {"host": agent["host"], "terminal_id": agent["terminal_id"]}
        if self.main(connection, agent["repo_id"], agent["host"], agent["workspace_id"]) == target:
            return "main"
        scoped = self.workspace_fields(connection, agent["repo_id"], agent["host"], agent["workspace_id"])
        return "worker" if mode == "auto" or target in scoped.get("members", {}).get("value", []) else None
