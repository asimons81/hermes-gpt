# Magic Context headless project-memory dependency

This local npm distribution is built from the upstream MIT-licensed Magic Context
v0.46.0 source at commit `651c105a90934850bab21e8585e315e90aca7434`, with the
changes in `magic-context-headless.patch.gz` (decompressed patch) (resulting source commit
`80e8adbe2edc132c27b480cd5da8841275c2cf36`). The archive includes the upstream
license. It is deliberately versioned `0.46.0-conductor.1` and pinned by
package-lock.json integrity. Only the public
`@cortexkit/pi-magic-context/headless-project-memory` export is imported;
neither the legacy Pi extension nor its coding-agent or TUI peers are loaded.
The adapter uses the existing upstream primary-memory tool and database;
it does not create an alternate production memory store.

| File | SHA256 |
| --- | --- |
| cortexkit-pi-magic-context-0.46.0-conductor.1.tgz | 3313c80a3e5a130b73992cd99faea1cc8623de22bf6372e63cbd3c1bc26be8cc |
| magic-context-headless.patch.gz | 026491367f027e1058199537a41f6a61b49dbb3d1cd563187c51e81772e97084 |
| magic-context-schema95-empty.sqlite.gz | 86215ba68e8e6d37f5a0e71d5218e4a9f404e0861e8368b1356dc0092de6e43e |

Rebuild in an isolated upstream checkout: decompress and apply the source patch; install the
upstream locked workspace dependencies; run the standard `bun run build` from
`packages/pi-plugin`; run `npm pack --ignore-scripts` in that package. Re-pin
artifact hashes and the npm lock on any change. The generated fixture is an
empty schema-95 database created with upstream `createTestDb` from
`packages/pi-plugin/src/test-utils.test.ts`; it contains no production memory
rows. A fixture regeneration script is included below as a separate source file
to copy beside the upstream test helper. Compress with `gzip -n -c`.

The local package artifact is retained to make registered release installation
independent of a stalled fork publication. The source patch and tests are
retained for review and future upstream rebasing.
