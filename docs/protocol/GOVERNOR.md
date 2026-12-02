# Governor observation

**Status.** Phase 1 deterministic file observation is implemented. Delegation,
credentials, reservations and model scheduling remain proposals in
[Governor Mode](../architecture/GOVERNOR.md).

## Configuration and boundaries

**Fact.** The governor lives in its own ordinary daemon project. Its optional
`governor` project table is absent by default and requires a restart to change.
The table accepts only the fields below. No includes, path expansion, discovery,
managed operator connection or source-provided path is supported.

| Field | Contract |
|---|---|
| `allowed_paths` | One through 32 unique canonical absolute file paths |
| `destination` | An operator identifier with a configured relay route in this governor project |
| `quiet_start_utc`, `quiet_end_utc` | Both absent or distinct `HH:MM` endpoints |
| `projects` | One through 16 project tables with unique identifiers and source paths |
| `heartbeat_seconds` | Default 3600, strictly longer than every collection interval |

| Project field | Contract |
|---|---|
| `id` | Project identifier matched against the optional export |
| `relay_path` | Exact member of `allowed_paths` |
| `status_path` | Optional exact member of `allowed_paths` |
| `enabled_at` | Explicit UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` form |
| `interval_seconds` | Collection interval with default 300 |
| `drought_seconds` | Attention threshold with default 86400 |
| `stale_seconds` | Export freshness bound with default 300 |

**Fact.** Each interval is an integer between 60 and 2592000 inclusive.
Booleans, unknown fields, duplicate identifiers, reused sources, relative paths,
normalization aliases, parent traversal and embedded nulls are refused at load.
Source membership is checked again at every read. The reader uses held directory
descriptors and refuses symbolic links in all path components. Only singly linked,
private regular files owned by the daemon user are accepted. Missing files,
permission failures and special files produce fixed unknown reasons. No source
path appears in a digest or source diagnostic.

**Assumption.** These are operator-provisioned local files under the existing
trusted same-user daemon boundary. The reader does not grant access or establish
cross-user authentication. Files remain untrusted even after path validation.
An operator who controls this account can compromise the daemon and its input.
Do not put broad directories or managed sockets in the allowlist. The collector
never follows a path found in a notice, snapshot or cursor.

**Fact.** Governor configuration refuses model lines, teachers, agents and federation.
A governor daemon also refuses restored projects with model lines and refuses
client creation of model lines. Collection does not spend a subscription or call
an engine. The governor has no managed act endpoint, governor credential or managed
operator socket. Its ordinary local operator client connection serves reads of its
own state only for these new operations. Existing daemon administration is not a
new managed-project authority.

## Observation and uncertainty

**Fact.** Each due project is read serially on one worker. Reads consume at most
65537 relay bytes and 4097 status bytes per pass. At most 128 newline records are
processed. A relay record exceeding 16384 bytes is skipped in bounded chunks and
records a permanent gap. A partial ordinary append waits for a later pass. The
next pass continues at the consumed byte offset. Collection intervals use the
process monotonic clock. Quiet hours use a half-open UTC interval and can cross
midnight. Collection continues during quiet hours, but new digest and heartbeat
submissions are deferred until the interval ends. Mail accepted before quiet hours
can still be retried by the ordinary durable relayer. No model wake or work
admission exists in phase 1.

**Fact.** Relay records use the exact version 1 schema in [RELAY.md](RELAY.md).
Unsupported schemas, duplicate JSON fields, invalid UTF-8, excessive nesting and
invalid notice fields remain unknown. The collector retains the last four unique
notice observations per project and at most 256 identifier hashes for duplicate
recognition. A duplicate identifier with conflicting bytes records a gap. Identifier
reuse after the duplicate window can repeat an observation and is labelled unknown.
The digest reports its retention bound rather than claiming a complete queue.

**Fact.** A question or issue is an observed relay notice, not proof that it is still
open. The relay does not carry acknowledgements, replies as state transitions or
current holds. Body matches for failures and holds are labelled `failure_hint`
and `hold_hint` from untrusted text. They cannot establish actual daemon state.
Excerpts contain at most 64 source characters, escaped and bounded to 192 ASCII
characters. Digest JSON also escapes source control characters. No source text is
executed, given to a model or treated as operator authority. Collection never
acknowledges or answers a managed question.

**Fact.** Every new process begins with history unknown. The cursor records the
file device and inode, byte offset and preceding 64-byte anchor. Replacement,
truncation or anchor changes record a rotation gap and restart from the new file.
Missing intervals, malformed records, bounded backlogs and retention cannot be
used to infer absence of questions or failures. Gaps remain visible for the process
lifetime. No rotated filename is guessed or opened. An in-place rewrite outside
the anchor cannot be detected reliably. This is a residual of observing ordinary
append files without a managed sequence protocol. Records split only at newline.
Raw carriage returns do not end a record. Two consecutive passes that leave
complete newline data without advancing the cursor report `cursor_stalled`,
separately from the default history gap. An unterminated tail present across two
collection passes reports `partial_record` even when the initial history gap is
already set. Completion clears that partial-record indication. This diagnoses
incomplete bytes without claiming that the writer is dead.

**Fact.** The optional status export follows
[GOVERNOR_STATUS.md](GOVERNOR_STATUS.md). Identity, version, integer revision,
canonical timestamps and exact fields are checked. Missing, invalid, stale or
future exports yield unknown attention. Revision, generation or human-input time
regression also yields unknown and stays unknown for that process lifetime.
A fresh export with an explicit absence of human input measures age from the
operator-configured `enabled_at`. Missing export bytes never start that timer.
The export
claims human-input time, which takes precedence when present. Every attention
object carries `claimed = true`, including unknown results. A usable input claim
has basis `export_claims_human_input`. An explicit absence claim has basis
`export_claims_no_input_explicit_enablement`. These labels appear in both mail and
the client. They do not independently authenticate the source claim. Drought begins when age is
at least `drought_seconds` regardless of relay prose claiming work is running.
File timestamps and notice arrival times never establish human attention.
Work state, progress, stalled state and dispatch eligibility remain unknown or
unavailable because phase 1 files do not provide that evidence.

## Delivery and client reads

**Fact.** The daemon builds canonical bounded JSON with stable project order and a
content-derived identity that excludes `collected_at`, `age_seconds`,
`snapshot_revision` and the clock-derived quiet-hours flag. Revision remains in
the body for inspection, but unrelated managed events do not cause new digest
mail. Four unchanged collections therefore submit only once. Meaningful classification changes, including drought and staleness, still
submit a new digest. Delivery identifiers also incorporate the durable local log
revision so that a return to an earlier state can be reported. The maximum digest
is 48000 bytes. Client page cursors bind the full view, including its time fields.
The digest is screened against the governor project's configured disclosure terms
before durable normal harness mail is recorded for `destination`. Source relay
writers remain responsible for disclosure screening before exporting their data.
A storage or disclosure failure records no successful submission and is retryable.
Status reports a fixed collection or delivery error without including source text.

**Fact.** With unchanged content, a heartbeat smaller than 512 bytes replaces the
full digest after `heartbeat_seconds` without a new submission. The interval is an
integer from 60 through 2592000 and must exceed every collection interval. It
carries project count and a time slot, without source excerpts or attention claims.
Quiet hours suppress heartbeat submissions too. Content identity is recovered from
ordinary local harness mail on restart. The heartbeat waiting timer restarts with
the process and slot identifiers prevent repeats within the same slot. Sustained
restarts can delay heartbeats. Liveness does not establish source freshness.

**Fact.** Excerpts remain untrusted source text inside harness mail. A listed
disclosure term in any retained excerpt can block the entire digest until that
excerpt is displaced by newer notices. The operator checks the fixed delivery
error with `governor status`, inspects the source locally and corrects the managed
export or waits for newer notices to displace the excerpt. The operator must not
bypass screening or copy the blocked text into a report. Heartbeats are liveness
notices, not evidence that the latest digest passed screening. A blocked changed
digest is retried and can also defer heartbeats.

**Fact.** The existing operator relayer provides at least once delivery. Acceptance
is distinct from human reading. The message stays pending when its relay fails.
Only one undelivered governor digest is retained by the collector at a time. New
observations remain available to client reads while delivery is pending. Once the
older digest is accepted, the newest view can be submitted. Restart recovers a
pending harness digest from ordinary durable mail and reports source history as
unknown. A crash after relay acceptance but before its delivery event can repeat
the same message identifier. Collection cursors are deliberately not persisted.
Durable source cursor and event reconciliation belong to a future source protocol.

**Fact.** `dromon governor status` uses `governor_status` with no arguments and shows
collection availability, project count, pending notice and fixed error. It does not
record human attention. `dromon governor digest` uses `governor_digest` and returns
the same material as delivery, paged to four projects. Its optional `--cursor`
continues using the returned `next_cursor`. The cursor binds the canonical digest
identity and project offset. A changed view invalidates it. Restart from the first
page after a stale cursor refusal. Other arguments, unknown cursors and requests
when the governor is disabled are refused. Old daemons refuse the unknown operations.
The commands connect only to the governor project's existing local client socket.

**Residual.** These are observations at each project's `collected_at`, not live
managed status. A blocked host filesystem can delay the serial worker and shutdown.
No replacement worker is started and no hard wall-clock bound on kernel file access
is claimed. A client can still read the last completed view while that worker waits.
The normal event log retains delivered digests under its existing retention rules.
The source bounds do not bound the ordinary daemon state loading or startup scan
for undelivered governor mail. Steady-state delivery checks use bounded identifier
lookups rather than copying that state on every collection tick. A real foreign-owner
file test requires ownership-changing privileges that the agent sandbox does not
have. A simulated user identifier exercises the refusal branch, but does not
verify operating-system ownership changes or another user account.

## Two-project operator setup

**Fact.** The following inert paths are examples. Provision protected local files
and filesystem permissions yourself. No setup command below grants managed authority.

1. In each managed project configure an ordinary file operator relay under its
   protected state directory. Optionally enable its status export with a matching
   project identity. For project `alpha` the relevant project-file tables are below.
   Repeat for `beta` with its own paths and identifier.

```toml
[relays.governor_feed]
kind = "file"
path = "/srv/alpha/.dromon/operator.jsonl"
[operators.ana]
relay = "governor_feed"
[governor_status_export]
project = "alpha"
path = "/srv/alpha/.dromon/attention.json"
```

2. Create a separate governor project without any model lines. Configure only the
   exact provisioned source files and an outbound relay of its own. Set `enabled_at`
   explicitly when enabling observation. Adjust intervals and quiet hours as needed.

```toml
version = 1
[relays.local]
kind = "file"
path = "/srv/governor/.dromon/digests.jsonl"
[operators.ana]
relay = "local"
[governor]
destination = "ana"
allowed_paths = [
  "/srv/alpha/.dromon/operator.jsonl",
  "/srv/alpha/.dromon/attention.json",
  "/srv/beta/.dromon/operator.jsonl",
  "/srv/beta/.dromon/attention.json",
]
quiet_start_utc = "22:00"
quiet_end_utc = "07:00"
heartbeat_seconds = 3600
[[governor.projects]]
id = "alpha"
relay_path = "/srv/alpha/.dromon/operator.jsonl"
status_path = "/srv/alpha/.dromon/attention.json"
enabled_at = "2026-12-01T23:00:00Z"
interval_seconds = 300
drought_seconds = 86400
stale_seconds = 300
[[governor.projects]]
id = "beta"
relay_path = "/srv/beta/.dromon/operator.jsonl"
status_path = "/srv/beta/.dromon/attention.json"
enabled_at = "2026-12-01T23:00:00Z"
```

3. Use the ordinary operator-managed daemon lifecycle to load the configuration.
   Read `dromon --project /srv/governor governor status` and
   `dromon --project /srv/governor governor digest`. Follow the governor's own relay
   for accepted digests. Check explicit unknown reasons before relying on an alert.
   Remove the governor table and restart to disable collection. Stopping observation
   leaves managed projects unchanged and grants no release or dispatch.

## Port plan

**Fact.** `governor.py` holds validated data records, finite source bounds, cursor
transitions and deterministic digest construction. `daemon.py` owns the serial
worker, monotonic waits and normal durable mail. `cli.py` only renders read replies.
The Rust port can carry these records and transitions directly with explicit bounded
buffers. The Keleusma port can express each project scan as a bounded processor with
host file reads and durable mail as effects. Python JSON parsing and descriptor
operations are adapters rather than protocol authority. Neither port may turn a
relay body or unknown interval into an instruction or permission.
