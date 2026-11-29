"""Public read commands against private SQLite and a model-free peer endpoint."""
import tests.ham_test_support as ham_test_support  # Protect the live ledger before product imports.

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import sys
import tempfile
import unittest
import uuid
from unittest import mock

from ham.ledger import cli as ledger_cli
from ham.ledger.display import LedgerDisplay
from ham.ledger.mail import Mailbox
from ham.ledger.remote import RemoteLedger
from ham.ledger.status import AgentRegistry
from ham.ledger.store import SCHEMA_VERSION, LedgerError, LedgerStore
from ham.ledger.wake_clients import WakeUnavailable
from ham.ops import runtime_installer
from ham.ops.runtime_installer import MANIFEST, RUNTIME, manage
from tests.test_ledger_core import snapshot


ROOT = Path(__file__).resolve().parents[1]


class ReadCliTest(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict("os.environ")
        environment.start().pop("NO_COLOR", None)
        self.addCleanup(environment.stop)
        helper = Path.home() / ".config/herdr/scripts/agent_work.py"
        if helper.is_file():
            work = Path(subprocess.run(
                [sys.executable, str(helper), "path", "--checkout", str(ROOT), "--name", "cli-read-tests"],
                check=True, capture_output=True, text=True).stdout.strip())
        else:
            work = Path(os.environ.get("AGENT_WORK_ROOT", Path.home() / ".cache/agent-work")) / "cli-read-tests"
            work.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("home", "config", "state", "data", "cache", "runtime", "tmp", "bin", "repo", "other"):
            (self.root / name).mkdir()
        self.environment = {
            "PATH": str(self.root / "bin") + os.pathsep + os.environ.get("PATH", os.defpath),
            "HOME": str(self.root / "home"), "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"), "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_CACHE_HOME": str(self.root / "cache"), "XDG_RUNTIME_DIR": str(self.root / "runtime"),
            "TMPDIR": str(self.root / "tmp"), "HERDR_SOCKET_PATH": str(self.root / "absent-herdr.sock"),
            "HERDR_AGENT_LEDGER_DIR": str(self.root / "ledger"),
            "HERDR_AGENT_REQUEST_STATE_DIR": str(self.root / "requests"),
            "HERDR_AGENT_LEDGER_AUTOSTART": "0", "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
            "HERDR_PANE_ID": "w1:p1", "HERDR_TERMINAL_ID": "term-a",
        }
        (self.root / "gitconfig").write_text("")
        config = self.root / "ssh-config"
        config.write_text("Host peer-fixture origin-fixture fixture\n  HostName never-connect.invalid\n")
        allowlist = self.root / "ssh-hosts"
        allowlist.write_text("peer-fixture\norigin-fixture\nfixture\n")
        self.environment["HERDR_AGENT_MESSENGER_SSH_CONFIG"] = str(config)
        self.environment["HERDR_AGENT_MESSENGER_SSH_HOSTS_FILE"] = str(allowlist)
        self.repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], env=self.environment, check=True,
                       capture_output=True, timeout=10)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", "https://fixture.invalid/team/read.git"],
                       env=self.environment, check=True, capture_output=True, timeout=10)
        self.snapshot = snapshot(self.repo)
        other_pane = {"terminal_id": "term-other", "pane_id": "w1:p3", "workspace_id": "w1"}
        self.snapshot["panes"].append(other_pane)
        self.snapshot["agents"].append({**other_pane, "agent": "codex", "agent_status": "idle",
                                        "name": "other-agent", "agent_session": {"value": "session-other"},
                                        "cwd": str(self.root / "other")})
        self.snapshot_path = self.root / "snapshot.json"
        self.snapshot_path.write_text(json.dumps({"result": self.snapshot}))
        self.herdr_calls = self.root / "herdr-calls.jsonl"
        herdr = self.root / "bin/herdr"
        herdr.write_text("#!" + sys.executable + "\nimport json,sys\n"
                         + "with open(" + repr(str(self.herdr_calls)) + ",'a') as stream: stream.write(json.dumps(sys.argv[1:])+'\\n')\n"
                         + "if sys.argv[1:3] == ['pane','process-info']:\n"
                         + " print(json.dumps({'result':{'process_info':{'pane_id':sys.argv[-1],'shell_pid':"
                         + str(os.getpid()) + "}}}));sys.exit(0)\n"
                         + "if sys.argv[1:] != ['api','snapshot']: sys.exit(71)\n"
                         + "print(open(" + repr(str(self.snapshot_path)) + ").read())\n")
        herdr.chmod(0o700)
        self.environment["HERDR_BIN_PATH"] = str(herdr)
        self.store = LedgerStore(environment=self.environment, canonical_name="alpha")
        registry = AgentRegistry(self.store)
        registry.reconcile(self.snapshot, refresh_display=False)
        rows = registry.list()
        self.sender = next(row for row in rows if row["terminal_id"] == "term-a")
        self.recipient = next(row for row in rows if row["terminal_id"] == "term-b")
        self.other = next(row for row in rows if row["terminal_id"] == "term-other")
        self.repo_id = self.sender["repo_id"]
        self.mail = Mailbox(self.store, self.environment)
        with self.store.transaction() as connection:
            connection.execute("UPDATE agent_status SET phase='review',summary='Read-only summary',updated_at=125.0 WHERE agent_id=?",
                               (self.sender["agent_id"],))
        for target, value in (("process_ancestors", {10}), ("pane_shell_pid", 10)):
            patch = mock.patch("ham.ledger.status." + target, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def cli(self, *arguments, stdin=None, environment=None):
        completed = subprocess.run([sys.executable, "-m", "ham", "cli", *arguments], cwd=ROOT,
                                   env=self.environment if environment is None else environment,
                                   input=None if stdin is None else json.dumps(stdin),
                                   capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.stderr, "", completed.stderr)
        return completed, json.loads(completed.stdout)

    @staticmethod
    def database_state(store):
        with store.read() as connection:
            return hashlib.sha256("\n".join(connection.iterdump()).encode()).hexdigest()

    def assert_native_status_probes_readonly(self):
        if self.herdr_calls.exists():
            for line in self.herdr_calls.read_text().splitlines():
                arguments = json.loads(line)
                self.assertIn(arguments[:2], (["pane", "get"], ["pane", "process-info"]))

    def add_peer_endpoint(self):
        peer_environment = {**self.environment, "HERDR_AGENT_LEDGER_DIR": str(self.root / "peer-ledger"),
                            "HERDR_SOCKET_PATH": str(self.root / "absent-peer-herdr.sock")}
        self.peer_store = LedgerStore(environment=peer_environment, canonical_name="beta")
        peer_snapshot = snapshot(self.repo)
        AgentRegistry(self.peer_store).reconcile(peer_snapshot, refresh_display=False)
        with self.peer_store.transaction() as connection:
            connection.execute("UPDATE agent_status SET phase='remote-review',summary='Peer stored summary',updated_at=225.0")
        local_remote = RemoteLedger(self.store, self.environment)
        local_remote.add_peer(canonical_name="beta", uuid=self.peer_store.host_uuid, ssh_alias="peer-fixture",
                              remote_ham_root=str(ROOT), remote_ledger_dir=str(self.peer_store.directory),
                              remote_socket=peer_environment["HERDR_SOCKET_PATH"])
        RemoteLedger(self.peer_store, peer_environment).add_peer(
            canonical_name="alpha", uuid=self.store.host_uuid, ssh_alias="origin-fixture", remote_ham_root=str(ROOT))
        failure = self.root / "peer-down"
        ssh = self.root / "bin/ssh"
        ssh.write_text("#!" + sys.executable + "\nimport json,os,sys\n"
                       + "if os.path.exists(" + repr(str(failure)) + "):\n"
                       + " print(json.dumps({'error':{'code':'transport_unavailable','message':'Private peer fixture is offline'}}));sys.exit(255)\n"
                       + "os.chdir(" + repr(str(ROOT)) + ")\n"
                       + "os.execve(" + repr(sys.executable) + "," + repr([sys.executable, "-m", "ham", "cli", "ledger", "status-export", "--wire"])
                       + "," + repr(peer_environment) + ")\n")
        ssh.chmod(0o700)
        return failure

    def test_repo_main_claim_cli_fills_empty_main_and_replaces_in_two_steps(self):
        completed, shown = self.cli("repo", "show")
        self.assertNotIn("main", shown)
        completed, claimed = self.cli("repo", "main", "claim", "--user-quote", "make this session main")
        self.assertEqual(completed.returncode, 0, claimed)
        self.assertEqual((claimed["outcome"], claimed["main_address"], claimed["main_source"],
                          claimed["main_pinned_by"]),
                         ("claimed", "alpha/" + self.sender["alias"], "pinned", "session"))
        self.assertEqual(claimed["main"], {"host": "alpha", "terminal_id": "term-a"})
        self.assertIn("agents", claimed)
        self.assertNotIn("settings", claimed)
        other = {**self.environment, "HERDR_PANE_ID": self.recipient["pane_id"], "HERDR_TERMINAL_ID": "term-b"}
        completed, refused = self.cli("repo", "main", "claim", "--user-quote", "me", environment=other)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(refused["error"]["code"], "main_exists")
        completed, request = self.cli("repo", "main", "claim", "--user-quote", "switch",
                                      "--replace", claimed["main_address"], environment=other)
        self.assertEqual(completed.returncode, 0, request)
        self.assertEqual(set(request), {"outcome", "current_main", "code", "expires_in_seconds", "next"})
        completed, same_turn = self.cli("repo", "main", "claim", "--replace", claimed["main_address"],
                                        "--confirm", request["code"], environment=other)
        self.assertEqual(same_turn["error"]["code"], "confirm_same_turn")
        completed, verbose = self.cli("repo", "main", "claim", "--verbose")
        self.assertEqual(verbose["outcome"], "already_main")

    def test_mail_dismiss_cli_atomic_flags_audit_and_read_projections(self):
        first = self.mail.send(self.sender, self.recipient, body="First closed terminal")
        second = self.mail.send(self.sender, self.recipient, body="Second closed terminal")
        # Real reconcile marks queued mail undeliverable without a native ACK.
        self.snapshot["agents"] = [raw for raw in self.snapshot["agents"] if raw["terminal_id"] != "term-b"]
        self.snapshot["panes"] = [raw for raw in self.snapshot["panes"] if raw["terminal_id"] != "term-b"]
        self.snapshot_path.write_text(json.dumps({"result": self.snapshot}))
        AgentRegistry(self.store).reconcile(self.snapshot, refresh_display=False)
        completed, result = self.cli("mail", "dismiss", "--message", first["message_id"],
                                     "--message", first["message_id"], "--message", second["message_id"],
                                     "--reason", "Recipient closed; resolved by sender")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(len(result["dismissals"]), 2)
        audit = result["dismissals"][0]
        self.assertEqual(audit["actor_terminal_id"], self.sender["terminal_id"])
        self.assertEqual(audit["reason"], "Recipient closed; resolved by sender")
        repeated, again = self.cli("mail", "dismiss", "--message", first["message_id"], "--reason", "Ignored")
        self.assertEqual(repeated.returncode, 0)
        self.assertEqual(again["dismissals"], [audit])
        for arguments in (("mail", "show", "--thread", first["thread_id"]),
                          ("mail", "threads", "--repo", self.repo_id)):
            completed, view = self.cli(*arguments)
            self.assertEqual(completed.returncode, 0)
            messages = view["messages"] if "messages" in view else [
                message for thread in view["threads"] for message in thread["messages"]]
            found = next(message for message in messages if message["message_id"] == first["message_id"])
            self.assertEqual({key: found["dismissal"][key] for key in audit}, audit)
            self.assertIn("failure", found["dismissal"])
            self.assertEqual(found["state"], "undeliverable")

    def test_mail_dismiss_cli_reason_usage_and_domain_exit_codes(self):
        sent = self.mail.send(self.sender, self.recipient, body="Not undeliverable")
        for arguments in (("mail", "dismiss", "--message", sent["message_id"]),
                          ("mail", "dismiss", "--reason", "Missing ID")):
            result = subprocess.run([sys.executable, "-m", "ham", "cli", *arguments], cwd=ROOT,
                                    env=self.environment, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 2)
        for message_id, reason, code in ((sent["message_id"], " \t", "missing_reason"),
                                         (sent["message_id"], "Not eligible", "not_undeliverable"),
                                         ("invalid", "Bad ID", "invalid_id")):
            completed, result = self.cli("mail", "dismiss", "--message", message_id, "--reason", reason)
            self.assertEqual(completed.returncode, 1)
            self.assertEqual(result["error"]["code"], code)
        copied_launcher = ROOT / ".agents/skills/herdr-agent-messenger/scripts/herdr_agent_messenger.py"
        result = subprocess.run([sys.executable, str(copied_launcher), "mail", "dismiss", "--help"],
                                cwd=self.repo, env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertIn("--message", result.stdout)
        self.assertIn("--reason", result.stdout)

    def test_runtime_status_without_client_reports_healthy_readonly_summary(self):
        home = Path(self.environment["HOME"])
        destinations = {"omp": home / ".omp/agent/extensions", "claude": home / ".claude"}
        for client, destination in destinations.items():
            manage("install", destination, client=client)
        with self.store.transaction() as connection:
            connection.execute("UPDATE agents SET extension_present=1")
        before = self.database_state(self.store)
        files = {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
        completed, result = self.cli("runtime", "status")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(result["clients"], [
            {**manage("status", destination, client=client), "error": None}
            for client, destination in destinations.items()
        ])
        self.assertEqual(result["sessions"], {
            "omp": {"receiver_registered": 1, "receiver_absent": 0},
            "claude": {"receiver_registered": 0, "receiver_absent": 0},
            "codex": {"receiver_registered": 2, "receiver_absent": 0},
        })
        self.assertEqual(result["ledger"], {"available": True, "error": None})
        self.assertEqual(result["next_steps"], [])
        self.assertEqual(self.database_state(self.store), before)
        self.assertEqual({path: path.read_bytes() for path in home.rglob("*") if path.is_file()}, files)
        self.assert_native_status_probes_readonly()

    def test_runtime_status_without_ledger_reports_unknown_counts_without_creating_home(self):
        home = self.root / "absent-runtime-home"
        environment = {**self.environment, "HOME": str(home),
                       "HERDR_AGENT_LEDGER_DIR": str(home / "ledger")}
        completed, result = self.cli("runtime", "status", environment=environment)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(result["clients"], [
            {"client": client, "destination": str(destination), "installed": False,
             "owner": None, "error": None}
            for client, destination in (("omp", home / ".omp/agent/extensions"),
                                        ("claude", home / ".claude"))
        ])
        self.assertEqual(result["sessions"], {
            client: {"receiver_registered": None, "receiver_absent": None}
            for client in ("omp", "claude", "codex")
        })
        self.assertIsNone(result["native_wake"]["claude"]["sessions"])
        self.assertIsNone(result["native_wake"]["codex"]["sessions"])
        self.assertFalse(result["native_wake"]["codex"]["runtime_install_required"])
        self.assertIs(result["ledger"]["available"], False)
        self.assertEqual(result["ledger"]["error"]["code"], "ledger_not_initialized")
        self.assertTrue(result["ledger"]["error"]["message"])
        self.assertTrue(any("ledger reconcile" in step for step in result["next_steps"]))
        self.assertFalse(any("runtime install" in step for step in result["next_steps"]))
        self.assertFalse(home.exists())
        self.assertFalse(self.herdr_calls.exists())

    def test_runtime_status_during_bootstrap_reports_unavailable_without_schema_writes(self):
        directory = self.root / "runtime-bootstrapping-ledger"
        directory.mkdir()
        path = directory / "ledger.sqlite3"
        path.touch()
        environment = {**self.environment, "HERDR_AGENT_LEDGER_DIR": str(directory)}
        completed, result = self.cli("runtime", "status", environment=environment)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(result["ledger"]["error"]["code"], "ledger_not_initialized")
        self.assertIs(result["ledger"]["available"], False)
        self.assertEqual(result["sessions"], {
            client: {"receiver_registered": None, "receiver_absent": None}
            for client in ("omp", "claude", "codex")
        })
        self.assertEqual(path.read_bytes(), b"")
        self.assertEqual({item.name for item in directory.iterdir()}, {"ledger.sqlite3"})
        self.assertFalse(self.herdr_calls.exists())

    def test_runtime_status_reports_schema_upgrade_without_migrating_or_inventing_zero_counts(self):
        with self.store.transaction() as connection:
            connection.execute("UPDATE ledger_meta SET value=? WHERE key='schema_version'",
                               (str(SCHEMA_VERSION - 1),))
        before = self.database_state(self.store)
        completed, result = self.cli("runtime", "status")
        self.assertEqual(completed.returncode, 0)
        self.assertIs(result["ledger"]["available"], False)
        self.assertEqual(result["ledger"]["error"]["code"], "schema_upgrade_required")
        self.assertEqual(result["sessions"], {
            client: {"receiver_registered": None, "receiver_absent": None}
            for client in ("omp", "claude", "codex")
        })
        self.assertTrue(any("ledger reconcile" in step for step in result["next_steps"]))
        self.assertEqual(self.database_state(self.store), before)
        self.assertFalse(self.herdr_calls.exists())

    def test_runtime_status_counts_only_active_local_clients_across_repositories_and_gives_remedies(self):
        current = json.loads(json.dumps(self.snapshot))
        states = []
        for scope in ("local", "remote", "inactive"):
            for client in ("omp", "claude", "codex"):
                for registered in (0, 1):
                    terminal = f"{scope}-{client}-{registered}"
                    pane = {"terminal_id": terminal, "pane_id": terminal, "workspace_id": "w1"}
                    current["panes"].append(pane)
                    current["agents"].append({
                        **pane, "agent": client, "agent_status": "idle", "name": terminal,
                        "agent_session": {"value": terminal},
                        "cwd": str(self.root / "other" if client == "codex" else self.repo),
                    })
                    states.append((registered, "beta" if scope == "remote" else self.store.host,
                                   int(scope != "inactive"), terminal))
        AgentRegistry(self.store).reconcile(current, refresh_display=False)
        with self.store.transaction() as connection:
            connection.execute("UPDATE agents SET active=0")
            connection.executemany(
                "UPDATE agents SET extension_present=?,host=?,active=? WHERE terminal_id=?", states)
        manage("install", Path(self.environment["HOME"]) / ".omp/agent/extensions")
        before = self.database_state(self.store)
        completed, result = self.cli("runtime", "status")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(result["sessions"], {
            client: {"receiver_registered": 1, "receiver_absent": 1}
            for client in ("omp", "claude", "codex")
        })
        self.assertEqual(result["ledger"], {"available": True, "error": None})
        omp = next(step for step in result["next_steps"] if step.startswith("omp:"))
        self.assertIn("1 sessions without receiver", omp)
        self.assertIn("activation pending", omp)
        self.assertIn("restart", omp)
        self.assertNotIn("`runtime install", omp)
        claude = next(step for step in result["next_steps"] if step.startswith("claude:"))
        self.assertIn("1 sessions without receiver", claude)
        self.assertIn("user", claude)
        self.assertIn("runtime install claude", claude)
        self.assertIn("restart", claude)
        self.assertFalse(any(step.startswith("codex:") for step in result["next_steps"]))
        self.assertEqual(self.database_state(self.store), before)
        native_sessions = [session for capability in result["native_wake"].values()
                           for session in capability["sessions"]]
        self.assertEqual({session["terminal_id"] for session in native_sessions},
                         {"local-claude-0", "local-claude-1", "local-codex-0", "local-codex-1"})
        self.assert_native_status_probes_readonly()

    def test_runtime_status_next_steps_skip_clients_without_active_local_sessions(self):
        for used in ("omp", "claude", "codex"):
            with self.subTest(used=used):
                with self.store.transaction() as connection:
                    connection.execute("UPDATE agents SET client=?,extension_present=0", (used,))
                completed, result = self.cli("runtime", "status")
                self.assertEqual(completed.returncode, 0)
                if used == "codex":
                    self.assertEqual(result["next_steps"], [])
                else:
                    self.assertEqual(len(result["next_steps"]), 1)
                    self.assertIn(f"runtime install {used}", result["next_steps"][0])
                self.assert_native_status_probes_readonly()

    def test_runtime_status_separates_codex_binary_presence_from_session_discovery(self):
        # Give this test explicit client roles instead of inheriting the mail fixture's
        # Codex sender and OMP recipient. Include Codex in both repository scopes.
        with self.store.transaction() as connection:
            connection.executemany(
                "UPDATE agents SET client=? WHERE agent_id=?",
                (("omp", self.sender["agent_id"]),
                 ("codex", self.recipient["agent_id"]),
                 ("codex", self.other["agent_id"])))
        before = self.database_state(self.store)
        with mock.patch.object(runtime_installer.wake_codex, "find_codex_binary", return_value="/fixture/codex"), \
             mock.patch.object(runtime_installer.wake_codex, "discover",
                               side_effect=WakeUnavailable("codex_no_rollout", "Shared daemon has no pane binding")) as discover:
            result = runtime_installer.health_summary(self.environment)
        codex = result["native_wake"]["codex"]
        self.assertTrue(codex["binary_available"])
        self.assertFalse(codex["runtime_install_required"])
        self.assertEqual({session["terminal_id"] for session in codex["sessions"]},
                         {self.recipient["terminal_id"], self.other["terminal_id"]})
        self.assertEqual(discover.call_count, 2)
        self.assertEqual({call.args[0]["agent_id"] for call in discover.call_args_list},
                         {self.recipient["agent_id"], self.other["agent_id"]})
        self.assertTrue(all(not session["discoverable"] and session["reason"] == "codex_no_rollout"
                            for session in codex["sessions"]))
        self.assertTrue(any("shared app-server" in limitation for limitation in codex["limitations"]))
        self.assertFalse(any("codex" in step and "runtime install" in step for step in result["next_steps"]))
        self.assertEqual(self.database_state(self.store), before)

    def test_runtime_status_reports_codex_missing_and_never_installs_a_runtime(self):
        with mock.patch.object(runtime_installer.wake_codex, "find_codex_binary", return_value=None), \
             mock.patch.object(runtime_installer, "manage", wraps=manage) as managed:
            result = runtime_installer.health_summary(self.environment)
        codex = result["native_wake"]["codex"]
        self.assertFalse(codex["binary_available"])
        self.assertTrue(all(not session["discoverable"] and session["reason"] == "codex_missing"
                            for session in codex["sessions"]))
        self.assertTrue(all(call.args[0] == "status" and call.kwargs["client"] in {"omp", "claude"}
                            for call in managed.call_args_list))
        self.assertFalse((Path(self.environment["HOME"]) / ".codex").exists())
        self.assertFalse(self.herdr_calls.exists())

    def test_runtime_status_reports_discoverable_codex_without_hook_as_discovery_not_readiness(self):
        with mock.patch.object(runtime_installer.wake_codex, "find_codex_binary", return_value="/fixture/codex"), \
             mock.patch.object(runtime_installer.wake_codex, "discover", return_value=object()):
            result = runtime_installer.health_summary(self.environment)
        codex = result["native_wake"]["codex"]
        self.assertTrue(all(session["discoverable"] and session["reason"] is None
                            for session in codex["sessions"]))
        self.assertTrue(any("not wake-ready" in limitation for limitation in result["wake_limitations"]))
        self.assertTrue(any("editor input is not observable" in limitation
                            for limitation in result["wake_limitations"]))

    def test_runtime_status_claude_registration_does_not_hide_target_unavailability(self):
        with self.store.transaction() as connection:
            connection.execute("UPDATE agents SET client='claude',extension_present=0")
            connection.execute("UPDATE agents SET extension_present=1 WHERE agent_id=?", (self.sender["agent_id"],))
        with mock.patch.object(runtime_installer.wake_claude, "discover",
                               side_effect=WakeUnavailable("socket_missing", "Peer socket is absent")) as discover:
            result = runtime_installer.health_summary(self.environment)
        claude = result["native_wake"]["claude"]
        self.assertTrue(claude["runtime_install_required"])
        sessions = {session["agent_id"]: session for session in claude["sessions"]}
        self.assertEqual(sessions[self.sender["agent_id"]]["reason"], "socket_missing")
        self.assertEqual(sessions[self.recipient["agent_id"]]["reason"], "extension_absent")
        self.assertTrue(all(not session["discoverable"] for session in sessions.values()))
        discover.assert_called_once()

    def test_runtime_status_reports_conflict_without_recommending_replacement_or_hiding_other_client(self):
        home = Path(self.environment["HOME"])
        omp = home / ".omp/agent/extensions"
        claude = home / ".claude"
        omp.mkdir(parents=True)
        (omp / RUNTIME).write_text("Foreign receiver; preserve.")
        manage("install", claude, client="claude")
        with self.store.transaction() as connection:
            connection.execute("UPDATE agents SET client='omp',extension_present=0")
        before = self.database_state(self.store)
        completed, result = self.cli("runtime", "status")
        self.assertEqual(completed.returncode, 0)
        rows = {row["client"]: row for row in result["clients"]}
        self.assertEqual(rows["omp"]["error"]["code"], "foreign_runtime")
        self.assertIs(rows["omp"]["installed"], False)
        self.assertEqual(rows["claude"], {**manage("status", claude, client="claude"), "error": None})
        step = next(step for step in result["next_steps"] if step.startswith("omp:"))
        self.assertIn("foreign_runtime", step)
        self.assertIn("conflict", step.lower())
        self.assertNotIn("runtime install omp", step)
        self.assertEqual((omp / RUNTIME).read_text(), "Foreign receiver; preserve.")
        self.assertFalse((omp / MANIFEST).exists())
        self.assertEqual(self.database_state(self.store), before)
        self.assertFalse(self.herdr_calls.exists())

    def test_runtime_status_with_client_reports_ownership_at_selected_destinations(self):
        home = Path(self.environment["HOME"])
        claude = self.root / "custom-claude"
        environment = {**self.environment, "CLAUDE_CONFIG_DIR": str(claude)}
        destinations = {"omp": home / ".omp/agent/extensions", "claude": claude}
        before = self.database_state(self.store)
        for client, destination in destinations.items():
            for installed in (False, True):
                with self.subTest(client=client, installed=installed):
                    if installed:
                        manage("install", destination, client=client)
                    completed, result = self.cli("runtime", "status", client, environment=environment)
                    self.assertEqual(completed.returncode, 0)
                    self.assertEqual(result["client"], client)
                    self.assertEqual(result["destination"], str(destination))
                    self.assertIs(result["installed"], installed)
                    if installed:
                        self.assertEqual(result["owner"], runtime_installer.OWNER)
            explicit = self.root / f"explicit-{client}"
            completed, result = self.cli("runtime", "status", client, "--destination", str(explicit),
                                         environment=environment)
            self.assertEqual(completed.returncode, 0)
            self.assertEqual(result["client"], client)
            self.assertEqual(result["destination"], str(explicit))
            self.assertFalse(result["installed"])
            self.assertFalse(explicit.exists())
        self.assertFalse((home / ".claude").exists())
        self.assertEqual(self.database_state(self.store), before)
        self.assertFalse(self.herdr_calls.exists())

    def test_runtime_status_destination_without_client_is_rejected_without_side_effects(self):
        destination = self.root / "ambiguous-runtime"
        before = self.database_state(self.store)
        completed, result = self.cli("runtime", "status", "--destination", str(destination))
        self.assertEqual((completed.returncode, result["error"]["code"]), (1, "invalid_destination"))
        self.assertIn("client", result["error"]["message"].lower())
        self.assertFalse(destination.exists())
        self.assertEqual(self.database_state(self.store), before)
        self.assertFalse(self.herdr_calls.exists())

    def test_status_views_without_ledger_keep_empty_shapes_without_bootstrap(self):
        missing = self.root / "absent-ledger-home"
        environment = {**self.environment, "HOME": str(missing),
                       "HERDR_AGENT_LEDGER_DIR": str(missing / "ledger")}
        for operation in ("list", "board"):
            for repo_id in (None, self.repo_id):
                with self.subTest(operation=operation, repo_id=repo_id):
                    arguments = ["status", operation]
                    if repo_id is not None:
                        arguments += ["--repo", repo_id]
                    completed, result = self.cli(*arguments, environment=environment)
                    self.assertEqual(completed.returncode, 0)
                    self.assertEqual(result, {"repo_id": repo_id, "agents": [],
                                             **({"hosts": []} if operation == "board" else {})})
        self.assertFalse(missing.exists())
        self.assertFalse(self.herdr_calls.exists())

    def test_status_views_during_first_bootstrap_return_empty_without_mutation(self):
        directory = self.root / "bootstrapping-ledger"
        directory.mkdir()
        path = directory / "ledger.sqlite3"
        environment = {**self.environment, "HERDR_AGENT_LEDGER_DIR": str(directory)}
        with sqlite3.connect(path) as connection:
            pass
        for metadata_table in (False, True):
            if metadata_table:
                with sqlite3.connect(path) as connection:
                    connection.execute("CREATE TABLE ledger_meta(key TEXT PRIMARY KEY,value TEXT)")
            before = path.read_bytes()
            for operation in ("list", "board"):
                with self.subTest(metadata_table=metadata_table, operation=operation):
                    completed, result = self.cli("status", operation, environment=environment)
                    self.assertEqual(completed.returncode, 0)
                    self.assertEqual(result, {"repo_id": None, "agents": [],
                                             **({"hosts": []} if operation == "board" else {})})
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual({item.name for item in directory.iterdir()}, {"ledger.sqlite3"})
        self.assertFalse(self.herdr_calls.exists())

    def test_status_views_do_not_hide_other_ledger_errors(self):
        for operation in ("list", "board"):
            with self.subTest(operation=operation), mock.patch.object(
                    LedgerStore, "open_readonly", side_effect=LedgerError("invalid_metadata", "broken")):
                with self.assertRaises(LedgerError) as raised:
                    ledger_cli.status_operation(operation, environment=self.environment)
                self.assertEqual(raised.exception.code, "invalid_metadata")

    def test_wire_readonly_export_during_bootstrap_returns_structured_ledger_error(self):
        directory = self.root / "bootstrapping-export"
        directory.mkdir()
        path = directory / "ledger.sqlite3"
        path.touch()
        environment = {**self.environment, "HERDR_AGENT_LEDGER_DIR": str(directory)}
        envelope = {"protocol": 1, "transport_host": "peer", "transport_uuid": str(uuid.uuid4()),
                    "payload": {"refresh": False, "resources": True}}
        completed, result = self.cli("ledger", "status-export", "--wire",
                                     stdin=envelope, environment=environment)
        self.assertEqual((completed.returncode, result["error"]["code"]), (1, "ledger_not_initialized"))
        self.assertEqual(path.read_bytes(), b"")
        self.assertEqual({item.name for item in directory.iterdir()}, {"ledger.sqlite3"})
        self.assertFalse(self.herdr_calls.exists())

    def test_wire_export_resources_require_literal_true_without_registry_refresh(self):
        peer_id = str(uuid.uuid4())
        RemoteLedger(self.store, self.environment).add_peer(
            canonical_name="peer", uuid=peer_id, ssh_alias="fixture", remote_ham_root=str(ROOT))
        scanned = {"listeners": [], "serve": [], "error": None}
        before = self.database_state(self.store)
        for requested in (None, False, 1, "true", True):
            with self.subTest(resources=requested):
                envelope = {"protocol": 1, "transport_host": "peer", "transport_uuid": peer_id,
                            "payload": {"repo_id": self.repo_id, "refresh": False}}
                if requested is not None:
                    envelope["payload"]["resources"] = requested
                arguments = argparse.Namespace(command="ledger", ledger_command="status-export", wire=True)
                with mock.patch("ham.ledger.cli._stdin_object", return_value=envelope), \
                     mock.patch("ham.ops.resource_scan.scan_host_resources", return_value=scanned) as scanner, \
                     mock.patch.object(AgentRegistry, "refresh", side_effect=AssertionError("mutation")):
                    result = ledger_cli.dispatch(arguments, self.environment)
                self.assertEqual(scanner.call_count, 1 if requested is True else 0)
                self.assertEqual("resources" in result, requested is True)
        self.assertEqual(self.database_state(self.store), before)
        self.assertFalse(self.herdr_calls.exists())

    def test_threads_enumerate_sent_received_and_pending_without_touching_delivery(self):
        sent = self.mail.send(self.sender, self.recipient, body="Sent locally")
        received = self.mail.send(self.recipient, self.sender, body="Received locally")
        self.add_peer_endpoint()
        remote = {**self.recipient, "host": "beta"}
        pending = self.mail.send(self.sender, remote, body="Pending remote copy")
        self.mail.send(self.other, self.other, body="Different repo")
        before = self.database_state(self.store)
        ids, cursor = [], None
        while True:
            arguments = ["mail", "threads", "--repo", self.repo_id, "--limit", "1"]
            if cursor:
                arguments += ["--cursor", cursor]
            completed, result = self.cli(*arguments)
            self.assertEqual(completed.returncode, 0)
            ids.extend(row["thread_id"] for row in result["threads"])
            cursor = result["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(set(ids), {sent["thread_id"], received["thread_id"], pending["thread_id"]})
        self.assertEqual(len(ids), 3)
        completed, current = self.cli("mail", "threads")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(current["repo_id"], self.repo_id)
        self.assertEqual(self.database_state(self.store), before)

    def test_direct_history_pages_and_rejects_cursor_tampering(self):
        identities = [self.mail.begin_direct(self.repo_id, self.recipient, body="Direct " + str(index))["submission_id"]
                      for index in range(3)]
        self.mail.begin_direct(self.other["repo_id"], self.other, body="Other repository direct")
        before = self.database_state(self.store)
        completed, first = self.cli("mail", "direct-list", "--repo", self.repo_id, "--limit", "2")
        self.assertEqual(completed.returncode, 0)
        completed, second = self.cli("mail", "direct-list", "--repo", self.repo_id, "--limit", "2", "--cursor", first["next_cursor"])
        self.assertEqual(completed.returncode, 0)
        self.assertIsNone(second["next_cursor"])
        self.assertEqual({row["submission_id"] for row in first["submissions"] + second["submissions"]}, set(identities))
        token = first["next_cursor"]
        tampered = ("A" if token[0] != "A" else "B") + token[1:]
        for arguments in (("mail", "direct-list", "--repo", self.repo_id, "--cursor", tampered),
                          ("mail", "threads", "--repo", self.repo_id, "--cursor", token)):
            completed, error = self.cli(*arguments)
            self.assertEqual((completed.returncode, error["error"]["code"]), (1, "invalid_cursor"))
        self.assertEqual(self.database_state(self.store), before)

    def test_inbox_compact_and_verbose_keep_reply_context_without_acknowledging(self):
        parent = self.mail.send(self.sender, self.recipient, body="Review this")
        reply = self.mail.send(self.recipient, self.sender, body="OK", reply_to=parent["message_id"])
        before = self.database_state(self.store)
        for selection in ((), ("--message", reply["message_id"])):
            with self.subTest(selection=selection):
                completed, compact = self.cli("inbox", "read", *selection)
                self.assertEqual(completed.returncode, 0)
                self.assertNotIn("terminal_id", compact)
                message = compact["messages"][0]
                self.assertEqual(
                    (message["message_id"], message["thread_id"], message["sender"],
                     message["reply_to"], message["hop"], message["body"], message["state"]),
                    (reply["message_id"], parent["thread_id"], "alpha/" + self.recipient["alias"],
                     parent["message_id"], 1, "OK", "queued"))
                self.assertTrue({"payload_hash", "claimed_generation", "delivered_at"}.isdisjoint(message))
                completed, verbose = self.cli("inbox", "read", *selection, "--verbose")
                self.assertEqual(completed.returncode, 0)
                self.assertEqual(verbose, self.mail.read(self.sender, message_id=reply["message_id"]))
                self.assertIn("payload_hash", verbose["messages"][0])
                self.assertIn("delivered_at", verbose["messages"][0])
        self.assertEqual(self.database_state(self.store), before)

    def test_status_list_compact_and_verbose_preserve_the_python_api(self):
        before = self.database_state(self.store)
        completed, compact = self.cli("status", "list")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual({row["repo_id"] for row in compact["agents"]},
                         {self.repo_id, self.other["repo_id"]})
        self.assertTrue(all("agent_id" not in row and "session_ref" not in row
                            for row in compact["agents"]))
        expected = ledger_cli.status_operation("list", environment=self.environment)
        for arguments in (("status", "list", "--verbose"), ("status", "--verbose", "list")):
            completed, verbose = self.cli(*arguments)
            self.assertEqual(completed.returncode, 0)
            self.assertEqual(verbose, expected)
        completed, filtered = self.cli("status", "list", "--repo", self.repo_id)
        self.assertEqual(completed.returncode, 0)
        self.assertTrue(all("repo_id" not in row for row in filtered["agents"]))
        self.assertEqual(self.database_state(self.store), before)

    def test_board_queries_real_private_peer_and_reports_failure_without_inventing_agents(self):
        failure = self.add_peer_endpoint()
        before = [self.database_state(store) for store in (self.store, self.peer_store)]
        completed, board = self.cli("status", "board", "--repo", self.repo_id)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual({row["host"] for row in board["hosts"]}, {"alpha", "beta"})
        self.assertEqual({row["phase"] for row in board["agents"] if row["host"] == "beta"}, {"remote-review"})
        local = next(row for row in board["agents"] if row["address"] == "alpha/" + self.sender["alias"])
        self.assertEqual(local["summary"], "Read-only summary")
        self.assertTrue({"role", "turn_state", "phase", "summary", "unread", "extension_present",
                         "workspace", "devices", "servers", "stale"} <= local.keys())
        self.assertTrue({"agent_id", "session_ref", "generation", "status_updated_at", "last_seen"}.isdisjoint(local))
        self.assertTrue(all("agents" not in row for row in board["hosts"]))
        completed, verbose = self.cli("status", "board", "--repo", self.repo_id, "--verbose")
        self.assertEqual(completed.returncode, 0)
        full = next(row for row in verbose["agents"] if row["agent_id"] == self.sender["agent_id"])
        self.assertEqual(full["status_updated_at"], 125.0)
        self.assertEqual(full, next(row for row in verbose["hosts"][0]["agents"]
                                   if row["agent_id"] == self.sender["agent_id"]))
        failure.write_text("offline")
        completed, failed = self.cli("status", "board", "--repo", self.repo_id)
        self.assertEqual(completed.returncode, 0)
        peer = next(row for row in failed["hosts"] if row["host"] == "beta")
        self.assertEqual((peer["stale"], peer["unread"], peer["error"]["code"]),
                         (True, "?", "transport_unavailable"))
        self.assertNotIn("agents", peer)
        self.assertTrue(all(row["host"] == "alpha" for row in failed["agents"]))
        self.assertEqual([self.database_state(store) for store in (self.store, self.peer_store)], before)
        self.assertFalse(self.herdr_calls.exists(), "Stored-board reads must not inspect or mutate Herdr")

    def test_board_keeps_alias_and_summary_separate_from_marked_owned_border(self):
        registry = AgentRegistry(self.store)
        agent = next(row for row in registry.list() if row["agent_id"] == self.sender["agent_id"])
        projected = LedgerDisplay(self.store).projection({**agent, "role": "main"})
        self.assertTrue(projected.label.endswith(agent["alias"] + " · Read-only summary"))
        registry.set_display_label(agent["agent_id"], agent["last_ham_label"], projected.label)
        before = self.database_state(self.store)
        for options in ((), ("--verbose",)):
            with self.subTest(options=options):
                completed, board = self.cli("status", "board", "--host", "local", *options)
                self.assertEqual(completed.returncode, 0)
                if options:
                    row = next(item for item in board["agents"] if item["agent_id"] == agent["agent_id"])
                    self.assertEqual(row["alias"], agent["alias"])
                else:
                    row = next(item for item in board["agents"]
                               if item["address"] == "alpha/" + agent["alias"])
                    self.assertEqual(row["address"], "alpha/" + agent["alias"])
                self.assertEqual(row["phase"], "review")
                self.assertEqual(row["summary"], "Read-only summary")
                self.assertNotIn(projected.label, (row.get("alias"), row.get("address"), row["summary"]))
        self.assertEqual(self.database_state(self.store), before)
        self.assertFalse(self.herdr_calls.exists())

    def test_board_compact_omits_workspace_metadata_that_verbose_and_api_keep(self):
        self.snapshot["workspaces"] = [{"workspace_id": "w1", "label": "main-workspace",
                                        "worktree": {"repo_key": "shared", "is_linked_worktree": False}}]
        self.snapshot_path.write_text(json.dumps({"result": self.snapshot}))
        AgentRegistry(self.store).reconcile(self.snapshot, refresh_display=False)
        expected = ledger_cli.status_operation("board", environment=self.environment)
        self.assertEqual([row["workspace_id"] for row in expected["workspaces"]], ["w1"])
        completed, compact = self.cli("status", "board")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(set(compact), {"repo_id", "agents", "hosts"})
        completed, verbose = self.cli("status", "board", "--verbose")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(verbose["workspaces"], expected["workspaces"])

    def test_mutation_receipts_are_compact_by_default_and_full_with_verbose(self):
        # Receipt formatting is independent of display repair. Report truthful,
        # already-matching effective metadata and borders from the private fake.
        display = LedgerDisplay(self.store)
        registry = AgentRegistry(self.store)
        agents = registry.list()
        projections = {agent["pane_id"]: display.projection(agent) for agent in agents}
        # A matching snapshot is not authority for an ownership write. Model an
        # already-owned border so receipt tests need no live pane-get support.
        for agent in agents:
            registry.set_display_label(
                agent["agent_id"], agent["last_ham_label"], projections[agent["pane_id"]].label)
        for pane in self.snapshot["panes"]:
            pane["label"] = projections[pane["pane_id"]].label
        for agent in self.snapshot["agents"]:
            projected = projections[agent["pane_id"]]
            agent["display_agent"] = projected.display_agent
            agent["tokens"] = {key: getattr(projected, key)
                               for key in ("alias", "color", "recap", "phone", "emu")}
        self.snapshot_path.write_text(json.dumps({"result": self.snapshot}))
        full_receipt = {"payload_hash", "origin_host", "authoritative", "updated_at"}
        completed, sent = self.cli("mail", "send", "--to", "local/" + self.other["alias"], "--body", "Compact receipt")
        self.assertEqual(completed.returncode, 0)
        # The idle Codex recipient is wake-capable, so the FYI-delay advisory is part of the receipt.
        self.assertEqual(set(sent), {"message_id", "thread_id", "recipient_address", "state", "fyi_wake_after_seconds"})
        self.assertEqual((sent["state"], sent["recipient_address"]), ("queued", "alpha/" + self.other["alias"]))
        completed, verbose = self.cli("mail", "send", "--to", "local/" + self.other["alias"],
                                      "--body", "Full receipt", "--verbose")
        self.assertEqual(completed.returncode, 0)
        self.assertTrue(full_receipt <= verbose.keys())
        self.assertNotIn("warnings", verbose)

        inbound = [self.mail.send(self.other, self.sender, body="Handle " + name) for name in ("compact", "full")]
        completed, handled = self.cli("inbox", "handle", "--message", inbound[0]["message_id"])
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(handled, {"receipts": [{"message_id": inbound[0]["message_id"], "state": "handled"}]})
        completed, again = self.cli("inbox", "handle", "--message", inbound[1]["message_id"], "--verbose")
        self.assertEqual(completed.returncode, 0)
        self.assertTrue(full_receipt <= again["receipts"][0].keys())

        completed, repo = self.cli("repo", "show")
        self.assertEqual(completed.returncode, 0)
        completed, repo_full = self.cli("repo", "show", "--verbose")
        self.assertEqual(completed.returncode, 0)
        self.assertTrue({"settings", "requested_workspace_id", "conflicts"} <= repo_full.keys())
        self.assertEqual((repo["repo_id"], repo["mode"]), (self.repo_id, "auto"))
        self.assertNotIn("settings", repo)
        self.assertTrue({"agent_id", "generation", "session_ref"}.isdisjoint(repo["agents"][0]))
        self.assertEqual({row["address"] for row in repo["agents"]},
                         {"alpha/" + row["alias"] for row in (self.sender, self.recipient)})
        self.assertIn("agent_id", repo_full["agents"][0])

        # Explicit status writes still exercise the fake's unsupported pane get.
        completed, status = self.cli("status", "set", "review", "--summary", "Compact status")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual((status["phase"], status["summary"]), ("review", "Compact status"))
        self.assertEqual(status["display"], {"failed": ["w1:p1"]}, "Failures stay visible")
        completed, status_full = self.cli("status", "set", "review", "--summary", "Compact status", "--verbose")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(status_full["display"], {"updated": [], "failed": ["w1:p1"]})

    def test_dismiss_compact_keeps_stable_audit_fields_and_verbose_keeps_failure_evidence(self):
        first = self.mail.send(self.sender, self.recipient, body="Closed terminal")
        self.snapshot["agents"] = [raw for raw in self.snapshot["agents"] if raw["terminal_id"] != "term-b"]
        self.snapshot["panes"] = [raw for raw in self.snapshot["panes"] if raw["terminal_id"] != "term-b"]
        self.snapshot_path.write_text(json.dumps({"result": self.snapshot}))
        AgentRegistry(self.store).reconcile(self.snapshot, refresh_display=False)
        completed, compact = self.cli("mail", "dismiss", "--message", first["message_id"], "--reason", "Closed")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(set(compact["dismissals"][0]),
                         {"message_id", "actor_alias", "actor_terminal_id", "reason", "dismissed_at"})
        completed, verbose = self.cli("mail", "dismiss", "--message", first["message_id"],
                                      "--reason", "Ignored", "--verbose")
        self.assertEqual(completed.returncode, 0)
        audit = verbose["dismissals"][0]
        self.assertEqual(audit["failure"]["state"], "undeliverable")
        self.assertEqual({key: audit[key] for key in compact["dismissals"][0]}, compact["dismissals"][0])
        completed, view = self.cli("mail", "show", "--thread", first["thread_id"])
        self.assertEqual(view["messages"][0]["dismissal"], audit)

    def test_wire_read_only_export_validates_mode_and_keeps_status_unchanged(self):
        peer_id = str(uuid.uuid4())
        RemoteLedger(self.store, self.environment).add_peer(canonical_name="peer", uuid=peer_id,
                                                          ssh_alias="fixture", remote_ham_root=str(ROOT))
        envelope = {"protocol": 1, "transport_host": "peer", "transport_uuid": peer_id,
                    "payload": {"repo_id": self.repo_id, "refresh": False}}
        before = self.database_state(self.store)
        completed, result = self.cli("ledger", "status-export", "--wire", stdin=envelope)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(result["host"]["canonical_name"], "alpha")
        self.assertEqual(len(result["agents"]), 2)
        envelope["payload"]["refresh"] = 0
        completed, error = self.cli("ledger", "status-export", "--wire", stdin=envelope)
        self.assertEqual((completed.returncode, error["error"]["code"]), (1, "invalid_request"))
        self.assertEqual(self.database_state(self.store), before)
        self.assertFalse(self.herdr_calls.exists())


if __name__ == "__main__":
    unittest.main()
