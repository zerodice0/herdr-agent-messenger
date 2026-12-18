"""Terminal-generation-owned device claims and read-only attachment observations."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import subprocess
import time
import sys
from typing import Any, Mapping

from ham.ledger.device_board import HOLDER_FIELDS

from ham.ledger.status import AgentRegistry, check_generation
from ham.ledger.store import LedgerError, LedgerStore
from ham.agents.directory import run_bounded_command
from ham.processes import ProcessLookupFailure, ProcessSource


def normalize_device(kind: str, device: str) -> str:
    if kind not in {"phone", "emu"}:
        raise LedgerError("invalid_device", "Device kind must be phone or emu.")
    value = device.strip()
    if not value or any(character.isspace() for character in value):
        raise LedgerError("invalid_device", "Device ID must be nonempty and contain no whitespace.")
    return "emulator-" + value if kind == "emu" and value.isdigit() else value


def _android_emulator(device_id: str) -> bool:
    """Android emulator serials are emulator-<port>; iOS simulator UUIDs are not limited."""
    port = device_id.removeprefix("emulator-")
    return device_id.startswith("emulator-") and port.isdigit()


MEMBER_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MEMBER_STATUS_BYTES = 64 * 1024
# pi-team run states (runtime/native/store.ts). Only a known ended state ends a claim;
# any other or unreadable state keeps it live, since a wrong "ended" lets another caller take the device.
MEMBER_LIVE_STATES = frozenset({"starting", "running"})
MEMBER_ENDED_STATES = frozenset({"done", "failed", "paused", "timed_out", "stopped", "lost"})
# Also ended: the run's pid no longer exists, or the run folder itself is gone.
MEMBER_GONE_STATES = frozenset({"exited", "missing"})


def device_member(environment: Mapping[str, str] | None = None) -> dict[str, str | None] | None:
    """The pi-team member run inside the caller's pane, or None for the pane's own agent.

    The pane is still proven by process ancestry; this only splits claims within it.
    pi-team sets PI_TEAM_MEMBER=1, PI_TEAM_RUN_ID and PI_TEAM_RUN_DIR in member processes.
    """
    values = os.environ if environment is None else environment
    if values.get("PI_TEAM_MEMBER") != "1":
        return None
    run_id = values.get("PI_TEAM_RUN_ID", "")
    if not MEMBER_RUN_ID.fullmatch(run_id):
        raise LedgerError("member_unidentified",
                          "A pi-team member needs a valid PI_TEAM_RUN_ID to claim or release devices.")
    run_dir = values.get("PI_TEAM_RUN_DIR") or None
    if run_dir is not None:
        path = Path(run_dir)
        # Only a run folder of that run, <agent dir>/teams/<team>/runs/<run id>, is read for liveness.
        if (not path.is_absolute() or path.name != run_id or path.parent.name != "runs"
                or path.parent.parent.parent.name != "teams"):
            run_dir = None
    return {"run_id": run_id, "run_dir": run_dir}


def _read_member_status(path: Path) -> Any:
    # Never block (a FIFO would hang every ledger caller) or follow a link; read only a regular file.
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_CLOEXEC", 0))
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        return json.loads(stream.read(MEMBER_STATUS_BYTES + 1)[:MEMBER_STATUS_BYTES])


def member_state(run_dir: str | None) -> str | None:
    """A member run's state from its pi-team status file.

    Returns a known pi-team state, "exited" (live state but the pid is gone), "missing" (the run
    folder does not exist) or None when unknown. Only an ended state, "exited" or "missing" makes
    a claim stale; None and unrecognized states keep it live.
    """
    if not run_dir:
        return None
    folder = Path(run_dir)
    try:
        if not stat.S_ISDIR(os.stat(folder).st_mode):
            return None
    except FileNotFoundError:
        return "missing"
    except OSError:
        return None
    try:
        status = _read_member_status(folder / "status.json")
    except (OSError, ValueError):
        return None
    if not isinstance(status, dict) or not isinstance(status.get("state"), str):
        return None
    state = status["state"]
    if state not in MEMBER_LIVE_STATES and state not in MEMBER_ENDED_STATES:
        return None
    pid = status.get("pid")
    if state in MEMBER_LIVE_STATES and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "exited"
        except OSError:
            pass
    return state


def device_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    # A pre-v6 peer/local ledger is unknown to callers, never migrated on a read.
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_claims'").fetchone() is None:
        return []
    rows = connection.execute(
        "SELECT d.*,a.alias,a.pane_id,a.terminal_id,a.generation,a.active,a.host,a.repo_id,a.workspace_id,"
        "(a.active=1 AND a.generation=(SELECT max(b.generation) FROM agents b "
        "WHERE b.host=a.host AND b.terminal_id=a.terminal_id)) AS live "
        "FROM device_claims d JOIN agents a USING(agent_id) ORDER BY d.kind,d.device_id")
    result = []
    for row in rows:
        keys = row.keys()
        member = row["member_run_id"] if "member_run_id" in keys else None
        state = member_state(row["member_run_dir"]) if member else None
        member_live = state not in MEMBER_ENDED_STATES and state not in MEMBER_GONE_STATES
        holder = {**{key: row[key] for key in HOLDER_FIELDS if key in keys},
                  "active": bool(row["active"]), "live": bool(row["live"]) and member_live}
        if member:
            holder.update(member=member, member_state=state)
        result.append({"device_id": row["device_id"], "kind": row["kind"], "label": row["label"],
                       "claimed_at": row["claimed_at"], **({"member": member} if member else {}),
                       "holder": holder, "stale": not holder["live"], "attached": None})
    return result


def _same_holder(holder: Mapping[str, Any], agent_id: str, member: str | None) -> bool:
    return holder["agent_id"] == agent_id and holder.get("member") == member


def prune_stale(connection: sqlite3.Connection) -> set[str]:
    stale = [row for row in device_rows(connection) if row["stale"]]
    connection.executemany("DELETE FROM device_claims WHERE device_id=?",
                           [(row["device_id"],) for row in stale])
    return {row["holder"]["pane_id"] for row in stale}


def _adb_like(device: str) -> bool:
    # iOS UDIDs (old 40-hex and modern 8-16 hex forms) are not adb serials.
    return re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{8}-[0-9a-fA-F]{16})", device) is None


def emulator_limit(environment: Mapping[str, str] | None = None) -> int:
    values = os.environ if environment is None else environment
    try:
        return int(values.get("HERDR_AGENT_EMU_LIMIT", "3"))
    except ValueError:
        raise LedgerError("invalid_config", "HERDR_AGENT_EMU_LIMIT must be an integer.") from None


def scan_devices(*, runner=None, platform: str | None = None, process_source=None) -> dict[str, Any]:
    """Probe independent observation sources concurrently, each bounded to two seconds.

    Physical iOS devices remain unknown: devicectl can start CoreDevice services,
    request pairing/access, and has no uniform bounded, read-only availability.
    """
    platform = sys.platform if platform is None else platform
    probes = DeviceClaims(None, runner=runner, platform=platform, process_source=process_source)
    errors = []

    def adb():
        result = probes._run(["adb", "devices"])
        if result is None:
            return None
        rows = []
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 2 and not line.startswith(("List of devices", "*")):
                rows.append({"serial": fields[0], "state": fields[1]})
        return rows

    def simulators():
        result = probes._run(["xcrun", "simctl", "list", "devices", "booted", "--json"])
        if result is None:
            return None
        try:
            devices = json.loads(result.stdout)["devices"]
            if not isinstance(devices, dict) or any(not isinstance(rows, list) for rows in devices.values()):
                return None
            rows = [row for group in devices.values() for row in group]
            if any(not isinstance(row, dict) or not isinstance(row.get("udid"), str)
                   or not isinstance(row.get("name"), str) for row in rows):
                return None
            return [{"udid": row["udid"], "name": row["name"]}
                    for row in rows if row.get("state") == "Booted"]
        except (ValueError, KeyError, TypeError):
            return None

    sources = {"adb": adb, "emulator_processes": probes._emulator_processes}
    if platform == "darwin":
        sources["ios_simulators_booted"] = simulators
    observed = {"adb": None, "emulator_processes": None,
                "ios_simulators_booted": None, "ios_devices": None, "error": None}
    with ThreadPoolExecutor(max_workers=len(sources), thread_name_prefix="ham-devices") as executor:
        futures = {key: executor.submit(probe) for key, probe in sources.items()}
        for key, future in futures.items():
            try:
                observed[key] = future.result()
            except Exception as error:
                errors.append(f"{key}: {error}")
                continue
            if observed[key] is None:
                errors.append(f"{key}: observation unavailable")
    observed["error"] = "; ".join(errors) or None
    return observed


class DeviceClaims:
    def __init__(self, store: LedgerStore | None, *, registry: AgentRegistry | None = None,
                 runner=None, platform: str | None = None, process_source=None) -> None:
        self.store = store
        self.registry = registry or AgentRegistry(store)
        self.runner = runner
        self.platform = sys.platform if platform is None else platform
        # Injected command fixtures must never leak into a real native host scan.
        self.process_source = process_source
        if process_source is None and runner is None:
            self.process_source = ProcessSource(platform=self.platform)

    def _run(self, command: list[str], *, timeout: float = 2):
        try:
            result = (run_bounded_command(command, timeout=timeout, raise_errors=True)
                      if self.runner is None else self.runner(
                          command, capture_output=True, text=True, timeout=timeout, check=False))
            return result if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    def _emulator_processes(self) -> list[dict[str, Any]] | None:
        # The admission check and opt-in host resource snapshot share this parser.
        if self.platform == "darwin":
            return self._mac_emulator_processes()
        result = self._run(["ps", "-axww", "-o", "pid=", "-o", "ucomm=", "-o", "args="])
        if result is None:
            return None
        return self._parse_emulator_processes(result.stdout)

    @staticmethod
    def _parse_emulator_processes(output: str) -> list[dict[str, Any]]:
        processes = []
        for line in output.splitlines():
            fields = line.split(None, 2)
            if len(fields) != 3 or not fields[0].isdigit() or not fields[1].startswith("qemu-system-"):
                continue
            # ps joins argv without shell quoting. Quotes and SDK path spaces
            # are literal data; ucomm identifies qemu even on truncated names.
            executable_prefix = fields[2].split("qemu-system-", 1)[0]
            argv = fields[2].split()
            android = "/emulator/" in executable_prefix or any(
                argument.split("=", 1)[0] in {"-avd", "-port", "-ports"} for argument in argv)
            if not android:
                continue
            port = None
            for index, argument in enumerate(argv[1:], 1):
                flag, separator, value = argument.partition("=")
                if flag not in {"-port", "-ports"}:
                    continue
                if not separator:
                    value = argv[index + 1] if index + 1 < len(argv) else ""
                console_port = value.split(",", 1)[0]
                if console_port.isdigit():
                    port = int(console_port)
                    break
            processes.append({"pid": int(fields[0]), "port": port})
        return processes

    def _mac_emulator_processes(self) -> list[dict[str, Any]] | None:
        source = self.process_source
        if source is None:
            return None
        deadline = time.monotonic() + 2
        lines = []
        try:
            for pid in source.pids():
                if time.monotonic() >= deadline:
                    return None
                try:
                    process = source.read(pid)
                except ProcessLookupFailure as error:
                    if error.reason == "exited":
                        continue
                    raise
                if not process.name.startswith("qemu-system-"):
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                result = self._run(["ps", "-ww", "-p", str(pid), "-o", "args="], timeout=remaining)
                if result is None:
                    return None
                if source.read(pid) != process:
                    return None
                command = result.stdout.strip()
                if not command or "\n" in command:
                    return None
                lines.append(f"{pid} {process.name} {command}")
        except ProcessLookupFailure:
            return None
        if time.monotonic() >= deadline:
            return None
        return self._parse_emulator_processes("\n".join(lines))

    def list(self) -> dict[str, Any]:
        with self.store.read() as connection:
            rows = device_rows(connection)
        android = [row for row in rows if _adb_like(row["device_id"])]
        result = self._run(["adb", "devices"]) if android else None
        attached = {parts[0] for line in result.stdout.splitlines()
                    if len(parts := line.split()) >= 2 and parts[1] == "device"} if result else None
        for row in android:
            row["attached"] = row["device_id"] in attached if attached is not None else None
        return {"devices": rows}

    def claim(self, agent: Mapping[str, Any], kind: str, device: str, *, label: str | None = None,
              force: bool = False, environment: Mapping[str, str] | None = None,
              now: float | None = None, member: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Claim for the pane's agent, or for one pi-team ``member`` run inside that pane."""
        device_id = normalize_device(kind, device)
        run_id = member["run_id"] if member else None
        if label is None:
            label = device_id.removeprefix("emulator-") if kind == "emu" else device_id
            if kind == "phone" and _adb_like(device_id):
                result = self._run(["adb", "-s", device_id, "shell", "getprop", "ro.product.model"], timeout=10)
                if result and result.stdout.strip():
                    label = result.stdout.strip()
        limit = 0
        processes = None
        if kind == "emu" and _android_emulator(device_id) and not force:
            limit = emulator_limit(environment)
            if limit > 0:
                processes = self._emulator_processes()
        at = time.time() if now is None else now
        with self.store.transaction((agent["terminal_id"],)) as connection:
            current = check_generation(connection, self.store.host, agent["terminal_id"], agent["agent_id"], agent["generation"])
            rows = device_rows(connection)
            previous = next((row for row in rows if row["device_id"] == device_id), None)
            other = previous is not None and not _same_holder(previous["holder"], current["agent_id"], run_id)
            if other and not previous["stale"] and not force:
                holder = previous["holder"]
                by_member = f" member {holder['member']}" if holder.get("member") else ""
                error = LedgerError("device_claimed", f"Device {device_id} is held by {holder['alias']}{by_member} "
                                    f"({holder['host']}/{holder['pane_id']}) since {previous['claimed_at']}.")
                error.holder = {**holder, "claimed_at": previous["claimed_at"]}
                raise error
            own_reclaim = (previous is not None and not other and not previous["stale"]
                           and previous["kind"] == "emu")
            if kind == "emu" and limit > 0 and not own_reclaim:
                claims = [row for row in rows if row["kind"] == "emu" and _android_emulator(row["device_id"])
                          and not row["stale"] and row["holder"]["host"] == self.store.host
                          and row["device_id"] != device_id]
                target_port = device_id.removeprefix("emulator-")
                target_port = int(target_port) if device_id.startswith("emulator-") and target_port.isdigit() else None
                others = ([process for process in processes
                           if target_port is None or process["port"] != target_port]
                          if processes is not None else None)
                process_count = len(others) if others is not None else None
                if max(len(claims), process_count or 0) >= limit:
                    claimed_devices = {row["device_id"] for row in claims}
                    error = LedgerError(
                        "emu_limit", f"Host {self.store.host} has reached the emulator limit ({limit}). "
                        "Wait for an emulator to be released/stopped, or do other work. "
                        "Use --force only on explicit user instruction; existing emulators are not stopped.")
                    error.details = {
                        "limit": limit, "claim_count": len(claims), "process_count": process_count,
                        "holders": [{"alias": row["holder"]["alias"], "pane": row["holder"]["pane_id"],
                                     "device": row["device_id"], "label": row["label"],
                                     "claimed_at": row["claimed_at"],
                                     **({"member": row["member"]} if row.get("member") else {})}
                                    for row in claims],
                        "untracked_processes": [process for process in others or []
                                                if process["port"] is None
                                                or f"emulator-{process['port']}" not in claimed_devices],
                    }
                    raise error
            panes = prune_stale(connection) | {current["pane_id"]}
            if other and previous["holder"]["live"]:
                panes.add(previous["holder"]["pane_id"])
            connection.execute(
                "INSERT INTO device_claims(device_id,kind,label,agent_id,claimed_at,member_run_id,member_run_dir) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(device_id) DO UPDATE SET "
                "kind=excluded.kind,label=excluded.label,agent_id=excluded.agent_id,claimed_at=excluded.claimed_at,"
                "member_run_id=excluded.member_run_id,member_run_dir=excluded.member_run_dir",
                (device_id, kind, label, current["agent_id"], previous["claimed_at"] if previous and not other else at,
                 run_id, member.get("run_dir") if member else None))
            claimed = next(row for row in device_rows(connection) if row["device_id"] == device_id)
        self.registry._refresh_display(panes, environment=environment)
        return {"device": claimed, "replaced": previous if other else None,
                "replaced_stale": bool(other and previous["stale"])}

    def release(self, agent: Mapping[str, Any], kind: str = "all", device: str | None = None, *,
                environment: Mapping[str, str] | None = None,
                member: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Release only this holder's claims: the pane's agent or one pi-team member run."""
        run_id = member["run_id"] if member else None
        if kind not in {"phone", "emu", "all"} or (device is not None and kind == "all"):
            raise LedgerError("invalid_device", "A device ID requires phone or emu kind.")
        device_id = normalize_device(kind, device) if device is not None else None
        with self.store.transaction((agent["terminal_id"],)) as connection:
            current = check_generation(connection, self.store.host, agent["terminal_id"], agent["agent_id"], agent["generation"])
            released = [row for row in device_rows(connection)
                        if _same_holder(row["holder"], current["agent_id"], run_id)
                        and (kind == "all" or row["kind"] == kind)
                        and (device_id is None or row["device_id"] == device_id)]
            panes = prune_stale(connection) | {current["pane_id"]}
            connection.executemany("DELETE FROM device_claims WHERE device_id=?",
                                   [(row["device_id"],) for row in released])
        self.registry._refresh_display(panes, environment=environment)
        return {"released": released}


def device_operation(arguments, environment=None) -> dict[str, Any]:
    if arguments.device_command == "board":
        from ham.ledger.cli import status_operation
        from ham.ledger.device_board import device_board
        return device_board(status_operation("board", environment=environment))
    if arguments.device_command == "list":
        try:
            store = LedgerStore.open_readonly(environment)
        except LedgerError as error:
            if error.code != "ledger_not_initialized":
                raise
            store = None
        return DeviceClaims(store).list() if store is not None else {"devices": []}
    store = LedgerStore(environment=environment)
    registry = AgentRegistry(store)
    # A failed snapshot must abort; cached claims cannot prove a holder is dead.
    snapshot, _ = registry.refresh(environment, prune_device_claims=False)
    agent = registry.resolve_context(environment, snapshot)
    member = device_member(environment)
    claims = DeviceClaims(store, registry=registry)
    if arguments.device_command == "claim":
        result = claims.claim(agent, arguments.kind, arguments.device, label=arguments.label,
                              force=arguments.force, environment=environment, member=member)
    else:
        result = claims.release(agent, arguments.kind, arguments.device, environment=environment, member=member)
    from ham.ledger.worker import ensure_after_mutation
    return store.annotate(ensure_after_mutation(store, result, environment))
