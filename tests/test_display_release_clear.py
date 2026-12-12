"""A border HAM owns is cleared once, and only once, when its agent exits to a shell."""
import tests.ham_test_support as ham_test_support  # Protect live state before product imports.

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ham.ledger import display_clear, display_repair
from ham.ledger.status import AgentRegistry
from ham.ledger.store import LedgerError, LedgerStore
from tests.test_display_repair import EffectiveDisplay


class ShellDisplay(EffectiveDisplay):
    """Adds an optional agent on `pane get`."""

    def __init__(self):
        super().__init__()
        self.pane_agent = None
        self.before_rename = None

    def __call__(self, command):
        command = list(command)
        if command[:2] == ["pane", "rename"] and self.before_rename is not None:
            callback, self.before_rename = self.before_rename, None
            callback()
        result = super().__call__(command)
        if command[:2] == ["pane", "get"] and self.pane_agent and result.returncode == 0:
            payload = json.loads(result.stdout)
            payload["result"]["pane"]["agent"] = self.pane_agent
            result = subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        return result


class ReleaseClearTest(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict("os.environ")
        environment.start().pop("NO_COLOR", None)
        self.addCleanup(environment.stop)
        temporary = tempfile.TemporaryDirectory(prefix="ham-release-clear-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = LedgerStore(self.root / "ledger", canonical_name="release-clear-test")
        identity = mock.patch("ham.ledger.status.repository_identity", return_value={
            "repo_id": "release-clear-repo", "is_main_checkout": True})
        identity.start()
        self.addCleanup(identity.stop)
        with self.store.transaction() as connection:
            connection.execute("INSERT INTO repos VALUES (?,NULL,?)", ("release-clear-repo", 1.0))
        self.herdr = ShellDisplay()
        self.registry = AgentRegistry(self.store, display_runner=self.herdr)
        pane = {"terminal_id": "terminal", "pane_id": "pane", "workspace_id": "workspace"}
        self.pane = pane
        self.agent_row = {**pane, "agent": "omp", "name": "orange-rabbit", "agent_status": "idle",
                          "agent_session": {"value": "session"}, "cwd": str(self.repo)}
        self.template = {"panes": [pane], "agents": [self.agent_row]}
        process = mock.patch("subprocess.run", side_effect=AssertionError("real subprocess forbidden"))
        process.start()
        self.addCleanup(process.stop)
        self.registry.reconcile(self.snapshot(), now=100)
        self.registry.reconcile(self.snapshot(), now=101)
        self.owned = self.agent()["last_ham_label"]
        self.assertTrue(self.owned)
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.herdr.commands.clear()

    def snapshot(self):
        return self.herdr.snapshot(self.template)

    def agent(self):
        with self.store.read() as connection:
            row = connection.execute("SELECT * FROM agents ORDER BY generation DESC").fetchone()
        return dict(row)

    def entries(self):
        with self.store.read() as connection:
            return display_clear.load(connection)

    def release(self, now):
        """Report the same terminal as an open shell."""
        self.template = {"panes": [self.pane], "agents": []}
        self.registry.reconcile(self.snapshot(), now=now)

    def renames(self):
        return [command for command in self.herdr.commands if command[:2] == ["pane", "rename"]]

    def test_exact_owned_name_is_cleared_once_when_agent_exits_to_shell(self):
        self.release(200)
        self.assertEqual(self.herdr.labels["pane"], "")
        self.assertEqual(self.renames(), [["pane", "rename", "pane", "--clear"]])
        self.assertEqual(self.entries(), {})
        row = self.agent()
        self.assertEqual((row["active"], row["last_ham_label"]), (0, self.owned))
        # The shell stays a shell: later sweeps neither rename nor re-record.
        self.herdr.commands.clear()
        self.registry.reconcile(self.snapshot(), now=201)
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})

    def test_manual_name_is_kept_and_forgotten(self):
        self.herdr.labels["pane"] = "my own name"
        self.release(200)
        self.assertEqual(self.herdr.labels["pane"], "my own name")
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})

    def test_manual_rename_after_release_is_kept_on_retry(self):
        self.herdr.rename_fails = True
        self.release(200)
        self.assertEqual(set(self.entries()), {"pane"})
        self.herdr.rename_fails = False
        self.herdr.labels["pane"] = "renamed after release"
        self.registry.reconcile(self.snapshot(), now=300)
        self.assertEqual(self.herdr.labels["pane"], "renamed after release")
        self.assertEqual(self.entries(), {})

    def test_rename_between_snapshot_and_lock_is_kept(self):
        # The snapshot still shows the old label, but pane get is the fresh read.
        snapshot = self.snapshot()
        self.template = {"panes": [self.pane], "agents": []}
        released = self.snapshot()
        self.assertEqual(released["panes"][0]["label"], self.owned)
        self.herdr.labels["pane"] = "typed just now"
        self.registry.reconcile(released, now=200)
        self.assertEqual(self.herdr.labels["pane"], "typed just now")
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})
        del snapshot

    def test_unclaimed_empty_or_foreign_label_is_never_recorded(self):
        with self.store.transaction() as connection:
            connection.execute("UPDATE agents SET last_ham_label=NULL")
        self.release(200)
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})

    def test_session_replacement_on_same_terminal_is_not_cleared(self):
        self.agent_row["agent_session"] = {"value": "second-session"}
        self.registry.reconcile(self.snapshot(), now=200)
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})
        self.assertNotEqual(self.herdr.labels["pane"], "")

    def test_restored_pane_with_new_terminal_is_not_cleared(self):
        self.pane = {**self.pane, "terminal_id": "restored-terminal"}
        self.herdr.terminals["pane"] = "restored-terminal"
        self.template = {"panes": [self.pane], "agents": []}
        self.registry.reconcile(self.snapshot(), now=200)
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})

    def test_closed_terminal_is_not_touched(self):
        self.template = {"panes": [], "agents": []}
        self.registry.reconcile(self.snapshot(), now=200)
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})

    def test_shell_that_was_already_inactive_is_not_cleaned_retroactively(self):
        self.herdr.rename_fails = True
        self.release(200)
        self.herdr.rename_fails = False
        with self.store.transaction() as connection:
            display_clear.save(connection, {})
        self.herdr.commands.clear()
        self.registry.reconcile(self.snapshot(), now=500)
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.assertEqual(self.renames(), [])

    def test_busy_display_lock_retries_on_a_later_sweep(self):
        # A full sweep never commits while a pane slot is busy, so contention
        # can only hit the clear step that follows the commit.
        real_lock = self.store.display_lock
        busy = {"on": True}

        def contended(host, pane_id, **options):
            if busy["on"] and "error_code" not in options:
                raise LedgerError("display_busy", "busy")
            return real_lock(host, pane_id, **options)

        with mock.patch.object(self.store, "display_lock", side_effect=contended):
            self.release(200)
            self.assertEqual(self.herdr.labels["pane"], self.owned)
            self.assertEqual(self.entries()["pane"]["attempts"], 1)
            # Backoff: no new attempt before it expires, even though a sweep ran.
            self.registry.reconcile(self.snapshot(), now=201)
            self.assertEqual(self.entries()["pane"]["attempts"], 1)
            busy["on"] = False
            self.registry.reconcile(self.snapshot(), now=300)
        self.assertEqual(self.herdr.labels["pane"], "")
        self.assertEqual(self.entries(), {})

    def test_lookup_and_rename_failures_retry_then_give_up(self):
        self.herdr.pane_get_fails = True
        self.release(200)
        self.assertEqual(self.entries()["pane"]["attempts"], 1)
        self.herdr.pane_get_fails = False
        self.herdr.rename_fails = True
        self.registry.reconcile(self.snapshot(), now=300)
        self.assertEqual(self.entries()["pane"]["attempts"], 2)
        now = 400
        while "pane" in self.entries():
            self.registry.reconcile(self.snapshot(), now=now)
            now += 1000
            self.assertLess(now, 10000, "retry budget must be bounded")
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.assertEqual(len(self.renames()), display_repair.MAX_ATTEMPTS - 1)

    def test_agent_reported_by_pane_get_at_lock_time_blocks_clear(self):
        self.herdr.pane_agent = "omp"
        self.release(200)
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})

    def test_agent_registered_before_the_clear_runs_blocks_it(self):
        self.herdr.rename_fails = True
        self.release(200)
        self.herdr.rename_fails = False
        self.template = {"panes": [self.pane], "agents": [self.agent_row]}
        self.registry.reconcile(self.snapshot(), now=300)
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.assertEqual(self.entries(), {})

    def test_pane_is_read_last_right_before_the_rename(self):
        self.release(200)
        names = [command[:2] for command in self.herdr.commands
                 if command[:2] in (["pane", "get"], ["pane", "rename"])]
        self.assertEqual(names[-2:], [["pane", "get"], ["pane", "rename"]])

    def test_pending_request_does_not_survive_a_newer_generation_that_ended_again(self):
        self.herdr.rename_fails = True
        self.release(200)
        old_agent = self.entries()["pane"]["agent_id"]
        self.herdr.rename_fails = False
        self.template = {"panes": [self.pane], "agents": [self.agent_row]}
        self.registry.reconcile(self.snapshot(), now=201)
        newer = self.agent()
        self.assertNotEqual(newer["agent_id"], old_agent)
        # The newer generation ends without recorded ownership, so it records
        # nothing and could not replace the old request itself.
        with self.store.transaction() as connection:
            connection.execute("UPDATE agents SET last_ham_label=NULL WHERE agent_id=?",
                               (newer["agent_id"],))
        self.release(202)
        # Inside the backoff window the request is still queued, unattempted.
        self.assertEqual(self.entries()["pane"]["agent_id"], old_agent)
        self.herdr.commands.clear()
        self.registry.reconcile(self.snapshot(), now=900)
        self.assertEqual(self.herdr.labels["pane"], self.owned)
        self.assertEqual(self.renames(), [])
        self.assertEqual(self.entries(), {})

    def test_newer_generation_that_ended_with_ownership_replaces_the_request(self):
        self.herdr.rename_fails = True
        self.release(200)
        old_agent = self.entries()["pane"]["agent_id"]
        self.herdr.rename_fails = False
        self.template = {"panes": [self.pane], "agents": [self.agent_row]}
        self.registry.reconcile(self.snapshot(), now=201)
        self.herdr.commands.clear()
        self.release(202)
        self.assertNotEqual(self.agent()["agent_id"], old_agent)
        self.assertEqual(self.herdr.labels["pane"], "")
        self.assertEqual(len(self.renames()), 1)
        self.assertEqual(self.entries(), {})

    def test_worker_keeps_running_while_a_clear_is_pending(self):
        from ham.ledger import worker

        self.assertFalse(worker.maintenance_pending(self.store))
        self.herdr.rename_fails = True
        self.release(200)
        self.assertTrue(worker.maintenance_pending(self.store))
        self.herdr.rename_fails = False
        self.registry.reconcile(self.snapshot(), now=300)
        self.assertFalse(worker.maintenance_pending(self.store))

    def test_unexpected_exception_spends_the_retry_budget(self):
        from ham.ledger.display import LedgerDisplay

        with mock.patch.object(LedgerDisplay, "clear_released_border", side_effect=RuntimeError("boom")):
            self.release(200)
            self.assertEqual(self.entries()["pane"]["attempts"], 1)
            now = 300
            while "pane" in self.entries():
                self.registry.reconcile(self.snapshot(), now=now)
                now += 1000
                self.assertLess(now, 10000, "retry budget must be bounded")
        self.assertEqual(self.herdr.labels["pane"], self.owned)

    def test_user_rename_during_the_lock_window_is_the_only_unclosed_race(self):
        # Documented limit: pane get matched, then the user renamed before rename.
        self.herdr.before_rename = lambda: self.herdr.labels.__setitem__("pane", "late name")
        self.release(200)
        self.assertEqual(self.herdr.labels["pane"], "")


if __name__ == "__main__":
    unittest.main()
