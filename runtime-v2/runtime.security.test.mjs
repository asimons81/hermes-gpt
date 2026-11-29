// Regression tests for the independent-review defects of 2026-11-28:
// 1. atomic single-owner guard (same-process double-open, aliases, races),
// 2. mission workspace traversal and confinement.
// Each test reproduces a probe the review performed directly against the
// pre-fix runtime and pins the fixed behavior.

import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, mkdir, rm, symlink, link, writeFile, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { once } from "node:events";
import { createModels } from "@earendil-works/pi-ai/models";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { canonicalizeStoragePath, openRuntime } from "./runtime.mjs";

const RUNTIME_URL = JSON.stringify(new URL("./runtime.mjs", import.meta.url).href);

test("same-process double-open of one storage path is refused", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reg-double-"));
  const path = join(dir, "state.sqlite");
  let runtime;
  try {
    runtime = await openRuntime({ path, models: createModels() });
    await assert.rejects(
      openRuntime({ path, models: createModels() }),
      /owned by live pid .* \(this process already opened it once\)|owned by live pid/,
    );
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("storage aliases (symlink, dot segments) do not bypass the single-owner guard", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reg-alias-"));
  const path = join(dir, "state.sqlite");
  const alias = join(dir, "alias.sqlite");
  const dotted = join(dir, "sub", "..", "state.sqlite");
  let runtime;
  try {
    await mkdir(join(dir, "sub"));
    runtime = await openRuntime({ path, models: createModels() });
    await symlink(path, alias);
    await assert.rejects(openRuntime({ path: alias, models: createModels() }), /owned by live pid/);
    await assert.rejects(openRuntime({ path: dotted, models: createModels() }), /owned by live pid/);
    assert.equal(canonicalizeStoragePath(alias), canonicalizeStoragePath(path));
    assert.equal(canonicalizeStoragePath(dotted), canonicalizeStoragePath(path));
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("forged owner record with reused pid but wrong start-ticks is taken over", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reg-ticks-"));
  const path = join(dir, "state.sqlite");
  let runtime;
  try {
    // Seed a storage file so canonicalization works, then forge a stale record.
    const first = await openRuntime({ path, models: createModels() });
    await first.close();
    const stat = await readFile("/proc/self/stat", "utf8");
    const ticks = Number(stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19]);
    await writeFile(
      `${path}.owner`,
      JSON.stringify({ pid: process.pid, startTicks: ticks + 100_000, since: "forged" }) + "\n",
    );
    runtime = await openRuntime({ path, models: createModels() });
    assert.equal(runtime.owner().pid, process.pid);
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("concurrent first-opens of one storage: exactly one wins", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reg-race-"));
  const path = join(dir, "state.sqlite");
  try {
    const results = await Promise.allSettled(
      Array.from({ length: 8 }, () => openRuntime({ path, models: createModels() })),
    );
    const winners = results.filter(r => r.status === "fulfilled");
    const losers = results.filter(r => r.status === "rejected");
    assert.equal(winners.length, 1, `exactly one winner, got ${winners.length}`);
    assert.equal(losers.length, 7);
    for (const loser of losers) assert.match(loser.reason.message, /owned by live pid/);
    await winners[0].value.close();
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("owner crash leaves a dead-pid record the next open takes over", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reg-crash-"));
  const path = join(dir, "state.sqlite");
  const source = `
    import { createModels } from ${JSON.stringify(new URL("./node_modules/@earendil-works/pi-ai/dist/models.js", import.meta.url).href)};
    import { openRuntime } from ${RUNTIME_URL};
    import { writeSync } from "node:fs";
    const runtime = await openRuntime({ path: ${JSON.stringify(path)}, models: createModels() });
    writeSync(1, "READY");
    setInterval(() => {}, 60_000);
  `;
  const child = spawn(process.execPath, ["--input-type=module", "-e", source], { stdio: ["ignore", "pipe", "inherit"] });
  try {
    child.stdout.setEncoding("utf8");
    await new Promise(resolve => child.stdout.on("data", chunk => { if (chunk.includes("READY")) resolve(); }));
    child.kill("SIGKILL");
    await once(child, "exit");
    const runtime = await openRuntime({ path, models: createModels() });
    assert.equal(runtime.owner().pid, process.pid);
    await runtime.close();
  } finally {
    if (child.exitCode === null && !child.killed) child.kill("SIGKILL");
    await rm(dir, { recursive: true, force: true }).catch(() => {});
  }
});

test("kernel ownership permits exactly one cross-process successor after SIGKILL", { timeout: 90_000 }, async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-kernel-race-"));
  const path = join(dir, "state.sqlite");
  const source = `
    import { openRuntime } from ${RUNTIME_URL};
    import { writeSync } from "node:fs";
    try {
      const runtime = await openRuntime({ path: ${JSON.stringify(path)} });
      writeSync(1, "READY\\n");
      setInterval(() => {}, 60000);
    } catch (error) {
      if (!/owned by live pid/.test(error.message)) throw error;
      writeSync(1, "DENIED\\n");
    }
  `;
  const children = [];
  const start = () => {
    const child = spawn(process.execPath, ["--input-type=module", "-e", source], { stdio: ["ignore", "pipe", "inherit"] });
    children.push(child);
    const exited = once(child, "exit");
    const result = new Promise((resolve, reject) => {
      let output = "";
      child.stdout.setEncoding("utf8");
      child.stdout.on("data", chunk => {
        output += chunk;
        if (output.includes("READY")) resolve("READY");
        if (output.includes("DENIED")) resolve("DENIED");
      });
      child.once("error", reject);
      child.once("exit", (code, signal) => {
        if (!output.includes("READY") && !output.includes("DENIED")) reject(new Error(`unexpected child exit ${code}/${signal}`));
      });
    });
    return { child, exited, result };
  };
  try {
    const original = start();
    assert.equal(await original.result, "READY");
    original.child.kill("SIGKILL");
    await original.exited;
    const contenders = Array.from({ length: 4 }, start);
    const outcomes = await Promise.all(contenders.map(c => c.result));
    assert.equal(outcomes.filter(x => x === "READY").length, 1);
    assert.equal(outcomes.filter(x => x === "DENIED").length, 3);
    const winner = contenders[outcomes.indexOf("READY")];
    await assert.rejects(openRuntime({path}), /owned by live pid/);
    winner.child.kill("SIGKILL");
    await winner.exited;
    const recovered = await openRuntime({path});
    await recovered.close();
  } finally {
    for (const child of children) if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    await rm(dir,{ recursive: true, force: true });
  }
});

test("hardlinked database aliases are rejected rather than creating divergent WAL paths", async () => {
  const dir = await mkdtemp(join(tmpdir(),"conductor-v2-hardlink-"));
  const path = join(dir,"state.sqlite");
  try {
    const runtime = await openRuntime({path});
    await runtime.close();
    await link(path, join(dir,"other.sqlite"));
    await assert.rejects(openRuntime({path}), /Hardlinked storage/);
    await assert.rejects(openRuntime({path:join(dir,"other.sqlite")}), /Hardlinked storage/);
  } finally { await rm(dir,{recursive:true,force:true}); }
});

test("mission ids with traversal, separators, absolute paths or dots are rejected", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reg-ids-"));
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite"), models: createModels() });
    for (const id of [
      "../../outside",
      "..",
      ".",
      "ok/id",
      "/absolute",
      "a\\b",
      "a".repeat(65),
      "-leading-dash",
      "",
      "with space",
      "with*star",
    ]) {
      await assert.rejects(
        runtime.reserveMission({ id, prompt: "x", obligations: ["x"] }),
        /Stable mission ID/,
        `id ${JSON.stringify(id)} must be rejected`,
      );
    }
    // A well-formed id still works.
    const conversationId = await runtime.reserveMission({ id: "well-formed-id.1", prompt: "x", obligations: ["x"] });
    assert.ok(conversationId);
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("mission cwd confinement: symlink escape out of the workspace is refused", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-reg-confine-"));
  const ws = join(dir, "ws");
  const outside = join(dir, "outside");
  let runtime;
  try {
    await mkdir(join(ws, "missions", "m1"), { recursive: true });
    await mkdir(outside, { recursive: true });
    await symlink(outside, join(ws, "missions", "m1", "esc"));
    runtime = await openRuntime({ path: join(ws, "state.sqlite"), workspaceRoot: ws, models: createModels() });
    assert.throws(
      () => runtime.env({ conversationId: "c-esc", cwd: "missions/m1/esc" }, undefined),
      /escapes the workspace confinement/,
    );
    // In-workspace mission cwd still resolves and stays confined.
    const env = runtime.env({ conversationId: "c-ok", cwd: "missions/m1" }, undefined);
    assert.equal(typeof env.exec, "function");
    const result = await env.exec(["node", "-p", "process.cwd()"], undefined, BACKGROUND_CONTEXT);
    assert.equal(result.ok, true);
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});
