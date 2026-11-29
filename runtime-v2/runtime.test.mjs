import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { createModels } from "@earendil-works/pi-ai/models";
import { openRuntime } from "./runtime.mjs";

test("native admission and mission obligations survive SQLite reopen without duplicate submission", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-"));
  const path = join(dir, "state.sqlite");
  const input = { id: "mission-1", prompt: "Test durable admission", obligations: ["test exit 0", "review receipt"] };
  let runtime;
  try {
    runtime = await openRuntime({ path, models: createModels() });
    const rootId = runtime.root.id;
    const submissionId = await runtime.admitMission(input);
    assert.ok(submissionId);
    assert.equal(await runtime.admitMission(input), submissionId);
    await assert.rejects(runtime.admitMission({ ...input, prompt: "different" }), /already bound/);
    assert.equal((await runtime.mission(input.id)).acceptance, "unverified");
    await runtime.close();
    runtime = await openRuntime({ path, models: createModels() });
    assert.equal(runtime.root.id, rootId);
    assert.equal(await runtime.admitMission(input), submissionId);
    assert.deepEqual((await runtime.mission(input.id)).obligations, input.obligations);
    assert.ok(await runtime.harness.submission(submissionId));
    assert.equal((await runtime.mission(input.id)).acceptance, "unverified");
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("committed native admission survives abrupt SIGKILL and repeated submission", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-crash-"));
  const path = join(dir, "state.sqlite");
  const input = { id: "crash-mission", prompt: "Test crash recovery", obligations: ["test receipt"] };
  let runtime;
  try {
    const source = `
      import { createModels } from ${JSON.stringify(new URL("./node_modules/@earendil-works/pi-ai/dist/models.js", import.meta.url).href)};
      import { openRuntime } from ${JSON.stringify(new URL("./runtime.mjs", import.meta.url).href)};
      import { writeSync } from "node:fs";
      const models = createModels();
      const runtime = await openRuntime({ path: ${JSON.stringify(path)}, models });
      const id = await runtime.admitMission(${JSON.stringify(input)});
      writeSync(1, JSON.stringify(id));
      process.kill(process.pid, "SIGKILL");
    `;
    const killed = spawnSync(process.execPath, ["--input-type=module", "-e", source], { encoding: "utf8", timeout: 15000 });
    assert.equal(killed.signal, "SIGKILL", killed.stderr);
    const prior = JSON.parse(killed.stdout);
    runtime = await openRuntime({ path, models: createModels() });
    assert.equal(await runtime.admitMission(input), prior);
    assert.deepEqual((await runtime.mission(input.id)).obligations, input.obligations);
    assert.equal((await runtime.mission(input.id)).acceptance, "unverified");
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("crash between conversation reservation and admission recovers without cross-mission context", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reserve-"));
  const path = join(dir, "state.sqlite");
  const input = { id: "reserved", prompt: "Test admission recovery", obligations: ["receipt"] };
  let runtime;
  try {
    const source = `
      import { createModels } from ${JSON.stringify(new URL("./node_modules/@earendil-works/pi-ai/dist/models.js", import.meta.url).href)};
      import { openRuntime } from ${JSON.stringify(new URL("./runtime.mjs", import.meta.url).href)};
      import { writeSync } from "node:fs";
      const models = createModels();
      const runtime = await openRuntime({ path: ${JSON.stringify(path)}, models });
      const id = await runtime.reserveMission(${JSON.stringify(input)});
      writeSync(1, JSON.stringify(id));
      process.kill(process.pid, "SIGKILL");
    `;
    const killed = spawnSync(process.execPath, ["--input-type=module", "-e", source], { encoding: "utf8", timeout: 15000 });
    assert.equal(killed.signal, "SIGKILL", killed.stderr);
    const conversationId = JSON.parse(killed.stdout);
    runtime = await openRuntime({ path, models: createModels() });
    const restored = await runtime.mission(input.id);
    assert.equal(restored.conversationId, conversationId);
    assert.ok(restored.submissionId);
    assert.equal(await runtime.admitMission(input), restored.submissionId);
    const second = { ...input, id: "other" };
    const ids = await Promise.all(Array.from({ length: 8 }, () => runtime.admitMission(second)));
    assert.equal(new Set(ids).size, 1);
    const other = await runtime.mission(second.id);
    assert.notEqual(other.conversationId, conversationId);
    assert.notEqual(other.submissionId, restored.submissionId);
    assert.equal(other.acceptance, "unverified");
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("reject malformed mission and volatile storage", async () => {
  await assert.rejects(openRuntime({ path: ":memory:" }), /Persistent/);
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-"));
  const runtime = await openRuntime({ path: join(dir, "state.sqlite"), models: createModels() });
  try {
    await assert.rejects(runtime.admitMission({ id: "", prompt: "", obligations: [] }), /Stable mission ID/);
  } finally {
    await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});
