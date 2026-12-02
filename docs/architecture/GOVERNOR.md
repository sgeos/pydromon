# Governor Mode

**Status.** Design proposal of 2026-12-01. The managed status export is specified in
[GOVERNOR_STATUS.md](../protocol/GOVERNOR_STATUS.md). Phase 1 file collection is specified in [governor observation](../protocol/GOVERNOR.md).
Delegation remains unimplemented.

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
Phase 1 has no model lines. Once accounting is proven, its interface line is
`governor-interface`, with optional planning and review lines named by the operator.
The operator attaches through the existing client attachment mechanism to that
line in the governor project and sends ordinary operator mail to it.
The interface records input references and sends bounded assignments to team
members through existing local mail.
Team responses are proposals returned to the interface, never credentials or
operator messages in managed projects.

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

**Inference.** An allowlist cannot prove task safety. Sandboxes remain necessary, and
templates must not authorize arbitrary shell or file content as privileged instructions.
A malicious managed line can still waste the allowed budget or provide misleading
evidence, but must not gain broader authority through the governor.

## Credential lifecycle

**Proposal.** An operator client issues a separate 256-bit random bearer capability
per governor principal and managed project.
The issuer stores only its digest and a credential identifier, with project identity,
purpose, policy binding, issuance time and expiry in protected state.
Default lifetime is one day. The operator may explicitly authorize an absence grant
of at most 90 days, with project, provider, daily caps and a fixed final expiry.
Daily rotation authenticates with the broker's current unexpired, unrevoked capability
and pinned transport identity. It atomically consumes that predecessor and issues a
successor within the same grant generation, scope and final expiry, rechecking policy,
suspension and revocation. A revoked predecessor cannot rotate or use an overlap.
Absence-grant renewal is a separate local operator-client operation authenticated by
the managed daemon's existing human operator boundary, never a broker or peer request.
It requires an active grant and explicit scope, caps and expiry within 90 days of
renewal. Its transaction advances the grant generation, invalidates old capabilities
and sessions, and provisions a successor through authenticated broker installation.
Revocation and renewal share serialized ordering. Renewal cannot clear suspension or
revocation. A revoked grant requires explicit new operator issuance with a new identity,
not renewal. Neither operation restores revoked identifiers, including after restart.
No model line has rotation or renewal rights.
The capability grants the intersection of its scope and the current policy, never
all operator operations.
Only the governor broker stores the raw capability in an owner-only regular file
under protected state, with the directory at mode 0700 and file at mode 0600.
No line, prompt, command argument, log or relay receives it.
Transport authentication is required in addition to the capability.
Existing peer tokens are not governor capabilities.

**Proposal.** Initial issuance and installation are explicit operator actions in both
projects. An overlap of at most five minutes requires explicit operator choice and
never overrides revocation.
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

**Proposal.** Phase 1 reads only explicitly allowlisted operator notice relay files,
using operator-provisioned read access, never managed state directories or operator
sockets. It may also read a bounded status file explicitly enabled per managed project.
That optional daemon-written export contains project identity, snapshot revision,
generation time and last authenticated human-input time or explicit absence of a record.
It introduces no command authority or governor credential and requires protected file
ownership, bounded parsing and atomic replacement. Without it, relay notices cannot
establish human input, so attention age is unknown. Missing, stale or invalid exports
also yield unknown, never drought inferred from notice arrival or file timestamps.
Phase 1 builds deterministic digests and drought alerts from these sources, delivers
through its own operator relay and client command, and schedules collection without
any model turn. Source gaps remain visible. It cannot answer, dispatch or release.

**Proposal.** Later authenticated broker observation uses bounded event cursors and
coalesces interval, drought, question, hold, failure and provider reset triggers.
Model wakes and the interface line require proven reservations and accounting.
Use at least 60 seconds between model wakes and exponential reconnect backoff capped
at 300 seconds.
Persist trigger identifiers and cursors, so reconnects do not duplicate acts.
An expired cursor requests a bounded snapshot and reports the gap.

**Proposal.** Attention drought means the managed daemon's persisted time of last
authenticated human input is older than `drought_seconds`, regardless of work state.
Expose dispatch eligibility separately, including blocked, running, stalled and no
eligible work. A running line cannot hide human absence. A daemon heartbeat proves
reachability, not progress. Report stalled when no daemon-observed turn, tool or
supervised-run progress arrives within a configured threshold, without automatically
stopping work.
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
Allocate one bounded turn per eligible project in stable project-identifier
round-robin order before a project receives a second turn in that round.
Inside each slot choose earliest trusted provider expiry, then backlog priority,
file order and entry identifier. Unknown expiry sorts last. The fairness floor is
one admission opportunity, not equal spending. Skip infeasible reservations and
report why. Caps and quiet hours override fairness and expiry preference.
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
| `dromon governor grant renew ID` | `governor_grant_renew`, authenticated local operator only |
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

## Implementation sequence

**Proposal.** Each phase is independently useful and reviewed before activation.
No phase starts unattended spending without all applicable enforcement.

| Phase | One-branch deliverable and evidence |
|---|---|
| 1 | Deterministic observation from allowlisted operator relay files and optional operator-enabled status exports. Digest via own operator relay and client command. Test hostile text, missing or stale attention records, rotation gaps, drought with running lines and relay retries. No model, new authority or act endpoint |
| 2 | Managed policy snapshots and audit transactions with mutation disabled. Test concurrent revocation, policy replacement, same-key requests, storage exhaustion and crash boundaries |
| 3 | Single-provider feasibility instrument for one project and one recurring task. Specify observable units, enforced turn bound, overhead, concurrent reservations and crash reconciliation. Real subscription experiments require separate operator authorization |
| 4 | Scoped credentials and operator-only absence-grant renewal. Test rotation, renewal versus revocation ordering, expiry, unsafe paths, restored stores and connection isolation |
| 5 | One-project typed dispatch using proven local accounting and effective execution confinement. Test cap races, task claims, completion evidence, retries and denied side effects |
| 6 | Typed continuation answers and bounded hold grants. Test immutable resource bindings, stale questions, forged classes and compensation |
| 7 | Provider allocator across projects. Test durable claim and settlement, partitions, lost replies, rollover and replay before enabling cross-project spending |
| 8 | Accounted interface line, model wakes, optional planning team and fairness integration after corpus evaluation. Test charged causal lineage and hostile proposals end to end |

**Inference.** Phase 3 may establish that no installed subscription provider supports
strict monetary bounds. In that case phases 1 and 2 remain useful, and dispatch stays
unavailable for that provider. A stop signal is not proof of an upper bound on
provider-side use already in flight.
**Proposal.** Record the feasibility result with units, measurement source, freshness,
enforced limits, cancellation overshoot and unknowns. Require repeated capped turns,
simultaneous admission, crash recovery and accounting of governor overhead.
Do not replace an absent proof with estimated prices.

## Additional enforcement contracts from review

**Fact.** Independent reviews of the first design found missing ordering and settlement
contracts, execution-permission gaps and unproven unattended usefulness.
**Inference.** The following requirements resolve specification gaps, not demonstrated
implementation vulnerabilities.

**Proposal.** The managed act linearizes at one durable transaction under the daemon's
serialized state writer. That transaction validates credential and absence-grant
generation, expiry, policy and backlog snapshot revisions, resource revision,
request-key uniqueness, budget admission and service epoch, then records the act and
its state changes together. Policy installation, suspension, revocation and compaction
use the same ordering. A revocation committed first prevents the act. An act committed
first remains auditable and may require compensation.
Receipt lookup and every observation page reauthenticate against current scope and
redact previously visible data when permission narrowed. Key rotation does not grant
access to another principal's receipts.

**Proposal.** Distributed funds move through durable reserved, claimed, executing,
settled or uncertain states. The allocator reserves before issuing a receipt.
The managed daemon atomically claims a receipt for one turn and persists that claim
before starting execution. Lost acknowledgments, expiry and revocation leave the
maximum encumbered, never available for another allocation.
Settlement comes only from the managed accounting service with trusted bounded
usage evidence, not a line's completion claim. It is idempotent by reservation and
settlement revision. Only a proven never-started claim may refund fully.
Uncertain partial use consumes the reserved maximum.
Charge admitted maxima to the admission day and retain their encumbrance across
midnight until settlement. Next-day admissions use a separate daily bucket.
Receipts bind issuer, account, project, entry, task, turn, grant, credential and policy
generations, day and maximum amount.
Use authenticated transport and standard Ed25519 signatures with operator-installed
issuer keys and explicit key identifiers. Rotation preserves verification of old
encumbered claims but cannot authorize new ones with a revoked key.
Reconcile both durable ledgers after crashes before releasing funds.
Tampered, missing or conflicting evidence leaves spending stopped.

**Proposal.** Effective permissions are checked at every governor-induced turn.
An eligible execution profile denies network publication endpoints, repository
administration writes, credential agents and keychain access, operator sockets,
protected settings and secret paths. Shell and external-service tools are unavailable
unless operating system confinement independently prevents forbidden effects.
Prompt restrictions and shell-command string matching are insufficient.
In particular, denying Git metadata alone cannot prevent another worktree or an
external service from merging. Refuse unattended execution on an engine or host where
the full prohibition cannot be established. A security test must attempt push,
merge, publication and secret access through every offered tool.
All downstream wakes carry daemon-owned grant lineage. Combining mail from distinct
grants requires a fresh reservation charged conservatively to each affected scope,
or explicit refusal. Line-written identifiers cannot create lineage.

**Proposal.** A continuation question is created only by the scheduler transition
that exhausts an authorized task's bounded turn grant.
Its immutable schema binds question class and version, entry and template digests,
line incarnation, task instance, hold generation and the single answer effect.
The answer handler is a pure typed state transition validated in the act transaction.
Task reassignment, a new hold or any binding mismatch makes the question stale.
Neither arbitrary text nor a completion file can create this class.

**Proposal.** The initial recurring task is an operator-approved documentation link
check over fixed source and result scopes using a configured supervised command.
Each occurrence has a unique identifier and one durable claim, with at most one
active task per entry. A daemon-owned run receipt must bind the occurrence, command
digest and input revision and report exit zero before completion.
Line-written files and a claimed green result are not completion evidence.
Retry a failed run twice, after 60 and 300 seconds within the same turn and cost
limits. Unknown outcomes reconcile the existing run identifier before retry.
After exhaustion mark failed and block dependents, while independent entries continue.
No eligible work produces an explicit digest reason.
Dynamic handoff discoveries remain candidates requiring an installed template.

**Proposal.** Policy, backlog and capability installation traverse trusted ancestor
directories by descriptors without following links, validate owner and mode on opened
descriptors and reject multiply linked files.
Create unique files exclusively, flush file and directory metadata, then atomically
replace and commit the immutable parsed snapshot and digest.
Transfer capabilities through an authenticated broker-install operation, never ordinary
terminal output. Reject boolean numeric fields, noncanonical identifiers, duplicate
semantic names, unbounded nesting and oversized collections before allocation.
Normalize dates to Coordinated Universal Time and integers to bounded decimal values.
A torn write disables mutation.
Restored backups require explicit operator recovery with a fresh epoch and revoked
prior credentials before mutation resumes. Silent rollback is unsupported.
Detecting malicious rollback of the entire trusted host is outside the threat model.

**Proposal.** Observation defaults to project identity, attention timestamp, fixed
state codes, issue identifiers and counts. Free-text bodies require explicit field
and resource selectors and disclosure screening, which alone is not proof of privacy.
Bind cursors to principal, project, current policy generation and audit epoch.
Distinguish unavailable, stale, redacted and zero issues.
Bound each response to 64 KiB, each retained rationale to 1024 bytes and each principal's
audit and deduplication allocation to 64 MiB by default.
Stop admission before that allocation fills, retaining a separate 8 MiB operator
recovery reserve for revocation and suspension. Denied attempts past admission limits
increment bounded counters rather than bypassing storage caps.
Never evict a live deduplication key merely to admit another act.
Collection and digest assembly are deterministic. Any triggered model turn consumes
a governor reservation and remains subject to coalescing and daily caps.

## Blocking coverage and operator choices

**Fact.** No corpus measurement in this design establishes what fraction of real
questions or holds the proposed classes can clear.
**Inference.** Typed continuation can clear mechanical turn exhaustion, but human
judgment, unclear requirements, unavailable credentials and forbidden publication
may constitute most blocking in some projects.
**Proposal.** In observation mode classify a consented sample into typed-continuation,
new policy required, judgment, forbidden effect, accounting unknown and other.
Report counts, denominator, sampling interval and unresolved cases without claiming
representativeness. Measure eligible and actually cleared fractions separately.

**Open question.** The operator may choose policy-scoped free-text answers to improve
coverage. That trades deterministic semantic authorization for model judgment and
increases prompt-injection and mistaken-answer risk.
No such authority is included by default.
A future design would require explicit scope, bounded consequence, provenance,
review sampling and separate approval. It still cannot grant forbidden task effects.

**Proposal.** Natural-language operator input creates a proposed template with its
source message identifier and candidate digest. Validation produces a reviewable
diff, then the local operator explicitly installs that exact digest in the managed
project. Corrections supersede the proposal and invalidate queued approvals.
The interface acknowledges installation by revision. Merely discussing or forwarding
a proposal never installs it. During absence only already authorized templates run.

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

