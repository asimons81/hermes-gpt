# Native runtime release candidate — 2026-11-29 UTC

## Verified evidence
- Hermes-GPT integration release: ad11ae2616, branch feature/conductor-v2-cancellation, pushed.
- Conductor routing: 7d0b68c5, branch feat/conductor-v2-native-route, pushed; 176 targeted tests passed.
- Integrated native read-only, shipment acceptance, runner, CLI tests: 46 passed.
- Pinned detached release: /home/agent/.local/src/conductor-v2-release-ad11ae2616. npm ci --ignore-scripts --no-audit --no-fund succeeded.
- Transient canary service conductor-v2-release-canary.service, PID 1363572, isolated fresh state /home/agent/.hermes/conductor-v2-production, Unix health ready=true, deliveryMode=true, deliveryAcceptance=false.
- Live GLMPlus write fixture: exit 0, ok=true. Task 14, conversation 8, native mission cv2-f173b0ed6f3c98c77549be77861a0ebbd3ea3f329338b9eaaf68f139c6d8. Contract 98810fff6113bcbbc48eafd9fb275ad0a5a09c01052e970c0e631518e74d9398. Evidence sha256:4f5aa73c9dfe16c275ac42ff901f2fdb12961e1ecb8b14cf635348ec229490a8. Verified Git commit a4007f87fb1449be22330c5f7cc8fb3e5113ba0a. Exact content verified; original checkout HEAD unchanged and clean.
- Receipt: /home/agent/.hermes/conductor-v2-production/cv2-live-ship-f7xeb7ut/receipt.json.

## Release blockers and handoff
Persistent user systemd unit write denied by host protected-path policy. Enable failed because unit does not exist. Do not circumvent this policy. The transient canary is not persistent production deployment. Review and use the authorized infra release process to install the versioned service definition after route/authority parity, replacing the transient owner only after quiescence and state reconciliation.
The Conductor promotion script governs existing Conductor releases and is not a substitute for authorized deployment of a new systemd unit.

Remaining mandatory gates: merge the integration and routing branches, implement managed-worktree adoption/verified write phase result transport and correct effect-scope policy without widening authority, reconcile active obligations under an admission fence, validate actual production routing, verify complete real PR/CI/deployment lifecycle, deploy persistent release, retire legacy execution only after verified switchover, and demonstrate rollback/reliability. Local candidate delivery does not constitute mission or production acceptance.

Completion lock remains open. Migration worker and continuation supervisor were active at the verification time; avoid competing writers.
