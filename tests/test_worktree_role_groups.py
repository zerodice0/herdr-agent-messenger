"""Herdr workspace metadata groups host-local roles without moving user settings."""
import tests.ham_test_support as ham_test_support  # Protect the live ledger before product imports.

import copy
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from ham.agents.labels import alias_identity
from ham.agents.output import compact_repo_payload
from ham.ledger.display import SOURCE
from ham.ledger.mail import Mailbox
from ham.ledger.remote import RemoteLedger
from ham.ledger.settings import RepoSettings
from ham.ledger.status import AgentRegistry
from ham.ledger.store import LedgerError, LedgerStore, SCHEMA_VERSION
from ham.ledger.views import status_board
from tests.test_ledger_display import HerdrDisplay


class WorktreeRoleGroupsTest(unittest.TestCase):
    repo_id = "git:example/roles"
    repo_key = "/checkout/.git"

    @classmethod
    def setUpClass(cls):
        helper = Path.home() / ".config/herdr/scripts/agent_work.py"
        if helper.is_file():
            cls.work = Path(subprocess.run(
                [sys.executable, str(helper), "path", "--checkout", str(Path(__file__).resolve().parents[1]),
                 "--name", "worktree-role-tests"], check=True, text=True, capture_output=True).stdout.strip())
        else:
            cls.work = Path(os.environ.get("AGENT_WORK_ROOT", Path.home() / ".cache/agent-work")) / "worktree-role-tests"
            cls.work.mkdir(parents=True, exist_ok=True)

    def setUp(self):
        environment = mock.patch.dict("os.environ")
        environment.start().pop("NO_COLOR", None)
        self.addCleanup(environment.stop)
        temporary = tempfile.TemporaryDirectory(dir=self.work)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = LedgerStore(self.root / "ledger", canonical_name="alpha")
        terminals = ("main", "worker", "worker2", "other", "second")
        self.herdr = HerdrDisplay(["p-" + terminal for terminal in terminals],
                                  terminals={"p-" + terminal: terminal for terminal in terminals})
        self.registry = AgentRegistry(self.store, display_runner=self.herdr)
        self.settings = RepoSettings(self.store, display_runner=self.herdr)
        identity = mock.patch("ham.ledger.status.repository_identity", side_effect=lambda cwd, host: {
            "repo_id": "git:example/other" if cwd == "other-repo" else self.repo_id,
            "is_main_checkout": cwd == "main-checkout"})
        identity.start()
        self.addCleanup(identity.stop)

    def workspace(self, workspace_id, linked=False, repo_key=None):
        return {"workspace_id": workspace_id, "label": "label-" + workspace_id,
                "worktree": {"repo_key": self.repo_key if repo_key is None else repo_key,
                             "is_linked_worktree": linked}}

    def snapshot(self, *placements, workspaces=None):
        panes = [{"terminal_id": terminal, "pane_id": "p-" + terminal, "workspace_id": workspace}
                 for terminal, workspace, _ in placements]
        result = {"panes": panes, "agents": [
            {**pane, "agent": "omp", "agent_status": "idle", "name": pane["terminal_id"],
             "agent_session": {"value": "session-" + pane["terminal_id"]}, "cwd": cwd}
            for pane, (_, _, cwd) in zip(panes, placements)]}
        if workspaces is not None:
            result["workspaces"] = workspaces
        return result

    def on_pane(self, snapshot, terminal, pane_id):
        for rows in (snapshot["panes"], snapshot["agents"]):
            next(row for row in rows if row["terminal_id"] == terminal)["pane_id"] = pane_id
        return snapshot

    def grouped(self, *, main=True):
        placements = ([("main", "anchor", "main-checkout")] if main else []) + [
            ("worker", "w1", "worktree"), ("worker2", "w2", "worktree")]
        return self.snapshot(*placements, workspaces=[self.workspace("anchor"),
            self.workspace("w1", True), self.workspace("w2", True)])

    def register(self, snapshot, *, display=False):
        # Reused placements still observe the fake's current effective output.
        snapshot = copy.deepcopy(snapshot)
        for pane in snapshot["panes"]:
            pane["label"] = self.herdr.labels[pane["pane_id"]]
            pane["tokens"] = copy.deepcopy(self.herdr.metadata[pane["pane_id"]]["tokens"])
        for agent in snapshot["agents"]:
            metadata = self.herdr.metadata[agent["pane_id"]]
            agent["display_agent"] = metadata.get(SOURCE, {}).get("display_agent", "")
            agent["tokens"] = copy.deepcopy(metadata["tokens"])
        self.registry.reconcile(snapshot, refresh_display=display)
        return {agent["terminal_id"]: agent for agent in self.registry.list()}

    def target(self, terminal):
        return {"host": "alpha", "terminal_id": terminal}

    def show(self, workspace="w1"):
        return self.settings.show(self.repo_id, "alpha", workspace)

    def mutate(self, field, value, workspace="w1"):
        return self.settings.mutate(self.repo_id, field, value, host="alpha", workspace_id=workspace)

    def assert_error(self, code, operation):
        with self.assertRaises(LedgerError) as failure:
            operation()
        self.assertEqual(failure.exception.code, code)

    def test_auto_main_members_and_scope_read_across_linked_workspaces(self):
        agents = self.register(self.grouped())
        self.assertEqual({key: row["role"] for key, row in agents.items()},
                         {"main": "main", "worker": "worker", "worker2": "worker"})
        self.assertEqual({row["role_workspace_id"] for row in agents.values()}, {"anchor"})
        for workspace in ("anchor", "w1", "w2"):
            shown = self.show(workspace)
            self.assertEqual(shown["workspace_id"], "anchor")
            self.assertEqual(shown["requested_workspace_id"], workspace)
            self.assertEqual(shown["main"], self.target("main"))
            self.assertEqual(shown["computed_main"], self.target("main"))
            with self.store.read() as connection:
                self.assertEqual({row["terminal_id"] for row in self.settings.scope_agents(
                    connection, self.repo_id, "alpha", workspace)}, set(agents))

    def test_empty_anchor_never_elects_even_a_single_linked_agent(self):
        observed = self.snapshot(("worker", "w1", "worktree"), workspaces=[
            self.workspace("anchor"), self.workspace("w1", True)])
        agents = self.register(observed)
        self.assertEqual(agents["worker"]["role"], "worker")
        self.assertIsNone(self.show()["main"])
        self.assertIsNone(self.show()["computed_main"])
        remote = RemoteLedger(self.store)
        for address in ("main", "main@roles"):
            self.assert_error("main_unresolved", lambda: remote.resolve_recipient(address, agents["worker"]))

    def test_linked_main_checkout_cwd_cannot_auto_elect_under_empty_anchor(self):
        observed = self.snapshot(("worker", "w1", "main-checkout"), workspaces=[
            self.workspace("anchor"), self.workspace("w1", True)])
        agents = self.register(observed)
        self.assertEqual(agents["worker"]["is_main_checkout"], 1)
        self.assertEqual(agents["worker"]["role"], "worker")
        self.assertIsNone(self.show()["main"])
        # Even several linked agents claiming a main-checkout cwd cannot elect.
        extra = self.snapshot(("worker2", "w2", "main-checkout"))
        observed["agents"].extend(extra["agents"])
        observed["panes"].extend(extra["panes"])
        observed["workspaces"].append(self.workspace("w2", True))
        self.register(observed)
        self.assertIsNone(self.show()["main"])

    def test_group_mutations_store_at_anchor_and_manual_members_cover_whole_group(self):
        agents = self.register(self.grouped())
        self.mutate("mode", "manual")
        result = self.mutate("main", self.target("worker2"))
        self.assertEqual((result["workspace_id"], result["requested_workspace_id"]), ("anchor", "w1"))
        self.mutate("members", [self.target("main"), self.target("worker2")], "w2")
        self.assertEqual({key: self.settings.role(row) for key, row in agents.items()},
                         {"main": "worker", "worker": None, "worker2": "main"})
        with self.store.read() as connection:
            rows = connection.execute("SELECT workspace_id,field FROM workspace_settings").fetchall()
            self.assertEqual({tuple(row) for row in rows}, {("anchor", "main"), ("anchor", "members")})
        self.mutate("mode", "off")
        self.assertTrue(all(self.settings.role(row) is None for row in agents.values()))

    def test_empty_anchor_accepts_explicit_worktree_main_and_members(self):
        agents = self.register(self.grouped(main=False))
        self.mutate("main", self.target("worker"))
        self.assertEqual(self.show("w2")["main"], self.target("worker"))
        self.mutate("mode", "manual")
        self.mutate("members", [self.target("worker2")])
        self.assertEqual(self.settings.role(agents["worker"]), "main")
        self.assertEqual(self.settings.role(agents["worker2"]), "worker")

    def test_existing_linked_settings_are_retained_ignored_and_restored_on_close(self):
        observed = self.grouped()
        ungrouped = copy.deepcopy(observed)
        ungrouped["workspaces"] = ungrouped["workspaces"][1:]
        self.register(ungrouped)
        self.mutate("main", self.target("worker"))
        self.mutate("members", [self.target("worker2")], "w2")
        with self.store.read() as connection:
            original = [tuple(row) for row in connection.execute("SELECT * FROM workspace_settings ORDER BY workspace_id,field")]
        self.register(observed)
        self.assertEqual(self.show()["main"], self.target("main"))
        self.assertEqual(self.show("w2")["members"], [])
        # An unset anchor main does not import a linked workspace's explicit main.
        self.mutate("mode", "manual")
        self.assertIsNone(self.show()["main"])
        self.mutate("main", self.target("main"), "anchor")
        self.assertEqual(self.show()["main"], self.target("main"))
        with self.store.read() as connection:
            retained = [tuple(row) for row in connection.execute(
                "SELECT * FROM workspace_settings WHERE workspace_id!='anchor' ORDER BY workspace_id,field")]
            self.assertEqual(retained, original)
        self.register(ungrouped)
        self.assertEqual(self.show()["main"], self.target("worker"))
        self.assertEqual(self.show("w2")["members"], [self.target("worker2")])

    def test_plain_missing_metadata_and_missing_anchor_keep_independent_roles(self):
        for workspaces in (None, [self.workspace("w1", True), self.workspace("w2", True)],
                           [{"workspace_id": "w1"}, {"workspace_id": "w2"}]):
            with self.subTest(workspaces=workspaces):
                agents = self.register(self.snapshot(("worker", "w1", "worktree"),
                    ("worker2", "w2", "worktree"), workspaces=workspaces))
                self.assertEqual({row["role"] for row in agents.values()}, {"main"})
                self.assertEqual({row["role_workspace_id"] for row in agents.values()}, {"w1", "w2"})

    def test_multiple_nonlinked_workspaces_choose_deterministic_anchor_only_for_links(self):
        observed = self.grouped()
        observed["workspaces"].insert(0, self.workspace("z-anchor"))
        self.register(observed)
        with self.store.read() as connection:
            self.assertEqual(self.settings.scope_workspace(connection, self.repo_id, "alpha", "w1"), "anchor")
            self.assertEqual(self.settings.scope_workspace(connection, self.repo_id, "alpha", "z-anchor"), "z-anchor")
        observed["workspaces"].reverse()
        self.register(observed)
        self.assertEqual(self.show()["workspace_id"], "anchor")

    def test_repo_host_and_unrelated_repo_keys_do_not_leak_members_or_settings(self):
        observed = self.grouped()
        extra = self.snapshot(("other", "w2", "other-repo"), ("second", "independent", "main-checkout"))
        observed["agents"].extend(extra["agents"])
        observed["panes"].extend(extra["panes"])
        observed["workspaces"].append(self.workspace("independent", True, "/another/.git"))
        agents = self.register(observed)
        with self.store.transaction() as connection:
            connection.execute("INSERT INTO agents (agent_id,host,terminal_id,workspace_id,pane_id,session_ref,"
                "generation,client,repo_id,is_main_checkout,alias,first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("foreign", "beta", "foreign", "w1", "p-foreign", "session", 1, "omp", self.repo_id, 1, "foreign", 1, 1))
            connection.execute("INSERT INTO workspaces VALUES (?,?,?,?,?)", ("beta", "w1", self.repo_key, 0, "foreign"))
        with self.store.read() as connection:
            self.assertEqual({row["terminal_id"] for row in self.settings.scope_agents(
                connection, self.repo_id, "alpha", "w1")}, {"main", "worker", "worker2"})
            self.assertEqual({row["terminal_id"] for row in self.settings.scope_agents(
                connection, self.repo_id, "beta", "w1")}, {"foreign"})
        for target in (self.target("other"), self.target("second"), {"host": "beta", "terminal_id": "foreign"}):
            for field in ("main", "members"):
                with self.subTest(field=field, target=target):
                    self.assert_error("target_out_of_scope", lambda: self.mutate(
                        field, target if field == "main" else [target]))
        self.assertEqual(agents["second"]["role_workspace_id"], "independent")

    def test_main_routing_and_concrete_mail_delivery_use_group_target(self):
        agents = self.register(self.grouped())
        remote = RemoteLedger(self.store)
        for address in ("main", "main@roles", "local/main@roles", "alpha/main@" + self.repo_id):
            with self.subTest(address=address):
                recipient = remote.resolve_recipient(address, agents["worker"])
                self.assertEqual(recipient["terminal_id"], "main")
        recipient = remote.resolve_recipient("main", agents["worker"])
        sent = Mailbox(self.store).send(agents["worker"], recipient, body="Grouped coordinator")
        with self.store.read() as connection:
            delivery = connection.execute("SELECT * FROM deliveries WHERE message_id=?", (sent["message_id"],)).fetchone()
            self.assertEqual((delivery["recipient_terminal_id"], delivery["workspace_id"]), ("main", "anchor"))
        self.mutate("main", self.target("worker2"))
        self.assertEqual(remote.resolve_recipient("main", agents["worker"])["terminal_id"], "worker2")
        self.assertEqual(remote.resolve_recipient("main@roles", agents["worker"])["terminal_id"], "worker2")

    def test_main_at_repo_counts_groups_not_worktree_workspaces(self):
        observed = self.grouped()
        agents = self.register(observed)
        remote = RemoteLedger(self.store)
        self.assertEqual(remote.resolve_recipient("main@roles", agents["worker"])["terminal_id"], "main")
        extra = self.snapshot(("second", "independent", "main-checkout"))
        observed["agents"].extend(extra["agents"])
        observed["panes"].extend(extra["panes"])
        self.register(observed)
        self.assert_error("main_ambiguous", lambda: remote.resolve_recipient("main@roles", agents["worker"]))
        # Old peers without role_workspace_id retain independent-workspace semantics.
        rows = [{**agents["main"], "role": "main"},
                {**agents["main"], "terminal_id": "old-second", "workspace_id": "another", "role": "main"}]
        for row in rows:
            row.pop("role_workspace_id", None)
        with mock.patch.object(remote, "query_status", return_value={"agents": rows}):
            self.assert_error("main_ambiguous", lambda: remote.resolve_recipient("beta/main@roles", agents["worker"]))

    def test_member_moves_within_group_then_out_without_rewriting_anchor_settings(self):
        observed = self.grouped()
        self.register(observed)
        self.mutate("mode", "manual")
        self.mutate("main", self.target("main"))
        self.mutate("members", [self.target("worker")])
        before = self.show()["settings"]
        for rows in (observed["agents"], observed["panes"]):
            next(row for row in rows if row["terminal_id"] == "worker")["workspace_id"] = "w2"
        agents = self.register(observed)
        self.assertEqual(self.settings.role(agents["worker"]), "worker")
        for rows in (observed["agents"], observed["panes"]):
            next(row for row in rows if row["terminal_id"] == "worker")["workspace_id"] = "independent"
        agents = self.register(observed)
        self.assertIsNone(self.settings.role(agents["worker"]))
        self.assertEqual(self.show()["settings"], before)
        self.assert_error("target_out_of_scope", lambda: self.mutate("main", self.target("worker")))

    def test_stale_explicit_group_main_is_inert_without_rewriting_settings(self):
        observed = self.grouped()
        self.register(observed)
        self.mutate("main", self.target("worker2"))
        before = self.show()["settings"]["main"]
        observed["agents"] = [row for row in observed["agents"] if row["terminal_id"] != "worker2"]
        agents = self.register(observed)
        self.assertEqual(self.show()["main"], self.target("main"))
        self.assertEqual(self.show()["settings"]["main"], before)
        self.mutate("mode", "manual")
        self.assertIsNone(self.show()["main"])
        self.assertTrue(all(self.settings.role(row) is None for row in agents.values()))

    def test_restored_main_keeps_pin_when_both_agents_are_main_checkout(self):
        old = ("main", "anchor", "main-checkout")
        sibling = ("second", "anchor", "main-checkout")
        self.register(self.snapshot(old, sibling))
        before = self.mutate("main", self.target("main"), "anchor")["settings"]["main"]
        restored = self.on_pane(self.snapshot(("other", *old[1:]), sibling), "other", "p-main")
        restored["agents"][0]["agent"] = "codex"  # The client and session both changed.
        self.herdr.terminals["p-main"] = "other"
        agents = self.register(restored, display=True)
        self.assertEqual({key: row["role"] for key, row in agents.items()}, {"other": "main", "second": "worker"})
        shown = self.show("anchor")
        self.assertEqual(shown["main"], self.target("other"))
        self.assertEqual(shown["main_source"], "pinned")
        self.assertIsNone(shown["computed_main"])
        self.assertIsNone(shown["main_missing"])
        stamp = shown["settings"]["main"]
        self.assertEqual((stamp["changed_by"], stamp["version"]), ("restore", before["version"] + 1))
        self.assertIn("[메인]", self.herdr.labels["p-main"])
        self.register(restored)
        self.assertEqual(self.show("anchor")["settings"]["main"], stamp)
        manual = self.mutate("main", self.target("second"), "anchor")
        self.assertEqual(manual["main"], self.target("second"))
        self.assertEqual((manual["settings"]["main"]["changed_by"], manual["settings"]["main"]["version"]),
                         ("user", stamp["version"] + 1))

    def test_restored_manual_members_deduplicate_and_report_unavailable_member(self):
        observed = self.grouped()
        extra = self.on_pane(self.snapshot(("second", "w1", "worktree")), "second", "p-worker")
        for key in ("agents", "panes"):
            observed[key].extend(extra[key])
        self.register(observed)
        self.mutate("mode", "manual")
        self.mutate("main", self.target("main"))
        before = self.mutate("members", [self.target(name) for name in ("worker", "second", "worker2")])
        restored = self.on_pane(self.snapshot(("main", "anchor", "main-checkout"), ("other", "w1", "worktree"),
                                workspaces=observed["workspaces"]), "other", "p-worker")
        agents = self.register(restored)
        self.assertEqual(agents["other"]["role"], "worker")
        self.assertEqual(agents["other"]["role_workspace_id"], "anchor")
        shown = self.show("anchor")
        self.assertEqual(shown["members"], [self.target("other"), self.target("worker2")])
        self.assertEqual(shown["members_missing"], [{**self.target("worker2"), "pane_id": "p-worker2"}])
        stamp = shown["settings"]["members"]
        self.assertEqual((stamp["changed_by"], stamp["version"]),
                         ("restore", before["settings"]["members"]["version"] + 1))
        self.assertEqual(compact_repo_payload(self.registry.repo_show(self.repo_id, "alpha", "w1"))["members_missing"],
                         shown["members_missing"])

    def test_restore_requires_unique_same_pane_repo_workspace_and_current_anchor(self):
        old = ("main", "w1", "main-checkout")
        anchor = ("other", "anchor", "main-checkout")
        workspaces = [self.workspace("anchor"), self.workspace("w1", True), self.workspace("w2", True)]
        self.register(self.snapshot(old, anchor, workspaces=workspaces))
        before = self.mutate("main", self.target("main"))["settings"]["main"]
        for case, placements, pane, current_workspaces in (
            ("no candidate", [], "p-main", workspaces),
            ("different pane", [("worker", "w1", "worktree")], "p-worker", workspaces),
            ("different repo", [("worker", "w1", "other-repo")], "p-main", workspaces),
            ("different workspace", [("worker", "w2", "worktree")], "p-main", workspaces),
            ("different anchor", [("worker", "w1", "worktree")], "p-main",
             [self.workspace("anchor"), self.workspace("w1", True, repo_key="/other/.git")]),
            ("multiple candidates", [("worker", "w1", "worktree"), ("second", "w1", "worktree")],
             "p-main", workspaces),
        ):
            with self.subTest(case=case):
                observed = self.snapshot(anchor, *placements, workspaces=current_workspaces)
                for terminal, *_ in placements:
                    self.on_pane(observed, terminal, pane)
                self.register(observed)
                shown = self.registry.repo_show(self.repo_id, "alpha", "anchor")
                self.assertEqual(shown["settings"]["main"], before)
                self.assertEqual(shown["main_source"], "auto")
                self.assertEqual(shown["main"], self.target("other"))
                diagnostic = {**self.target("main"), "pane_id": "p-main"}
                self.assertEqual(shown["main_missing"], diagnostic)
                self.assertEqual(compact_repo_payload(shown)["main_missing"], diagnostic)

    def test_restore_does_not_reassign_a_present_terminal_without_an_agent(self):
        old = ("main", "anchor", "main-checkout")
        original = self.snapshot(old)
        self.register(original)
        before = self.mutate("main", self.target("main"), "anchor")["settings"]["main"]
        observed = self.on_pane(self.snapshot(("other", *old[1:])), "other", "p-main")
        observed["panes"].extend(original["panes"])
        self.register(observed)
        with self.store.read() as connection:
            self.assertEqual(connection.execute(
                "SELECT present FROM terminal_slots WHERE host='alpha' AND terminal_id='main'").fetchone()[0], 1)
        shown = self.show("anchor")
        self.assertEqual(shown["settings"]["main"], before)
        self.assertEqual(shown["main_source"], "auto")
        self.assertEqual(shown["main_missing"], {**self.target("main"), "pane_id": "p-main"})

    def test_caller_registration_defers_restore_to_a_full_sweep(self):
        old = ("main", "anchor", "main-checkout")
        self.register(self.snapshot(old))
        self.mutate("main", self.target("main"), "anchor")
        observed = self.on_pane(self.snapshot(("other", *old[1:])), "other", "p-main")
        with mock.patch("ham.ledger.status.live_snapshot", return_value=observed), \
                mock.patch.object(self.registry, "_resolve_terminal", return_value="other"):
            self.registry.refresh_context({"HERDR_TERMINAL_ID": "other"})
        self.assertEqual(self.show("anchor")["settings"]["main"]["value"], self.target("main"))
        self.assertEqual(self.show("anchor")["main_missing"], {**self.target("main"), "pane_id": "p-main"})
        self.register(observed)
        self.assertEqual(self.show("anchor")["main"], self.target("other"))
        self.assertEqual(self.show("anchor")["main_source"], "pinned")

    def test_auto_tie_and_sole_anchor_rules_apply_over_whole_group(self):
        observed = self.grouped()
        extra = self.snapshot(("second", "anchor", "main-checkout"))
        observed["agents"].extend(extra["agents"])
        observed["panes"].extend(extra["panes"])
        agents = self.register(observed)
        self.assertIsNone(self.show()["main"])
        self.assertEqual({row["role"] for row in agents.values()}, {"worker"})
        agents = self.register(self.snapshot(("main", "anchor", "worktree"), workspaces=[self.workspace("anchor")]))
        self.assertEqual(agents["main"]["role"], "main")

    def incumbents(self):
        with self.store.read() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM auto_main_incumbents ORDER BY repo_id,host,anchor_workspace_id")]

    def test_incumbent_survives_sibling_then_transfers_and_reopen_does_not_steal(self):
        first = ("main", "anchor", "main-checkout")
        sibling = ("second", "anchor", "main-checkout")
        workspaces = [self.workspace("anchor"), self.workspace("w1", True)]
        agents = self.register(self.snapshot(first, workspaces=workspaces))
        self.assertEqual(agents["main"]["role"], "main")
        elected = self.incumbents()
        self.assertEqual([(row["host"], row["anchor_workspace_id"], row["terminal_id"]) for row in elected],
                         [("alpha", "anchor", "main")])
        joined = self.snapshot(first, sibling, ("worker", "w1", "main-checkout"), workspaces=workspaces)
        agents = self.register(joined)
        self.assertEqual({key: row["role"] for key, row in agents.items()},
                         {"main": "main", "second": "worker", "worker": "worker"})
        self.assertEqual(self.incumbents(), elected)
        self.assertIsNone(self.show()["computed_main"])
        self.assertEqual(self.show()["main_source"], "auto")
        self.assertEqual(RemoteLedger(self.store).resolve_recipient("main", agents["worker"])["terminal_id"], "main")
        agents = self.register(self.snapshot(sibling, ("worker", "w1", "main-checkout"), workspaces=workspaces))
        self.assertEqual(agents["second"]["role"], "main")
        self.assertEqual(self.incumbents()[0]["terminal_id"], "second")
        agents = self.register(joined)
        self.assertEqual(agents["second"]["role"], "main")
        self.assertEqual(agents["main"]["role"], "worker")
        self.assertEqual(self.show()["main"], self.target("second"))
        self.assertNotIn("main", self.show()["settings"])

    def test_terminal_restart_keeps_incumbent_but_anchor_departure_clears_it(self):
        observed = self.grouped()
        self.register(observed)
        elected = self.incumbents()
        restarted = copy.deepcopy(observed)
        restarted["agents"][0]["agent_session"]["value"] = "new-session"
        agents = self.register(restarted)
        self.assertEqual(agents["main"]["generation"], 2)
        self.assertEqual(agents["main"]["role"], "main")
        self.assertEqual(self.incumbents(), elected)
        # Staying active in a linked workspace is insufficient for incumbency.
        for rows in (restarted["agents"], restarted["panes"]):
            rows[0]["workspace_id"] = "w1"
        agents = self.register(restarted)
        self.assertIsNone(self.show()["main"])
        self.assertEqual(self.incumbents(), [])
        self.assertEqual({row["role"] for row in agents.values()}, {"worker"})

    def test_pin_override_clear_and_modes_preserve_local_incumbent_not_user_rows(self):
        observed = self.grouped()
        self.register(observed)
        elected = self.incumbents()
        pinned = self.mutate("main", self.target("worker"))
        self.assertEqual(pinned["main_source"], "pinned")
        before = pinned["settings"]["main"]
        self.register(observed)
        self.assertEqual(self.show()["main"], self.target("worker"))
        self.assertEqual(self.show()["settings"]["main"], before)
        self.assertEqual(self.incumbents(), elected)
        cleared = self.mutate("main", None)
        self.assertEqual(cleared["main"], self.target("main"))
        self.assertEqual(cleared["main_source"], "auto")
        for mode in ("manual", "off"):
            self.mutate("mode", mode)
            self.register(observed)
            self.assertIsNone(self.show()["main"])
            self.assertIsNone(self.show()["main_source"])
            self.assertEqual(self.incumbents(), elected)
        self.mutate("mode", "auto")
        self.assertEqual(self.show()["main"], self.target("main"))
        self.register(self.snapshot(workspaces=observed["workspaces"]))
        self.assertEqual(self.incumbents(), [])

    def test_pin_blocks_new_incumbent_and_clearing_computes_without_read_write(self):
        observed = self.grouped()
        self.register(observed)
        self.mutate("main", self.target("worker"))
        with self.store.transaction() as connection:
            connection.execute("DELETE FROM auto_main_incumbents")
        self.register(observed)
        self.assertEqual(self.incumbents(), [])
        self.assertEqual(self.show()["main_source"], "pinned")
        self.mutate("main", None)
        with self.store.read() as connection:
            before = list(connection.iterdump())
        readonly = LedgerStore.open_readonly({"HERDR_AGENT_LEDGER_DIR": str(self.store.directory)})
        settings = RepoSettings(readonly)
        self.assertEqual(settings.show(self.repo_id, "alpha", "w1")["main"], self.target("main"))
        self.assertEqual(settings.show(self.repo_id, "alpha", "w1")["main_source"], "auto")
        agents = AgentRegistry(readonly).list()
        self.assertEqual({row["terminal_id"]: settings.role(row) for row in agents},
                         {"main": "main", "worker": "worker", "worker2": "worker"})
        RemoteLedger(readonly).status_export()
        status_board(readonly, host="local", resource_scanner=lambda: {
            "listeners": [], "serve": [], "error": None})
        with readonly.read() as connection:
            self.assertEqual(list(connection.iterdump()), before)
        self.assertEqual(self.incumbents(), [])
        self.register(observed)
        self.assertEqual(self.incumbents()[0]["terminal_id"], "main")

    def test_v10_and_v11_upgrade_are_additive_and_election_waits_for_reconcile(self):
        observed = self.grouped()
        for version in (10, 11):
            with self.subTest(version=version):
                self.register(observed)
                self.mutate("members", [self.target("worker")])
                with self.store.transaction() as connection:
                    settings_before = [tuple(row) for row in connection.execute(
                        "SELECT * FROM workspace_settings ORDER BY workspace_id,field")]
                    agents_before = [tuple(row) for row in connection.execute("SELECT * FROM agents ORDER BY agent_id")]
                    connection.execute("DROP TABLE auto_main_incumbents")
                    if version == 10:
                        connection.execute("DROP TABLE mail_dismissals")
                        connection.execute("ALTER TABLE messages DROP COLUMN sender_context")
                    connection.execute("UPDATE ledger_meta SET value=? WHERE key='schema_version'", (str(version),))
                self.assert_error("schema_upgrade_required", lambda: LedgerStore.open_readonly(
                    {"HERDR_AGENT_LEDGER_DIR": str(self.store.directory)}))
                upgraded = LedgerStore(self.store.directory, canonical_name="alpha")
                with upgraded.read() as connection:
                    self.assertEqual(connection.execute(
                        "SELECT value FROM ledger_meta WHERE key='schema_version'").fetchone()[0], "13")
                    self.assertEqual(connection.execute("SELECT count(*) FROM auto_main_incumbents").fetchone()[0], 0)
                    self.assertEqual([tuple(row) for row in connection.execute(
                        "SELECT * FROM workspace_settings ORDER BY workspace_id,field")], settings_before)
                    self.assertEqual([tuple(row) for row in connection.execute(
                        "SELECT * FROM agents ORDER BY agent_id")], agents_before)
                    self.assertIn("sender_context", {row["name"] for row in connection.execute("PRAGMA table_info(messages)")})
                    self.assertEqual(connection.execute("SELECT count(*) FROM mail_dismissals").fetchone()[0], 0)
                self.assertEqual(self.show()["main"], self.target("main"))
                self.assertEqual(self.incumbents(), [])
                self.register(observed)
                self.assertEqual(self.incumbents()[0]["terminal_id"], "main")

    def test_anchor_open_close_refreshes_all_surviving_linked_sidebar_and_borders(self):
        observed = self.grouped(main=False)
        closed = copy.deepcopy(observed)
        closed["workspaces"] = closed["workspaces"][1:]
        self.register(closed, display=True)
        self.assertTrue(all(self.herdr.labels["p-" + terminal].startswith(alias_identity(terminal).marker + " [메인]")
                            for terminal in ("worker", "worker2")))
        self.herdr.commands.clear()
        self.register(observed, display=True)
        for terminal in ("worker", "worker2"):
            pane = "p-" + terminal
            self.assertTrue(self.herdr.labels[pane].startswith(alias_identity(terminal).marker + " [워커]"))
            self.assertIn("[워커]", self.herdr.metadata[pane][SOURCE]["display_agent"])
        self.assertEqual({command[2] for command in self.herdr.commands}, {"p-worker", "p-worker2"})
        self.herdr.commands.clear()
        self.register(closed, display=True)
        self.assertEqual({command[2] for command in self.herdr.commands}, {"p-worker", "p-worker2"})
        self.assertTrue(all(self.herdr.labels["p-" + terminal].startswith(alias_identity(terminal).marker + " [메인]")
                            for terminal in ("worker", "worker2")))

    def test_group_arrival_departure_and_missing_metadata_refresh_survivors_only(self):
        observed = self.grouped()
        agents = self.register(observed, display=True)
        self.assertEqual({terminal: agent["role"] for terminal, agent in agents.items()},
                         {"main": "main", "worker": "worker", "worker2": "worker"})
        self.herdr.commands.clear()
        without_main = copy.deepcopy(observed)
        without_main["agents"] = without_main["agents"][1:]
        without_main["panes"] = without_main["panes"][1:]
        agents = self.register(without_main, display=True)
        self.assertEqual({terminal: agent["role"] for terminal, agent in agents.items()},
                         {"worker": "worker", "worker2": "worker"})
        # Losing the main leaves surviving workers' effective output unchanged.
        self.assertEqual(self.herdr.commands, [])
        for terminal in agents:
            self.assertTrue(self.herdr.labels["p-" + terminal].startswith(alias_identity(terminal).marker + " [워커]"))
            self.assertIn("[워커]", self.herdr.metadata["p-" + terminal][SOURCE]["display_agent"])
        self.herdr.commands.clear()
        agents = self.register(observed, display=True)
        self.assertEqual({terminal: agent["role"] for terminal, agent in agents.items()},
                         {"main": "main", "worker": "worker", "worker2": "worker"})
        # The returning main's metadata and border already match as well.
        self.assertEqual(self.herdr.commands, [])
        self.assertTrue(self.herdr.labels["p-main"].startswith(alias_identity("main").marker + " [메인]"))
        self.assertIn("[메인]", self.herdr.metadata["p-main"][SOURCE]["display_agent"])
        without_metadata = copy.deepcopy(observed)
        without_metadata.pop("workspaces")
        self.herdr.commands.clear()
        agents = self.register(without_metadata, display=True)
        self.assertEqual({agent["role"] for agent in agents.values()}, {"main"})
        writes = [command for command in self.herdr.commands
                  if command[:2] in (["pane", "report-metadata"], ["pane", "rename"])]
        self.assertEqual({command[2] for command in writes}, {"p-worker", "p-worker2"})
        for terminal in agents:
            self.assertTrue(self.herdr.labels["p-" + terminal].startswith(alias_identity(terminal).marker + " [메인]"))
            self.assertIn("[메인]", self.herdr.metadata["p-" + terminal][SOURCE]["display_agent"])
        self.assertEqual(self.show()["workspace_id"], "w1")
        self.assertEqual(self.show()["main"], self.target("worker"))

    def test_export_and_board_expose_scope_and_empty_anchor_metadata_readonly(self):
        self.register(self.grouped(main=False))
        with self.store.read() as connection:
            before = list(connection.iterdump())
        exported = RemoteLedger(self.store).status_export()
        self.assertEqual({row["role_workspace_id"] for row in exported["agents"]}, {"anchor"})
        self.assertEqual({row["role"] for row in exported["agents"]}, {"worker"})
        anchor = next(row for row in exported["workspaces"] if row["workspace_id"] == "anchor")
        self.assertEqual(anchor, {"host": "alpha", "workspace_id": "anchor", "label": "label-anchor"})
        board = status_board(self.store, host="local", resource_scanner=lambda: {
            "listeners": [], "serve": [], "error": None})
        self.assertEqual(
            [{key: row[key] for key in ("host", "workspace_id", "label")} for row in board["workspaces"]],
            exported["workspaces"])
        self.assertEqual({row["role_workspace_id"] for row in board["agents"]}, {"anchor"})
        with self.store.read() as connection:
            self.assertEqual(list(connection.iterdump()), before)

    def test_v8_migration_preserves_workspace_settings_and_needs_reconcile_for_groups(self):
        observed = self.grouped()
        ungrouped = copy.deepcopy(observed)
        ungrouped.pop("workspaces")
        self.register(ungrouped)
        self.mutate("main", self.target("main"), "anchor")
        self.mutate("main", self.target("worker"), "w1")
        self.mutate("members", [self.target("worker2")], "w2")
        with self.store.transaction() as connection:
            settings_before = [tuple(row) for row in connection.execute("SELECT * FROM workspace_settings ORDER BY workspace_id,field")]
            identities_before = [tuple(row) for row in connection.execute("SELECT agent_id,generation FROM agents ORDER BY agent_id")]
            connection.execute("DROP TABLE workspaces")
            connection.execute("UPDATE ledger_meta SET value='8' WHERE key='schema_version'")
        self.assert_error("schema_upgrade_required", lambda: LedgerStore.open_readonly(
            {"HERDR_AGENT_LEDGER_DIR": str(self.store.directory)}))
        upgraded = LedgerStore(self.store.directory, canonical_name="alpha")
        with upgraded.read() as connection:
            self.assertEqual(connection.execute("SELECT value FROM ledger_meta WHERE key='schema_version'").fetchone()[0], str(SCHEMA_VERSION))
            self.assertEqual(connection.execute("SELECT count(*) FROM workspaces").fetchone()[0], 0)
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM workspace_settings ORDER BY workspace_id,field")], settings_before)
            self.assertEqual([tuple(row) for row in connection.execute("SELECT agent_id,generation FROM agents ORDER BY agent_id")], identities_before)
        self.register(observed)
        self.assertEqual(self.show()["main"], self.target("main"))
        with self.store.read() as connection:
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM workspace_settings ORDER BY workspace_id,field")], settings_before)

    def test_peer_board_preserves_group_metadata_only_for_verified_previous_host(self):
        self.register(self.grouped(main=False))
        with self.store.transaction() as connection:
            connection.execute("INSERT INTO peers VALUES (?,?,?,?)", ("beta", "peer-uuid", "b", "/peer"))
        exported = RemoteLedger(self.store).status_export()
        peer_rows = [{**row, "host": "beta"} for row in exported["agents"]]
        peer_workspaces = [{**row, "host": "beta"} for row in exported["workspaces"]]
        with mock.patch.object(RemoteLedger, "query_status", return_value={
                "agents": peer_rows, "workspaces": peer_workspaces}):
            board = status_board(self.store, host="beta")
        self.assertEqual(board["workspaces"], peer_workspaces)
        self.assertEqual({row["role_workspace_id"] for row in board["agents"]}, {"anchor"})
        with mock.patch.object(RemoteLedger, "query_status", side_effect=LedgerError("host_unavailable", "offline")):
            stale = status_board(self.store, host="beta", previous=board)
            missing = status_board(self.store, host="beta")
        self.assertEqual(stale["workspaces"], peer_workspaces)
        self.assertTrue(all(row["stale"] for row in stale["agents"]))
        self.assertEqual(missing["workspaces"], [])
        with mock.patch.object(RemoteLedger, "query_status", return_value={
                "agents": peer_rows, "workspaces": exported["workspaces"]}):
            rejected = status_board(self.store, host="beta")
        self.assertEqual(rejected["hosts"][0]["error"]["code"], "peer_identity_conflict")
        self.assertEqual(rejected["workspaces"], [])

    def test_invalid_workspace_snapshot_does_not_replace_metadata(self):
        observed = self.grouped()
        self.register(observed)
        agents_before = self.registry.list()
        tables = ("workspaces", "workspace_settings", "auto_main_incumbents")
        with self.store.read() as connection:
            before = {table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table}")]
                      for table in tables}
        for invalid in (None, {}, [self.workspace("w1"), self.workspace("w1")], [{}]):
            with self.subTest(workspaces=invalid):
                broken = {**observed, "workspaces": invalid}
                self.assert_error("invalid_snapshot", lambda: self.register(broken))
        self.assertEqual(self.registry.list(), agents_before)
        with self.store.read() as connection:
            self.assertEqual(
                {table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table}")] for table in tables},
                before)

    # session main claim -------------------------------------------------------------------
    def agent(self, terminal):
        return next(row for row in self.registry.list() if row["terminal_id"] == terminal and row["active"])

    def claim(self, terminal, **options):
        return self.settings.claim_main(self.agent(terminal), **options)

    def claim_log(self, terminal):
        with self.store.read() as connection:
            return [json.loads(row[0]) for row in connection.execute(
                "SELECT value FROM status_log WHERE agent_id=? AND field='main_claim' ORDER BY seq",
                (self.agent(terminal)["agent_id"],))]

    def finish_turn(self, terminal, at=None):
        with self.store.transaction() as connection:
            connection.execute("INSERT INTO status_log(agent_id,field,value,at) VALUES (?,'turn_state','done',?)",
                               (self.agent(terminal)["agent_id"], time.time() + 1 if at is None else at))

    def two_main_checkout_agents(self):
        agents = self.register(self.snapshot(("main", "anchor", "main-checkout"),
                                             ("second", "anchor", "main-checkout")))
        self.assertIsNone(self.show("anchor")["main"])
        self.assertEqual({row["role"] for row in agents.values()}, {"worker"})

    def test_session_claim_fills_only_an_empty_role_group(self):
        self.two_main_checkout_agents()
        self.assert_error("user_quote_required", lambda: self.claim("second"))
        self.assert_error("user_quote_required", lambda: self.claim("second", user_quote=" \x07 "))
        self.assert_error("invalid_request", lambda: self.claim("second", confirm="123456"))
        result = self.claim("second", user_quote="이 세션을 메인으로 지정해")
        self.assertEqual((result["outcome"], result["main_address"], result["previous_main"]),
                         ("claimed", "alpha/" + self.agent("second")["alias"], None))
        shown = self.show("anchor")
        self.assertEqual((shown["main"], shown["main_source"], shown["main_pinned_by"]),
                         (self.target("second"), "pinned", "session"))
        self.assertEqual(compact_repo_payload(self.registry.repo_show(self.repo_id, "alpha", "anchor"))["main_pinned_by"],
                         "session")
        self.assertEqual({row["terminal_id"]: row["role"] for row in self.registry.list()},
                         {"main": "worker", "second": "main"})
        self.assertEqual(self.claim_log("second"), [{"state": "claimed", "repo_id": self.repo_id, "anchor": "anchor",
                                                     "previous": None, "quote": "이 세션을 메인으로 지정해"}])
        self.assertEqual(self.claim("second")["outcome"], "already_main")
        self.assert_error("main_exists", lambda: self.claim("main", user_quote="make me main"))
        self.assertEqual(self.show("anchor")["main"], self.target("second"))

    def test_session_claim_needs_participation_and_respects_auto_main(self):
        self.register(self.snapshot(("main", "anchor", "main-checkout")))
        self.assertEqual(self.claim("main", user_quote="x")["outcome"], "already_main")
        self.register(self.snapshot(("main", "anchor", "main-checkout"), ("second", "anchor", "main-checkout")))
        self.assert_error("main_exists", lambda: self.claim("second", user_quote="x"))
        self.mutate("mode", "off")
        self.assert_error("mode_off", lambda: self.claim("second", user_quote="x"))

    def test_replacement_needs_a_code_from_a_later_turn_and_an_unchanged_main(self):
        self.two_main_checkout_agents()
        self.claim("second", user_quote="second is main")
        second = "alpha/" + self.agent("second")["alias"]
        self.assert_error("main_changed", lambda: self.claim("main", user_quote="x", replace="alpha/main"))
        self.assert_error("target_out_of_scope", lambda: self.claim("main", user_quote="x", replace="beta/second"))
        self.assert_error("user_quote_required", lambda: self.claim("main", replace=second))
        self.assert_error("confirm_missing", lambda: self.claim("main", replace=second, confirm="000000"))
        request = self.claim("main", user_quote="main으로 바꿔", replace=second)
        self.assertEqual((request["outcome"], request["current_main"]), ("confirm_required", second))
        self.assertRegex(request["code"], r"^\d{6}$")
        self.assertIn("end this turn", request["next"])
        self.assertEqual(self.show("anchor")["main"], self.target("second"))
        # Same turn: no idle/done seen after the request.
        self.assert_error("confirm_same_turn", lambda: self.claim("main", replace=second, confirm=request["code"]))
        self.finish_turn("main")
        wrong = "000000" if request["code"] != "000000" else "111111"
        self.assert_error("confirm_mismatch", lambda: self.claim("main", replace=second, confirm=wrong))
        self.assert_error("confirm_missing", lambda: self.claim("main", replace=second, confirm=request["code"]))
        request = self.claim("main", user_quote="main으로 바꿔", replace="second")
        self.finish_turn("main")
        result = self.claim("main", replace=second, confirm=" " + request["code"] + " ")
        self.assertEqual((result["outcome"], result["previous_main"], result["previous"]),
                         ("replaced", second, self.target("second")))
        shown = self.show("anchor")
        self.assertEqual((shown["main"], shown["main_pinned_by"]), (self.target("main"), "session"))
        self.assertEqual({row["terminal_id"]: row["role"] for row in self.registry.list()},
                         {"main": "main", "second": "worker"})
        self.assertEqual(self.claim_log("main")[-1], {"state": "replaced", "repo_id": self.repo_id, "anchor": "anchor",
                                                      "previous": self.target("second"), "quote": "main으로 바꿔"})
        self.assert_error("confirm_missing", lambda: self.claim("second", replace="main", confirm=request["code"]))

    def test_replacement_is_refused_when_the_main_changed_or_the_code_expired(self):
        self.register(self.snapshot(("main", "anchor", "main-checkout"), ("second", "anchor", "main-checkout"),
                                    ("other", "anchor", "main-checkout")))
        self.claim("second", user_quote="second")
        request = self.claim("main", user_quote="switch", replace="alpha/second")
        self.finish_turn("main")
        self.mutate("main", self.target("other"), "anchor")
        self.assert_error("main_changed", lambda: self.claim("main", replace="alpha/second", confirm=request["code"]))
        request = self.claim("main", user_quote="switch", replace="alpha/other")
        self.finish_turn("main")
        later = time.time() + 601
        with mock.patch("ham.ledger.settings.time.time", return_value=later):
            self.assert_error("confirm_expired", lambda: self.claim("main", replace="alpha/other", confirm=request["code"]))
        self.assertEqual(self.show("anchor")["main"], self.target("other"))

    def test_cli_replacement_notifies_the_previous_main(self):
        from argparse import Namespace
        from ham.ledger import cli as ledger_cli
        self.two_main_checkout_agents()
        mailbox = Mailbox(self.store, {"HERDR_AGENT_LEDGER_AUTOSTART": "0"})
        call = lambda terminal, **options: ledger_cli._claim_main(
            self.store, self.registry, mailbox, self.agent(terminal),
            Namespace(**{"user_quote": None, "replace": None, "confirm": None, **options}), {})
        first = call("second", user_quote="second")
        self.assertEqual((first["outcome"], first["main"]), ("claimed", self.target("second")))
        self.assertNotIn("previous_main_notified", first)
        request = call("main", user_quote="switch", replace="alpha/second")
        self.assertNotIn("agents", request)
        self.finish_turn("main")
        result = call("main", replace="alpha/second", confirm=request["code"])
        self.assertEqual((result["outcome"], result["previous_main_notified"], result["main"]),
                         ("replaced", True, self.target("main")))
        self.assertNotIn("previous", result)
        inbox = mailbox.read(self.agent("second"))
        notice = [row for row in inbox["messages"] if "HAM main changed" in row["body"]]
        self.assertEqual(len(notice), 1)
        self.assertEqual(notice[0]["kind"], "fyi")
        self.assertIn(result["main_address"], notice[0]["body"])

    def test_claim_parser(self):
        import argparse
        from ham.ledger import cli as ledger_cli
        parser = argparse.ArgumentParser()
        ledger_cli.add_parsers(parser.add_subparsers(dest="command"))
        parsed = parser.parse_args(["repo", "main", "claim", "--replace", "alpha/x", "--confirm", "123456"])
        self.assertEqual((parsed.repo_command, parsed.main_command, parsed.replace, parsed.confirm, parsed.user_quote),
                         ("main", "claim", "alpha/x", "123456", None))
        self.assertEqual(parser.parse_args(["repo", "show"]).repo_command, "show")

    # auto incumbent across Herdr restore ---------------------------------------------------
    def test_restored_auto_incumbent_follows_the_same_pane_and_client(self):
        first = ("main", "anchor", "main-checkout")
        sibling = ("second", "anchor", "main-checkout")
        self.register(self.snapshot(first))
        self.register(self.snapshot(first, sibling))
        self.assertEqual(self.show("anchor")["main"], self.target("main"))
        restored = self.on_pane(self.snapshot(("other", *first[1:]), sibling), "other", "p-main")
        self.herdr.terminals["p-main"] = "other"
        agents = self.register(restored)
        self.assertEqual({key: row["role"] for key, row in agents.items()}, {"other": "main", "second": "worker"})
        self.assertEqual([row["terminal_id"] for row in self.incumbents()], ["other"])
        shown = self.show("anchor")
        self.assertEqual((shown["main"], shown["main_source"]), (self.target("other"), "auto"))

    def test_restored_auto_incumbent_is_dropped_when_continuity_is_unclear(self):
        first = ("main", "anchor", "main-checkout")
        sibling = ("second", "anchor", "main-checkout")
        for case in ("client changed", "different pane", "caller-only refresh"):
            with self.subTest(case=case):
                self.setUp()
                self.register(self.snapshot(first))
                self.register(self.snapshot(first, sibling))
                restored = self.snapshot(("other", *first[1:]), sibling)
                if case != "different pane":
                    self.on_pane(restored, "other", "p-main")
                    self.herdr.terminals["p-main"] = "other"
                if case == "client changed":
                    restored["agents"][0]["agent"] = "codex"
                if case == "caller-only refresh":
                    with mock.patch("ham.ledger.status.live_snapshot", return_value=restored), \
                            mock.patch.object(self.registry, "_resolve_terminal", return_value="other"):
                        self.registry.refresh_context({"HERDR_TERMINAL_ID": "other"})
                    self.assertEqual([row["terminal_id"] for row in self.incumbents()], ["main"])
                    self.register(restored)
                    self.assertEqual(self.show("anchor")["main"], self.target("other"))
                    continue
                agents = self.register(restored)
                self.assertEqual({row["role"] for row in agents.values()}, {"worker"})
                self.assertEqual(self.incumbents(), [])
                self.assertIsNone(self.show("anchor")["main"])

    def test_peer_session_stamp_is_only_valid_for_a_main_and_stays_workspace_local(self):
        self.two_main_checkout_agents()
        stamp = {"repo_id": self.repo_id, "field": "main", "value": self.target("second"), "version": 3,
                 "origin_host": "beta", "changed_by": "session", "changed_at": 1.0}
        self.assertEqual(self.settings.accept(stamp, "beta")["ignored"], "workspace_local")
        self.assertIsNone(self.show("anchor")["main"])
        for field, value in (("mode", "auto"), ("main", None), ("members", [])):
            with self.subTest(field=field):
                self.assert_error("invalid_setting", lambda: self.settings.accept(
                    {**stamp, "field": field, "value": value}, "beta"))

    def test_cli_replacement_reports_an_unreachable_previous_main(self):
        from argparse import Namespace
        from ham.ledger import cli as ledger_cli
        self.two_main_checkout_agents()
        self.claim("second", user_quote="second")
        request = self.claim("main", user_quote="switch", replace="alpha/second")
        self.finish_turn("main")
        mailbox = mock.Mock()
        mailbox.send.side_effect = LedgerError("recipient_absent", "gone")
        result = ledger_cli._claim_main(self.store, self.registry, mailbox, self.agent("main"),
                                        Namespace(user_quote=None, replace="alpha/second", confirm=request["code"]), {})
        self.assertEqual((result["outcome"], result["previous_main_notified"]), ("replaced", False))
        self.assertIn({"code": "recipient_absent", "message": "gone"}, result["warnings"])
        self.assertEqual(self.show("anchor")["main"], self.target("main"))
