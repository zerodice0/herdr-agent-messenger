"""Mailbox CLI adapter shared by the skill launcher, plugin events and runtimes."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any, Mapping

from ham.ledger.mail import Mailbox
from ham.ledger.status import AgentRegistry, claude_foreground_pid, live_snapshot, repository_identity
from ham.ledger.store import LedgerError, LedgerStore, runtime_budget
from ham.ledger.remote import RemoteLedger, SSHTransport
from ham.ledger.worker import ensure_after_mutation, ensure_worker, run_worker, worker_status

COMMANDS = frozenset({"mail", "inbox", "repo", "ledger", "runtime", "device"})


def add_parsers(subparsers: Any) -> None:
    device = subparsers.add_parser("device", help="Claim and inspect generation-owned device occupancy.")
    devices = device.add_subparsers(dest="device_command", required=True)
    claim = devices.add_parser("claim", help="Claim a device; --force only on explicit user instruction.")
    claim.add_argument("kind", choices=("phone", "emu"))
    claim.add_argument("device")
    claim.add_argument("--label")
    claim.add_argument("--force", action="store_true")
    release = devices.add_parser("release", help="Release only this agent's claims (default: all).")
    release.add_argument("kind", choices=("phone", "emu", "all"), nargs="?", default="all")
    release.add_argument("device", nargs="?")
    devices.add_parser("list", help="Read claims and adb attachment without changing ledger or tokens.")
    board = devices.add_parser("board", help="Read local and one-hop peer device occupancy without registry mutation.")
    board.add_argument("--json", action="store_true", help="Emit the full device board as JSON instead of grouped text.")
    installer = subparsers.add_parser("runtime", help="Explicit ownership-checked opt-in runtime installation.")
    install_commands = installer.add_subparsers(dest="runtime_operation", required=True)
    for operation in ("install", "uninstall", "status"):
        description = ("Read installation health and active local receiver counts (no client), or one runtime."
                       if operation == "status" else f"{operation.title()} a HAM-owned client runtime.")
        install = install_commands.add_parser(operation, help=description, description=description)
        install.add_argument("client", choices=("omp", "claude"), **({"nargs": "?"} if operation == "status" else {}))
        install.add_argument("--destination", help="Requires a client. Explicit directory: omp defaults to ~/.omp/agent/extensions; claude to $CLAUDE_CONFIG_DIR or ~/.claude.")
    mail = subparsers.add_parser("mail", help="Leave immutable messages without interrupting an agent.")
    mail_commands = mail.add_subparsers(dest="mail_command", required=True)
    send = mail_commands.add_parser("send", help="Queue local/remote mail across repositories without interrupting work.")
    send.add_argument("--to", required=True, help="Canonical-host/LABEL, configured SSH-alias/LABEL, local/LABEL, main, or [HOST/]main@REPO.")
    send.add_argument("--kind", choices=("fyi", "action"), default="fyi")
    send.add_argument("--reply-to", help="Retained message UUID; reply also marks an addressed parent handled.")
    send.add_argument("--subject", default="", help="New thread subject (up to 1024 UTF-8 bytes).")
    send.add_argument("--verbose", action="store_true", help="Include the full delivery receipt fields.")
    body = send.add_mutually_exclusive_group(required=True)
    body.add_argument("--body", help="Message body, at most 16 KiB UTF-8.")
    body.add_argument("--body-file", help="Read the body from this UTF-8 file.")
    withdraw = mail_commands.add_parser("withdraw", help="Withdraw an unclaimed message from this terminal.")
    withdraw.add_argument("--message", required=True, help="Message UUID.")
    amend = mail_commands.add_parser(
        "amend", help="Main agents: urgently supplement your own earlier message (pi receivers steer it in).")
    amend.add_argument("--message", required=True, help="UUID of the original message you sent from this terminal.")
    amend.add_argument("--verbose", action="store_true", help="Include the full delivery receipt fields.")
    amend_body = amend.add_mutually_exclusive_group(required=True)
    amend_body.add_argument("--body", help="Supplementary body, at most 16 KiB UTF-8.")
    amend_body.add_argument("--body-file", help="Read the supplementary body from this UTF-8 file.")
    cancel = mail_commands.add_parser(
        "cancel", help="Main agents: cancel your own earlier message; queued mail is withdrawn, "
                       "otherwise pi receivers abort that work and report back.")
    cancel.add_argument("--message", required=True, help="UUID of the original message you sent from this terminal.")
    cancel.add_argument("--body", help="Optional cancellation reason.")
    cancel.add_argument("--verbose", action="store_true", help="Include the full delivery receipt fields.")
    dismiss = mail_commands.add_parser("dismiss", help="Audit local sender resolution of undeliverable mail; not recipient handling.")
    dismiss.add_argument("--message", required=True, action="append", help="Message UUID; repeat for atomic batch dismissal.")
    dismiss.add_argument("--reason", required=True, help="Nonblank audit reason; repeats preserve the first reason.")
    dismiss.add_argument("--verbose", action="store_true", help="Include the full dismissal audit and retained failure evidence.")
    show = mail_commands.add_parser("show", help="View a thread without changing delivery state.")
    show.add_argument("--thread", required=True, help="Thread UUID (first message ID).")
    for operation, description in (
        ("threads", "List retained repository threads from all senders and recipients."),
        ("direct-list", "List this repository's retained user-direct submission results."),
    ):
        history = mail_commands.add_parser(operation, help=description)
        history.add_argument("--repo", help="Exact repository identity; default: current verified caller repository.")
        history.add_argument("--limit", type=int, default=100, help="Page size, 1..1000 (default 100).")
        history.add_argument("--cursor", help="Opaque next_cursor from the same ledger, command and repository.")

    inbox = subparsers.add_parser("inbox", help="Read your terminal's mailbox and explicitly handle messages.")
    inbox_commands = inbox.add_subparsers(dest="inbox_command", required=True)
    read = inbox_commands.add_parser("read", help="View messages only; never acknowledges delivery.")
    read.add_argument("--message", help="Read one message UUID, including final states.")
    read.add_argument("--all", action="store_true", help="Include handled and other final messages.")
    read.add_argument("--limit", type=int, default=100, help="Maximum rows, 1..1000 (default 100).")
    read.add_argument("--verbose", action="store_true",
                      help="Include full message and delivery diagnostic fields.")
    handle = inbox_commands.add_parser("handle", help="Explicitly mark messages handled, without inventing delivered_at.")
    handle.add_argument("--message", required=True, action="append", help="Message UUID; repeat for atomic batch handling.")
    handle.add_argument("--verbose", action="store_true", help="Include the full delivery receipt fields.")

    repo = subparsers.add_parser("repo", help="Read coordination repository settings; claim main on user request.")
    repo_commands = repo.add_subparsers(dest="repo_command", required=True)
    repo_show = repo_commands.add_parser("show", help="Show this agent's repository and settings.")
    repo_show.add_argument("--verbose", action="store_true", help="Include full setting stamps and registry rows.")
    repo_main = repo_commands.add_parser(
        "main", help="Make this session its role group's main, only on the user's direct prompt to this session.")
    main_claim = repo_main.add_subparsers(dest="main_command", required=True).add_parser(
        "claim", help="Fill an empty main, or replace the named main in two steps (code, then --confirm).")
    main_claim.add_argument("--user-quote", help="The user's direct request in this session, recorded for audit.")
    main_claim.add_argument("--replace", metavar="HOST/LABEL", help="The current main; returns a one-time code.")
    main_claim.add_argument("--confirm", metavar="CODE", help="Code from the user's next prompt; applies the replacement.")
    main_claim.add_argument("--verbose", action="store_true", help="Include full setting stamps and registry rows.")

    ledger = subparsers.add_parser("ledger", help="Internal Python-owned mailbox services (JSON stdin where needed).")
    commands = ledger.add_subparsers(dest="ledger_command", required=True)
    commands.add_parser("doctor", help="Show host identity, schema and counts without contacting Herdr.")
    setup = commands.add_parser("setup", help="Create/check this ledger's fixed canonical host identity.")
    setup.add_argument("--name", required=True, help="Canonical host name; existing identities cannot be renamed.")
    peer = commands.add_parser("peer", help="Register canonical peers using the existing SSH allowlist.")
    peer_commands = peer.add_subparsers(dest="peer_command", required=True)
    peer_commands.add_parser("list", help="Show canonical UUID, transport alias, checkout root and isolated-ledger override.")
    add_peer = peer_commands.add_parser("add", help="Discover a structured plugin_root and verify the remote protocol/identity.")
    add_peer.add_argument("--ssh-alias", required=True)
    add_peer.add_argument("--remote-root", help="Explicit absolute protocol-capable checkout (for isolated work-copy testing).")
    add_peer.add_argument("--remote-ledger-dir", default="", help="Explicit absolute remote ledger directory for isolated testing.")
    add_peer.add_argument("--remote-socket", default="", help="Explicit absolute remote Herdr socket for isolated testing.")
    add_peer.add_argument("--canonical-name", help="Require this remote canonical name.")
    add_peer.add_argument("--uuid", help="Require this remote host UUID.")
    for name in ("accept", "receipt", "setting", "withdraw"):
        commands.add_parser(name, help=f"JSON stdin protocol 1 peer envelope: {name}.")
    export = commands.add_parser("status-export", help="Export live local agents/roles only; never replicates remote AGENTS.")
    export.add_argument("--repo", help="Filter by exact repository identity.")
    export.add_argument("--wire", action="store_true", help="Read an authenticated protocol envelope from stdin (SSH transport).")
    outbox = commands.add_parser("outbox", help="Inspect FIFO pending, sent and failed items including error codes.")
    outbox.add_argument("--limit", type=int, default=100)
    retry = commands.add_parser("retry", help="Explicitly retry one failed/pending outbox item with its original identity.")
    retry.add_argument("--item", required=True, help="Outbox item UUID.")
    worker = commands.add_parser("worker", help="Detached per-ledger flock worker.")
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)
    for operation in ("ensure", "run", "once", "status"):
        worker_commands.add_parser(operation)
    commands.add_parser("reconcile", help="Register a complete live Herdr snapshot and sweep terminal slots.")
    commands.add_parser("event", help="One-shot plugin event: reconcile from a fresh complete snapshot.")
    commands.add_parser("retention", help="Delete expired bodies/logs while preserving compact dedupe receipts.")
    commands.add_parser("agent-session", help="JSON stdin: register a matching runtime session and extension presence.")
    delivery = commands.add_parser("delivery", help="Internal runtime claim/application/release services.")
    operations = delivery.add_subparsers(dest="delivery_command", required=True)
    for operation in ("claim", "started", "release"):
        operations.add_parser(operation, help=f"JSON stdin: {operation} one runtime context-delivery claim.")
    runtime = commands.add_parser("runtime", help="Root native receiver registration, bounded admission and journal ACK.")
    runtime_commands = runtime.add_subparsers(dest="runtime_command", required=True)
    for operation in ("register", "inspect", "claim", "applied", "claude-hook"):
        runtime_commands.add_parser(operation, help=f"JSON stdin native receiver {operation}.")


def _stdin_object() -> dict[str, Any]:
    data = sys.stdin.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise LedgerError("invalid_request", "Internal JSON request exceeds 1 MiB.")
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise LedgerError("invalid_request", "Expected one JSON object on stdin.") from None
    if not isinstance(value, dict):
        raise LedgerError("invalid_request", "Expected one JSON object on stdin.")
    return value


def _live_context(registry: AgentRegistry, snapshot: Mapping[str, Any],
                  environment: Mapping[str, str] | None) -> dict[str, Any]:
    agent = registry.resolve_context(environment, snapshot)
    live = next((raw for raw in snapshot["agents"]
                 if raw.get("terminal_id") == agent["terminal_id"] and raw.get("agent")), None)
    if live is None:
        raise LedgerError("recipient_absent", "The calling terminal no longer has an agent.")
    session = live.get("agent_session")
    reference = str(session.get("value") or '') if isinstance(session, dict) else ''
    reference = reference or "unreported"
    identity = repository_identity(str(live.get("cwd") or ''), registry.store.host)
    matching_session = reference == agent["session_ref"]
    if (not matching_session and reference == "unreported"
            and live["agent"] == agent["client"] == "claude"
            and agent.get("native_session_pid") is not None):
        matching_session = claude_foreground_pid(agent, environment) == agent["native_session_pid"]
    if not matching_session or live["agent"] != agent["client"] or identity["repo_id"] != agent["repo_id"]:
        raise LedgerError("stale_session", "Run ledger reconcile for the current Herdr session before receiving mail.")
    location = next((pane for pane in snapshot["panes"]
                     if pane.get("terminal_id") == agent["terminal_id"]), None)
    if location is None:
        raise LedgerError("recipient_absent", "The calling terminal no longer has a live pane.")
    return {**agent, "pane_id": str(location.get("pane_id") or ""),
            "workspace_id": str(location.get("workspace_id") or "")}


MAIN_CHANGED_NOTICE = ("HAM main changed: on the user's direct request, {new} is now the main of this role group "
                       "({repo}, workspace {workspace}). You are a worker now; finish or hand over your "
                       "coordination threads, and address new coordination to {new}.")


def _claim_main(store: LedgerStore, registry: AgentRegistry, mailbox: Mailbox, sender: Mapping[str, Any],
                arguments: argparse.Namespace, environment: Mapping[str, str] | None) -> dict[str, Any]:
    from ham.ledger.settings import RepoSettings
    result = RepoSettings(store, environment=environment).claim_main(
        sender, user_quote=arguments.user_quote, replace=arguments.replace, confirm=arguments.confirm)
    previous = result.pop("previous", None)
    if previous is not None:
        old = next((agent for agent in registry.list(sender["repo_id"])
                    if agent["host"] == previous["host"] and agent["terminal_id"] == previous["terminal_id"]
                    and agent["active"]), None)
        try:
            if old is None:
                raise LedgerError("recipient_absent", "The previous main is no longer active.")
            mailbox.send(sender, old, kind="fyi", body=MAIN_CHANGED_NOTICE.format(
                new=result["main_address"], repo=sender["repo_id"], workspace=result["role_workspace_id"]))
            result["previous_main_notified"] = True
        except LedgerError as error:
            result["previous_main_notified"] = False
            result.setdefault("warnings", []).append({"code": error.code, "message": error.message})
    if result["outcome"] in {"confirm_required", "already_main"}:
        return result
    return {**registry.repo_show(sender["repo_id"], sender["host"], sender["workspace_id"]), **result}


def dispatch(arguments: argparse.Namespace, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
    bounded = (arguments.command == "ledger" and arguments.ledger_command == "runtime"
               and arguments.runtime_command in {"register", "inspect"})
    if not bounded:
        return _dispatch_command(arguments, environment)
    with runtime_budget():
        try:
            return _dispatch_command(arguments, environment)
        except sqlite3.OperationalError as error:
            # Python 3.10 exposes neither sqlite_errorcode nor SQLITE_* constants.
            code = getattr(error, "sqlite_errorcode", None)
            if code is None:
                message = str(error).lower()
                if message.startswith(("database is locked", "database table is locked", "database schema is locked")):
                    code = 5
                elif message == "interrupted":
                    code = 9
            if code is not None and code & 0xff in {5, 6}:  # SQLITE_BUSY / SQLITE_LOCKED
                raise LedgerError("ledger_busy", "The ledger SQLite lock wait budget expired.") from None
            if code is not None and code & 0xff == 9:  # SQLITE_INTERRUPT
                raise LedgerError("runtime_timeout", "The native receiver's shared work deadline expired.") from None
            raise


def _dispatch_command(arguments: argparse.Namespace, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
    if arguments.command == "device":
        from ham.ledger.devices import device_operation
        return device_operation(arguments, environment)
    if arguments.command == "runtime":
        from ham.ops.runtime_installer import destinations, health_summary, manage
        if arguments.runtime_operation == "status" and arguments.client is None:
            if arguments.destination is not None:
                raise LedgerError("invalid_destination", "--destination requires an explicit runtime client.")
            return health_summary(environment)
        destination = arguments.destination
        if destination is None:
            destination = destinations(environment)[arguments.client]
        return manage(arguments.runtime_operation, destination, client=arguments.client)
    name = arguments.name if arguments.command == "ledger" and arguments.ledger_command == "setup" else None
    read_only_export = False
    if (arguments.command == "ledger" and arguments.ledger_command == "status-export"
            and arguments.wire):
        arguments.wire_envelope = _stdin_object()
        wire_payload = arguments.wire_envelope.get("payload")
        read_only_export = isinstance(wire_payload, dict) and wire_payload.get("refresh") is False
    store = (LedgerStore.open_readonly(environment) if read_only_export else
             LedgerStore(environment=environment, canonical_name=name))
    if store is None:
        raise LedgerError("ledger_not_initialized", "No existing HAM ledger is available to read.")
    try:
        payload = _dispatch(arguments, environment, store)
    except LedgerError:
        # A failed nonblocking registry sweep still needs the existing worker
        # to revisit its durable pending marker. Preserve the original error.
        if not read_only_export:
            try:
                with store.read() as connection:
                    pending = connection.execute(
                        "SELECT 1 FROM ledger_meta WHERE key='registry-refresh-pending'").fetchone()
                if pending:
                    ensure_after_mutation(store, {}, environment, ensure=ensure_worker)
            except (LedgerError, sqlite3.Error, OSError):
                pass
        raise
    mutating = ((arguments.command == "mail" and arguments.mail_command not in {"show", "threads", "direct-list"}) or
                (arguments.command == "inbox" and arguments.inbox_command == "handle") or
                (arguments.command == "ledger" and arguments.ledger_command in
                 {"reconcile", "event", "accept", "receipt", "setting", "withdraw", "retry", "agent-session", "delivery", "peer", "runtime"}))
    if mutating:
        payload = ensure_after_mutation(store, payload, environment, ensure=ensure_worker)
    return store.annotate(payload)


def status_operation(operation: str, *, environment: Mapping[str, str] | None = None,
                     phase: str | None = None, summary: str = "",
                     repo_id: str | None = None, host: str | None = None) -> dict[str, Any]:
    if operation in {"list", "board"}:
        try:
            store = LedgerStore.open_readonly(environment)
        except LedgerError as error:
            if error.code != "ledger_not_initialized":
                raise
            store = None
        if store is None:
            return {"repo_id": repo_id, "agents": [], **({"hosts": []} if operation == "board" else {})}
    else:
        store = LedgerStore(environment=environment)
    registry = AgentRegistry(store)
    if operation in {"list", "board"}:
        if repo_id == "":
            repo_id = registry.resolve_context(environment, live_snapshot(environment))["repo_id"]
        if operation == "board":
            from ham.ledger.views import status_board
            return status_board(store, repo_id=repo_id, host=host, environment=environment)
        return {"repo_id": repo_id, "agents": registry.list(repo_id)}
    if operation not in {"set", "clear"}:
        raise LedgerError("invalid_status_operation", "Status operation must be set, clear, list, or board.")
    snapshot, _ = registry.refresh(environment)
    agent = registry.resolve_context(environment, snapshot)
    payload = registry.set_status(
        agent,
        phase="" if operation == "clear" else str(phase or ""),
        summary="" if operation == "clear" else summary,
        feature_invoked=True,
        environment=environment,
    )
    return ensure_after_mutation(store, payload, environment, ensure=ensure_worker)




def _dispatch(arguments: argparse.Namespace, environment: Mapping[str, str] | None,
              store: LedgerStore) -> dict[str, Any]:
    registry, mailbox = AgentRegistry(store), Mailbox(store)
    remote = RemoteLedger(store, environment)
    if arguments.command == "ledger":
        command = arguments.ledger_command
        if command in {"doctor", "setup"}:
            return {**store.doctor(), "peers": remote.peers(), "worker": worker_status(store)}
        if command == "peer":
            if arguments.peer_command == "list":
                return {"peers": remote.peers()}
            peer = SSHTransport(store, environment).discover(
                arguments.ssh_alias, remote_root=arguments.remote_root, remote_ledger_dir=arguments.remote_ledger_dir,
                remote_socket=arguments.remote_socket)
            if ((arguments.canonical_name and peer["canonical_name"] != arguments.canonical_name) or
                    (arguments.uuid and peer["uuid"] != arguments.uuid)):
                raise LedgerError("peer_identity_conflict", "Discovered remote identity differs from the requested identity.")
            return {"peer": remote.add_peer(**peer)}
        if command == "worker":
            operation = arguments.worker_command
            if operation == "ensure":
                return ensure_worker(store, environment)
            if operation == "status":
                return worker_status(store)
            return run_worker(store, environment, once=operation == "once")
        if command == "outbox":
            if not 1 <= arguments.limit <= 1000:
                raise LedgerError("invalid_limit", "Outbox limit must be 1..1000.")
            return {"items": remote.outbox()[:arguments.limit]}
        if command == "retry":
            return remote.retry(arguments.item)
        if command == "retention":
            return store.retention()
        if command in {"reconcile", "event"}:
            result = registry.refresh(environment)[1]
            try:
                from ham.ops.receiver_notifications import notify_missing_runtime
                notify_missing_runtime(store, environment)
            except Exception as error:
                message = "HAM receiver notification hook failed after refresh: " + str(error)
                store.notification_errors.append({
                    "code": "notification_failed", "message": message,
                    "committed": True, "recovery": "receiver_runtime_set_change"})
                try:
                    store.note_notification_failure(message)
                except Exception:
                    pass
            return store.annotate(result)
        if command in {"accept", "receipt", "setting", "withdraw"} or (command == "status-export" and arguments.wire):
            envelope = getattr(arguments, "wire_envelope", None)
            if envelope is None:
                envelope = _stdin_object()
            if command == "status-export":
                _, payload = remote.authenticate(envelope)
                refresh = payload.get("refresh", True)
                if not isinstance(refresh, bool):
                    raise LedgerError("invalid_request", "Status export refresh must be boolean.")
                if refresh:
                    registry.refresh(environment)
            return remote.receive(command, envelope)
        if command == "status-export":
            registry.refresh(environment)
            return {"protocol": 1, **remote.status_export(arguments.repo)}
        if command == "runtime":
            from ham.ledger.runtime import NativeReceiver
            data = _stdin_object()
            receiver = NativeReceiver(store, environment=environment)
            try:
                if arguments.runtime_command == "register":
                    agent = registry.refresh_context(environment)
                    return receiver.register(agent, **data)
                if arguments.runtime_command == "claude-hook":
                    agent = registry.refresh_context(environment)
                    subagent_id = data.get("agent_id")
                    if subagent_id is not None and not isinstance(subagent_id, str):
                        raise LedgerError("invalid_request", "Claude hook agent_id must be text.")
                    return receiver.claude_hook(
                        agent,
                        hook_event_name=data.get("hook_event_name"),
                        session_id=data.get("session_id"),
                        transcript_path=data.get("transcript_path"),
                        subagent_id=subagent_id,
                        environment=environment,
                    )
                if arguments.runtime_command == "inspect":
                    agent = registry.refresh_context(environment)
                    if (data.get("terminal_id") != agent["terminal_id"]
                            or data.get("agent_id") != agent["agent_id"]
                            or data.get("generation") != agent["generation"]):
                        raise LedgerError("stale_session", "Inspect does not match the calling Herdr session.")
                return getattr(receiver, arguments.runtime_command)(**data)
            except TypeError as error:
                raise LedgerError("invalid_request", str(error)) from None
        data = _stdin_object()
        if command == "agent-session":
            agent = registry.refresh_context(environment)
            if data.get("terminal_id") != agent["terminal_id"]:
                raise LedgerError("stale_session", "Registration does not match the calling Herdr terminal.")
            data.setdefault("expected_agent_id", agent["agent_id"])
            data.setdefault("expected_generation", agent["generation"])
            data["environment"] = environment
            method = registry.agent_session
        else:
            method = getattr(mailbox, arguments.delivery_command)
        try:
            return method(**data)
        except TypeError as error:
            raise LedgerError("invalid_request", str(error)) from None
    if arguments.command == "mail" and arguments.mail_command == "show":
        return mailbox.show_thread(arguments.thread)
    if arguments.command == "mail" and arguments.mail_command in {"threads", "direct-list"}:
        repo_id = arguments.repo
        if repo_id is None:
            repo_id = _live_context(registry, live_snapshot(environment), environment)["repo_id"]
        if not repo_id:
            raise LedgerError("invalid_repo", "History requires a nonempty repository identity.")
        method = mailbox.list_threads if arguments.mail_command == "threads" else mailbox.list_direct
        return method(repo_id, arguments.limit, cursor=arguments.cursor)
    # Reads validate current evidence without updating status/bells. Mail
    # mutations still need the full recipient registry, not just the sender.
    mutating = (arguments.command == "mail" or (arguments.command == "inbox" and arguments.inbox_command == "handle")
                or (arguments.command == "repo" and getattr(arguments, "repo_command", "show") == "main"))
    snapshot = registry.refresh(environment)[0] if mutating else live_snapshot(environment)
    sender = _live_context(registry, snapshot, environment)
    if arguments.command == "repo" and getattr(arguments, "repo_command", "show") == "main":
        return _claim_main(store, registry, mailbox, sender, arguments, environment)
    if arguments.command == "repo":
        return registry.repo_show(sender["repo_id"], sender["host"], sender["workspace_id"])
    if arguments.command == "inbox":
        if arguments.inbox_command == "read":
            return mailbox.read(sender, message_id=arguments.message, all_states=arguments.all, limit=arguments.limit)
        return mailbox.handle(sender, arguments.message)
    if arguments.mail_command == "withdraw":
        return mailbox.withdraw(arguments.message, sender=sender)
    if arguments.mail_command == "dismiss":
        return mailbox.dismiss(sender, arguments.message, reason=arguments.reason)
    if arguments.mail_command in {"amend", "cancel"}:
        body = arguments.body
        if arguments.mail_command == "amend" and body is None:
            try:
                body = Path(arguments.body_file).read_text(encoding="utf-8")
            except (OSError, UnicodeError) as error:
                raise LedgerError("body_file_unreadable", str(error)) from None
        return mailbox.urgent(sender, arguments.message, urgency=arguments.mail_command, body=body)
    recipient = remote.resolve_recipient(arguments.to, sender)
    try:
        body = arguments.body if arguments.body is not None else Path(arguments.body_file).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise LedgerError("body_file_unreadable", str(error)) from None
    from ham.agents.output import send_advisories
    receipt = mailbox.send(sender, recipient, body=body, kind=arguments.kind,
                           reply_to=arguments.reply_to, subject=arguments.subject)
    return send_advisories(receipt, body=body, selector=arguments.to,
                           sender_repo=sender["repo_id"], recipient_repo=recipient["repo_id"])

