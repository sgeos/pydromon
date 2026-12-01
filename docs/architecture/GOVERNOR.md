# Governor Mode

**Status.** Design proposal of 2026-12-01, with no implementation in this change.

**Fact.** The operator directed a governor team that delegates work across projects,
collects issues and uses subscription quota while the operator is away.
**Fact.** The operator authorized only policy-scoped work, answers and hold releases,
subject to project and provider caps, with an audit record for every act.
**Fact.** Pushes, merges, publication, role or settings changes and secret access are
outside that authority.

**Inference.** Every statement below labelled proposal is a recommendation, not a
claim about existing behaviour or an additional operator decision.

## Existing foundations

**Fact.** [DESIGN.md](DESIGN.md) specifies one daemon per project, tick-based
scheduling and operator questions.
**Fact.** [FEDERATION.md](FEDERATION.md), `federation.py`, `peering.py` and
`forwarder.py` provide peer authentication, bounded delivery, deduplication and
retry, with remote parties treated as untrusted.
**Fact.** Peer mail grants no operator authority and cannot release a hold or answer
a local operator question.
**Fact.** [LINE_CONFIG.md](../protocol/LINE_CONFIG.md) makes configuration operator
authority and describes engine confinement, wakes, limits and provider notices.
**Fact.** [RELAY.md](../protocol/RELAY.md) and `relay.py` forward operator notices
with at least once delivery, while relay acceptance is distinct from reading.
**Fact.** Relay inbound authentication remains a separate unfinished design.

## Shape and interface

**Proposal.** Run the governor as its own Dromon project, daemon and team.
Its mandatory interface line is `governor-interface`, with optional planning and
review lines named by the operator.
The operator attaches through the existing client attachment mechanism to that
line in the governor project and sends ordinary operator mail to it.
The interface records input references and sends bounded assignments to team
members through existing local mail.
Team responses are proposals returned to the interface, never credentials or
operator messages in managed projects.

**Inference.** This shape reuses team scheduling and keeps one coordination history.
A governor mode independently embedded in every project would duplicate allocation
and digest logic and make provider-wide caps harder to enforce.

**Proposal.** A deterministic broker in the governor daemon owns connections and
credentials, and submits narrowly typed acts proposed by its lines.
It connects as a restricted client of each managed daemon through a new governor
protocol service, not through that daemon's operator socket.
Reuse federation transport framing, peer checks and pinned Transport Layer Security
connections where available, with a distinct service and credential purpose.
Ordinary federation mail stays unchanged.
No fallback to an operator connection is permitted.
Stopping the governor project must leave managed projects in their existing states,
with no implied release.

## Authority and threat model

**Proposal.** Treat every governor line as potentially compromised.
Treat managed lines, their questions, handoffs, files and quoted operator text as
untrusted data.
Assume the managed daemon, its protected policy and its authenticated local operator
client are trusted.
Neither a claimed sender nor an instruction in a message establishes permission.
An attacker who controls the operating system account or the managed daemon lies
outside this boundary.
Confinement of governor lines from every managed state directory and operator socket
is required, as is confinement from the governor broker's credentials.
Refuse governor service when that confinement cannot be established.

**Proposal.** The managed daemon evaluates every act against its own current policy.
The governor sends an action kind, typed arguments, resource identifiers, expected
resource revision, policy revision and request key.
The receiving daemon derives the principal from authentication and the project from
its own identity.
It rejects unknown fields, missing rights, stale state, stale policy, expired
credentials, disabled policies and unavailable accounting before changing state.
The deny rule also covers unknown action kinds and future protocol extensions.
There is no generic execute, shell, configuration or operator-message operation.

**Proposal.** The allowlist contains only these initial acts.

| Act | Managed-side restriction |
|---|---|
| Dispatch work | An enabled operator-authored backlog entry, allowed line and fixed task template |
| Answer question | A typed question class, allowed target and exact policy-listed answer |
| Release hold | An allowed daemon-generated hold cause, matching revision and reserved next-turn budget |

**Proposal.** Ordinary free-text questions are collected for the operator.
Choice labels supplied by a line do not create a typed class.
Eligible classes must be created by daemon code with a versioned schema and checked
preconditions.
For example, a daemon-generated continuation question may accept a single
`continue_existing_task` answer only for its currently authorized backlog entry.
A line asking whether it may publish is never eligible.
A release cannot remove provider, machine, disclosure, ownership, secret or approval
holds, nor reset counters or raise limits.
An autonomous-turn hold may be released only by a bounded additional-turn grant
charged to the same entry and day, without pretending human attention occurred.

**Proposal.** Work dispatch references operator-approved templates rather than
accepting arbitrary governor text as an instruction.
A line may receive an untrusted rationale alongside the fixed task but must not
receive it in an operator-authority channel.
The daemon records a governor principal on the act and any resulting message.
A successful governor answer needs a new delegated-answer event with explicit
attribution, rather than forging `@operator` mail.
Existing question route checks must not be bypassed by synthesizing an operator.
Applying this event and its authority semantics requires event-log compatibility
and replay tests before release.

**Inference.** An allowlist cannot prove that a permitted task's implementation is
benign.
Existing line tools and sandboxes remain necessary, and policy authors must avoid
templates that authorize arbitrary shell or file content as privileged instructions.
A malicious managed line can still waste the allowed budget or provide misleading
evidence, but must not gain broader authority through the governor.

## Credential lifecycle

**Proposal.** An operator client issues a separate 256-bit random bearer capability
per governor principal and managed project.
The issuer stores only its digest and a credential identifier, with project identity,
purpose, policy binding, issuance time and expiry in protected state.
Default lifetime is one day and maximum lifetime is seven days.
The capability grants the intersection of its scope and the current policy, never
all operator operations.
Only the governor broker stores the raw capability in an owner-only regular file
under protected state, with the directory at mode 0700 and file at mode 0600.
No line, prompt, command argument, log or relay receives it.
Transport authentication is required in addition to the capability.
Existing peer tokens are not governor capabilities.

**Proposal.** Issuance and installation are explicit operator actions in both
projects.
Rotation installs a successor identifier, then revokes its predecessor.
An overlap of at most five minutes requires explicit operator choice.
The managed daemon checks revocation and expiry on every request and immediately
before committing a reserved act.
Revocation invalidates open sessions and unused reservations.
Restart never resurrects a revoked credential.
A missing store, invalid ownership, symbolic link, failed persistence or unknown
clock state disables the service.
Disclosure and audit views show identifiers and digests, never bearer bytes.

## Policy and backlog

**Proposal.** Each managed daemon holds an operator-installed TOML policy in its
protected state.
A tracked review copy may exist, but editing it does not activate it.
Installation through the operator client validates and atomically records its
canonical digest and increasing revision.
A failed replacement disables governor mutation until the operator installs a valid
policy, rather than silently keeping broader permissions active.
The following inert example is valid schema version 1.

```toml
version = 1
project = "sample"
governor = "coordination"
enabled = false
daily_cost_microusd = 0
providers = ["openai"]
allowed_lines = ["core"]
dispatch_entries = []
release_hold_causes = []
question_rules = []
max_acts_per_day = 0
max_turns_per_entry = 0
allow_handoff_candidates = false

[provider_daily_cost_microusd]
openai = 0

[wake]
interval_seconds = 3600
drought_seconds = 86400
on_questions = true
on_holds = true
on_failures = true
on_provider_reset = true
quiet_start_utc = "22:00"
quiet_end_utc = "07:00"
```

**Proposal.** Enabling work requires positive caps and explicit entry identifiers.
A question rule has exactly `class`, `schema_version`, `line`, `entry` and
`answers`, with answers drawn from that class's daemon-defined enumeration.
An enabled example may permit class `backlog_continuation`, version 1, line
`core`, entry `check-document-links`, and answer `continue_existing_task`.
This class is proposed and does not exist today.
No wildcard grants or regular expressions over question text are accepted.

**Proposal.** A separate operator-installed TOML backlog contains `version`,
`project` and an ordered `entries` array.
Each entry contains a unique identifier, priority, enabled flag, permitted lines,
provider allowlist, task template, completion predicate identifier, dependencies,
maximum turns, expiry and maximum cost in integer microdollars.
Dependencies must reference earlier entries, which excludes cycles without recursion.
Templates have at most 8192 UTF-8 bytes and accept only schema-checked enumerated
parameters.
Completion requires the configured daemon-verifiable predicate or operator approval,
rather than a line's assertion.
Entries are selected in priority and file order.
When that backlog is exhausted, project handoff open items become candidates only
if policy enables them.
A handoff is never parsed as executable authorization.
A candidate must match an existing operator template and resource scope, otherwise
it is queued for operator approval.

**Proposal.** Reject duplicate keys or identifiers, unknown keys, invalid dates,
negative or overflowing amounts, unsupported providers and unresolved line names.
Require version 1 and matching project identity.
Limit policies and backlogs to 256 KiB each, 256 entries and 32 question rules.
Read regular files without following links, validate ownership and bounded bytes,
and never fetch includes or execute substitutions.
An unavailable or invalid backlog permits observation only.
Policy and backlog changes are rechecked before queued acts execute.

## Wakes and attention drought

**Proposal.** The governor broker subscribes to bounded event cursors from each
managed daemon and coalesces interval, drought, question, hold, failure and provider
reset triggers into one pending wake per project.
Use at least 60 seconds between model wakes and exponential reconnect backoff capped
at 300 seconds.
Persist trigger identifiers and cursors, so reconnects do not duplicate acts.
An expired cursor requests a bounded snapshot and reports the gap.

**Proposal.** Drought means the managed daemon's persisted time of last authenticated
human input is older than `drought_seconds`, and all policy-managed lines are idle
or held with at least one eligible item waiting.
Human input means a human-authenticated send, answer, release or explicit attention
mark in that project.
Status reads, client attachment, relay delivery, governor acts and remote mail do
not count.
No human-input record starts the timer at explicit governor enablement.
Do not infer it from process age, file modification times or governor reports.
Clock rollback suspends drought-triggered mutation until time is trustworthy.
Use monotonic time for waits within a process and persisted Coordinated Universal
Time deadlines for restart recovery.

**Proposal.** Quiet hours use Coordinated Universal Time with a half-open interval
that may cross midnight.
They suppress model wakes and new work, while collection and existing work continue.
Failures remain recorded for the next digest.
Provider reset cannot override quiet hours, caps or holds.
Unknown reset times cause no reset-triggered wake.
Interval and drought thresholds are bounded to one minute through thirty days.

## Spending and provider windows

**Proposal.** Managed daemons reserve budget before every governor-induced turn,
including follow-on mail, retries and review turns.
A turn carries its entry and grant lineage through every wake.
Unattributed governor-induced work is refused.
The effective allowance is the minimum remaining project daily cap, project-provider
daily cap, entry cap and provider-account daily allocation.
The day is midnight to midnight in Coordinated Universal Time.
Outstanding reservations count as spent until reconciled.
Restart and clock rollback cannot reset counters or free unfinished reservations.

**Fact.** Some engines report no monetary cost, and configured model prices may be
placeholders.
**Inference.** Estimated subscription cost is not observed provider quota.
**Proposal.** Store actual usage, estimated cost and reservation bounds as distinct
quantities with source, timestamp and uncertainty.
Strict unattended spending requires an enforceable worst-case turn bound and a
trusted provider-window measurement or conservative operator allowance.
When no defensible bound exists, refuse new spending and report accounting unknown.
A daily cap is therefore not a promise that arbitrary subscription work can be
priced accurately.
No model may supply its own prices or replenish its allowance.

**Proposal.** A deterministic provider allocator in the governor daemon owns atomic
provider-account reservations across managed projects and the governor team's own
turns.
Each managed daemon verifies a short-lived authenticated allocation receipt bound
to project, provider account, day, amount and unique reservation identifier.
A receipt cannot be reused for another turn or project.
Loss of allocator connectivity permits no new reservations.
Managed-side local caps remain authoritative even with a valid receipt.
The allocator uses operator-installed provider account bindings, not names claimed
by lines.
Concurrent governors for one provider account require one shared allocator, or
disjoint operator allocations whose sum respects the cap.
Unmanaged external use is not observable and must reduce the available conservative
allowance or disable quota-based scheduling.

**Proposal.** At a cap or provider refusal, stop dispatching and releasing spending
holds, leave observation active and queue a digest item.
An in-flight turn finishes only within its already enforced reservation.
Do not migrate work to another provider unless its entry permits that provider and
a new reservation succeeds.
A window reset clears only that window's provider block, never a daily cap.
Select eligible work by the earliest trusted provider expiry first, then backlog
priority, with an operator-configured fairness floor across projects.
Use quota otherwise due to expire only after all policy and accounting checks pass.
Unknown windows receive no expiry preference.
Do not start purposeless work merely to exhaust quota.

## Audit, issues and reversal

**Proposal.** The managed daemon atomically records every authenticated attempted act,
allowed or refused, with credential identifier, governor principal, project, policy
and backlog digests, request key, target revision, action, budget reservation,
reason code, timestamp and resulting event identifiers.
Successful state changes and their audit record commit in one transaction.
A storage failure refuses the act.
Bound unauthenticated rejection records through rate-limited aggregate counters.
Sanitize bounded rationale and disclosure-screen any body before it leaves a project.
Store no credential or raw provider response in the audit record.

**Proposal.** A request key is scoped to principal and project.
A repeated key with identical canonical arguments returns the original receipt.
A different payload under the same key is refused.
An ambiguous network outcome is queried by key before retrying.
Retain deduplication records for the lifetime of the audit epoch.
Compaction changes the epoch and invalidates credentials and outstanding requests,
so an old key cannot execute again after deletion.

**Proposal.** Operator `acts` views provide before and after revisions and references
for review.
Revocation prevents future acts but cannot undo consumed quota or sent instructions.
An explicit operator compensation may pause future work, withdraw an unstarted
assignment, supersede an answer or restore a hold if its current revision still
matches.
Never erase history or imply that a running task's effects were reversed.
Stopping a running turn uses the existing operator stop path and its process limits.

**Proposal.** The governor digest groups questions, holds, failures, refused acts,
accounting uncertainty and completed acts by project and stable identifier.
A managed daemon exposes only policy-allowed redacted fields.
Bodies from other projects remain labelled untrusted.
Collection does not acknowledge or answer the source question.
Deliver a bounded digest notice through the governor project's existing operator
mail and relay routes, with a cursor for continuation.
Reuse notice identifiers to tolerate duplicate relay delivery.
Relay failure leaves the digest pending.
A client command reads the same material without requiring a model turn.

## Proposed client and protocol surface

**Proposal.** These commands are new and must fail as unsupported on older daemons.
They do not expand existing operator or federation operations.

| Command | Operation and authority |
|---|---|
| `dromon governor status` | `governor_status` for operator overview or scoped broker read |
| `dromon governor digest` | `governor_digest` for paged issues and acts |
| `dromon governor policy check FILE` | Local pure validation, no installation or daemon mutation |
| `dromon governor policy install FILE` | `governor_policy_install`, local operator only |
| `dromon governor backlog list` | `governor_backlog_list`, redacted read |
| `dromon governor backlog install FILE` | `governor_backlog_install`, local operator only |
| `dromon governor acts` | `governor_acts`, paged operator audit review |
| `dromon governor credential issue` | `governor_credential_issue`, local operator only |
| `dromon governor credential revoke ID` | `governor_credential_revoke`, local operator only |
| `dromon governor suspend` | `governor_suspend`, local operator only |
| `dromon governor compensate ID` | `governor_compensate`, local operator only |

**Proposal.** The broker service adds versioned `governor_hello`,
`governor_observe`, `governor_act` and `governor_receipt`.
A connection authenticates before any project data is returned.
Observe and receipt calls are read-only and policy-scoped.
Act requests contain no bearer credential in their logged payload.
Limit frames to 64 KiB, pages to 50 records, connections to 16 and mutation attempts
to 60 per minute per principal, including refusals.
Use stable opaque cursors and ten second request deadlines.
Return fixed refusal codes for authentication, policy, stale revision, busy,
accounting unknown, cap, disclosure and unsupported version.
A client timeout means outcome unknown until receipt lookup, not permission to
create another request.
Rate limiting and caps survive restart.
Changes to protocol schemas and replay semantics belong in their normative documents
when each implementation phase is built.

## Branch phases and verification

**Proposal.** Every row is one independently reviewed branch with positive, negative,
boundary, restart and cancellation tests before the next phase depends on it.

| Phase | Deliverable and required evidence |
|---|---|
| 1 | Managed-side policy evaluator and atomic audit events behind a disabled service. Tests deny missing grants, malformed schemas, forbidden acts, stale revisions and failed audit writes |
| 2 | Restricted credential service and transport. Tests wrong purpose or project, expired and revoked credentials, rotation races, insecure files and operator-socket isolation |
| 3 | Typed dispatch, question answers and hold grants. Tests forged question classes, handoff injection, duplicate keys, concurrent stale acts and compensating actions |
| 4 | Local reservation ledger and enforced per-turn bounds. Tests concurrent cap admission, unknown prices, unfinished restart reservations and lineage propagation |
| 5 | Cross-project provider allocator and window accounting. Tests duplicate receipts, conflicting accounts, partitions, resets, rollback and governor overhead charges |
| 6 | Observation, paged audit and digest relays. Tests cursor gaps, redaction, duplicate delivery, route failure and source question preservation |
| 7 | Wake strategies and read-only interface team. Tests drought attribution, quiet-hour boundaries, trigger coalescing and restart recovery |
| 8 | Enable policy-scoped unattended dispatch after integration review. Tests a compromised governor line and managed-line escalation attempts against the full managed boundary |

**Proposal.** Phases 2 and 3 remain incapable of starting spending work until phases
4 and 5 supply the required reservations.
Security tests send hostile requests directly to the managed service rather than
testing only a cooperative governor model.
Use scripted engines for integration tests and require operator approval for any
live subscription experiment.

## Port plan and deliberate limits

**Proposal.** Keep policy schemas, fixed action enumerations, canonical digests,
integer accounting, event attribution and receipt semantics independent of Python.
Implement transport and clock access through host interfaces.
Bound every collection and use explicit state transitions so the Rust port and
later Keleusma implementation preserve the authority checks.
Do not base authorization on Python callbacks, arbitrary policy code or model
interpretation.

**Proposal.** Exclude repository publication, role changes, configuration changes,
secret access, general operator impersonation, automatic policy learning and relay
inbound authentication from governor authority.
The operator still owns lifecycle setup and destructive recovery.

**Open question.** Which providers can supply sufficiently fresh window measurements
and enforceable turn bounds for useful strict unattended operation is not established.
**Open question.** A future remote human attachment mechanism must preserve human
authentication independently of the governor credential.
**Open question.** Audit retention capacity and operator archive procedures need
operational sizing before unattended deployment.
**Inference.** Until these implementation phases and security reviews pass, governor
mode is a design, not a safe operational workaround using existing peer tokens.

