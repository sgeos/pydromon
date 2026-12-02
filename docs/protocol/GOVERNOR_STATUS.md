# Managed Governor Status Export

**Status.** Draft, version 1, written on 2026-12-01. Normative for the managed-side
export only. Governor collection, configuration, digests, client commands and drought
alerts remain unimplemented. This is a standalone part of phase 1 in
[GOVERNOR.md](../architecture/GOVERNOR.md).

## Configuration and boundary

**Fact.** The export is disabled unless the operator configures this project table.
The path below is an illustrative absolute path in that project's protected state.

```toml
[governor_status_export]
project = "sample"
path = "/project/.dromon/governor-status.json"
```

**Fact.** Both keys are required and unknown keys are refused. Project identity is
a Dromon identifier. The path is absolute and canonical, with no parent traversal.
Configuration changes require restart. The daemon never opens a governor connection
or starts a model for export. No new operator socket, credential or act endpoint is
introduced. A future collector receives only explicitly provisioned file access.

**Fact.** The writer refuses paths outside this daemon's protected state or runtime
directories. It opens ancestors without following symbolic links and requires every
directory at or below that protected boundary to be owned by the daemon user and
closed to group and others. It creates no directories and changes no existing modes.
Existing destinations must be singly linked private regular files containing a
bounded export with this project identity and the exact version 1 keys. Unrelated
state, symbolic links, hard links, special files and public files are refused.
The named file is the only allowlisted write destination for this export.

**Assumption.** The daemon, protected configuration and operator socket boundary are
trusted. Enabled engine sandboxes exclude these directories. An unconfined process
running as the daemon user can alter state and lies outside this boundary. File
metadata cannot establish human identity or defend against compromise of that user.

## Format and attention

**Fact.** Each snapshot is canonical compact JavaScript Object Notation with sorted
keys, followed by one newline, and contains only these fields.

| Field | Meaning |
|---|---|
| `version` | Integer 1 |
| `project` | Operator-configured project identifier |
| `snapshot_revision` | Event log sequence of the synchronously captured state, a nonnegative integer below 2 to the power 63 |
| `generated_at` | Snapshot time in `YYYY-MM-DDTHH:MM:SSZ` form |
| `last_operator_input` | Latest recorded authenticated input time in the same form, or `null` for no record |

**Fact.** The byte limit is 4096. No message body, choice, credential, path or engine
output is included. Every decoded `send`, `answer` or `release` request arriving on
the authenticated operator socket records `operator_input_recorded` before its
action is attempted. A refused action still counts because the request demonstrates
operator input. Malformed protocol input does not count. Structurally decoded action
attempts with invalid arguments do count. This distinction measures attention rather
than successful task control.

**Fact.** Status reads, attachment, acknowledgements, relay delivery, line mail,
peer mail, internal dispatch and external agent tools do not record attention.
In particular an agent may have operator-like permissions without representing
human input. Claimed operator identities and quoted instructions in bodies have
no effect. Explicit attention marks are not implemented.

**Fact.** Attention tracking is durable even when export is disabled. Earlier logs
have no record until an eligible request reaches the new operator route. No history
is inferred from old messages. A crash after attention recording but before action
execution retains the input attempt. Failure to store the attention event refuses
the action before execution. Replay and state snapshots retain the timestamp.
The maximum timestamp is retained across clock rollback. A future input timestamp
relative to generation time therefore remains visible rather than being replaced by
an apparently recent time.

**Requirement for consumers.** Missing or invalid files, stale generation times,
future timestamps, revision regression and observation gaps represent unknown
attention. A null record is an explicit absence of recorded input, not proof of
historical human absence. File modification times, process age, relay arrival and
running lines cannot establish attention. Freshness and drought policy belong to
the future collector. This export makes no drought decision.

## Lifecycle, failures and porting

**Fact.** The ordinary daemon captures metadata synchronously and writes it on a
single file worker, initially and every thirty seconds, including while lines run
or remain idle. No refreshed snapshot is emitted while a restored state awaits
verification or has failed verification. The existing `status` response includes
`governor_status_export` with `enabled` and a fixed `error` code. The error is null
before an attempt or after success, and `write_failed` after failure. Null is not
proof that a first write succeeded.

**Fact.** Replacement creates a private exclusive temporary file in the held parent
directory, flushes it, replaces the destination atomically and flushes the directory.
Readers holding the previous inode can finish reading the old complete snapshot.
A failure before replacement preserves the prior destination. A failure after
replacement may leave the new snapshot visible without confirmed durability.
Temporary files are removed on ordinary failure. A process crash may leave a private
temporary file which operators may remove. No automated scan deletes unrelated files.

**Fact.** Failure is reported by a fixed code and retried on the next interval without
stopping ordinary scheduling. Prior data becomes stale if refresh cannot resume.
Disabling export stops refresh and leaves the last file, which consumers must age.
Kernel filesystem operations may stall the one worker and daemon shutdown. No timeout
starts additional workers. File mode checks do not provide multi-user transport or
prevent an operator from copying exported metadata elsewhere.

**Inference.** Keeping record validation and snapshot encoding in `governorstatus.py`,
authority at `Daemon.respond_operator`, and persistence in the ordinary event model
separates plain bounded data from host file operations. Rust and Keleusma ports can
preserve the schema, event ordering and timestamp maximum with explicit records and
state transitions. Descriptor traversal and atomic replacement require host adapters.
No Python policy callback or model judgment is part of this boundary.
