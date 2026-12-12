# HAM — on-demand reference

Read `SKILL.md` first. This reference covers the complete CLI, diagnostic payloads, recovery, and installation. Use the absolute copied/bundled `scripts/herdr_agent_messenger.py` launcher from your project cwd: it loads the pinned package from plugin-root cwd, then restores caller cwd with `python3 -m ham --cwd <CALLER_DIRECTORY> cli ...`, preserving local `spawn` defaults and relative `--message-file`, `--body-file`, and `--destination`. The examples' relative launcher paths are relative to this skill directory; do not change cwd just to run them. Messaging runs from the coordinator's active Herdr agent pane (`HERDR_PANE_ID`).

## Command and flag reference

All commands accept `-h` / `--help`. Legacy prompt-routing commands (`list`, recipient `status`, `send`, `batch`, `read`, `request`, `request-status`, `spawn`), `status board|list|set|clear`, `inbox read|handle`, `mail send|dismiss` and `repo show` accept `--verbose` (full diagnostic JSON; default off); other mailbox/ledger/runtime/device/status commands, including `mail show`, `mail threads`, `mail direct-list` and `mail withdraw`, do not. Numeric arguments are integers; optional flags are unset unless a default is listed. Milliseconds are denoted `MS`.

### Recipient selectors

`status`, `send`, `read`, and `request` require **exactly one** of `--address`, `--label`, or `--route`:

| Flag | Meaning / default |
| --- | --- |
| `--address HOST/LABEL` | Exact `address` returned by `list` or `spawn`; carries its own host. |
| `--label LABEL` | Exact current Agent Labels name on `--host`. |
| `--route TOKEN` | Opaque verified GUI/CLI route; carries its own host. Pass unchanged, never decode or edit it. Supports unlabeled GUI selections. |
| `--host HOST` | Default `local`; otherwise a concrete configured SSH alias. An explicit non-default host must agree with `--address` or `conflicting_address` results. For routes use the token's host, not an override. |

Only literal `local` means local transport. Even a hostname matching this machine means SSH. Labels can repeat across hosts and do not guarantee the same occupant after restart. Missing/ambiguous hosts or labels must be reported, not guessed. Never substitute a pane ID or create a missing agent unless asked.

These selector rules describe legacy routing. Durable mail accepts
`local/LABEL`, registered canonical names or SSH aliases, `main`, and
`[HOST/]main@REPO`. Named local/remote targets are resolved across all repos;
zero label matches gives `agent_not_found`, several gives `agent_ambiguous`
with candidate addresses and repos. Peer registration remains the trust
boundary; cross-repo mail needs no repository allowlist.

`main` selects the sender's current repo/host/anchor role-group main, shared by
linked workspaces while their anchor is open.
`[HOST/]main@REPO` instead selects the main of REPO on HOST (default local).
REPO is an exact repo ID or a unique trailing path-component suffix, such as
`dxp-api` or `org/dxp-api`; quote the address when necessary. An exact ID wins.
Exactly one current main must exist across distinct role groups in that repo on
the chosen host; linked workspaces in one group do not add candidates.
Resolution stores its concrete target; replies/withdrawals do not re-resolve it.
Remote resolution uses computed exported roles and optional role-scope metadata.

For a handoff/report from your own checkout, use bare `main`. Reserve
`[HOST/]main@REPO` for an intentional cross-project target whose repo and main
you verified with `status board`. Never hard-code another project's repository
or copy HAM's repository name into generic handoff/report templates. A resolved
cross-project main send includes `cross_repo` (the resolved short repo name);
notice it before treating the receipt as a handoff to your own coordinator.

| Resolution error | Meaning / action |
| --- | --- |
| `repo_ambiguous` | REPO matches several repo IDs; use an exact ID or longer unique suffix. |
| `main_ambiguous` | Several distinct role groups have mains; inspect listed anchor workspace IDs and choose a concrete `HOST/LABEL`. |
| `main_unresolved` | No current main in the selected group/repo; inspect status, never fall back to another host/home/group. |
| `agent_ambiguous` | A label matches several agents across repos; inspect candidate addresses/repos rather than guessing. |

Examples: `mail send --to main@dxp-api --body 'Review the API contract.'`
or `mail send --to beta/main@org/dxp-api --body 'Review the API contract.'`.
Before using legacy `send`, `request` or `batch`, inspect repository participation:
manual/auto same-repository traffic between participating agents is refused with
`use_mailbox`, with each endpoint's role evaluated in its own host-local
role group. Use `mail send`, not another transport. All batch targets are
resolved and policy-checked before any dispatch; a refusal or discovery/policy
failure aborts the coordinated batch without partial submission. Off-mode,
nonparticipating and other-repository legacy traffic retains its previous
behavior. The policy prevents accidents; it is not an authorization boundary.

A verified route can refresh only when continuity checks identify one safe occupant. In verbose output, retain a new `route` when `route_refreshed: true`. Compact output intentionally omits routes; use addresses for normal agent workflows.

### Local mailbox

Mailbox messages are durable data, not terminal prompts. Local agents and
registered remote agents can exchange them across repositories without
interrupting an ongoing turn:

```bash
python3 scripts/herdr_agent_messenger.py mail send \
  --to local/blue-owl --kind action --subject 'Review' --body 'Inspect the boundary.'
python3 scripts/herdr_agent_messenger.py inbox read
python3 scripts/herdr_agent_messenger.py inbox handle --message MESSAGE_UUID
python3 scripts/herdr_agent_messenger.py mail show --thread THREAD_UUID
python3 scripts/herdr_agent_messenger.py mail withdraw --message MESSAGE_UUID
python3 scripts/herdr_agent_messenger.py mail dismiss --message MESSAGE_UUID --reason 'Recipient closed; no action remains'
python3 scripts/herdr_agent_messenger.py repo show
```

| Command | Flags and semantics |
| --- | --- |
| `mail send` | Required `--to local/LABEL`, `CANONICAL_HOST/LABEL`, registered `SSH_ALIAS/LABEL`, `main`, or `[HOST/]main@REPO`. `--kind fyi\|action`, default `fyi`; optional `--reply-to UUID`, `--subject TEXT` (1024 UTF-8 bytes); exactly one of `--body TEXT` / `--body-file PATH` (UTF-8, nonblank, at most 16 KiB). Replies keep the thread and increment hop; replying to addressed queued/delivered local mail also marks that parent handled atomically. Remote targets are selected from a fresh all-repository status export. |
| `inbox read` | Optional `--message UUID`, `--all`, `--limit N` (default 100, range 1–1000), `--verbose`. Without `--all`, shows queued, uncertain delivering, and delivered mail. Compact IDs/sender/body/state/reply context by default; verbose restores delivery diagnostics (see Compact versus verbose payloads). Reads never change delivery, logs, or bells, even from subagents. |
| `inbox handle` | Required repeatable `--message UUID`, optional `--verbose`. The entire batch is validated before changing any row. A queued pull-only message becomes handled with no fabricated delivered timestamp. Returns `{receipts:[{message_id,state}]}`; verbose returns full receipts. |
| `mail show` | Required `--thread UUID`; reads a known retained thread, including sent mail, without caller-recipient filtering. Returns retained bodies and delivery state from this ledger. |
| `mail threads` | Optional `--repo REPO_ID`, `--limit N` (default 100, 1–1000), `--cursor TOKEN`; retained threads originating in or involving that repo as sender/recipient, including pending remote copies. Returns `{repo_id,threads,next_cursor}`. |
| `mail direct-list` | Same `--repo REPO_ID`, `--limit N`, `--cursor TOKEN`; retained `via=direct` user-input submissions, not `spawn_initial`. Returns `{repo_id,submissions,next_cursor}`. Read-only, not a direct-send command. |
| `mail withdraw` | Required `--message UUID`; originating terminal only. Local withdrawal races atomically with queued→delivering claim. Remote mail never attempted on the wire is cancelled locally; otherwise the saved original route carries a withdrawal request to the final recipient. Inspect `withdrawn` and `withdraw_requested`; already-claimed/delivered/handled or other non-withdrawn final mail is not withdrawn. Repeating successful withdrawal returns `withdrawn:true`, preserving the first final receipt/time. |
| `mail dismiss` | Required repeatable `--message UUID` and nonblank `--reason TEXT`; atomic, deduplicated, local sender-side resolution of `undeliverable` mail only. Optional `--verbose`. Returns `{dismissals:[audit,...]}` with only the stable audit fields by default (verbose adds sender/actor identity and the retained `failure` snapshot). Repeats preserve the first audit, including its actor/time/reason. See **Sender dismissal** below. |
| `repo show` | Optional `--verbose`. Read-only repository identity, current settings, and local agents; compact output keeps participation (`mode`, nonempty `main`/`members`/`conflicts`), non-default setting values and agent address/role/status rows, while verbose adds setting stamps and full registry rows. No public setting mutation command. |

#### Sender token discipline

Put the decision, result and next action first; keep the body at most 2,048 UTF-8
bytes, not 2,048 characters. Native wakes truncate larger bodies, so put long
evidence in files/URLs and send their paths. A successful oversized CLI send adds
`"hint":"body>2KB truncated in wakes"`; it does not reject, shorten or resend mail.

Send one message per recipient per substantive boundary, combining results,
questions and next steps. FYI still wakes a full model turn: send it only when
the recipient's next decision changes. Otherwise fold it into the next
substantive report. Changing `action` to `fyi` is not a token-saving substitute
for omitting a dispensable update; wake timing and gates remain unchanged.


Successful `mail send` may include advisory `warnings` entries:

- `recipient_no_receiver`: for example,
  `{"code":"recipient_no_receiver","message":"...","client":"omp"}` (or
  `claude`), when the resolved recipient explicitly has `extension_present=0`.
  The send still succeeds and remains queued; do not resend it. Remote absence
  is advisory only when the exported row says absent; unknown receiver state
  and Codex recipients do not produce this warning. Run `runtime status`
  on the recipient host, request consent before installing a missing runtime,
  then restart only the selected sessions if registration is pending.

For replies, use `mail send --reply-to UUID --kind action` when the recipient
must act, answer, or continue (for example, on an answer to a question or a decision);
use `fyi` otherwise. Eligible action wakes promptly under existing safeguards.

Queued FYI becomes wake-eligible 600 seconds after local recipient enqueue.
This is a minimum, not a scheduled delivery guarantee: natural events and the
five-minute safety scan normally wake an idle participating OMP after about
ten to fifteen minutes, subject to all other gates. Send-result `fyi_wake_after_seconds`
reports the minimum delay, not a promised delivery time. Existing queued
FYI uses its local delivery timestamp without migration, not the sender's message
creation time. Queue age uses `deliveries.updated_at` for the current queued
interval: a proven `not_applied` release or operator requeue restarts the delay.
At local enqueue, the ledger also sets `delivery.fyi_turn_end`
when its locally reconciled `agents.last_seen` is within 15 seconds and
`turn_state=working`; that FYI can wake right after the turn without waiting
600 seconds. Later status updates do not retroactively set the flag. Both paths
retain all runtime/admission gates. The flag is local delivery metadata, never
a new kind or immutable wire field.

A user can explicitly request delivery without the FYI delay **or input quiet
wait**: Mailbox Agents `f` or the pane action `herdr.agent-messenger.fyi-now`
(`python3 -m ham mailbox fyi-now`, **HAM: Deliver queued FYI now**) run
`NativeReceiver.fyi_now`. It sets `fyi_turn_end=1` on the local active agent's
queued, unheld `kind='fyi'` deliveries within the hop limit and rings its bell.
Every valid press appends a `status_log` `fyi_now` request, even when the flags
were already set, refreshing a **600-second** quiet-skip authorization scoped
to those message IDs and the recipient's current generation/session. The
automatic fresh-`working` enqueue flag alone never skips quiet.

The quiet skip expires after 600 seconds and is consumed by confirmed delivery
of a scoped message, including natural OMP/hook receipt. A definite non-applied
claim release retains authorization until delivery or expiry; uncertain claims
still block another wake. It cannot authorize later unrelated mail or a
replacement session. The operator can press again to refresh the request.
Expiration/consumption does not clear the messages' FYI-delay bypass flag.
`NativeReceiver.inspect` and successful OMP claim responses expose additive
boolean `skip_input_quiet`; absent/false means normal quiet admission. Both the
claim transaction and OMP's final pre-enqueue check revalidate authorization.
No schema or protocol version change is needed.

Only the OMP input quiet timer or Claude/Codex continuous-idle proxy is skipped.
Participation, empty OMP editor, idle runtime/no pending work, idle/done turn,
held-mail exclusions, hop/hourly limits, pending-claim checks and coalescing
(default **60 seconds**) still apply. A `working` recipient returns `after_turn`;
the request never interrupts its turn or types a prompt. Action, held, handled,
and other agents' mail is untouched; requesting alone does not write `wake_log`.
For Claude and Codex the worker is ensured (unless autostart is off) and
the wake is driven by it, so `fyi-now` no longer reports `no_receiver` for them; it
does when the adapter probe says the session cannot be woken right now, then also
returning `reason` (adapter code, e.g. `claude_pid_mismatch`) and `detail`, and
flagging nothing. A `worker_start_failed` warning means the worker could not be
started. Result outcomes: `requested`, `after_turn`, `hourly_limit` (with
`limit_frees_at`), `nothing_queued`, `only_held`, `not_participating`, `no_receiver`,
`not_agent`. Local only; agents never trigger it.

#### History and cursor paging

`mail threads` and `mail direct-list` default to the verified caller's repository.
Explicit `--repo REPO_ID` avoids fetching Herdr caller identity. A thread
participates when the selected repo is its origin, any message's `sender_repo_id`,
or any delivery's `recipient_repo_id`; cross-repo threads are therefore visible
to both sides. `mail direct-list` remains retained direct user-submission history
for the selected repo, not a cross-repo mail view. These are this ledger's records,
not only the caller's inbox and not replicated all-host history. Reads never
claim, acknowledge, handle, refresh the registry, or change status/last_seen/display state.

`next_cursor` is `null` at the end; otherwise pass it unchanged as `--cursor`.
The opaque HMAC-signed token binds the ledger, query kind and repository; malformed,
tampered or wrong-scope tokens fail with `invalid_cursor`. Keyset order is
`updated_at DESC`, UUID ascending (`thread_id` or `submission_id`); no OFFSET.
Pages are live, not a frozen snapshot. Concurrent updates can move unseen records
before the boundary, and deletions disappear; restart at the first page to see
newer updates. Thread summaries/messages are consistent within one call, not
across calls.

All commands return one JSON object. Errors use the existing CLI convention
`{"error":{"code":"CODE","message":"TEXT"}}`, exit 1; argparse usage errors exit 2.
The legacy request lifecycle's `error_code` field is unchanged. Useful codes:
`sender_unresolved`, `sender_lookup_failed`, `ledger_busy`, `runtime_timeout`,
`stale_session`, `native_session_pending`, `recipient_absent`,
`message_conflict`, `delivery_in_progress`, `body_too_large`, `invalid_limit`,
`invalid_repo`, `invalid_cursor` (including history tampering/scope mismatch).
Address resolution also reports `agent_not_found`, `agent_ambiguous`,
`repo_ambiguous`, `main_ambiguous`, or `main_unresolved` as described above.
Different sender/recipient repositories are not a `repo_mismatch` send error.
Caller ancestry reads only parent PIDs through Linux procfs or macOS libproc
`PROC_PIDTBSDINFO`, stopping at the shell reported by live Herdr `pane process-info`
only after rechecking the entire observed chain, including that shell's start
identity and parent link. Protected ancestors above the verified shell are not
needed. A missing, changed or unreadable chain before reaching it is
`sender_lookup_failed`, never identity permission; its `lookup` is `procfs` or
`libproc`. A complete nonmatching chain remains `sender_unresolved`.
Neither path enumerates the full process table.
`native_session_pending` means Herdr has not yet published the OMP native session.
The receiver waits within its existing bounded registration retries, without
publishing the path itself; success removes HAM's waiting/unavailable status.
Exhausting the retries shows unavailable. A different already-reported path remains
`stale_session`, not a retryable identity replacement.

Messages use the stable terminal slot, not inherited pane IDs. The CLI matches
its process ancestors against Herdr's public `pane process-info` shell PID;
cached old pane bindings only prioritize that lookup. Piped tool subprocesses
work after a move without `HERDR_TERMINAL_ID` or a stdin TTY.
`HERDR_TERMINAL_ID` is a terminal selector, not proof of identity: HAM requires
that terminal's live pane shell PID to be in the caller's process ancestry.
Without it HAM probes live panes by ancestry; inherited pane IDs alone never
establish sender identity. Internal worker/peer operations use their explicit
generation/session-bound APIs, not this environment selector. If no identity
can be proven, HAM fails closed rather than guessing from a stale pane.

Git HTTPS/SSH/scp origins normalize to `git:host[:nondefault-port]/Path`, preserving
path case. Set `git config ham.repo-id 'git:host/stable/repo'` before a configured
origin rename to keep that explicit identity. Without an origin, identity is
local to the canonical host and real repository root. Each delivery snapshots
the resolved recipient's repo at send time (`deliveries.recipient_repo_id`).
An occupant whose current repo differs from that snapshot holds queued mail as
`recipient_changed`; a new session in the snapshot repo can claim it, even
when the sender/thread belongs to another repo. Missing agents hold queued mail;
closed terminals make unclaimed mail undeliverable. Unknown claims are never
automatically replayed across crashes/session changes.

Schema v8 keeps `threads.repo_id` and `messages.repo_id` as the immutable thread
origin. `messages.sender_repo_id` snapshots each sender's send-time repo;
`deliveries.recipient_repo_id` snapshots each resolved recipient repo. Existing
rows backfill both snapshots from `messages.repo_id`, preserving legacy
same-repo semantics. New immutable wire payloads carry both `sender_repo_id` and
`recipient_repo_id` in the existing protocol envelope; the routed recipient
snapshot becomes the delivery repo. The new fields are integrity-bound without
invalidating legacy message hashes or receipts. Replies require the replier
to have sent or received a message in that thread (`not_participant` otherwise),
not repo equality.

Admission uses the recipient's repo mode/thresholds and own scoped role.
Idle/done readiness, hourly per-recipient limits, coalescing and max-hop gates
are unchanged. Cross-repo mail does not authorize a wake that same-repo mail
would fail. Upgrade all participating hosts together: older exact-field
receivers reject v8 messages as `invalid_message`. The originating outbox
retains the failed mail for manual retry after upgrade; it is not dropped or
delivered. Do not assume an old receiver automatically holds the new payload.
Preserve the message/item IDs and use `ledger retry --item OUTBOX_ITEM_UUID`
after upgrading, rather than creating replacement sends. A queued delivery held
as `recipient_changed` remains subject to the recipient-snapshot guard above.

Storage is `${XDG_STATE_HOME:-~/.local/state}/herdr-agent-messenger/ledger`
(directory 0700, database 0600, SQLite WAL). Use `HERDR_AGENT_LEDGER_DIR` for
isolated tests; `HERDR_AGENT_CANONICAL_HOST` sets a new ledger's fixed host name,
and reopening an existing ledger with a different name is rejected. Final
message bodies expire after 90 days. Compact dedupe receipts/tombstones remain
while a message or pending outbox needs them, then for a further 30-day replay
window after body deletion; orphan receipts, dismissals and threads then expire.
Status/wake history expires after 30 days. Completed direct/spawn submissions
(`accepted`, `failed`, `unknown`) and terminal legacy request records expire
after 30 days; `submitting` submissions and active requests remain.
Initial WAL/schema/host-identity setup is serialized by a private ledger-local
bootstrap lock, including simultaneous first starts by separate CLI processes.

### Sender dismissal

`mail dismiss --message UUID [--message UUID ...] --reason TEXT` records an
attention resolution on the **origin host's ledger**, not recipient work. Only
raw `undeliverable` messages qualify. The verified current actor must own the
original terminal and `sender_repo_id` (a restarted session is allowed), or be
the active current main of the original sender's host-local anchor role group.
Same-repo workers and unrelated workspace mains have no authority. Main
authorization uses current manual/auto role rules, including linked worktrees;
mode `off` grants no main override. Missing sender/group evidence fails closed.
Thread-origin and recipient repositories never grant sender authority.

New v11 agent sends persist `messages.sender_context`, a local-only send-time
sender identity/anchor snapshot. The anchor main can therefore dismiss after
both sender agent and linked workspace disappear. This column never enters
immutable payload hashes, peer envelopes, or receipt state. Older v10 messages
migrate with null context: main authority may be inferred only from surviving
recorded sender identity and workspace metadata that still proves an anchor.
If the linked workspace/anchor evidence is already gone, a main override fails
closed; migration cannot reconstruct it. A verified original terminal in its
sender repo may still dismiss when its ownership evidence is available.

The batch validates every unique ID before any write and rechecks actor
generation inside the serialized transaction. First success records the actor,
reason and time in `mail_dismissals`. Authorized retries return that first
audit without rewriting its reason, actor or time. Audits retain sender/group
and failure snapshots without message-body foreign keys; they survive 90-day
body retention through the additional 30-day replay window and authorize repeats
without restoring a body or extending its original retention deadline.

`inbox read` (compact and verbose), `mail show`, and `mail threads` expose
`dismissal`: null before resolution, an audit object afterward. Stable fields
are `message_id`, `actor_alias`, `actor_terminal_id`, `reason`, `dismissed_at`;
additional sender/actor identity and `failure` snapshot fields are diagnostic and
appear only in `--verbose`, `mail show` and `mail threads`.
The raw state remains `undeliverable`; hold reason, evidence, native receipt
fields and original delivery/final/update timestamps remain unchanged. Thread
ordering still uses delivery update timestamps, not dismissal time.

No native ACK, handled receipt, wake, new remote receipt, wire state or outbox
kind is created. Protocol 1 is unchanged. Recipient-host history is intentionally
unaffected; duplicate authoritative failure receipts cannot erase the local
audit. Threads moves to Handled only if every message is truly handled or has
a dismissal audit; withdrawn/unresolved failures stay Active, and a new live
reply makes it Active again. Dismissed mail remains visibly distinct from
recipient-handled mail. There is no TUI dismissal shortcut.

Internal plugin/runtime services use the same launcher: `ledger doctor`,
`ledger reconcile`, `ledger event`, `ledger retention`, `ledger agent-session`,
and `ledger delivery claim|started|release`. Reconcile/events fetch a fresh
complete snapshot under a per-ledger lock. `agent-session` takes JSON stdin with
`terminal_id`, `session_ref`, `client`, `repo_id`, `extension_present`.
`delivery claim` takes `terminal_id`, `agent_id`, `generation`, optional `kinds`
(`fyi`, `action`) and `via` (`wake`, `before_agent_start`, `hook`); it returns
`claim_id` and the claimed messages. `started` takes `claim_id`, `agent_id`,
`generation`, `evidence` and requires actual context-application evidence, not
hook return or terminal acceptance. `release` takes the same identity/evidence
and `disposition` (`not_applied` to requeue, `unknown` to retain the uncertain
claim). `ledger runtime register|inspect|claim|applied` is the root OMP receiver
boundary: registration requires the full supported session-file path; `claim` is
one atomic bounded bundle (8 messages, 8 KiB, 2 KiB per body, every claimed ID
present). A wake claim needs a hop-eligible `action`, turn-end-flagged FYI,
or FYI queued locally for at least 600 seconds. Young FYI or mail still awaiting
coalescing returns `coalescing`; no eligible queued row returns `no_action`.
Neither result claims mail. An eligible action, aged FYI, or turn-end FYI wake
can bundle younger unheld FYI within the existing batch limits.
For young ordinary FYI, `inspect.has_action=false` until `wake_ready_at<=now`;
the unchanged extension does not schedule a future FYI deadline. Natural
events or its existing five-minute safety scan discover eligibility, trading
about ten to fifteen minutes of latency for no pre-eligibility one-second
draft/status polling. The persisted kind remains `fyi`.
FYI-only bundles say to read and continue, replying only if it changes the
recipient's work. `applied` ACKs only the exact session,
marker and content hash after the extension finds that custom message in the
public active-branch session history; that is host journal acceptance, not proof
of later provider transforms or model understanding.

Runtime installation is a separate, explicit per-host opt-in; plugin loading
and skill copying do not install adapters. See [receiving runtimes](#receiving-runtimes)
for both OMP and Claude ownership rules, commands and acceptance limits.

#### Mailbox terminology

- **Mailbox / inbox:** durable mail for a recipient's stable terminal slot.
  `inbox read` filters this ledger host, caller terminal and delivery recipient-repo snapshot matching its current repo:
  default `queued`, `delivering`, `delivered`; `--all` includes all retained
  states for that same recipient, and `--message UUID` can read a final message.
  Viewing never acknowledges application or work.
- **Thread:** the root message UUID is the thread UUID. `--reply-to` retains the
  parent thread/subject and increments its hop. `mail show --thread UUID` reads
  a known thread; `mail threads` discovers retained threads the repo participates in.
- **TUI Threads:** mixed repo-filtered sent/received threads (including remote
  pending copies) and direct results, plus host-wide pending/failed OUTBOX jobs.
  It is not just an inbox, a single chat transcript, or remote history replication.
- **Outbox:** per-peer FIFO transport jobs of kind `message`, `receipt`, `setting`
  or `withdraw`, with separate `pending/sent/failed/cancelled` transport states.
  `ledger outbox` can include completed jobs; the TUI selects pending/failed.
  Neither is a complete sent-mail folder or a direct-input history.
- **Message states:** `pending` awaits an authoritative recipient result;
  `queued` waits unclaimed; `delivering` reserves an exact agent/generation but
  may have unknown application (TUI `UNCERTAIN claim`, wire projects queued).
  `delivered` confirms application with `confirmation_source=native` or an
  audited `operator` resolution, not handling, provider success or understanding.
  Final states are `handled`, `withdrawn`, `undeliverable`. Remote pending,
  withdrawal and terminal closure mean neither kind must remain queued until a
  runtime claim. Direct `submitting/accepted/unknown/failed` is distinct transport
  acceptance, never a native mailbox ACK. `fyi`/`action` are kinds, not states.
- **Unread:** the board counts `queued` + `delivering` by delivery recipient repo,
  not thread origin or an actual-view flag; delivered-but-unhandled mail is excluded.

#### Hosts, FIFO transport and worker

Use the same protocol-capable checkout on both hosts and retain the existing
HAM concrete SSH-host allowlist. A peer is a canonical name+UUID with an SSH
alias and absolute checkout root; aliases remain valid addresses but never
become canonical host fields. Registration is bidirectional; run with cwd set to the plugin root:

```bash
python3 -m ham cli ledger setup --name alpha
python3 -m ham cli ledger doctor
python3 -m ham cli ledger peer add --ssh-alias beta-ssh --canonical-name beta
python3 -m ham cli ledger peer list
python3 -m ham cli mail send --to beta-ssh/blue-owl --body 'Inspect when ready.'
python3 -m ham cli ledger outbox --limit 100
python3 -m ham cli ledger worker status
python3 -m ham cli ledger retry --item OUTBOX_ITEM_UUID
```

Run the corresponding `setup --name beta` and reverse `peer add` on beta first.
Without `--remote-root`, discovery reads only structured
`herdr plugin list --json --plugin herdr.agent-messenger` →
`result.plugins[0].plugin_root`, then verifies `ledger doctor` protocol 1,
canonical name and UUID. `--uuid UUID` optionally pins the observed UUID.
An old installed plugin is not treated as a new mailbox endpoint. Updating a
registered root/SSH alias cannot silently replace its canonical name/UUID.

For isolated work-copy verification add `--remote-root /ABS/SNAPSHOT
--remote-ledger-dir /ABS/PRIVATE/ledger --remote-socket /SHORT/PRIVATE.sock`.
The local `HERDR_AGENT_LEDGER_DIR`, `HERDR_SOCKET_PATH`, HOME/XDG and legacy
request directory must also point to private resources. Set
`HERDR_AGENT_LEDGER_AUTOSTART=0` for finite transport tests: this suppresses
implicit local workers and is propagated to explicitly isolated remote ledgers.
Explicit `ledger worker once|run|ensure` still works. The optional remote socket
is retained in the peer mapping and inherited by that endpoint's worker; the
remote SSH config/allowlist remains the existing user's config. Never point a
verification command at the default production ledger or old installed root.

`ledger worker ensure` double-forks a code-only process; it rechecks the same
per-ledger flock as `run` / `once`. Startup/reconcile events and mutating CLI
commands ensure a worker only when maintenance is pending. Events themselves
are finite one-shots. It owns FIFO outbox retries, receipt transport, terminal
sweeps and retention; it exits when none remain. Failed Herdr reads do not
invent terminal closure. Worker log/PID/lock stay within the ledger directory.
There are no model calls, prompt submissions or AGENTS database replication.

FIFO is per destination host. A transient SSH/unavailable/busy error blocks
that peer until exponential backoff (capped at five minutes), not other peers.
A permanent endpoint/protocol error marks that item `failed`, leaves the JSON
error visible and lets later items progress. `ledger retry` retries the same
outbox/message IDs; it never creates a replacement message. Lost ACKs replay
the immutable payload and return its **current** resolved receipt. Hash
conflicts are refused through the additional 30-day replay window after body
deletion; receipts/tombstones remain longer if a message or pending outbox needs
them. Lower/reordered receipts never regress
state, a final state cannot conflict-transition, and a resolved recipient
terminal/address cannot change. Internal `delivering` is published as queued.

Default outbox sweeps admit calls for three seconds, with at most four peers in
flight and 100 attempts total. Each admitted SSH call has up to the existing
20-second transport timeout within a shared 23-second completion deadline.
Explicit numeric `pump(budget_seconds=...)` calls retain a strict total deadline.
Transient errors name the blocked item, attempt and original-item retry command.
Repeated timeouts retain FIFO, with backoff measured from the observed failure.

Peer settings commit display-repair reservations atomically with their values.
ACKs perform no Herdr display I/O; the worker projects the affected local panes
afterward, including mode-off role removal. Already-applied settings return
without projection or another reservation. Local settings mutations retain their
immediate best-effort display attempt.

A bell write can fail **after** a successful DB commit. Such a command still
succeeds, with `warnings:[{code:"notification_failed",committed:true,...}]`;
`doctor.notification_failures` retains the diagnosis. Do not resend with a new
message ID. Events/safety sweeps recover notification loss.

After startup/event registry refresh, HAM shows one best-effort Herdr notification
only when an active local OMP/Claude session has `extension_present=0` and that
client's default runtime is missing or has an ownership error. Registered
receivers do not trigger default-path inspection or warnings (including custom
install/config paths). The last notified `(client,state)` set is stored in
`ledger_meta`; unchanged refreshes use plain reads, and changed sets are checked
again under the write transaction before claiming them. A changed or
resolved-then-missing set can notify again. Notification failure is recorded
without failing reconciliation and is not retried until the set changes.
Installed-but-unregistered sessions and Codex do not trigger this startup notice.

#### Wire and settings service

SSH executes `cd /ABS/CHECKOUT && python3 -m ham cli ledger COMMAND`, sending one
JSON envelope on stdin (1 MiB limit):

```json
{"protocol":1,"transport_host":"alpha","transport_uuid":"HOST_UUID","payload":{}}
```

The receiver validates a registered canonical host+UUID, not a human source
label. Success is one JSON object with `protocol:1`; errors retain
`{"error":{"code":"CODE","message":"TEXT"}}`, exit 1. Supported wire commands:

| Command | `payload` / result |
| --- | --- |
| `accept` | `{message:IMMUTABLE_MESSAGE,resolved:{recipient_host,recipient_terminal_id,recipient_address}}` → current receipt. New sends always carry a concrete terminal target matching the immutable target, including sends addressed to `main`. Legacy symbolic sends and relays fail with `legacy_symbolic_main`; upgrade every host before using `--to main` across hosts. |
| `receipt` | Current compact public receipt, including `message_id`, `origin_host`, `payload_hash`, resolved recipient fields, `state`, `authoritative_host`, times and `withdraw_requested` → retained nonregressing receipt. Only the saved downstream route can advance the origin/relay copy. |
| `withdraw` | Original receipt identifying `message_id`, `origin_host`, `payload_hash` and target → withdrawn/current receipt. Unknown IDs create a hash-bound tombstone for the 30-day replay window before late acceptance only when sent by the message origin; retained messages/pending outbox extend its lifetime. |
| `setting` | `{repo_id,field,value,version,origin_host,changed_by,changed_at}` → `{applied,...repo_settings}` for repo-wide `home`, `mode`, `thresholds`. Protocol-1 legacy `main`, `members`, `computed_main` payloads (including an old conditional `expected_main`) succeed as no-ops. Workspace settings never use this endpoint for replication. |
| `status-export --wire` | Optional `{repo_id,refresh,resources}` → `{host:{canonical_name,uuid},agents:[...],resources?:{...}}` with roles and optional resource fields. Default refresh gets a fresh local snapshot; `refresh:false` reads stored rows without registry/status/last_seen/display/claim mutation. Only `resources:true` opts into server discovery and adds agent `servers` plus host `resources`; `status board` sends both flags. Missing/false `resources` avoids scans for send/policy/recipient lookup and leaves those fields unknown. Plain `status-export [--repo ID]` remains a fresh local export without server discovery. Remote rows are never inserted into local AGENTS. |

The Python settings service is
`RepoSettings(store).show(repo_id,host,workspace_id)` and
`mutate(repo_id,field,value,*,host=None,workspace_id=None)`, reserved for the user
Settings UI, with **no agent mutation CLI** except the session main claim below. `main` and `members` mutations
require an explicit local host/workspace request, resolve its anchor role group,
and reject inactive or out-of-group targets. `main` is `null` or `{host,terminal_id}`; `members` is a
unique list of those targets. `mode` (`off|manual|auto`) and `thresholds`
(`idle_minutes:3,coalesce_seconds:60,wakes_per_hour:4,max_hop:10` defaults for repos with no saved thresholds)
remain repo-wide, as does read-only `home`.

`fields(connection,repo_id)` contains only repo-wide fields.
`scope_workspace` centrally resolves the requested workspace to its anchor;
`scope_agents` selects the active repo/host agents across that role group.
`workspace_fields(connection,repo_id,host,workspace_id)` reads anchor settings;
`main(connection,repo_id,host,workspace_id)` selects that group's main.
`show` reports `workspace_id` as anchor and `requested_workspace_id` as original.
`role(agent,connection=None)` shares that calculation across runtime, status
export, sidebar and borders. Replicated fields independently win by
`(version,origin_host)`; same-version different values record the deterministic
canonical-name winner and conflict. Different fields' concurrent edits survive.
Main/member settings stay host-local and never enter peer publication or
repo-wide conflict/member projections. Peers consume origin-host computed roles;
additive role-scope export metadata is optional under unchanged protocol 1.

First enabling a repository creates a version-1 home proposal; **offline peers
do not prevent local use**. Observed concurrent home proposals converge by
canonical-name tie order. Home is not the authority for workspace roles.
Main reads never write or publish `computed_main` settings. A valid explicit main
must be active in the same repo/host/anchor role group; an inactive/out-of-group
target is ignored without rewriting the setting. Auto next keeps a valid
terminal-keyed incumbent active in the anchor itself. Only without one does the
sole group agent or unique active main-checkout agent in the anchor win. An open
empty anchor never elects a linked agent; an initial tie still yields no main.
A later sibling does not demote an incumbent, and a native session restart in
the same terminal preserves it. Registry reconciliation alone records/clears
incumbents atomically with agent changes. Manual/off ignore incumbency; clearing
a user pin permits automatic election again. Other auto group agents are workers.
`repo show.main_source` is read-only: `pinned`, `auto`, or null. Peer agent/status
exports are unchanged; peers use the origin host's own role computation.

`--to main` resolves on the sender's host at send time against the sender's
current scope and stores the concrete terminal target in the immutable message.
Missing main produces `main_unresolved` naming the scope; there is no fallback
to a repo-global main, another role group, or an offline home route.
Receipts and withdrawals follow the saved target. Explicit named mail crosses
both workspaces and repositories. `[HOST/]main@REPO` selects the unique main
across distinct role groups on the chosen host, as described under
**Recipient selectors**; it does not change plain `main` semantics.
Legacy unresolved symbolic messages, including remote-origin sends and home
relays, fail with `legacy_symbolic_main` and an instruction to upgrade every
host. Upgrade and run `ledger reconcile` on every host before using these routes.

#### Workspace role migration
Schema v9 adds a host-local `workspaces` table with `host`, `workspace_id`,
`repo_key`, `is_linked_worktree` and `label` from the open Herdr snapshot,
including workspaces with no agents. For the same repo and host, linked
workspaces join a deterministically selected open nonlinked workspace with the
same Herdr `worktree.repo_key`. No metadata or no open anchor means their own
workspace scope. There is no git-common-directory fallback for plain workspaces.
Anchor opening/closing or group membership changes refresh affected roles.

Only the anchor's explicit main/member settings apply while grouped. Existing
linked-workspace settings are neither migrated nor copied nor deleted: they
remain unchanged, ignored while grouped, and apply again when ungrouped.
An explicit main may be any active agent in the group. Mode, home and thresholds
remain repo-wide. All main/member reads, mutation validation and recipient
resolution use the same group.

Back up the database before upgrade. Stop old HAM processes sharing the host
ledger, update host code and copied skills together, run upgraded `ledger reconcile`
to migrate writable storage to the current schema (v12, including v9 workspace metadata), then restart the host's HAM processes.
Read-only opens do not migrate. Protocol 1 is unchanged and old peers may consume
computed roles without optional scope metadata, but still compute old semantics
for their own agents. Old code cannot open schema-v9 storage: do not mix versions
on one host ledger. Downgrade requires restoring the backed-up database.
OMP extension and Claude hook contracts are unchanged.

Schema v10 adds `deliveries.fyi_turn_end INTEGER` with default 0. Existing v9
deliveries remain conservatively unflagged. Upgrade the ledger and CLI/copied
skills together so old enqueue code cannot omit the flag; run upgraded
`ledger reconcile` before read-only opens. The OMP extension is unchanged and
needs no restart for this policy. See [turn-end FYI migration](../../../docs/migration.md#turn-end-fyi-schema-v10).
Delayed idle FYI adds no schema or settings: existing queued FYI becomes eligible
600 seconds after its local recipient enqueue timestamp, without migration.
See [current migration and rollout](../../../docs/migration.md#worktree-role-grouping-schema-v9).

Schema v11 adds `mail_dismissals` and nullable local `messages.sender_context`,
including a supported v10→v11 upgrade without changing existing payloads/settings/receipts.
Stop old host processes, back up the DB, upgrade code/copied skills, reconcile, then restart. Read-only
opens do not migrate; old code cannot open v11. Downgrade requires the backup.
No new remote receipt/state or runtime contract is introduced. See
[sender dismissal migration](../../../docs/migration.md#sender-dismissal-schema-v11).

Schema v12 adds local-only `auto_main_incumbents` with primary key
`(repo_id,host,anchor_workspace_id)`, `terminal_id`, and `recorded_at`. Both
v10 and v11 upgrade directly; v10 also receives the v11 additions. No user
settings or mail rows are rewritten, and migration itself does not record an
incumbent. Reconciliation removes invalid incumbents and records a unique
candidate only in auto mode without an active pin or valid incumbent.
This is election memory, never a user setting or replicated payload. Old code
cannot open v12; use the same backup/upgrade/reconcile/restart procedure.
See [sticky auto main migration](../../../docs/migration.md#sticky-auto-main-schema-v12).

The following v7 migration is historical; v9 supersedes its independent
workspace role semantics:


Schema v7 creates local workspace settings. During v6→v7 migration, legacy
repo-level main/member targets matching active local agents are mapped to each
agent's current scope; members are grouped by scope. Other hosts migrate their
own targets independently. Unmappable inactive/unknown local targets are dropped;
`ledger_meta.workspace_settings_migration_dropped` records JSON
`[{repo_id,field,target},...]`. Obsolete repo-level `main`, `members`,
`computed_main` rows and the old `repo_members` / `setting_conditions` tables
are removed. Protocol remains 1:
incoming legacy role fields succeed without applying changes, so older peer
outboxes do not fail permanently. New code publishes only repo-wide settings.
See [historical v7 migration](../../../docs/migration.md#workspace-role-migration-schema-v7).

### Modes, roles, settings and status

`repo show` is read-only. After first-registration defaults, only the user Settings
UI changes repository participation; there is no `repo set`, main/home mutation
command, or public policy-bypass flag.

Repos first seen by HAM from this version default to `auto`, including host-local
`local:` repos (whose settings do not propagate). All same-repo agents participate;
eligible queued action mail may auto-start an OMP turn, and same-repo legacy
`send`/`request`/`batch` must use mail. Already-known repos retain all stored
settings; missing mode remains `off` until changed. Reads, including board, inbox,
`repo show`, and status export with `refresh:false`, never seed defaults.

First registration atomically stores home plus auto through the settings protocol.
The mode seed has version 1, origin `!default`, and `changed_by:home`: protocol-1
peers (including 0.9.1) accept it, and every explicit canonical-host mode at version
1 or higher outranks it. Old peers may still log a differing version-1 value as a
conflict, with the explicit value winning. Home retains the existing version-1
canonical-host proposal; concurrent/offline proposals converge lexicographically,
not by wall-clock age, so an existing remote home can lose that tie. Offline
hosts may temporarily disagree until settings propagate; there is no home failover.

| Mode | Main | Workers / receiving |
| --- | --- | --- |
| `off` | None | No roles or automatic wakes, and no participation-based legacy rejection. Explicit inbox reads and natural user-turn receiving remain allowed. |
| `manual` | Active explicit user-designated terminal in the same repo/host/anchor role group, otherwise none | Anchor's explicit group members except main. Nonmembers can receive at natural boundaries but do not wake automatically. |
| `auto` | Active group explicit designation, then valid anchor incumbent, then sole active group agent or unique active main-checkout agent in the anchor | All other group agents, even without a main. An empty anchor prevents auto main; later siblings cannot demote an incumbent. Ungrouped workspaces elect independently; host IDs never collide. |

The stable terminal slot survives a pane move; roles follow its current scope,
and displays in both the old and new scopes are refreshed. A new native
session/client/repo changes generation. Agents keeps role before the addressable alias. HAM-owned
borders show `<marker> [메인] alias · summary` or `<marker> [워커] alias · summary`
(for example `⬜ [메인] white-rabbit · Checking the mailbox boundary`), omitting
missing parts and preserving manual user renames. The marker is the `alias_identity`
emoji marker also used by `display_agent`. This is stable alias identity, not ANSI
color, so `NO_COLOR` does not remove it from either projection. Only an explicitly
empty marker disables it in both. Mailbox TUI's own `NO_COLOR` color and marker
rendering is unchanged. Alias precedes summary so Herdr's width truncation clips
the summary first. `status clear` removes
phase/summary but retains alias and any active role. Phase supplies the HAM
`recap` token. Herdr's turn state is stored unchanged.
`status set`/`clear` also work off, without a role prefix; invoking this feature
removes the obsolete `user:pane-recap` token, preserves device projection and
leaves unrelated token keys untouched. Herdr's per-pane token map is flat;
metadata sources do not isolate identically named keys.

Border ownership carries across generations only on an exact match to the
recorded prior `last_ham_label`; a role prefix, marker or pane match alone never proves
it. A border exactly equal to a recorded markerless legacy label migrates once to
the marked form. Restore and reclaim use the same exact prior-label tracking.
On the same terminal binding the carry needs only the same host, terminal and
pane, an older generation and that exact label: workspace, client and repo are
not compared. After a terminal rebind (cross-terminal), the stricter scope
applies: the same host/workspace/pane/repo/client, and HAM adopts a nonempty
border only when the prior row is inactive and its terminal is absent from the
full current Herdr pane list with no active row. Same-terminal recovery is the
one exception to the gone-terminal requirement. A session mismatch is allowed
(exact historical text plus a gone terminal proves display ownership, not mail
identity), and the most recent `last_seen`/`first_seen` row wins. Status,
session and mail identity are not transferred, and schema 12 gains no columns.
Projection takes a bounded shared per-pane lock (hashed into a fixed set of lock
files, so two panes can rarely share one and take turns) and rereads the binding;
a timeout skips the refresh quietly and a later one retries.
`python3 -m ham display reclaim [--dry-run | --apply] [--pane PANE]...` defaults to
a read-only dry run (no locks, registry refresh or writes) that prints JSON
`{applied,panes:[{host,pane_id,agent_id,owner_agent_id,before,after,status}],updated,failed,skipped}`
with `status` `candidate|explicit_only|updated|failed|skipped`; `--apply` rechecks under the
per-pane lock, records recovered ownership and runs normal projection. It only
covers active agents on this host with no recorded border label whose current
border passes the exact-match rules; `display --pane PANE` refresh is unchanged.
Automatic recovery, including reclaim without `--pane`, always requires the same
repository. If the repository identity changed (for example a local checkout
gained a remote), the unfiltered dry run still lists the pane as `explicit_only`
with a reason and the previous and current repo IDs; `--apply` without `--pane`
skips it, and `--apply` adopts it only for a pane selected with `--pane`.
Selection relaxes only repository equality; same host/workspace/pane/client,
exact nonempty border equal to the inactive prior label, and a different prior
terminal that is gone with no active row are still required. This is not a
general cross-repository transfer.

### Device claims and resource fields

```text
device claim phone|emu DEVICE [--label TEXT] [--force]
device release [phone|emu|all] [DEVICE]
device list
```

These use the bundled launcher and return one JSON object; domain errors are
`{"error":{"code":"CODE","message":"TEXT"}}` (exit 1), usage errors exit 2.
`phone` means a real device, including iOS when explicitly identified/labeled;
`emu` accepts a number or `emulator-N` and normalizes to `emulator-N`.
Without `--label`, a phone uses an adb model lookup with ID fallback, and an
emulator uses its number. Claim before device use and release afterward.

Claim/release refresh the registry, resolve the caller's stable terminal/session
identity and recheck its generation under the terminal lock. They never trust an
inherited pane ID alone. Unresolved callers or failed Herdr snapshots refuse
mutation; a refresh failure never means all holders are gone.
Claims belong to the agent's host+terminal+generation. A holder is live only
while its agent row is active in the current generation. Inactive/replaced
holders are stale, independent of whether the physical device is attached.

- Reclaiming your own device updates its label idempotently.
- Another live holder returns `device_claimed` with alias/pane/host/claimed_at.
  `--force` replaces it **only on explicit user instruction**.
- A stale holder can be replaced without force, with `replaced_stale:true`.
  Claim/release and registry-refresh mutations prune stale inactive claims;
  read paths never prune them.
- `release` defaults to `all` and releases **only the caller's own claims**.
  `release phone`, `release emu`, or a kind plus device narrows the selection.
  There is no release force option.

pi-team members: a process with `PI_TEAM_MEMBER=1` and a valid `PI_TEAM_RUN_ID`
(`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, else `member_unidentified`) still resolves
its pane by process ancestry; the run ID only splits holders inside that pane.
The holder is (agent generation, member run), so another member of the same
lead, and the lead itself, get `device_claimed`, and `release` affects only the
caller's own holder. Claim rows and `holder` carry `member`; `holder` also has
`member_state`. When `PI_TEAM_RUN_DIR` is `<...>/teams/<team>/runs/<run id>`,
HAM reads its `status.json` (a regular file only, without blocking or
following links). Only an ended pi-team state (`done`, `failed`, `paused`,
`timed_out`, `stopped`, `lost`), a dead `pid` in a live state (`exited`) or a
run folder that does not exist (`missing`) makes the claim stale. Anything else
leaves it live with `member_state:null`: an unrecognized state, an absent,
unreadable or non-regular status file, an unreadable folder or no usable run
folder. Schema 14 adds `device_claims.member_run_id` and
`member_run_dir`; peers receive `member` as an additive device field.

New Android emulator claims (`emu` with `emulator-<port>` or a bare port) have a
host-wide limit across repositories. `HERDR_AGENT_EMU_LIMIT` is read at claim time
(default `3`; `0` or negative means unlimited). A noninteger value returns
`invalid_config` before probing processes or mutating Android emulator claims;
correct or unset the variable before retrying.
Admission returns `emu_limit` when
`max(claim_count, process_count) >= limit`: `claim_count` counts other live host
Android emulator claims; `process_count` counts running Android qemu processes
excluding the target `DEVICE`. The claim-count check and insertion are atomic.
Your own live reclaims are exempt; phones and iOS simulator `emu` claims are
unlimited. iOS simulator claims never count toward the limit or run the process
probe. Only Android emulator claims run the bounded process probe: Linux `ps`,
or macOS libproc PID enumeration with candidate-only `ps -p` argv reads. Failure
yields `process_count:null` and admission uses the claim count alone.
`--force` bypasses the limit **only on explicit user
instruction**. On refusal, wait for capacity or do other work; never stop
existing emulators to make room.

The `emu_limit` JSON `error` contains `code`, `message`, `limit`, `claim_count`,
`process_count`, `holders:[{alias,pane,device,label,claimed_at}]`, and
`untracked_processes:[{pid,port}]`. These diagnostics describe live host Android
emulator holders and untracked Android qemu processes; refusal never stops
processes or revokes claims.
Storage schema 12 and protocol 1 are unchanged.

| Operation | JSON result |
| --- | --- |
| claim | `{device:{...},replaced:{...}\|null,replaced_stale:bool}` |
| release | `{released:[...]}` |
| list | `{devices:[{device_id,kind,label,claimed_at,holder,stale,attached}]}` |

`holder` is `{agent_id,alias,pane_id,terminal_id,generation,active,live}`.
`attached` is `true` for Android adb state `device`, otherwise `false`; it is
`null` when adb is unavailable or the ID is not adb-like (for example an iOS
UDID). adb lookups have bounded timeouts. `device list` has no registry refresh,
token writes, claim cleanup or directory-creation side effects.

HAM publishes tokens from the claim table via source `herdr.agent-messenger`,
with exact values `phone=📱 <labels space-joined>` and
`emu=🤖 <labels space-joined>`. It clears the corresponding token key when
there are no claims, preserves these values during status/role refresh and
reprojects both affected live panes after force replacement.
No legacy device JSON is imported by product code; any one-time rollout
migration happens outside the product.

`status board --verbose` and status-export payload agent rows add independently
optional `devices` and `servers` lists. `devices` contains held nonstale claims
(`stale:false`). Each server is
`{port,bind,pid,process,cwd,started_at,urls,inherited}`. Discovery reads current-user
Linux/macOS listeners and Tailscale Serve routes; ownership uses the active
agent on that host/pane. Plugin processes, adb and agent runtimes are excluded.
`inherited:true` means the listener started before `agent.first_seen`.

When requested with `resources:true`, status-export adds payload-level `resources`;
board requests it and places it on each host:
`{servers_unowned:[],dead_serve:[],stale_devices:[],error:null}`.
`servers_unowned` lists proxy routes with a backend listener but no agent owner;
`dead_serve` lists proxy routes with no backend listener, checking all users'
listeners and all binds; `stale_devices` lists
stale claims. Discovery failures populate `resources.error`, not invented empty
success. Agent devices/servers and host resources remain independent: an old
peer omitting any one field reports unknown (`?`) only for that field, not empty
or zero. The strict wire envelope is unchanged; resources live inside payload.

Board/TUI resource reads never refresh registry/status/display/claims or prune
stale claims. Agents shows centred PHN/EMU/SRV phone, emulator and server counts
before PHASE · SUMMARY. Full-width tables keep all columns when their minimums
fit, shrinking spare alias/role width first. Zeros show a dim `·`; missing fields
independently show `?`. Host labels retain agent counts and nonzero or unknown
dead/unowned/stale-device findings, truncating findings first. Agent Detail
groups Devices and Servers under Devices & servers, with `📱 label` (for example,
`📱 SM-A245N`) before technical IDs. Empty lists and resource errors stay explicit.
This listing does not claim servers or change device ownership.

### Device board

```text
device board [--json]
```

Read-only, cross-host reconciliation of device claims with what each owning host
observes. It covers this host plus each registered peer (one hop, no transitive
peers) and accepts no other flags (no `--verbose`, `--repo`, `--host`). Without
`--json` it prints text grouped by host and platform. It never claims, releases,
prunes, refreshes the registry, writes tokens or creates directories, and it does
not touch device ownership. Protocol 1 and schema 12 are unchanged.

`--json` emits `{hosts:[{host,fresh,error,emu_limit,counts,devices}]}`:

- `fresh`: boolean, `false` when the host was not read now. `error` is `null`,
  a string or `{code,message}`; a failed peer does not fail the command.
- `emu_limit`: `{limit,in_use,claim_count,process_count,known}` (each number may be
  `null`). `in_use` is `max(live Android emulator claims, running Android qemu
  processes)` compared with the host-configured limit; iOS simulators are not
  restricted or counted. `known:false` means the process probe failed and `in_use`
  fell back to the claim count, as in emulator admission. `limit:null` means unknown or
  not reported, never unlimited; unlimited is a configured `0` or negative limit.
- `counts`: per platform `android-device`, `android-emulator`, `ios-device`,
  `ios-simulator`, `unknown`; a value is `null` when unknown.
- `devices[]`: union of claims and observations with `host`, `platform` (one of the
  five count keys), `device_id` and `label` (`string|null`), `holder` (the holder
  identity record or `null`: agent, alias, pane, terminal, generation, host, repository, workspace, active/live), `claimed_at` (number|null), `age`
  (seconds|null), `claim_state` (`held`, `stale` or `null`), `observed_state`
  (`attached`, `booted`, `running`, `offline`, `not seen`, `unknown`), `finding`
  and optional `process_pid`. A running qemu process without a parsable port is
  an `unknown` row with `device_id:null` and `process_pid`.
- `finding`: `null` or `unclaimed` (observed, no claim), `missing` (nonstale claim
  absent from a **known** successful probe of its host) or `stale` (holder
  generation inactive; the claim `device claim` may replace without `--force`).

Host `resources` carries the optional additive keys `devices_observed`,
`device_claims` and `emu_limit` for this view; each is independent, and a peer
that omits any is unknown (`null`, `?`), never zero or empty. Claim rows carry holder
identity metadata (agent, alias, pane, terminal, generation, host, repository, workspace, active/live), never session references or transcript paths.

Probing is bounded and owner-host only, and runs only when resources are
requested: `adb devices`, emulator discovery (Linux `ps`; macOS libproc and
candidate-only `ps -p`) and, on macOS, `simctl list devices booted -j`, in parallel
with a 2-second budget each including subprocess cleanup. A probe
that fails or times out yields unknown observation and no `missing` finding for its
platform. Physical iOS discovery is skipped on purpose (`ios_devices:null`): this
implementation does not run `devicectl`, to avoid its report-file output, its dependence
on pairing and access state, and its extra overhead. Registered iOS phone claims are
still listed with
`observed_state:"unknown"`.
Command cleanup never waits without a deadline after kill, including open pipes,
output-limit and cancellation failures. Unreaped children prevent a new launch
of that executable in the same HAM process until nonblocking reaping succeeds;
independent CLI processes do not share that guard. No cleanup targets other
sessions' processes.

Agent use: run `device board --json` on the owning host to choose a device, prefer a
row with no holder whose `observed_state` is `attached`, `booted` or `running`, and
check `emu_limit` headroom before starting an Android emulator. `unclaimed` is a
snapshot hint, **never permission**: run `device claim` before any use, treat
`device_claimed` / `emu_limit` as refusals (wait or do other work; never stop another
agent's emulators) and use `--force` only on explicit user instruction. `missing`
and `stale` rows are not free until a claim succeeds.

The Mailbox **Devices** tab renders the same board read-only (see
**Mailbox TUI and operator recovery**); claim and release remain CLI-only.

### Mailbox TUI and operator recovery

Open the plugin action without changing a global binding:

```bash
herdr plugin action invoke mailbox-split --plugin herdr.agent-messenger
herdr plugin action invoke mailbox-tab --plugin herdr.agent-messenger
herdr plugin action invoke mailbox-popup --plugin herdr.agent-messenger
```

Opening checks pane/terminal IDs, not labels; a shell opener is supported.
The split action reuses the registered mailbox only in the opener's tab.
Otherwise it opens and registers a right split, closing the old mailbox only
when its visible first line contains `NAV ·`; active drafts and overlays stay open.
The tab action still reuses the workspace's live mailbox across tabs.
The **HAM: Mailbox (quick send)** overlay closes after a successful send result.
`q` closes only the owned pane or overlay, confirming before discarding nonempty
drafts (default Cancel). Top-level Esc closes only quick-send mode; Esc leaves
input/dialogs without discarding drafts.

`python3 -m ham mailbox job` is an internal TUI subprocess entrypoint, not an
agent mutation CLI. It requires an inherited one-use capability from the
Mailbox parent; direct calls without it are rejected. This prevents accidental
agent use of user-only controls, not hostile code running as the same Unix user;
the operating-system user remains the trust boundary.

`herdr plugin action invoke fyi-now --plugin herdr.agent-messenger` (context `pane`)
delivers the focused agent's queued FYI now and reports through a Herdr
notification. Suggested binding: `prefix+f` (free in Herdr 0.9.5 defaults), with
`prefix+ㄹ` for hangul layouts, as `[[keys.command]] type = "plugin_action"
command = "herdr.agent-messenger.fyi-now"`. In the Mailbox, `f` on an Agents row does
the same for a local agent; remote rows show a local-only reason.

Quick send, messenger, Held Messages, and HAM Skill use official Herdr `overlay`
placement: temporary zoom that restores the prior focus and zoom when closed.
HAM sets no manifest width/height, sends no sizing flags, and does not query
`pane layout --current`. Persistent split/tab mailboxes are unchanged, as are
the public `mailbox-popup` action and entrypoint IDs. The messenger retains its
original sender; the installer retains its project root; the mailbox retains
its repository and opener pane/terminal IDs despite the overlay's own pane ID.
Held Messages remains host-wide and requires no opener agent.

This follows the [official Panes contract](https://herdr.dev/docs/plugins/#panes)
and [v0.9.5 overlay implementation](https://github.com/herdrdev/herdr/blob/v0.9.5/src/app/api/plugins/panes.rs);
[manifest validation](https://github.com/herdrdev/herdr/blob/v0.9.5/src/app/api/plugins/manifest.rs)
allows dimensions only for `popup`. The minimum remains Herdr **0.8.0** because
the [v0.8.0 schema](https://github.com/herdrdev/herdr/blob/v0.8.0/src/api/schema/plugins.rs)
already supports `Overlay`.

Responsive **Agents**, **Threads**, **Devices**, **Detail** regions use stacked lists above
full-width Detail with at least 80 columns and 18 available body rows. Lists
are side by side only when each half fits the complete Agents column model,
including PHN/EMU/SRV and the 16-cell summary minimum. The threshold derives
from current alias/role widths, gaps and borders (158 columns for a 15-cell alias
and minimum four-cell ROLE), not a fixed breakpoint. Otherwise one full-width
list has `Agents │ Threads │ Devices` tabs: active is accent/bold, inactive dim.
Click a tab label to switch without opening input. Each tab preserves selection
and scroll. Detail gets about 40% of usable body height, at least nine outer
rows (six content rows, notice, borders), leaving eight outer rows for the list/tab bar.
Header, footer, status and full-width INPUT below Detail are excluded first.
Below 80 columns or 18 body rows, only the focused region appears; the
Agents → Threads → Devices → Detail cycle replaces the list with Detail and retains the
tabs for returning to a list. Below 32 columns or 10 terminal rows, resize
instructions appear without losing mode, focus, selections, text or cursor.
NAV keys: Tab/Shift+Tab, ←/→ or h/l changes focus and the active list tab;
Detail retains the last list's tab. `d` jumps to the read-only Devices tab. ↑/↓ or j/k selects rows;
PgUp/PgDn/Home/End pages or jumps. Press `Space` on an Agents, Threads or Devices item,
including DIRECT/OUTBOX, to open a centered read-only Detail viewer (~90% screen,
maximum 100×40). Arrows, PgUp/PgDn, Home/End and wheel scroll; `t` toggles
technical information. It opens at the latest message and follows new arrivals
only while at that position. If the item disappears on refresh, it closes with
a status message. Esc, q, Space, or outside click closes; inside click and Enter
are inert. Viewing never ACKs. Detail Enter otherwise does nothing (Enter on Devices focuses its Detail). Digits never
navigate; `s` opens Settings, `?` help, `e` diagnostics and `r` refresh.

Agents groups single-line table rows under host headers, showing turn, alias,
mail, receiver, role, devices/servers and phase/summary as space allows.
Disconnected peers retain stale snapshots with unread `?`, not closed agents.
When any shown auto/manual repository has active local OMP/Claude sessions
without registered receivers, the existing notice row persistently shows their
count and `runtime status` remedy (also available in Detail/help). All-repository
scope checks each local repository's mode; remote rows and Codex are excluded.
Detail previews the last-focused list. Agent Detail is single-column, grouped
as Work (turn, phase, bold summary), Identity & role, Devices & servers, Mail,
then dim Receiver/technical with full fields and separate status-update and
observation timestamps. Mail contains counts and the Threads/Space reading hint,
not bodies. Thread Detail keeps message history and optional technical fields.
Threads includes messages, direct submissions and OUTBOX.
**Viewing is read-only and never ACKs, delivers, handles or resolves mail.**

**Devices** (`d`) is the read-only Mailbox view of `device board`: all hosts and
repositories, claims unioned with owner-host observations, no claim/release/force/prune
action. Selecting it uses a full-width list even when Agents/Threads would be side by side. Host
headings show `emu in_use/limit` (`?`, including `limit:null`, is unknown or not reported, never unlimited; unlimited is a configured `0` or negative; `(claims only)` when the process probe
failed), finding counts (`unclaimed`, `missing`, `stale`), `stale host` and `! probe`.
Columns: `PLATFORM`/`PLAT`, `DEVICE` (label then ID, or `PID n`), `HOLDER` (alias or a
dash), `AGE` (dropped first when narrow), `STATE` (`claim/observed`, narrow: observed
value or `stale`) and `!` (a finding exists). Platforms read `Android`, `Android emu`,
`iOS`, `iOS sim`, `unknown` (narrow `Andr`, `A-emu`, `iOS`, `i-sim`, `?`). Enter
focuses Detail (Device and Holder fields, host snapshot freshness, host error); Space opens
the viewer; `r`/`Ctrl+R` refreshes. Legacy peers and skipped physical-iOS
discovery are unknown, never zero devices. Reference **Device board**.

Agents Enter opens inline mail input; Threads Enter opens a reply to its latest
message, resolving the recipient by host/terminal to a live, non-stale agent.
Stale/unresolvable recipients are blocked; absent native receivers warn but
allow mailbox sending. Detail Enter does nothing. UI mail has `sender=user`,
no subject. Every new compose, including replies and reopened drafts, resets to
`action`; Ctrl+G toggles `action` / `fyi` for that compose. The selected kind is
sent explicitly; CLI default remains `fyi`. Enter sends immediately without
confirmation; blank bodies fail without sending. Shift+Enter inserts a newline using the mailbox's
kitty keyboard protocol request, including through herdr in compatible terminals.
Alt+Enter is the fallback for Moshi/mosh, which cannot negotiate that protocol.
Ctrl+J is not a newline key. `HAM_MAILBOX_NO_KITTY=1` disables the protocol request.
Printable characters (including q, ?, and digits) are text. Arrows/Home/End/
Backspace/Delete edit; up/down moves between lines. Esc preserves text/cursor
per recipient and reply; Ctrl+R refreshes in place; F1 opens help while typing
and returns to that input. Successful sends close input, clearing only the
unchanged submitted draft, and show a row result tag; failures preserve input.

Ctrl+D toggles direct terminal input. Enter requires confirmation with Cancel
selected by default; Tab or ←/→ selects a button and Enter executes it.
Direct may interrupt: it submits the exact `Message from user (HAM):` header
and records `via=direct`, `submitting` then `accepted|unknown|failed`, never a
native mailbox ACK. Retain unknown results and inspect before explicit resend.

Settings (`s`) has exactly seven editable rows:

| Row | Value / default |
| --- | --- |
| `mode` | `off`, `manual`, `auto`; newly seen repos default to `auto`; already-known repos without mode keep `off`. |
| `main` | JSON `{"host":"CANONICAL","terminal_id":"term_…"}` or `null`; null removes the explicit designation. |
| `members` | Unique JSON array of canonical-host/terminal targets; default empty. |
| `idle_minutes` | Integer 0–10000, default 3 minutes after input. |
| `coalesce_seconds` | Integer 0–10000, default 60 seconds to collect mail. |
| `wakes_per_hour` | Integer 0–10000, default 4 per agent/hour. |
| `max_hop` | Integer 0–10000, default 10; action above the cap cannot wake. |

The defaults apply only while a repo has no saved `thresholds` field. Saving any
threshold writes all four values together, so a repo with saved thresholds keeps
them regardless of later default changes.

Mode and thresholds apply repository-wide. Main/Members rows identify the
Mailbox opener's workspace on its canonical host, resolved from
`HERDR_HAM_OPENER_PANE_ID`, rather than the selected agent's workspace. Their
scope is the full `(repo_id,host,workspace_id)`. All-repositories view retains
repository selection; without one repo, settings is disabled with an
explanation. The Main picker includes only active in-scope agents and `(none)`.
Refreshes reuse the live Herdr snapshot to resolve a fresh shell opener or,
if it has closed, the Mailbox's own workspace. If neither workspace is known,
only Main/Members are unavailable; repository Mode/Thresholds remain editable.

↑/↓ selects a row and Enter edits its value; all mutations require confirmation.
The overlay shows `Target: repository REPO_ID · workspace WORKSPACE_ID @ HOST`.
For the selected Agents row, `m` designates it main and Space toggles manual
membership, only if the active target belongs to
the opener's full settings scope. The service rejects inactive/out-of-scope
targets. Esc closes Settings. The four threshold rows edit one repo-wide
versioned `thresholds` field, preserving its other values. Home, computed main,
version/origin stamps, pending propagation and conflict records are
**intentionally read-only**. Home is the first registration/activation proposal,
subject to deterministic concurrent convergence, not an omitted eighth setting.
Workspace main/member saves do not propagate; offline peers do not block local use.

Only one settings mutation is in flight. **Saving settings** is visible; a
second save/toggle is rejected, not queued. Wait for completion and retry the
intended submission. An open edit buffer is retained while its submit is gated.
Navigation and `q` outside text entry remain responsive. The authoritative
result is matched to the full repo/host/workspace scope and shown immediately;
obsolete or other-scope snapshots cannot overwrite it. Repo-wide conflicts show
complete wrapped winner/loser values and stamps; a user edit publishes a newer
version to choose the intended value. PgUp/PgDn expose long metadata;
NAV `e` shows full diagnostics.

Threads `w` withdraws eligible locally originated mail and `t` retries the selected
OUTBOX identity, each confirming the exact target. An uncertain `delivering`
claim is **UNCERTAIN** and is never automatically replayed, even across session
replacement. `a` (applied) / `n` (not-applied) first collects nonempty operator
evidence, then confirms the exact message/claim ID, old agent, generation and
current state. Cancel is the default; Tab or ←/→ selects and Enter executes.
Applied records **operator** confirmation of that old claim, not native journal
evidence, model understanding or handled work. Not-applied releases exactly the
old claim for later ordinary receiving; it does not submit a prompt. `Esc`
cancels. Never call internal `started` just because text was read or a hook
returned success. See the [UI reference](../../../docs/ui-reference.md).

### Urgent amend and cancel

`mail amend --message UUID (--body TEXT | --body-file PATH)` and
`mail cancel --message UUID [--body REASON]` are restricted to the **user**
(Mailbox Threads `u` amend, `c` cancel) and agents whose current role is **main**,
and only for mail they originated on this host (agents: the same terminal and
repository, the `withdraw` ownership rule; the user: `user` mail). The target must
be an original message, not another amend/cancel. Errors: `not_sender`, `not_main`,
`invalid_urgency`, `nothing_to_cancel` (already withdrawn), `message_final`
(undeliverable), `recipient_absent`/`recipient_changed` for a local route.

Both send `kind=action` mail with `reply_to` = the original (same thread, hop + 1)
to the original concrete route (never re-resolved) and the new optional wire field
`urgency` (`amend`|`cancel`). The field is present only on urgent mail, so ordinary
payload shapes and hashes are unchanged; a peer older than schema 13 rejects urgent
mail as `invalid_message` (failed outbox item). Upgrade all hosts together.

`cancel` first withdraws: still-queued local mail becomes `withdrawn` and nothing
is sent (`{"cancelled":"withdrawn"}`). Remote mail gets the usual withdrawal
request followed, in the same per-peer FIFO, by the cancel; if the withdrawal won,
the recipient host settles the cancel as `handled` (evidence
`cancel:target_withdrawn`) without delivering it. Otherwise the cancel is queued.

Native bundles label urgent headers `[action · amend of ID]` / `[action · cancel of ID]`
and add one guidance line. CANCEL guidance: stop that work, do not continue or revert
it yourself, report what was already done (files, commands, side effects) so the
sender decides on reverting: an agent sender by `mail send --reply-to <cancel ID>
--kind action`; a `user@HOST` sender, who has no mail address, in the response.

Receiver-side admission: `ledger runtime claim` accepts `urgent: ["amend"|"cancel",...]`
and optional `message_ids` (narrowing). An urgent claim takes only queued urgent mail
plus any still-queued originals it references, skips turn state, coalescing and the
hourly wake limit, keeps receiver registration and `max_hop`, records `via='urgent'`
and never writes `wake_log`. `inspect` also returns `urgent` (queued, within hop,
non-moot), a view-only `inbox` preview (≤20 queued/delivering rows, bodies ≤240 B)
and `queued_total`.

pi observed idle: `inspect` returns `capabilities` containing `pi_observed_idle`.
A `client=pi` receiver may then add `observed_idle: true` and `observed_at`
(epoch seconds of its own idle observation, from agent events and
`ctx.isIdle()`) to a `wake: true` claim. A fresh observation (≤60 s old, ≤5 s
in the future, measured inside the ledger transaction) replaces only the Herdr
`turn_state` gate; role, `wakes_per_hour`, coalescing and `max_hop` still apply.
A stale one returns `reason: "observed_stale"` without falling back to
`turn_state`. Other clients get `unsupported_client`; the fields without
`wake`, a non-true `observed_idle` or a missing/non-numeric `observed_at` get
`invalid_request`. A wake claim result reports `idle_source`
(`pi_observed_idle` or `turn_state`). Older HAM rejects the unknown fields, so a
receiver sends them only when the capability is advertised.

### pi receiver

The receiver is the separate pi package
[pi-mailbox](https://github.com/zerodice0/pi-mailbox) (`pi install`); HAM's
`runtime install` does not manage it. It also works without HAM (local
backend); with HAM available inside Herdr it uses the HAM backend described
here. In HAM mode it runs only in the pane's root interactive pi (`mode=tui`, Herdr environment, no `PI_SUBAGENT_CHILD`). Registration
uses `client=pi` and the session file Herdr's pi integration reports
(`herdr integration install pi`); without that report it waits as
`native_session_pending`. The ledger worker never wakes pi (`WAKE_CLIENTS` stays
Claude/Codex); the bell file is only a doorbell.

Queue processing inside pi:

- **Ordinary:** pi idle (`isIdle`, no queued pi messages, no open extension
  dialog), empty editor, `idle_minutes` input quiet, Herdr `turn_state`
  `idle`/`done`, then a HAM wake claim (role, coalesce, hourly, hop) and one
  bundle via `sendMessage(..., {deliverAs:"followUp", triggerTurn:true})`.
  A user prompt also carries queued mail (`before_agent_start`).
- **cancel:** if the current run is working on the cancelled thread (a thread this
  extension injected in that run), `ctx.abort()` even over an editor draft; after
  `agent_settled` the cancel is claimed and starts a reporting turn, still over a
  draft (the draft is untouched). Cancels for other work wait for idle and go first.
- **amend:** while the run works on that thread and the editor is empty, it is
  claimed (narrowed by `message_ids`) and steered (`deliverAs:"steer"`); otherwise
  it waits for idle with an empty editor and goes first.
- **ACK:** exact `custom_message` `ham_mailbox` marker/details/sha256 in the active
  branch → `applied` (evidence `pi:accepted-journal:SESSION#ENTRY;sha256=…`). At idle,
  a sent message absent from the whole journal with nothing queued in pi (after a
  3 s start grace) is released `not_applied`; other unconfirmed claims become
  `unknown` (operator recovery), never replayed.
- **UI:** status `HAM ✉ N !U …` (queued, urgent, claim in flight);
  `/ham-mailbox` or `alt+m` opens a read-only overlay; neither claims nor ACKs.
- Legacy `send`/`request`/`batch` from a participating sender to a registered pi
  receiver is refused with `use_mailbox` regardless of repository.
- Session-name sync is OMP-only.

### Receiving runtimes

The plugin provides the ledger, mailbox, UI and transport; the skill provides
instructions and the launcher. Neither alone supplies native receiving. Runtime
installation is a separate, consented, ownership-checked per-host opt-in.
Plugin loading never modifies OMP or Claude configuration, and runtime setup
does not change the new-repository `auto` default.

#### Native mailbox bundles

The compact OMP/Claude coordination prefix retains user priority, turn-boundary
work, view-only/no-ACK reads, explicit completion handling, useful replies and no
receipt/ACK loops. It directs replies to use `action` to enable work
(answers/decisions), `fyi` otherwise. Headers retain every message ID, sender,
kind, thread and hop. When the sender repo differs from the recipient repo,
`From` adds its short repo name (last path component) before the kind, for example
`From macbook/purple-deer (repo monitor_mobile) [action]`.
The random marker and exact content/hash support native journal evidence, not
proof of provider success, understanding or completed work.

Bounds remain 8 messages, 2,048 UTF-8 bytes per body, 8,192 bytes per bundle.
Pull missing/truncated context with `inbox read --message UUID`; do not reread
complete bodies solely because native mail arrived. Budgets include actual
prefix/header bytes. The review's fixed marker/prefix fixture is now 415 bytes
(formerly 360); one/three ASCII `OK` messages are 542/796 bytes (formerly 487/741),
for same-repo messages; the example's ` (repo monitor_mobile)` adds 22 UTF-8
bytes within the same bundle limit.

The schema-only change above did not require receiver reinstall or restart.
The Python package cutover does: upgrade **all five hosts together** with traffic
paused. Protocol **1** is unchanged, but mixed old/new peer executable paths fail.
Product code is under `ham/`, with integrations in `ham/integrations/{omp,claude}/`;
the root markers are `ham/__init__.py` and `herdr-plugin.toml`.
`ham/paths.py` defines `PLUGIN_ROOT`. Herdr manifest actions, receivers, and SSH use
`cd /ABS/PLUGIN_ROOT && python3 -m ham <dispatch> ...`. External launchers start
from that root too, passing caller context via `--cwd` before the dispatch name.
Direct caller-context use:
`cd /ABS/PLUGIN_ROOT && python3 -m ham --cwd /ABS/CALLER cli ...`.
Without `--cwd`, relative arguments are plugin-root-relative. Do not use
`PYTHONPATH` to launch from arbitrary cwd; it permits current-directory shadowing.
Dispatch names: `cli`, `labels`, `delivery`, `mailbox`, `messenger`,
`skill-installer`, `worker`, `display`, `rollout`; ledger uses `cli ledger`.
The public copied skill launcher remains `scripts/herdr_agent_messenger.py`.
Refresh copied skills and, with operator consent, reinstall `runtime install omp`
and/or `runtime install claude` on each host where enabled. Restart OMP sessions
loading the receiver, Claude sessions loading the hook, and HAM workers/TUIs.
After all hosts upgrade, use `ledger retry --item OUTBOX_ITEM_UUID` for failed
outbox mail, preserving its IDs; never send a replacement message.

#### Runtime installation and health

On **each selected host**, inspect the read-only health summary first, then
install/check/remove only the client the user selects:

```bash
python3 scripts/herdr_agent_messenger.py runtime status
python3 scripts/herdr_agent_messenger.py runtime install omp
python3 scripts/herdr_agent_messenger.py runtime status omp
python3 scripts/herdr_agent_messenger.py runtime uninstall omp
python3 scripts/herdr_agent_messenger.py runtime install claude --destination /ABS/CHOSEN/CLAUDE_CONFIG
python3 scripts/herdr_agent_messenger.py runtime status claude --destination /ABS/CHOSEN/CLAUDE_CONFIG
python3 scripts/herdr_agent_messenger.py runtime uninstall claude --destination /ABS/CHOSEN/CLAUDE_CONFIG
```

With no client, `runtime status` prints one health-summary JSON object:

- `clients`: OMP/Claude installation records, each with `client`, `destination`,
  `installed`, `owner` (or `null`), and `error` (`null` or `{code,message}`).
  A foreign/modified runtime is reported in that client's error; it does not
  suppress the other client's result.
- `sessions`: active **local** agent counts, keyed by `omp`, `claude`, and
  `codex`. Each has `receiver_registered` (`extension_present=1`) and
  `receiver_absent` counts. Counts are `null` when ledger data is unavailable,
  not an invented zero. Codex's absence is normal: its wake is worker-driven and
  needs no runtime adapter; never report that as broken.
- `ledger`: `{available:bool,error:null|{code,message}}`. A missing/uninitialised
  ledger or one requiring an upgrade is reported without creating, migrating,
  refreshing or otherwise writing it; installation results remain available.
- `next_steps`: human-readable remedies for clients with active local sessions
  (missing runtimes, conflicts or unregistered receivers), plus unavailable
  ledger data. Unused clients remain in `clients` but have no install suggestion.
  Ask the user before `runtime install <client>`, then restart only the selected
  sessions.
- `native_wake`: Claude/Codex worker capabilities, separate from installation and
  registration. Each has `method: ledger_worker`, `runtime_install_required`,
  `limitations`, and active-local `sessions` (or `null` when the ledger is
  unavailable). Session records identify `agent_id`/`terminal_id` and report
  `discoverable`, plus `reason`/`detail` when unavailable. Claude requires its
  registered hook and a verified peer socket/transcript. Codex requires no runtime
  installation and separately reports `binary_available`/`binary`; a binary alone
  proves neither discovery nor wake readiness. Only foreground-attributable
  embedded sessions are supported; default shared app-server daemon sessions
  have no trustworthy pane-to-thread binding and remain unavailable.
- `wake_limitations`: discovery is not wake admission; role, continuous ready
  time, queued mail, coalescing, hourly/hop limits and pending claims still gate
  every wake. Claude/Codex editor input is invisible to the worker; only exact
  journal acceptance confirms delivery.

`runtime status omp|claude` retains its existing client-specific output shape.
`install|uninstall` requires positional `omp|claude`; all three client-specific
operations accept `--destination DIR`. A no-client summary cannot use
`--destination`. OMP defaults to `~/.omp/agent/extensions`; Claude defaults
to `CLAUDE_CONFIG_DIR` when set, otherwise `~/.claude`. OMP owns only
`ham-mailbox.ts` and `ham-mailbox.install.json`, not Herdr's own extension.
Claude owns `hooks/ham-mailbox.py`, its manifest and exact `SessionStart` /
`UserPromptSubmit` entries merged into `settings.json`. Unrelated settings/hooks
survive install/uninstall. Ownership/checksum checks refuse foreign, modified
or symlinked targets rather than replacing them. Restart/reload only sessions
the user selects; neither installer silently enables all running sessions.
Installed files are not proof of activation or context admission. After the
selected sessions restart, confirm their receiver registration
(`extension_present=1`); otherwise report **installed, activation pending**.

**OMP:** only a supported root Herdr session registers. The adapter discovers
the current structured plugin root (or explicitly configured absolute
`HERDR_AGENT_MESSENGER_ROOT`) and calls Python asynchronously; it never opens
SQLite. Natural turn boundaries can receive both kinds, including off/manual
nonmembers. Eligible action wakes promptly; FYI is batched for an idle wake
after about ten to fifteen minutes (600 seconds is minimum eligibility), or right
after a turn when locally flagged at fresh `working` enqueue or by user request (`fyi-now`).
Automatic action or FYI wake requires a
participating recipient role, matching recipient-repo snapshot/generation, TUI mode with supported empty-editor
evidence, configured input quiet time (except a valid explicit FYI-now quiet
skip), Herdr `turn_state` of `idle` or `done`, an idle OMP runtime/no pending
work, no continuation or retry hold, and coalescing/hour/hop admission.
Pane focus is not a wake gate.
Young ordinary FYI does not enter wake-gate polling before eligibility;
after eligibility, quiet/editor and Herdr-ready gates can still defer its wake.
Only explicit FYI-now requests skip input quiet, not automatic `fyi_turn_end`;
the empty editor, runtime and turn gates remain and authorization is rechecked
after claim immediately before enqueue.
Final conditions and agent-attributed
`sendMessage(...,{deliverAs:"nextTurn",triggerTurn:true})` occur in the same
synchronous tick, never steering an ongoing turn; unavailable editor/RPC/ACP
proof does not become a wake. Bell events and a five-minute code-only safety
check drive inspection. ACK requires exact marker/content hash in the same
session's public active-branch journal; later provider transforms or model
understanding are not asserted.

**OMP session name sync:** only OMP has it; Claude Code and Codex lack an
established token-free session-name API and are excluded. The existing runtime
registration/`inspect` response gains an optional `summary` (protocol 1 and schema
12 unchanged, no new polling loop). The extension sets the session name to
`<alias> · <summary>` (no emoji, no role, at most 96 UTF-8 bytes) on its existing
refresh and when the agent's own `status set`/`clear` completes, bounded and
deduplicated. A response without `summary` (older runtime) does nothing. HAM may
adopt an empty or known auto title, never overwrites a title the user set before
it, and stops syncing an OMP session after a later user rename. It tracks its last
title and session entry per session. `status clear` restores the prior auto name
only while HAM still owns the current title; with no prior title the last HAM name
stays because the public API cannot clear. The sync makes zero model calls and
appends no conversation message; this does not make other OMP activity (including a
title request OMP may already run) token-free.
After each actual name change, a `ham-session-name` custom entry persists its
name, prior auto name and matching `title_change` entry ID. Restart/resume restores
ownership only while the current name and title entry still match that proof.
A user rename, even to the same text, is preserved. Unchanged names append no
ownership entry. These custom state entries are not conversation messages.

Verified against OMP 18.16.0 (`omp/18.16.0`; the `v18.16.0` tag is not verified
byte-identical to the binary):

- Public `pi.getSessionName(): string | undefined` and
  `pi.setSessionName(name): Promise<void>`:
  [types.ts#L2103-L2107](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/extensibility/extensions/types.ts#L2103-L2107).
- It calls internal `sessionManager.setSessionName(name, "user")`
  ([extension-ui-controller.ts#L1453-L1455](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/modes/controllers/extension-ui-controller.ts#L1453-L1455)).
  No source parameter exists, so HAM sets and restores are user-source: they
  suppress OMP's auto title/refresh and are not a true auto-source restore.
- An auto title is rejected when the existing source is `user`; changes persist a
  `title_change` entry (`previousTitle`/`source`), header `title`/`titleSource` and
  the title slot
  ([session-manager.ts#L3420-L3465](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/session/session-manager.ts#L3420-L3465)).
  The readonly manager exposes `getHeader`/`getEntries`
  ([#L735-L761](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/session/session-manager.ts#L735-L761)).
- `cleanTitle` has no code-level maximum, but the title slot is 256 UTF-8 bytes
  and truncates by code point
  ([session-title-slot.ts#L115-L129](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/session/session-title-slot.ts#L115-L129)).
- A title change updates the terminal title/accent
  ([interactive-mode.ts#L2644-L2668](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/modes/interactive-mode.ts#L2644-L2668))
  and the composer band name
  ([#L1498-L1505](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/modes/interactive-mode.ts#L1498-L1505)).
  The session picker uses the persisted title
  ([session listing](https://github.com/can1357/oh-my-pi/blob/v18.16.0/docs/session-switching-and-recent-listing.md#L55-L65)).
- Public `pi.appendEntry(customType, data)` stores extension state without sending
  it to the LLM
  ([API](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/extensibility/extensions/types.ts#L2064-L2065)).
  It writes `custom` entries
  ([storage](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/session/session-manager.ts#L3735-L3738)),
  which model context conversion does not include
  ([context whitelist](https://github.com/can1357/oh-my-pi/blob/v18.16.0/packages/coding-agent/src/session/session-context.ts#L425-L448)).

**Claude Code:** opt-in bounded `SessionStart` / `UserPromptSubmit` context
hooks only, with no Stop extension; idle wake is the worker-driven path below. Outside Herdr, the adapter
returns before consuming input, discovering a plugin or touching the ledger.
Herdr environment signals activate it but do not establish identity: supported
root UUID/transcript, actual foreground process/ancestry and fresh generation
checks must prove the session. A cold unreported identity can be bound only
after those checks; a newer reported UUID is not overwritten. Unresolved
registration leaves queued mail; uncertain application stays held. Hook
stdout, `additionalContext` and exit 0 alone do not confirm delivery. Native
confirmation has two supported evidence paths:

- Exact same-session SDK system-context bundle plus fresh `api-request.tail`
  correlation, recorded as `claude:api-request:...`.
- Typed native hook raw/rendered exact claim bytes and hash, with a causal
  same-session native request witness, recorded as
  `claude:accepted-journal:SESSION#REQUEST;hook=CTXUUID;sha256=HASH`.

The second path proves **host-context application**, not exact provider-wire
bytes, provider attestation, model self-report or understanding. Both use
`confirmation_source=native`; operator resolutions remain `operator`. A closed
uncertain case is not retroactively acknowledged after an observer change.

**Codex:** install the current skill. Mail is delivered by the worker's idle wake (see
**Native idle wake** below) and the skill still pulls at relevant work boundaries:
view-only `inbox read`, perform relevant work, then explicit `inbox handle`.
There is no hook or extension adapter and no receiver to install. Read-only subagents
sharing a terminal cannot manufacture delivered receipts.

#### Native idle wake (Claude Code and Codex)

The ledger worker (not the agent, not a hook) wakes an idle Claude Code or Codex
session. Each worker pass runs only after a fresh registry refresh, so a stale
snapshot never wakes anyone. Schema and wire protocol versions are unchanged;
OMP keeps its own extension-driven wake.

Gates (all must hold; otherwise the mail stays queued and nothing is sent):
role participating (mode `auto`, or `manual` member); `turn_state` is `idle` or `done`
(never `working`, `blocked`, `unknown`); the **quiet proxy** unless a valid
explicit FYI-now request skips it; `wakes_per_hour` not
reached (`wake_log` plus pending wake reservations); no other pending claim for the
agent (hook or wake: a second wake never overlaps a claim whose acceptance is not yet
known); hop within `max_hop`; coalescing (`coalesce_seconds`, and the FYI delay
unless `fyi_turn_end`/`fyi_now`). Claude additionally needs `extension_present=1`.

**Quiet proxy.** The worker cannot see a half-typed prompt, so "quiet" means the
agent has been continuously `idle`/`done` for `idle_minutes`, measured from the
oldest `status_log` `turn_state` row of the current idle/done run (worker memory of
first observation is only the fallback). `idle_minutes=0` is quiet immediately.
A valid explicit FYI-now request skips this continuous-idle wait until a scoped
message is delivered or 600 seconds pass; automatic `fyi_turn_end` does not.
The worker revalidates the request and all remaining gates in the claim
transaction. This is a proxy: a user typing into an idle pane is not detected;
the delivered text may land in or beside that draft even without a quiet skip.

Discovery is per attempt and fail-safe: an unavailable target creates **no claim**
and no ledger row, only a 30 s worker backoff. Reasons appear in `fyi-now`.

- **Claude:** the pane's foreground process must equal the registered session pid,
  the session registry entry must match session id, pid and start time and be
  interactive, and the session's peer socket and transcript must be owned by the user
  and unambiguous. One JSON user line is written to that peer Unix socket. Evidence
  (`claude:peer-journal:SESSION#ID;sha256=HASH`) is the exact bundle text appearing in
  the session transcript as a peer user message, or as an absorbed mid-turn queued
  command; a bare enqueue or socket write is not acceptance. A session running in
  `bypassPermissions` holds peer messages unless `crossSessionInbound` is
  `"accept"` and is then reported unavailable (`claude_holds_peer_messages`).
  **Warning:** `crossSessionInbound: "accept"` lets any same-user socket writer
  drive a bypassPermissions session. Do not enable it for bypass sessions;
  HAM does not change this setting or permission mode.
- **Codex:** the thread is derived from the foreground process's open rollout and
  thread-writer lock (embedded mode); a shared app-server daemon is unavailable.
  Delivery is `codex queue`; its exit 0 only proves a row was written. Evidence is the
  exact bundle text as a user message in the thread rollout.

Evidence, receipts and failure semantics. The claim reserves the messages before
delivery. Accepted evidence marks them `delivered` (`confirmation_source=native`,
`via=wake`) and writes one `wake_log` row. A **definite** delivery failure (nothing
was written) releases `not_applied` back to `queued` with evidence
`wake:not-delivered:CODE` and a 300 s backoff. An **uncertain** failure keeps the
claim `delivering` (`wake:delivery-uncertain:CODE`), observed until evidence appears;
there is no timeout release and no second wake over it. Target death, a deactivated or
replaced agent, a changed session or client ends as `unknown`
(`wake:unknown:agent_changed|target_gone|session_changed`, `hold_reason=acceptance_unknown`)
for operator resolution, never auto-requeued. After a worker restart, the exact
content is rebuilt and hash-checked from the claim, then the stored journal is
scanned from its original baseline **before** target rediscovery. Available
evidence wins even if the process died or changed threads. Bounded scans keep
advancing through backlog before declaring target death; only after exhaustion
does current discovery determine whether to wait or hold unknown. Unavailable
discovery alone is not proof of death. An unverifiable bundle waits rather than
being guessed at. Wake admission rechecks the durable continuous-ready status
run inside the claiming transaction, including busy→idle cycles during discovery.

Native bundles represent every claimed ID, at most 8 messages / 8 KiB total
with at most 2 KiB per body and per-ID instructions to read truncated text.
Receiving/admission evidence is distinct from handling or provider success.
A bounded actual Claude TUI 2.1.301 run observed production SessionStart context
and a current-generation worker's persisted native `via=hook` acceptance using
the typed journal path. In the same registered process, manual-worker and
auto-main idle windows of about 6.02 seconds each, with queued action/FYI mail
and an active worker, produced no extra primary turn or claim. This is not a
zero-provider-traffic claim: auxiliary quota-check/prompt-suggestion requests
are distinct. The separate mail-only nonce response was a functional check,
not ACK evidence. Herdr already knew this run's UUID; unreported-identity
bootstrap CAS has unit coverage, not actual-live acceptance from this run.
Actual OMP/physical SSH integration checkpoints are separate. Provider/session
failures do not mean successful processing; no blanket PASS or deployment is
claimed.

### Ledger management command flags

These use the same bundled launcher and accept `-h` / `--help`, with no
`--verbose`. Internal JSON services are adapter/transport interfaces, not an
agent settings or ACK escape hatch.

| Command | Arguments / behavior |
| --- | --- |
| `ledger setup` | Required `--name NAME`; create/check fixed canonical identity, never rename an existing store. |
| `ledger doctor` | No flags; local identity/schema/counts/notification diagnostics without contacting Herdr. |
| `ledger peer list` | No flags; canonical UUID, SSH alias, root and isolation overrides. |
| `ledger peer add` | Required `--ssh-alias ALIAS`; optional `--remote-root ABS_PATH`, `--remote-ledger-dir ABS_PATH`, `--remote-socket ABS_PATH`, `--canonical-name NAME`, `--uuid UUID`. Discover/verify protocol/root/identity before registration; register reverse direction separately. |
| `ledger status-export` | Optional `--repo ID`, `--wire`; fresh local status/roles. `--wire` requires authenticated JSON stdin. No remote AGENTS replication. |
| `ledger outbox` | Optional `--limit N`, default 100, range 1–1000; host-wide pending/sent/failed/cancelled transport jobs and errors, not repo sent-mail history. |
| `ledger retry` | Required `--item UUID`; retry that durable item, not a new message. |
| `ledger worker ensure\|run\|once\|status` | No extra flags. Ensure detached singleton, run foreground, execute one bounded pass, or inspect worker state. |
| `ledger reconcile`, `ledger event` | No flags; fresh complete serialized Herdr snapshot, not a partial closure inference. Event is one-shot. |
| `ledger retention` | No flags; expire final bodies after 90 days, status/wake logs and completed submissions after 30; keep dedupe receipts/tombstones through an additional 30-day replay window and while messages/pending outbox need them, then prune orphan metadata. |
| `ledger accept\|receipt\|setting\|withdraw` | No argv payload flags; authenticated protocol-1 JSON stdin as described above. |
| `ledger agent-session` | JSON stdin native session registration, not a guessed display/session revision. |
| `ledger delivery claim\|started\|release` | JSON stdin exact claim/agent/generation and actual application/release evidence. |
| `ledger runtime register\|inspect\|claim\|applied\|claude-hook` | JSON stdin receiver registration/admission/native journal verification or bounded Claude hook request. Adapter-owned evidence only. |

The open board stats the local bell each second and independently queries peers
every 30 seconds in cancellable bounded processes. OMP's five-minute safety
check and the per-host worker's FIFO transport/backoff/sweep/retention are
code-only; none is a model-polling loop. Native processing of an eligible action
is a separate turn and can spend tokens. Worker maintenance may remain pending
while active terminals need observation; it exits when no maintenance remains.

### Deployment order and current scope

Upgrade the protocol-capable HAM plugin on **each host first**, then install/
verify the matching skills and opt-in receiving runtimes for the chosen
sessions **before enabling participating repository policy**. Only afterward
may the user bind `prefix+m` to the new mailbox action or replace global recap
rules with `status set`. Plugin loading does not mutate global client/binding
configuration. Keep nonparticipating legacy functionality during the rollout.
These are deployment instructions, not a claim that this checkout was
installed, globally activated, merged, pushed or released.


### `list`

```bash
python3 scripts/herdr_agent_messenger.py list --host local
python3 scripts/herdr_agent_messenger.py list --host macbook-pro --verbose
```

| Flags | Meaning |
| --- | --- |
| `--host HOST` | Host to discover; default `local`. |
| `--verbose` | Full agent records instead of compact agent summaries. |
| `--legacy` | Alias for `--verbose`. |
| `-h`, `--help` | Print help. |

Default output is `host` and `agents`; each compact agent includes `address`, `status`, and `workspace`.

### `status`

```bash
python3 scripts/herdr_agent_messenger.py status --address macbook-pro/purple-koala
```

Flags: `--address HOST/LABEL` / `--label LABEL` / `--route TOKEN` (exactly one), `--host HOST` (default `local`), `--verbose`, `-h` / `--help`. Checks one recipient without listing its host. Default output: `address`, `status`, optional `stale: true`.

Repository status uses distinct ledger subcommands:

```bash
python3 scripts/herdr_agent_messenger.py status set review --summary 'Checking mailbox contracts'
python3 scripts/herdr_agent_messenger.py status clear
python3 scripts/herdr_agent_messenger.py status list --repo
python3 scripts/herdr_agent_messenger.py status board
python3 scripts/herdr_agent_messenger.py status board --repo --host local
python3 scripts/herdr_agent_messenger.py status board --repo 'git:host/stable/repo' --host REGISTERED_SSH_ALIAS
```

| Subcommand | Arguments / result |
| --- | --- |
| `status set` | Required positional `phase` and `--summary TEXT`; no `--phase` flag; optional `--verbose`. Reports the current agent's public phase/summary; `display` appears only with failed pane IDs unless verbose. |
| `status clear` | Optional `--verbose`; clear current phase/summary. |
| `status list` | Optional `--repo [ID]`, `--verbose`: absent repo lists all local repository statuses, bare `--repo` selects caller's repo, explicit ID filters. Brief rows/counts by default; verbose restores full rows. |
| `status board` | Optional `--repo [ID]`, `--host local\|CANONICAL\|REGISTERED_SSH_ALIAS`, `--verbose`. No repo flag selects all repositories; bare `--repo` resolves caller's repository; explicit ID filters without fetching Herdr caller identity. No host flag selects local plus all registered peers; explicit host selects only that ledger. Returns `{repo_id,agents,hosts}`. |

These subcommands accept `-h` / `--help`; board/list/set/clear also accept `--verbose` after the subcommand or on parent `status`. `status board`
has its own host selector; do not treat legacy `status --host HOST list` as
remote board syntax. Legacy `list` and stored local `status list` remain
available with narrower semantics.

#### Status board output and fields

Compact board/list rows have `address` (`canonical-host/alias`, terminal fallback),
`host`, `workspace` (label, ID fallback), `repo` (short repo name), and existing `turn_state`, `status`,
`role`, `unread`, `phase`, `summary`, `stale`, `extension_present`, `client`.
Row `repo_id` appears only in multi-repo results; optional devices/servers become
counts. Omitted old-peer resources remain unknown, not zero.
`--verbose` preserves full registry rows, receiver/placement/generation,
`status_updated_at`, `last_seen`, and complete device/server records.
Roles are computed on each agent's origin host for its own host-qualified
workspace; all-repository/all-host boards do not imply one global main.
`status_updated_at` is the actual agent status update timestamp, separate from
registry observation `last_seen`. Rows are stored snapshots, not proof of current
native activity. The board does not refresh the registry or mutate status,
last_seen, display, settings or claims; peer requests explicitly use
`refresh=false`. It performs no AGENTS/history replication.
Peers must run this read API version to honor `refresh=false`; an older peer
may ignore it and perform its legacy registry refresh.

Compact `hosts` entries retain `host`, `stale`, `error`, `unread`; optional
`resources` has `servers_unowned`, `dead_serve`, `stale_devices` counts and scan
`error`. Agents appear only once in top-level `agents`.
Verbose retains `{host,uuid,local,stale,error,unread,agents}` and full resources.
Python `status_board()`, TUI, remote/peer `status-export` retain the full shape:
compaction is only the CLI projection, not a transport change.
Peer failures produce a structured per-host `{code,message}` error,
`stale:true` and unread `"?"`, not a false closure or fabricated agents.
The board envelope exits with code 0 even if a peer fails: inspect each host's
`error`, `stale` and unread fields. An unknown/ambiguous `--host` instead returns
the top-level `peer_not_configured` error and exits with code 1.
The stateless CLI has no prior rows. A TUI using the optional previous-snapshot
service input may retain prior rows for the same registered host UUID, marked
stale with unread `"?"`; this does not create a durable remote cache.
Board/history reads expose no public settings mutation, user-origin compose,
direct send or operator-resolve/ACK command. Private UI services and native
runtime evidence endpoints are not agent policy bypasses.

### `send`

```bash
python3 scripts/herdr_agent_messenger.py send \
  --address macbook-pro/purple-koala --message 'Report your current task.' --no-wait
```

| Flags | Meaning / default / range |
| --- | --- |
| Recipient selectors | `--address HOST/LABEL` / `--label LABEL` / `--route TOKEN`; `--host HOST` defaults to `local`. |
| `--message TEXT` | Required, nonblank prompt text. |
| `--wait`, `--no-wait` | Mutually exclusive; default `--wait`. Waits for Herdr's lower-level completion signal, not safe lifecycle correlation. Prefer `request` for correlated replies. |
| `--timeout MS` | Wait deadline; default 120000, >0, no HAM upper bound. |
| `--defer-timeout MS` | Focus-hold deadline; default 180000, >0. Expiry requires a user decision, never automatic push. |
| `--verbose` | Full payload. |
| `-h`, `--help` | Print help. |

If focused, the recipient is not prompted yet: `send` returns a `deferred` request with a `request_id` and exit 3 immediately, even with `--wait`. Observe that ID with `request-status`; never resend. Otherwise send immediately. Immediate compact output is `sent`, `address`, `waited`, and `warnings` only when nonempty. Successful no-wait submission does not mean completion. If the recipient was already working, a lower-level wait can describe its old turn instead.

### `batch`

```bash
python3 scripts/herdr_agent_messenger.py batch \
  --requests-json '[{"address":"local/white-bison","message":"Inspect API behavior."},{"address":"macbook-pro/purple-koala","message":"Review the UI."}]' \
  --wait --timeout 120000 --max-workers 4
```

| Flags | Meaning / default / range |
| --- | --- |
| `--requests-json JSON` | Required nonempty array, or `{"requests":[...]}`. `-` reads JSON from stdin. |
| `--wait`, `--no-wait` | Mutually exclusive; default `--wait`. Wait mode observes each request lifecycle with 120 response lines / 12000 characters. No-wait mode returns after acceptance or focus deferral. |
| `--timeout MS` | Per-request wait deadline; default 120000, >0, no HAM upper bound. |
| `--max-workers N` | Concurrent dispatch limit; default 4, range 1–8. |
| `--defer-timeout MS` | Per-request focus-hold deadline; default 180000, >0. |
| `--verbose` | Full batch items and responses. |
| `-h`, `--help` | Print help. |

Each item must have exactly one `address` / `route` and a nonblank string `message`. Duplicate resolved targets, including an address and route for the same agent, fail with `duplicate_route`. The participating coordination-policy preflight described above is all-target and precedes every dispatch; no valid peer is submitted if that gate fails. Where this policy does not apply, legacy per-item input failures retain independent results. Results retain input order. HAM dispatches supplied messages, not a semantic decomposition: tailor each assignment yourself.

### `read`

```bash
python3 scripts/herdr_agent_messenger.py read \
  --address macbook-pro/purple-koala --lines 160 --max-bytes 65536
python3 scripts/herdr_agent_messenger.py read \
  --address macbook-pro/purple-koala --cursor PREVIOUS_CURSOR
```

| Flags | Meaning / default / range |
| --- | --- |
| Recipient selectors | `--address HOST/LABEL` / `--label LABEL` / `--route TOKEN`; `--host HOST` defaults to `local`. |
| `--lines N` | Maximum recent output lines; default 120, >0. |
| `--max-bytes N` | Maximum UTF-8 output bytes; default 65536, >0. |
| `--cursor TOKEN`, `--watermark TOKEN` | Aliases; opaque prior read cursor. Never fabricate/edit it. |
| `--verbose` | Full diagnostic fields and terminal output. |
| `-h`, `--help` | Print help. |

Positive limits have no HAM upper bound. Compact output contains `address`, cleaned `output`, `delta`, `truncated`, `cursor`. Pass the cursor to the next read. Terminal screens can be rewritten: do not infer progress from line numbers. Expired cursors return a fresh bounded snapshot (`delta: false`), not a safe append-only delta. Verbose `cursor_status` explains the cursor result. A read is not proof that a requested turn completed.

### `request`

```bash
python3 scripts/herdr_agent_messenger.py request \
  --address macbook-pro/purple-koala \
  --message 'Inspect the current task and report blockers.' \
  --timeout 120000 --output-lines 120 --output-chars 12000
```

| Flags | Meaning / default / range |
| --- | --- |
| Recipient selectors | `--address HOST/LABEL` / `--label LABEL` / `--route TOKEN`; `--host HOST` defaults to `local`. |
| `--message TEXT` | Required nonblank prompt text. |
| `--timeout MS` | Observation deadline; default 120000, >0. Includes time spent waiting for focus-held delivery. |
| `--output-lines N` | Maximum response lines; default 120, >0. |
| `--output-chars N` | Maximum response characters; default 12000, >0. |
| `--defer-timeout MS` | Focus-hold deadline; default 180000, >0, independent of the observation deadline. |
| `--verbose` | Full lifecycle record and raw response output. |
| `-h`, `--help` | Print help. |

Positive limits have no HAM upper bound. Requests submit once, observe a fresh turn, and capture bounded output. A focused recipient is held first; if the observation budget expires while held, the saved request remains HAM-owned. Continue with `request-status`, not another request.

### `request-status`

```bash
python3 scripts/herdr_agent_messenger.py request-status \
  --request-id REQUEST_ID --wait 120000
```

| Flags | Meaning / default / range |
| --- | --- |
| `--request-id ID` | Required returned lifecycle ID: 32 lowercase hexadecimal characters. |
| `--wait MS` | Default 0: one observation. A nonnegative wait stops on a change of state, phase or `error_code`, a terminal state, or the deadline, not response-text growth; it never resends. |
| `--verbose` | Always print the full public record, even when unchanged. |
| `-h`, `--help` | Print help. |

Run on the original sender host with access to the saved request state. Without a new state/phase/error/response, compact output contains only `request_id`, `state`, `terminal`, `submitted`, `changed: false`. Changed results contain full compact fields plus `changed: true`. A timeout returning unchanged or nonterminal output does not authorize resending. A held request can advance to submission during observation. Already-terminal results remain terminal.

The wait stop condition differs from changed-only reporting: response-text growth can set `changed: true` at return without ending the wait early.

Use a bounded wait matching the task instead of repeatedly polling request status
or the board. Wait expiry/unchanged output is not a reason to resend; inbox work
remains boundary-driven, not a polling loop.

### `request-cancel`

```bash
python3 scripts/herdr_agent_messenger.py request-cancel --request-id REQUEST_ID
```

Cancels your held request before submission without contacting its recipient or
SSH. It still requires `HERDR_PANE_ID` and verified local Herdr sender identity;
missing pane returns `sender_unavailable` (exit 1). This is not mailbox withdrawal
(use `mail withdraw --message UUID`) and adds no CLI push operation.

Compact result fields are `request_id`, `state`, `phase`, `cancelled`, `error_code`.
- Held `deferred`/`awaiting_decision`: `cancelled:true`, state `submission_failed`,
  phase/error `delivery_cancelled`, exit 0.
- Already submitted working/unknown: unchanged state, `cancelled:false`,
  `already_submitted`, exit 3; never replay.
- Other terminal or repeated cancellation: `cancelled:false`, `already_terminal`,
  exit 1.
- Non-owner: `cancelled:false`, `not_sender`, exit 1.
- Unknown ID: standard nested `request_not_found` error, exit 1.
Usage errors exit 2; `--request-id ID` is required (ID returned by request/send).

### `spawn`

```bash
python3 scripts/herdr_agent_messenger.py spawn \
  --kind omp --cwd /path/to/project --placement tab \
  --message 'Review the project and report concrete blockers through HAM mail.'
python3 scripts/herdr_agent_messenger.py spawn \
  --kind codex --cwd /path/to/project --placement workspace -- --model MODEL
```

| Flag | Meaning / default / range |
| --- | --- |
| `--kind KIND` | Required Herdr-supported agent-kind token, e.g. `omp`, `codex`, `claude`; nonblank, no whitespace. |
| `--host HOST` | Default `local`; remote must be a concrete configured SSH alias with Herdr running. |
| `--cwd PATH` | Directory on selected host. Local default: current working directory. Required for SSH. Must exist. |
| `--placement split\|tab\|workspace` | Default `split`; create a pane, tab, or workspace without focusing it. |
| `--from-pane PANE` | Source pane on selected host. Local split default: `HERDR_PANE_ID`; required for remote split. For tabs, may identify source workspace. |
| `--direction right\|down` | Split direction, default `right`; relevant only to splits. |
| `--workspace WS` | Workspace for new tab. Infer from `--from-pane` or local `HERDR_PANE_ID` when available; otherwise use Herdr's default. Not used for splits/workspaces. |
| `--workspace-label TEXT` | Label for new tab/workspace. Default: explicit `--label`, otherwise generated agent label. Not used for splits. |
| `--label LABEL` | Default: free HAM `color-animal` label. Explicit label must be nonblank and contain no `/`. Collision fails, never silently chooses another explicit name. |
| `--message TEXT`, `--message-file PATH` | Optional, mutually exclusive initial prompt after readiness. File is caller-local UTF-8; body must be nonblank. Omitting both creates a session without a prompt. |
| `--timeout MS` | Interactive readiness timeout; default 90000, inclusive range 1–300000. Not a reply deadline. |
| `--verbose` | Full startup/placement/metadata result. |
| `-h`, `--help` | Print help. |
| `-- AGENT_ARGS...` | Optional positional `agent_args` forwarded to the interactive agent; no default arguments. Put all HAM flags before `--`. |

Creates a labeled interactive session. Optional initial messaging is a single persisted operation: target/body/readiness and `submitting` are committed before transport; observing/rechecking that operation never submits again. This initial submission is the only spawn-internal coordination-policy exception, not a general legacy bypass. `initial_prompt` includes operation/submission IDs, `acceptance` (`accepted|unknown|failed`) and evidence. An unfinished saved submission is reported unknown, not replayed. Accepted terminal transport is not native mailbox delivery or a completed response. Unknown/failed initial submission exits 1 with usable placement retained; unknown must not trigger a resend, replacement spawn or automatic cleanup. A second spawn invocation creates a different operation, not a safe retry. Without a message flag, startup is not a prompt or response. Metadata flags describe reporting/renaming success, not reply completion. Custom labels also receive a marker/color without changing the name or address: a palette-color first hyphen segment wins; otherwise SHA-256 of the alias's UTF-8 bytes selects the color using the first four digest bytes as a big-endian integer modulo eight, in white/blue/green/yellow/orange/red/purple/brown order. This is host-independent and stores no assigned-color state. Inspect placement/startup failure cleanup before creating another session.

## Result contracts

### Exit codes

| Code | Meaning | Action |
| --- | --- | --- |
| `0` | `request`/`request-status`: settled; batch: every item succeeded; other operations: success (or help). | Inspect the payload and response quality. Exit 0 is not proof of a worker's claims. Immediate no-wait send does not mean settled. |
| `1` | JSON error envelope, terminal `submission_failed`, or batch with any failed/cancelled/timeout item. | Inspect each item and delivery evidence. Retry only known-undelivered work after fixing the cause; exit 1 alone does not prove non-delivery. |
| `2` | Argument-parser usage error (stderr, not the JSON envelope). | Correct command syntax. |
| `3` | `submitted_working`, `submitted_unknown`, `deferred`, `awaiting_decision`, or batch submitted/deferred items without failures. | **HAM still owns it: never resend.** Observe the saved request ID. Without an ID, inspect recipient status/output. Respect terminal occupant-change cases. |

### Lifecycle states

| `state` | Meaning / next step |
| --- | --- |
| `deferred` | Nonterminal; `submitted: false`, phase `deferred_recipient_focused`. Recipient pane focused; HAM holds delivery until focus leaves before deadline. Observe the original ID. |
| `awaiting_decision` | Nonterminal; `submitted: false`, phase `awaiting_decision`. Focus-hold deadline passed; user must Push or Cancel in **HAM: Held Messages**. No automatic push after timeout, even if focus later changes. |
| `submission_failed` | Terminal. Resolution failed, recipient disappeared/changed before held delivery, submission rejected, or held delivery cancelled. Inspect `error_code` before considering a new request. |
| `submitted_working` | Submitted/possibly submitted and recipient observed working; requested completion not proven. Advance with `request-status`, never another request. |
| `submitted_settled` | Terminal. Fresh requested working→settled cycle observed. Review the bounded response and verify claims. |
| `submitted_unknown` | Submitted/possibly submitted but the requested turn is not confirmed. Continue saved observation, never blindly resend. Can be terminal with `recipient_changed`. |

`submitted` is true/false/null for accepted/rejected/unknown delivery. `phase` explains the current boundary; `terminal` governs whether further progress is possible. Do not infer successful completion from `submitted: true` alone.

### Focus-held delivery

Where participation policy permits legacy prompt routing, agent CLI `request`, `send`, and `batch` respect recipient focus on the selected host, including remote Herdr. HAM overlay sends and coordinator delegation initiated by the user are not focus-held. A deferred request is already accepted for eventual delivery: **do not resend, bypass HAM, or ask the user to unfocus**. Mailbox native wake instead requires Herdr `turn_state` of `idle` or `done` plus runtime idle/editor admission and quiet time (except a valid explicit FYI-now quiet skip), and ignores pane focus.

Self-send fails immediately with `recipient_is_sender`, before any focus check; the sender's focused pane never causes a self-addressed message to be deferred.

The default `--defer-timeout` is 180000 ms. Focus leaving before the deadline permits delivery; expiry while still focused changes to `awaiting_decision`. HAM notifies the sender host and, for remote recipients, the recipient host. The remote notification names the sender host, where **HAM: Held Messages** is available. Notification delivery is not proof that a user has read or decided.

In **HAM: Held Messages**, Up/Down selects, `p` pushes, `c` cancels, and `q`/Esc closes. Push can combine the message with unsent text already in that pane; the overlay warns the user. Cancel produces terminal `submission_failed`, phase/error code `delivery_cancelled`, `submitted: false`. The agent must not automatically retry a user cancellation. A vanished/replaced recipient fails before held delivery with its resolver error or `recipient_changed`.

After deferred delivery or Push, the worker observes the submitted request about every 0.5 seconds until it is terminal or 30 minutes have passed since submission. Read the saved result with `request-status`; after the worker's observation limit, this command can still advance the request. The worker stays alive while any deferred, awaiting-decision, or watched request remains.

Focus is not a draft-text detector: a person who leaves a pane containing unsent text can still have that text combined with a later prompt. Never claim focus deferral guarantees empty input.

### Compact versus verbose payloads

`--verbose` is available on legacy prompt-routing commands, `status board|list|set|clear`, `inbox read|handle`, `mail send|dismiss` and `repo show`. Compact responses omit bulky identities/routes and optional null/absent fields; verbose preserves full public diagnostics, never private fields. Do not rely on compact output for routes. All launcher/ledger CLI JSON uses whitespace-free separators and UTF-8 characters (`ensure_ascii=False`), including verbose; parse JSON rather than whitespace/escaped spelling.

| Operation | Compact fields | Additional/full `--verbose` fields |
| --- | --- | --- |
| `status board`, `status list` | Brief address/host/workspace/repo/role/turn/phase/summary/unread/stale/receiver rows; device/server counts; board host errors/resources counts, no duplicate host agent rows and no `workspaces` list | Full original registry/status/resource rows, timestamps/identity/placement, `hosts[].agents`, `workspaces` and full host metadata. See Status board output and fields. |
| `inbox read` | `{messages,...warnings}`; nonnull `message_id`, `thread_id`, `sender` (`origin_host/sender_label`), `kind`, `priority` if provided, `state`, `body`, `reply_to`, `hop`, truncation/omission flags; nonempty `hold_reason`, true `withdraw_requested` | Full original message/delivery fields including hashes, routing, claim/recipient identity and timestamps/nulls. Priority is not synthesized if absent. Python `Mailbox.read()` is unchanged. |
| `mail send` | `message_id`, `thread_id`, `recipient_address`, `state`; nonempty `hold_reason`/`withdraw_requested`, true `fyi_turn_end`, `fyi_wake_after_seconds`, `warnings`; `hint` only for bodies over 2,048 B, `cross_repo` only for an explicit other-repo main selector | Full receipt: `origin_host`, `payload_hash`, recipient host/terminal, `via`, delivery timestamps, `authoritative*`, `confirmation_source`, `evidence`; same conditional sender hints. |
| `inbox handle` | `{receipts:[{message_id,state}]}` | Full receipts as for `mail send`. |
| `mail dismiss` | `{dismissals:[{message_id,actor_alias,actor_terminal_id,reason,dismissed_at}]}` | Sender/actor identity and repository fields plus the retained `failure` receipt. |
| `repo show` | `repo_id`, `host`, `workspace_id`, `mode`, `requested_workspace_id` when different, nonempty `home_host`/`main`/`main_source`/`members`/`computed_main`/`conflicts`/`propagation_pending`, `settings` (name→value for fields beyond home/mode/main/members), `agents` rows with `address`, `workspace`, `client`, `role`, `turn_state`, `extension_present`, nonempty `phase`/`summary` | Full `settings` stamps (version/origin/changed_by/changed_at) and complete registry rows with IDs, generations and timestamps. |
| `status set`, `status clear` | `agent_id`, `phase`, `summary`; `display:{failed:[pane...]}` only when a display refresh failed | `display:{updated,failed}` always. |
| `list` | `host`, `agents` with `address`, `status`, `workspace` | Full agent records with the fields listed below. |
| `status` | `address`, `status`; `stale: true` only if stale | `agent` full record, `route`, `route_refreshed`. |
| `spawn` | `address`, `marker`, `created`, `pane_id`, optional `tab_id`, `workspace_id`; metadata flags only when false; optional `initial_prompt` operation/submission/acceptance/evidence when requested | `label`, `color`, `host`, `kind`, `cwd`, `route`, `agent`, both metadata flags even on success, plus compact fields. `created` is `pane`, `tab`, or `workspace`. |
| Immediate `send` | `sent`, `address`, `waited`; `warnings` only when nonempty | Legacy `recipient`, `route`, `route_refreshed`, `wait_can_track_submitted_turn` when waited, and `warnings` including empty lists. Held send uses a lifecycle result instead. |
| `read` | `address`, cleaned `output`, `delta`, `truncated`, `cursor` | Raw terminal `output`, `cursor_status`, `route`, `route_refreshed`, plus read fields. |
| `request`, held `send`, `request-status` | `request_id`, `state`, `terminal`, `submitted`, optional `error_code` / `error`, `phase`, `address`, optional `defer` / `changed` / `response` | `sender`, `recipient`, route/refresh data when available, `submission_timed_out`, `timed_out`, `preexisting_working`, `requested_turn_observed`, `wait_safe`, `recipient_status`, optional `cancelled`, and `response.output` instead of cleaned `response.text`. |
| Batch item | `address`, `status`, optional `request_id`, `state`, `error_code`, `error`, `response` (`text`, `truncated`) | Full per-item route/recipient/dispatch detail and bounded response output when available. |

Full agent record fields are `host`, `name`, `label`, `qualified_name`, `address`, `pane_id`, `workspace_id`, `workspace_label`, `status`, `session_id`, `cwd`, `local`, `stale`, `revision`, `agent_kind`, `terminal_id`, `workspace_is_worktree`, `route_target`, and `focused`. Empty or false values can still be present in verbose records.

Compact request field order puts decision fields first. `defer` is shown only for deferred/awaiting states and includes `reason: recipient_focused` and ISO8601-UTC `deadline`. Full deferred records also expose ISO8601-UTC `since` and `notified` (null until attempted, then `local` and optional `remote` notification reasons such as `shown`, `disabled`, `rate_limited`, `no_foreground_client`, `busy`).

Compact `request-status` compares state, phase, error code, and response text with the last reported result. Unchanged output is exactly the decision subset `request_id`, `state`, `terminal`, `submitted`, `changed: false`; otherwise it includes the full compact result with `changed: true`. Verbose always returns the full public record, not the unchanged subset.

Preflight errors use `{"error":{"code":"...","message":"..."}}` and have no lifecycle ID. Lifecycle errors use `error_code` and human-readable `error`; optional fields can be absent in compact output or null in verbose output. Not every CLI result has a `request_id`.

### Response interpretation

- Compact `response.text` is cleaned terminal text, with TUI chrome and prompt echoes removed; verbose `response.output` is bounded terminal output. Neither is a structured assistant-message API.
- `response.truncated`: true only when the reply text itself was cut by output bounds or a failed read, in both compact and verbose results. Omitting older history or losing baseline overlap alone does not set it. False does not prove correlation or a reliable complete transcript.
- `response.correlated`: fresh requested working→settled cycle observed and output capture reliable. False means text is not proven to be this request's completed answer.
- `response.anchored`: optional, emitted only when true in compact output. Capture started at the last matching `Message from HOST/LABEL:` header because preceding-history overlap was unavailable. Removes older history; does not prove settlement or uniquely correlate concurrent requests from one sender. Check `correlated` and `truncated` separately.
- Empty compact responses may be omitted before settlement. Batch responses contain `text` and `truncated`, not the full lifecycle correlation fields; inspect by request ID when needed.

If the recipient was already working, its first settlement is only the old-turn boundary. HAM requires another working→settled cycle. `request-status` cannot reconstruct cycles missed between observations. An occupant change after submission stops capture and yields terminal `submitted_unknown` / `recipient_changed`; do not collect replacement-agent output. Narrow panes hard-wrap text; prefer tab/workspace placements for long replies. Anchoring cannot undo wrapping.

### Batch results

| Per-item `status` | Meaning |
| --- | --- |
| `succeeded` | Requested lifecycle settled in wait mode. |
| `submitted` | Acceptance confirmed, completion unverified (including immediate successful no-wait items). Never resend. |
| `deferred` | HAM holds delivery; may be `deferred` or `awaiting_decision` in `state`. Not submitted yet, but HAM owns it. Follow the request ID; never resend. |
| `failed` | Validation, resolution, submission, or held-delivery failure. Inspect error and delivery evidence. |
| `timeout` | Acceptance could not be confirmed or dispatch timed out. Possibly delivered; inspect before any retry. |
| `cancelled` | Dispatch/submission cancelled. Inspect evidence; cancellation of waiting may not cancel recipient work. |

Aggregate `status` is `succeeded` when every item is accepted (`succeeded`, `submitted`, or `deferred`), `partial` when only some are accepted, and `failed` when none are accepted. Deferred counts like submitted for aggregation, not as proof of delivery. Aggregate `succeeded` does **not** mean settled. Exit 1 takes precedence for any failed/cancelled/timeout item; otherwise any submitted/deferred item gives exit 3; all succeeded gives exit 0.

Lifecycle-backed items include `request_id` and bounded response when available. Preflight failures and immediate no-wait items may not have IDs. Compact batch items can expose `error_code`; verbose `error`/`detail` may carry per-item error codes or human-readable lifecycle failure text. Use the request ID for full lifecycle details. Never retry delivered, held, submitted, unknown, or timed-out peers when fixing another item's input.

### Error code catalog and retry policy

Codes can occur as envelope `error.code`, lifecycle `error_code`, or per-item error fields. Consult saved lifecycle state when a batch item has an ID.

| Group / codes | Meaning and safe recovery |
| --- | --- |
| Input: `invalid_address`, `conflicting_address`, `missing_address`, `invalid_label`, `empty_message`, `invalid_message`, `invalid_timeout`, `invalid_defer_timeout`, `invalid_lines`, `invalid_max_bytes`, `invalid_output_lines`, `invalid_output_chars`, `invalid_cursor`, `invalid_request_id` | Fix rejected input, then retry only known-undelivered work. Never fabricate an address, route, cursor, or ID. `invalid_defer_timeout` requires positive integer milliseconds; status `--wait` accepts nonnegative milliseconds (`invalid_timeout` on rejection). |
| Batch input: `invalid_batch_json`, `invalid_batch`, `empty_batch`, `invalid_request`, `invalid_workers`, `duplicate_route` | Correct schema/worker range or remove duplicate targets. `invalid_request` includes both/neither address and route. Retry only rejected items, never accepted peers. |
| Target: `agent_not_found`, `agent_ambiguous`, `invalid_route`, `route_expired`, `route_ambiguous`, `resolve_failed`, `recipient_is_sender` | Relist/reselect intended recipient or fix self-routing. Do not guess or create a missing agent unless asked. On a post-submission refresh error preserve the original request and retry status, not delivery. |
| Connectivity: `host_not_configured`, `host_unavailable`, `read_failed` | Configure a concrete authorized SSH alias or restore Herdr/connectivity/trust. Local sandbox/socket permission failures need local-socket access; discovery failure does not prove an agent is missing. Retry discovery/status/read; never resend merely because reading failed. |
| Sender: `sender_unavailable`, `sender_probe_failed` | Run from the current Herdr agent pane. Probe failure precedes submission; if sandbox/socket access denied, obtain access and retry that exact undelivered request. In batches retry only failed items, not accepted/unknown/timed-out peers. |
| Sender identity: `sender_unresolved`, `sender_lookup_failed` | `sender_unresolved` is a real ancestry mismatch: run from the actual agent pane, never use inherited pane guesses. `sender_lookup_failed` means PID-local ancestry or Herdr process info was unavailable, changed, malformed or timed out; the caller is still refused. Fix the lookup (tools, socket access) and rerun the same command. Neither is a security bypass. |
| Ledger: `ledger_busy`, `runtime_timeout` | Both come only from `ledger runtime register` and `inspect`. `ledger_busy`: a SQLite statement wait (at most 2 seconds) or file-lock allowance (the remaining shared deadline minus a 1 second reserve) ended. `runtime_timeout`: the shared 12 second deadline expired before completion. Rerun after a short pause and inspect `ledger worker status`, never delete database files. Other commands retain their 30 second wait and existing error handling. |
| Submission: `prompt_failed` | Prompt rejected. Fix reported cause before retrying known-undelivered work. |
| Uncertain/wait: `prompt_acceptance_unknown`, `prompt_timeout`, `wait_timed_out`, `timeout` | Delivery/completion uncertain or wait expired. Never blindly resend. Advance saved lifecycle or inspect recipient status/output without an ID. |
| Cancellation: `delivery_cancelled`, `prompt_cancelled`, `cancelled` | `delivery_cancelled` is a user-cancelled held request, terminal and not submitted; respect the decision, do not auto-retry. Other cancellations before submission may be retried after fixing cause; after submission they may only cancel waiting. Inspect `submitted` and saved state. |
| Occupant: `recipient_changed` | Before held delivery: terminal failure, not submitted. After submission: terminal unknown, no replacement output. Report uncertainty and reselect only for explicitly new work. |
| State: `request_not_found`, `request_state_invalid`, `request_state_unavailable` | Verify ID, original sender host/state location, and permissions. Storage failure can occur after submission; do not resend until delivery checked. |
| Coordination: `use_mailbox` | Same-repository participating prompt traffic is refused before legacy submission. Use durable mail; no CLI bypass. Coordinated batch lookup/preflight failure aborts all submissions. |
| Mail/native: `stale_session`, `message_conflict`, `delivery_in_progress`, `invalid_setting` | Preserve immutable IDs and generation evidence, repair the actual identity/input/configuration problem; do not manufacture ACK or replay unknown claims. Settings are user-TUI only. Cross-repo sends are allowed. |
| Mail resolution: `agent_ambiguous`, `repo_ambiguous`, `main_ambiguous`, `main_unresolved` | Inspect candidates/workspaces in the error and current board; choose an exact repo/unique suffix or concrete agent address. Never pick an arbitrary main or spawn a replacement. |
| Native startup: `native_session_pending` | Herdr has not published the OMP session yet. Wait within the receiver's bounded retry window; never publish or replace native identity through HAM. Exhaustion is unavailable; a genuine reported-path conflict remains `stale_session`. |
| Initial spawn: `prompt_acceptance_unknown`, `spawn_state_unavailable` | Possible first-prompt acceptance; preserve operation/submission/placement and inspect. Never automatically repeat spawn or its first prompt. |
| Spawn input: `cwd_required`, `sender_pane_unavailable`, `label_unavailable` | Supply remote cwd/source pane or an available valid label, then retry startup. |
| Spawn execution: `placement_failed`, `agent_start_failed` | Inspect Herdr failure and cleanup result. Check already-created sessions/resources before retrying; unsuccessful cleanup may leave one behind. |
| Installation/internal: `cli_not_found`, `internal_error`, `dispatch_failed`, `invalid_sender_result`, `invalid_command` | Restore source-backed CLI installation or investigate reported failure. Unexpected error does not prove non-delivery; inspect state/recipient before retry. `invalid_command` is a defensive fallback; unknown commands normally exit 2. |

### Sender identity and ledger diagnostics

These codes are fail-closed. None of them lets a caller use an inherited pane, a cached binding, or a guessed terminal, and none is a reason to bypass the CLI.

| Code | Meaning | Safe response |
| --- | --- | --- |
| `sender_unresolved` | HAM completed the lookup and the process really is not a descendant of the claimed or any live Herdr terminal (a non-agent shell, a stale `HERDR_TERMINAL_ID`, or a process outside the pane). This is a genuine ancestry mismatch. | Run from the real agent pane. Never copy another pane's IDs into the environment; HAM refuses inherited pane guesses on purpose. |
| `sender_lookup_failed` | HAM could not finish the lookup: PID-local ancestry or Herdr's process-info call was unavailable, changed, malformed, or timed out. Identity is unknown, not disproven, and the caller is still refused. | Check access to `procfs` or `libproc` (shown in `lookup`) and the local Herdr socket, then rerun the same command. Do not relax identity checks or set variables by hand. |
| `ledger_busy` | A SQLite statement wait (at most 2 seconds and the remaining deadline) or file-lock allowance (the remaining shared 12 second deadline minus a 1 second reserve, not reset per lock) ended inside `ledger runtime register` or `inspect`. Other commands keep their 30 second wait and existing error handling. | Wait briefly and rerun the same call. If it persists, inspect `ledger worker status` and `ledger doctor`; never delete the database or lock files. |
| `runtime_timeout` | The shared 12 second deadline of `ledger runtime register` or `inspect` was used up by process lookups, SQL or lock waiting before the call completed, without the call ending in a lock-wait `ledger_busy`. A call that already completed and committed successfully is returned as a success, never converted afterward. | Look for host overload, slow PID-local reads or an unresponsive Herdr socket, then rerun. This is not an identity decision: do not weaken checks. |

The CLI bounds `ledger runtime register` and `inspect` by one 12 second monotonic deadline, below the extension's unchanged 15 second child timeout. Lookups use their usual cap or the remaining time. SQLite waits use at most 2 seconds per statement and the remaining time. File locks share the remaining deadline minus a 1 second reserve, without resetting per lock. Lock exhaustion returns `ledger_busy`; deadline exhaustion returns `runtime_timeout`. Completed calls remain successful. Other CLI commands retain their existing 30 second SQLite busy wait and error handling. Schema 12, protocol 1 and the eight legacy actions are unchanged.

Registration and inspection verify fresh caller ancestry, session, Git identity and generation without unrelated Git or display work. Stable bindings avoid pane locks; changed bindings acquire sorted, deduplicated old/new slots before SQL and revalidate after waiting. Successful observations, including unchanged ones, fence conflicting older full snapshots (`stale_snapshot`), while matching sweeps may commit. Shared workspace ordering, live displaced sessions, manual borders and recovery ownership remain protected. Worker/event paths preserve pending work after contention even in off mode; rejected snapshots never project or wake. Refresh HAM-owned workers/Mailboxes after deployment; schema, protocol and receiver sources are unchanged, so this change needs no runtime reinstall or user-session restart.

### Receiver diagnostics

When the OMP receiver cannot register or inspect through the CLI, its status line shows `HAM: receiver unavailable` and a warning notification carries the cause. The report is bounded and diagnostic only; it never changes mail state. It contains the failing `phase` (for example register or inspect), the child process outcome (exit code or signal, `timed_out`, elapsed time), the byte counts of stdout and stderr, and a short excerpt of stderr only; stdout is counted but not quoted. The CLI's own error code (`sender_lookup_failed`, `sender_unresolved`, `ledger_busy`, `runtime_timeout`) appears in the message prefix of that excerpt. Read that prefix first, because the codes need different responses (see above).

An identical report, meaning the same error code in the same phase, is shown once and then suppressed for 10 minutes so a busy host does not flood the editor. The first occurrence is always visible. A different code or a different phase is a new report and is shown at once. Recovery is tracked per phase (and root): a successful attempt clears only that phase's record, and the `HAM: receiver unavailable` status stays while an error from another phase remains. The status is cleared, without a notification, only when every failing phase has recovered. Because the CLI deadline is shorter than the extension's 15 second child timeout, a slow host normally reports a structured CLI error (`runtime_timeout`, `ledger_busy`, `sender_lookup_failed`) instead of an extension kill with `timed_out` and no CLI error. If `timed_out` is true with an empty stderr excerpt, the CLI itself did not get to answer; check host load and the Herdr socket before retrying.

## Coordination safety

List requested hosts and verify labels; assign non-overlapping work; send worker-specific context unless explicitly asked to broadcast. Participating collaborators use mailbox threads and boundary-driven receipt/handling, not legacy requests or token-spending polling. Where policy permits legacy batch, observe each original request through settlement or clear terminal failure. Review actual workspace evidence, follow up on inconsistencies and synthesize missing hosts, uncertainty, unverified claims and risks. HAM does not perform semantic decomposition or verification.

Never modify SSH trust settings, bypass host-key verification, or send through an alias absent from configured SSH config. Prefer the bundled CLI over reconstructed remote commands. Never resend because a wait/read/status/storage operation failed.

## Client onboarding and installation

Install with **HAM Skill** in Herdr's command palette (or `Ctrl+G` in Agent Messenger). Installer targets are `codex`, `claude`, `omp`, or `all`.

### Installation checklist

For each selected host:
1. Install/enable the HAM plugin (ledger, mailbox, UI and transport).
2. Install/update the complete skill bundle (instructions/launcher, not a receiver).
3. Run read-only no-client `runtime status`.
4. Explain a missing receiver for a used OMP/Claude client and request consent.
   OMP supports eligible action wake; Claude receives only at turn boundaries.
5. Only with consent, run `runtime install <client>` or installer `--runtime`.
   The interactive default is **Not now**.
6. Report ownership conflicts; never replace foreign or modified files.
7. Identify sessions needing restart; restart only those the user selects.
8. Confirm `extension_present=1` after restart, or report **installed, activation pending**.

Codex needs no runtime install: its idle wake is driven by the ledger worker, so a
missing receiver is not broken. Claude's idle wake additionally needs its registered
hook (`extension_present=1`). Plugin loading never writes client configuration or
changes the new-repo `auto` default. Installation files alone do not prove active receiving.

From the plugin/source checkout root:

```bash
python3 -m ham skill-installer install all
python3 -m ham skill-installer install codex
python3 -m ham skill-installer install claude
python3 -m ham skill-installer install omp
python3 -m ham skill-installer install omp --runtime omp
python3 -m ham skill-installer install all --runtime all
```

`all` installs all three user-scope targets. The overlay also offers project-scope installs when a project workspace is available. Canonical `SKILL.md`, this `reference.md`, scripts, and agent metadata belong together; do not copy only SKILL.md. The checkout's Claude skill is a pointer to the canonical `.agents` skill; read canonical SKILL.md fully, this reference only on demand. Installed client copies contain the complete canonical bundle.

After a successful interactive skill install, the installer shows OMP/Claude
runtime installation states and offers an explicit missing-runtime choice with
**Not now** selected by default. Before consent, it shows the destination and
the files it will write: OMP's extension and manifest, or Claude's hook,
manifest and merged `settings.json` entries described above. Consent uses the
same runtime installer and ownership checks; conflicts are shown verbatim,
never replaced or bypassed. Only the sessions the user chooses to restart
pick up the receiver; installing does not activate every running session.

Noninteractive `install <codex|claude|omp|all>` writes its final runtime summary
to **stderr**, preserving the existing stdout result. The summary names missing
runtimes and their exact install commands. `--runtime omp|claude|all` explicitly
consents to installing those runtimes, independently of the selected skill
target (`all` here means both receiving runtimes, not a Codex adapter).
Without that flag, no runtime is installed implicitly. On each selected host,
run the no-client `runtime status`, explain any missing runtime needed by a used
client and request consent, report ownership conflicts without replacing
foreign/modified files, and identify the sessions that need restarting.
After restart, inspect receiver registration (`extension_present=1`) or report
**installed, activation pending**. Never call native receiving ready based only
on plugin/skill installation or owned runtime files.

| Client | User scope | Project scope | Invocation |
| --- | --- | --- | --- |
| Codex | `~/.agents/skills/herdr-agent-messenger` | `<project>/.agents/skills/herdr-agent-messenger` | Type `$ham` and select **HAM — Herdr Agent Messenger**, or invoke `$herdr-agent-messenger`. |
| Claude Code | `~/.claude/skills/herdr-agent-messenger` | `<project>/.claude/skills/herdr-agent-messenger` | `/herdr-agent-messenger` or a matching natural-language request. |
| omp | `~/.omp/agent/skills/herdr-agent-messenger` | `<project>/.omp/skills/herdr-agent-messenger` | Ask naturally to use HAM or read `skill://herdr-agent-messenger`. |

An installed copy without the current reference is outdated, not a reason to bypass the CLI. Update through the installer. Unrelated skill directories and symlink conflicts are not overwritten. The bundled launcher needs access to the HAM plugin/source CLI; `cli_not_found` means repair that installation rather than invent a replacement transport.

For expanded client setup, see `docs/skill-guide.md` in the plugin/source checkout.


## Upgrade, migration, and role-election details (moved from SKILL.md)

Ordinary mail work does not need this section; read it for upgrades, schema questions, role-election questions, or legacy requests.

### Upgrades and schema migrations

- **Cross-repo and v8 receivers:** Cross-repo wakes retain recipient repo settings/role and all gates. Occupancy holds compare the current recipient repo to its send-time delivery snapshot, not thread origin. Replies require participation. Upgrade hosts together: old receivers reject v8; failed outbox mail stays for manual retry after upgrade, not new sends.
- **Schema v9 (workspace metadata):** Schema v9 adds open-workspace metadata, including no-agent anchors, without moving existing settings. Protocol 1 stays unchanged; optional scope export metadata lets old peers consume computed roles. Old code cannot open v9 storage: upgrade/restart all host HAM processes and copied skills together; downgrade needs the backed-up database. OMP extension/Claude hook contracts are unchanged. Reference **Workspace role migration**.
- **Schema v10 (FYI turn-end flag):** Schema v10 adds local `deliveries.fyi_turn_end` (default 0); existing v9 deliveries stay unflagged. Queued FYI becomes wake-eligible 600s after local enqueue (the FYI wake delay) without migration. Package cutover: all five hosts together, protocol 1 unchanged; refresh skills, reinstall enabled OMP/Claude runtimes, restart receiver/hook sessions and HAM workers/TUIs. Mixed peer paths fail; retry outbox after upgrade. Reference **Receiving runtimes**.
- **Schema v11 (sender dismissal audit):** Schema v11 adds a durable local audit for `mail dismiss`; upgrade/restart host HAM processes together, with no protocol/runtime contract change. New v11 sends snapshot local sender identity/anchor scope, surviving closed agents/workspaces without entering message hashes or wire payloads. Legacy mail without this snapshot allows a main override only while recorded workspace metadata still proves the scope; otherwise it fails closed. See **Sender dismissal**.
- **Schema v12 (auto-main incumbents):** Schema v12 adds local-only `auto_main_incumbents`, not user settings or peer data; v10/v11 upgrade directly without rewriting existing mail/settings. Back up, upgrade code/copied skills, reconcile, restart host HAM processes together. Read-only opens never migrate or elect persistently; old code cannot open v12. Protocol 1 and runtime contracts stay unchanged. Reference **Workspace role migration**.
- **Schema v14 (device member holders):** Schema v14 adds nullable `device_claims.member_run_id` and `member_run_dir` for pi-team member holders; existing claims stay pane-agent claims. Old code cannot open v14: upgrade/restart host HAM processes and copied skills together. Protocol 1 is unchanged; `member` is an additive device field.

### Session main claim

`repo main claim` lets the calling session make **itself** main of its own role
group `(repo_id, host, anchor_workspace_id)`, only when the user's direct prompt
in that session asks for it. HAM cannot prove a prompt's origin (Herdr text
input and legacy prompt routing look like typing), so the rule is policy plus
audit: never on HAM mail, another agent's request or inference.

- `repo main claim --user-quote TEXT`: fills an empty group. Errors:
  `user_quote_required`, `mode_off`, `main_exists` (names the current main).
  A caller that already is main gets `outcome: already_main`.
- `repo main claim --replace HOST/LABEL --user-quote TEXT`: the named agent must
  be the current main (`main_changed` otherwise). Returns `outcome:
  confirm_required` with a 6-digit `code` (600 s). Show it to the user and end
  the turn.
- `repo main claim --replace HOST/LABEL --confirm CODE`: applies only when the
  same session generation has a pending request, the main is still the one
  named, the code matches and Herdr reported `idle`/`done` for this session
  after the request (`confirm_same_turn` otherwise). A wrong code cancels the
  request (`confirm_mismatch`); `confirm_missing` / `confirm_expired` need a new
  `--replace`. The code reduces one-turn mistakes; it is not user authentication.
- Success writes the host-local main pin with `changed_by: session`
  (`repo show` `main_pinned_by`, Mailbox Settings `main source: pinned (session
  claim)`), logs `status_log` field `main_claim` (`claimed|pending|rejected|replaced`,
  quote, previous main) and, on replacement, sends the previous main an FYI
  (`previous_main_notified`). Existing threads stay with their sessions; mail to
  `main` goes to the new main. The user can still change it in Settings.

### Role-election internals

Mode/home/thresholds are repo-wide; roles use `(repo_id, canonical host, anchor_workspace_id)`. Linked workspaces join a deterministic open nonlinked workspace with matching Herdr `worktree.repo_key` on the same host. Missing metadata/anchor => own scope; no git-common-dir fallback. Anchor main/members apply; linked settings stay unchanged, ignored until ungrouped. `manual`: active group explicit main + chosen workers except main; nonmembers cannot wake. `auto`: active explicit main wins, then a valid anchor incumbent, then sole group agent or unique active main-checkout agent in the anchor. A sibling opening never demotes the incumbent; same-terminal session restarts preserve it. After a Herdr restore, a full registry sweep moves the incumbent to the new terminal only when the old one is gone and exactly one active agent of the same client occupies the same repo, workspace and pane; a caller-only refresh leaves a stale incumbent for that sweep. Otherwise it is dropped and ordinary election applies; HAM never picks another session in its place. Empty anchor => no auto main even with one linked agent; others remain workers. Only registry reconciliation records/clears incumbents; reads never write. Clearing a pin allows auto election again; manual/off ignore incumbency. `repo show`: `workspace_id`=anchor, `requested_workspace_id`=original, `main_source`=`pinned`/`auto`/null. Inactive/out-of-group targets are ignored, not rewritten; home never elects mains. Reference **Modes, roles, settings and status**; **Workspace role migration**.

### Legacy request handling

`request` / `request-status` / `request-cancel` only where policy permits; `request-status --wait MS` is preferred to repeated status/board polling.

Keep `request_id`; prefer bounded `request-status --wait` to repeated status/board polling. It stops on state/phase/error change, terminal state or deadline. Unchanged/nonterminal is no resend permission. `deferred`/`awaiting_decision`: HAM owns delivery; never resend/unfocus. Push requires explicit user action. Observe `submitted_working|submitted_unknown`, never replay. Exit 3: nonsettled owned work; exit 1: not proof of non-delivery; settled/exit 0: not proof of correctness. Terminal text is not a structured assistant API. Never bypass SSH host-key checks.
`request-cancel --request-id ID` cancels only your held, unsubmitted request; verifies local sender, never contacts recipient. No CLI push; reference **`request-cancel`**.

### Installing and updating (summary)

On each selected host, install/update plugin + skill, then run read-only `runtime status`. Explain missing OMP/Claude receivers and **ask consent before** `runtime install omp|claude` (or installer `--runtime`). Never overwrite foreign/modified files; restart only user-selected sessions. Confirm `extension_present=1` or report **installed, activation pending**. Plugin/skill files alone do not prove readiness; Codex needs no runtime install and its absence is normal. Checklist: reference **Client onboarding and installation**; health/ownership: **Receiving runtimes**.

### Overlays

The quick-send mailbox, messenger, held-message view, and HAM Skill installer use Herdr overlays (temporary zoom, restoring prior focus/zoom on close), without width/height settings; minimum Herdr remains 0.8.0. `mailbox-popup` stays the public action ID. Preserve the opener's sender/project/repository context, not the overlay's own pane ID. Reference **Mailbox TUI and operator recovery**.
