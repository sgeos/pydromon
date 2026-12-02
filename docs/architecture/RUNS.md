# Supervised Runs

**Status.** Task of 2026-10-31. Specified and implemented in `dromon.runs`, the
scheduler and the event log. This document is normative for the feature.

## Purpose

A line could already start a long command in the background, but nothing recorded who
owned it. A successor seat, or a daemon restarted while the command ran, could not tell
whether it still ran, how it ended or where its output went. A supervised run is the
smallest feature that closes that gap. It runs a command the project declares, records
the supervisor's process identity and start time durably, records a receipt when it
ends, and reconciles the record against the process table after a restart.

## The command

The project file declares the commands, and a line names one.

```toml
[runs.commands]
gate = ["./scripts/check.sh", "-m", "not socket and not live"]
device = ["./scripts/device-run.sh"]
```

Each command is an array, its program and its arguments, never a shell string. A line
passes no arguments, except the parameters the next section describes, so a name runs
exactly what the operator wrote. **Decided.** Free arguments, a working directory of
the line's choosing and an environment of the line's choosing are left out, because
each widens what a line can make the daemon run.

### Parameters a line supplies

**Task of 2026-11-05, item 3.** A line sometimes needs to rerun one suspect test
outside its sandbox, such as one that needs `ps` or a socket. A declared command may
therefore name parameters, each with a pattern the operator writes.

```toml
[runs.commands]
one_test = ["uv", "run", "pytest", "{test}", "-q"]

[runs.parameters.one_test.test]
pattern = 'tests/[a-z0-9_]+\.py'
description = "one test file under tests"
```

An argument that is exactly `{NAME}`, a lowercase name of at most 32 characters, is a
placeholder. Each placeholder must be declared under `[runs.parameters.COMMAND.NAME]`
and each declaration must have its placeholder, so a literal `{name}` is never left to
chance, the program itself may not be one, a placeholder appears at most once, and a
command has at most eight. `start_run` then takes `arguments`, an object giving a text
value for every parameter of the command and for no other, and a command without
parameters refuses any. `run_status` lists each parameter with its pattern.

**The trust argument.** A run executes with the daemon's authority outside every
sandbox, so a parameter is a channel from a line into an unsandboxed command. It is
kept narrow by these rules, each of which a test checks.

- **The operator chooses the place.** A value replaces exactly one whole argument the
  operator placed. It is never joined to other text, split, expanded, globbed or given
  to a shell, so it cannot add an argument, change the program or reach a shell.
- **The operator chooses the shape.** The value must match the declared pattern in
  full, with Python's `re.fullmatch`. A pattern of `tests/[a-z0-9_]+\.py` admits no
  `..`, no slash outside `tests/`, no space and no other suffix.
- **Rules the operator cannot widen.** A value is 1 to 256 bytes, holds only printable
  characters, and never begins with `-`, so it is never read as an option, such as
  `--rootdir` or `-p` for pytest, whatever the pattern admits. **Round 15 review,
  P2.** Nor may it begin with `/` or hold a `..` step between slashes, so a value
  never names a path outside the working directory by itself. The audit's
  `tests/[A-Za-z0-9_./]+` admitted `tests/../../etc/passwd`, which is now refused
  before the pattern is matched. A name such as `a..b` is no step and is accepted.
- **A pattern cannot hold the daemon.** **Round 15 review, P1.** Python's `re`
  backtracks, and the audit measured `([a-z]+)+` holding the daemon's event loop for
  59 seconds on a value of 30 characters. A pattern that repeats a group with `*`, `+`
  or `{` is refused when it is declared, which a linear engine in a port would accept
  and which removes the usual exponential forms. That alone is not enough, since a run
  of optional items such as `a?a?a?aaa`, or of alternatives such as `(a|a)(a|a)`,
  still backtracks exponentially. So the values are matched by a child Python process,
  run with `-I`, under a deadline of two seconds, and a match that does not end in
  time refuses the start and its child is killed and reaped. `re` holds the
  interpreter lock while it matches, so a worker thread would not have freed the loop,
  and a process does. A child that fails or answers anything but one result for each
  value refuses the start, so a broken matcher lets nothing through. A test holds a
  cancellation open both while the child starts and while it matches, and requires the
  child killed, reaped and its pipes closed before the cancellation goes on, a window
  core's full gate hit on 2026-11-05.
- **The record.** `run_started` records `argv` with the values in place, so the log
  and `run_status` show exactly what ran.
- **Refused before anything else.** A value that is refused stops the start before the
  scope's checks, the checkout or the supervisor, so a refused value starts nothing and
  records nothing.

**What it does not bound.** The program runs the value as it reads it. A test file
named by a valid value runs with the daemon's authority, and a writing line can write
that file, as it can write every script a declared command runs, which the trust
section below already accepts for every command. The pattern only bounds which file.
A commit command may declare parameters too, and then the file is the commit's, which
no line can change after the ref has moved. A value with no `..` step can still reach
outside the worktree through a link the line planted in it, which the program
follows, so a command that must stay in the worktree must refuse links itself.
**Porting hazard.** A pattern may not use `(?`, a backslash before a digit or a
possessive quantifier, which a port's regular expressions may lack, so patterns stay
portable. A port with a linear engine needs neither the child nor the deadline, but
must keep the refusal of a repeated group so the same declarations load. **Residual.**
A start whose values match waits for the child, about 50 milliseconds on the machine
the tests ran on, while other work on the loop goes on.

The command runs in the line's working directory, resolved to its real path, with the
daemon's `PATH`, `HOME`, `LANG`, `TERM` and `TMPDIR` and with `DROMON_RUN_ID`, the
run's identifier. A program named by a relative path, such as `./scripts/check.sh`,
resolves against that working directory, and a bare name such as `make` through the
daemon's `PATH`. An operator who wants a command whose code no line can write declares
it by an absolute path outside every line's working directory.

A declared command must not daemonize, by `setsid` or otherwise, because a process that
leaves the supervisor's session is not found when a lost run is reconciled, so the run
is cleared automatically while that process may still run, as the lost run section
below says. **Decided by the operator, 2026-10-31.**

## Trust

A run executes with the daemon's authority and outside every engine sandbox. That is
the point of it, since it must outlive the engine, and it is also its risk.

- **Declaring is the operator's decision.** Only the project file declares a command,
  and the file carries operator authority. A line cannot add one.
- **A writing line can change what runs.** A declared script lives in a working
  directory that a writing line can edit. Such a line can therefore run code outside
  its sandbox by editing the script and starting the run. **Inference.** This is the
  same exposure as the operator running the gate by hand in that worktree. An operator
  who does not accept it declares only commands whose code no line can write.
- **Syncing a worktree runs the line's build.** `dromon sync-worktrees` runs
  `uv sync --locked` as the operator, outside any sandbox and with the network, and uv
  builds the project from the worktree's `pyproject.toml`, its local build backend and
  `uv.lock`, all of which a writing line can change. A supervised run of the line's
  gate already runs that line's code, but a sync runs it for every role at once, at
  the operator's hand. **Round 14, audit finding S1.** The command therefore compares
  each worktree's `pyproject.toml`, `uv.lock` and every `backend-path` directory with
  `origin/main`, in the working tree and with untracked files, prints the difference,
  and syncs a worktree that differs only on the operator's yes or with
  `--accept-changes`. A worktree that matches is synced without a question, and one
  whose difference cannot be read is not synced. **Round 14, re-review of 522c146,
  S1b.** Those three missed inputs, so a vendored dependency's edited backend ran in a
  sync with no difference shown. The command now compares `pyproject.toml`, `uv.lock`,
  `uv.toml`, `.python-version`, `.python-versions` and every local source directory
  that `[tool.uv.sources]` or `uv.lock` names. Where the files a build reads cannot be
  bounded it compares the whole worktree and says why. That is so for a backend path,
  a workspace, a build backend other than uv's own `uv_build`, which may run any file
  of the project, an index, link, cache or interpreter mirror in a local place, a
  source from a local git repository or address, and a configuration file Python's
  reader cannot parse. A local source outside the worktree leaves it unsynced.
  **Residual.** A file git ignores inside a compared directory is not shown, a build
  backend fetched from an index is shown only as the `pyproject.toml` line that names
  it, and configuration uv reads outside the worktree is not compared. **Round 14,
  final check of 951b9e7, item 1.** The worktree's `.venv`, which git ignores, was not
  compared either, and the audit line confirmed that `uv sync` ran an executable
  `.venv/bin/python` a line had written, with no difference shown. Each sync now
  builds the environment in a fresh private directory in the state directory's
  `sync-envs`, which no line's sandbox can write. It runs `uv venv --relocatable`
  there, then `uv sync --locked --link-mode copy` with `UV_PROJECT_ENVIRONMENT`
  naming it and `VIRTUAL_ENV` removed, and checks that `pyvenv.cfg` says
  `relocatable = true`. Only then does it move the worktree's `.venv` into the
  private directory, move the new environment into its place, and remove the private
  directory without following links, so nothing in the old environment is read or
  run. **Fact, observed with uv 0.13.5 on 2026-11-01.** Neither step ran a planted
  interpreter, while a plain `uv sync` in the same worktree did, and a moved
  environment ran `pytest` with nothing reinstalled by a later `uv sync --locked`.
  **The gate's own uv run.** It is unchanged. A line's `uv sync --locked` and `uv run`
  use the worktree's `.venv` as before and find it current. Whatever a line then
  writes there, the next sync moves aside unread. Packages are copied, since on Linux
  uv hard links from the operator's cache by default, and a line writing such a file
  would change that cache. **Residual.** A line that makes a new `.venv` between the
  two moves leaves the worktree with no environment until the next sync. A gate
  running during the swap may fail on a module it had not loaded, so sync while no
  line runs one. A line whose sandbox is disabled can write the state directory too.
- **Who may start or stop.** A seat may start or stop its role's runs only while it
  owns the role, so the one-writer rule holds for what a run writes. Every line, a
  seat that owns its role included, also needs `write` access to its working
  directory, since a run writes there outside the line's sandbox. A line with `read`
  access may read a run's record but not start or stop one. **Review of 2026-10-31,
  R3.** A seat that owned its role was once let through without this check, so a
  read-only seat could write its worktree by a run. **Round 14.** A commit command is
  the one exception, since it runs in the daemon's checkout of a committed tree and
  not in the working directory, as the section on a gate run that a reading line may
  start argues.
- **The output path.** The output file is under the working directory, which a line can
  write, while the daemon writes it outside any sandbox. The daemon therefore opens
  `tmp`, `tmp/runs` and the file one step at a time, each relative to the one before,
  with `O_NOFOLLOW`, and creates the file exclusively. A symbolic link put in the way
  is refused, and no swap after a check can redirect the open. The digest is read the
  same way, opened with `O_NONBLOCK` and read only once `fstat` shows a regular file,
  so a named pipe put at the name returns at once with no digest rather than holding
  the process worker until a writer comes. **Review of 2026-10-31, R1.** Before that
  fix such a pipe stalled every reconciliation, as a probe showed.

## The supervisor

`python -I -m dromon.runs` is the launcher's counterpart for a run. **Decided.** The
launcher itself is not reused, because it ends its harness when the daemon dies, which
is right for an engine and wrong for a build that must outlive the daemon.

1. The daemon opens the output file and starts the supervisor in a session of its own,
   with that file as its output, a pipe as its input and a second pipe for readiness.
   No stop of the daemon's group reaches it. `-I` keeps a module in the working
   directory from being imported, and the supervisor's own directory is `/`.
2. The supervisor installs its stop handlers and writes `R` on the readiness pipe. The
   daemon waits for that, so a stop can never find the supervisor without its
   handlers.
3. The daemon reads the supervisor's start time from the process table, records
   `run_started`, and only then writes `1`, the word to go, on its input.
4. The supervisor starts the command in a process group of its own and waits for it.
   Its input closing without the word means the run was never recorded, and it exits
   with status 3 without starting anything. So a daemon that dies between the start and
   the record leaves no unrecorded run.
5. When the command ends, the supervisor writes a receipt, `RUN.run` in the daemon's
   report directory, under a temporary name first and then renamed, with the status
   `exited` and the exit code, which is negative for a signal as Python reports it.
6. `stop_run` sends the supervisor `SIGTERM`. It ends the command's group with
   `SIGTERM`, and after 10 seconds with `SIGKILL`, and its receipt says `stopped`. A
   stop before the command starts means it never starts, with a `stopped` receipt and
   no exit code. The signal handler only notes the stop. The thread that waits for
   the command sends both signals, each between two polls that found the command not
   yet reaped. The group's identifier is the command's own, which cannot be reused
   while the command is unreaped, so no signal reaches a later group of the same
   identifier. **Review of 2026-10-31, R7.** A timer once sent `SIGKILL` on its own
   and could do so after the command was reaped.
   **Round 15, item 2.** The same two signals also go to the descendants below the
   supervisor, found by a walk of the process table made just before each signal and
   before the group signal, because that signal ends the command and orphans what it
   left. The first full-gate run of the change failed for walking after it. A
   descendant that called `setsid` is ended with the command. See the section on
   descendants in a session of their own.

A program that cannot be started gives an `exited` receipt with exit code 127 and the
reason.

## Identity

The record holds the supervisor's process identifier and the start time `ps` gives for
it, read as `lstart` in the C locale and in Coordinated Universal Time. A later process
that reuses the identifier has another start time, so the record is never taken for it.

**Platform limit.** `ps` gives the start time to the second. A reuse of the same
identifier within the same second is not told apart. **Assumption.** That requires the
identifier space to wrap within a second, which this design takes as negligible.

## Reconciliation

The daemon reconciles every run that has not ended whenever it collects launcher
reports, which is at each rest of the scheduler, at most a minute apart, after each
turn and at start. It runs on the scheduler's process worker, never on the event loop.

**At the end of the output, task of 2026-11-05, item 2.** A run's end could wait up
to a minute after its output was complete, or until a turn ended, and `run_status`
showed it as still running meanwhile. Two changes close that.

- **A watcher.** The daemon waits for each supervisor it started on a thread of its
  own, and reconciles once the supervisor exits. The supervisor writes its receipt
  and then exits, so its exit is the moment the output is complete. A reconciliation
  asked for while one is under way, which may have read the receipts before the
  latest was written, is followed by one more. A supervisor started before a restart
  is not the daemon's child, so its end still waits for the next rest.
- **A fresh read.** `run_status`, while its scope has an open run, reconciles first
  and waits for it, a second time when one was already under way, so it never shows
  an output its receipt already ended as running. A process table that cannot be read
  still ends nothing, so the answer then shows the run open, as before.

For each open run, in order:

1. A supervisor this daemon started is reaped first, so one that has exited is not seen
   as a process not yet reaped.
2. A receipt ends the run as the receipt says.
3. A supervisor whose identifier still shows its recorded start time is running, and
   the run stays open.
4. Otherwise the receipt is read once more, since the supervisor writes it and then
   exits. Without one, the run ends as `lost`. The note says either that the supervisor
   ended without a receipt, as when it is killed or the machine restarts, so the
   command may still run, or that its identifier now belongs to another process.
5. A process table that cannot be read ends nothing. The failure is said once on the
   daemon's standard error and the next reconciliation tries again. `ps` answers a
   missing process with status 1 and nothing on either stream, on macOS and Linux, so
   a status 1 with a complaint, such as a denial, counts as a failure to read.
6. A lost run, once recorded, is looked at again at each reconciliation until it is
   cleared, as the next section says.

Each end records `run_ended` with the digest and size of the output file, read when the
end is recorded, then removes the receipt, and sends a note from the harness to the
scope's present holder, the role's owner or else the line that started it.

**One receipt, round 16, item 3.** The engines line asked in round 15 for one
authoritative completion receipt per run, since it had polled `run_status` with timed
wakes and waited for an exit after the output already showed the summary. The `Run
ended` note is that receipt. It is sent once, when the end is recorded, to the holder
and to each line whose wake waited for the run, and it gives the run, its command, its
line, the commit it ran, its start, how it ended with the exit code, the output's size
and digest, the test summary with what pytest skipped and how many it deselected, the
tail of a failed run, and the wake it cancelled. Nothing else is sent at the end. The
wake is withdrawn, so no wake note follows, and an end is recorded once, so a later
reconciliation, as after a restart, sends no second note. **The commit it ran.** A
commit run names its `commit`. A run in a worktree now names `workdir_commit`, the
commit its worktree had checked out when the run started, which the daemon reads from
the checkout's files before the command starts and records in `run_started`. The note
says `in its worktree at commit C, as the worktree's own HEAD says, which the line can
move, with any uncommitted changes`, since the command ran on the tree as the line left
it, which a commit alone does not name. Where the commit cannot be read, as outside a
checkout, nothing is said of it. **The worktree's claim, after the review of 16de365.**
The commit is read from the nearest `.git` at or above the working directory, and the
line can write both. It can move `HEAD` with its own git where its sandbox lets it
write the git directory, and in a subdirectory of a checkout it can create a `.git`
naming any commit. Reading only a `.git` at the declared directory's root was
considered and rejected, because the line can create one exactly there. So the note
labels the commit as the worktree's claim, and a reader who must know what ran starts
a commit run, whose `commit` the daemon checked out itself. **What it skipped.** This
is what pytest's summary says, the skip reasons and the deselected count, as the
paragraph below specifies. Tests a gate script leaves out by its own means, such as a
marker expression, appear only as that count, and the run's command in the log names
the expression. **Inference.** The second note the engines line saw was the timed wake
it scheduled to poll, which round 15's wake on a run replaced. No path that sends two
notes for one end was found, and a test pins one.

**The test summary, round 14, item 2.** The same reconciliation reads the last 64 KiB
of the output, opened as the digest is, and finds pytest's final line, such as `5162
passed, 10 skipped, 48 deselected in 231.52s`, with the skip reasons of the short
summary before it, which `-rfEs` in `pyproject.toml` makes pytest print. `run_ended`'s
note then ends with `Unverified, the run's own output ends with the test summary` and
that summary in quotation marks, at most eight reasons and the rest counted, each
line cut to 200 printable characters, each reason to 80 characters after its place,
and the whole note to 1,024 bytes. pytest names no deselected test, so only their
count is given, and the run's command in the log says which marker expression
deselected them. **Trust.** The output is under the line's working directory, which
a writing line can edit, so the summary is what the output says, never what the
daemon saw run. **Audit of round 14.** A command can print a forged summary last, and
the note is shown by `run_status`, by the holder's `Run ended` note and by `dromon
run status`, so the label travels inside the note to all three. Only the last short
summary block is read, which is the first final line after the last `short test
summary info` mark, or, with no mark, the last final line, and a mark with no final
line after it gives nothing. A lost run records no summary at all, since it has no
exit code and a green summary would read as its result. An output without a final
line adds nothing. **Residual.** A command that prints a whole forged block last is
still believed as far as the label allows, since only the exit code is the daemon's
own observation.

**The tail of a failed run, task of 2026-11-05, item 2.** A run that exited other than
with code 0, or was stopped, keeps the last lines of its output in `run_ended`'s
`output_tail`, so its failure keeps its reason after the output file is gone or
rewritten. The tail is read from the same 64 KiB as the summary. Blank lines are
dropped, every character that is not printable is removed, trailing space is cut and
leading space kept, so a traceback keeps its shape, each line is cut to 200
characters, and at most the last 20 lines and 2,048 bytes are kept, whole lines only.
A lost run keeps none, as it keeps no summary. **Trust.** The tail is the command's own
text, which a writing line can shape to say anything, an instruction included. It is
therefore shown only under `Untrusted, the last lines of the run's own output, which
the command wrote`, and each line is quoted with `| `, in the holder's `Run ended`
note, in `run_status` for the scope's latest run, and in `dromon run status RUN`. The
`runs` request gives it as `output_tail`. It discloses nothing a reader of the output
file could not already read, since the file is in the scope's working directory.

**Screening, round 15 review, R1, the operator's decision.** The tail and the test
summary enter the event log and every copy of it, such as the one `dromond --check`
makes, where a term of the disclosure list, a token in a URL or a value a traceback
printed would stay in clear. So both are screened against the disclosure list before
the end is recorded, and the note says what was withheld, `The output's test summary and
last lines are withheld from this record, since they hold a term from the project's
disclosure list` when both hold one. The output file is unchanged.

**Round 16, item 2, which part matched.** The first rule withheld both whenever either
held a term. A failed run's tail is its last 20 lines, and a traceback
names paths under the user's home directory.

**Fact, from counts by the disclosure check, which never printed a term.** The runs of
this machine's worktrees held 77 distinct summaries and 186 distinct lines of failed
runs' tails. No summary matched. None of the 174 tail lines that name no path under a
user directory matched, and all 12 that do matched. The first part of a home
directory's path on macOS matched by itself, and the rest of such a path did not.
**Inference.** The list holds a term that every path under a home directory
contains, so the summary, which holds only counts and skip reasons, was withheld with a
tail that could never pass on this machine, whatever the run printed.

Each part is now screened on its own and only the part that holds a term is withheld,
with a note naming it, `The output's test summary is withheld` or `The output's last
lines are withheld`. Each match is one failing check, as before, and the notice leads the
summary so that the note's bound cannot cut it off. **Residual.** A tail naming such a
path is still withheld whole, so a failed run on this machine keeps its summary and not
its traceback, which almost always names one, and the operator reads the traceback in
the output file. A rewrite of the home directory in a tail would keep it, and was not
made, since it would edit text the command wrote, which the screen exists to leave
alone. **Why the split gives a line nothing new.** A line that prints a candidate term in
its output chooses which part holds it, so which part was withheld is only what it
placed there, and each probe still costs a failing check.

**Round 16 review, point 5, the join.** A term can span the join of the note, or the
notice, and the clean summary that follows it, which neither holds alone, and the
recorded text then held it. The joined text is screened too, and a summary that completes
a term in it is withheld as one that holds a term, with the same count. **Residual.** The
join of the note and a withheld notice is not screened again, since the notice is fixed
text and a listed term would have to be made of it.

A withholding is the same answer a check gives, so it counts as a failing check of the
line that started the run, which a line printing candidates in its output could
otherwise use to test them outside the check's limit. A line that has spent its failing
checks has both withheld whatever they hold, with a note naming that reason, so the
withholding tells it nothing. **Residual.** A tail that passes is not counted against
the pass limit, as a tool's passing text is not, so a line can test a tail of up to
2,048 bytes for each run it can start, at most one at a time in its scope. Text that is
no listed term, such as a credential the list does not name, is kept as before.

## The machine's status

**Round 16, item 3, at the admin session's suggestion.** The machine is shared by many
sessions. A monitor outside every sandbox samples it once a minute and writes a status
file, with a `level` of `ok`, `elevated` or `critical`, its `reasons` and an `epoch`.
`daemon.machine_status` in the project file names that file, as
[`PROJECT_CONFIG.md`](../protocol/PROJECT_CONFIG.md) says, and Dromon reads it before it
starts a supervised run, a commit run or a line's turn. `dromon.machinestatus` is the
reader and the decision, and is a pure function of the file's text and the time.

| Status | A run, supervised or commit | A line's turn |
|---|---|---|
| `ok` | starts | starts |
| `elevated`, for memory, swap, load or a reason Dromon does not know | deferred | starts, with a warning in its prompt |
| `elevated`, raised only by free disk space | starts | starts, with a warning |
| `critical` | deferred, unless only disk raised it | deferred |
| stale, missing or unreadable | deferred, as an unknown reason | starts, with a warning |

**One wording. Round 18, item 4.** The table is stated once in words, as
`machinestatus.POLICY`, and the advice a line reads, `machinestatus.advice`, is derived
from the decision. The warning a turn proceeds with, the refusal of a run, the
`start_run` tool's description and `line_status`, as `advice` and `policy`, each give
those sentences and no others. Before, the turn's warning told a line at `elevated`
raised only by free disk space to start nothing heavy, such as a full gate, while the
decision let the gate start, so a line that obeyed waited for nothing. That case is now
told that runs are not held back and that a full gate may start. **Residual.** The
project's own instructions to its lines are the operator's and are not derived from
this source, so they can still word the rule differently.

**A deferral.** A run's start is refused with `RunRefused`, naming the status, saying
that nothing was started, and giving the advice, which says that a `start_run` now
waits in the queue and begins by itself, so the line is told by its own tool's answer. The operator is told once for the
deferral, by a note from the harness, and again only after a status that deferred nothing
has intervened. A turn is not started and the line's mail waits. The line is told once by
a harness note, which it reads with the mail that waited, and the operator once for the
deferral, however many lines wait. The line's next prompt says how long its turn waited.
A deferral keeps nothing ticking, since once both are told the loop rests and reads the
status again at its next rest, at most 60 seconds on, and at most once every 15 seconds
in all. Only starts are deferred. A run or a turn that is under way is never stopped by
the status, since stopping work is the operator's decision. A malformed request is
refused for itself and not deferred, since the check comes after the request's own.
Mail the line has already answered is still delivered without a turn, since that costs
the machine nothing.

**Round 18.** The operator can admit one run at a time while the status defers runs, at
`elevated` and never at `critical`, as the override below describes, and the deferral is
worded once for every surface, as the section on that says.

**Stale, missing, unreadable.** A sample older than three minutes, a file that is not
there, is not a regular file, is over 64 KiB, or names no level or time Dromon knows, is
treated as `elevated` and reported as what it is, so a monitor that stopped is seen and
is not taken for a healthy machine. **Decision of the feature, for review.** Nothing is
read unless `daemon.machine_status` is set, because a machine without the monitor would
otherwise defer every run for ever. A status that is on and then lost defers runs until
the monitor returns or the operator unsets the key. **Round 16 review, point 1.** A dead
monitor therefore closes every gate, which is kept, and the cause is named where the
deferral is. The refusal of a run, the note to the operator, the note to a line and the
warning a turn proceeds with each say that the monitor looks stopped, since when, and how
the gates are restored. A stale file is dated by its last sample. A missing or unreadable
one is dated by the daemon's first sight of it in the spell, which is all the daemon can
know and which a restart resets. **Round 17, item 4.** The sentence now says "and
possibly earlier, since the daemon cannot see before it started", wherever the dating is
shown, so no line takes the daemon's first sight for the moment the monitor stopped.
Carrying the start across a restart was weighed and left, since it would need an event
and a replay rule for a date that the file replaces once the monitor writes again.
**Round 17, item 2. The age of a reading.** The daemon keeps a read for 15 seconds, and
a note reaches a line later still, so an age told as of the read said "10 seconds ago" of
a moment no line could place. The age is now counted from the sample's own time to the
moment the status is used, and each statement a line sees, the refusal of a run, the
notes of a deferred turn and of a turn that proceeds, and `line_status`, names the sample
as "sampled at" its time. `line_status` gives it as `sampled_at`, null for a file with no
sample. A line compares that time with its own clock to learn how old the reading is by
the time it reads. The operator restores the gates by restarting the
monitor, or by removing `daemon.machine_status` from the project file and reloading, which
reads nothing and defers nothing. `line_status` gives the same sentence as `monitor`. The file is the monitor's own and
its reasons are untrusted text. Each is cut to a printable line of at most 160
characters, at most eight are kept, and a status whose sentence holds a term of the
disclosure list is not shown. The file's path is never put in a note or in
`line_status`. **Round 16 review, point 2.** Each reason and the problem that
`line_status` gives are screened one by one, and one that holds a term is replaced by a
placeholder.

**Round 16 review, point 3. No line writes the file.** Anything that could write the
status file could lift or force the deferrals. Each line's sandbox denies writes to the
file and, unless that directory is, holds or lies in the line's working directory, to its
directory, and the built-in file tools are denied the same paths, with a rule for the file
itself. The real path of a link is denied too. The file is read at each build, so a reload
that names another file guards it from the next turn. A Codex line has its write
protection extended in the same way, as `read` entries of its profile for each path that
exists when it is made, so a file the monitor has not yet written is left out. Whether
Codex enforces such an entry for a file is not verified. The limits are stated in
[`LINE_CONFIG.md`](../protocol/LINE_CONFIG.md), including that the directory, when it is
an ancestor of the workdir, is guarded only by the sandbox. **Residual.** A line whose sandbox is disabled runs
its shell as the operator and can write whatever the operator can, as for every protected
path, and the other engines take no sandbox or settings, so the guard does not reach
them. The file is no more protected from the operator's own processes than any other.

**What it does not do.** It runs no command, so a machine without the monitor's tool
needs nothing, and makes no call that needs the network. It does not read `load1` or
the other numbers, only the level and the reasons the monitor chose, so Dromon and the
monitor cannot disagree about a threshold. It does not defer a line's tool calls, a
running turn or the engines' own work. **Interpretation, for review.** The operator's
text lets a `critical` raised only by disk defer a turn or not. The stricter reading is
taken, a turn is deferred and a run is not, and `machinestatus.decide` is the one line
that changes it. **Residual.** The status is as old as 180 seconds, so a start it
allowed can land on a machine that has just failed. **Bounded read, at the operator's
request.** A worker thread reads the file and the loop waits for it at most half a
second, `scheduler.MACHINE_WAIT_SECONDS`, so a file on a mount that hangs holds the
worker and not the loop. Until that read returns the status is `unreadable`, which is
acted on as `elevated` and says that reading it is taking too long, and no second
worker is started, so a hang costs one thread and never more. A read that returns late
is taken at the next call. A reader that raises is `unreadable` as well. **Residual.**
The one worker stays blocked as long as the mount does, and Python cannot interrupt it,
so a port should read on a task with a timeout that it can cancel. `line_status`
gives the status in detail, as [`LINE_CONFIG.md`](../protocol/LINE_CONFIG.md) says. The
deferral's record is the harness notes, since the daemon's memory of what it told is not
in the event log, and a restart tells once again.

## One deferral for every surface

**Round 18, item 3, as engines asked.** A run that could not start was worded in four
places, the refusal of a start, the reason a queue stored, the notes, and `run_status`,
which gave no cause at all. A line could read two different sentences about one hold.
`Scheduler._run_deferral` now builds the one value, a `RunDeferral` with a `hold`, a
`reason` and a `resumes`. The hold is `machine`, `admission` or `slot`. The reason is
what holds the run, in fixed words and the bounded, screened text of the status file.
The resumption is what must change for it to start. Every surface reads that value and
adds only its own advice.

| Surface | What it says of the hold |
|---|---|
| The refusal of a start | `the run is deferred, since REASON`, then `it can start RESUMES`, and that the line waits or uses the queue |
| The queued run's reason, and its place in `run_status` | The deferral as one sentence, `REASON, and it can start RESUMES` |
| `run_status`, for every line | `A start now would be deferred, since REASON, and it can start RESUMES`, or that nothing holds a start back |
| The note to the operator, for a machine or override hold | The same reason and resumption, once for the deferral |
| The warning a turn proceeds with | The resumption of the run deferral, so the advice to start nothing heavy ends where the refusal says it does |

The reason of a monitor that cannot be relied on carries the sentence of round 16 that
says how long it looks stopped and how the operator restores the gates, and the
resumption names the override. A turn's deferral at `critical` keeps its own wording,
since it is the deferral of a turn and not of a run, and it shares the status words.
**Failure modes.** The deferral is computed at the moment it is read and recorded
nowhere, so two surfaces read a few seconds apart can differ when the status or the slot
changed between them, and each is true when read. **Residual.** The notes already sent
keep the words of their day.

## The operator's override

**Round 18, item 1, the operator's request.** The daemon defers a run at any machine
level but `ok`, and on 2026-11-16 memory pressure from applications outside Dromon held
every line for hours. The operator ran the gates by hand, which left no record and no
limit. The operator can now admit runs while the status defers them, with
`dromon run admit`. The decision is the daemon's own record, `run_admitted`, with the
operator, the time and the expiry, and the reason the operator gave.

- **What it lifts.** The deferral at `elevated`, and at a status that cannot be relied
  on, which counts as elevated, so a monitor that died is covered, which is the case the
  operator met. It never lifts `critical`, where nothing starts. The request is refused
  at `critical`, and an override made earlier does not apply while the status is
  `critical`. It applies again when the status falls to `elevated`, within its expiry.
- **One run at a time.** While the override applies, a start is admitted only when no
  other line has a run open or is starting one. Any scope's run counts, since the
  machine is pressed and a second gate would press it more. A start that waits is
  refused with the open run named, or kept by the queue, which begins it when that run
  ends. Two starts that reach the check at the same moment cannot both pass, since the
  first holds its place until its run is recorded. A lost run that is not cleared counts
  as open and blocks the override, which fails closed, since the daemon cannot tell
  whether its command still runs and that is the case the rule exists for. The refusal
  names it as lost. The review of a44ae0e found the opposite choice, which admitted a
  second run beside a lost one. The check and the claim that makes a start count are one
  plain function, `_gate_start`, with no `await` in it, so that no other task runs
  between them. That holds only while no `await` is added, and a test reads the source
  and fails if one is. **Inference.** The operator's wording of one run at a time is read
  as one run on the machine, not one in each scope.
- **Standing by.** An override made while nothing is deferred, at `ok` or raised by disk
  alone, is recorded and admits nothing yet. It is shown as standing by, never as
  admitting runs, and it admits one when the status next defers runs, within its expiry.
  It is not refused at `ok`, since an operator who expects pressure may make it first.
  Review finding 3.
- **What it leaves.** Every other refusal stands, and so does the project's slot. A
  holder of the slot is not admitted past another line's lease.
- **Expiry.** The span is 60 seconds to four hours, an hour by default. It ends by
  itself and nothing is recorded at the expiry, since the reader judges it by the clock.
  `dromon run admit-end` records `run_admission_ended` to end it earlier. A second
  `run_admitted` replaces the first, which is how the operator extends or shortens it.
  A run that was admitted runs on when the override ends, since only the operator
  decides to stop work.
- **What is recorded.** The run's `run_started` names the operator in `admitted_by`, so
  a receipt says that the run started at a status the project defers runs at, by a
  decision that the log holds with its time and expiry. `run_status` shows the override
  to every line, with who made it, when and until when, whether it applies, and the
  reason. The operator's `dromon run status` shows the same.
- **Trust.** Only the operator can make it. The request is not offered to lines or to
  external agents. The reason is free text and is scrubbed as other recorded text is.
  **The authority rests on the socket.** The daemon does not authenticate the operator
  named in the request. It trusts the operator socket and its access control, as
  `CLIENT.md` states for every operator request, such as clearing a run, placing a
  scratch file or setting a budget. A process that can write to that socket can name any
  operator and make the override, so the claim that only the operator can make it holds
  exactly as far as access to the socket does. This adds no new authority path. Review
  finding 2, a statement and no code change.

**Failure modes.** A daemon with no machine status file refuses the request, since no
run is deferred by a status there. The override is state in the log, so a restart keeps
it, and a daemon from before it refuses the log, which the rollback floor names.
**Residuals.** An override is not tied to a gate or a line, so any line may start under
it, and the operator who wants a single line to run leaves the others without work or
stops them. The one run at a time is read from the log and from the starts under way
in this daemon, so a supervised run that a restart left open is counted by its record
and a run that the process table shows and the log does not is not. **Porting note.** A
single optional record in the state, replaced whole, and an expiry read from the clock.

## What a receipt says it tested

**Round 18, item 2, as two lines asked.** A passing run was read as verification of the
current tree long after the tree had moved. The receipt now says what the run tested, so
an old success cannot pass for a current one.

- **The tested commit.** For a commit run, the full commit the daemon checked out, and
  the receipt says so and that the tree is clean, since the checkout holds nothing else.
  For a run in a working directory, the commit that `HEAD` named when it started, as
  the worktree's own claim, which is the wording of round 16.
- **Whether the tree was clean.** `run_started.dirty_paths` counts every path that
  `git status` listed when the run started, changed or untracked, so zero is a clean
  tree and anything else says the run did not test the commit alone. The digest and the
  count come from one read of the status, so they describe the same moment. A count that
  could not be read is recorded as nothing and worded as unknown, and is never worded as
  clean. A tree whose digest cannot tell a change, as round 16 describes, still records
  the count, since the status was read.
- **The digest.** The SHA-256 of `readiness.tree_digest`, which `run_status` showed only
  as a comparison, is now part of the receipt line, so a later reading can be compared
  with it by hand.
- **The counts.** `run_ended.coverage` holds the counts of pytest's final line, a name
  of a fixed list and a whole number for each, read from the same line as the quoted
  summary so the two cannot disagree. They carry no text, a number over a billion makes
  the whole line unreadable, and a line that gives a name twice keeps the first.
- **Who admitted it.** `admitted_by`, from the override above.

`run_status` shows each in the run's line, and the operator's `dromon run status RUN`
shows them as lines of their own. **Trust.** The counts and the summary are the output's
own claim, which a writing line can shape, so they are labelled unverified wherever they
are shown. The dirty count and the digest are what the daemon read before the command
started, and the line can change the tree after, which round 16's comparison reports for
the latest run. **Residuals.** Untracked paths count as dirty but are not in the digest.
A run started before this round has none of the fields and its receipt says its state
is unknown. A forged final line in the output yields forged counts, as it yields a forged
summary.

## A gate's temporary test root

**Round 18, item 4, this line's own request.** Every pytest of a user shared one base
directory below the temporary directory, whose numbered subdirectories each session
makes, counts and prunes. Two gates at once could prune or repair a directory that the
other was using, and on 2026-11-16 one failed with a `FileExistsError` in a fixture
shared with the other. `scripts/check.sh` now makes a directory of its own with
`mktemp -d`, hands pytest a base inside it with `--basetemp`, and removes it when the
gate ends, whether it passed or failed, or was stopped by a signal that the shell handles. The test suite repairs what a
killed session left by walking the parent of its base, which is now this gate's own
directory, so it never reaches another gate's. The directory's name is short, since the
path of a Unix domain socket is bounded. A directory that a killed test left unreadable is
made readable before it is removed. **Failure modes.** A gate that cannot make its
directory fails at once and says where. A directory that cannot be removed is reported
as a warning and does not fail a gate that passed. **Residual.** A gate killed with
`SIGKILL` runs no exit handler and leaves its directory, which the operator removes. It
is small, and no later gate reads it. **Tests.** Review finding 4. One test runs the real
script with a stand-in `uv`, for a passing and a failing gate, over a shared directory
that holds a neighbour's file, a directory of results, and a directory closed to its
owner, with links inside the root to a directory and a file outside it. It asserts that
the root is gone, that every neighbour and link target is intact with its mode, and that
the links are removed and never followed. A mutation that made the trap also remove a
neighbour fails it. A `SIGKILL` is not tested, since it leaves the root by design.
**Inference.** The declared run `full-gate` runs this script, so it has the same
isolation, which this line could not check since the project file that declares it is
closed to lines. A test that makes its own directory outside the base, as the
socket tests do with a short one, is isolated by its own name and not by this.

## A lost run

A lost run's supervisor is gone without a receipt, so its command may still run, in a
group of its own. **Decided on 2026-10-31, review R2.** It therefore keeps its scope
blocked, so a successor cannot start a second command while the first may still run.
It stops blocking only when one of these is recorded as `run_cleared`.

- **No process is left.** Each reconciliation lists every process with its group from
  `ps -A -o pid=,pgid=` and asks each one's session with `getsid`, since `ps` on macOS
  gives no session identifier. The supervisor started its own session, so its
  identifier names both its group and its session, and the command's group lies
  within that session. When no process is in either, the run is cleared with cause
  `empty`.
- **An operator clears it.** `dromon run clear RUN`, the operation `run_clear`,
  clears it with cause `operator` and the operator's name, after the operator has
  inspected what is left of the command. No line can clear a run.

A process table that cannot be read, or a session that cannot be asked, keeps the run
blocking. A process that left the session with `setsid` is not found, so a command
that daemonizes itself in that way may outlive its clearance. A later process that
reuses the supervisor's identifier as a group or session leader is taken for the
run's, which keeps the scope blocked until an operator clears it, the safe side.

## The scope and the successor

A seat's run belongs to its role, and any other line's run to the line. A scope has at
most one open run.

**A successor must read the record first.** `start_run` takes `previous`, the scope's
latest run as `run_status` names it, or `none` when there is none. The event log
refuses a `run_started` whose `previous` is not the scope's latest run, one while the
latest is open, and one while the latest is lost and not cleared. A seat that gains the role therefore cannot start a run without
having read its predecessor's, and cannot start a second one while the first may still
run. A refusal names the latest run with its record, so the refusal itself is the
reading.

**A failed run and its correction, round 14, item 2.** A run fails when it ends other
than by exiting with code 0, so `stopped` and `lost` fail too. Each failed run is
corrected by the next run of the same command in its scope that exits with code 0.
`run_status` names, for a failed run, the run that corrected it, and for that run each
failed run it corrected, read from every run of the scope, so a link reaches a run
older than the ten shown. **Decided.** The link is derived from the log, not recorded,
so no event changes and an older log is linked as well. Both runs stay in the log, and
each output file stays under `tmp/runs` with its own name, since Dromon removes none.
**Inference.** A pass of the same command is taken as the correction even where the
tree changed for another reason, since the daemon cannot tell why a run passed.

## Tools

| Tool | Effect |
|---|---|
| `start_run` | Arguments `command` and `previous`, `commit` for a commit command only, and `arguments` for a command with parameters only. Starts the declared command, and answers with the run's identifier and output file |
| `run_status` | No arguments. The scope's latest ten runs, newest first, with what `previous` must be and the declared commands. Since the task of 2026-11-05 it reconciles an open run first, and gives the latest run's tail where it failed. **Round 18.** Each run's line says what it tested, and the answer ends with the operator's override and the one deferral, or that nothing holds a start back |
| `stop_run` | Argument `run_id`, the scope's open run. Signals its supervisor after checking its start time again |
| `wake_after` | **Task of 2026-11-05, item 2.** Its `task_id` may name an open run of the line's scope. The run's end withdraws the wake, and its `Run ended` note, with the exit, wakes the line and names the wake it cancelled. A run of another scope, or one that has ended, is refused, the latter with its receipt. A run that outlives the timeout lets the wake fire as usual |

They are offered while the project declares a run command, or while the line's scope
has a run to read. The operator's `dromon run clear RUN` is the only way to clear a
lost run by hand, and is offered to no line or external agent. So are `dromon run admit` and `dromon run admit-end`, which make and end the override of the machine status.

## The bound of the runs answer

**Round 19, the operator's defect of 2026-11-18.** `dromon run status` failed with "the
daemon could not encode its response: the line exceeds 65536". **Fact, confirmed.** The
answer held each scope's latest ten runs, and each run carried its note, which may be
1,024 bytes, and the tail of its output, which may be 2,048. A project with forty lines
and a few failed runs each is over the protocol's 64 KiB line, and the daemon cannot
send such an answer at all, so the operator saw nothing and the queued runs, which the
answer never held, were not visible either. The test that reproduces it builds forty
lines with twelve failed runs each. With the bound removed it fails with the operator's
own message, and the same runs give an answer under the line with it.

**The rule.** A list answers with at most `limit` runs, 20 unless the client gives
`--limit`, from 1 to 100, and with at most `RUNS_BUDGET_BYTES` of them as written in
JSON. The budget is derived from the line limit, not guessed. It is the line limit,
65,536 bytes, less `RUNS_RESERVE_BYTES`, 32,768, which is what the answer needs for
everything but its runs. A test sums the worst case of each of those parts, the
envelope, the override with a reason of the most the model allows, eight queued runs
with the longest reason a view keeps, and the counts, using the characters that cost the
most to write, and asserts that the sum is under two thirds of the reserve. That test
found that a first guess of 16 KiB was too small, which is why the reserve is derived and
checked. A second test asserts that the worst run the model allows, of either shape, fits the
budget as a list entry, so the budget never leaves an answer with no run for want of
room, and that one run's whole view with the reserve is under the line. **Review.** The
first version of that test left out `checkout`, the daemon-made path of a commit run,
which the model allows to be as long as the other two paths, up to 6 KiB as written.
It is in the proof now and the worst shape is a commit run. A list entry of it is 20,310
bytes and its whole view 30,314, so a page of such runs holds one, and `left_out` says
so, with 2,454 bytes to spare under the line. Ordinary runs are a few hundred bytes, so
the cost of the bound is for runs that take the most the model allows. The count is a limit on
work and on output, and it is the budget, not the count, that guarantees the fit.

**Which runs.** Each scope offers its latest ten, as before. Of those, the runs that
block their scope, open or lost, come first, since an operator looks for them, then the
rest newest first by the order the log holds them. The page is cut at `limit` or at the
first run that does not fit the budget, and is then grouped by scope as before. **Review.**
The window of ten cannot hide a blocking run, because a blocking run is always the newest
of its scope. The log refuses a start behind an open run and behind a lost run that is not
cleared, and two tests pin that rule and then check that every blocking run is shown when
the limit is their number. A change that let a scope start behind a blocking run would
fail them. The run that a limit or a budget leaves out can be a blocking one, which the
page then counts in `left_out`, and the client's wording says what it takes first and what
it leaves out. `total`
is every run the log holds and `left_out` how many this page does not show. The client
prints a line saying how many were left out, that `dromon run status RUN_ID` shows one
run whole, and that `--limit` asks for more.

**Smaller views.** A run in a list carries no note and no output tail, since the list
shows neither, and gives in their place the words "[not in a list, N bytes, dromon run
status RUN_ID gives it]", so a client that predates the bound, which could not tell
`null` from a run with no note, sees that the text exists and where it is. An empty note,
an absent tail and a run that has not ended stay as they were. One run's view carries
both. `corrects`, which
named every failed run a passing run corrected, and so was as long as the log, names the
newest eight, with `corrects_left_out` for the rest. The client says "and N older".

**Queued runs.** The answer gives `queued`, the runs that wait, in order, at most the
queue's own bound of eight, each with its place, its command, the commit for a commit run
and what holds it back now, cut to 512 bytes as written in JSON, quotes included. **Review.**
It was cut to 512 bytes of UTF-8, and a control character is one byte there and six
written, so a reason of them could write 3 KiB against a reserve derived from 512. The
sentence is built from identifiers, so it is unlikely, and a test now cuts by the
written length for control characters, quotes, newlines and accented letters, and
derives the reserve from the cut of the worst reason. The client prints them after the
runs.

**Failure modes.** A limit outside 1 to 100, a limit that is not a whole number, a limit
with a run, and an unknown argument are refused as `bad_request`, and the client refuses
a bad `--limit` before it asks. A budget so small that not even the first run fits gives
no runs and counts them all as left out, which only a caller of the scheduler can ask
for. **Residuals.** The list is not paged, so a run past the limit is reached by its
identifier only, which an operator has from the log or from a receipt. The order is the
log's, which is the order of starting, not of ending. The worst case of one run is
derived from the model's limits as of this round, so a new text field in a run needs the
test to be read again. Runs recorded before this round are shown as they were recorded.
**Porting note.** A pure function of the state, a limit and a byte budget.

**Round 14, item 11.** The operator reads runs with `dromon run status`, the request
`runs`, which lists the latest ten runs of every scope with each run's command, line,
start, end, exit code and output file, and with `dromon run status RUN` for one run
with the rest of its receipt. Before this the operator read `run_ended` from the event
log by hand. The request reads the log and records nothing. **Round 19.** It was
bounded by the number of scopes and not by anything else, which was the defect the
next section describes.

**Whether a run still covers the tree.** **Round 16, item 5, core's request of round
15.** A gate that passed was read as covering a tree whose tracked files had changed
after it started. A run in the line's working directory now records `tree` in
`run_started`, the SHA-256 that `readiness.tree_digest` gives as the run starts, read
off the event loop before the supervisor is launched. The digest covers the commit at
`HEAD`, the `git status` entry of each changed tracked path, and that path's size and
modification time. `run_status` reads the digest again for the latest run and says
that the tree is as it was, or in capitals that the run no longer covers the tree and
should be run again before its result is reported for the current tree, or that its
coverage is unknown, with the fixed word for why git could not be read. A run that
recorded no tree, from before the field or where its tree could not be read, says its
coverage is unknown. A commit run covers its commit, records no tree, and says
nothing. The operator's `runs` view gives `tree` as recorded. **Round 19.** A run in a
working directory also records `content`, as a queued start does. Where the digest
differs and the content read now is the content the run recorded, as after a commit of
exactly the tree it ran, `run_status` says that the content of every tracked file is as
it ran, so it covers the tree now. The content is read only in that case, so an
unchanged tree costs no further read. A run without `content` is worded as before.

- **Residuals.** Untracked paths are left out whole, since a run's own output in an
  untracked directory that is not ignored would otherwise make every run read as no
  longer covering its tree. A new test file is therefore not seen until it is added.
  An edit that keeps a file's size and restores its modification time is not seen.
  Only the latest run is compared, since each comparison starts git.
- **Coverage that cannot be told.** **Round 16 review, findings 3 and 4.** A digest
  that an edit could leave as it was is not given. More than 10000 changed tracked
  paths, past which an edit was not hashed, or a changed tracked path that git does
  not list as deleted and that cannot be stated, answer that whether the run covers
  the tree is unknown, with the fixed word `too_many_paths` or `unstamped_path`, and
  a run that starts so records no tree. The second covers a work tree that
  `core.worktree` puts away from the `.git` entry, which is not followed, where each
  changed path had stamped as absent and an edit inside one already changed was not
  seen. A residual remains. Where `core.worktree` is set and a file of the same name
  lies beside the `.git` entry, that file is stated instead.

## Events and rollback hazards

`run_started`, `run_ended` and `run_cleared` are specified in
[`EVENT_LOG.md`](../protocol/EVENT_LOG.md), as are `lease_acquired` and
`lease_released`, which the same task added. **Rollback hazard.** A daemon older than
2026-10-31 does not know these kinds, so once any is recorded it cannot read the log.
A supervisor started by a newer daemon also keeps running under an older one, which
does not know of it, and its receipt waits unread in the report directory. A daemon
of 09003fa, before the review, reads no `run_cleared` and lets a lost run's scope
start another run. The rollback floor in [`EVENT_LOG.md`](../protocol/EVENT_LOG.md)
names the commits of these and every other one-way change. **Task of 2026-11-05, item
2.** `run_ended` gained `output_tail`, left out when null, so a daemon from before it
reads every end without a tail and refuses the log once a failed run's tail is
recorded. **Round 15 review.** `disclosure_checked` gained `checked_bytes` the same
way, so a daemon from before it refuses the log once a `check_disclosure` call is
recorded. **Round 16, item 5.** `run_started` gained `tree` the same way, so a daemon
from before it refuses the log once a run records its tree. **Round 17, item 1.** `run_queued` and `run_dequeued` are new kinds, so a daemon from before them refuses the log once a start is queued. **Round 18.** `run_admitted` and `run_admission_ended` are new kinds, and `run_started` gained `dirty_paths` and `admitted_by` and `run_ended` gained `coverage`, each left out when null, so a daemon from before them refuses the log once one is recorded. Nearly every run in a working directory records `dirty_paths` from then on, so the floor is the commit that first wrote one.

## Descendants in a session of their own

**Round 15, item 2, requested by the operator on 2026-11-01.** A signal to the
command's group misses a descendant that called `setsid`, which leaves the group. The
question was whether Dromon can find such a descendant by the mark it puts in a line's
environment, or by another means that cannot reach another line's or the operator's
processes. What was decided and why.

- **The mark is not used.** **Fact, observed on macOS, Darwin 27.** The daemon cannot
  read another process's environment there, as `environment_reading_works` finds, so a
  walk by mark finds nothing. **Fact, by design.** A run's command carries no line's
  mark, only `DROMON_RUN_ID`, so that it is not a line's process and no line can stop
  it with `stop_process`. **Inference.** Adding a mark of the run's own would work on
  Linux, which reads `/proc/PID/environ`, but a descendant can clear its environment
  with `env -i`, and the mark would have to survive a daemon restart, which means
  recording a secret in the event log. Ancestry has neither weakness.
- **What is used.** `dromon.processes.attached` lists what descends from a root by
  parent, and the members of the groups those lead, whatever session each is in. The
  supervisor walks from its own process at `SIGTERM` and again at `SIGKILL`, and
  signals only what that walk found. A process identifier remembered from the first
  walk is never signalled at the second, so one that ended and was reused is not
  reached unless it descends from the supervisor. **Re-review of 4da3e0e.** Within one
  stop, between the walk and a signal, a descendant can also end and its identifier go
  to a process that is not one. The walk therefore reads each process's start time
  with `lstart`, and just before each signal `signal_if_same` reads the process's
  parent and start time again and turns the signal away if either differs, if the
  process is gone, or if `ps` cannot say. These checks come before the group signal,
  since the group signal ends the command and every orphan then has another parent.
  For the same reason a child is signalled before its parent, deepest first, because a
  parent that ends orphans its child and the parent check would turn the child away.
  The second full-gate run of 2026-11-01 showed this with a descendant in a session of
  its own, whose parent was the command.
  **Limit.** The check is itself a reading, so a window of a few milliseconds remains,
  smaller and not zero. It runs the `ps` command once per descendant. The `ps` runs in
  the C locale so that `lstart` is five words on every host and is read the same way
  twice. **Hypothesis.** `lstart` has one-second resolution, so a reuse within the
  same second by a process with the same parent is not told apart, and such a process
  is a child of the same parent and so a descendant anyway. A process is found only by its
  ancestry from the supervisor, and a process in another session cannot join a group a
  descendant leads, so a line's other processes and the operator's are out of reach.
- **A command that ends first** is not followed by a return until the descendants
  outside its group are gone or the 10 seconds have passed, and the survivors are
  then sent `SIGKILL`. The receipt note of a stopped run says how many descendants
  outside the group were signalled, or that the process table could not be read.

**What is not found, and what an operator must avoid.**

- **A descendant whose parent has exited** is no longer below the supervisor and is
  not found, because it was given to the system's first process. The launcher is a
  child subreaper on Linux and so finds such orphans, but it also reaps them. A run's
  supervisor is not a subreaper, since every orphan would stay unreaped until the run
  ends, and that behaviour could not be tested on this platform. **Hypothesis.** A
  subreaper supervisor that reaps adopted children with `waitid` and `WNOWAIT` is
  feasible on Linux and is the next step. macOS has no subreaper, so there a
  daemonizing command escapes whatever is built.
- **A command must not double fork or daemonize,** as the section on the command
  already says. The walk improves a stop for a descendant that is still attached to a
  living parent, such as a build tool's worker, and not for one that detached itself.
- **A supervisor that is killed,** or a command that ends and leaves background
  processes without any stop, is the lost-run check's, which finds only the
  supervisor's group and session.
- **The walk is not frozen.** The launcher stops the harness's group first so that
  nothing forks during its walk. That cannot be done here, because a stopped child
  makes Python 3.15's asyncio child watcher block on it, as the relay found. A
  descendant forked between the walk and the signal is not found.

## Failure modes

- **A supervisor killed with `SIGKILL`,** or a machine restart, leaves no receipt. The
  run ends as `lost`, and its command may still run, in a group of its own. The note
  says so, and the run blocks its scope as the section on a lost run says. Dromon does
  not end that group, since the group identifier could already be reused.
- **A daemon that dies after recording a run and before the word to go** leaves a
  supervisor whose input closes, so it exits without starting the command and without
  a receipt. The run then ends as `lost` with the note above, although its command
  never ran, and is cleared once its session is found empty. **Inference.** The window
  is one write to a pipe, so this is rare, and the record errs toward saying less is
  known.
- **A word to go that cannot be delivered,** because the supervisor is already gone,
  means the command never started. The daemon closes the supervisor's input, records
  the run as `stopped` with no exit code, and tells the line that nothing started.
  **Review of 2026-10-31, R6.** The result was once ignored, and the caller told the
  run had started.
- **Two starts at once** both pass the scheduler's checks before either is recorded.
  The event log refuses the second, and its supervisor is abandoned without the word
  to go, so its command never runs.
- **Checking and signalling a supervisor are two steps.** `stop_run` reads the
  supervisor's start time and then signals it, and POSIX offers no way to signal a
  process only if it still has a given start time. A supervisor that ends between the
  two, with its identifier reused by then, sends `SIGTERM` to the later process.
  **Accepted, review of 2026-10-31, R5.** That needs the identifier to come round
  within the time `ps` takes to answer. A port on Linux may close it with a process
  descriptor.
- **A command that leaves background processes** after it exits leaves them running.
  The supervisor ends its group, and the descendants below it, only on a stop.
- **A receipt that is malformed** counts as none, so its run ends as `lost` once the
  supervisor is gone.
- **The report directory** is the daemon's state, which no line can write. A daemon
  without one refuses every run.
- **A daemon in a sandbox that denies `ps`,** as an agent's sandbox does, cannot
  identify a supervisor, so every `start_run` is refused and nothing starts.
- **An output larger than 1 GiB** is recorded with its size and without a digest.

## Example, a run of the full gate

**Status.** An example of a declaration and of how a line uses it. This document does
not declare it. **Declaring a command is the operator's decision**, made in the project
file, and nothing here changes what the project declares.

**The problem.** A line's engine sandbox denies binding a Unix domain socket and running
`ps`, so a line runs `./scripts/check.sh -m "not socket and not live"` and reports that
the socket tests were deselected and that seven launcher tests that read the process
table were skipped. A run executes outside every engine sandbox, as the trust section
says, so it can run the whole gate.

**Round 15, items 1 and 2. What the gate states about itself.** The gate type-checks
every Python version the workflow's matrix lists, on both platforms. It reads the list
from `.github/workflows/ci.yml` with `scripts/ci_pythons.py`, which fails when it finds
no versions in the one-line form `python: ["3.12", "3.15"]`, so a gate that read none
cannot pass having checked none. **Fact.** Pyright reads the standard library stubs for
the version it is given, so the other interpreters need not be installed, and each run
took about 20 seconds on the author's host, four in all. **Fact.** The earlier gate
checked the interpreter it ran on, and the workflow's other interpreter found Python
3.12 errors it had missed. The last line of the pytest summary is now one line,
`not run here: N socket tests (...), N live tests (...), N process-table tests (...)`,
naming each kind left out and why, or `(all run)`, so a green gate cannot be read as
having run what it left out. **Limit.** The process-table kind is recognised by its
skip reason, which every such test shares, and a test finds one that does not. Another
kind of omission appears in the grouped list above that line, not in it.

**Round 15 review, V1 and G4. Reading the matrix strictly, and testing the loop.** The
reader first read only the one flow line, so a matrix `include` entry such as
`- python: "3.13"` added a version CI tested and the gate did not (fact, shown by the
reviewer). It now refuses a workflow with any other `python` key, in block, entry or
inline form, with an `include` or `exclude` key, or with an unquoted entry, which YAML
reads as a number, so `3.10` would become 3.1. **Inference.** A failure is the safe
direction, since a version the reader cannot see would otherwise go unchecked, and the
cost is that an operator who adds such a key must change the reader or the workflow.
**Limit.** The reader still does not parse YAML, so a version supplied by an expression
such as `fromJSON` is not seen. It is refused only if the line shape is absent, and the
other operating systems the workflow lists are not read, since the gate checks Linux
and macOS as written. The loop in `check.sh` is now run by tests with a stand-in `uv`,
in `tests/test_changelog_fragments.py`. They check the four calls, a failure of any one,
no call at all when the versions cannot be read, no default when the reader fails, and
the failure when a reader succeeds with no version. Removing the no-version check, or
defaulting a failed read, fails them (shown by editing the script and running them).

**The declaration.**

```toml
[runs.commands]
full-gate = ["./scripts/check.sh"]
```

With no arguments the gate runs the socket tests and the process-table tests, and
`pyproject.toml` still deselects the live tests, which spend subscriptions and are
never part of it. A run takes no arguments from a line, so a line cannot add `-m` to
this one or ask for the live tests. The command is not given a time limit, as the
deferred list says, and the gate takes a few minutes. Two cases stay refused. A daemon
that itself runs in a sandbox that denies `ps` refuses every `start_run`, and a line
with `read` access to its working directory may read a run but not start one, so a
review seat cannot.

**How a line starts it.** The line must own its role, or be a line of its own, and have
`write` access to its working directory.

1. Call `run_status`. It names the scope's latest runs and gives the `previous` value
   the next start must carry, or `none`. A scope with an open run, or a lost run that
   no one has cleared, cannot start another.
2. Call `start_run` with `command` set to `full-gate` and that `previous`. It answers
   with the run's identifier and its output file under `tmp/runs` in the working
   directory.
3. End the turn or do other work. When the run ends, a note from the harness reaches
   the scope's present holder, which is the role's owner or else the line that started
   it, and a daemon restart or a handoff does not lose the run.

**How a line reads the result.** The receipt is `RUN.run` in the daemon's report
directory, which no line can read, so a line reads what the daemon recorded from it.

- `run_status` shows the run's end, `exited` with an exit code, `stopped` or `lost`.
  Exit code 0 means every check of the gate passed. Any other code means a check failed,
  and 127 means the program could not start. A `lost` run says its supervisor ended
  without a receipt, and it blocks its scope until it clears or the operator clears it.
- The output file holds the gate's output, and `run_ended` records its size and digest.
  The line reads the file for the counts in pytest's summary line and reports them
  with the run's identifier and the commit it read, as a sandbox gate is reported.

**What the result proves.** The gate ran in the worktree as the line left it, with the
line's own `scripts/check.sh` and tests, which a writing line can edit. A green run
shows that the tree passes the gate it carries, not that the gate was untouched. An
operator who wants more declares a script outside every worktree, by an absolute path,
that fetches the gate from the reviewed commit. The same trust section says why.

## A gate run that a reading line may start

**Status.** Round 14, item 1. Designed, then implemented in `dromon.commitruns` and
the scheduler at the operator's direction, since four lines asked for such a gate.
Two decisions changed from the design, each said where it applies. The checkout is
in the daemon's state directory rather than under `tmp`, and `run_started` gains
`checkout` beside `commit`.

**The problem.** A review seat has `read` access to its working directory, so it may
not start a run, as the trust section requires, since a run writes outside the line's
sandbox. A review therefore reports a sandbox gate with the socket and process-table
tests left out, and the operator runs the full gate by hand. The run proposed here lets
a reading line start a gate on a commit it names, without letting it write any
worktree, by running the gate in a checkout that no line can write and that Dromon
removes afterwards.

**The declaration.** The operator declares such commands apart from the others, so
that no existing command becomes startable by a reading line.

```toml
[runs.commit_commands]
review-gate = ["./scripts/check.sh"]

[runs.commit_refs]
patterns = ["refs/remotes/origin/main", "refs/remotes/origin/feat/*"]
```

A name may not be in both tables, and declaring a commit command requires at least one
pattern, at most 16. **Round 14, review of 1449c5c, C1.** Each pattern must begin
`refs/remotes/REMOTE/`, with a remote named without wildcards, and anything else is
refused at start and reload.

**Who can move each allowed ref.** The following table is the operator's to check
against the project's lines before declaring a pattern.

| Ref | Who can move it |
|---|---|
| `refs/remotes/REMOTE/...` | The operator, by a fetch from that remote. A Claude Code line's enabled sandbox denies writing `refs/remotes` and `packed-refs` in the common git directory, as [`SANDBOX.md`](../protocol/SANDBOX.md) gives, and a Codex or Grok line keeps the whole `.git` read-only. Whoever can push to the remote moves it at the next fetch, so the remote's own access rules bound it too |
| `refs/heads/...`, `refs/tags/...`, `refs/notes/...` and every other ref | Any line whose sandbox may write the common git directory, which a Claude Code line's may, so such patterns are refused |

**Assumption.** The repository keeps its refs in git's files backend. A commit run is
refused in a repository whose `extensions.refStorage` names another, since the guards
name the files backend's places. A line whose sandbox is disabled is not confined at
all, and could move any ref, as it could write any file.

**How a line starts it.** `start_run` takes an optional argument `commit`, required for
a commit command and refused for any other. It must be a full commit identifier of 40
or 64 lowercase hexadecimal characters, never a name such as a branch, so it cannot
move between the check and the checkout. The line needs only `read` access to its
working directory, and a seat must still own its role, so the scope rule holds. A
commit run is stopped with the same access it was started with.

1. The daemon refuses a start while another commit run of the same scope is starting,
   and within 120 seconds after the scope's latest refused start, which
   `commit_run_refused` records. It then checks the commit with `git cat-file -e
   COMMIT^{commit}`, checks that the repository keeps its refs in the files backend,
   and checks that a ref matching one of `patterns` points at it, with `git
   for-each-ref --points-at`, in the project's repository, with arguments as an array
   and never a shell string. **Round 14, review of 1449c5c, C1.** Only a tip
   qualifies. Before, any commit a matching ref contained did, so a commit merged and
   reverted since, or fixed since, could run. **Round 14, re-review of 522c146, C1a.**
   The checkout's `.git`, the common git directory, its `refs`, `refs/remotes` and
   `packed-refs`, and each directory and loose file of a matched ref below
   `refs/remotes` must be real and owned by the daemon's user, not links, checked with
   `lstat`. `refs`, `refs/remotes` and `packed-refs` are read before and after the
   match, and a change of any refuses the start, so a swap while git reads them is
   caught too, and so is a fetch that ends meanwhile, which a retry after the cooldown
   passes. Before, with `refs` replaced by a link to a line's directory, a line's
   commit was accepted as the tip of `origin/main`. **Round 14, final check of
   951b9e7, item 2.** A real directory a line moved into the place of `refs` passed
   these checks, as the audit line confirmed. The daemon therefore reads the device
   and inode of `refs` and `refs/remotes` once as it starts, and refuses every commit
   run while either differs, with a restart as the remedy once the operator has
   checked them. Refs that cannot be read at the start refuse every commit run until a
   restart. **Fact, observed with git 2.56.** `git update-ref` of a remote-tracking
   ref, `git pack-refs --all`, `git gc --prune=now` and `git remote remove` keep both
   directories. **Inference.** A fetch, which updates remote-tracking refs the same
   way, keeps them too. It was not run, since lines have no network. **Residual.** A
   swap made before the daemon starts is anchored as found, and the sandbox's rule
   against renaming a parent of a denied path remains the first barrier, as
   [`SANDBOX.md`](../protocol/SANDBOX.md) gives.
2. It makes `commit-runs/RUN`, mode 0700, in the daemon's state directory, holding
   `run-home`, empty and mode 0700, and `tree`, filled with `git clone --no-checkout
   --shared` of the project's repository, then an `info/attributes` of `* -filter` in
   the clone, then `git checkout --detach COMMIT`, then a check that `HEAD` is the
   commit. A clone writes nothing into the project's own repository, as `git worktree
   add` would. **Changed from the design.** The design put the checkout under `tmp` in
   the project root. A line whose working directory is the project root could write
   there, so it is in the state directory instead, which every line's sandbox denies.
   The start makes or checks `commit-runs` with the other private directories.
3. The run then starts as any run does, with `tree` as its command's working
   directory, `run-home` as its `HOME`, uv's `UV_PYTHON` and `UV_PYTHON_DOWNLOADS` as
   "The interpreter" below gives, and its output file under `tmp/runs` in the
   reading line's working directory, which the daemon writes, not the line, as it
   writes the output of any run.

**Every git call of a commit run.** **Round 14, review of 1449c5c, C2.** The review
found that a commit's `.gitattributes` and `.lfsconfig` made the checkout start the
large file filter the operator's global configuration defines, which read the
commit's `.lfsconfig` and reached for the address it named before the command ran,
with the operator's credential helper available. Each git call therefore runs with
an environment of the daemon's `PATH` and fixed values alone, so no `HOME`, with
`GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` set to `/dev/null` and
`GIT_CONFIG_NOSYSTEM`, `GIT_ATTR_NOSYSTEM`, `GIT_NO_REPLACE_OBJECTS`,
`GIT_LFS_SKIP_SMUDGE` and `GIT_TERMINAL_PROMPT=0`. It passes `core.hooksPath=/dev/null`,
`core.fsmonitor=false`, an empty `credential.helper`, `submodule.recurse=false` and an
empty large file filter that is not required. The clone's `info/attributes` outranks
every `.gitattributes` the commit carries, so no path names a filter even where a
configuration git still reads, the project repository's own, defines one. Each call
runs in a session of its own and is bounded to 60 seconds, after which its whole
process group is killed, so a filter or other child does not outlive it.

**Starts are limited and isolated.** **Round 14, review of 1449c5c, C3.** The checks,
the clone and the removal run on a worker of their own, so a slow checkout never
delays the stops, launches and reconciliation the process worker serves. A scope has
at most one commit run starting at a time, and a second start is refused, not queued.
A start refused in the checks or the checkout costs the commit worker up to six git
calls, so it is recorded as `commit_run_refused`, with the line, its role, the
command, the commit, the reason and the time, and its scope starts no commit run for
120 seconds after, a cooldown that outlives a restart since it is read from the log.
A start refused before it reaches the worker, such as for a malformed commit, records
nothing.
4. `run_started` gains the optional fields `commit` and `checkout`, the directory the
   command ran in, so the record names what ran and where without reading the
   project's configuration. `workdir` then holds only the output.
5. The daemon removes every checkout that no blocking run names, after each
   reconciliation, with a removal that does not follow links, `shutil.rmtree` with a
   directory descriptor where `avoids_symlink_attacks` is true. It refuses commit runs
   where it is not. A lost run's checkout is kept until the run is cleared, since its
   command may still run there.

**The trust argument.** It is written for the operator to accept or refuse.

- **What runs.** The code at the tip of a remote-tracking ref matching `patterns`,
  which the operator's own fetch put there. **Fact.** A reading line can neither write
  that code nor change it after the check, since the identifier is a digest of the
  tree and the checkout is made by the daemon in a directory no line can write.
  **Inference.** A writing line with an enabled sandbox cannot move such a ref either,
  as the table above gives, so a line cannot choose what a commit run executes beyond
  choosing among the tips the operator fetched.
- **What a reading line gains.** It can make the daemon run any such commit's gate
  outside every sandbox, with the daemon's authority. **Inference.** This is no more
  than the exposure the trust section already accepts for a writing line that starts
  its own gate, since the code was committed by a line that could have started it
  itself. It is more where a commit's author could not start runs, such as a seat that
  does not own its role, since a reviewer can then run that author's code.
  `patterns` is how the operator bounds it, such as to `refs/remotes/origin/main`
  alone.
- **What the run can write.** A run is not sandboxed, so the commit's code may write
  anywhere the daemon may, other worktrees included. The checkout keeps the run's own
  writes out of every worktree, but a hostile commit is not contained. **Assumption.**
  The operator declares commit commands only where the committed gate is trusted as
  much as the gate a writing line runs.
- **What a reading seat can read.** **Round 14, review of 1449c5c, C4.** The command
  runs unsandboxed with the daemon's user, and its output file is written into the
  reading line's working directory. So a commit's code can print anything the
  operator's user can read, such as a credential, and a reading seat that could not
  read it itself can then read it in the output. This is the exposure an ordinary run
  gives a writing line, now given to a reader too. The fresh home only keeps the
  operator's settings, credentials and caches from being found by `HOME`. It is not a
  confinement, since the command can still name any path.
- **What is not shared.** The checkout has no virtual environment, so the command makes
  its own, with `uv sync --locked` in its first step. Its `HOME` is the fresh home,
  so uv starts with an empty cache and fetches the packages again, given the network.
  Nothing of a line's uncommitted work reaches it.
- **The interpreter.** **Fact, observed on 2026-11-05.** A commit run with the fresh
  `home`, `review-gate` on `d346f4a`, exited 2. The fresh `home` hid
  the interpreters uv manages under the operator's home, so `uv sync` took the first
  Python on the search path, a Python 3.14 without Tk, and the tests failed to
  collect. A commit run is therefore given `UV_PYTHON`, the path of the base
  interpreter of the virtual environment the daemon runs from, which is the project's
  own and the one the operator's gate syncs and runs in, and `UV_PYTHON_DOWNLOADS`
  set to `never`. The interpreter is named by its path, so nothing else of the
  operator's home is given. A start is refused before its checkout when that
  interpreter is not an executable file. The cache is not shared, since uv has no
  read-only cache and a shared one could be written by the commit's code through uv.
  **Assumption.** The daemon runs from the project's environment. One started from
  another interpreter gives commit runs that interpreter. Nothing makes the
  interpreter read-only, since the command runs outside every sandbox.
- **Round 18, item 2. The review gate's environment.** **Fact, from the run outputs and
  `git merge-base`.** The review gate runs that failed at collection for want of Tk,
  `r-c704cb3c0e07` on 2026-11-05 and `r-6d12763e52a8` on 2026-11-16, both used
  `/opt/local/bin/python3`, and both ran under daemons that did not hold the fix above,
  `3ba663e`, which reached `main` only in `aa45ba3` on 2026-11-16. **Fact.** Run
  `r-47d1a0b867ce` of `review-gate` on `4b1e2dd`, under daemon `3efb5bb`, which holds
  the fix, chose the daemon's own Python 3.12.12, collected every test and ran them
  all, and ended with 7 failed and 7848 passed. **Fact, confirmed by reproducing each.**
  All 7 came from where the run's paths lie, not from the code under test. Six probes
  in `tests/test_sign_in.py` took the project from the working directory, the checkout
  deep in the state directory, so the default socket path was 105 bytes and each probe
  stopped at that check. They now run in a short private directory of their own, and
  from a working directory deep enough to fail before they pass. The seventh, the
  scrubber's fixture test in `tests/test_evidence.py`, takes the user name from the
  last part of `HOME`, and the fresh home was called `home`, a word every scrubbed
  recording holds. It is now `run-home`, and a test checks that a scrubbed home is not
  read as naming it. **Fact, observed on 2026-11-18.** With a fresh empty home, the
  gate's git tests and its Tk tests pass, so the gate needs nothing else of the
  operator's home. The caches the audit found unwritable were a reading seat's local
  gate in its own worktree, which that seat may not write. A commit run writes its
  caches in its fresh home and its checkout, both its own. `tests/test_commitruns.py`
  now runs a commit command that checks the named interpreter imports Tk whenever the
  gate's interpreter does, and that the fresh home, mode 0700, takes a cache file, so a
  change that loses either fails the gate. **Not yet observed.** A review gate run on a
  commit holding these fixes, which needs the operator to push one and restart the
  daemon, since the run's home is named by the daemon's code. **Residual.** A test
  that reads the working directory as its project, or the last part of `HOME` as the
  user, can fail in a commit run alone, and neither the sandbox gate nor `full-gate`
  shows it. **Residual.** A daemon started from an interpreter without Tk gives
  commit runs that interpreter, and the gate then fails as before. The run fetches its
  packages again each time, given the network, since the cache is not shared.

**What a green commit run proves.** **Round 14, review of 1449c5c, C4.** Exit code 0
means that the commit's own command, such as its own `scripts/check.sh`, exited 0 in
a clean checkout of that commit, without any line's uncommitted files. It does not
show that the project's current gate passed, since the commit carries its own gate,
which can differ from the one on `main` now. It does not show that the commit is still
a ref's tip, only that it was one at the start. The output's test summary is the
commit's own output, which the commit's code writes, so it is labelled unverified as
for any run. The receipt names the commit and the checkout, so a reader sees what ran.
- **Scope and successor.** A commit run belongs to the reading line's scope as any run
  does, with the same `previous` rule, so a successor reads its record first.

**Failure modes.** A commit that is not found or not a tip is refused before
anything is made. A clone or checkout that fails removes its directory, and from round
14 records `commit_run_refused`. A daemon that dies during a run leaves the checkout, which a later
reconciliation removes once the run has ended or been cleared. A checkout left by a
crash before the run was recorded has no run, and the first check after a start
removes every entry of `commit-runs` that no open or lost run names, never following
a link, reading at most 4,096 entries at a time. A removal that fails is said once on
the daemon's standard error and tried again at the next check.

**Residual.** A slow start delays other scopes' commit run starts, which share the
commit worker, by at most the 60-second bound of each of its six git calls, and the
worker's queue of eight refuses further starts when full. A git call killed at its
bound is waited for 5 seconds, and a process that left its group by starting a
session of its own is not killed. The cooldown follows a refused start only, so a
scope may still repeat successful starts back to back, each a full gate. The checkout
is also a full working tree for the duration of the run, so disk use grows with each
open commit run, bounded by one open run per scope. **Rollback hazard.** A daemon from
before this change cannot decode `commit_run_refused`, so once one is recorded the
daemon cannot go back below it.

**Tests.** `tests/test_commitruns.py` covers the declaration and its refusals, the
event's fields together and its wire form without them, a refused name, short
identifier and uppercase identifier, an unknown commit, a commit outside `patterns`, a
checkout that holds the commit's tree and none of the uncommitted files and adds no
worktree to the repository, a failed checkout that leaves nothing, a wide or linked
base refused, a link in or at a checkout not followed, the sweep, a reading line
refused an ordinary command and allowed a commit command whose checkout is removed
after the end, the refusals before anything is made, a lost run's checkout kept until
it is cleared, a start's sweep, and the tool's `commit` argument. From the review of
1449c5c it also covers a commit a ref contains but does not point at, every pattern a
line could move, a repository without the files backend, git's environment, a filter
the operator's global configuration defines and one a configuration still read
defines, each run without the protections first as a control, a hook likewise, a git
call killed with its child at its bound, a refused start recorded with a cooldown
that outlives a restart, a second start refused while one is in progress, the
checkout made on the commit worker, and the fresh home. From the re-review of 522c146
it covers a link at `refs`, `refs/remotes`, a remote's directory, `packed-refs`, a
loose ref and `.git`, each with git shown reading through it first, a store of
another user, a store replaced during the match, and a matched ref outside
`refs/remotes`. From the final check of 951b9e7 it covers a real directory moved into
the place of `refs` and of `refs/remotes`, each accepted without the anchor first as a
control, the anchor kept through ref updates, packing and collection, a scheduler that
refuses and records a swap made after it was made, and refs unreadable when it was
made refusing every commit run until a new scheduler reads them. `tests/test_syncenv.py`
covers a planted `.venv/bin/python` never run and replaced, the environment every
step of uv receives, a worktree with no environment, a linked `.venv` moved without
following it, a failed step, an environment that is not relocatable, a `.venv` made
between the two moves, a wide or linked staging directory, and leftovers reported.
**Coverage gap.** No test runs uv itself, since uv needs the network, so its
behaviour is the experiment of 2026-11-01. No test runs Claude Code's sandbox, so the rule
against renaming `refs` is read from its code and not observed. The
real-process tests stand in for `ps` as the other run tests do. No test reaches the
network, so the large file filter's own behaviour is shown only by the review's
experiment, and the filter test stands in for it with a filter that records its run.

### The review line's flow

**Task of 2026-11-05, item 5.** The project now declares its commit command as
`review-gate`. A review line, the one seat of the review role, owning it and reading
only its worktree, uses it in this order, which
`test_a_review_line_runs_review_gate_end_to_end` follows in a real repository with a
worktree of its own.

1. `run_status` gives `previous` and lists `review-gate` among the commit commands.
2. `start_run` with `command` `review-gate`, `previous` and the full commit, which must
   be the tip of a ref matching `[runs.commit_refs] patterns`. Without a commit it is
   refused, naming the need for one. To review a branch, the patterns must cover it,
   such as `refs/remotes/origin/*`, and the branch must be fetched, which only the
   operator can do.
3. `wake_after` with the run's identifier as `task_id`, and the line ends its turn.
4. The run's end withdraws the wake, and the `Run ended` note, sent to the role's
   owner, gives the exit, the output's digest, a failed run's tail and the wake it
   cancelled. The output is `tmp/runs/RUN.out` in the review worktree, which the line
   reads, and the checkout is removed.
5. After a failure, a start on the corrected tip names the failed run as `previous`,
   and `run_status` links the two.

**What the flow found, fact.** Before this task the line could not wait for its run,
since `wake_after` named only engine tasks and processes, and `run_status` could show a
run whose output was complete as still running for up to a minute. Item 2 fixed both.
The flow found nothing else to fix. **Not covered.** The test runs a stand-in gate, not
`scripts/check.sh`, whose `uv sync` in the checkout needs the network and a fresh
home's cache, so the cost of the real gate in a commit run is not measured here.

## Waiting for a long suite

**Round 16, item 4, the audit line's request.** The audit line ran a long suite in
its own turn and lost it twice. **Fact, from its round 15 report.** A daemon restart
ended its turn while two background pytest tasks ran, which were marked stopped with
no completion record, and a suite run in the foreground had to fit the shell tool's
own time limit. **What ends such a wait today.** A wait held inside a turn ends with
the turn. A restart ends every turn in flight and the engine process with it, and so
the background tasks of that turn, and the shell tool bounds a foreground command,
which Dromon does not set. A hold at the turn or cost limit starts no next turn, so a
line that meant to come back to its own background task does not.

**What survives.** A suite started as a declared run and awaited with `wake_after`
on the run holds no turn open. The line starts the run, names it in `wake_after`, and
ends its turn. Each part outlives a restart and a hold.

- The run's supervisor is its own process, which a restart does not end, and the
  restarted daemon finds it by its identifier and start time, as above.
- The wake is `wake_scheduled` in the log, so a restart keeps it with its run.
- A hold at the turn or cost limit withdraws no wake. The run's end withdraws it and
  records the `Run ended` note, which waits in the held line's mailbox, and the
  operator's release leaves it to start the line's next turn.

Tests pin each of these, a wait across a restart and a wait across a hold at either
limit. **Inference.** Nothing ended this wait before this round either. The change is
that it is now tested and written down. **What is not fixed.**

- A reading line, such as the review or audit line, can start only `review-gate`, on
  a commit the operator has pushed. Its suite on an extracted tree is not a declared
  run, so it still waits inside a turn. An operator who wants it can declare a
  command with a parameter for the tree, as the parameters section above allows. That
  is project configuration and not code.
- The operator's stop of a line withdraws its wake on purpose, so a stopped line is
  not woken by the run's end. It finds the run with `run_status` once released.
- A wake waits at most 86,400 seconds. A run that outlives it lets the wake fire, and
  the end then reaches the holder as a note without a wake to cancel.
- A held line's turn starts only after an operator releases it, so the wait ends in a
  turn only when the operator chooses.

## Queued runs

**Round 17, item 1, the request of operations and of this line in round 16.** A start
that waits only for the machine status or for the project's slot was refused, and the
line retried by hand or passed the slot by mail. It is now kept, in a bounded queue,
and begins by itself.

**What waits.** `start_run` from a line's tool is made with the queue. Every refusal
that is not a wait stands, and is made before the wait is looked at, so a command the
project does not declare, a `previous` that is not the latest run, a line that does not
own its role, a parameter that fails its pattern and a line that already has a run
open are refused as before. Two things are waits, and both pass.

- The machine status defers runs, as [the machine's status](#the-machines-status) says.
  The refusal that told the operator once is not made, since a queued run says why it
  waits wherever it is shown.
- The project's slot. `runs.slot_lease` names one lease the project declares. While
  another line holds it, a start waits. The line that holds it is never held back by
  it. **Inference.** The operator named a gate slot that lines passed by mail, and the
  code had none. A declared lease is what the code has that holds one resource for one
  line, so the slot is one. Nothing takes the lease for a queued run, so a project that
  wants the queue to be the only way into the gate leaves the lease to its operator.
  Without the key nothing but the machine waits. A start without the queue is refused
  while the slot is held, naming the queue.

**The queue.** It is the map `queued_runs` of the state, from a queue identifier to a
`run_queued` event, oldest first, with at most `MAX_QUEUED_RUNS`, 8. A line has one run
at a time, so it has at most one entry, and a second start while it waits is refused
with its place. A full queue refuses with its size. The bound exists so that the daemon
carries no work it has not agreed to, and so that no line waits unseen behind a long
line of others. An entry holds the command, the run the line read as latest, a commit
for a commit command, the parameter values as given, the real path of the working
directory and the commit checked out there. It never holds the command as it will run,
which is built again from the declaration when the run begins.

**Seeing it.** The tool's answer says it queued, with the entry's place and what it
waits for. `run_status` ends with the same sentence while the entry waits, so a line
reads its position after a turn or a restart, and `previous` is unchanged until the run
exists. `stop_run` with the queue identifier withdraws the entry, recorded as dropped
and with no note, since the line asked.

**Beginning it.** The daemon looks at the queue at each pass of its loop and at least
every `RUN_QUEUE_POLL_SECONDS`, 5, while any entry waits. A look first drops each entry
that cannot start, then begins the first in order that nothing holds back, **at most
one in a look**, so two lines do not begin heavy runs in the same instant and the
machine's status is read again before the next. The run is the one `start_run` would
have made at that moment, with every check made again. The line is sent a note, which
wakes it, saying the queued run started as the run it names. The run's end is sent as
for any run, to the scope's holder. If the start is refused for a reason other than a
wait, the entry is dropped with the refusal as its reason. If a wait returned between
the look and the start, it stays queued. **Review of 883c00f, finding 4.**
`run_dequeued` follows `run_started`, since a start can still fail after the supervisor
is launched and the entry must stay until the run exists. A daemon that stopped between
the two events finds the run and the entry together. Before it drops or begins any entry,
a look closes each whose run the log shows, as started, with that run, and tells the line
that the run started before the restart and is not dropped. A run is the entry's when it
is the line's, of its command and commit, names as predecessor the run the entry read,
and its `run_started` follows this `run_queued` in event log sequence. Wall clock
ordering is insufficient because the clock can step backwards between these events.
Only a plausible matching run causes a log read. **Residual.** The reader loads the
whole log, so recovery time and memory grow with log size until a paged reader or an
index is added. No other start of the line is allowed while an entry
waits, so no other run has that predecessor. Without this a restart tried to begin the
entry again, was refused since the line's run had not ended, and told the line it was
dropped while it ran.

**Dropping it.** Each drop is recorded as `run_dequeued` with its reason, and the line
is sent a note with the reason unless it withdrew the entry. The reasons are that the
entry waited longer than `runs.queue_max_age_seconds`, that the line no longer exists, is stopped or is hibernated, that an operator released it, which
is done as the release is made, that it no longer owns what the run would write, that
its working directory is another path than the one asked about, and that the commit
checked out there has moved while the content the run would test changed or cannot be
told. **Residual.** Edits without a commit are not a change that
drops it.

**Following a commit of the same tree.** **Round 19, at core's and ops' request.**
After memory pressure had held runs for hours, the operator committed a line's
uncommitted tree exactly, which moved `HEAD` and changed no file a run reads, and every
such entry was dropped and lost its place. A start in a working directory now records
`content` in `run_queued`, the SHA-256 that `readiness.content_digest` gives, read off
the event loop as the start is queued. It is the path, mode and bytes of every tracked and nonignored untracked
file on disk, so it does not depend on `HEAD` or on what is
staged. When `HEAD` has moved and the content read again is the same, the entry is not
dropped. `run_retargeted` records the queue identifier, the commit it targeted, the
commit it targets now and the content, the entry keeps its place in the queue, and the
line is told. A content that differs, by one file or more, a content that cannot be
told now, an entry with no recorded content, as from before the field or where it could
not be read, and a commit command, are dropped as before, and the reason says which.
Git is read with `git ls-files --stage`,
`git ls-files --others --exclude-standard -z` and `git hash-object
--no-filters --stdin-paths`, neither of which writes, and only when `HEAD` has moved. A
tracked link is hashed in Python from its target, with the name git gives its blob.

**Round 19 review, item 1. The configuration does not steer the content.** The first
form hashed only the paths `git status` listed as changed, through the clean filters.
Audit showed, and core confirmed in real repositories, that a `core.fsmonitor` hook
hid an edit and was run, that a clean filter a tracked `.gitattributes` chose mapped an
edit back to its blob and was run, and that line endings the attributes normalise,
`core.fileMode` false, `diff.ignoreSubmodules` and a submodule's `ignore` key, which a
tracked `.gitmodules` may carry, each gave an equal content for different files.
Equality keeps a run and lets a receipt say it covers the tree, so each was a false
claim. Comparing stamps with the index instead was tried and does not suffice, since
any `git status` that finds a filtered edit equal records its stamps as clean, after
which no plumbing command lists it. So no file is trusted to be as committed. Every
tracked file is hashed from its bytes, without filters, with the mode the file system
shows. The reads give `-c core.fsmonitor=false` and load neither the user's nor the
system's configuration, so no read runs a program the configuration names. A
repository whose index holds a submodule leaves the content unknown, since the
submodule's files are not read. Each difference this finds where git sees none, such as
line endings a filter would convert, drops a run, which is the safe direction.

**Round 19 re-check, items 1 and 2.** `git hash-object --stdin-paths` reads one path a
line, unquotes a line that begins with a double quote and strips a carriage return that
ends one. Audit showed, and core confirmed, that a tracked `"a"` or `a` with a
carriage return, beside a tracked `a`, was hashed as `a`, so an edit of it gave an equal
content. A tracked path that begins with a double quote or holds a carriage return or a
newline now leaves the content unknown, as before round 19, rather than being quoted,
since a refusal cannot be read back wrongly. Each link also started a git read of its
own, and audit measured 300 links at 7.1 seconds, with no deadline on the whole. Core
measured 100 links at 2.8 seconds. A link's blob is now named in Python, as the SHA-1 of
`blob`, a space, the target's length in bytes and a NUL, followed by the target, which a
test compares with git's own name. The whole digest has one deadline of 30 seconds,
`CONTENT_SECONDS`, of which each git read is given only what is left, and the paths are
not examined past it.

- **Cost.** Each read hashes the whole tracked tree, which is bounded by 200,000 index
  entries, 128 MiB of listing and 30 seconds for the whole digest, with at most 5
  seconds more to end a git read killed at the deadline. A larger tree leaves the
  content unknown, so its queued runs are dropped on a move of `HEAD` as before round 19.
  The listing is counted as it is read and refused at the bound, not after it is read
  whole.
- **Failure modes.** `HEAD` can move again between the look and the start, and the
  next look compares again. The run's own receipt records the tree it ran in any
  case. A content that cannot be told is treated as changed, never as the same. A file
  edited while it is hashed may be read in either state.
- **Coverage limits accepted on 2026-11-22.** A `.gitignore` the line writes can
  hide an untracked input from the digest. If the rule is already present when the
  digest is taken, changing the ignored input leaves the digest unchanged. Hashing
  `.gitignore` itself does not prevent this. An unchanged symbolic link also hides
  a changed referent outside the tree. The digest hashes the link target text and
  mode rather than the bytes reached through it. Equal digests therefore do not
  establish that all inputs read by a gate are unchanged.
  A gate that depends on either kind of input should use a tracked regular-file
  snapshot inside the checkout, prepared before queuing, and read that snapshot
  instead of the ignored input or external referent. If this is not possible, the
  operator must independently pin and validate those inputs and run a fresh gate
  for the selected versions. Digest equality alone cannot preserve verification
  coverage for them. These limits apply to both queued content comparisons and
  receipt comparisons. The tests pin both observed equalities. Ignored files are
  excluded deliberately because reading them all would include caches.
- **Residuals.** Ignored untracked files are not compared. A submodule, a
  tracked path that is now a directory, that begins with a double quote, or that holds
  a carriage return or a newline, a tree past the bounds above, and an unborn `HEAD`,
  all leave the content unknown. A link's name assumes git's SHA-1 object format, so
  in a repository of the SHA-256 format it differs from git's own, while still
  depending on the target alone, which is all equality needs. The repository's own
  configuration is read, as git needs it, and a line's sandbox guards it. A git older
  than 2.32 does not honour `GIT_CONFIG_GLOBAL` and reads the user's configuration,
  which no longer bears on the bytes hashed. `tree_digest`, which a receipt compares
  first, still reads `git status` with the repository's and the user's configuration,
  so a monitor hook or a filter can hide an edit from it and runs as it is read. That
  predates round 19 and is left for a later item.

A line that edits while its run waits has the edited tree run, and the
receipt names the tree that ran, as round 16 made it. A held line keeps its entry,
which may start while it is held, since a hold stops turns and not runs.

**The age bound.** **Review of 883c00f, finding 1.** An entry waits at most
`runs.queue_max_age_seconds`, by default `DEFAULT_QUEUE_MAX_AGE_SECONDS`, 7,200, from
60 to 86,400. Without a bound a slot holder that kept renewing, or a status that never
cleared, held the entry and so every other start of the line for ever. The default is
eight quarter hours, the queue's size at the length of the full gate, so the last of a
full queue still starts, and a longer wait says the slot or the machine is stuck. The
drop is an event and a note naming the limit and what the entry still waited for, and
the line decides whether to start again. The age counts from `queued_at` by the
daemon's wall clock, so a clock that steps forward drops entries early, which is a
failure toward telling the line, not toward a start nobody asked for.

**Values in the log.** **Review of 883c00f, finding 2.** An entry holds the parameter
values as given, since the run is started from them, so they cannot be masked as
`run_started.argv` is. The daemon instead refuses to queue a start for which any value
changes under credential scrubbing, by pattern or by the literal secret values of the
project, and says why, so a permissive parameter pattern cannot put a token in the log
through the queue. The refusal means the line starts the run when nothing defers it, or
does not pass a credential as a parameter. Credential patterns also refuse ordinary
values that have the same shape. For example, a public example label consisting of
`ghp_` followed by 36 letters is refused even with no configured literal secrets.
The operator can choose a label that does not match, or wait until both deferrals
clear and start directly without queuing. Configured literal secret matches remain
intentional refusals because the queued event would carry the secret. **Residual.** A credential that neither the
patterns nor the literal values recognise is recorded, as in any text.

**Failure modes.** The event log refuses the new events in a daemon from before them,
so rolling back after a queue entry is recorded needs the log's floor, which
[`EVENT_LOG.md`](../protocol/EVENT_LOG.md) names. A daemon restart keeps the queue and
begins it again, from the state alone. A queued start whose wait never ends stays in the
queue until the age bound, the line is stopped, hibernated or released, or it withdraws
it. The slot's holder may keep the lease for its whole time to live, so a run may wait
that long, up to the bound.

## Not implemented

**Deferred.** These are left out of the smallest feature, and named so they are not
mistaken for oversights.

- Free arguments from the line, beyond the declared parameters of the task of
  2026-11-05, per-command environments and per-command working directories.
- A time limit on a run. A lease's expiry bounds the resource, not the process.
- Showing runs in `line_status`, `role_status` and the client's status. Only
  `run_status` shows them, and the end note reaches the holder.
- Ending a lost run's surviving command group. The operator inspects and ends it, and
  reconciliation then clears the run, or the operator clears it by hand.

## Porting notes

The supervisor is a Python process, which a port replaces with a native one. Opening one
step at a time is `openat` with `O_NOFOLLOW`. The start time is read with `ps`, whose
`lstart` field macOS and Linux share, and a port may read `/proc/PID/stat` on Linux or
`proc_pidinfo` on macOS instead, at a finer resolution.

## Tests

`tests/test_runs.py` covers the project table, the event rules, a restart that finds a
run ended while the daemon was down, a restart that finds it still running and stops
it, a handoff that makes the successor read the record first, a supervisor that died
while the daemon was down, a reused process identifier, a link in the output path,
a stop before and after the command starts, and the tools. The review of 2026-10-31
added a named pipe at the output path, which fails on 09003fa, a lost run whose
command survives and blocks until it ends, an unreadable table that keeps it
blocking, the operator's clearance through the client, a read-only seat that owns its
role, a word to go that cannot be delivered, two starts at once, a `ps` that
complains, a relative program, the declared argv in the log, and a command that
ignores `SIGTERM`. **Coverage gap.** `ps` cannot run inside an agent sandbox, so most
real-process tests stand in for the start time with whether the process answers a
signal, and for the process list with the processes the test started, while `getsid`
is real. The one test that reads the real table is skipped there, and `ps -A` is not
run by any test that runs in the sandbox. Round 14 added the test summary, its bounds,
its reading of a link or a named pipe, and the links between failed runs and their
corrections in `run_status`. **Round 15.** The descendant walk is stood in for by a
function in the sandbox, and a real-supervisor test that starts a child with `setsid`
runs only where `ps` runs, which is the supervised full gate.


**Round 20.** A new untracked file was absent from the queued content digest,
so committing it changed tracked membership and dropped a gate even when no file
changed. Nonignored untracked files now use the same isolated git environment,
mode inspection, link hashing and raw byte hashing as tracked paths. The combined
listing is bounded by the existing entry limit, with the untracked read limited to
the entries still available, and every read shares the existing deadline. Listing
byte bounds and unsafe path refusals still apply. Repository ignore rules determine
which untracked files participate. User and system git configuration remain disabled.
The external `core.excludesFile` is set to the null device, so a user ignore file
or a repository setting that points outside the checkout cannot hide new files.
Committing a previously untracked file with identical bytes and mode preserves the
content. Ignored files and edits concurrent with hashing remain outside this guarantee.


### Queued source identity

The line tool `run_status` and the client `dromon run status` show the state
`queued`, the recorded working directory commit and the recorded content digest
for each waiting entry. A commit command also shows its explicit target commit.
The structured client answer uses `workdir_commit` and `content` with null when
unknown. The text renders those values as `unknown`. These are identities recorded
when the entry was queued or last retargeted. They do not certify an immutable
snapshot or identify files as they change during execution.

This projection adds no events and survives replay through the existing queue
records. The queue size and wait reason bounds still apply. The response reserve
test includes the additional fields at their maximum lengths. Completed and dropped entries leave the active projection. The last four dequeued
entries remain in `queue_history`, with their outcome, reason, source identity and
resulting run identifier. The most recent retarget records the previous commit.
These bounded projections replay from the log and survive restart. Earlier history
remains in the event log. The list deliberately bounds retention rather than
loading the whole log on every status call.


### Working tree gate snapshots

A supervised working tree run captures tracked files and nonignored untracked
regular files into a private directory before releasing its supervisor. A queued
run captures when it starts, rather than when it enters the queue. The source
worktree and index are not changed. Later source edits and commits do not change
these copied inputs. Ignored untracked environments and caches are not copied. Tracked files remain
inputs even when ignore rules match them. Any listed input under a directory named
`secret`, including a tracked or nested path, refuses the run before copying.
Ignored untracked secret paths are absent from the listing and are never copied. The gate
creates its own environment through its declared command.

The receipt records `snapshot` and `snapshot_digest`. The digest is SHA-256 over a
versioned manifest of sorted path bytes, executable mode, file size and copied
file bytes. Each integer has a fixed width and names are length prefixed. The
line and client receipts display it. Old receipts without these fields retain
their prior meaning. The content comparison uses the copied tree rather than
source bytes read before capture. Snapshot directories follow the existing
private checkout cleanup lifecycle, including loss and cancellation.

Capture permits at most 100000 files and 256 mebibytes of file bytes, with a shared
30 second deadline for listing and copying. Listings also have the existing
128 mebibyte byte bound. Private repository metadata preparation uses the existing
bounded Git subprocess runner, with at most four calls of 60 seconds plus bounded
reaping. The metadata clone uses shared immutable Git objects and does not check
out a second copy of the input files. Object storage and refs remain repository
metadata rather than part of the input digest. A source object store removed or
pruned during execution can therefore break Git operations in the private tree.

Symbolic links and special files are refused, including links in parent paths.
Missing tracked files stay absent. A file whose size or modification metadata
changes while read is refused. Capture is a finite interval rather than an atomic
filesystem transaction across files. Concurrent writers can produce a combination
of individually stable file versions. The digest identifies that exact combination.
A caller requiring one instant across files must quiesce writers before starting.
The copy is isolated from source edits, rather than a confinement of the gate
process. Gate commands run with daemon authority and can modify their own inputs
or read external paths. Such external inputs are outside this digest.

A local capture of this repository on 2026-12-01 copied 536 files and 10520769 bytes
in 0.449 seconds. This observation excludes metadata preparation and depends on
machine load and the tree contents. It is not a performance guarantee.


Snapshot gates receive only `PATH`, `HOME`, `TMPDIR`, `LC_ALL`, `UV_PYTHON`,
`UV_PYTHON_DOWNLOADS` and `UV_CACHE_DIR`. The home and temporary directory are
private to the run. The interpreter is selected by the daemon and Python downloads
are disabled. Tool lookup and cache selection follow the operator environment as
described below. Python startup settings and test selection variables are not
inherited. The receipt records sorted comma separated `environment_names` and the
PATH digest and directory count. Cache locations are not recorded. The interpreter,
its installed site customizations, selected tools and cache remain trusted external
inputs. This environment is not a filesystem sandbox.

After the supervisor ends, the daemon computes the snapshot manifest again on
its worker before cleanup and records the result in the end receipt note.
`unchanged` means the final listed inputs match the starting digest. `changed`
means they differ. `unverifiable` means the bounded check was refused or could
not read the copy. A command exit with either latter result is a failed gate regardless of its
exit code. The structured `snapshot_integrity` field records the outcome. A
snapshot gate passes only with an unchanged result and process exit zero. An
older snapshot receipt without integrity verification also fails closed. The
raw command exit code is preserved. Structured receipts expose `failed` and
`covers_snapshot` so callers do not have to infer integrity from prose or exit
code. Failed integrity cannot correct an earlier
failed gate, and both receipt interfaces deny coverage of the starting digest. The check uses the same byte, file
and time bounds and a temporary copy that is removed afterwards. Ignored build
outputs do not enter the manifest. Nonignored additions do enter it. The check
cannot detect a temporary edit restored before verification, nor prevent
another process with daemon authority from interfering. Commands and other
processes with that authority must therefore be trusted to preserve inputs
during execution. Lost runs retain the same uncertainty and are not proof that
a surviving descendant has finished writing.
## Command access and registry reload

**Round 21. Fact.** Visibility of a declared command does not authorize a start.
A command with no policy retains the existing ownership and working directory
access checks. A command with a policy also requires either its line identifier
or its current role identifier in the corresponding allow list. An empty policy
denies every line. Role permission never grants a reading seat writing access or
lets a seat start a role run while another seat owns the role.

Default deny applies only to commands that name a policy. Omitting a policy
keeps access open to every line that meets the existing checks. Name a policy
for any command that matters.

```toml
[runs.commands]
proof = ["./scripts/proof.sh"]
[runs.policies.proof]
lines = ["standalone"]
roles = ["ops", "review"]
```

Each list has at most 128 identifiers. Unknown commands and unknown policy keys
are refused. The lists are alternatives. The start records the matching line
rule, or the matching role rule, or `legacy-unrestricted`, in
`run_started.authorization`. The line rule takes precedence when both match.
Authorization is checked before parameter matching, before queueing and again
before recording the start. A denied start launches no command and records no
start. A queued start is checked again when it begins.
Immediately before recording the start, the scheduler rechecks policy permission,
role ownership, working directory access and the prepared working directory and
role identity. These checks and the event append form one uninterrupted critical
section on the daemon event loop. A refusal abandons the prepared supervisor
before releasing its command. Commit commands still permit reading access.

The operator uses `dromon reload --runs-only --operator NAME` to reread the project
file and replace only the run registry. The normal full reload also audits its
run registry replacement. Parsing validates the file before installation. A
malformed unrelated table therefore still prevents a runs-only reload, but valid
changes outside runs remain unapplied. The audit event `run_registry_reloaded`
names the operator, time and previous and installed registry digests. The
operator identity is the local client's claim, under the existing client socket
trust boundary. No line tool exposes this operation.

Changing or deleting a command is refused while its run is open, lost without
clearance or queued. Changing its parameters or policy counts as changing it.
Changing global commit refs, the slot lease or queue age affects every command.
Any registry change during a supervisor start is conservatively refused. This
prevents an awaiting start from recording a different registry than the one that
validated its arguments. An unchanged registry can reload during a run.
Validation, audit append and installation contain no suspension point. A failed
validation leaves the registry and audit log unchanged. The registry itself stays
in the operator file. Replay preserves its audit history, while restart loads the
current file rather than reconstructing a registry from audit digests.

**Inference.** Leases, machine status paths, disclosure settings, line limits and
wake policies can use the same validate then install pattern. Several already
participate in full project reload. This change adds no separate reload for them.
Engine factories, sandbox construction and external services retain their current
restart requirements.

## Additional receipt provenance

**Round 21. Fact.** New starts record `execution_dir`, the resolved checkout in
which the command runs, and `main_dir`, the project root. They separately record
`main_commit` and `main_tree` for that root. The existing `workdir_commit`, `tree`
and `content` continue to describe the role or line working directory. A commit
run records its private execution checkout and selected commit as before.
Unreadable main commit or tree evidence is null rather than a claim of a clean
checkout. Old events without these fields retain null values.

`config_digest` is SHA-256 over canonical JSON of the complete run registry.
It covers command arguments, commit commands and refs, parameter definitions,
policies, slot and queue age. It is not a digest of the whole project file.
`interpreter` identifies the supervisor's Python executable. A declared command
can select another interpreter or start other programs. This field cannot attest
their interpreter versions. The command arguments remain in the event for that
purpose. Status views and the completion note include this provenance.

**Residual.** These fields are observations before command release, not a locked
snapshot of mutable checkouts. Edits concurrent with hashing or execution can
change what a command reads. Ignored files and the existing tree digest coverage
limits remain outside the main checkout evidence. Working tree runs use the
private gate snapshot described above. Their execution directory names that
snapshot while main checkout evidence still names the source checkout. Registry
authorization and configuration evidence are retained alongside snapshot and
integrity evidence. Commit commands retain their exact commit checkouts. No live
engine was needed to establish these run boundaries.

**Residual.** Main checkout evidence is sampled before command execution. A writer
can change it during or after sampling, and ignored files are outside the tree
digest. The interpreter field identifies the supervisor Python executable. A
command can invoke another interpreter or execute non-Python programs, whose
identity this receipt does not attest. The configuration digest covers the run
registry rather than all daemon settings. Startup loads the current file even
when the log holds an old run. The registry change refusal applies to reloads in
the running daemon, rather than to operator edits while it is stopped.


## Snapshot tool lookup and cache

Snapshot gates derive PATH from the daemon environment. The operator can override it
with the string `runs.gate_path` in the project file. Filtering preserves order and
removes relative entries, absent directories and directories within any configured
line workdir, additional writable root or snapshot. Links are resolved before the
comparison. Receipts record only a SHA-256 digest of the resulting PATH string and the directory
count beside the environment names. Directory text is not recorded for new runs.
The check.sh preflight requires uv, git and shellcheck and refuses a missing tool
with a fixed reason naming only the tool. Each selected executable and its resolved
target are checked against line write roots and the snapshot using the Codex launch
boundary. This also rejects individual file grants and links from retained directories.
The script invokes its tools by name again. No executable descriptor is pinned between
preflight and invocation. Replacement or retargeting during that interval, as well as
interpreters and dependencies loaded by those tools, remains outside this check.

The private HOME does not select the uv cache. UV_CACHE_DIR explicitly preserves the
daemon environment value or selects the daemon user's platform default. Linux also
honours XDG_CACHE_HOME. This trusts the daemon user's cache contents and installed
tools. Gates already execute with that user's authority outside line sandboxes.
Directory filtering is an observation before launch and does not prevent later tool
replacement by another process with that authority.
