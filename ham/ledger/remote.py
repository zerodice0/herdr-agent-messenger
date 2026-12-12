"""Authenticated-by-config SSH wire service and durable per-peer FIFO transport.

Peers are accident-prevention boundaries for the same user's SSH account, not an
independent authorization system. No SQLite or AGENTS replication occurs.
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import time
from typing import Any, Mapping

from ham.agents.directory import ssh_command, ssh_config_path, ssh_hosts, ssh_program_command
from ham.ledger.mail import Mailbox, payload_hash, validate_payload
from ham.ledger.settings import REPO_FIELDS, RepoSettings
from ham.ledger.status import AgentRegistry
from ham.ledger.store import (FINAL_STATES, STATE_RANK, LedgerError, LedgerStore, json_text,
                          public_receipt, queue_outbox, receipt, require_uuid, save_receipt)

PROTOCOL = 1
SSH_TIMEOUT_SECONDS = 20
PUMP_ADMISSION_SECONDS = 3
TRANSIENT_CODES = frozenset({"transport_unavailable", "host_unavailable", "ledger_unavailable", "busy"})
WIRE_COMMANDS = frozenset({"accept", "receipt", "setting", "withdraw"})
# Explicit protocol-1 union of routing, collaboration preflight, and Mailbox
# consumers. session_ref is required by old/current exact-session safety checks.
STATUS_AGENT_FIELDS = (
    "agent_id", "host", "terminal_id", "workspace_id", "pane_id", "session_ref",
    "generation", "client", "repo_id", "is_main_checkout", "alias", "active",
    "extension_present", "last_ham_label", "first_seen", "last_seen",
    "turn_state", "phase", "summary", "status_updated_at", "role", "role_workspace_id",
)
STATUS_DEVICE_FIELDS = ("kind", "label", "device_id", "claimed_at", "attached", "member")


class SSHTransport:
    def __init__(self, store: LedgerStore, environment: Mapping[str, str] | None = None) -> None:
        self.store = store
        self.environment = environment

    def _run(self, command: list[str], data: Mapping[str, Any] | None = None, *,
             timeout: float = SSH_TIMEOUT_SECONDS) -> dict[str, Any]:
        values = os.environ if self.environment is None else self.environment
        executable = shutil.which(command[0], path=values.get("PATH", os.defpath))
        if executable is None or not os.path.isabs(executable):
            raise LedgerError("transport_unavailable", "SSH executable is unavailable in the configured absolute PATH.")
        try:
            result = subprocess.run([executable, *command[1:]], input=None if data is None else json_text(data),
                                    capture_output=True, text=True, timeout=timeout, check=False, env=values)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise LedgerError("transport_unavailable", str(error)) from None
        try:
            response = json.loads(result.stdout)
            if not isinstance(response, dict):
                raise ValueError
        except (ValueError, RecursionError):
            raise LedgerError("transport_unavailable" if result.returncode == 255 else "invalid_wire_response",
                              result.stderr.strip() or "Remote endpoint did not return one JSON object.") from None
        if "error" in response:
            error = response["error"]
            if not isinstance(error, dict):
                raise LedgerError("invalid_wire_response", "Remote error must use the public JSON error object.")
            raise LedgerError(str(error.get("code", "remote_error")), str(error.get("message", "Remote refusal.")))
        if result.returncode:
            raise LedgerError("transport_unavailable", result.stderr.strip() or "SSH command failed.")
        return response

    def _allowed(self, alias: str) -> None:
        if alias not in ssh_hosts(self.environment):
            raise LedgerError("host_not_configured", "SSH alias is not in HAM's configured concrete-host allowlist.")

    def discover(self, alias: str, *, remote_root: str | None = None,
                 remote_ledger_dir: str = "", remote_socket: str = "") -> dict[str, Any]:
        self._allowed(alias)
        if remote_root is None:
            payload = self._run(ssh_command(alias, ["plugin", "list", "--json", "--plugin", "herdr.agent-messenger"],
                                           config_path=ssh_config_path(self.environment)))
            try:
                remote_root = payload["result"]["plugins"][0]["plugin_root"]
            except (KeyError, IndexError, TypeError):
                raise LedgerError("remote_root_unavailable", "Remote Herdr did not report result.plugins[0].plugin_root.") from None
        if not isinstance(remote_root, str) or not PurePosixPath(remote_root).is_absolute():
            raise LedgerError("invalid_remote_root", "Remote HAM root must be an absolute checkout path.")
        if remote_ledger_dir and not PurePosixPath(remote_ledger_dir).is_absolute():
            raise LedgerError("invalid_remote_ledger", "Remote isolated ledger directory must be absolute.")
        if remote_socket and not PurePosixPath(remote_socket).is_absolute():
            raise LedgerError("invalid_remote_socket", "Remote isolated socket must be absolute.")
        peer = {"ssh_alias": alias, "remote_ham_root": remote_root,
                "remote_ledger_dir": remote_ledger_dir, "remote_socket": remote_socket}
        doctor = self._invoke(peer, "doctor")
        if doctor.get("protocol") != PROTOCOL:
            raise LedgerError("unsupported_protocol", "Remote checkout does not support mailbox protocol 1.")
        try:
            identity = doctor["host"]
            require_uuid(identity["uuid"], "host_uuid")
            if not isinstance(identity["canonical_name"], str) or not identity["canonical_name"]:
                raise KeyError
        except (KeyError, TypeError):
            raise LedgerError("invalid_host", "Remote doctor did not provide a canonical host and UUID.") from None
        return {**peer, "canonical_name": identity["canonical_name"], "uuid": identity["uuid"]}

    def _invoke(self, peer: Mapping[str, Any], command: str,
                data: Mapping[str, Any] | None = None, *, timeout: float = SSH_TIMEOUT_SECONDS) -> dict[str, Any]:
        self._allowed(peer["ssh_alias"])
        arguments = ["env"]
        if peer.get("remote_ledger_dir"):
            arguments.append("HERDR_AGENT_LEDGER_DIR=" + peer["remote_ledger_dir"])
        if peer.get("remote_socket"):
            arguments.append("HERDR_SOCKET_PATH=" + peer["remote_socket"])
        values = self.environment if self.environment is not None else os.environ
        if peer.get("remote_ledger_dir") and values.get("HERDR_AGENT_LEDGER_AUTOSTART") == "0":
            arguments.append("HERDR_AGENT_LEDGER_AUTOSTART=0")
        arguments += ["python3", "-m", "ham", "cli", "ledger", command]
        if command == "status-export":
            arguments.append("--wire")
        return self._run(ssh_program_command(peer["ssh_alias"], arguments,
                                            config_path=ssh_config_path(self.environment),
                                            cwd=peer["remote_ham_root"]), data, timeout=timeout)

    def call(self, peer: Mapping[str, Any], command: str,
             payload: Mapping[str, Any], *, timeout: float = SSH_TIMEOUT_SECONDS) -> dict[str, Any]:
        envelope = {"protocol": PROTOCOL, "transport_host": self.store.host,
                    "transport_uuid": self.store.host_uuid, "payload": payload}
        result = self._invoke(peer, command, envelope, timeout=timeout)
        if result.get("protocol") != PROTOCOL:
            raise LedgerError("unsupported_protocol", "Remote endpoint did not return mailbox protocol 1.")
        return result


class RemoteLedger:
    def __init__(self, store: LedgerStore, environment: Mapping[str, str] | None = None,
                 transport: Any = None) -> None:
        self.store = store
        self.environment = environment
        self.transport = transport or SSHTransport(store, environment)

    def peers(self) -> list[dict[str, Any]]:
        with self.store.read() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT p.*,coalesce(o.remote_ledger_dir,'') AS remote_ledger_dir,"
                "coalesce(o.remote_socket,'') AS remote_socket FROM peers p "
                "LEFT JOIN peer_options o USING(canonical_name) ORDER BY p.canonical_name")]

    def add_peer(self, *, canonical_name: str, uuid: str, ssh_alias: str,
                 remote_ham_root: str, remote_ledger_dir: str = "", remote_socket: str = "") -> dict[str, Any]:
        require_uuid(uuid, "host_uuid")
        if canonical_name == self.store.host or uuid == self.store.host_uuid:
            raise LedgerError("self_peer", "The local host cannot be registered as a peer.")
        if not canonical_name or not remote_ham_root or not PurePosixPath(remote_ham_root).is_absolute():
            raise LedgerError("invalid_peer", "Canonical name and absolute remote checkout root are required.")
        if ((remote_ledger_dir and not PurePosixPath(remote_ledger_dir).is_absolute()) or
                (remote_socket and not PurePosixPath(remote_socket).is_absolute())):
            raise LedgerError("invalid_peer", "Remote ledger/socket overrides must be absolute.")
        if ssh_alias not in ssh_hosts(self.environment):
            raise LedgerError("host_not_configured", "SSH alias is not in the existing HAM SSH allowlist.")
        with self.store.transaction() as connection:
            existing = connection.execute("SELECT uuid FROM peers WHERE canonical_name=?", (canonical_name,)).fetchone()
            reused_uuid = connection.execute("SELECT canonical_name FROM peers WHERE uuid=?", (uuid,)).fetchone()
            if (existing and existing[0] != uuid) or (reused_uuid and reused_uuid[0] != canonical_name):
                raise LedgerError("peer_identity_conflict", "A registered canonical host/UUID cannot silently change.")
            connection.execute("INSERT INTO peers VALUES (?,?,?,?) ON CONFLICT(canonical_name) DO UPDATE SET "
                               "ssh_alias=excluded.ssh_alias,remote_ham_root=excluded.remote_ham_root",
                               (canonical_name, uuid, ssh_alias, remote_ham_root))
            connection.execute("INSERT INTO peer_options VALUES (?,?,?) ON CONFLICT(canonical_name) DO UPDATE SET "
                               "remote_ledger_dir=excluded.remote_ledger_dir,remote_socket=excluded.remote_socket",
                               (canonical_name, remote_ledger_dir, remote_socket))
            # Bootstrap only settings. Agent/status records are always queried live.
            if existing is None:
                repos = [row[0] for row in connection.execute("SELECT repo_id FROM repos WHERE repo_id NOT LIKE 'local:%'")]
                for repo_id in repos:
                    for field, setting in RepoSettings.fields(connection, repo_id).items():
                        if field in REPO_FIELDS:
                            queue_outbox(connection, canonical_name, "setting", setting)
        return next(peer for peer in self.peers() if peer["canonical_name"] == canonical_name)

    def peer(self, address_host: str) -> dict[str, Any]:
        matches = [peer for peer in self.peers() if address_host in {peer["canonical_name"], peer["ssh_alias"]}]
        if len(matches) != 1:
            raise LedgerError("peer_not_configured", "Address host must identify one canonical peer or its SSH alias.")
        return matches[0]

    def envelope(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return {"protocol": PROTOCOL, "transport_host": self.store.host,
                "transport_uuid": self.store.host_uuid, "payload": dict(payload)}

    def authenticate(self, envelope: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        if (not isinstance(envelope, Mapping) or
                set(envelope) != {"protocol", "transport_host", "transport_uuid", "payload"} or
                type(envelope["protocol"]) is not int or envelope["protocol"] != PROTOCOL):
            raise LedgerError("unsupported_protocol", "Expected a protocol 1 transport envelope.")
        if (not isinstance(envelope["transport_host"], str) or not envelope["transport_host"] or
                not isinstance(envelope["transport_uuid"], str)):
            raise LedgerError("peer_identity_conflict", "Transport identity must name a registered peer.")
        with self.store.read() as connection:
            peer = connection.execute("SELECT uuid,ssh_alias FROM peers WHERE canonical_name=?",
                                      (envelope["transport_host"],)).fetchone()
        if peer is None or peer["uuid"] != envelope["transport_uuid"]:
            raise LedgerError("peer_identity_conflict", "Transport canonical name/UUID does not match a registered peer.")
        # This is still an asserted identity, not proof of the caller's SSH key.
        # Revoking an alias in the SSH allowlist must also revoke inbound claims.
        if peer["ssh_alias"] not in ssh_hosts(self.environment):
            raise LedgerError("host_not_configured", "Transport peer is no longer in HAM's SSH allowlist.")
        if not isinstance(envelope["payload"], dict):
            raise LedgerError("invalid_request", "Wire payload must be a JSON object.")
        return envelope["transport_host"], envelope["payload"]

    def receive(self, command: str, envelope: Mapping[str, Any]) -> dict[str, Any]:
        source, payload = self.authenticate(envelope)
        if command == "accept":
            result = self.accept(payload, source)
        elif command == "receipt":
            with self.store.transaction() as connection:
                result = self.apply_receipt(connection, payload, source)
        elif command == "setting":
            result = RepoSettings(self.store, environment=self.environment).accept(payload, source)
        elif command == "withdraw":
            result = self.accept_withdraw(payload, source)
        elif command == "status-export":
            result = self.status_export(payload.get("repo_id"), resources=payload.get("resources") is True, wire=True)
        else:
            raise LedgerError("invalid_command", "Unsupported wire command.")
        return {"protocol": PROTOCOL, **result}

    def status_export(self, repo_id: str | None = None, *, resources: bool = False,
                      resource_scanner: Any = None, wire: bool = False) -> dict[str, Any]:
        all_agents = AgentRegistry(self.store).list()
        agents = [agent for agent in all_agents if repo_id is None or agent["repo_id"] == repo_id]
        from ham.ledger.devices import device_rows, emulator_limit
        servers: dict[str, list[dict[str, Any]]] = {}
        host_resources = None
        if resources:
            from ham.ops import resource_scan as resource_scan
            scanned = (resource_scanner or resource_scan.scan_host_resources)()
            servers, host_resources = resource_scan.attribute(
                scanned["listeners"], scanned["serve"], all_agents, host=self.store.host,
                listener_endpoints=scanned.get("listener_endpoints"))
        with self.store.read() as connection:
            claims = device_rows(connection)
            workspaces = [dict(row) for row in connection.execute(
                "SELECT host,workspace_id,label FROM workspaces WHERE host=? ORDER BY workspace_id",
                (self.store.host,))]
            counts = {(row["recipient_host"], row["recipient_terminal_id"], row["recipient_repo_id"]): row["unread"]
                      for row in connection.execute(
                          "SELECT recipient_host,recipient_terminal_id,recipient_repo_id,count(*) AS unread "
                          "FROM deliveries WHERE state IN ('queued','delivering') "
                          "GROUP BY recipient_host,recipient_terminal_id,recipient_repo_id")}
        exported = [{**{key: agent[key] for key in STATUS_AGENT_FIELDS
                       if key in agent and (not wire or key != "last_ham_label")},
                     "unread": counts.get((agent["host"], agent["terminal_id"], agent["repo_id"]), 0),
                     "devices": [{key: row[key] for key in STATUS_DEVICE_FIELDS if key in row}
                                 for row in claims if not row["stale"]
                                 and row["holder"]["agent_id"] == agent["agent_id"]],
                     **({"servers": servers.get(agent["agent_id"], [])} if resources else {})}
                    for agent in agents]
        result = {"host": {"canonical_name": self.store.host, "uuid": self.store.host_uuid},
                  "agents": exported, "workspaces": workspaces}
        if host_resources is not None:
            device_observations = scanned.get("devices_observed")
            try:
                limit = emulator_limit(self.environment)
            except LedgerError as error:
                if error.code != "invalid_config":
                    raise
                limit = None
                device_observations = {**(device_observations or {}),
                                       "error": "; ".join(filter(None, (
                                           (device_observations or {}).get("error"),
                                           f"{error.code}: {error.message}")))}
            result["resources"] = {"servers_unowned": host_resources["unowned_served"],
                                   "dead_serve": host_resources["dead_serve"],
                                   "stale_devices": [row for row in claims if row["stale"]],
                                   "device_claims": claims,
                                   "devices_observed": device_observations,
                                   "emu_limit": limit,
                                   "error": scanned["error"]}
        return result

    def query_status(self, host: str, repo_id: str | None = None, *,
                     refresh: bool = True, resources: bool = False) -> dict[str, Any]:
        peer = self.peer(host)
        payload: dict[str, Any] = {"repo_id": repo_id}
        if not refresh:
            payload["refresh"] = False
        if resources:
            payload["resources"] = True
        result = self.transport.call(peer, "status-export", payload)
        if result.get("host") != {"canonical_name": peer["canonical_name"], "uuid": peer["uuid"]}:
            raise LedgerError("peer_identity_conflict", "Live status endpoint identity has changed.")
        from ham.ledger.status import sanitize_agent_status
        result["agents"] = [sanitize_agent_status(agent) for agent in result.get("agents", [])]
        return result

    def resolve_recipient(self, address: str, sender: Mapping[str, Any]) -> dict[str, Any]:
        if address == "main":
            with self.store.read() as connection:
                selected = RepoSettings(self.store).main(
                    connection, sender["repo_id"], sender["host"], sender["workspace_id"])
                agent = (connection.execute(
                    "SELECT * FROM agents WHERE host=? AND terminal_id=? AND active=1",
                    (selected["host"], selected["terminal_id"])).fetchone()
                    if selected is not None else None)
            if agent is None:
                raise LedgerError(
                    "main_unresolved",
                    f"No main is available in workspace {sender['workspace_id']} on {sender['host']}.")
            return {**dict(agent), "recipient_address": "main"}
        if address.startswith("main@"):
            host, selector = self.store.host, address[len("main@"):]
        else:
            host, separator, label = address.partition("/")
            if not separator or not host or not label:
                raise LedgerError("invalid_address", "Mailbox address must be main, [HOST/]main@REPO or HOST/LABEL.")
            selector = label[len("main@"):] if label.startswith("main@") else None
            if selector is None and "/" in label:
                raise LedgerError("invalid_address", "Mailbox address must be main, [HOST/]main@REPO or HOST/LABEL.")
        if selector is not None and (not selector or any(not part for part in selector.split("/"))):
            raise LedgerError("invalid_address", "Repository main addresses require a nonempty repository identity.")
        if host in {"local", self.store.host}:
            agents = self.status_export()["agents"] if selector is not None else AgentRegistry(self.store).list()
        else:
            agents = self.query_status(host, None)["agents"]
        if selector is not None:
            repos = sorted({agent["repo_id"] for agent in agents})
            matches = [repo for repo in repos if repo == selector]
            if not matches:
                matches = [repo for repo in repos if repo.endswith("/" + selector)]
            if len(matches) > 1:
                raise LedgerError("repo_ambiguous", f"Repository {selector!r} matches: {', '.join(matches)}.")
            mains = [agent for agent in agents if matches and agent["repo_id"] == matches[0]
                     and agent.get("role") == "main"]
            if not mains:
                raise LedgerError("main_unresolved", f"No main is available for repository {selector!r} on {host}.")
            groups = {agent.get("role_workspace_id", agent["workspace_id"]) for agent in mains}
            if len(groups) > 1:
                workspaces = ", ".join(sorted(groups))
                raise LedgerError("main_ambiguous",
                                  f"Repository {matches[0]!r} has mains in role scopes {workspaces} on {host}.")
            return {**mains[0], "recipient_address": address}
        matches = [agent for agent in agents if agent["alias"] == label]
        if not matches:
            raise LedgerError("agent_not_found", "Recipient label must identify one live agent.")
        if len(matches) > 1:
            candidates = ", ".join(sorted(
                f"{agent['host']}/{agent['alias']} (repo {agent['repo_id']})" for agent in matches))
            raise LedgerError("agent_ambiguous", f"Recipient label matches multiple live agents: {candidates}.")
        return matches[0]

    def submit(self, connection: Any, value: Mapping[str, Any], *, upstream: str | None = None,
               resolved: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Store once; new main addresses already carry their concrete target."""
        digest = payload_hash(value)
        old = connection.execute("SELECT payload_hash FROM dedupe_receipts WHERE message_id=?", (value["message_id"],)).fetchone()
        if old:
            if old[0] != digest:
                raise LedgerError("message_conflict", "This UUID already identifies a different immutable message.")
            return public_receipt(receipt(connection, value["message_id"]))
        if value["recipient_terminal_id"] is None and value["recipient_address"] == "main":
            raise LedgerError("legacy_symbolic_main",
                              "Legacy symbolic --to main is unsupported; upgrade every host before using --to main across hosts.")
        target = dict(resolved or {key: value[key] for key in ("recipient_host", "recipient_terminal_id", "recipient_address")})
        if "recipient_repo_id" in value:
            target["recipient_repo_id"] = value["recipient_repo_id"]
        forward = target["recipient_host"] if target["recipient_host"] != self.store.host else None
        if forward:
            self.peer(forward)
        result = Mailbox(self.store)._enqueue(connection, value, resolved=target, upstream=upstream, forward=forward)
        if forward and result["state"] not in FINAL_STATES:
            queue_outbox(connection, forward, "message", {"message": dict(value), "resolved": target}, value["message_id"])
        return public_receipt(result)

    def accept(self, payload: Mapping[str, Any], source: str) -> dict[str, Any]:
        if set(payload) != {"message", "resolved"} or not isinstance(payload["message"], dict):
            raise LedgerError("invalid_message", "Accept requires immutable message and a routing resolution.")
        value = validate_payload(payload["message"])
        # Validate normalized presentation before entering a bell-producing
        # transaction, but preserve original wire bytes for protocol-1 receipts.
        validate_payload(value, peer=True)
        if value["recipient_terminal_id"] is None and value["recipient_address"] == "main":
            raise LedgerError("legacy_symbolic_main",
                              "Legacy symbolic --to main is unsupported; upgrade every host before using --to main across hosts.")
        resolved = payload["resolved"]
        route_fields = ("recipient_host", "recipient_terminal_id", "recipient_address")
        if "recipient_repo_id" in value:
            route_fields += ("recipient_repo_id",)
        if not isinstance(resolved, dict) or set(resolved) != set(route_fields):
            raise LedgerError("invalid_recipient", "Invalid routing resolution.")
        if resolved["recipient_host"] != self.store.host:
            raise LedgerError("wrong_host", "An accept endpoint cannot forward an arbitrary concrete host.")
        if resolved != {key: value[key] for key in route_fields}:
            raise LedgerError("invalid_recipient", "Concrete routing cannot alter the immutable message recipient.")
        configured = {peer["canonical_name"] for peer in self.peers()
                      if peer["ssh_alias"] in ssh_hosts(self.environment)}
        if source not in configured or value["origin_host"] not in configured:
            raise LedgerError("wrong_origin", "Mail requires a configured source and a configured remote origin.")
        with self.store.transaction((resolved["recipient_terminal_id"],)) as connection:
            return self.submit(connection, value, upstream=source, resolved=resolved)

    def apply_receipt(self, connection: Any, incoming: Mapping[str, Any], source: str) -> dict[str, Any]:
        message_id = require_uuid(incoming.get("message_id"))
        old = connection.execute("SELECT * FROM dedupe_receipts WHERE message_id=?", (message_id,)).fetchone()
        if old is None:
            raise LedgerError("message_not_found", "Receipt has no originating/relay message.")
        if incoming.get("payload_hash") != old["payload_hash"] or incoming.get("origin_host") != old["origin_host"]:
            raise LedgerError("message_conflict", "Receipt immutable hash/origin does not match.")
        route = connection.execute("SELECT * FROM message_routes WHERE message_id=?", (message_id,)).fetchone()
        current = receipt(connection, message_id)
        if route is None or route["forward_host"] != source:
            raise LedgerError("wrong_receipt_host", "Receipt did not come through this message's saved route.")
        state = incoming.get("state")
        if state not in STATE_RANK:
            raise LedgerError("invalid_receipt", "Only public delivery states are accepted.")
        confirmation_source = incoming.get("confirmation_source")
        incoming_evidence = incoming.get("evidence")
        if confirmation_source is not None and confirmation_source not in ("native", "operator"):
            raise LedgerError("invalid_receipt", "Receipt confirmation_source must be native, operator, or null.")
        if incoming_evidence is not None and not isinstance(incoming_evidence, str):
            raise LedgerError("invalid_receipt", "Receipt evidence must be text or null.")
        if confirmation_source == "operator" and (
                not isinstance(incoming_evidence, str) or not incoming_evidence.strip()):
            raise LedgerError("invalid_receipt", "Operator confirmation requires evidence.")
        if state != "pending" and incoming.get("authoritative_host") != incoming.get("recipient_host"):
            raise LedgerError("invalid_receipt", "A public advancement requires the authoritative final host.")
        # A local authoritative receiver owns its claim/ACK lifecycle.
        if current["authoritative"] and current["recipient_host"] == self.store.host:
            return public_receipt(current)
        if (route["resolution_terminal"] is not None and
                (incoming.get("recipient_host"), incoming.get("recipient_terminal_id"), incoming.get("recipient_address")) !=
                (route["resolution_host"], route["resolution_terminal"], route["resolution_address"])):
            raise LedgerError("invalid_receipt", "A resolved message cannot change its recipient terminal/address.")
        # Already-final states cannot conflict-transition, even to a higher rank.
        # Internal claim states are not public receipt ranks; preserve them.
        if current["state"] not in STATE_RANK:
            return public_receipt(current)
        if current["state"] in FINAL_STATES or STATE_RANK[state] < STATE_RANK[current["state"]]:
            return public_receipt(current)
        if current["state"] == "delivered" and state not in {"delivered", "handled"}:
            return public_receipt(current)
        if state == current["state"] and incoming.get("updated_at", 0) <= current["updated_at"]:
            return public_receipt(current)
        if incoming.get("recipient_terminal_id") is None and state not in {"pending", "withdrawn"}:
            raise LedgerError("invalid_receipt", "Final recipient resolution must identify a terminal.")
        row = connection.execute("SELECT 1 FROM messages WHERE message_id=?", (message_id,)).fetchone()
        if row is None:
            return public_receipt(current)
        at = incoming.get("updated_at", time.time())
        delivered_at = current["delivered_at"] or incoming.get("delivered_at")
        handled_at = current["handled_at"] or incoming.get("handled_at")
        existing_confirmation = current.get("confirmation_source")
        existing_evidence = current.get("evidence")
        if existing_confirmation == "operator" and confirmation_source != "operator":
            confirmation_source, evidence = existing_confirmation, existing_evidence
        elif confirmation_source is None:
            confirmation_source, evidence = existing_confirmation, existing_evidence
        else:
            evidence = incoming_evidence if incoming_evidence is not None else existing_evidence
        via = current.get("via") or incoming.get("via")
        delivered_agent_id = current.get("delivered_agent_id") or incoming.get("delivered_agent_id")
        connection.execute("UPDATE deliveries SET state=?,recipient_host=?,recipient_terminal_id=?,recipient_address=?,"
                           "hold_reason=?,via=?,delivered_agent_id=?,delivered_at=?,handled_at=?,confirmation_source=?,evidence=?,updated_at=?,"
                           "withdraw_requested=CASE WHEN ? THEN 0 ELSE withdraw_requested END WHERE message_id=?",
                           (state, incoming["recipient_host"], incoming.get("recipient_terminal_id"), incoming["recipient_address"],
                            incoming.get("hold_reason"), via, delivered_agent_id, delivered_at,
                            handled_at, confirmation_source, evidence, at, state in {"delivered", *FINAL_STATES}, message_id))
        if incoming.get("recipient_terminal_id") is not None:
            connection.execute("UPDATE message_routes SET resolution_host=?,resolution_terminal=?,resolution_address=? WHERE message_id=?",
                               (incoming["recipient_host"], incoming["recipient_terminal_id"], incoming["recipient_address"], message_id))
        if state in FINAL_STATES:
            connection.execute("UPDATE messages SET final_at=coalesce(final_at,?) WHERE message_id=?", (at, message_id))
        return public_receipt(save_receipt(connection, message_id))

    def withdraw_copy(self, connection: Any, message_id: str) -> dict[str, Any]:
        current = receipt(connection, message_id)
        if current["state"] in FINAL_STATES:
            return {**public_receipt(current), "withdrawn": current["state"] == "withdrawn"}
        if current["state"] == "delivered":
            return {**public_receipt(current), "withdrawn": False, "reason": "already_delivered"}
        route = connection.execute("SELECT * FROM message_routes WHERE message_id=?", (message_id,)).fetchone()
        items = connection.execute("SELECT * FROM outbox WHERE message_id=? AND kind='message'", (message_id,)).fetchall()
        if items and all(item["attempts"] == 0 and item["state"] == "pending" for item in items):
            connection.execute("UPDATE outbox SET state='cancelled' WHERE message_id=? AND kind='message' AND state='pending'", (message_id,))
            at = time.time()
            connection.execute("UPDATE deliveries SET state='withdrawn',updated_at=?,withdraw_requested=0 WHERE message_id=?", (at, message_id))
            connection.execute("UPDATE messages SET final_at=coalesce(final_at,?) WHERE message_id=?", (at, message_id))
            connection.execute("INSERT OR IGNORE INTO withdraw_tombstones VALUES (?,?,?)", (message_id, current["origin_host"], at))
            return {**public_receipt(save_receipt(connection, message_id)), "withdrawn": True}
        if not current["withdraw_requested"]:
            connection.execute("UPDATE deliveries SET withdraw_requested=1 WHERE message_id=?", (message_id,))
            queue_outbox(connection, route["forward_host"], "withdraw", public_receipt(current), message_id)
        return {**public_receipt(receipt(connection, message_id)), "withdrawn": False, "withdraw_requested": True}

    def accept_withdraw(self, payload: Mapping[str, Any], source: str) -> dict[str, Any]:
        message_id = require_uuid(payload.get("message_id"))
        origin = payload.get("origin_host")
        terminals: list[str] = []
        with self.store.transaction(terminals) as connection:
            route = connection.execute("SELECT * FROM message_routes WHERE message_id=?", (message_id,)).fetchone()
            old = connection.execute("SELECT * FROM dedupe_receipts WHERE message_id=?", (message_id,)).fetchone()
            mailbox = Mailbox(self.store)
            if old:
                if payload.get("payload_hash") != old["payload_hash"] or origin != old["origin_host"]:
                    raise LedgerError("message_conflict", "Withdrawal hash/origin does not match this message.")
                if route and route["receipt_host"] != source:
                    raise LedgerError("wrong_origin", "Withdrawal did not follow the saved upstream route.")
                result = mailbox._withdraw(connection, message_id, origin_host=origin)
                if result.get("recipient_terminal_id"):
                    terminals.append(result["recipient_terminal_id"])
                return public_receipt(result)
            if source != origin:
                raise LedgerError("wrong_origin", "Unknown withdrawal requires the message origin.")
            compact = {key: payload.get(key) for key in ("message_id", "origin_host", "payload_hash", "recipient_address",
                       "recipient_host", "recipient_terminal_id", "via", "delivered_agent_id", "delivered_at", "handled_at")}
            compact.update(state="withdrawn", hold_reason=None, authoritative=1, authoritative_host=self.store.host,
                           recipient_host=self.store.host, updated_at=time.time(), withdraw_requested=0)
            if not isinstance(compact["payload_hash"], str) or len(compact["payload_hash"]) != 64:
                raise LedgerError("invalid_withdraw", "Unknown withdrawal must include its immutable message hash.")
            # The absence decision, origin tombstone and immutable hash receipt
            # commit together; accept/claim cannot slip between these writes.
            mailbox._withdraw(connection, message_id, origin_host=origin)
            connection.execute("INSERT INTO dedupe_receipts VALUES (?,?,?,?,?)",
                               (message_id, compact["payload_hash"], origin, json_text(compact), compact["updated_at"]))
            return {**compact, "withdrawn": True}

    def outbox(self) -> list[dict[str, Any]]:
        with self.store.read() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM outbox ORDER BY target_host,peer_seq")]

    def retry(self, item_id: str) -> dict[str, Any]:
        require_uuid(item_id, "item_id")
        with self.store.transaction() as connection:
            row = connection.execute("SELECT state FROM outbox WHERE item_id=?", (item_id,)).fetchone()
            if row is None:
                raise LedgerError("outbox_not_found", "No such outbox item exists.")
            if row[0] not in {"failed", "pending"}:
                raise LedgerError("outbox_final", "Sent/cancelled items are not replayed by retry.")
            connection.execute("UPDATE outbox SET state='pending',next_try_at=0,last_error=NULL WHERE item_id=?", (item_id,))
        return {"item_id": item_id, "state": "pending"}

    def pending_backlog(self, *, now: float | None = None) -> dict[str, dict[str, int]]:
        from ham.ledger.store import pending_outbox_backlog
        with self.store.read() as connection:
            return pending_outbox_backlog(connection, now=now)

    def pump(self, *, now: float | None = None, limit: int = 100,
             budget_seconds: float | None = None) -> dict[str, int]:
        """Admit calls for three seconds, then drain within the SSH timeout.

        An explicit budget bounds both admission and completion. Only this
        flock-owning caller changes SQLite. Timed-out calls may have reached a
        peer; retry uses the same immutable identity, never a new mail.
        """
        at = time.time() if now is None else now
        started = time.monotonic()
        admission_seconds = PUMP_ADMISSION_SECONDS if budget_seconds is None else max(0, budget_seconds)
        admission_deadline = started + admission_seconds
        deadline = admission_deadline + (SSH_TIMEOUT_SECONDS if budget_seconds is None else 0)
        totals = {"sent": 0, "failed": 0, "deferred": 0}
        blocked: set[str] = set()
        attempted_count = 0
        executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ham-outbox")
        pending = {}

        def transmit(item: Any) -> dict[str, Any]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LedgerError("transport_unavailable", "Outbox sweep deadline reached.")
            peer = self.peer(item["target_host"])
            command = {"message": "accept", "receipt": "receipt", "setting": "setting", "withdraw": "withdraw"}[item["kind"]]
            payload = json.loads(item["payload"])
            if isinstance(self.transport, SSHTransport):
                return self.transport.call(peer, command, payload, timeout=min(SSH_TIMEOUT_SECONDS, remaining))
            return self.transport.call(peer, command, payload)

        def defer_or_fail(item: Any, error: LedgerError) -> None:
            transient = error.code in TRANSIENT_CODES
            message = error.message
            if transient:
                message = (f"Peer {item['target_host']}, outbox item {item['item_id']}, "
                           f"attempt {item['attempts'] + 1}: {message} "
                           "Remote commit is uncertain. Retry the original item with "
                           f"ledger retry --item {item['item_id']}.")
            failed_at = time.time() if now is None else now
            with self.store.transaction() as connection:
                connection.execute("UPDATE outbox SET state=?,last_error=?,next_try_at=? WHERE item_id=? AND state='pending'",
                                   ("pending" if transient else "failed",
                                    json_text({"code": error.code, "message": message}),
                                    failed_at + min(300, 2 ** min(item["attempts"] + 1, 9)), item["item_id"]))
            if transient:
                blocked.add(item["target_host"])
                totals["deferred"] += 1
            else:
                totals["failed"] += 1

        try:
            while True:
                if time.monotonic() >= deadline:
                    for future, item in pending.items():
                        future.cancel()
                        defer_or_fail(item, LedgerError("transport_unavailable", "Outbox sweep deadline reached."))
                    break
                if attempted_count < limit and time.monotonic() < admission_deadline:
                    with self.store.read() as connection:
                        rows = connection.execute("SELECT o.* FROM outbox o WHERE o.state='pending' AND NOT EXISTS "
                                                  "(SELECT 1 FROM outbox earlier WHERE earlier.target_host=o.target_host AND "
                                                  "earlier.state='pending' AND earlier.peer_seq<o.peer_seq) ORDER BY o.target_host").fetchall()
                    active_peers = {item["target_host"] for item in pending.values()}
                    candidates = [row for row in rows if row["target_host"] not in blocked
                                  and row["target_host"] not in active_peers and row["next_try_at"] <= at]
                    available = min(4 - len(pending), limit - attempted_count)
                    for item in candidates[:available]:
                        if time.monotonic() >= admission_deadline:
                            break
                        with self.store.transaction() as connection:
                            attempted = connection.execute("UPDATE outbox SET attempts=attempts+1 WHERE item_id=? AND state='pending'",
                                                           (item["item_id"],)).rowcount
                        if attempted:
                            attempted_count += 1
                            pending[executor.submit(transmit, item)] = item
                if not pending:
                    break
                completed, _ = wait(pending, timeout=max(0, deadline - time.monotonic()),
                                    return_when=FIRST_COMPLETED)
                if not completed or time.monotonic() >= deadline:
                    for future, item in pending.items():
                        future.cancel()
                        defer_or_fail(item, LedgerError("transport_unavailable", "Outbox sweep deadline reached."))
                    break
                for future in completed:
                    item = pending.pop(future)
                    try:
                        response = future.result()
                        with self.store.transaction() as connection:
                            if item["kind"] in {"message", "withdraw"}:
                                self.apply_receipt(connection, response, item["target_host"])
                            connection.execute("UPDATE outbox SET state='sent',last_error=NULL WHERE item_id=? AND state='pending'",
                                               (item["item_id"],))
                        totals["sent"] += 1
                    except LedgerError as error:
                        defer_or_fail(item, error)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        return totals
