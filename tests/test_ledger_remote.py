"""Real two/three-store CLI wire tests with transport fault injection, not DB replication."""
import tests.ham_test_support as ham_test_support  # Protect the live ledger before product imports.

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest import mock
import uuid

from ham.agents.labels import alias_identity
from ham.ledger import display_repair
from ham.ledger.display import LedgerDisplay, build_display
from ham.ledger.mail import Mailbox, payload_hash, validate_payload
from ham.ledger.remote import RemoteLedger, SSHTransport
from ham.ledger.runtime import NativeReceiver
from ham.ledger.settings import DEFAULT_THRESHOLDS, RepoSettings
from ham.ledger.status import AgentRegistry, repository_identity
from ham.ledger.store import LedgerError, LedgerStore, public_receipt, queue_outbox, receipt
from ham.ledger.worker import maintenance_pending, worker_lock

ROOT = Path(__file__).resolve().parents[1]
CLI = (sys.executable, '-m', 'ham', 'cli')


class CLITransport:
    """Real public CLI stdin/JSON on another private store; inject only link faults."""
    def __init__(self, owner, stores, environment):
        self.owner, self.stores, self.environment = owner, stores, environment
        self.failures = {}
        self.events = []

    def call(self, peer, command, payload):
        target = peer['canonical_name']
        self.events.append((target, command, payload.get('message_id') or payload.get('message', {}).get('message_id')))
        faults = self.failures.get(target, [])
        fault = faults.pop(0) if faults else None
        if fault == 'transient':
            raise LedgerError('transport_unavailable', 'Injected link unavailable before send')
        if fault == 'permanent':
            raise LedgerError('invalid_message', 'Injected endpoint validation refusal')
        if command == 'status-export':
            # Fixtures reconcile their own snapshots; the CLI must not query a
            # real Herdr registry while resolving an explicit remote address.
            payload = {**payload, 'refresh': False}
        envelope = RemoteLedger(self.owner).envelope(payload)
        arguments = [*CLI, 'ledger', command]
        if command == 'status-export':
            arguments.append('--wire')
        result = subprocess.run(arguments, cwd=ROOT,
                                input=json.dumps(envelope), capture_output=True, text=True, check=False,
                                env={**self.environment, 'HERDR_AGENT_LEDGER_DIR': str(self.stores[target].directory)})
        response = json.loads(result.stdout)
        if 'error' in response:
            raise LedgerError(response['error']['code'], response['error']['message'])
        if result.returncode:
            raise AssertionError(result.stderr)
        if fault == 'lost_ack':
            raise LedgerError('transport_unavailable', 'Injected lost ACK AFTER durable remote accept')
        return response


class RemoteLedgerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root/'repo'
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'remote', 'add', 'origin', 'https://example.test/team/repo.git'], check=True)
        ssh_config, allowlist = self.root/'ssh-config', self.root/'ssh-hosts'
        ssh_config.write_text('Host a b c\n  HostName invalid.example.test\n')
        allowlist.write_text('a\nb\nc\n')
        self.environment = {**os.environ, 'HERDR_AGENT_LEDGER_AUTOSTART': '0', 'PYTHONDONTWRITEBYTECODE': '1',
                            'HERDR_SOCKET_PATH': str(self.root/'herdr-isolated.sock'),
                            'HERDR_AGENT_MESSENGER_SSH_CONFIG': str(ssh_config),
                            'HERDR_AGENT_MESSENGER_SSH_HOSTS_FILE': str(allowlist)}
        self.environment.pop('HERDR_AGENT_CANONICAL_HOST', None)
        self.stores = {host: LedgerStore(self.root/host, canonical_name=host) for host in ('alpha', 'beta', 'gamma')}
        self.agents = {}
        self.snapshots = {}
        for index, (host, store) in enumerate(self.stores.items()):
            # Existing scenarios model a repo known before auto-default rollout.
            repo_id = repository_identity(str(self.repo), host)["repo_id"]
            with store.transaction() as connection:
                connection.execute("INSERT INTO repos VALUES (?,NULL,?)", (repo_id, 1.0))
            pane = {'terminal_id': 'term-'+host, 'pane_id': f'w{index+1}:p1', 'workspace_id': f'w{index+1}'}
            raw = {**pane, 'agent': 'codex', 'name': host+'-owl', 'agent_status': 'idle',
                   'agent_session': {'value': 'session-'+host}, 'cwd': str(self.repo)}
            self.snapshots[host] = {'panes': [pane], 'agents': [raw]}
            registry = AgentRegistry(store)
            registry.reconcile(self.snapshots[host], refresh_display=False)
            self.agents[host] = registry.list()[0]
        self.repo_id = self.agents['alpha']['repo_id']
        self.links = {host: CLITransport(store, self.stores, self.environment) for host, store in self.stores.items()}
        self.services = {host: RemoteLedger(store, self.environment, self.links[host]) for host, store in self.stores.items()}
        aliases = {'alpha': 'a', 'beta': 'b', 'gamma': 'c'}
        for host, service in self.services.items():
            for target, store in self.stores.items():
                if target != host:
                    service.add_peer(canonical_name=target, uuid=store.host_uuid, ssh_alias=aliases[target],
                                     remote_ham_root=str(ROOT), remote_ledger_dir=str(store.directory))

    def settings_for(self, host):
        return RepoSettings(self.stores[host], environment=self.environment,
                            display_runner=self.display_runner)

    def incoming_setting(self, *, field='mode', value='auto', version=1):
        return {'repo_id': self.repo_id, 'field': field, 'value': value, 'version': version,
                'origin_host': 'alpha', 'changed_by': 'user', 'changed_at': time.time()}

    @staticmethod
    def display_runner(command):
        return subprocess.CompletedProcess(list(command), 1, "", "isolated fixture")

    def show_settings(self, host, repo_id=None):
        return self.settings_for(host).show(
            repo_id or self.repo_id, host, self.agents[host]['workspace_id'])

    def add_agent(self, host, terminal_id, workspace_id, *, repo=None):
        pane = {'terminal_id': terminal_id, 'pane_id': workspace_id+':'+terminal_id,
                'workspace_id': workspace_id}
        raw = {**pane, 'agent': 'codex', 'name': terminal_id, 'agent_status': 'idle',
               'agent_session': {'value': 'session-'+terminal_id}, 'cwd': str(repo or self.repo)}
        snapshot = {'panes': [*self.snapshots[host]['panes'], pane],
                    'agents': [*self.snapshots[host]['agents'], raw]}
        self.snapshots[host] = snapshot
        registry = AgentRegistry(self.stores[host])
        registry.reconcile(snapshot, refresh_display=False)
        return next(agent for agent in registry.list() if agent['terminal_id'] == terminal_id)

    def legacy_message(self, recipient_host='alpha'):
        message_id = str(uuid.uuid4())
        sender = self.agents['alpha']
        return {'message_id': message_id, 'thread_id': message_id, 'repo_id': self.repo_id,
                'reply_to': None, 'origin_host': 'alpha', 'sender': sender['agent_id'],
                'sender_label': sender['alias'], 'kind': 'fyi', 'hop': 0, 'body': 'Legacy main',
                'subject': '', 'created_at': time.time(), 'recipient_host': recipient_host,
                'recipient_terminal_id': None, 'recipient_address': 'main'}

    def send(self, source='alpha', target='beta', **options):
        return Mailbox(self.stores[source]).send(self.agents[source], self.agents[target], body='Immutable remote body 한글', **options)

    def new_repository(self, name, repo_id):
        repo = self.root/name
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'ham.repo-id', repo_id], check=True)
        return repo

    def test_cross_repo_fake_peer_routes_snapshots_and_reverse_reply(self):
        repo = self.new_repository('api', 'git:example.test/team/api')
        recipient = self.add_agent('beta', 'api-main', 'api-workspace', repo=repo)
        calls = []
        services = self.services

        class StoredPeerTransport:
            def __init__(_, owner):
                _.owner = owner

            def call(_, peer, command, payload):
                calls.append((_.owner, command, payload))
                return services[peer['canonical_name']].receive(
                    command, services[_.owner].envelope(payload))

        for host, service in services.items():
            service.transport = StoredPeerTransport(host)
        sender = self.agents['alpha']
        target = services['alpha'].resolve_recipient('b/'+recipient['alias'], sender)
        self.assertEqual(target['repo_id'], recipient['repo_id'])
        self.assertEqual(calls[-1][2], {'repo_id': None})
        sent = Mailbox(self.stores['alpha']).send(sender, target, body='API integration', kind='action')
        route = json.loads(next(item['payload'] for item in services['alpha'].outbox()
                                if item['message_id'] == sent['message_id']))
        self.assertEqual(route['message']['repo_id'], sender['repo_id'])
        self.assertEqual(route['message']['sender_repo_id'], sender['repo_id'])
        self.assertEqual(route['message']['recipient_repo_id'], recipient['repo_id'])
        self.assertEqual(route['resolved']['recipient_repo_id'], recipient['repo_id'])
        self.assertEqual(payload_hash(route['message']), sent['payload_hash'])
        self.drain()
        inbox = Mailbox(self.stores['beta']).read(recipient)
        self.assertEqual([item['message_id'] for item in inbox['messages']], [sent['message_id']])
        exported = services['beta'].status_export()
        counts = {agent['agent_id']: agent['unread'] for agent in exported['agents']}
        self.assertEqual(counts[recipient['agent_id']], 1)
        self.assertEqual(counts[self.agents['beta']['agent_id']], 0)
        with self.stores['beta'].read() as connection:
            row = connection.execute(
                'SELECT m.repo_id,m.sender_repo_id,d.recipient_repo_id,d.hold_reason '
                'FROM messages m JOIN deliveries d USING(message_id) WHERE message_id=?',
                (sent['message_id'],)).fetchone()
        self.assertEqual(tuple(row), (sender['repo_id'], sender['repo_id'], recipient['repo_id'], None))
        reply = Mailbox(self.stores['beta']).send(
            recipient, sender, body='API ready', reply_to=sent['message_id'])
        self.drain()
        with self.stores['alpha'].read() as connection:
            row = connection.execute(
                'SELECT m.repo_id,m.sender_repo_id,d.recipient_repo_id FROM messages m '
                'JOIN deliveries d USING(message_id) WHERE message_id=?', (reply['message_id'],)).fetchone()
        self.assertEqual(tuple(row), (sender['repo_id'], recipient['repo_id'], sender['repo_id']))
        self.assertEqual(reply['thread_id'], sent['thread_id'])
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'handled')
        self.assertEqual(self.current('alpha', reply['message_id'])['state'], 'queued')

    def test_alias_ambiguity_lists_addresses_and_repositories_locally_and_remotely(self):
        original = self.agents['beta']
        candidates = [{**original, 'repo_id': repo} for repo in ('git:org/one', 'git:org/two')]
        service = self.services['alpha']
        for address in ('beta/'+original['alias'], 'local/'+original['alias']):
            with self.subTest(address=address):
                with mock.patch.object(service, 'query_status', return_value={'agents': candidates}) as query, \
                        mock.patch.object(AgentRegistry, 'list', return_value=candidates):
                    with self.assertRaises(LedgerError) as failure:
                        service.resolve_recipient(address, self.agents['alpha'])
                self.assertEqual(failure.exception.code, 'agent_ambiguous')
                for candidate in candidates:
                    self.assertIn('beta/'+original['alias'], failure.exception.message)
                    self.assertIn(candidate['repo_id'], failure.exception.message)
                if address.startswith('beta/'):
                    query.assert_called_once_with('beta', None)

    def test_repository_main_exact_and_unique_suffix_use_exported_roles(self):
        repo = self.new_repository('api', 'git:example.test/team/api')
        local = self.add_agent('alpha', 'local-api', 'api-local', repo=repo)
        remote = self.add_agent('beta', 'remote-api', 'api-remote', repo=repo)
        for address, expected in (
                ('main@api', local), ('main@team/api', local), ('local/main@team/api', local),
                ('main@'+local['repo_id'], local), ('beta/main@api', remote),
                ('b/main@team/api', remote), ('beta/main@'+remote['repo_id'], remote)):
            with self.subTest(address=address):
                selected = self.services['alpha'].resolve_recipient(address, self.agents['alpha'])
                self.assertEqual(selected['agent_id'], expected['agent_id'])
                self.assertEqual(selected['recipient_address'], address)
        # Bare main still uses only the sender's workspace, not the enabled API repo.
        with self.assertRaises(LedgerError) as failure:
            self.services['alpha'].resolve_recipient('main', self.agents['alpha'])
        self.assertEqual(failure.exception.code, 'main_unresolved')
        self.assertIn(self.agents['alpha']['workspace_id'], failure.exception.message)
        selected = self.services['alpha'].resolve_recipient('beta/main@api', self.agents['alpha'])
        sent = Mailbox(self.stores['alpha']).send(self.agents['alpha'], selected, body='Selected API main')
        self.settings_for('beta').mutate(remote['repo_id'], 'mode', 'off')
        self.drain()
        self.assertEqual(self.current('beta', sent['message_id'])['recipient_terminal_id'], remote['terminal_id'])
        self.assertEqual(self.current('beta', sent['message_id'])['state'], 'queued')

    def test_repository_main_ambiguity_and_missing_main_fail_before_submission(self):
        first_repo = self.new_repository('one-api', 'git:example.test/one/api')
        second_repo = self.new_repository('two-api', 'git:example.test/two/api')
        first = self.add_agent('beta', 'one-main', 'one-workspace', repo=first_repo)
        second = self.add_agent('beta', 'two-main', 'two-workspace', repo=second_repo)
        service = self.services['alpha']
        with self.assertRaises(LedgerError) as failure:
            service.resolve_recipient('beta/main@api', self.agents['alpha'])
        self.assertEqual(failure.exception.code, 'repo_ambiguous')
        self.assertIn(first['repo_id'], failure.exception.message)
        self.assertIn(second['repo_id'], failure.exception.message)
        self.add_agent('beta', 'second-one-main', 'another-workspace', repo=first_repo)
        with self.assertRaises(LedgerError) as failure:
            service.resolve_recipient('beta/main@one/api', self.agents['alpha'])
        self.assertEqual(failure.exception.code, 'main_ambiguous')
        self.assertIn('one-workspace', failure.exception.message)
        self.assertIn('another-workspace', failure.exception.message)
        self.settings_for('beta').mutate(second['repo_id'], 'mode', 'off')
        for selector in ('two/api', 'missing/api', 'pi'):
            with self.subTest(selector=selector):
                with self.assertRaises(LedgerError) as failure:
                    service.resolve_recipient('beta/main@'+selector, self.agents['alpha'])
                self.assertEqual(failure.exception.code, 'main_unresolved')
        self.assertEqual(self.stores['alpha'].doctor()['counts']['messages'], 0)

    def test_repository_main_exact_identity_precedes_suffix_matches(self):
        service = self.services['alpha']
        original = self.agents['beta']
        candidates = [{**original, 'repo_id': repo, 'role': 'main'}
                      for repo in ('team/api', 'git:example.test/team/api')]
        with mock.patch.object(service, 'query_status', return_value={'agents': candidates}) as query:
            selected = service.resolve_recipient('beta/main@team/api', self.agents['alpha'])
        self.assertEqual(selected['repo_id'], 'team/api')
        query.assert_called_once_with('beta', None)
        for address in ('main@', 'beta/main@', 'main@team//api', 'beta/main@api/', 'beta/x/y'):
            with self.subTest(address=address):
                with self.assertRaises(LedgerError) as failure:
                    service.resolve_recipient(address, self.agents['alpha'])
                self.assertEqual(failure.exception.code, 'invalid_address')

    def test_legacy_concrete_wire_retains_hash_and_backfills_repository_snapshots(self):
        value = self.legacy_message('beta')
        value.update(recipient_terminal_id=self.agents['beta']['terminal_id'],
                     recipient_address='beta/'+self.agents['beta']['alias'])
        expected_hash = hashlib.sha256(json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
        self.assertEqual(validate_payload(value), value)
        self.assertEqual(payload_hash(validate_payload(value)), expected_hash)
        with self.stores['alpha'].transaction() as connection:
            submitted = self.services['alpha'].submit(connection, value)
        self.assertEqual(submitted['payload_hash'], expected_hash)
        route = json.loads(next(item['payload'] for item in self.services['alpha'].outbox()
                                if item['message_id'] == value['message_id']))
        self.assertNotIn('sender_repo_id', route['message'])
        self.assertNotIn('recipient_repo_id', route['resolved'])
        self.drain()
        with self.stores['beta'].read() as connection:
            row = connection.execute(
                'SELECT m.sender_repo_id,d.recipient_repo_id FROM messages m '
                'JOIN deliveries d USING(message_id) WHERE message_id=?', (value['message_id'],)).fetchone()
        self.assertEqual(tuple(row), (self.repo_id, self.repo_id))
        Mailbox(self.stores['beta']).handle(self.agents['beta'], [value['message_id']])
        self.drain()
        final = self.current('alpha', value['message_id'])
        self.assertEqual(final['state'], 'handled')
        self.assertEqual(final['payload_hash'], expected_hash)
        self.stores['beta'].retention(now=time.time()+91*86400)
        replay = self.services['beta'].receive('accept', self.services['alpha'].envelope(route))
        self.assertEqual(replay['payload_hash'], expected_hash)
        self.assertEqual(replay['state'], 'handled')

    def test_old_peer_refusal_retains_cross_repo_message_for_retry_after_upgrade(self):
        repo = self.new_repository('api', 'git:example.test/team/api')
        recipient = self.add_agent('beta', 'api-main', 'api-workspace', repo=repo)
        origin = self.services['alpha']
        current_transport = origin.transport
        legacy_fields = set(self.legacy_message())

        class OldPeerTransport:
            def call(_, peer, command, payload):
                if command == 'accept' and set(payload['message']) != legacy_fields:
                    raise LedgerError('invalid_message', 'Message fields do not match protocol 1.')
                return current_transport.call(peer, command, payload)

        origin.transport = OldPeerTransport()
        sent = Mailbox(self.stores['alpha']).send(
            self.agents['alpha'], recipient, body='Retain until peer upgrade')
        original_item = next(item for item in origin.outbox() if item['message_id'] == sent['message_id'])
        result = origin.pump()
        self.assertEqual(result, {'sent': 0, 'failed': 1, 'deferred': 0})
        failed = next(item for item in origin.outbox() if item['item_id'] == original_item['item_id'])
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(json.loads(failed['last_error'])['code'], 'invalid_message')
        self.assertEqual(failed['payload'], original_item['payload'])
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'pending')
        with self.stores['alpha'].read() as connection:
            retained = connection.execute(
                'SELECT body,payload_hash FROM messages WHERE message_id=?', (sent['message_id'],)).fetchone()
        self.assertEqual(tuple(retained), ('Retain until peer upgrade', sent['payload_hash']))
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 0)

        origin.transport = current_transport
        self.assertEqual(origin.retry(failed['item_id'])['state'], 'pending')
        self.drain()
        retried = next(item for item in origin.outbox() if item['item_id'] == failed['item_id'])
        self.assertEqual(retried['state'], 'sent')
        self.assertEqual(retried['attempts'], 2)
        self.assertEqual(retried['payload'], original_item['payload'])
        self.assertEqual(self.current('alpha', sent['message_id'])['payload_hash'], sent['payload_hash'])
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'queued')
        claim = Mailbox(self.stores['beta']).claim(
            terminal_id=recipient['terminal_id'], agent_id=recipient['agent_id'],
            generation=recipient['generation'])
        self.assertEqual([item['message_id'] for item in claim['messages']], [sent['message_id']])

    def test_wire_repository_snapshots_are_hash_bound_and_route_cannot_override_them(self):
        sent = self.send()
        route = json.loads(next(item['payload'] for item in self.services['alpha'].outbox()
                                if item['message_id'] == sent['message_id']))
        for field in ('sender_repo_id', 'recipient_repo_id'):
            altered = {**route['message'], field: 'git:another/repo'}
            self.assertNotEqual(payload_hash(altered), sent['payload_hash'])
        changed = {**route, 'resolved': {**route['resolved'], 'recipient_repo_id': 'git:another/repo'}}
        with self.assertRaises(LedgerError) as failure:
            self.services['beta'].receive('accept', self.services['alpha'].envelope(changed))
        self.assertEqual(failure.exception.code, 'invalid_recipient')
        missing = {**route, 'resolved': {key: value for key, value in route['resolved'].items()
                                       if key != 'recipient_repo_id'}}
        with self.assertRaises(LedgerError) as failure:
            self.services['beta'].receive('accept', self.services['alpha'].envelope(missing))
        self.assertEqual(failure.exception.code, 'invalid_recipient')
        accepted = self.services['beta'].receive('accept', self.services['alpha'].envelope(route))
        self.assertEqual(accepted['payload_hash'], sent['payload_hash'])
        changed = {**route, 'message': {**route['message'], 'sender_repo_id': 'git:another/repo'}}
        with self.assertRaises(LedgerError) as failure:
            self.services['beta'].receive('accept', self.services['alpha'].envelope(changed))
        self.assertEqual(failure.exception.code, 'message_conflict')

    def test_cross_repo_route_keeps_send_time_repo_when_remote_terminal_changes_project(self):
        repo = self.new_repository('api', 'git:example.test/team/api')
        recipient = self.add_agent('beta', 'api-main', 'api-workspace', repo=repo)
        sent = Mailbox(self.stores['alpha']).send(
            self.agents['alpha'], recipient, body='Only for the API project')
        snapshot = self.snapshots['beta']
        snapshot['agents'] = [
            {**agent, 'cwd': str(self.repo)} if agent['terminal_id'] == recipient['terminal_id'] else agent
            for agent in snapshot['agents']]
        registry = AgentRegistry(self.stores['beta'])
        registry.reconcile(snapshot, refresh_display=False)
        current = next(agent for agent in registry.list() if agent['terminal_id'] == recipient['terminal_id'])
        self.assertEqual(current['repo_id'], self.repo_id)
        self.drain()
        with self.stores['beta'].read() as connection:
            row = connection.execute(
                'SELECT recipient_repo_id,hold_reason FROM deliveries WHERE message_id=?',
                (sent['message_id'],)).fetchone()
        self.assertEqual(tuple(row), (recipient['repo_id'], 'recipient_changed'))
        self.assertEqual(Mailbox(self.stores['beta']).read(current)['messages'], [])
        exported = self.services['beta'].status_export()
        current_export = next(agent for agent in exported['agents'] if agent['agent_id'] == current['agent_id'])
        self.assertEqual(current_export['unread'], 0)

    def test_ssh_invoke_status_export_finds_herdr_without_login_path(self):
        home = self.root / "remote home"
        path = self.root / "remote-path"
        path.mkdir()
        (path / "python3").symlink_to(sys.executable)
        (path / "env").symlink_to("/usr/bin/env")
        (path / "sh").symlink_to("/bin/sh")
        binary = home / ".local/bin/herdr"
        binary.parent.mkdir(parents=True)
        snapshot = json.dumps({"result": {"snapshot": {"panes": [], "agents": []}}})
        binary.write_text("#!/bin/sh\nprintf '%s\\n' " + shlex.quote(snapshot) + "\n")
        binary.chmod(0o700)
        environment = {**self.environment, "HOME": str(home), "PATH": str(path)}
        environment.pop("HERDR_BIN_PATH", None)
        transport = SSHTransport(self.stores["alpha"], self.environment)
        peer = next(peer for peer in self.services["alpha"].peers()
                    if peer["canonical_name"] == "beta")
        run = subprocess.run

        def run_remote_shell_locally(command, **kwargs):
            # Keep the production SSH argv/remote-shell construction, replacing
            # only the SSH connection with an isolated non-login local shell.
            self.assertTrue(Path(command[0]).is_absolute())
            self.assertEqual(Path(command[0]).name, "ssh")
            self.assertEqual(command[-2], "b")
            kwargs["env"] = environment
            return run(["/bin/sh", "-c", command[-1]], **kwargs)

        with mock.patch("ham.ledger.remote.subprocess.run", side_effect=run_remote_shell_locally):
            result = transport._invoke(peer, "status-export",
                                       self.services["alpha"].envelope({}))

        self.assertEqual(result["protocol"], 1)
        self.assertEqual(result["host"]["canonical_name"], "beta")
        self.assertEqual(result["agents"], [])

    def test_exported_remote_receiver_absence_warns_but_unknown_does_not(self):
        beta = self.stores["beta"]
        with beta.transaction() as connection:
            connection.execute("UPDATE agents SET client='omp',extension_present=0 WHERE active=1")
        recipient = self.services["alpha"].query_status("beta", self.repo_id, refresh=False)["agents"][0]
        sent = Mailbox(self.stores["alpha"], self.environment).send(
            self.agents["alpha"], recipient, body="Remote receiver absent")
        self.assertEqual(sent["state"], "pending")
        self.assertEqual(sent["warnings"][0]["code"], "recipient_no_receiver")
        self.assertEqual(sent["warnings"][0]["client"], "omp")
        self.assertIn("beta", sent["warnings"][0]["message"])
        for client, present in (("omp", None), ("omp", 1), ("claude", None), ("codex", 0)):
            with self.subTest(client=client, present=present):
                exported = {**recipient, "client": client}
                if present is None:
                    exported.pop("extension_present", None)
                else:
                    exported["extension_present"] = present
                result = Mailbox(self.stores["alpha"], self.environment).send(
                    self.agents["alpha"], exported, body="No absence evidence")
                self.assertNotIn("warnings", result)

    def test_fyi_remote_ready_receiver_delay_requires_current_known_context(self):
        self.settings_for("beta").mutate(self.repo_id, "mode", "auto")
        with self.stores["beta"].transaction() as connection:
            connection.execute("UPDATE agents SET client='omp',extension_present=1 WHERE active=1")
        mailbox = Mailbox(self.stores["alpha"], self.environment)
        for state in ("idle", "done", "working", "blocked", "unknown"):
            with self.subTest(state=state):
                with self.stores["beta"].transaction() as connection:
                    connection.execute("UPDATE agent_status SET turn_state=?", (state,))
                recipient = self.services["alpha"].resolve_recipient("beta/beta-owl", self.agents["alpha"])
                sent = mailbox.send(self.agents["alpha"], recipient, body="Remote decision")
                self.assertEqual(sent["state"], "pending")
                # Remote ready state is a cached estimate of the minimum delay;
                # the recipient starts that delay on acceptance and wakes on a
                # later receiver safety probe, subject to existing wake gates.
                if state in {"idle", "done"}:
                    self.assertEqual(sent["fyi_wake_after_seconds"], 600)
                else:
                    self.assertNotIn("fyi_wake_after_seconds", sent)
        recipient = {**recipient, "turn_state": "idle"}
        cases = ({"stale": True}, {"turn_state": None}, {"active": 0},
                 {"extension_present": None}, {"client": "claude", "extension_present": 0}, {"role": None})
        for fields in cases:
            with self.subTest(fields=fields):
                sent = mailbox.send(self.agents["alpha"], {**recipient, **fields}, body="Unknown or ineligible")
                self.assertNotIn("fyi_wake_after_seconds", sent)
        # Claude (registered hook) and Codex (no runtime needed) are woken by the receiving host's worker.
        for fields in ({"client": "claude", "extension_present": 1}, {"client": "codex", "extension_present": 0},
                       {"client": "codex", "extension_present": None}):
            with self.subTest(wake_capable=fields):
                sent = mailbox.send(self.agents["alpha"], {**recipient, **fields}, body="Worker wake")
                self.assertEqual(sent["fyi_wake_after_seconds"], 600)
        for state in ("idle", "done"):
            with self.subTest(action_state=state):
                sent = mailbox.send(self.agents["alpha"], {**recipient, "turn_state": state},
                                    kind="action", body="Continue now")
                self.assertNotIn("fyi_wake_after_seconds", sent)
        unknown = dict(recipient)
        unknown.pop("turn_state")
        sent = mailbox.send(self.agents["alpha"], unknown, body="Status omitted by older peer")
        self.assertNotIn("fyi_wake_after_seconds", sent)

    def turn_end_flag(self, host, message_id):
        with self.stores[host].read() as connection:
            return connection.execute('SELECT fyi_turn_end FROM deliveries WHERE message_id=?',
                                      (message_id,)).fetchone()[0]

    def test_remote_fyi_delay_starts_at_recipient_enqueue_and_dedupe_preserves_deadline(self):
        self.settings_for('beta').mutate(self.repo_id, 'mode', 'auto')
        snapshot = self.snapshots['beta']
        snapshot['agents'][0].update(agent='omp', agent_session={
            'value': str(self.root / 'beta-session.jsonl')})
        registry = AgentRegistry(self.stores['beta'])
        registry.reconcile(snapshot, refresh_display=False)
        recipient = registry.list()[0]
        receiver = NativeReceiver(self.stores['beta'])
        recipient = receiver.register(recipient, session_ref=recipient['session_ref'])['agent']
        identity = {key: recipient[key] for key in ('terminal_id', 'agent_id', 'generation')}
        enqueued_at = time.time()
        created_at = enqueued_at - 3600
        with mock.patch('ham.ledger.mail.time.time', return_value=created_at):
            sent = Mailbox(self.stores['alpha'], self.environment).send(
                self.agents['alpha'], recipient, body='Old sender clock must not mature FYI')
        route = json.loads(next(item['payload'] for item in self.services['alpha'].outbox()
                                if item['message_id'] == sent['message_id']))
        self.assertEqual(route['message']['created_at'], created_at)
        envelope = self.services['alpha'].envelope(route)
        deadline = enqueued_at + 600
        with mock.patch('ham.ledger.mail.time.time', return_value=enqueued_at):
            accepted = self.services['beta'].receive('accept', envelope)
            self.assertEqual(accepted['state'], 'queued')
            self.assertEqual(self.turn_end_flag('beta', sent['message_id']), 0)
            self.assertEqual(self.current('beta', sent['message_id'])['updated_at'], enqueued_at)
            inspected = receiver.inspect(**identity)
            self.assertIs(inspected['has_action'], False)
            self.assertEqual(inspected['coalesce_until'], 0)
            self.assertEqual(receiver.claim(**identity, wake=True)['reason'], 'coalescing')
        for retry_at in (enqueued_at + 120, deadline - 1):
            with self.subTest(retry_at=retry_at), mock.patch('ham.ledger.mail.time.time', return_value=retry_at):
                replayed = self.services['beta'].receive('accept', envelope)
                self.assertEqual(replayed, accepted)
                self.assertEqual(self.current('beta', sent['message_id'])['updated_at'], enqueued_at)
                inspected = receiver.inspect(**identity)
                self.assertIs(inspected['has_action'], False)
                self.assertEqual(inspected['coalesce_until'], 0)
                self.assertEqual(receiver.claim(**identity, wake=True)['reason'], 'coalescing')
        with mock.patch('ham.ledger.mail.time.time', return_value=deadline):
            inspected = receiver.inspect(**identity)
            self.assertIs(inspected['has_action'], True)
            self.assertEqual(inspected['coalesce_until'], deadline)
            claim = receiver.claim(**identity, wake=True)
            self.assertIsNotNone(claim['claim_id'])
            self.assertEqual([message['message_id'] for message in claim['messages']], [sent['message_id']])

    def test_remote_turn_end_flag_uses_recipient_host_accept_state_not_origin_or_export(self):
        shadow = self.add_agent('alpha', self.agents['beta']['terminal_id'], 'shadow-workspace')
        cases = (('working', 'idle', 'working', 0, 0),
                 ('idle', 'working', 'idle', 0, 1),
                 ('working', 'working', 'working', 60, 0),
                 ('working', 'unknown', 'working', 0, 0))
        for origin_state, recipient_state, exported_state, age, expected in cases:
            with self.subTest(origin=origin_state, recipient=recipient_state, exported=exported_state, age=age):
                with self.stores['alpha'].transaction() as connection:
                    connection.execute('UPDATE agent_status SET turn_state=? WHERE agent_id IN (?,?)',
                                       (origin_state, self.agents['alpha']['agent_id'], shadow['agent_id']))
                    connection.execute('UPDATE agents SET last_seen=? WHERE agent_id=?',
                                       (time.time(), shadow['agent_id']))
                # The exported mapping can disagree with the authoritative
                # host by the time its queued transport is finally accepted.
                selected = {**self.agents['beta'], 'turn_state':exported_state}
                sent = Mailbox(self.stores['alpha'], self.environment).send(
                    self.agents['alpha'], selected, body='Recipient-host acceptance decides')
                self.assertEqual(sent['state'], 'pending')
                self.assertNotIn('fyi_turn_end', sent)
                self.assertEqual(self.turn_end_flag('alpha', sent['message_id']), 0)
                route = json.loads(next(item['payload'] for item in self.services['alpha'].outbox()
                                        if item['message_id'] == sent['message_id']))
                self.assertNotIn('fyi_turn_end', route['message'])
                self.assertNotIn('fyi_turn_end', route['resolved'])
                with self.stores['beta'].transaction() as connection:
                    connection.execute('UPDATE agent_status SET turn_state=? WHERE agent_id=?',
                                       (recipient_state, self.agents['beta']['agent_id']))
                    connection.execute('UPDATE agents SET last_seen=? WHERE agent_id=?',
                                       (time.time()-age, self.agents['beta']['agent_id']))
                self.drain()
                self.assertEqual(self.current('beta', sent['message_id'])['state'], 'queued')
                self.assertEqual(self.turn_end_flag('beta', sent['message_id']), expected)
                # Receipt propagation must not turn the origin's non-local
                # delivery into an authoritative wake trigger.
                self.assertEqual(self.turn_end_flag('alpha', sent['message_id']), 0)
                messages = Mailbox(self.stores['beta']).read(self.agents['beta'])['messages']
                accepted = next(item for item in messages if item['message_id'] == sent['message_id'])
                self.assertEqual(accepted['kind'], 'fyi')

    def test_remote_lost_ack_retries_preserve_first_accept_turn_end_flag_in_both_directions(self):
        for first_state, retry_state, expected in (('working', 'idle', 1), ('idle', 'working', 0)):
            with self.subTest(first=first_state, retry=retry_state):
                sent = self.send()
                with self.stores['beta'].transaction() as connection:
                    connection.execute('UPDATE agent_status SET turn_state=? WHERE agent_id=?',
                                       (first_state, self.agents['beta']['agent_id']))
                    connection.execute('UPDATE agents SET last_seen=? WHERE agent_id=?',
                                       (time.time(), self.agents['beta']['agent_id']))
                self.links['alpha'].failures['beta'] = ['lost_ack']
                self.assertEqual(self.services['alpha'].pump()['deferred'], 1)
                self.assertEqual(self.turn_end_flag('beta', sent['message_id']), expected)
                with self.stores['beta'].transaction() as connection:
                    connection.execute('UPDATE agent_status SET turn_state=? WHERE agent_id=?',
                                       (retry_state, self.agents['beta']['agent_id']))
                    connection.execute('UPDATE agents SET last_seen=? WHERE agent_id=?',
                                       (time.time(), self.agents['beta']['agent_id']))
                self.services['alpha'].pump(now=time.time()+1000)
                self.drain()
                self.assertEqual(self.turn_end_flag('beta', sent['message_id']), expected)
                self.assertEqual(self.turn_end_flag('alpha', sent['message_id']), 0)
                item = next(item for item in self.services['alpha'].outbox()
                            if item['message_id'] == sent['message_id'])
                self.assertEqual(item['attempts'], 2)
                with self.stores['beta'].read() as connection:
                    self.assertEqual(connection.execute('SELECT count(*) FROM deliveries WHERE message_id=?',
                                                        (sent['message_id'],)).fetchone()[0], 1)

    def current(self, host, message_id):
        with self.stores[host].read() as connection:
            return receipt(connection, message_id)

    def drain(self):
        for _ in range(20):
            pending = sum(sum(item['state'] == 'pending' for item in service.outbox()) for service in self.services.values())
            if not pending:
                return
            for service in self.services.values():
                service.pump(now=time.time()+1000)
        self.fail('Outbox failed to reach quiescence')

    def wire(self, target, command, envelope, expected=0):
        result = subprocess.run([*CLI, 'ledger', command], cwd=ROOT, input=json.dumps(envelope),
                                capture_output=True, text=True, check=False,
                                env={**self.environment, 'HERDR_AGENT_LEDGER_DIR': str(self.stores[target].directory)})
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def test_cli_accept_handle_receipt_roundtrip_without_agent_replication(self):
        sent = self.send()
        self.assertEqual(sent['state'], 'pending')
        self.drain()
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'queued')
        Mailbox(self.stores['beta']).handle(self.agents['beta'], [sent['message_id']])
        self.drain()
        final = self.current('alpha', sent['message_id'])
        self.assertEqual(final['state'], 'handled')
        self.assertIsNone(final['delivered_at'])
        self.assertEqual(final['recipient_host'], 'beta')
        self.assertEqual([agent['host'] for agent in AgentRegistry(self.stores['alpha']).list()], ['alpha'])

    def test_lost_ack_replays_same_message_id_and_returns_current_state(self):
        sent = self.send()
        self.links['alpha'].failures['beta'] = ['lost_ack']
        result = self.services['alpha'].pump()
        self.assertEqual(result['deferred'], 1)
        Mailbox(self.stores['beta']).handle(self.agents['beta'], [sent['message_id']])
        self.services['alpha'].pump(now=time.time()+1000)
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'handled')
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 1)
        self.assertEqual(self.services['alpha'].outbox()[0]['attempts'], 2)

    def test_malformed_json_kind_is_typed_refusal_without_partial_accept(self):
        self.send()
        payload = json.loads(self.services['alpha'].outbox()[0]['payload'])
        for kind in ([], {}, None, 7):
            payload['message']['kind'] = kind
            result = self.wire('beta','accept',self.services['alpha'].envelope(payload),expected=1)
            self.assertEqual(result['error']['code'],'invalid_kind')
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'],0)
        self.assertEqual(self.stores['beta'].doctor()['counts']['dedupe_receipts'],0)

    def test_changed_payload_rejected_after_accept_and_after_body_retention(self):
        sent = self.send()
        item = self.services['alpha'].outbox()[0]
        payload = json.loads(item['payload'])
        accepted = self.wire('beta', 'accept', self.services['alpha'].envelope(payload))
        self.assertEqual(accepted['state'], 'queued')
        changed = json.loads(item['payload'])
        changed['message']['body'] = 'altered'
        refusal = self.wire('beta', 'accept', self.services['alpha'].envelope(changed), expected=1)
        self.assertEqual(refusal['error']['code'], 'message_conflict')
        Mailbox(self.stores['beta']).handle(self.agents['beta'], [sent['message_id']])
        self.stores['beta'].retention(now=time.time()+91*86400)
        replay = self.wire('beta', 'accept', self.services['alpha'].envelope(payload))
        self.assertEqual(replay['state'], 'handled')
        refusal = self.wire('beta', 'accept', self.services['alpha'].envelope(changed), expected=1)
        self.assertEqual(refusal['error']['code'], 'message_conflict')
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 0)

    def test_receipt_cannot_change_already_resolved_terminal(self):
        sent = self.send()
        self.services['alpha'].pump()
        incoming = public_receipt(self.current('beta', sent['message_id']))
        changed = {**incoming, 'recipient_terminal_id':'other-terminal', 'updated_at':time.time()+10}
        result = self.wire('alpha','receipt',self.services['beta'].envelope(changed),expected=1)
        self.assertEqual(result['error']['code'],'invalid_receipt')
        self.assertEqual(self.current('alpha',sent['message_id'])['recipient_terminal_id'],'term-beta')

    def test_origin_dismissal_after_authoritative_undeliverable_receipt_is_local_only(self):
        sent = self.send()
        self.services['alpha'].pump()
        AgentRegistry(self.stores['beta']).reconcile({'panes': [], 'agents': []}, refresh_display=False)
        failed = public_receipt(self.current('beta', sent['message_id']))
        self.assertEqual(failed['state'], 'undeliverable')
        self.wire('alpha', 'receipt', self.services['beta'].envelope(failed))
        mailbox = Mailbox(self.stores['alpha'])
        with self.stores['alpha'].read() as connection:
            before = [tuple(row) for row in connection.execute('SELECT * FROM outbox')]
            original = receipt(connection, sent['message_id'])
        with mock.patch.object(self.links['alpha'], 'call', side_effect=AssertionError('Dismissal is local')):
            result = mailbox.dismiss(self.agents['alpha'], [sent['message_id']], reason='Recipient closed')
        with self.stores['alpha'].read() as connection:
            self.assertEqual([tuple(row) for row in connection.execute('SELECT * FROM outbox')], before)
            self.assertEqual(receipt(connection, sent['message_id']), original)
        self.wire('alpha', 'receipt', self.services['beta'].envelope(failed))
        self.assertEqual(mailbox.show_thread(sent['message_id'])['messages'][0]['dismissal'],
                         result['dismissals'][0])
        # The recipient host cannot use its own same-repo main as sender authority.
        AgentRegistry(self.stores['beta']).reconcile(self.snapshots['beta'], refresh_display=False)
        current = AgentRegistry(self.stores['beta']).list()[0]
        with self.assertRaises(LedgerError) as caught:
            Mailbox(self.stores['beta']).dismiss(current, [sent['message_id']], reason='Wrong origin')
        self.assertEqual(caught.exception.code, 'wrong_origin')
        self.assertIsNone(Mailbox(self.stores['beta']).show_thread(sent['message_id'])['messages'][0]['dismissal'])

    def test_receipts_reordered_and_final_conflicts_do_not_regress(self):
        sent = self.send()
        self.services['alpha'].pump()
        queued = public_receipt(self.current('beta', sent['message_id']))
        handled = Mailbox(self.stores['beta']).handle(self.agents['beta'], [sent['message_id']])['receipts'][0]
        self.wire('alpha', 'receipt', self.services['beta'].envelope(public_receipt(handled)))
        self.wire('alpha', 'receipt', self.services['beta'].envelope(queued))
        conflict = {**public_receipt(handled), 'state': 'withdrawn', 'updated_at': time.time()+10}
        self.wire('alpha', 'receipt', self.services['beta'].envelope(conflict))
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'handled')
        self.assertEqual(self.current('alpha', sent['message_id'])['handled_at'], handled['handled_at'])

    def test_delivered_receipt_cannot_turn_into_withdrawn(self):
        sent = self.send()
        self.services['alpha'].pump()
        claim = Mailbox(self.stores['beta']).claim(terminal_id=self.agents['beta']['terminal_id'],
                agent_id=self.agents['beta']['agent_id'], generation=self.agents['beta']['generation'])
        delivered = Mailbox(self.stores['beta']).started(**{key: claim[key] for key in ('claim_id','agent_id','generation')},
                                                       evidence='fixture:actual-context')['receipts'][0]
        self.wire('alpha', 'receipt', self.services['beta'].envelope(public_receipt(delivered)))
        conflict = {**public_receipt(delivered), 'state': 'undeliverable', 'updated_at': time.time()+10}
        self.wire('alpha', 'receipt', self.services['beta'].envelope(conflict))
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'delivered')

    def test_wrong_peer_uuid_or_receipt_route_refused(self):
        sent = self.send()
        item = self.services['alpha'].outbox()[0]
        bad = {**self.services['alpha'].envelope(json.loads(item['payload'])), 'transport_uuid': str(uuid.uuid4())}
        self.assertEqual(self.wire('beta', 'accept', bad, expected=1)['error']['code'], 'peer_identity_conflict')
        self.services['alpha'].pump()
        incoming = public_receipt(self.current('beta', sent['message_id']))
        self.assertEqual(self.wire('alpha', 'receipt', self.services['gamma'].envelope(incoming), expected=1)['error']['code'], 'wrong_receipt_host')

    def test_unattempted_remote_withdraw_cancels_without_contact(self):
        sent = self.send()
        withdrawn = Mailbox(self.stores['alpha']).withdraw(sent['message_id'], sender=self.agents['alpha'])
        self.assertTrue(withdrawn['withdrawn'])
        self.assertEqual(self.services['alpha'].outbox()[0]['state'], 'cancelled')
        self.services['alpha'].pump()
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 0)

    def test_attempted_remote_withdraw_waits_for_authoritative_recipient(self):
        sent = self.send()
        self.links['alpha'].failures['beta'] = ['lost_ack']
        self.services['alpha'].pump()
        result = Mailbox(self.stores['alpha']).withdraw(sent['message_id'], sender=self.agents['alpha'])
        self.assertTrue(result['withdraw_requested'])
        self.drain()
        self.assertEqual(self.current('alpha', sent['message_id'])['state'], 'withdrawn')
        self.assertEqual(self.current('beta', sent['message_id'])['state'], 'withdrawn')

    def test_withdraw_before_accept_is_permanent_tombstone(self):
        sent = self.send()
        current = public_receipt(self.current('alpha', sent['message_id']))
        result = self.wire('beta', 'withdraw', self.services['alpha'].envelope(current))
        self.assertEqual(result['state'], 'withdrawn')
        item = self.services['alpha'].outbox()[0]
        replay = self.wire('beta', 'accept', self.services['alpha'].envelope(json.loads(item['payload'])))
        self.assertEqual(replay['state'], 'withdrawn')
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 0)

    def test_claim_winner_refuses_remote_withdraw_without_a_false_final_receipt(self):
        sent = self.send()
        item = next(item for item in self.services['alpha'].outbox() if item['kind']=='message')
        withdrawal = public_receipt(self.current('alpha',sent['message_id']))
        self.wire('beta','accept',self.services['alpha'].envelope(json.loads(item['payload'])))
        agent = self.agents['beta']
        mailbox = Mailbox(self.stores['beta'])
        claim = mailbox.claim(terminal_id=agent['terminal_id'],agent_id=agent['agent_id'],
                              generation=agent['generation'])
        before = self.current('beta',sent['message_id'])
        refused = self.wire('beta','withdraw',self.services['alpha'].envelope(withdrawal))
        self.assertFalse(refused['withdrawn'])
        self.assertEqual(refused['state'],'queued')  # delivering stays receiver-internal
        self.assertEqual(refused['reason'],'already_claimed_or_final')
        self.assertEqual(self.current('beta',sent['message_id']),before)
        self.wire('alpha','receipt',self.services['beta'].envelope(refused))
        self.assertEqual(self.current('alpha',sent['message_id'])['state'],'queued')
        mailbox.started(**{key:claim[key] for key in ('claim_id','agent_id','generation')},
                        evidence='fixture:accepted-after-withdraw-refusal')
        mailbox.handle(agent,[sent['message_id']])
        self.drain()
        self.assertEqual(self.current('alpha',sent['message_id'])['state'],'handled')

    def test_unknown_withdraw_atomically_binds_tombstone_hash_before_concurrent_accept(self):
        sent = self.send()
        item = next(item for item in self.services['alpha'].outbox() if item['kind']=='message')
        payload = json.loads(item['payload'])
        withdrawal = public_receipt(self.current('alpha',sent['message_id']))
        store, service = self.stores['beta'], self.services['beta']
        tombstone_written, accept_started, release = threading.Event(), threading.Event(), threading.Event()
        original = Mailbox._withdraw
        def pause_withdraw(mailbox,connection,message_id,**options):
            result = original(mailbox,connection,message_id,**options)
            if mailbox.store is store:
                tombstone_written.set()
                if not release.wait(5):
                    raise AssertionError('withdraw scheduling seam was not released')
            return result
        def accept():
            accept_started.set()
            return service.receive('accept',self.services['alpha'].envelope(payload))
        with ThreadPoolExecutor(max_workers=2) as executor:
            with mock.patch.object(Mailbox,'_withdraw',pause_withdraw):
                withdrawn = executor.submit(service.receive,'withdraw',self.services['alpha'].envelope(withdrawal))
                try:
                    self.assertTrue(tombstone_written.wait(5))
                    accepted = executor.submit(accept)
                    self.assertTrue(accept_started.wait(5))
                    # No other reader can observe a tombstone without its hash.
                    with store.read() as connection:
                        self.assertEqual(connection.execute('SELECT count(*) FROM withdraw_tombstones').fetchone()[0],0)
                        self.assertEqual(connection.execute('SELECT count(*) FROM dedupe_receipts').fetchone()[0],0)
                finally:
                    release.set()
                outcome = withdrawn.result(timeout=5)
                replay = accepted.result(timeout=5)
        self.assertTrue(outcome['withdrawn'])
        self.assertEqual(replay['state'],'withdrawn')
        self.assertEqual(replay['payload_hash'],sent['payload_hash'])
        self.assertEqual(store.doctor()['counts']['messages'],0)
        altered = {**payload,'message':{**payload['message'],'body':'Changed after atomic withdrawal'}}
        conflict = self.wire('beta','accept',self.services['alpha'].envelope(altered),expected=1)
        self.assertEqual(conflict['error']['code'],'message_conflict')

    def test_fifo_transient_blocks_one_peer_but_other_peer_progresses(self):
        first, second, other = self.send(), self.send(), self.send(target='gamma')
        self.links['alpha'].failures['beta'] = ['transient']
        self.services['alpha'].pump()
        self.assertEqual(self.current('alpha', first['message_id'])['state'], 'pending')
        self.assertEqual(self.current('alpha', second['message_id'])['state'], 'pending')
        self.assertEqual(self.current('alpha', other['message_id'])['state'], 'queued')
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 0)
        self.drain()
        with self.stores['beta'].read() as connection:
            ids = [row[0] for row in connection.execute('SELECT message_id FROM messages ORDER BY rowid')]
        self.assertEqual(ids, [first['message_id'], second['message_id']])

    def test_permanent_failure_unblocks_later_items_and_retry_preserves_id(self):
        first, second = self.send(), self.send()
        self.links['alpha'].failures['beta'] = ['permanent']
        result = self.services['alpha'].pump()
        self.assertEqual((result['failed'], result['sent']), (1,1))
        self.assertEqual(self.current('alpha', second['message_id'])['state'], 'queued')
        failed = self.services['alpha'].outbox()[0]
        self.assertEqual(json.loads(failed['last_error'])['code'], 'invalid_message')
        self.services['alpha'].retry(failed['item_id'])
        self.drain()
        self.assertEqual(self.current('alpha', first['message_id'])['state'], 'queued')
        self.assertEqual(self.services['alpha'].outbox()[0]['item_id'], failed['item_id'])

    def test_seeded_auto_publishes_once_and_concurrent_homes_converge(self):
        repo = self.root / 'new-repo'
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'ham.repo-id', 'git:defaults/new'], check=True)
        repo_id = 'git:defaults/new'
        for host, store in self.stores.items():
            original = self.snapshots[host]
            observed = {**original, 'agents': [{**original['agents'][0], 'cwd': str(repo)}]}
            registry = AgentRegistry(store)
            registry.reconcile(observed, refresh_display=False)
            before = self.show_settings(host, repo_id)['settings']
            self.assertEqual(before['mode']['value'], 'auto')
            self.assertNotIn('computed_main', before)
            with store.read() as connection:
                queued = connection.execute(
                    "SELECT count(*) FROM outbox WHERE json_extract(payload,'$.repo_id')=?", (repo_id,)).fetchone()[0]
            self.assertEqual(queued, 4)  # Only repo-wide home and mode, to two peers.
            registry.reconcile(observed, refresh_display=False)
            self.assertEqual(self.show_settings(host, repo_id)['settings'], before)
            with store.read() as connection:
                self.assertEqual(connection.execute(
                    "SELECT count(*) FROM outbox WHERE json_extract(payload,'$.repo_id')=?", (repo_id,)).fetchone()[0], queued)
        self.drain()
        for host, store in self.stores.items():
            current = self.show_settings(host, repo_id)
            self.assertEqual((current['mode'], current['home_host']), ('auto', 'gamma'))
            with store.read() as connection:
                self.assertEqual(self.settings_for(host).main(
                    connection, repo_id, host, self.agents[host]['workspace_id'])['host'], host)

    def test_explicit_peer_version_one_mode_beats_seed_in_both_arrival_orders(self):
        for mode in ('off', 'manual', 'auto'):
            with self.subTest(mode=mode):
                repo = self.root / ('explicit-' + mode)
                subprocess.run(['git', 'init', '-q', str(repo)], check=True)
                repo_id = 'git:defaults/' + mode
                subprocess.run(['git', '-C', str(repo), 'config', 'ham.repo-id', repo_id], check=True)
                explicit = {'repo_id': repo_id, 'field': 'mode', 'value': mode, 'version': 1,
                            'origin_host': 'alpha', 'changed_by': 'user', 'changed_at': 1.0}
                with self.stores['alpha'].transaction() as connection:
                    self.settings_for('alpha')._apply(connection, explicit)
                original = self.snapshots['gamma']
                observed = {**original, 'agents': [{**original['agents'][0], 'cwd': str(repo)}]}
                AgentRegistry(self.stores['gamma']).reconcile(observed, refresh_display=False)
                seed = self.show_settings('gamma', repo_id)['settings']['mode']
                # The seeding host sorts AFTER the explicit writer: using its
                # real origin would wrongly beat the existing version-1 choice.
                result = self.wire('alpha', 'setting', self.services['gamma'].envelope(seed))
                self.assertFalse(result['applied'])
                result = self.wire('gamma', 'setting', self.services['alpha'].envelope(explicit))
                self.assertTrue(result['applied'])
                self.drain()
                for host in self.stores:
                    current = self.show_settings(host, repo_id)
                    self.assertEqual(current['settings']['mode'], explicit)
                    self.assertEqual(current['mode'], mode)
                if mode != 'auto':
                    conflicts = self.show_settings('alpha', repo_id)['conflicts']
                    self.assertTrue(any(item['field'] == 'mode' and item['winner_host'] == 'alpha'
                                        and item['loser_host'] == '!default' for item in conflicts))

    def test_disjoint_settings_and_equal_version_ties_converge(self):
        alpha, beta = self.settings_for('alpha'), self.settings_for('beta')
        alpha.mutate(self.repo_id, 'mode', 'manual')
        beta.mutate(self.repo_id, 'thresholds', {**DEFAULT_THRESHOLDS, 'idle_minutes': 4})
        self.drain()
        for host in self.stores:
            current = self.show_settings(host)
            self.assertEqual(current['mode'], 'manual')
            self.assertEqual(current['settings']['thresholds']['value']['idle_minutes'], 4)
        # Both writers start from the same observed versions, then diverge.
        alpha.mutate(self.repo_id, 'mode', 'auto')
        beta.mutate(self.repo_id, 'mode', 'off')
        self.drain()
        for host in self.stores:
            current = self.show_settings(host)
            self.assertEqual(current['mode'], 'off')
            self.assertTrue(current['conflicts'])

    def test_concurrent_initial_homes_converge_without_changing_workspace_mains(self):
        alpha, beta = self.settings_for('alpha'), self.settings_for('beta')
        alpha.mutate(self.repo_id, 'mode', 'auto')
        beta.mutate(self.repo_id, 'mode', 'auto')
        self.assertEqual(self.show_settings('alpha')['home_host'], 'alpha')
        self.assertEqual(self.show_settings('beta')['home_host'], 'beta')
        self.drain()
        for host in self.stores:
            current = self.show_settings(host)
            self.assertEqual(current['home_host'], 'beta')
            self.assertEqual(current['main'], {'host': host, 'terminal_id': 'term-'+host})


    def test_stale_explicit_main_is_inert_without_rewriting_workspace_settings(self):
        settings = self.settings_for('beta')
        settings.mutate(self.repo_id, 'mode', 'manual')
        settings.mutate(self.repo_id, 'main', {'host': 'beta', 'terminal_id': 'term-beta'},
                        host='beta', workspace_id='w2')
        before = self.show_settings('beta')['settings']['main']
        AgentRegistry(self.stores['beta']).reconcile({'panes': [], 'agents': []}, refresh_display=False)
        after = self.show_settings('beta')
        self.assertIsNone(after['main'])
        self.assertEqual(after['settings']['main'], before)
        self.drain()
        self.assertNotIn('main', self.show_settings('alpha')['settings'])


    def test_main_unresolved_names_sender_workspace_before_any_message_is_stored(self):
        self.settings_for('alpha').mutate(self.repo_id, 'mode', 'manual')
        self.settings_for('beta').mutate(self.repo_id, 'main',
            {'host': 'beta', 'terminal_id': 'term-beta'}, host='beta', workspace_id='w2')
        self.drain()
        with self.assertRaises(LedgerError) as failure:
            self.services['alpha'].resolve_recipient('main', self.agents['alpha'])
        self.assertEqual(failure.exception.code, 'main_unresolved')
        self.assertIn('w1', failure.exception.message)
        self.assertIn('alpha', failure.exception.message)
        self.assertEqual(self.stores['alpha'].doctor()['counts']['messages'], 0)


    def test_main_resolution_uses_sender_workspace_and_never_contacts_repo_home(self):
        self.settings_for('beta').mutate(self.repo_id, 'mode', 'auto')
        self.drain()
        self.links['alpha'].failures['beta'] = ['transient']
        worktree_agent = self.add_agent('alpha', 'worktree-main', 'worktree')
        service = self.services['alpha']
        for sender in (self.agents['alpha'], worktree_agent):
            target = service.resolve_recipient('main', sender)
            self.assertEqual((target['host'], target['terminal_id']),
                             ('alpha', sender['terminal_id']))
            sent = Mailbox(self.stores['alpha']).send(sender, target, body='Workspace main')
            self.assertEqual(sent['state'], 'queued')
            with self.stores['alpha'].read() as connection:
                value = connection.execute(
                    'SELECT original_host,original_terminal,original_address FROM message_routes WHERE message_id=?',
                    (sent['message_id'],)).fetchone()
            self.assertEqual(tuple(value), ('alpha', sender['terminal_id'], 'main'))
        self.assertFalse(any(item['kind'] == 'message' for item in service.outbox()))
        self.assertEqual(self.links['alpha'].failures['beta'], ['transient'])


    def test_main_send_time_target_survives_later_designation(self):
        store = self.stores['alpha']
        other = self.add_agent('alpha', 'other-main', 'w1')
        settings = self.settings_for('alpha')
        settings.mutate(self.repo_id, 'mode', 'manual')
        settings.mutate(self.repo_id, 'main', {'host': 'alpha', 'terminal_id': other['terminal_id']},
                        host='alpha', workspace_id='w1')
        target = self.services['alpha'].resolve_recipient('main', self.agents['alpha'])
        sent = Mailbox(store).send(self.agents['alpha'], target, body='Concrete main')
        settings.mutate(self.repo_id, 'main', {'host': 'alpha', 'terminal_id': 'term-alpha'},
                        host='alpha', workspace_id='w1')
        self.assertEqual(self.current('alpha', sent['message_id'])['recipient_terminal_id'], other['terminal_id'])
        claim = Mailbox(store).claim(terminal_id=other['terminal_id'], agent_id=other['agent_id'],
                                    generation=other['generation'])
        self.assertEqual([row['message_id'] for row in claim['messages']], [sent['message_id']])
        self.assertEqual(store.doctor()['counts']['messages'], 1)

    def test_main_same_workspace_id_on_different_hosts_stays_host_local(self):
        self.settings_for('alpha').mutate(self.repo_id, 'mode', 'auto')
        self.drain()
        beta = self.add_agent('beta', 'beta-w1', 'w1')
        for host, sender in (('alpha', self.agents['alpha']), ('beta', beta)):
            target = self.services[host].resolve_recipient('main', sender)
            self.assertEqual((target['host'], target['terminal_id']), (host, sender['terminal_id']))

    def test_ambiguous_sender_workspace_does_not_fall_back_to_other_workspace(self):
        self.settings_for('alpha').mutate(self.repo_id, 'mode', 'auto')
        self.add_agent('alpha', 'second-w1-main-checkout', 'w1')
        other = self.add_agent('alpha', 'only-w2', 'w2')
        with self.assertRaises(LedgerError) as failure:
            self.services['alpha'].resolve_recipient('main', self.agents['alpha'])
        self.assertEqual(failure.exception.code, 'main_unresolved')
        self.assertIn('w1', failure.exception.message)
        self.assertEqual(self.services['alpha'].resolve_recipient('main', other)['terminal_id'],
                         other['terminal_id'])

    def test_legacy_symbolic_submit_requires_upgrading_every_host(self):
        for host in ('alpha', 'beta'):
            with self.subTest(host=host):
                with self.assertRaises(LedgerError) as failure:
                    with self.stores[host].transaction() as connection:
                        self.services[host].submit(connection, self.legacy_message(host))
                self.assertEqual(failure.exception.code, 'legacy_symbolic_main')
                self.assertIn('upgrade every host', failure.exception.message)
                self.assertEqual(self.stores[host].doctor()['counts']['messages'], 0)

    def test_legacy_remote_origin_and_home_relay_share_explicit_upgrade_error(self):
        value = self.legacy_message('beta')
        for terminal in (None, 'term-beta'):
            for source in ('alpha', 'gamma'):
                with self.subTest(terminal=terminal, source=source):
                    payload = {'message': value, 'resolved': {
                        'recipient_host': 'beta', 'recipient_terminal_id': terminal,
                        'recipient_address': 'main'}}
                    result = self.wire('beta', 'accept', self.services[source].envelope(payload), expected=1)
                    self.assertEqual(result['error']['code'], 'legacy_symbolic_main')
                    self.assertIn('upgrade every host', result['error']['message'])
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 0)

    def test_stored_legacy_home_route_fails_visibly_with_upgrade_error(self):
        self.settings_for('beta').mutate(self.repo_id, 'mode', 'auto')
        self.drain()
        value = self.legacy_message('beta')
        resolved = {key: value[key] for key in
                    ('recipient_host', 'recipient_terminal_id', 'recipient_address')}
        with self.stores['alpha'].transaction() as connection:
            Mailbox(self.stores['alpha'])._enqueue(connection, value, resolved=resolved, forward='beta')
            queue_outbox(connection, 'beta', 'message', {'message': value, 'resolved': resolved},
                         value['message_id'])
        self.services['alpha'].pump(now=time.time()+1000)
        failed = next(item for item in self.services['alpha'].outbox()
                      if item['message_id'] == value['message_id'])
        self.assertEqual(failed['state'], 'failed')
        error = json.loads(failed['last_error'])
        self.assertEqual(error['code'], 'legacy_symbolic_main')
        self.assertIn('upgrade every host', error['message'])
        self.assertEqual(self.stores['beta'].doctor()['counts']['messages'], 0)

    def test_concrete_main_wire_cannot_change_target_and_configured_relay_keeps_target(self):
        sent = self.send()
        payload = json.loads(next(item for item in self.services['alpha'].outbox()
                                  if item['message_id'] == sent['message_id'])['payload'])
        payload['message']['recipient_address'] = 'main'
        payload['resolved']['recipient_address'] = 'main'
        changed = {**payload, 'resolved': {**payload['resolved'], 'recipient_terminal_id': 'another'}}
        result = self.wire('beta', 'accept', self.services['alpha'].envelope(changed), expected=1)
        self.assertEqual(result['error']['code'], 'invalid_recipient')
        accepted = self.wire('beta', 'accept', self.services['gamma'].envelope(payload))
        self.assertEqual(accepted['recipient_terminal_id'], 'term-beta')
        repeated = self.wire('beta', 'accept', self.services['alpha'].envelope(payload))
        self.assertEqual(repeated['payload_hash'], accepted['payload_hash'])

    def test_human_mail_relays_through_configured_peer_without_local_operator_privilege(self):
        sent = Mailbox(self.stores['alpha'], self.environment).send_user(
            self.repo_id, self.agents['gamma'], body='Human request across relay')
        payload = json.loads(next(item for item in self.services['alpha'].outbox()
                                  if item['message_id'] == sent['message_id'])['payload'])
        with self.stores['beta'].transaction() as connection:
            self.services['beta'].submit(connection, payload['message'], upstream='alpha',
                                         resolved=payload['resolved'])
        self.services['beta'].pump(now=time.time() + 1000)
        inbox = Mailbox(self.stores['gamma']).read(self.agents['gamma'])['messages']
        message = next(row for row in inbox if row['message_id'] == sent['message_id'])
        self.assertEqual((message['sender'], message['origin_host'], message['sender_label']),
                         ('user', 'alpha', 'user'))
        self.assertEqual(message['payload_hash'], sent['payload_hash'])
        self.assertIsNone(message['sender_context'])
        receiver = NativeReceiver(self.stores['gamma'], environment=self.environment)
        with self.stores['gamma'].read() as connection:
            state, rows, trigger, reason = receiver.wake_gate(
                connection, self.agents['gamma'], time.time() + 1000, ready_since=0)
        self.assertIsNone(state['role'])
        self.assertEqual(trigger['message_id'], sent['message_id'])
        self.assertEqual(reason, 'not_participating')
        with self.stores['gamma'].read() as connection:
            self.assertEqual(connection.execute(
                'SELECT receipt_host FROM message_routes WHERE message_id=?',
                (sent['message_id'],)).fetchone()[0], 'beta')
        for operation in (
                lambda: Mailbox(self.stores['gamma']).withdraw(sent['message_id']),
                lambda: Mailbox(self.stores['gamma']).dismiss(
                    self.agents['gamma'], [sent['message_id']], reason='Not local operator mail')):
            with self.assertRaises(LedgerError) as caught:
                operation()
            self.assertEqual(caught.exception.code, 'wrong_origin')

    def test_explicit_address_remains_cross_workspace_and_cross_host(self):
        other = self.add_agent('alpha', 'other-workspace', 'another')
        for address, expected in (('local/'+other['alias'], other),
                                  ('beta/'+self.agents['beta']['alias'], self.agents['beta'])):
            target = self.services['alpha'].resolve_recipient(address, self.agents['alpha'])
            self.assertEqual(target['agent_id'], expected['agent_id'])
            sent = Mailbox(self.stores['alpha']).send(self.agents['alpha'], target, body='Explicit target')
            self.assertEqual(sent['recipient_terminal_id'], expected['terminal_id'])


    def test_worker_observes_enabled_repo_after_designated_agent_returns_to_shell(self):
        from tests.test_ledger_display import HerdrDisplay

        store = self.stores['alpha']
        pane = self.agents['alpha']['pane_id']
        display = HerdrDisplay([pane], terminals={pane: 'term-alpha'})
        settings = RepoSettings(store, environment=self.environment, display_runner=display)
        self.assertEqual(settings.mutate(self.repo_id, 'mode', 'manual')['display']['failed'], [])
        result = settings.mutate(self.repo_id, 'main', {'host': 'alpha', 'terminal_id': 'term-alpha'},
                                 host='alpha', workspace_id='w1')
        self.assertEqual(result['display']['failed'], [])
        self.drain()
        AgentRegistry(store).reconcile({'panes': self.snapshots['alpha']['panes'], 'agents': []},
                                       refresh_display=False)
        self.assertTrue(maintenance_pending(store))
        self.assertIsNone(self.show_settings('alpha')['main'])
        AgentRegistry(store).reconcile({'panes': [], 'agents': []}, refresh_display=False)
        self.assertFalse(maintenance_pending(store))


    def test_worker_flock_is_single_instance_and_empty_worker_exits(self):
        store = self.stores['alpha']
        environment = {**self.environment, 'HERDR_AGENT_LEDGER_DIR': str(store.directory)}
        with worker_lock(store) as acquired:
            self.assertTrue(acquired)
            result = subprocess.run([*CLI,'ledger','worker','once'], cwd=ROOT, env=environment,
                                    capture_output=True,text=True,check=False)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(result.stdout)['reason'],'already_running')
        self.assertFalse(maintenance_pending(store))
        result = subprocess.run([*CLI,'ledger','worker','run'], cwd=ROOT, env=environment,
                                capture_output=True,text=True,check=False,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['reason'],'no_pending_work')
        self.assertFalse((store.directory/'worker.pid').exists())

    def test_settings_mutation_projects_only_after_commit_and_reports_failure(self):
        store = self.stores['alpha']
        observed = []

        def runner(command):
            with store.read() as connection:
                observed.append(RepoSettings.fields(connection, self.repo_id)['mode']['value'])
            return subprocess.CompletedProcess(list(command), 1, '', 'isolated display failure')

        settings = RepoSettings(store, environment=self.environment, display_runner=runner)
        result = settings.mutate(self.repo_id, 'mode', 'manual')
        self.assertTrue(observed)
        self.assertEqual(set(observed), {'manual'})
        self.assertTrue(result['display']['failed'])
        self.assertEqual(result['warnings'][0]['code'], 'display_refresh_failed')

    def test_remote_setting_receipt_defers_committed_projection_and_duplicate_does_nothing(self):
        store = self.stores['beta']
        agent = self.agents['beta']
        pane = agent['pane_id']
        with store.transaction() as connection:
            connection.execute("UPDATE agent_status SET phase=?,summary=? WHERE agent_id=?",
                               ('Working', 'Peer setting', agent['agent_id']))
            connection.execute("INSERT INTO device_claims(device_id,kind,label,agent_id,claimed_at) VALUES (?,?,?,?,?)",
                               ('phone-beta', 'phone', 'Pixel', agent['agent_id'], 1.0))
        envelope = self.services['alpha'].envelope(self.incoming_setting())
        project = LedgerDisplay.projection
        with (mock.patch.object(AgentRegistry, '_refresh_display') as refresh,
              mock.patch.object(LedgerDisplay, 'projection', autospec=True, side_effect=project) as projection):
            result = self.services['beta'].receive('setting', envelope)
            projection.assert_called_once()
            self.assertIsNotNone(projection.call_args.kwargs['connection'])
            self.assertTrue(result['applied'])
            self.assertEqual(result['mode'], 'auto')
            self.assertNotIn('display', result)
            with store.read() as connection:
                pending = display_repair.load(connection)
                self.assertEqual(RepoSettings.fields(connection, self.repo_id)['mode']['value'], 'auto')
            identity = alias_identity(agent['alias'])
            expected = build_display('codex', agent['alias'], identity.marker, identity.color,
                                     role='main', phase='Working', summary='Peer setting',
                                     phone='📱 Pixel', emu='')
            desired = display_repair.fingerprint(agent, expected)
            self.assertEqual(pending, {pane: {
                'fingerprint': desired, 'explicit_pending': desired, 'attempts': 0,
                'next_try_at': pending[pane]['next_try_at'], 'state': 'pending', 'last_error': '',
            }})
            projection.reset_mock()
            duplicate = self.services['beta'].receive('setting', envelope)
            self.assertFalse(duplicate['applied'])
            self.assertNotIn('display', duplicate)
            projection.assert_not_called()
            refresh.assert_not_called()
        with store.read() as connection:
            self.assertEqual(display_repair.load(connection), pending)

    def test_setting_projection_reuses_caller_transaction_without_closing_it(self):
        store = self.stores['beta']
        registry = AgentRegistry(store)
        display = LedgerDisplay(store)
        with store.transaction() as connection:
            self.settings_for('beta')._apply(connection, self.incoming_setting(), source='alpha')
            connection.execute("INSERT INTO device_claims(device_id,kind,label,agent_id,claimed_at) VALUES (?,?,?,?,?)",
                               ('phone-beta', 'phone', 'Pixel', self.agents['beta']['agent_id'], 1.0))
            with mock.patch.object(store, 'read', side_effect=AssertionError('Must reuse transaction')):
                agent = registry.list(self.repo_id, connection=connection)[0]
                projection = display.projection(agent, connection=connection)
            self.assertEqual(agent['role'], 'main')
            self.assertIn('[메인]', projection.display_agent)
            self.assertEqual(projection.phone, '📱 Pixel')
            self.assertEqual(connection.execute('SELECT 1').fetchone()[0], 1)

    def test_remote_mode_off_keeps_worker_pending_until_fresh_snapshot_confirms_repair(self):
        from tests.test_ledger_display import HerdrDisplay
        from ham.ledger.display import SOURCE

        store = self.stores['beta']
        pane = self.agents['beta']['pane_id']
        display = HerdrDisplay([pane], terminals={pane: 'term-beta'})
        registry = AgentRegistry(store, display_runner=display)
        settings = self.settings_for('beta')

        def snapshot(*_args):
            return {'panes': [{**self.snapshots['beta']['panes'][0], 'label': display.labels[pane]}],
                    'agents': [{**self.snapshots['beta']['agents'][0],
                                **display.metadata[pane].get(SOURCE, {}),
                                'tokens': dict(display.metadata[pane]['tokens'])}]}

        with mock.patch.object(settings, '_publish'):
            settings.accept(self.incoming_setting(), 'alpha')
            registry.reconcile(snapshot())
            registry.reconcile(snapshot())
            self.assertIn('[메인]', display.labels[pane])
            result = settings.accept(self.incoming_setting(value='off', version=2), 'alpha')
        self.assertTrue(result['applied'])
        self.assertEqual(result['mode'], 'off')
        self.assertTrue(maintenance_pending(store))
        with store.read() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0], 0)
            self.assertEqual(display_repair.load(connection)[pane]['attempts'], 0)
        with mock.patch('ham.ledger.status.live_snapshot', side_effect=snapshot):
            registry.refresh(self.environment)
            self.assertNotIn('[메인]', display.labels[pane])
            self.assertNotIn('[메인]', display.metadata[pane][SOURCE]['display_agent'])
            self.assertTrue(maintenance_pending(store))
            display.commands.clear()
            registry.refresh(self.environment)
        self.assertEqual(display.commands, [])
        self.assertFalse(maintenance_pending(store))
        with store.read() as connection:
            self.assertEqual(display_repair.load(connection), {})

    def test_stale_matching_snapshot_preserves_concurrent_mode_off_repair(self):
        from tests.test_ledger_display import HerdrDisplay
        from ham.ledger.display import SOURCE

        store = self.stores['beta']
        agent = self.agents['beta']
        pane = agent['pane_id']
        display = HerdrDisplay([pane], terminals={pane: 'term-beta'})
        registry = AgentRegistry(store, display_runner=display)
        settings = self.settings_for('beta')

        def snapshot(*_args):
            return {'panes': [{**self.snapshots['beta']['panes'][0], 'label': display.labels[pane]}],
                    'agents': [{**self.snapshots['beta']['agents'][0],
                                **display.metadata[pane].get(SOURCE, {}),
                                'tokens': dict(display.metadata[pane]['tokens'])}]}

        with mock.patch.object(settings, '_publish'):
            settings.accept(self.incoming_setting(), 'alpha')
        registry.reconcile(snapshot())
        self.assertIn('[메인]', display.labels[pane])
        with store.read() as connection:
            queued = display_repair.load(connection)
        self.assertEqual(queued[pane]['state'], 'pending')
        self.assertEqual(queued[pane]['attempts'], 1)
        plan = registry._display_plan
        planned = []
        accepted = []

        def accept_off_after_plan(*args):
            result = plan(*args)
            planned.append(result)
            with mock.patch.object(settings, '_publish'):
                accepted.append(settings.accept(self.incoming_setting(value='off', version=2), 'alpha'))
            return result

        display.commands.clear()
        with mock.patch.object(registry, '_display_plan', side_effect=accept_off_after_plan):
            registry.reconcile(snapshot())
        self.assertEqual(len(planned), 1)
        self.assertIn(pane, planned[0][1])
        self.assertTrue(accepted[0]['applied'])
        self.assertEqual(accepted[0]['mode'], 'off')
        self.assertEqual(display.commands, [])
        self.assertIn('[메인]', display.labels[pane])
        desired = display_repair.fingerprint(agent, LedgerDisplay(store).projection(agent))
        self.assertNotEqual(desired, queued[pane]['fingerprint'])
        expected = {pane: {**queued[pane], 'explicit_pending': desired}}
        with store.read() as connection:
            self.assertEqual(display_repair.load(connection), expected)
            self.assertEqual(connection.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0], 0)
        self.assertTrue(maintenance_pending(store))

        with mock.patch('ham.ledger.status.live_snapshot', side_effect=snapshot):
            registry.refresh(self.environment)
            self.assertNotIn('[메인]', display.labels[pane])
            self.assertNotIn('[메인]', display.metadata[pane][SOURCE]['display_agent'])
            self.assertTrue(maintenance_pending(store))
            display.commands.clear()
            registry.refresh(self.environment)
        self.assertEqual(display.commands, [])
        self.assertFalse(maintenance_pending(store))
        with store.read() as connection:
            self.assertEqual(display_repair.load(connection), {})

    def test_stale_snapshot_preserves_new_repair_for_matching_or_absent_pane(self):
        from tests.test_ledger_display import HerdrDisplay
        from ham.ledger.display import SOURCE

        store = self.stores['beta']
        agent = self.agents['beta']
        pane = agent['pane_id']
        display = HerdrDisplay([pane], terminals={pane: 'term-beta'})
        registry = AgentRegistry(store, display_runner=display)
        settings = self.settings_for('beta')

        def snapshot():
            return {'panes': [{**self.snapshots['beta']['panes'][0], 'label': display.labels[pane]}],
                    'agents': [{**self.snapshots['beta']['agents'][0],
                                **display.metadata[pane].get(SOURCE, {}),
                                'tokens': dict(display.metadata[pane]['tokens'])}]}

        for index, observation in enumerate(('matching', 'absent')):
            with self.subTest(observation=observation):
                settings.accept(self.incoming_setting(version=2 * index + 1), 'alpha')
                registry.reconcile(snapshot())
                registry.reconcile(snapshot())
                with store.read() as connection:
                    self.assertEqual(display_repair.load(connection), {})
                entries = {}
                display_repair.defer(entries, 'departed-pane', 'departed-projection', 10.0)
                with store.transaction() as connection:
                    display_repair.save(connection, entries)
                stale = snapshot() if observation == 'matching' else {'panes': [], 'agents': []}
                plan = registry._display_plan
                planned = []
                accepted = []

                def accept_off_after_plan(*args):
                    result = plan(*args)
                    planned.append(result)
                    accepted.append(settings.accept(
                        self.incoming_setting(value='off', version=2 * index + 2), 'alpha'))
                    return result

                display.commands.clear()
                with mock.patch.object(registry, '_display_plan', side_effect=accept_off_after_plan):
                    result = registry._refresh_display(set(), snapshot=stale)
                self.assertEqual(len(planned), 1)
                if observation == 'matching':
                    self.assertIn(pane, planned[0][1])
                else:
                    self.assertNotIn(pane, planned[0][2])
                self.assertTrue(accepted[0]['applied'])
                self.assertEqual(accepted[0]['mode'], 'off')
                self.assertEqual(result, {'updated': [], 'failed': []})
                self.assertEqual(display.commands, [])
                desired = display_repair.fingerprint(agent, LedgerDisplay(store).projection(agent))
                with store.read() as connection:
                    pending = display_repair.load(connection)
                self.assertEqual(set(pending), {pane})
                self.assertEqual(pending[pane]['fingerprint'], desired)
                self.assertEqual(pending[pane]['explicit_pending'], desired)
                self.assertEqual(pending[pane]['attempts'], 0)
                self.assertEqual(pending[pane]['state'], 'pending')
                self.assertTrue(maintenance_pending(store))

    def test_remote_setting_ack_does_not_wait_for_or_fail_with_display_runner(self):
        release = threading.Event()

        def slow_failure(command):
            release.wait(5)
            raise OSError('Herdr unavailable')

        runner = mock.Mock(side_effect=slow_failure)
        settings = RepoSettings(self.stores['beta'], display_runner=runner)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(settings.accept, self.incoming_setting(), 'alpha')
            try:
                result = future.result(timeout=1)
            finally:
                release.set()
        self.assertTrue(result['applied'])
        runner.assert_not_called()
        with self.stores['beta'].read() as connection:
            self.assertIn(self.agents['beta']['pane_id'], display_repair.load(connection))

    def test_remote_setting_and_deferred_repairs_roll_back_together(self):
        store = self.stores['beta']
        save = display_repair.save

        def fail_after_saving(connection, entries):
            save(connection, entries)
            raise RuntimeError('Injected failure before commit')

        with store.read() as connection:
            before = display_repair.load(connection)
            outbox = connection.execute('SELECT count(*) FROM outbox').fetchone()[0]
        with mock.patch.object(display_repair, 'save', side_effect=fail_after_saving):
            with self.assertRaisesRegex(RuntimeError, 'before commit'):
                self.settings_for('beta').accept(self.incoming_setting(), 'alpha')
        with store.read() as connection:
            self.assertEqual(display_repair.load(connection), before)
            self.assertNotIn('mode', RepoSettings.fields(connection, self.repo_id))
            self.assertEqual(connection.execute('SELECT count(*) FROM outbox').fetchone()[0], outbox)

    def test_remote_setting_same_projection_preserves_backoff_and_exhaustion(self):
        store = self.stores['beta']
        agent = self.agents['beta']
        pane = agent['pane_id']
        desired = display_repair.fingerprint(agent, LedgerDisplay(store).projection(agent))
        for version, attempts in ((1, 2), (2, display_repair.MAX_ATTEMPTS)):
            with self.subTest(attempts=attempts):
                entries = {}
                for _ in range(attempts):
                    display_repair.reserve(entries, pane, desired, 100.0, force=True)
                    display_repair.failed(entries[pane], 'Unchanged display failure')
                with store.transaction() as connection:
                    display_repair.save(connection, entries)
                result = self.settings_for('beta').accept(
                    self.incoming_setting(value='off', version=version), 'alpha')
                self.assertTrue(result['applied'])
                entries[pane]['explicit_pending'] = desired
                with store.read() as connection:
                    self.assertEqual(display_repair.load(connection), entries)

    def test_remote_setting_defers_only_active_local_agents_in_its_repository(self):
        store = self.stores['beta']
        second = self.add_agent('beta', 'second', 'second-workspace')
        remote = self.add_agent('beta', 'remote', 'remote-workspace')
        inactive = self.add_agent('beta', 'inactive', 'inactive-workspace')
        other_repo = self.new_repository('other', 'git:example.test/team/other')
        other = self.add_agent('beta', 'other', 'other-workspace', repo=other_repo)
        existing = {}
        display_repair.defer(existing, other['pane_id'], 'unrelated-projection', 10.0)
        with store.transaction() as connection:
            connection.execute("UPDATE agents SET host='alpha' WHERE agent_id=?", (remote['agent_id'],))
            connection.execute("UPDATE agents SET active=0 WHERE agent_id=?", (inactive['agent_id'],))
            display_repair.save(connection, existing)
        project = LedgerDisplay.projection
        with mock.patch.object(LedgerDisplay, 'projection', autospec=True, side_effect=project) as projection:
            result = self.settings_for('beta').accept(self.incoming_setting(), 'alpha')
        self.assertTrue(result['applied'])
        expected = {self.agents['beta']['pane_id'], second['pane_id']}
        self.assertEqual({call.args[1]['pane_id'] for call in projection.call_args_list}, expected)
        self.assertEqual(projection.call_count, len(expected))
        with store.read() as connection:
            pending = display_repair.load(connection)
        self.assertEqual(set(pending), expected | {other['pane_id']})
        self.assertEqual(pending[other['pane_id']], existing[other['pane_id']])

    def test_remote_setting_queue_full_warns_without_rolling_back_setting(self):
        store = self.stores['beta']
        entries = {}
        display_repair.defer(entries, 'already-pending', 'existing-projection', 10.0)
        with store.transaction() as connection:
            display_repair.save(connection, entries)
        with mock.patch.object(display_repair, 'MAX_PANES', 1):
            result = self.settings_for('beta').accept(self.incoming_setting(), 'alpha')
        self.assertTrue(result['applied'])
        self.assertEqual(result['mode'], 'auto')
        self.assertNotIn('display', result)
        self.assertEqual(result['warnings'], [{
            'code': 'display_refresh_failed', 'panes': [self.agents['beta']['pane_id']],
        }])
        with store.read() as connection:
            self.assertEqual(display_repair.load(connection), entries)
            self.assertEqual(RepoSettings.fields(connection, self.repo_id)['mode']['value'], 'auto')
            diagnostics = [row[0] for row in connection.execute('SELECT detail FROM notification_failures')]
        self.assertTrue(any('Display repair queue full' in detail for detail in diagnostics))

    def test_workspace_settings_mutation_projects_after_commit(self):
        store = self.stores['beta']
        observed = []

        def runner(command):
            with store.read() as connection:
                fields = RepoSettings.workspace_fields(connection, self.repo_id, 'beta', 'w2')
                observed.append(fields.get('main', {}).get('value'))
            return subprocess.CompletedProcess(list(command), 1, '', 'isolated display failure')

        settings = RepoSettings(store, environment=self.environment, display_runner=runner)
        target = {'host': 'beta', 'terminal_id': 'term-beta'}
        result = settings.mutate(self.repo_id, 'main', target, host='beta', workspace_id='w2')
        self.assertTrue(observed)
        self.assertTrue(all(value == target for value in observed))
        self.assertTrue(result['display']['failed'])


    def test_old_peer_scoped_setting_outbox_completes_instead_of_failing(self):
        settings = [
            ('main', {'host': 'alpha', 'terminal_id': 'term-alpha'}),
            ('members', [{'host': 'alpha', 'terminal_id': 'term-alpha'}]),
            ('computed_main', {'target': None, 'home_stamp':
                              {'version': 1, 'origin_host': 'alpha', 'value': 'alpha'}}),
        ]
        with self.stores['alpha'].transaction() as connection:
            for field, value in settings:
                queue_outbox(connection, 'beta', 'setting', {
                    'repo_id': self.repo_id, 'field': field, 'value': value,
                    'version': 1, 'origin_host': 'alpha', 'changed_by': 'user',
                    'changed_at': time.time()})
        result = self.services['alpha'].pump(now=time.time()+1000)
        self.assertEqual(result, {'sent': 3, 'failed': 0, 'deferred': 0})
        self.assertTrue(all(item['state'] == 'sent' for item in self.services['alpha'].outbox()))
        self.assertEqual(self.show_settings('beta')['settings'], {})
        self.assertEqual(self.services['beta'].outbox(), [])

    def test_old_peer_workspace_settings_are_successful_noops_without_forwarding(self):
        self.settings_for('beta').mutate(self.repo_id, 'mode', 'auto')
        self.drain()
        before = self.show_settings('beta')
        outbox = self.services['beta'].outbox()
        values = {
            'main': {'host': 'alpha', 'terminal_id': 'term-alpha'},
            'members': [{'host': 'alpha', 'terminal_id': 'term-alpha'}],
            'computed_main': {'target': {'host': 'alpha', 'terminal_id': 'term-alpha'},
                              'home_stamp': {'version': 1, 'origin_host': 'alpha', 'value': 'alpha'}},
        }
        with mock.patch('ham.ledger.display.refresh', side_effect=AssertionError('no-op must not redraw')):
            for field, value in values.items():
                with self.subTest(field=field):
                    setting = {'repo_id': self.repo_id, 'field': field, 'value': value,
                               'version': 999, 'origin_host': 'alpha',
                               'changed_by': 'user', 'changed_at': time.time()}
                    result = self.wire('beta', 'setting', self.services['alpha'].envelope(setting))
                    self.assertEqual(result['protocol'], 1)
                    self.assertFalse(result['applied'])
                    local_result = self.services['beta'].receive(
                        'setting', self.services['alpha'].envelope(setting))
                    self.assertFalse(local_result['applied'])
        self.assertEqual(self.show_settings('beta'), before)
        self.assertEqual(self.services['beta'].outbox(), outbox)


    def test_peer_bootstrap_publishes_only_repo_wide_fields(self):
        settings = self.settings_for('alpha')
        settings.mutate(self.repo_id, 'mode', 'manual')
        settings.mutate(self.repo_id, 'thresholds', DEFAULT_THRESHOLDS)
        target = {'host': 'alpha', 'terminal_id': 'term-alpha'}
        settings.mutate(self.repo_id, 'main', target, host='alpha', workspace_id='w1')
        settings.mutate(self.repo_id, 'members', [target], host='alpha', workspace_id='w1')
        self.drain()
        store = self.stores['alpha']
        with store.transaction() as connection:
            connection.execute("DELETE FROM peer_options WHERE canonical_name='gamma'")
            connection.execute("DELETE FROM peers WHERE canonical_name='gamma'")
        before = {item['item_id'] for item in self.services['alpha'].outbox()}
        self.services['alpha'].add_peer(canonical_name='gamma', uuid=self.stores['gamma'].host_uuid,
            ssh_alias='c', remote_ham_root=str(ROOT), remote_ledger_dir=str(self.stores['gamma'].directory))
        bootstrapped = [json.loads(item['payload']) for item in self.services['alpha'].outbox()
                        if item['item_id'] not in before]
        self.assertEqual({value['field'] for value in bootstrapped}, {'home', 'mode', 'thresholds'})
        self.assertTrue(all(value['repo_id'] == self.repo_id for value in bootstrapped))


    def test_status_export_and_recipient_resolution_do_not_scan_by_default(self):
        service = self.services["beta"]
        envelope = self.services["alpha"].envelope({"repo_id": self.repo_id})
        calls = []

        class StoredPeerTransport:
            def call(_, peer, command, payload):
                calls.append(payload)
                return service.receive(command, self.services["alpha"].envelope(payload))

        reader = RemoteLedger(self.stores["alpha"], self.environment, StoredPeerTransport())
        with mock.patch("ham.ops.resource_scan.scan_host_resources", side_effect=AssertionError("unexpected scan")):
            exported = service.status_export(self.repo_id)
            received = service.receive("status-export", envelope)
            self.assertNotIn("resources", exported)
            self.assertNotIn("servers", exported["agents"][0])
            self.assertNotIn("resources", received)
            self.assertEqual(exported["agents"][0]["unread"], 0)
            self.assertEqual(reader.resolve_recipient(
                "beta/"+self.agents["beta"]["alias"], self.agents["alpha"])["agent_id"],
                self.agents["beta"]["agent_id"])
        self.assertEqual(calls, [{"repo_id": None}])

    def test_status_wire_resources_are_explicitly_opted_in(self):
        from ham.ledger.devices import emulator_limit
        service = self.services["beta"]
        scanned = {"listeners": [], "serve": [], "error": "fixture scan failure"}
        with mock.patch("ham.ops.resource_scan.scan_host_resources", return_value=scanned) as scanner:
            exported = service.receive("status-export", self.services["alpha"].envelope(
                {"repo_id": self.repo_id, "refresh": False, "resources": True}))
        scanner.assert_called_once_with()
        self.assertEqual(exported["resources"], {
            "servers_unowned": [], "dead_serve": [], "stale_devices": [],
            "device_claims": [], "devices_observed": None,
            "emu_limit": emulator_limit(service.environment),
            "error": "fixture scan failure"})
        self.assertEqual(exported["agents"][0]["servers"], [])

    def test_status_export_counts_queued_and_delivering_by_repo_and_terminal(self):
        beta_store = self.stores['beta']
        first = self.send()
        self.drain()
        beta_agent = self.agents['beta']
        claimed = Mailbox(beta_store).claim(
            terminal_id=beta_agent['terminal_id'],
            agent_id=beta_agent['agent_id'],
            generation=beta_agent['generation'],
        )
        self.assertEqual([item['message_id'] for item in claimed['messages']], [first['message_id']])
        second = self.send()
        self.drain()

        secondary_pane = {
            'terminal_id': 'term-beta-secondary',
            'pane_id': 'w2:p2',
            'workspace_id': 'w2',
        }
        secondary_agent_data = {
            **secondary_pane,
            'agent': 'codex',
            'name': 'beta-secondary',
            'agent_status': 'idle',
            'agent_session': {'value': 'secondary-session'},
            'cwd': str(self.repo),
        }
        beta_snapshot = {
            'panes': [*self.snapshots['beta']['panes'], secondary_pane],
            'agents': [*self.snapshots['beta']['agents'], secondary_agent_data],
        }
        AgentRegistry(beta_store).reconcile(beta_snapshot, refresh_display=False)
        self.snapshots['beta'] = beta_snapshot
        secondary = next(
            item for item in AgentRegistry(beta_store).list()
            if item['terminal_id'] == secondary_pane['terminal_id']
        )
        third = Mailbox(self.stores['alpha']).send(
            self.agents['alpha'], secondary, body='Other terminal unread'
        )
        self.drain()

        other_repo = self.root/'other-repo'
        subprocess.run(['git', 'init', '-q', str(other_repo)], check=True)
        subprocess.run(['git', '-C', str(other_repo), 'remote', 'add', 'origin',
                        'https://example.test/team/other.git'], check=True)
        other_agents = {}
        for host in ('alpha', 'beta'):
            pane = {'terminal_id': f'term-{host}-other-repo',
                    'pane_id': f'w{host}:p2', 'workspace_id': f'w{host}'}
            raw = {**pane, 'agent': 'codex', 'name': host+'-other',
                   'agent_status': 'idle', 'agent_session': {'value': host+'-other-session'},
                   'cwd': str(other_repo)}
            snapshot = {'panes': [*self.snapshots[host]['panes'], pane],
                        'agents': [*self.snapshots[host]['agents'], raw]}
            AgentRegistry(self.stores[host]).reconcile(snapshot, refresh_display=False)
            self.snapshots[host] = snapshot
            other_agents[host] = next(
                item for item in AgentRegistry(self.stores[host]).list()
                if item['terminal_id'] == pane['terminal_id']
            )
        fourth = Mailbox(self.stores['alpha']).send(
            other_agents['alpha'], other_agents['beta'], body='Other repository unread'
        )
        self.drain()

        repo_export = self.services['beta'].status_export(self.repo_id)
        unread = {item['terminal_id']: item['unread'] for item in repo_export['agents']}
        self.assertEqual(unread[beta_agent['terminal_id']], 2)
        self.assertEqual(unread[secondary['terminal_id']], 1)
        other_export = self.services['beta'].status_export(other_agents['beta']['repo_id'])
        self.assertEqual([item['unread'] for item in other_export['agents']], [1])
        self.assertEqual(self.current('beta', first['message_id'])['state'], 'delivering')
        self.assertEqual(self.current('beta', second['message_id'])['state'], 'queued')
        self.assertEqual(self.current('beta', third['message_id'])['state'], 'queued')
        self.assertEqual(self.current('beta', fourth['message_id'])['state'], 'queued')
        Mailbox(beta_store).started(
            claim_id=claimed['claim_id'], agent_id=beta_agent['agent_id'],
            generation=beta_agent['generation'], evidence='fixture:delivery-started',
        )
        Mailbox(beta_store).handle(beta_agent, [first['message_id']])
        refreshed = self.services['beta'].status_export(self.repo_id)
        updated = {item['terminal_id']: item['unread'] for item in refreshed['agents']}
        self.assertEqual(updated[beta_agent['terminal_id']], 1)

    def test_remote_receipt_preserves_operator_confirmation_and_original_claim(self):
        sent = self.send()
        self.drain()
        recipient = self.agents['beta']
        claim = Mailbox(self.stores['beta']).claim(
            terminal_id=recipient['terminal_id'],
            agent_id=recipient['agent_id'],
            generation=recipient['generation'],
        )
        Mailbox(self.stores['beta']).started(
            claim_id=claim['claim_id'], agent_id=recipient['agent_id'],
            generation=recipient['generation'], evidence='journal-entry:original',
        )
        remote = self.current('beta', sent['message_id'])
        operator_via = remote['via'] or 'wake'
        operator_receipt = {
            **remote,
            'state': 'delivered',
            'updated_at': time.time() + 100,
            'via': operator_via,
            'delivered_agent_id': remote['delivered_agent_id'] or recipient['agent_id'],
            'confirmation_source': 'operator',
            'evidence': 'user-confirmed-context-application',
        }
        origin = self.stores['alpha']
        with origin.transaction() as connection:
            self.services['alpha'].apply_receipt(connection, operator_receipt, 'beta')

        later_native_receipt = {
            **operator_receipt,
            'state': 'handled',
            'handled_at': time.time() + 200,
            'updated_at': time.time() + 200,
            'via': 'native-journal',
            'delivered_agent_id': 'different-later-agent',
            'confirmation_source': 'native',
            'evidence': 'journal-entry:later',
        }
        with origin.transaction() as connection:
            self.services['alpha'].apply_receipt(connection, later_native_receipt, 'beta')
            current = receipt(connection, sent['message_id'])
        self.assertEqual(current['state'], 'handled')
        self.assertEqual(current['confirmation_source'], 'operator')
        self.assertEqual(current['evidence'], 'user-confirmed-context-application')
        self.assertEqual(current['via'], operator_via)
        self.assertEqual(current['delivered_agent_id'], recipient['agent_id'])

        stale_receipt = {
            **later_native_receipt,
            'updated_at': time.time() + 300,
            'confirmation_source': None,
            'evidence': None,
            'via': None,
            'delivered_agent_id': None,
        }
        with origin.transaction() as connection:
            self.services['alpha'].apply_receipt(connection, stale_receipt, 'beta')
            current = receipt(connection, sent['message_id'])
        self.assertEqual(current['confirmation_source'], 'operator')
        self.assertEqual(current['evidence'], 'user-confirmed-context-application')
        self.assertEqual(current['via'], operator_via)
        self.assertEqual(current['delivered_agent_id'], recipient['agent_id'])

    def test_peer_identity_alias_mapping_and_setup_are_public(self):
        peer = self.services['alpha'].peer('b')
        self.assertEqual(peer['canonical_name'],'beta')
        with self.assertRaises(LedgerError):
            self.services['alpha'].add_peer(canonical_name='beta',uuid=str(uuid.uuid4()),ssh_alias='b',remote_ham_root=str(ROOT))
        environment = {**self.environment,'HERDR_AGENT_LEDGER_DIR':str(self.root/'new-host')}
        result = subprocess.run([*CLI,'ledger','setup','--name','new-canonical'],cwd=ROOT,env=environment,
                                capture_output=True,text=True,check=False)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['host']['canonical_name'],'new-canonical')


if __name__ == '__main__':
    unittest.main()
