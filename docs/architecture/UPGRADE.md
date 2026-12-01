# Upgrading a Project from an Old Revision

> **Navigation**: [Architecture](./README.md) | [Documentation Root](../README.md)

**Round 18, item 1, asked for by the operator.** A project can run a daemon pinned to an
old revision of Dromon for a long time, and there was no supported way to move it to a
current one. [`RESTART.md`](../protocol/RESTART.md) moves a running daemon to the code
installed beside it, a few commits on, and its preflight runs the new code's checks
against the live state. A jump across many rounds needs more, since it changes the
event log's format, the project file's rules and the engines, and since a return to the
old revision may be lost once the new daemon writes. This document is the supported
procedure. `dromon upgrade-check` is the command that backs it, and
`src/dromon/upgrade.py` describes its checks in full.

Two revisions are named throughout. **FROM** is the commit the project's daemon runs
now. **TO** is the commit it moves to, a commit of `main` whose gate passed in
continuous integration.

## Account read failures after an upgrade

**Supported diagnostic.** Run `dromon check-engines --account LINE` against the
running daemon after installing and restarting on a revision that supports it.
[`CLIENT.md`](../protocol/CLIENT.md) defines its privacy rules and bounds. The check
uses a fresh engine with the line's effective startup settings and preserves shared
sessions and configuration. It sends no thread request or model request. It checks
one Codex account and does not test a model turn, tool isolation or provider health
over time. Claude Code has no equivalent supported account read.

**Cancellation ownership.** The account deadline does not cancel the owned launcher
cleanup task or detach the server listing worker. The diagnostic slot remains held
until each finishes, including after repeated cancellation. Launcher termination,
kill and reap waits keep their existing bounds. Standard output and standard error
are drained with a separate ten second bound even when launcher cleanup fails.
Standard input is closed. A client timeout can precede completion of this cleanup.
Scripted tests cover cancellation at each cleanup stage and a blocked listing
worker that later succeeds or fails. They do not prove operating system reaping
under a stalled kernel or successful termination of every descendant after a
reported launcher failure.

**Fact from a scripted test.** Code `-32603` with the message about invalid workspace
requirements is handled at `account/read` before a turn receives its task. The
reported failure has not been reproduced against a provider here. A successful check later
establishes only that this invocation succeeded. **Hypothesis.** An intermittent
provider failure can explain that difference, but a later success does not prove
the cause or rule out local configuration or account state changes. Preserve the
sanitized code and message and the installed versions when reporting the failure.
Do not clear sessions or replace configuration solely on that hypothesis.

**Residual.** Automatic transient retry holds remain a separate change. Ordinary
turns currently follow the generic refusal and failed-turn hold described in the
client protocol. The account diagnostic performs one attempt and changes no retry
policy.

## What decides the outcome

**Whether TO opens FROM's log.** **Fact, from the codec's rule.** Every change to the
log is one way and adds, a kind, a field or a value, so code at TO reads every kind,
field and value an older revision wrote. A log opens under TO unless it is damaged or
holds a change TO does not know, which happens only where FROM is newer than TO.
`upgrade-check` does not rely on this rule. Its `replay` check opens a copy of the log
with TO's own code and replays every event, so the answer is observed for the log in
question.

**Whether TO uses FROM's snapshot.** A snapshot beside the log carries the state
version of the code that wrote it, the digest of the set of files in
`src/dromon/statechanges/`. TO uses it only where its own version is the same and a
full replay agrees with it. Otherwise TO ignores it once, replays the whole log, which
is always correct, and writes its own. Revisions before round 15 wrote no snapshot.
The `snapshot` check says which case holds.

**Whether a return to FROM stays possible.** The rollback floor table in
[`EVENT_LOG.md`](../protocol/EVENT_LOG.md), with the fragments under
[`floors/`](../protocol/floors/README.md), names each one-way change with its floor, the
first commit of `main` that opens a log holding it. FROM refuses the whole log, and
starts nothing, once the log holds any change whose floor FROM does not contain. The
`floor` check lists those changes. **Inference, from the table.** Several of them, such
as `line_cost_recorded` and the failure fields of `line_turn_ended`, are written with
every turn, so the first turn under TO is taken to end any return to FROM on the live
log. A return is then made from the copy taken before the upgrade, as the last section
gives.

## Before the upgrade

1. **Record FROM.** Read `git rev-parse HEAD` in the checkout the daemon runs from. From
   round 14 `dromon status` names the daemon's commit as well. Keep the commit with the
   copies below.
2. **Choose TO.** Take a commit of `main` whose continuous integration passed, and read
   `CHANGELOG.md` between FROM and TO for changes of the project file and the engines.
3. **Read the machine.** Run `machine-status`. The copies below need about three times
   the size of `.dromon/events.sqlite` in free space, and the check replays the whole
   log, so a large log is checked while the machine is quiet.
4. **Note what is open.** With FROM's client, read `dromon status` and
   `dromon questions`, and note the held lines, the open questions, the running runs and
   the leases. They are in the log and survive the upgrade, and the `held` check names
   the lines that come back held.

## Testing TO against copies

Nothing here touches the running daemon or its checkout.

1. **Install TO apart.** Make a separate checkout of TO, such as with `git worktree add
   DIR TO`, and run `uv sync --locked` in it. The running daemon's checkout is not moved,
   since a daemon that restarts or loads a module later would load TO's code from it, as
   the failure modes of [`RESTART.md`](../protocol/RESTART.md) say.
2. **Copy the state.** Make a directory with mode 0700 outside every line's reach,
   since the log holds message bodies and answers, and copy into it
   `.dromon/events.sqlite`, and where they exist `.dromon/events.sqlite-journal`,
   `.dromon/events.sqlite.snapshot`, `.dromon/events.sqlite.sealed` and
   `.dromon/dromon.toml`. **Review of `513928b`, finding 4.** Copy with the daemon
   stopped, after a clean `dromon stop`, when a plain copy is consistent. Do not use
   `sqlite3 ".backup"` on a running daemon's log. SQLite's online backup starts again
   whenever the log is written between its steps, so on a busy log it may not finish,
   and its read lock keeps the daemon's commits waiting, as `eventlog.snapshot`
   records. Where the daemon cannot be stopped yet, point `upgrade-check --from-log`
   at the live log itself. It copies in bounded ranges with the source attached
   read-only, as `dromond --check` does, and writes nothing beside it.
   **After a crash.** A daemon killed while it committed leaves
   `.dromon/events.sqlite-journal`, a hot journal, which the next open rolls back.
   Copy it with the log, under the same name beside the copy. A log copied without its
   hot journal can be torn. `upgrade-check` rolls the journal back inside its scratch
   directory, as a start would, and its `copy` check warns that one was there. A log
   in SQLite's write-ahead mode, which Dromon never writes, is copied with its `-wal`
   file in the same way.
3. **Give the worktrees.** The project file's working directories resolve under a
   project root. `--root` may name the live root, which the check only reads, as a test
   shows, or a copy of it holding the worktrees, without `.dromon`.
4. **Run the check** from TO's checkout.

   ```sh
   uv run dromon upgrade-check --from-log COPY/events.sqlite \
       --project-file COPY/dromon.toml --root ROOT --from-commit FROM
   ```

   It copies the copy again into a private scratch directory, which it removes, and
   never writes the file it is given, anything beside it, the root or the repository.
   It makes no socket, takes no lock of the daemon's, builds no engine and asks no
   daemon anything. `--json` prints the same checks as JSON. Its exit code is 0 when
   no check failed and 1 otherwise.

   **A killed check.** **Review of `513928b`, finding 3.** The scratch directory,
   `dromon-upgrade-*` in the temporary directory, holds a full copy of the log. A check
   killed with `kill -9` cannot remove it, so the next check run in the same temporary
   directory removes each such directory of the same user that no running check
   holds, and its `scratch` line names them. Until then the copy stays, mode 0700.
   After killing a check, run it again, or remove the directory by hand.

| Check | Fails or warns when | What to do |
|---|---|---|
| `scratch` | Shown only when it removed a scratch directory a killed check left | Nothing |
| `copy` | A file given is missing, or cannot be copied, which fails. A hot journal lay beside the log, which warns | Copy again. After a warning, keep the journal with every copy |
| `replay` | TO cannot open the log | Stop. TO is older than the log, or the log is damaged. Choose another TO, or restore an earlier copy |
| `snapshot` | A snapshot of TO's own version differs from a full replay | Stop and report it. A snapshot of another version only says it is ignored, which passes |
| `start` | TO's own start check, `dromond --check` on the copies, refuses, such as for a project file or sandbox TO no longer accepts | Change the copy of the project file until the check passes, then make the same change to the live file at the upgrade |
| `held` | Lines are held or hibernated in the started state, which warns | Plan their recovery, as below |
| `floor` | One-way changes are newer than FROM, which warns | Keep the final copy below, which is then the only way back |

## The upgrade

1. **Stop FROM's daemon.** Let running turns end, then run `dromon stop` with FROM's
   client. FROM's client is used, since a client and a daemon of revisions far apart may
   not share every request.
2. **Take the final copy.** Copy the state again, as above, now that nothing writes.
   This copy is the rollback point. Run `upgrade-check` on it once more. Copy also the
   launch records, the files `.dromon/left/*.launch`, into the same private directory,
   since the step after the upgrade on processes FROM started reads them and the first
   start under TO removes them. Each is a small JSON document naming the launcher's
   pid, the harness's pid, which is also its process group, and the harness's command.
   **Inference.** A clean stop sweeps the records of launchers that have exited, so
   the directory is usually empty after one, and records remain after a crash, a kill,
   or a launcher that outlived the stop.
3. **Move the checkout to TO**, and run `uv sync --locked` in it.
4. **Apply the project file changes** the `start` check needed.
5. **Check and start.** Run `uv run dromond --project ROOT --check`, which runs the same
   start checks on the live state, then `uv run dromon start`. `dromon status` then
   names TO's commit.

## After the upgrade

- **Held lines.** A line held before the upgrade stays held, with the question that
  holds it. A hold written by a revision before the hold cause was added, in #119,
  records none, which the `held` check shows as not recorded. Read the question, and once its cause is understood answer it, or
  run `dromon release LINE`. A hibernated line is awakened with `dromon awaken LINE`.
- **Lines held by their first turn.** An engine's adapter may have changed between FROM
  and TO, so a line's first turn can fail and hold it. The hold's question gives the
  cause. A line whose kept engine session cannot be resumed is started afresh with
  `dromon renew LINE`, which keeps its mail, brief and files.
- **Roles.** A role the project file no longer names is left as it was, and the start
  says so. Read `dromon role` and retire or update what is no longer wanted.
- **Processes FROM started.** **Fact, from the code of pull request 166.** From that
  pull request the daemon's sweep of launch records fails closed. It tells a process
  from another that was given the same pid only by the start times a launcher records,
  and a record written by a revision before it carries none. At the first start under
  TO, a launcher of FROM that still runs is taken as running and its record is kept.
  Once a launcher has exited, its record is removed and nothing is signalled, so an
  orphan of FROM's engines, such as a background process a tool started, is never
  ended by TO and is left to the operator. The daemon's output,
  `dromond.log` in the runtime directory, says so for each such record with
  `a launch record of LINE was not swept: the record has no start time for the
  harness`. A record kept for a running launcher is handled the same way at the
  first sweep after that launcher exits. A TO before pull request 166 still
  recognises a harness by its command, as FROM did.
  1. **List them.** A line's `list_processes` does not show them, since the mark it
     finds a line's processes by holds a token the daemon makes afresh in each run.
     Use `ps` outside every line, as the daemon's user.

     ```sh
     ps -e -o pid,ppid,pgid,lstart,command
     ```

     For each launch record copied before the start, the rows whose `pgid` is the
     record's `harness` are its harness's group. A descendant that left the group is
     found by following `ppid` from them, or by a parent of 1 with the engine's or a
     tool's command. A process is FROM's only if its `lstart` is earlier than FROM's
     stop.
  2. **End an orphan by hand.** A pid is reused, so read `ps` again just before
     signalling, and signal only a process whose pid, start time and command all
     still match. Send `kill -TERM PID`, then `kill -CONT PID`, which wakes a process
     its launcher left stopped. After some seconds read `ps` again, and send
     `kill -KILL PID` to what remains. A whole group is signalled with
     `kill -TERM -- -PGID` only once every member is confirmed. A process of another
     user, or one that started after FROM's stop, is not FROM's and is left alone.
  3. **When nothing was recorded.** Where `.dromon/left` held no launch record, the
     daemon has nothing to name, and a process FROM's engines left is found only by
     its command and start time in the same listing.

## Rolling back

- **Before TO has written a newer change.** Stop TO's daemon, move the checkout back to
  FROM, run `uv sync --locked`, and start. FROM opens the log only while it holds no
  change the `floor` check listed, so in practice only before the first turn.
- **After.** Stop TO's daemon. Move the live `.dromon/events.sqlite` and the files beside
  it aside, never deleting them, and put the final copy in their place. Move the
  checkout back to FROM, run `uv sync --locked`, and start. Everything recorded since
  the upgrade, mail, answers, holds and runs among it, is then absent from the log,
  though it stays in the file moved aside. Engine sessions that ran under TO kept their
  own history, so a line resumed under FROM may see turns its log does not record.
- **Never edit the log.** Removing the newer events by hand is refused by the log's own
  triggers and loses what they record. The copy is the supported way back.

## Residuals

- **What a rollback restores.** Only the log and the files beside it. The runtime
  directory, a supervised run that outlived the daemon, the registry entry TO wrote
  and the engines' own homes are not put back, and FROM reading a registry entry TO
  wrote was not tested. **Review of `513928b`, noted, not addressed in this change.**
- **A copy taken while the log is written.** The check copies a log in write-ahead
  mode, or one with a hot journal, byte for byte before opening it, taking it to be at
  rest. A copy of such a file taken while a process writes it can be torn, and the
  `replay` check then fails or copies fewer events.
- **What the check cannot find.** The `start` check is `dromond --check`, so recovery,
  the process table, engine sign-in and the first turns are not exercised, as
  [`RESTART.md`](../protocol/RESTART.md) says of the preflight. A line that fails only
  when its engine runs is found after the upgrade.
- **The floor is read from the repository.** It needs TO's repository with FROM in its
  history. A shallow clone, or an installation without its repository, reports the
  floor as unknown, and `--repository` names another. The check lists changes TO may
  write, not the ones it will.
- **What the check reads of the user's.** The start check reads what `dromond --check`
  reads, such as each Grok line's profile under the home directory, and the
  environment's credentials for lines that name secrets. It writes none of them.
- **Tested against one old revision.** `tests/test_upgrade.py` checks a log written by
  the code of `6567167`, from 2026-10-31. A log from another revision is checked by
  running the command on it, which is the procedure's point.

## Older sandbox profiles

**Fact.** The upgrade check replays copies but validates Grok profiles against the
live project root and its normal state and runtime directories. Set
`DROMON_RUNTIME_DIR` to the value used by the live daemon when that directory was
moved. Never add the check's temporary directories to a profile. No engine runs
against the copies. Engine launch checks cannot use this alternate path context.

**Fact.** Codex and Claude Code receive state and runtime denials, project and
worktree secret denials, and git and configured path write protections when Dromon
builds their engines. An older project file does not need to repeat those paths in
its own sandbox document. Explicit grants that conflict with those protections
still fail. An explicitly disabled Claude Code sandbox retains its documented
limitations.

**Fact.** Grok has no supported sandbox overlay. Dromon cannot add protections to
an existing operator-managed `sandbox.toml` without changing that file. Active
Grok lines therefore still require that their profile deny the live state and
runtime directories, fleet and federation paths, project and worktree secret
directories and the credential paths named by the diagnostic. Writers must keep
git metadata read-only. Every profile must keep configured instruction and
configuration paths and the denial hook directory read-only. The diagnostic names
the profile and the missing entries. Add those entries to that profile without
removing existing restrictions or replacing other profiles. A plain ancestor deny
covers its descendants. A glob is not treated as proof of that coverage.

**Fact.** A deficient profile used only by hibernated or retired lines produces a
warning naming each line, its profile and the repairs needed before awakening.
The start check reports a warning rather than a failure. An active line using the
same profile still fails the start. Awakening a deficient line refuses before the
awakening event is recorded. Ownership plans also validate a dormant destination
before recording their events. Retired lines cannot be awakened and must remain
absent from the project file under the existing retirement rule.

**Residual.** Grok profiles remain operator-managed and are checked again before
every turn. An external edit after the start or awakening can therefore refuse a
later turn. These checks do not establish the installed engine's live sandbox
behaviour. The existing Grok confinement limits still apply.

**Round 20 audit follow-up.** An empty `DROMON_RUNTIME_DIR` has the same meaning
as an unset value and selects the default `.dromon/run` directory. Existing lines
are checked using their current binding and effective configuration rather than
a declaration that a client may have superseded.

**Fact.** Only dormant Grok profile warnings change a successful start check to
a warning outcome. Other daemon warnings remain diagnostic notes in the start
detail. Host sandbox prerequisites therefore remain visible without changing
the outcome of checking whether copied state can start. A failed start still
fails the check regardless of its warnings.

**Fact.** Upgrade start validation uses live state and runtime protection paths
for file relay destinations, sandbox grants, declared line and role working
directories, Git SSH access and scheduler checks of replayed line configuration.
Grok profiles use those same paths. File relays still refuse destinations outside
the live state and runtime directories. Validation constructs routes without
forwarding notices. Copied logs, token stores, snapshots and check runtime files
continue to use isolated scratch paths. Registry and federation protections retain
their existing rules. No engine is launched in this mode.

**Residual.** This change corrects the protection paths used by existing checks.
It does not add a complete sandbox preflight for every replayed Claude Code line.

## Routine output bounds

**Round 21. Fact.** `dromon upgrade-check` bounds each default diagnostic to
1024 UTF-8 bytes in both text and JavaScript Object Notation output. The start
summary counts dormant profile warnings and lists at most eight affected profiles
and sixteen role override names. The held check gives held, hibernated and retired
counts. The floor check gives newer and unknown floor counts and whether ancestry
mismatches, when those counts can be established. An unavailable floor remains an
explicit warning or skip rather than a zero count.

`--verbose` preserves the full diagnostic for each check in either output form.
A truncated summary directs the operator to this option. The verdict and exit
status always use the complete validation results, including a failed start.
The presentation bound neither skips a validation nor changes its outcome.

**Residual.** Output capture during validation is unchanged and can still consume
memory proportional to the daemon's diagnostics. This change bounds presentation,
not the validation subprocess or its diagnostic production. A long summary can
omit names after the fixed list limits. The full diagnostic retains them.
