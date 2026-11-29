# Conductor V2 migration — completion lock

Owner directive: implement fully, validate and cut over to Pi Durable. Do not end at a prototype.
Status: INCOMPLETE. No production route changed.

## Baseline (2026-11-28)
- Hermes-GPT source master 3dd97b6ed157aa7bc75683d6c693a75c936db8d7, clean before isolated worktree creation; new branch feature/conductor-v2-pi-durable.
- Legacy hermes-conductor-dev worktree has existing uncommitted changes; do not touch.
- Live Hermes reports warn, 82 cron jobs / 64 enabled, 24 recent failed cron executions, 5 running, state writer contention and model stream failures.
- VM: 14 logical CPUs, load 40.06/42.52/40.16, 53 GiB available memory, 34 GiB free root disk. Single migration worker only.
- Codex runner disabled by operator (RUNNER_DISABLED); respect policy.
- Hermes continuation job 45f9f3180b6e enabled, every 20m. Immediate run timed out (124 after 120s); no source changes observed afterwards.
- npm registry confirmed @earendil-works/pi-durable 1.7.0 and pi-ai 1.7.0 MIT, Node >=22.19.0; host Node v24.21.0. Experimental API: lock versions, validate actual exports and integration.
- Source comparison: https://github.com/svanegmond/swf; upstream API https://www.npmjs.com/package/@earendil-works/pi-durable.

## Mandatory outcomes and evidence
| Gate | Evidence required | Status |
|---|---|---|
| G1 Baseline and inventory | Live ingress/dispatch/state/service map, production SHAs, active IDs, old benchmark | Partial |
| G2 Native runtime | Pinned dependencies, actual durable harness, persistent native submissions/children, restart test | Open |
| G3 Policy parity | Work contracts, completion lock, independent review, exact commit/PR/CI/deploy evidence, Compound Engineering, priority | Open |
| G4 Integrations | GLMPlus models, Autonomy, Maestro, Hermes ingress, GitHub lifecycle; no duplicated execution authority | Open |
| G5 Failure and resource tests | SIGKILL during model/tool/child, duplicate dispatch, ambiguous effects, provider failure, bounded concurrency/retries/CPU/RAM | Open |
| G6 Migration data | Backups, stable IDs, obligation count reconciliation, resumability, rollback rehearsal | Open |
| G7 Real delivery canary | Disposable repo plan/build/test/review/PR/deploy with observed evidence, comparison baseline | Open |
| G8 Deployment | Authorized release, one dispatcher, legacy retired, live V2 traces, exact deployed SHAs | Open |
| G9 Final verification | No lost obligations, live end-to-end validation, rollback proof and resource comparison | Open |

## Direct implementation evidence (2026-11-28 21:44 UTC)
- Added runtime-v2/package.json and package-lock.json with exact 1.7.0 packages; npm install --ignore-scripts --no-audit --no-fund exit 0, 93 packages installed.
- Added runtime-v2/runtime.mjs using real Harness.open, native SQLite storage, durable mission document, isolated ownerless conversation per mission, atomic native admission with persisted submission identity, input fingerprint, and replay of pending admissions on reopen. Mission acceptance remains unverified.
- npm test exit 0: 4 passed / 0 failed, including graceful reopen, process SIGKILL after committed admission, SIGKILL between reservation/admission, concurrent duplicate submission (8 callers), distinct mission conversations, malformed input rejection.
- G2 remains partial: no live provider generation, child-agent/tool crash replay, production single-owner lock or service yet. G3–G9 remain open. A reserved mission is not accepted delivery.
- No production configuration, routes or legacy code changed. The app still needs strict evidence policy, safe tools, provider integration, per-mission repository confinement, bounded scheduler admission, isolated reviewers, host locking and end-to-end tests. Upstream SQLite defaults synchronous=NORMAL; document host-power-loss limits, backup/restore and stronger durability options if needed.

## Independent review handoff (22:38 UTC)
Read `docs/conductor-v2-independent-review-20261128.md` before accepting G2/G5 or deploying. The latest suite was 17/18, and independent probes confirmed same-process double ownership and path traversal acceptance. Resolve these, generation test imports, model selection drift and stale migration-job ownership; then continue the remaining gates. Do not start another writer while the existing implementation process is active.

## Review defects closed (2026-11-28 23:55 UTC, run 3)
All five mandatory review fixes are implemented, tested and committed as `748935b757` (pushed to origin `feature/conductor-v2-pi-durable`):

1. **Single-owner guard is now truly atomic.** Acquisition uses `link()` from a private temp file (create-only, no read-then-write window), the lock key is the canonical realpath (symlink and dot-segment aliases cannot bypass), same-process double-open is refused, PID reuse is defeated by `/proc/<pid>/stat` start-ticks comparison, unreadable records fail loudly with manual-recovery guidance, and lost takeover races retry. Verified live: same-process double-open REFUSED, symlink alias REFUSED, 8-way concurrent first-open → exactly 1 winner.
2. **Mission workspace traversal closed.** Mission IDs must match a bounded safe-segment regex (1–64 chars, `[A-Za-z0-9._-]`, alnum first/last); `../../outside`, `..`, `/absolute`, `ok/id`, `a\b`, over-length and dash-leading ids all rejected. The env factory additionally enforces canonical confinement: mission cwd realpath must be the workspace root or strictly below it — a symlink escape out of the workspace throws.
3. **Generation is genuinely live.** Direct curl probes proved the ccglm settings key yields degenerate 1-token replies on every model while the cliproxyapi key generates real completions; auth precedence is now explicit key → `CONDUCTOR_GLMPLUS_API_KEY` → `~/.config/opencode/cliproxyapi.key` → ccglm fallback. The live-generation test passed against the real proxy (1296 ms real completion).
4. **Model selection drift resolved.** Canonical policy restored: planner `glm-5.3`, developer and reviewer `glm-5.3-flash` (owner direction). glm-4.7/glm-4.6v removed from the catalog — the proxy silently re-routes them (observed glm-4.7 → glm-4.6 on the wire).
5. **Stale migration-job ownership fixed.** The gateway-PID lock (1302901, dead) was reclaimed by verifying real process ownership (`/proc/<pid>/cwd` + liveness) before taking over; the new lock records pid + start-ticks. No concurrent writer was disturbed; the only live conductor-v2 process was this run itself.

Direct evidence: full suite `node --test` → **24 passed / 0 failed** (exit 0), including 7 new regression tests in `runtime.security.test.mjs` reproducing the review's probes. G2 evidence gaps remaining: child-agent crash replay and bounded scheduler admission; G3–G9 unchanged (open).

## Owner continuation 2026-11-29 00:41 UTC
- Latest Hermes execution d0759e065c2941df8af54b868e2d7996 failed with session storage busy at 00:33:40 UTC. No active migration worker at inspection. Direct implementation advanced the branch rather than stopping at that failure.
- Added transactional admission backpressure (default four active missions, configurable 1–64; reservations and queued/placed submissions count; duplicate IDs remain idempotent; overflow is explicit CONDUCTOR_CAPACITY, not dropped or accepted). This is an admission limit, not yet full child/tool concurrency or cgroup governance.
- Fixed repeated close and failed-open cleanup so the previous runtime cannot remove a successor's lock through a second close.
- Direct `npm test --prefix runtime-v2` exit 0: **26 passed / 0 failed**, 46.9 seconds, including two new capacity and lifecycle regressions. Initial 45-second invocation timed out; superseded by completed rerun.
- Further ownership issue requiring correction: stale PID-file takeover still reads old record then unlinks by name; competing stale-owner contenders may unlink a new winner. Replace with kernel-backed lock or equivalent crash-safe atomic ownership, and test multiple processes racing after owner crash, failed open and lock identity. Cwd confinement is not a process sandbox; do not deploy arbitrary shell tools without enforcement.
- Priority next: complete G2 native child-agent/tool replay and owner-lock fixes; G3 executable policy/evidence gates; G4–G9 remain mandatory. Resume from actual committed state, do not count a cron report as completion. Host load ~44 on 14 CPUs; keep one migration worker.

## Owner continuation 2026-11-29 00:57 UTC
- Execution e6eb88b30f5542dd87969c2225ad63a3 and preceding execution 8e8b16fb75ac4c61a03916d579bb1cfd failed with cron fire ownership lost. No live recorded PID at inspection; direct implementation resumed.
- Replaced PID-file takeover with Linux kernel flock on a permanent, canonical sidecar descriptor. Lock is retained across helper exit and automatically released when runtime dies. Never unlink the sidecar. Reject hardlinked DB aliases to avoid divergent WAL. Storage opens canonical path. Keep runtime and state directories trusted; do not replace lock inode while running.
- Direct targeted test exit 0: 11 passed / 0 failed, including four competing processes after SIGKILL, exactly one successor, then recovery after successor SIGKILL, and hardlink rejection. Earlier failed test was a test synchronization bug (incorrect READY newline match), fixed and rerun. Full suite exceeded 120s during live-provider tests; fresh full-suite evidence remains outstanding.
- Continue G2 native child-agent and replay integration, then G3–G9, not more unrelated infrastructure work. A cron worker is not proof of delivery. Use a host-managed invocation independent of the connector request timeout; do not start competing writers.

## Next executable work (2026-11-29 00:58 UTC)
Inspect current production routes and source ownership; implement the native provider + role/tool workflow, durable failure/retry handling, evidence gates, single-owner service and fault tests, then advance G2–G9. Use a single implementation worker and a lock; no blind duplicate scheduling. Preserve unrelated workloads, avoid overlapping writers, do not bypass approval/safety controls. Every run records actual exit codes, commit hashes and remaining work; stop continuation only when every gate is evidenced or explicitly instructed to stop by owner.

## Owner continuation 2026-11-29 01:03 UTC
- **Scope**: G2 child-agent and replay slice.
- **Actions**:
  1. Create `conductor-v2/runtime-v2/conductor-child.mjs` defining a `conductor-child` tool that spawns a nested conversation via `api.executeTool(conductor-child, { role, prompt, obligations }, ...)` and parks on `SubmissionSettled`.
  2. Create a `conductor-child-demo` tool that uses the child to compute a task and returns `structuredOutput` (int result) and `output` (human-readable description).
  3. Add regression tests in `runtime.g2.test.mjs`:
     - Spawn child and verify `taskId` + nested `NestedCallDoc` entry created.
     - Park on child's `SubmissionSettled` and resume after settle.
     - SIGKILL during child run leaves dangling child task, then cleanup succeeds on reopen.
     - Duplicate submission via `conductor-child` (same `requestId`) is idempotent (same `SubmissionId`).
  4. Run `node --test` with a timeout cap (no live long-running runs beyond 120s).
  5. Update this ledger with G2 state snapshot (test exit codes, commits, any regressions) before stopping.

## G2 child-agent slice delivered (2026-11-29 02:00 UTC)
Implemented `conductor-v2/runtime-v2/conductor-child.mjs` (tool name `conductor_child`) — the native child-agent mechanism, using only upstream pi-durable primitives (no fork of library code):

- **Child conversation per delegation**: `tx.createConversation` with `ownership: { kind: "task", taskId }` (the tool task owns the child; abort cascades, task-graph edges and `waitForIdle` subtree coverage come free), `configure()` with the role's provider/model/maxTurns, then `handle.admit(tx, …)` of an input submission with a deterministic `requestId` = `conductor-child:<sha256(taskId|role|prompt|obligations)[:24]>`.
- **Durable park instead of a blocking wait**: the tool returns `ToolPark { kind: "sleep", signals: [SubmissionSettled.key(key)] }`; the submission's `notify: { taskId, key }` delivers `SubmissionSettled` in the settling commit, waking the parked call. The Session holds no invocation while the child runs (verified live: `pi.generation/waiting`, `pi.tool/sleeping`, child `pi.generation/running` observed concurrently).
- **Replay-safe wake path**: after the wake the tool reads the signal, reads the settled record's answer entry via `tx.entry()` inside `api.commit`, and returns a Content-array `output` plus validated `structuredOutput { role, answer, conversationId, status }`. The checkpoint journals the child conversation id; a crash rerun replays this path instead of re-asking the child. `replay: "safe"`, `callers: ["model", "tools"]`, structuredOutputSchema declared.
- Two upstream contract bugs found and fixed by direct probing: (1) `api.conversation(id)` inside the tool's own commit deadlocks on the Session line — handle resolution moved after the creation commit; (2) `ToolExecutionResult.output` must be a Content array, a bare string faults the task in `boundContent()` (`content.filter is not a function`).

New `runtime-v2/runtime.child.test.mjs` (5 tests, all passing):
1. end-to-end: parent toolCall → child conversation → park → child run → signal wake → answer replay → parent final answer; tool-result entry in the parent transcript carries the child answer; faux callCount exactly 3.
2. park semantics: tool task `sleeping` while the child conversation's generation `running` (1.5s-delayed child answer; poll via `harness.inspect()` with `t.record.kind`/`t.state.kind`).
3. **SIGKILL during the park**: child process spawns the runtime, waits for the parked state, dies by SIGKILL; the reopened runtime in this process wakes the parked call from the durable signal, replays the child answer, and the parent completes with the final answer. No duplicate child submission.
4. `childIdentity` determinism (same task+args → same key; prompt/task changes → different key; bounded hex segment).
5. Out-of-enum role rejected by upstream JSON-Schema validation before any child work starts (no child conversation, faux callCount 2).

**Direct evidence**: `node --test runtime.child.test.mjs` → 5 passed / 0 failed (exit 0). Full suite `node --test` → **43 passed / 0 failed, exit 0, 168.3s** (fresh full-suite run, closing the outstanding gap from the 00:57 entry — includes live GLMPlus provider tests). This satisfies the prior run's `replayed()`-style evidence requirement and the SIGKILL-during-child-execution obligation of G5 partially (child execution covered; tool-execution SIGKILL mid-run and provider failure during child remain in existing tests).

G2 remaining after this slice: single-owner long-running service wrapper (admission/reconciliation loop over `reconcilePendingAdmissions`), admission capacity integration with child conversations (children of active missions are not counted yet — they are subtree-bounded by the parent task, but no explicit child-level admission cap), and G3–G9 unchanged.

## Concurrent-run reconciliation (2026-11-29 02:10 UTC)
During this run a second scheduled invocation of continuation job 45f9f3180b6e (started 00:58:38, PID 3504184) wrote five commits (3d2da4634a 01:07 → 43c9d6d324 01:57) into this same worktree while my run was active, and started a live candidate daemon (delivery-daemon.mjs PID 4160246, 01:58:12, state dir /home/agent/.hermes/conductor-v2-candidate, pilot worktree /home/agent/.local/src/conductor-v2-pilot-43c9d6d324). The two workers' slices were complementary, not conflicting: theirs = G1 production snapshot + G3 contract/policy surface + G7 delivery pipeline (native-service ingress, workspace tools, delivery workflow, contract-verifier, handoff exporter, live canary with GLMPlus roles); mine = G2 child agents with durable park/crash replay + fresh full-suite evidence. My 43/43 full suite ran with their code already in the tree, so the combined branch is verified green.

Reconciliation actions taken by this run:
- `a1e7e8f220` — the G2 child-agent commit (pushed).
- `86a54c6606` — committed three modules the other run left UNTRACKED while the committed integration test imported one of them (`operator_conductor_v2_handoff.export_candidate`): handoff exporter, pilot canary driver, migration reconcile builder. Without this commit a clean checkout of 43c9d6d324 could not run its own tests.
- `74fa893d18` — committed the working-tree edit to `test_operator_conductor_v2_integration.py` (the handoff assertions, modified 02:03 after their commit) for the same reason.
- Verified their candidate independently: daemon health endpoint answers on the private socket (`ready:true, deliveryMode:true, deliveryAcceptance:false`); live pilot evidence file `conductor.candidate-evidence/v1` with all 10 checks ok, `accepted:true`, `deliveryAcceptance:false` (correctly fail-closed), 3 role conversations with distinct conversationIds; Python operator tests 13/13 with exit 0; node child tests 5/5 at current HEAD; full node suite 43/43/168s earlier.

**Concurrency defect recorded for the next run**: the "one active worker maximum; check live process/job ownership and lock before executing" directive is not enforced between two scheduled invocations of the same 20-minute continuation job — both runs probed ownership at ~00:58 and both proceeded. The runtime's storage flock correctly prevented double-ownership of any single state DB, but worktree-level git writes interleaved. Next run: take the worktree-level migration-owner lock (runtime-v2/.migration-owner.lock is flock-based but only guards one DB open) BEFORE any git write, or add a repo-level exclusive flock around the whole worker turn. (Update 02:20: the continuation job now runs under `/usr/bin/flock -n /home/agent/.local/src/conductor-v2/.git-migration-writer.lock hermes cron run 45f9f3180b6e` — observed live PID 259488 holding the writer lock; concurrent invocation is now fenced at the host level.)

Branch state at end of this run: `74fa893d18` on `feature/conductor-v2-pi-durable`, pushed to origin, clean tree. Live services: candidate daemon PID 4160246 still healthy (left running — it is the other run's deployed candidate; do not kill without evidence it should stop). Remaining obligations: G4 (integrations with GLMPlus live traffic, Autonomy, Maestro, Hermes ingress routing — candidate service exists but nothing routes production), G5 full fault battery on the candidate service, G6 migration data movement with stable IDs (snapshot/reconcile tooling built, not executed against production), G8 deployment + dispatcher retirement, G9 final verification. Also outstanding: migrate the in-flight legacy obligations (reconcile output) and the real production baseline comparison benchmark.

## G4 handoff-consumption slice delivered (2026-11-29 02:30 UTC)
Implemented `operator_conductor_v2_ship.py` — the consumption side of the authoritative handoff (the piece the 02:11 owner continuation called "authoritative Maestro handoff integration"): the existing delivery authority consumes a verified `conductor.candidate-handoff/v1` and lands it in the source repository without ever letting a model or the V2 runtime touch git publication:

- **Full revalidation before mutation**: handoff manifest identity + patch sha256 against private state; binding to the prepared contract record; source still at the exact recorded `baseSha` (a moved HEAD is refused with "re-export before shipping"); base tree verified against the live object DB; the patch is re-applied through plumbing only (isolated `GIT_INDEX_FILE`, `apply --cached`, `write-tree`) and must reproduce the recorded `candidateTree` exactly; denied/unsafe paths refused via `_tree`.
- **Deterministic, replay-safe publication**: the delivery commit is a pure function of (candidate tree, parent=base, message, fixed identity "Conductor V2 Delivery", committer/author dates pinned to the base commit's `%cI`). A crash/lost-reply retry re-derives the identical commit id and converges (`changed:false`) when the ref already matches; a genuinely divergent delivery ref is a hard refusal — never force-moved. The ref `refs/heads/conductor-v2/<mission_id>` is created with a single atomic `update-ref <ref> <commit> 0{40}` (expected-old-value zero), so no window exists where the ref is half-updated. Working tree, HEAD and real index of the checkout are never touched; no push, no PR, no delivery-acceptance claim (receipt carries `deliveryAcceptance:false`).
- **Tests** (`test_operator_conductor_v2_ship.py`, 14 tests): full prepare → native candidate service (fixture provider) → verified export → ship pipeline; dry-run + confirm gate; deterministic commit (identity/date/parent/tree/content assertions); idempotent re-ship convergence + exactly-one-ref; ambiguous-window convergence + divergent-ref refusal; tampered patch refusal; moved-HEAD refusal. Direct evidence: `python -m pytest` → **39/39 passed exit 0** (ship+integration+prepare+client+migration modules). Node suite re-run at this tree: **43/43 passed exit 0** (25+5+13 across the three batches, live GLMPlus provider tests included).

One defect found and fixed mid-slice: initially `_deterministic_commit` ran before the isolated-index patch revalidation that materializes the candidate tree objects, so `commit-tree` failed (tree existed only in the exporter's deleted temp repo). Order corrected: revalidate/materialize → derive → converge-or-refuse → atomic ref update.

G4 remaining after this slice: wire `ship_candidate` into the actual legacy delivery authority path (a `pi_durable`-backend work contract in the legacy Conductor plane should drive prepare → admit → export → ship as one authorized flow with exact receipts at each hop), and end-to-end against the real GLMPlus provider rather than the fixture proxy. G3 policy parity beyond reversible-write single-workspace contracts (multi-workspace, forbidden-actions, skills capability) remains fail-closed. G5–G9 unchanged.

## G4 orchestration slice delivered (2026-11-29 02:40 UTC)
Implemented `operator_conductor_v2_deliver.py` — `deliver_contract()`: one authorized call drives the entire chain for a `pi_durable` work contract:

1. `prepare_contract` — immutable candidate + manifest (fail-closed; dry-run stops here with a preview receipt and a completely untouched state dir);
2. `NativeRuntimeClient.admit_delivery` — native task-owned roles (health gate first; any transport error is an explicit `NATIVE_ADMISSION_FAILED:<code>` non-success);
3. poll `observe_delivery` to terminal — absence (`NATIVE_DELIVERY_UNKNOWN`), timeout (`NATIVE_DELIVERY_TIMEOUT:<state>`) and unverified (`NATIVE_VERIFICATION_NOT_VERIFIED:<reason>`) are all explicit non-success outcomes; never success by omission;
4. `export_candidate` — verified, content-addressed patch handoff;
5. `ship_candidate` — deterministic delivery ref; receipt threads taskId, conversationId, evidence refs, handoff digests and commit id, and always carries `deliveryAcceptance:false`.

One bug found and fixed: the validated admission receipt carries `taskId` (the `admitted` flag is stripped by `_delivery_receipt`), so the acceptance check keyed on the wrong field and failed the happy path.

Tests (`test_operator_conductor_v2_deliver.py`, 11 tests incl. the inherited fixtures): full end-to-end with the fixture native service (planner/developer/reviewer, dev role writes `math.mjs` via the sandboxed workspace tool, contract verification passes, handoff exports, deterministic ref lands, source HEAD/tree unchanged, evidence refs threaded), **idempotent full-chain replay converges on the identical commit with no second ref**, dry-run stops at prepare with empty state, and fail-closed orchestration without a live service. Direct evidence: combined pytest run → **50/50 passed, exit 0, 20.4s** (deliver+ship+integration+prepare+client+migration modules).

G4 frontier after this slice: connect `deliver_contract` to the live legacy Conductor plane dispatch path (the `pi_durable` backend selection in the legacy contract executor, with receipts recorded into the legacy execution DB), then a live canary against the real GLMPlus proxy. The shipped branch then feeds the existing GitHub PR lifecycle unchanged.

## Live GLMPlus ship canary PASSED (2026-11-29 02:50 UTC)
`live_ship_canary.py` (new, committed) drives a disposable Git fixture through the **deployed candidate service** (private socket, PID 4160246) with **real GLMPlus provider traffic** and the full chain including ship:

- Direct execution: `python -B live_ship_canary.py --state /home/agent/.hermes/conductor-v2-candidate --fixture-parent .../scratch` → **exit 0**, `ok:true`.
- Receipt: mission `cv2-d4ce61cf5e677c87deef441228b77dfa1ab7a6720148c1e828c513fd3512`, contract sha256 `509cd709...71381ea05`, base `0521547d45d4`, native taskId 80 (conversation 74), terminal `completed`, `verification:verified`, evidence `sha256:8318d758...7c5c0cd75`.
- Handoff: baseTree `3fe95ba3...`, candidateTree `36d447dd...`, patchSha256 `10f03a5b...`, patchReplayVerified true. Ship: deterministic commit **`0a09e2c57e2dd062ec796e1b1c0c4d945b137e08`** on `refs/heads/conductor-v2/cv2-d4ce61cf...` created with atomic update-ref.
- Independent disk verification: git for-each-ref → ref resolves to exactly the shipped commit; `git show 0a09e2c5:math.mjs` = exact expected content; fixture HEAD unchanged (`0521547d45d4`), worktree clean; evidence file sha256 matches its name; 9/9 checks ok (run_state, authorization, forbidden, artifact:0-2, test:0, candidate_unchanged, review); 3 distinct role conversations (planner 81, developer 100, reviewer 133) — real generations through the live proxy, not fixtures.
- `deliveryAcceptance:false` throughout; no production route touched; source checkout of the conductor-v2 repo itself untouched by the canary.

This is the first live end-to-end evidence of the complete G4 handoff chain (native candidate → verified export → deterministic ship) against the real provider. Remaining for G4 closure: legacy-plane dispatch wiring (separate worktree in hermes-conductor), then G5 fault battery on this chain.

## G4 legacy-plane bridge delivered (2026-11-29 03:00 UTC)
Two repos, two commits:

1. **conductor-v2** `0616838a39` — `operator_conductor_v2_cli.py`: stage-wise CLI (prepare/admit/observe/export/ship) over the delivery chain. Fixed argv, JSON receipts on stdout, typed JSON+exit-2 on stderr (including FileNotFoundError-class failures, fixed after a live probe leaked a traceback). Verified live: observe on the shipped canary mission → terminal/verified receipt exit 0; re-ship through the CLI → idempotent `changed:false` with the identical commit `0a09e2c57e2dd062ec796e1b1c0c4d945b137e08`; unknown mission → typed error, exit 2.
2. **hermes-conductor** `d27e1d0b` on new branch `feat/conductor-v2-bridge` (worktree `/home/agent/.local/src/hermes-conductor-v2bridge`, pushed to origin): `src/hermes_conductor/v2_bridge.py` — `ConductorV2Bridge`, a thin fixed-argv subprocess transport (the repo's documented do-not-rebuild boundary: no conductor-v2 imports, `shell=False`, sanitized env, 120s stage timeout). Stages: prepare (temp contract file, cleaned up), admit, observe, export, ship + `terminal_receipt` read-only oracle. Typed `V2BridgeError` with parsed receipt payload; UNKNOWN_DELIVERY maps to None (absence ≠ failure), everything else re-raises — never success by omission.

- Bridge tests: 8/8 passed, exit 0 (`tests/test_v2_bridge.py`: fixed-argv transport, receipt parsing, rc≠0 typed failure, invalid-JSON typed failure, timeout typed failure, prepare pi_durable contract + temp-file cleanup, terminal-only oracle, ship confirm/commit/dry-run).
- Bridge live smoke against the deployed candidate: `terminal_receipt` → terminal/verified/taskId 80 for the canary mission; nonexistent id → None (clean UNKNOWN_DELIVERY mapping). Direct error-receipt fix found by these tests: the UNKNOWN_DELIVERY detection originally keyed on an unpopulated receipt field and would have re-raised instead of returning None.
- Live ship through the bridge was correctly REFUSED with typed `PermissionError` when the calling process lacks operator-mode authority (fail-closed operator policy working as designed — the legacy plane must hold that authority).

G4 next: wire `ConductorV2Bridge` into `NativeDelegationAdapter`'s backend selection (a `pi_durable` backend contract routes prepare→admit→observe and reconcile uses `terminal_receipt` as oracle), plus the receipt recording into the legacy dispatch store. Then G5 fault battery.

## G4 durable ship-receipt slice delivered (2026-11-29 03:10 UTC)
Commit `7aecfa8c83` (pushed). Closes the native acceptance dead-end: previously pi_durable contracts could NEVER validate SATISFIED — `_check_run_state` hard-fenced on "authoritative native shipment receipt required" and `_validate_impl` hard-coded UNVERIFIED for artifacts/tests/review/forbidden with no supplier of that evidence.

1. **Durable receipts** — `ship_candidate` persists `ship/<mission_id>.json` (atomic create-only, 0600, fsync'd dir) at all three convergence points (first update-ref, lost-reply converge, lost-race converge). A divergent pre-existing receipt is a hard refusal, never a rewrite. `_load_ship_receipt` validates schema/identity/binding on read.
2. **Publication fence in observation** — `PiDurableBackend._surface` now surfaces legacy `succeeded` (and `ended_at`) only when `_shipped()` proves: durable receipt exists AND the live delivery ref `refs/heads/conductor-v2/<mission>` resolves to the receipt's exact commit. A verified-but-unshipped candidate stays `running` — candidate verification is never legacy success.
3. **Validator consumption** — `_check_run_state`'s pi_durable branch PASSes only on a shipped+verified native observation; new `_native_evidence_checks` maps the native candidate-evidence documents (`verification_evidence()`: re-digested, identity-bound to task+contract, cited by the authoritative delivery receipt) onto artifacts/tests/review/forbidden checks. Missing/unverified evidence stays fail-closed UNVERIFIED.

Direct evidence: `test_operator_conductor_v2_shipment_acceptance.py` (new) drives a real fixture native service end-to-end: pre-ship verdict NOT SATISFIED → export → ship → receipt binds exact commit → idempotent re-ship converges → observation `succeeded`+`shipped` → verdict SATISFIED with PASS checks → deleting the delivery ref re-closes the fence (status `running`, verdict no longer SATISFIED). **16/16 exit 0**; combined V2 Python suite (acceptance+runner+ship+deliver+cli+integration+prepare+client+read_only+delegations) **168/168 exit 0**; Node delivery tests **11/11 exit 0**. Note: `test_operator_contract.py::test_server_registers_contract_tools` fails identically on parent commit 8de3c98403 (ModuleNotFoundError: mcp in /usr/bin/python3 — environment, pre-existing).

G4 remaining: conductor-side `pi_durable` lane (`build_contract` pins `execution.backend="hermes_agent"` unconditionally at hermes-conductor `native_delegation.py:790`; `_RUNNER_BACKENDS`/`_BACKEND_HINT_ALIASES` lack `pi_durable`), then G5 fault battery, G6 migration data, G8 deployment (sidecar 4750 runs installed hermes-gpt without pi_durable backend — deployment gap), G9 verification.

## G4 conductor-side lane + LIVE-PLANE end-to-end canary PASSED (2026-11-29 03:35 UTC)

1. **Conductor-side lane** — hermes-conductor `feat/conductor-v2-bridge` commit `49fdccf1` (pushed): `build_contract` honors a `pi_durable` backend hint by selecting `execution.backend="pi_durable"` (+ `options.delegate` riding the same value) on the shaped Work Contract; every other hint keeps `hermes_agent`. Direct evidence: `test_pi_durable_hint_routes_native_durable_lane`, `test_pi_durable_lane_dispatches_through_the_plane`; adapter suite 46/46 exit 0, native-rail surface 124 passed / 2 skipped exit 0 (worktree /home/agent/.local/src/hermes-conductor-v2bridge).

2. **LIVE-PLANE canary (real operator server + live candidate daemon + GLMPlus roles)** — spun up the migration worktree's operator server (127.0.0.1:4795, owner policy, editable-venv311 interpreter, state pinned to the deployed candidate `/home/agent/.hermes/conductor-v2-candidate`) and drove the FULL chain with real traffic, not fixtures:
   - `hermes_delegation_dispatch` contract `v2-plane-canary-001`, delegation `dlg-v2planecanary01`, backend `pi_durable` → success, changed:true, native task **158**, mission `cv2-2d0231766d9f781f63bfc50812393b1baaeb0f54ef628d1b0e82db083f0d`, contract sha256 `64029167911a17f495f08dae4e2149ff8f4d7d5318d6acec29f28ad9ebfbf885`, delegation state running.
   - Reconcile mid-flight: native `sleeping`/`running`, candidate unverified → verdict NOT_SATISFIED → INCONCLUSIVE; **fence held** (never succeeded pre-ship; `shipped:false`).
   - Native execution reached terminal/verified (real planner/developer/reviewer generations through GLMPlus proxy; developer wrote `math.mjs` via the sandboxed workspace tool; contract verifier ran sandboxed `npm test` → exit 0).
   - `export` CLI: handoff manifest `patchReplayVerified:true`, base `fc7964b2…`, candidate tree `58a23e04…`, patch sha256 `10f03a5b…`, evidence `sha256:ee4dd2bb…`.
   - `ship` CLI: deterministic commit **`ef035d09589461a191fa37502dfac57505e69711`** on `refs/heads/conductor-v2/cv2-2d023176…`; source HEAD unmoved (`fc7964b2…`), worktree clean; `git show <commit>:math.mjs` = exactly `export const add=(a,b)=>a+b;`; durable receipt written to `<state>/ship/<mission>.json`.
   - Final reconcile (apply): delegation folded **succeeded / SATISFIED / terminal**, observed `succeeded, shipped:true, candidate_verified:true`, evidence ref `contract:64029167…`.
   - Idempotency: re-dispatch of the identical contract+delegation id → `idempotent, changed:false` — no second native task.
   - Fail-closed negatives proven live: pre-ship reconcile stays running/INCONCLUSIVE even with a verified candidate; verdict only folds after the receipt-backed ship.

3. **Deployment facts recorded**: the production sidecar (127.0.0.1:4750, systemd `hermes-gpt-sidecar.service`, owner-level operator policy) runs the editable install mapped to `/home/agent/.local/src/hermes-gpt` @ master `3dd97b6ed1` — it does NOT have the pi_durable backend (runner_list confirms; a pi_durable dispatch there refuses `RUNNER_BACKEND_UNKNOWN`, fail-closed). The authorized deployment path is: merge to master → `deploy-checkout-sync.sh` (currently PAUSED by the owner's exclusive directive, last run ok 01:11 UTC) ff-only sync → sidecar restart. G8 executes exactly that after G5–G7 gates.

Remaining: G5 fault battery (mid-tool SIGKILL on the plane chain, provider outage, duplicate dispatch, resource starvation, false-success rejection vs legacy), G6 migration data movement + writer fence + rollback rehearsal against current backups, G7 authorized publish/deploy canary with PR/CI evidence, G8 deployment + legacy dispatcher retirement, G9 final verification.

## G5 plane fault battery delivered (2026-11-29 03:45 UTC)
Commit `2d7f338ba9` (pushed) — `test_operator_conductor_v2_g5_fault.py`, 10/10 exit 0 (47s), covering the plane layer (delegation oracle over the real runner backend + fixture native service):

1. **SIGKILL mid-delivery**: native daemon hard-killed after reporting running/sleeping → plane reconcile stays fail-closed (never succeeds from absence). Service restart on the SAME durable state replays the pending admission with exactly ONE native task (distinct native_task_id count == 1 after duplicate re-dispatch — no duplicate execution). Verified-but-unshipped candidate never folds success under recovery (publication fence).
2. **Provider outage mid-delivery** (503 from the proxy after 2 calls): mission fails → plane folds `failed` (terminal, visible) → source repo untouched, no ship state.

Combined with the existing G5 coverage (runtime-level: SIGKILL during model/tool/child execution and restart replay in runtime.test.mjs/runtime.g2.test.mjs/runtime.child.test.mjs; duplicate submission at 8-way concurrency; capacity backpressure; cancellation + restart in delivery-cancel.test.mjs; ambiguous-window convergence and divergent-ref refusal in ship tests; false-success rejection via the publication-fence tests), the fault matrix is now covered at BOTH layers.

G5 remaining sub-items: bounded child-level admission caps (children are subtree-bounded by the parent task, no explicit child-level cap), resource-starvation test under cgroup limits, and a legacy-vs-native resource comparison benchmark. G6–G9 unchanged.

## G6 migration data slice (2026-11-29 03:40 UTC)
Fresh, verified state movement rehearsal against the LIVE system (writers active — the maestro fastlane still drives 6 in-flight runs; snapshot is independently consistent per source, cross_database_consistent:false as expected pre-cutover):

- **Fresh gateway backup**: `/home/agent/conductor-v2-g6-backup-20261129T0340Z/conductor.db` via SQLite backup API (read-only source, no writer disturbance), sha256 `efe7b691e2ae1b4e165b11b95dd8008e750d72c9fb20e1fc68e2290109150906` (SHA256SUMS pinned). Runs: 7 complete / 19 failed / 4 superseded / 0 non-terminal; attempts 151 succeeded / 57 failed; 0 active leases; `run_delegations` empty.
- **Live obligation inventory (maestro-engineering)**: 6 running runs (Maestro A4 structural remediation: `cf888bcaf0…` brainstorm, `e291374f8c…`/`8f8bc90148…`/`7fdf27add…` implement, `6787107fcb…`/`263ed5df80…` full_tests), 6 open attempts all backend `hermes-agent`, updated 03:28 UTC — PRESERVED, not interrupted (exclusive directive: keep essential control plane alive).
- **Fresh snapshot + reconciliation**: `/home/agent/conductor-v2-g6-snapshot-20261129T0345Z/` (migration_snapshot.py, exit 0): missions 2062 / plan_nodes 11240 / attachments 4119 / delegations 3408 / maestro runs 1631 / attempts 12131 / work_units 18903 / work_receipts 5204 / run_leases 1353, all quick_check ok with pinned sha256s. `migration_reconcile.py` (exit 0): **2723 quarantined obligations** — 1843 plan_nodes (unapproved/draft parent), 779 attachments (terminal_parent_with_nonterminal_attachment 719, unresolved 60), 60 delegations (44 unresolved dispatch intent, 16 ambiguous external execution), 19 active maestro leases (require fencing), 6 governance maestro runs (the live six). `activation_authorized:false` — no replay; every nonterminal record is quarantined with reason taxonomy; terminal history preserved in the verified snapshots.

**Adjudication plan for cutover (G8 pre-step)**: (a) the 6 governance runs complete or are explicitly stopped by owner decision before dispatcher retirement; (b) the 19 active leases are fenced by pausing their supervisor units (already paused per exclusive directive — verify at cutover); (c) the 1843 draft-parent plan nodes are dormant drafts (never approved — disposition: remain quarantined, no migration loss, rest on the legacy DBs which are preserved read-only); (d) terminal history stays queryable in the verified snapshots. Rollback: the cutover flips dispatch routing only (conductor config + sidecar deployment); legacy DBs are never mutated by V2, so rollback = revert routing config + redeploy previous sidecar SHA, with the 03:40 backup as belt-and-braces for the gateway DB.

G6 remaining: execute the writer fence at cutover time (quiesce the 6 governance runs' supervisor + verify zero active leases in a fresh snapshot), then re-run this reconciliation as the cutover manifest.




