# Restart to Upgrade

> **Navigation**: [Protocol](./README.md) | [Documentation Root](../README.md)

**Decided by the operator on 2026-10-27.** It is always possible to close and reopen the
harness so that every line's session migrates to the latest installed version. Running
turns finish first or are interrupted, at the operator's choice. Sessions resume
afterwards. The request is specified in [`CLIENT.md`](CLIENT.md), the event in
[`EVENT_LOG.md`](EVENT_LOG.md), and the safe point in [`PRIORITY.md`](PRIORITY.md). This
document gives the behaviour.

## The drain

A `restart` request begins a drain. From the request on, no turn of any line starts and
no scheduled wake fires. Mail, task notes and wakes that would start a turn wait in the
event log for the restarted daemon. Requests from clients and the tools of running
turns keep working.

| Mode | Running turns |
|---|---|
| `wait`, the default | Each ends by itself |
| `interrupt` | Each is asked to end at its next safe point, the point priority mail uses. The engine reports the turn and keeps its session. A hibernated line's turn is interrupted too, since the operator asked for it |

A drain is bounded by `wait_seconds`, a whole number of seconds, 600 by default and at
most 3,600. Once no turn
runs, the daemon stops as `stop` does and starts its successor. A turn still running at
the bound is one whose interrupt could not be honoured, such as a turn in one long tool
call or a turn that makes no tool call, since the safe point comes only after a tool
result or at the end of a message without a tool use, and the restart is then
abandoned. Turns start again, the line's activity says
so, and the daemon's `status` gives the reason under `restart`. No turn is cut part
way. An operator who must end turns at once sends `stop` and then starts the daemon.

**Priority mail during a drain.** A priority note takes the safe point first, as it
would without a restart, and waits for the successor with the rest of the line's mail.

## Background tasks

Stopping the daemon closes every kept engine connection, which stops the background
tasks running in it. A restart is refused, before it drains and recording nothing, while
any kept session runs background tasks, unless the request gives `end_tasks`. A drain
without `end_tasks` is abandoned if such tasks have begun by the time no turn runs.

## The note that a restart ended a turn

A turn that ended at a safe point for the restart leaves the line a `restart_noted`
note, from the line to itself, as the turn ends. The successor delivers it like any
note, so the line is woken and its work continues in its resumed session. Its header in
the prompt and in `list_mail` says `a daemon restart ended your last turn at a safe
point`, and the body names the operator who asked. The turn it starts counts as
autonomous toward the line's limits. A hibernated line's note waits until it is awakened.

A turn asked to end whose restart was then abandoned, before the turn's report arrived,
leaves a note that says the restart was abandoned, which wakes the line in the same
daemon after its cooldown.

**A turn asked to end whose report names another reason, or none.** **Round 16,
item 3, and its review's finding 1.** The note follows the reason the turn's report
names, and never the reason last recorded for the turn's redirect. Every engine keeps
the first interrupt of a turn and ignores any later one, so priority mail or a change
of access asked at a later safe point of the same turn had taken the note away from a
turn the restart did end, and the line sat idle after the restart until it was
mailed. Inference, not observed, is that this was the path in the field. A turn whose
report names another reason was stopped by its driver or its engine before the
restart's ask took effect, as a Pi turn past `max_turns` is, though a safe point the
engine still dispatched recorded the ask. It leaves no note, so a line that was
stopped for a reason of its own is not woken, and the engine's stop note, which does
not wake, tells it why. A report that names no reason was not ended by the restart
either, and leaves no note.

A turn asked to end that failed or raised leaves no note. A failure holds the line and
asks an operator, or leaves it failed where it mailed an operator in the turn, and a
note, as new mail, would clear that failure and wake a broken engine again unseen. A
turn an operator cancelled raises, and leaves no note either.

A turn that ended by itself during a drain in the `wait` mode leaves no note, since
nothing was asked of it.

## The successor

The draining daemon starts its successor itself, once it has closed its sockets and
released its lock, so the successor never finds the lock held and a client that leaves
early does not stop the restart. The successor runs `python -m dromon.daemon` on the
interpreter the daemon runs on, which loads the code installed now, with the project,
the runtime directory and every option the daemon's own command line gave. It reads
the event log as any start does, so the following survive.

| Kept across a restart | Because |
|---|---|
| Each line's engine session | It is in the log as `line_session`, and the next turn resumes it |
| Hibernates | They are in the log as `line_hibernated` |
| Scheduled wakes | They are in the log, and one that fell due during the drain fires at the successor's first tick |
| Mail and notes | Undelivered messages start in the successor's post office |
| Holds and questions | They are in the log |
| Leases | They are in the log from 2026-10-31, each until it expires |
| Supervised runs | They are in the log from 2026-10-31, and their supervisors run in sessions of their own, so a run outlives the restart and is reconciled once the successor starts, as [`RUNS.md`](../architecture/RUNS.md) specifies |

The following do not survive, as for any stop. The counts of priority mail
against the rate limit, kept engine connections and their background tasks, and the
activity that attached clients show.

**A successor that does not start.** The old daemon writes the reason to `dromond.log`
and exits, and no daemon runs until `dromon start` succeeds. On 2026-10-31 a restart
onto new rules left the project with no daemon for about eight minutes, because the new
code refused the project for two lines that existed only in the event log, which an
offline check of the project file could not see. The preflight below exists to catch
such a refusal while the old daemon still serves.

## The preflight

**Asked for by the operator on 2026-10-31.** Before `dromon restart` sends anything that
stops the running daemon, it runs the installed code's own start checks against the
live state, and refuses the restart when they fail, printing the new code's own
message and leaving the old daemon running.

- **How.** The client reads `status`, whose `options` give the running daemon's
  command line, and runs `python -m dromon.daemon --project ROOT --runtime-dir DIR
  OPTIONS --check --check-engines` on its own interpreter, which loads the code installed now, as the
  successor will. The check is `run` in `dromon.daemon` itself with `check_only`, so
  every check a start makes is a check of the preflight, in the same order, and a
  check added to a start later is covered without a second list to keep.
- **The event log is read, never written.** The check copies the log, as the next
  item describes, into a new directory, mode 0700, under the runtime directory, opens
  the copy, lets whatever a start appends go to the copy, and removes the directory
  when it ends. Each range is read in one statement, which sees committed events
  only, so a copy taken while the old daemon writes is consistent. The copy holds message bodies, so it is never
  placed outside the runtime directory.
- **A preflight can briefly delay the daemon's writes.** The log keeps SQLite's
  rollback journal, in which a reader's lock keeps a writer's commit waiting.
  SQLite's online backup starts again whenever the source is written between its
  steps, so on a busy, large log it would never finish, as audit's re-review of P1
  found. The copy is therefore made from the schema and the rows, decided by the
  operator on 2026-10-31. The schema's statements and its version are copied
  exactly. The newest sequence number is read once, and the events up to it are
  copied by sequence number in ranges of at most 2,000 events and about 1 MiB, each
  read through one cursor closed before the range is written, with a pause of 1
  millisecond and no lock after it. A body may be up to 1 MiB, so the byte bound is
  what keeps a range short. A range stops at the event that reaches it, so it reads
  at most a little over 2 MiB, and always one event. The events table is append
  only, so a range once read never changes, and an event the daemon appends during
  the copy lies above the bound and is left out, as anything recorded during the
  drain is. The copy finishes in at most as many ranges as there are events, and a
  commit of the running daemon waits at most for one range to be read. The live log
  is attached read-only, since a copy's own write transaction would otherwise take
  the live log's write lock too, and a test pins this.
- **Leftover copies are swept.** A check removes its own directory as it ends. A check
  the client kills at its bound cannot, so the client sweeps the preflight directories
  after a timeout, each check sweeps those older than the bound, and each start, which
  holds the lock, sweeps them all, decided by the operator on 2026-10-31 after audit's
  finding P2. Only directories whose names begin `preflight-` are removed, never a
  link. **Assumption.** Two clients checking at once are rare. One whose check times
  out sweeps the other's copy too, which makes the other check fail, closed.
- **The interpreter and the environment are the daemon's.** The successor runs on the
  old daemon's interpreter with the old daemon's environment, which `client.start`
  passes on. **Round 14, item 6.** The client therefore also asks the read-only
  `start_context` request, served on the client socket only, for the daemon's
  interpreter and its values of `DROMON_REGISTRY_DIR` and `SSH_AUTH_SOCK`, the
  variables a start's checks read, and runs the check on that interpreter, with
  the client's environment but those two variables as the daemon has them, a
  variable the daemon lacks removed. An interpreter that is not an absolute path,
  or an answer naming another variable, is not used. A daemon from before this
  gives no `start_context`, and the check then runs on the client's interpreter and
  environment, as before, which the client says. **Assumption.** No other variable
  changes what a start's checks decide, since `HOME` is the same user's and the
  runtime directory is passed on the command line.
- **A secret exported again does not reach the successor.** **Round 16, item 6.**
  Another project replaced a secret its project file refers to, exported it and
  restarted, and a line still presented the old value. Only a stop and a start
  picked up the new one. The cause is the bullet above. The successor inherits the
  running daemon's environment, and the engine expands each `${NAME}` from the
  daemon's environment at each turn. The client now warns, before it asks for the
  restart, of each name a line is granted whose value in the client's own shell
  differs from the running daemon's, an unset one included, and says that only
  `dromon stop` and `dromon start` from that shell use its values. The restart goes
  on. To compare, the client asks `start_context` without arguments, which lists the
  granted names in `secret_names`. It then sends a fresh random key of 32 bytes with
  the HMAC-SHA256 of its own value of each name under it, the daemon digests its own
  value under the same key, and answers only `same`, `differs` or `not_granted` for
  each name. No value crosses the socket, and nothing comparable leaves the daemon.
  **Review of 16de365.** The first form had the daemon return its own digests under a
  key the caller chose, which let whoever held the client socket test guesses of a
  value offline without limit. No request otherwise returns a granted value, so the
  assumption that the holder could learn it anyway did not hold, and the exchange
  was inverted. A key that is not exactly 64 lowercase hexadecimal digits, a name
  not in the form a line's `secrets` takes, a digest in another form, or more than
  256 names is a bad request, where an odd length once raised past the handler and
  dropped the connection. A name no line is granted is answered `not_granted`
  without its value being read, so no other variable can be probed.
  **Decided here and accepted by the operator, over carrying the client's values
  into the successor.** Carrying would put secret values in a request and in the daemon's
  restart plan, and would leave a daemon whose environment is two shells' mixed,
  in which a name the restarting shell lacks would either keep the old value or be
  removed, neither of which the operator asked for. **Residuals.** Only names the
  project file granted when the daemon last loaded it are compared, so a name
  granted since, which the successor reads from the same old environment, is not.
  `dromon reload` reads the project file again but not the environment, so it
  keeps the daemon's values too, and gives no warning. A daemon from before this
  lists no names, and the client then says that a changed secret is not found. Each
  comparison still tests one guess for each granted name, so a holder of the client
  socket could guess online, one request at a time. That holder has operator
  authority, as [`CLIENT.md`](CLIENT.md) records, and no request rate is limited.
- **The reason.** The client prints the check's lines that begin `dromond:`, which are
  the reasons a real start prints, or else its last line, as for code that does not
  import.
- **Its bound.** The check may take 1800 seconds. Each engine startup has a
  90 second deadline within that total. A timeout refuses the restart.

| The check covers | Because |
|---|---|
| Code that does not import | The check runs the installed daemon module |
| The runtime and state directories and the peers' token store | They are checked as a start checks them |
| The project file, its sandboxes, working directories, plugins, `[git_ssh]` table, engine tables and disclosure list | They are read and checked as a start reads them |
| An event log the new code refuses, such as an unknown schema or an event it cannot decode | The copy is opened and replayed by the new code |
| A file that contradicts the log, a line's model or strategy, its roles, the one-writer rule, a required sandbox a line created by a client lacks | These are checked against the copy's state, which holds the lines only the log knows |
| Applying the file's lines, roles and peers | They are applied to the copy, so an event the new code would reject is found |
| The operators' relay routes | They are checked as a start checks them before its sockets |

| Only a real start reveals | Because |
|---|---|
| The lock | The running daemon holds it, so the check does not take it |
| Operator sockets, the TLS listener and peer connections | The check makes only a private tool discovery socket and never removes the running daemon's sockets |
| The open-federation registry | Registering would meet the running daemon's own entry, so the check does not write it, and the refusals of a name on the disclosure list or a registry inside the project are found only at the start |
| The fleet index | A check writes nothing of the operator's, so it neither makes the index nor writes an entry in it, and a failure to make or write it is found only at the start, which starts unlisted then, as [`FLEET.md`](../architecture/FLEET.md) gives |
| The teacher | Bringing it up loads a model, so the check does not |
| Recovery, the survivor scan and the process-table probe | They run in `serve`, or touch the process table, which the check does not |
| Model responses and post-prompt checks | Startup checks send no prompt and cannot verify a model response or checks requiring one |
| What the drain records | The copy is taken before the request, so mail, lines or roles recorded during the drain are not checked. A line created during a drain can still make the successor refuse |
| The rest of the daemon's environment | From round 14, item 6, the check takes the daemon's `SSH_AUTH_SOCK` and `DROMON_REGISTRY_DIR`, but any other variable is the client's, so a refusal that depended on one would differ. None is known to. From round 16, item 6, a granted secret that differs is warned of, but the successor still runs with the daemon's value |
| An installed checkout that moves after the check | The successor loads what is installed when it starts |
| Another interpreter's installed code, with an older daemon | From round 14, item 6, the check runs on the daemon's own interpreter. A daemon from before that does not name it, and the check then runs on the client's |

**Compatibility.** A daemon from before 2026-10-31 gives no `options`, and the check
then runs with none, which can differ from the successor's command line only in the
limits, operator, tick and held wakes, all of which the check validates the same way.

## `dromon restart`

The command reads the daemon's `pid` and commit, from round 14 asks `start_context`,
runs the preflight, sends `restart`,
and polls `status` four times a second until a daemon with another `pid` answers. It then prints the successor's commit and the commit before, and says when
they are the same. From round 14 it also prints the commit the successor's checkout
holds, and warns when that differs from the commit it loaded, which narrows the gap
of a checkout that moves after the check, since the operator then sees that the
daemon does not run the code checked out now. It fails when the daemon refuses the request, when the restart is
abandoned, and when no successor answers within the wait and 70 seconds more, which
covers the shutdown and the successor's start.

## Failure modes

- **A crash during the drain.** The drain is held only in the daemon's memory. A crash
  leaves no restart pending, and the next start recovers lines left running, as after
  any crash.
- **A crash between the stop and the successor's start.** No daemon runs, and the event
  log is as a stop leaves it.
- **The installed code is the code that runs.** A successor runs whatever is installed
  when it starts, which can differ from what the operator reviewed if the checkout moves
  during the drain. `line_status` and `status` name the successor's commit, so a report
  can cite it.

## Porting notes

The drain is one optional record with a deadline on a monotonic clock, and the daemon's
watch is a poll bounded by a count derived from the wait. Starting the successor is a
detached spawn after the lock is released. A Rust or Keleusma daemon makes the same
spawn, or leaves the start to a supervisor where the platform has one. The preflight is
the start path with a flag that swaps the log for a copy and stops before the first
side effect outside the copy, so a port keeps one start path, not two. The copy is the
schema and the events below a sequence bound read once, which a port with any store can
make.

## Engine startup preflight

Fact. Restart preflight now includes `--check-engines`. An operator can run
`dromond --check --check-engines` or `dromon check-engines` outside engine sandboxes.
Plain `dromond --check` retains its static checks without launching engines.
Hibernated and retired lines are skipped with an explicit note before their
worktrees or engine configurations are opened. They cannot refuse a restart.
Each remaining effective line in the copied state is built through the production factory,
including lines recorded only in the event log and the current role access policy.
The check reports each supported line and engine as passed or failed.
Fact. Engine failures use fixed reason codes named `startup_timeout`,
`engine_refused`, `engine_io_failed` or `engine_start_failed`. Raw exception text,
exception type names and captured engine standard error are not printed. The whole
result record is screened against the configured disclosure list before printing.
A match or screening failure withholds the diagnostic. This also withholds the
line and engine names when they match. The operator client accepts only the fixed
result and skip record formats and screens them again, withholding other child
output, including raw diagnostics from an older daemon. Its own subprocess errors
use fixed reason codes. A configuration or disclosure list that cannot be read
refuses the check without printing the raw error.

Residual. This intentionally loses detailed startup errors and captured standard
error in the public check output. Named reason codes identify only a failure class.
Static fallback wording is public and does not include adapter-supplied content.
Restart preflight without the operator `check-engines` output mode retains its
existing diagnostics and is not covered by this client output restriction.
Cursor and Antigravity have no no-prompt startup check. They are reported as not
checkable and skipped without refusing restart before adapter construction.
Their launch arguments and configuration remain unverified by preflight. Any failure refuses
restart before the client sends its restart request.

**Round 19, item 1. A start time that does not read.** A record whose harness's start time
cannot be read, while the process is there, is kept for the next sweeps, up to ten, with the
count written into the record as `start_retries`, so a restart of the daemon continues the
count. Nothing is signalled meanwhile. The record is removed at once when the time reads and
differs, when no process holds the pid, or when it has none to read, as a record written
before round 18. **Residual.** The count is of sweeps and not of time, so a failure that
outlasts ten sweeps, which come at least as often as the scheduler's rest, ends the
protection, in the safe direction, as the record is removed and the orphan is left to the
operator.

**Round 18, audit's finding, 2026-11-18. Records written before the upgrade.** The
sweep signals a harness only when its record carries the harness's start time and the
process now holding the pid started then. A launch record written by a launcher that started
before round 18 has no start times, so the first restart onto this version reads it as
follows. If its launcher is still in the process table the record is left, its engine goes
on, and the launcher is taken as running. If its launcher has exited the sweep signals nothing,
says in the record's `skipped` text that it has no start time, and removes the record, so an
orphan of the old version is left to the operator to end. This ends as those engines end, and
no record written by this version lacks the times, except where the harness had already
exited when the launcher read them. The smoke check's verdict asks `launcher_running` with the
record's start times, as the sweep does.

**Round 18, item 1. The launch smoke check.** After the engine startup checks the
preflight runs `dromon.launchsmoke`. For each of the six engine kinds, and under both stop
policies, it starts a stand-in harness through the function that the engine's adapter
starts its harness with, so the same launcher and module command run, waits for the
launcher's launch record, and runs the daemon's own sweep, `launcher.sweep_launches`,
twice while the launchers live. A launch survives when the sweep ended nothing, removed
no record, and its launcher and harness still run and are recognised as running. It starts no
model, spends nothing, and its launches write their records to a private directory, so its
sweep cannot reach a process that is not its own. A launch that does not survive refuses
the restart and names the kind and the policy. **A process table that cannot be read.**
Where `ps` cannot run the sweep touches nothing, so the daemon is safe, but nothing was
shown, and the check prints `UNVERIFIED` with the reason and does not count it as a pass.
The preflight then goes on, since it runs outside any sandbox and a limit of the machine
it ran on is not a reason to refuse a restart. **Why it exists.** Pull request 157 changed
the command that starts the launcher, and the sweep then took every live launcher of a
Claude Code or Grok line for an exited one and ended its engine. No gate saw it, because none
kept a launched engine alive past a sweep. **Limit.** Claude Code's start is run from the
launcher script and the environment of `engine.launch_environment`, not through the Agent SDK,
which would need a model.

Fact. Codex reuses launch preparation, initialization, account reading, fresh thread
creation and isolation checks. Grok reuses home and profile validation,
initialization and fresh session creation with its model and server checks.
Pi reuses credential checking and session state inspection. Claude Code connects
through the same Software Development Kit factory and control initialization as a
turn. Every adapter closes before sending its first prompt. Unsupported adapters
are refused rather than tested with a model turn. Kept connections are closed too.

Fact. The engine arguments, permissions, environment construction and tool schemas
come from the turn startup paths. Grok and Codex checks open fresh sessions so they
do not compete with active resumed sessions. Bridge based engines use a private
runtime socket and fresh tokens in the copied state. The socket allows discovery
only. In process Dromon tool handlers also refuse every call during the check.
Launch reports belong to the private check directory. The live event log and the
running daemon sockets are not modified.

Fact. Launching can create engine session records and execute ordinary engine
startup hooks or start configured Model Context Protocol servers. The check does
not issue a model query. It does not prove that third party startup code is free
of effects or spending. Operators should run it with the same trusted engine and
server configuration that they intend to restart.

Fact. Claude Code emits its later `system/init` evidence with a prompt. The check
therefore verifies its control initialization but cannot verify the model,
credential and tool evidence carried only by that later message. Checks after a
prompt and real model responses remain turn time checks. Scripted regression
servers cover rejected launch arguments and rejected Model Context Protocol
configuration merges. These tests do not establish installed engine compatibility.

A turn report naming the restart reason is recorded as ending at a safe point for
the restart even if another redirect has since overwritten the pending reason.
This produces the restart note without an additional driver-stop note. Reports
naming another stop or no stop retain their own outcome.

Fact. The Codex smoke check passes its own freshly generated stand-in explicitly
to the process wrapper shared with normal launches. It does not use the normal
line executable resolver, which deliberately refuses executable files in temporary
or line-writable directories. No line configuration can select this smoke entry
point or supply its command. Recording tests similarly inject their known stand-in
when they exercise process framing rather than executable selection.

## Source separated startup notes

Fact. Engine checks give the checking daemon an inherited anonymous file descriptor
for its own notes. The daemon removes the descriptor variable from its environment
and marks the descriptor non-inheritable before starting engines. Daemon note
calls use that channel while engine and child standard streams remain separate.
The client screens the notes against the disclosure list. The daemon writer
limits the channel to 65536 bytes, including newlines and UTF-8 encoding. If a
note would exceed the budget, it replaces the accumulated content with a fixed
oversized marker and ignores later notes. Writes share a lock so concurrent notes
cannot bypass the budget. The client also rejects oversized channels defensively
rather than exposing a truncated diagnostic.
Unrecognized standard-stream output remains withheld. A text prefix does not make
an ordinary child message a daemon note. Results come only from the descriptor. Result-shaped child output is withheld
even when its text matches an older startup result.

Inference. This separates sources within the child process tree. It does not
authenticate against another process running as the operator or protect against a
compromised daemon. A descriptor setup failure refuses the check. Startup checks
from older executables can still have ordinary notes withheld because they do not
write the separate channel. Normal restart checks without displayed engine output
retain their existing diagnostic behavior.
