# Reverse Prompt

> **Navigation**: [Process](./README.md)

A state file, overwritten whole after each task.

## 2026-12-02, round 21, the other project first, governor mode, all known issues

**The other project.** It upgraded to `d703cb3` on 2026-11-22, its upgrade check passed
and its account check answered. Its 26 later notices were read and acknowledged. Its
next stage needed three things from the declared run registry, and pull request 195
provides them. A command can carry a policy naming the lines and roles that may start
it. The registry reloads without a restart. A receipt records which main checkout a
fixed command ran against. The upgrade check's output is also bounded. Nothing of ours
blocks it. It was told of each new main in messages 628 to 631, and to upgrade to
`4429a16` or later.

**Governor mode.** The operator chose authority scoped by a written policy per project
and spending from an operator backlog within daily caps. The design is
`docs/architecture/GOVERNOR.md`, pull request 194, reviewed twice by two reviewers and
revised to answer every finding. Phase 1 observes only and spends no quota. Each
managed daemon may export a status file with its last authenticated human input, 198.
A deterministic collector reads allowlisted relay files and exports and detects
attention drought, and its digest is delivered through the operator's relays and shown
by `dromon governor status` and `digest`, 199. Phases 2 to 8 are not started. The
operator has not yet decided whether the governor may answer free-text questions.

**Also merged.** Gates now run on an immutable snapshot of the tree with a fixed
environment, refuse secret inputs, and fail if the snapshot changed, 200. That was every
line's top request for two rounds. Live gates through the restarted daemon then found
three regressions in it, each fixed, 203 to 205, and a full gate through the daemon
passed on `4429a16`. Stale budget handoffs now lapse, and two production
races are closed, 197. The engine check shows the daemon's own notes again, and Claude
Code's title message is handled, 196.

**Security.** audit-astra found that the operator relay writer appended through a
pre-existing hard link, and audit then found that the daemon truncated a line's scratch
file through one. Every daemon and client truncating or appending write now refuses a
multiply linked file on its descriptor, 201. A probe in the operator's own sandboxed
session found that Claude Code's sandbox refuses to make such a link. Codex's sandbox
was not tested.

**Reviews.** Every branch had an independent review, and each review found something
real. Examples are a digest that would have been mailed every interval, an inherited
environment that could change a gate's test selection, a revocation race in the
registry, and receipt wording that claimed more than a snapshot run tested.

**Team.** OpenAI seats owned every role. audit-astra's Codex turns failed three times
on 2026-12-02. The Codex transcript showed the cause, a content safety refusal of its
security probes, which Dromon had not recorded. Dromon now records it, 202. The audit
role ran its security reviews on its Claude seat as the allowed fallback and returns to
audit-astra at the end of the round. Whether an OpenAI seat can hold audit is the
operator's decision.

**Drivers.** No pertinent model was released publicly between 2026-11-22 and
2026-12-01, so the drivers are unchanged.

**Experience reports.** All seven seats reported. Five were SATISFIED. runtime-sol and
capabilities-sol were NOT SATISFIED, because immutable gate snapshots were not yet live
in the running daemon. The daemon now runs them. The operator's report is in the main
checkout's `tmp/reports`.

**Not verified.** No governor digest has been delivered from a real managed project.
The other project has not run any round 21 commit. Codex's sandbox was not tested for
hard link creation.
