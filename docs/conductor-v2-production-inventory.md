# Conductor V2 production inventory and rehearsal — 2026-11-29 01:06 UTC

Status: G1 and G6 advanced, not complete. Production services remain unchanged. This is evidence of the running legacy topology and a rehearsal backup, not permission to cut over.

## Live dispatch boundaries
Observed with systemctl --user show:
- hermes-gpt-server.service PID 302565 and hermes-gpt-sidecar.service PID 302620 active. Source checkout /home/agent/.local/src/hermes-gpt HEAD 3dd97b6ed157aa7bc75683d6c693a75c936db8d7 (checkout SHA, not proof of deployed binary identity).
- conductor-delegate-spool.service PID 2308812, conductor-delegate-spool-maestro.service PID 2463043, conductor-delegate-spool-infra-deploy.service PID 3936331, all active.
- conductor-maestro-fastlane.service PID 3355569 active; open SQLite descriptors show conductor-gateway/maestro-engineering.db and conductor/events.state.sqlite.
- maestro.service PID 2163874 and maestro-supervisor.service PID 3542804 active. maestro.service also holds maestro-engineering.db open. Maestro governance must remain independent; coordinate quiescence with its execution dispatch, not blindly stop all governance.
- Legacy hermes-conductor-dev checkout HEAD 2647b5de3280f7ef63d6fc0627e5cf1425e5af17; preserve existing changes.
- No V2 production service is deployed. Migration kick service is only a development job, PID 3504184 at inspection; latest durable heartbeat 01:05:53 UTC. Do not treat this as a deployed runtime.

## Code boundary
- MCP server.py:2885 -> operator_mission_launch.hermes_mission_launch; existing request_id deduplication and dry_run/confirm policy must remain compatible.
- operator_mission_runtime._db_path and operator_mission_plan._db_path share missions/missions.db. Mission plans, nodes, attachments, events, controller plan/lease/trigger records are distinct from agent transcripts.
- operator_autopilot._dispatch_one (1262): existing placement and owner gates, deterministic dispatch key, contract definition, plan CAS, controller._l2_dispatch, adoption of earlier side effects. Native replacement must preserve policy and stable dispatch/obligation identity, not replay ambiguously executed tasks. operator_autopilot stores run and lock JSON under autopilot/.
- operator_delegations._db_path: delegations/delegations.db; delegation identity, task identity, contract digest, backend state, validation verdict, dispatch phase, cancellation authority/version are distinct.
- operator_contract._validate_impl and _check_authorization/_check_review/_check_tests/_admitted_artifact_evidence are existing deterministic validation surfaces. Reuse or explicitly prove equivalent behavior; a successful model reply cannot discharge a contract.
- Maestro DB holds mission_plan_bindings, work_units, run_leases, completion_delivery_ledger, work_receipts, evidence, approval_requirements and review records. Preserve these as governance/receipt data unless a migration explicitly proves a replacement.

## Rehearsal evidence (not quiesced)
Implemented runtime-v2/migration_snapshot.py, read-only SQLite backup API, exclusive destination creation, private permissions, per-copy SHA-256 and quick_check, explicit non-cutover manifest. Ran against actual production sources at 01:05:38–01:05:44 UTC, exit 0. Private directory /home/agent/conductor-v2-rehearsal-20261129T0106Z, mode 0700; each database 0600. Verified all four hashes independently against manifest after reopen. Four fixture unit tests exit 0: copy/hash/count, refusal to overwrite, missing source fail-before-write, refusal to write within production root. Backups are on-host only and not an off-host disaster-recovery copy.

| Store | Rehearsal rows | Integrity |
|---|---|---|
| missions.sqlite | 2058 missions; 960 plans; 11182 nodes; 4064 attachments; 405671 events | quick_check ok; SHA matches |
| delegations.sqlite | 3352 delegations | quick_check ok; SHA matches |
| maestro.sqlite | 1628 runs; 12087 attempts; 18859 work units; 5174 receipts; 1350 leases; 3971 completion-ledger rows; 3069 delegation sessions; 9909 evidence records | quick_check ok; SHA matches |
| events.sqlite | 1000 processed IDs; 1 source cursor | quick_check ok; SHA matches |

The pre-rehearsal live reads saw 592 dispatched and 5 running plan nodes, 19 running and 43 reserved delegations, 5 running and 2 recoverable Maestro runs, 19 active lease records. These are recorded states, not proof that all are currently executing. Counts changed while copying, demonstrating why final quiescence and reconciliation are mandatory.

## Remaining G1/G6
- Identify all profiles, Autonomy schedules, additional gateway DBs, mission-contract/receipt files and live worker ownership; inventory exact live deployed SHAs and runtime routing; capture comparative baseline.
- Define immutable identity map across mission_id, plan version, node_id, contract_sha256, delegation_id/task_id, Maestro run/work-unit/receipt IDs. Keep terminal history; reconcile nonterminal records with authoritative owners. Do not import drafts as executing work or treat unverified completed records as accepted.
- Establish a fence on all legacy dispatchers; capture consistent cutover snapshots including non-SQLite state, drain/reconcile ambiguous side effects, preserve in-flight obligations and exact evidence links, dry-run importer and count/digest reconciliation. Only then authorize new dispatcher and test rollback.
- No production mutation, quiescence, state import, actual rollback exercise or cutover performed. Do not close G1/G6 on this partial evidence.
