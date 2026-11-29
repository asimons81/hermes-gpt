import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, mkdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { once } from "node:events";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { AgentDoc } from "@earendil-works/pi-durable";
import { GLMPLUS_PROVIDER_ID } from "./provider-glmplus.mjs";
import { CONDUCTOR_TOOLS } from "./conductor-tools.mjs";
import { DEFAULT_ROLES, DEFAULT_RUNTIME_SETTINGS, openRuntime, resolveRuntimeSettings } from "./runtime.mjs";

test("runtime opens with the GLMPlus provider and resolves pinned G2 settings", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-g2-settings-"));
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite") });

    // Role defaults.
    const roles = runtime.roles();
    assert.deepEqual(Object.keys(roles).sort(), ["developer", "planner", "reviewer"]);
    assert.deepEqual(roles.planner, { provider: GLMPLUS_PROVIDER_ID, modelId: "glm-5.3", maxTurns: 30 });
    assert.deepEqual(roles.developer, { provider: GLMPLUS_PROVIDER_ID, modelId: "glm-5.3-flash", maxTurns: 30 });
    assert.deepEqual(roles.reviewer, { provider: GLMPLUS_PROVIDER_ID, modelId: "glm-5.3-flash", maxTurns: 30 });
    assert.equal(DEFAULT_ROLES.planner.modelId, "glm-5.3");

    // Settings: the pinned G2 values resolved over pi-durable's defaults.
    const settings = runtime.settings();
    assert.equal(settings.retry.enabled, true);
    assert.equal(settings.retry.maxRetries, 3);
    assert.equal(settings.stream.timeoutMs, 120_000);
    assert.equal(settings.compaction.reserveTokens, 16_384);
    assert.equal(settings.progress.partialIntervalMs, 100);
    assert.equal(settings.progress.outputIntervalMs, 100);
    assert.equal(settings.progress.persistWithinMs, 1_000);
    assert.equal(settings.contextRetentionMs, 600_000);
    assert.equal(settings.documentRetentionMs, 600_000);
    assert.equal(settings.restartLimit, 5);
    assert.equal(settings.toolExecution, "parallel");
    assert.deepEqual(DEFAULT_RUNTIME_SETTINGS.compaction, { reserveTokens: 16_384 });

    // Custom settings resolve over the defaults the same way.
    const resolved = resolveRuntimeSettings({ retry: { maxRetries: 2 }, stream: { timeoutMs: 5_000 } });
    assert.equal(resolved.retry.maxRetries, 2);
    assert.equal(resolved.retry.baseDelayMs, 2_000, "unspecified retry fields keep pi-durable defaults");
    assert.equal(resolved.stream.timeoutMs, 5_000);
    assert.equal(resolved.restartLimit, 5);

    // The runtime's model access is the GLMPlus catalog.
    const model = runtime.models.getModel(GLMPLUS_PROVIDER_ID, "glm-5.3");
    assert.ok(model);
    assert.equal(model.baseUrl, "http://127.0.0.1:4567");

    // retried() starts empty, well-formed.
    assert.deepEqual(runtime.retried(), { retryCount: 0, lastError: null, lastAttempt: null });
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("mission conversations get confined per-mission environments with separate cwd", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-g2-env-"));
  const workspace = join(dir, "missions-root");
  await mkdir(join(workspace, "missions", "env-a"), { recursive: true });
  await mkdir(join(workspace, "missions", "env-b"), { recursive: true });
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite"), workspaceRoot: workspace });
    await runtime.admitMission({ id: "env-a", prompt: "Mission A", obligations: ["planner plans a"] });
    await runtime.admitMission({ id: "env-b", prompt: "Mission B", obligations: ["developer implements b"] });
    const conversationA = (await runtime.mission("env-a")).conversationId;
    const conversationB = (await runtime.mission("env-b")).conversationId;

    const envA = runtime.env({ conversationId: conversationA, cwd: "missions/env-a" }, BACKGROUND_CONTEXT);
    const envB = runtime.env({ conversationId: conversationB, cwd: "missions/env-b" }, BACKGROUND_CONTEXT);
    assert.notEqual(envA, envB, "each conversation gets its own environment");

    // Fixed-argv exec (no shell) confirms the distinct working directories.
    let outA = "";
    let outB = "";
    const resultA = await envA.exec(["node", "-p", "process.cwd()"], { onOutput: text => (outA += text) }, BACKGROUND_CONTEXT);
    const resultB = await envB.exec(["node", "-p", "process.cwd()"], { onOutput: text => (outB += text) }, BACKGROUND_CONTEXT);
    assert.ok(resultA.ok && resultA.value.exitCode === 0, "exec in env A");
    assert.ok(resultB.ok && resultB.value.exitCode === 0, "exec in env B");
    assert.ok(outA.includes(join(workspace, "missions", "env-a")), `env A cwd: ${outA.trim()}`);
    assert.ok(outB.includes(join(workspace, "missions", "env-b")), `env B cwd: ${outB.trim()}`);

    // Writes stay confined to the mission workspace.
    const write = await envA.exec(["node", "-e", "require('fs').writeFileSync('marker.txt','A')"], undefined, BACKGROUND_CONTEXT);
    assert.ok(write.ok && write.value.exitCode === 0);
    assert.ok(existsSync(join(workspace, "missions", "env-a", "marker.txt")));
    assert.ok(!existsSync(join(workspace, "missions", "env-b", "marker.txt")));
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("addTools installs conductor tools and offers them to mission conversations; coding tools install", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-g2-tools-"));
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite") });
    await runtime.admitMission({ id: "tools-mission", prompt: "Tools mission", obligations: ["planner plans"] });
    const conversationId = (await runtime.mission("tools-mission")).conversationId;

    const names = await runtime.addTools(CONDUCTOR_TOOLS);
    assert.deepEqual(names, ["read_ledger", "exec_conductor_api"]);

    // The registry exposes the conductor extension's tools.
    const registryTools = runtime.registry.snapshot().tools().map(entry => entry.tool.name);
    assert.ok(registryTools.includes("read_ledger"));
    assert.ok(registryTools.includes("exec_conductor_api"));

    // Mission conversations keep an unset tool selection: every installed tool is
    // offered, so the conductor tools reach existing and new missions alike.
    const agentState = await runtime.harness.snapshot(AgentDoc, conversationId);
    assert.equal(agentState.tools, undefined, "no narrowing: all enabled tools are offered");

    await runtime.admitMission({ id: "tools-mission-2", prompt: "Tools mission 2", obligations: ["reviewer reviews"] });
    const state2 = await runtime.harness.snapshot(AgentDoc, (await runtime.mission("tools-mission-2")).conversationId);
    assert.equal(state2.tools, undefined);

    // addTools is additive by tool name.
    await runtime.addTools([CONDUCTOR_TOOLS[0]]);
    const mergedTools = runtime.registry
      .snapshot()
      .tools()
      .filter(entry => entry.extension.name === "conductor")
      .map(entry => entry.tool.name);
    assert.deepEqual(mergedTools, ["read_ledger", "exec_conductor_api"]);

    // pi-durable's coding-tools extension installs alongside.
    const coding = runtime.installCodingTools();
    assert.deepEqual(coding, ["read", "write", "edit", "bash"]);
    const registryToolsAfter = runtime.registry.snapshot().tools().map(entry => entry.tool.name);
    for (const tool of ["read", "write", "edit", "bash", "read_ledger", "exec_conductor_api"]) {
      assert.ok(registryToolsAfter.includes(tool), `${tool} must be registered`);
    }

    assert.throws(() => runtime.addTools([]), /At least one tool registration/);
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("retried() reflects a live GLMPlus generation driven by the durable harness itself", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-g2-retried-"));
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite") });
    // Admitting the mission starts its conversation's native run: the durable
    // Harness resolves the role's model and generates through the GLMPlus provider.
    await runtime.admitMission({ id: "retried-mission", prompt: "Reply briefly.", obligations: ["role:developer answers the mission"] });
    const conversation = await runtime.harness.conversation(
      (await runtime.mission("retried-mission")).conversationId,
      BACKGROUND_CONTEXT,
    );
    await conversation.waitForIdle(BACKGROUND_CONTEXT);

    assert.equal(runtime.attempts().length, 1);
    assert.equal(runtime.attempts()[0].modelId, "glm-5.3-flash", "the developer role model served the run");
    assert.equal(runtime.attempts()[0].ok, true);
    const retried = runtime.retried();
    assert.equal(retried.retryCount, 0);
    assert.equal(retried.lastError, null);
    assert.equal(retried.lastAttempt.provider, GLMPLUS_PROVIDER_ID);
    assert.equal(retried.lastAttempt.modelId, "glm-5.3-flash");
    assert.equal(retried.lastAttempt.ok, true);
    assert.ok(Number.isFinite(retried.lastAttempt.at));
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("single-owner guard: a live foreign owner refuses a second open; a dead owner is taken over", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-g2-owner-"));
  const path = join(dir, "state.sqlite");
  const source = `
    import { writeSync } from "node:fs";
    import { openRuntime } from ${JSON.stringify(new URL("./runtime.mjs", import.meta.url).href)};
    const runtime = await openRuntime({ path: ${JSON.stringify(path)} });
    writeSync(1, "READY");
    setInterval(() => {}, 60_000);
  `;
  const child = spawn(process.execPath, ["--input-type=module", "-e", source], { stdio: ["ignore", "pipe", "inherit"] });
  try {
    child.stdout.setEncoding("utf8");
    await new Promise(resolve => {
      child.stdout.on("data", chunk => {
        if (chunk.includes("READY")) resolve();
      });
    });

    // The live child owns the storage: this process must refuse to open a second owner.
    await assert.rejects(openRuntime({ path }), /owned by live pid/);

    // The child dies (as a crash would): the guard is taken over on the next open.
    child.kill("SIGKILL");
    await once(child, "exit");
    const runtime = await openRuntime({ path });
    try {
      assert.equal(runtime.owner().pid, process.pid);
      assert.equal((await runtime.mission("anything")), null);
    } finally {
      await runtime.close();
    }
    // Closing releases the guard: a fresh open succeeds.
    const reopened = await openRuntime({ path });
    await reopened.close();
  } finally {
    if (child.exitCode === null && !child.killed) child.kill("SIGKILL");
    await rm(dir, { recursive: true, force: true }).catch(() => {});
  }
});

test("mission admission keeps G1 durability with role and provider wiring", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-g2-admission-"));
  const path = join(dir, "state.sqlite");
  const input = { id: "g2-admission", prompt: "G2 admission", obligations: ["role:developer implements G2"] };
  let runtime;
  try {
    runtime = await openRuntime({ path });
    const submissionId = await runtime.admitMission(input);
    assert.ok(submissionId);
    const record = await runtime.mission(input.id);
    assert.equal(record.role, "developer");
    assert.deepEqual(record.modelRef, { provider: GLMPLUS_PROVIDER_ID, modelId: "glm-5.3-flash" });

    await runtime.close();
    runtime = await openRuntime({ path });
    assert.equal(await runtime.admitMission(input), submissionId, "idempotent after reopen");
    const reopened = await runtime.mission(input.id);
    assert.equal(reopened.role, "developer");
    assert.equal(reopened.conversationId, record.conversationId);
    const agentState = await runtime.harness.snapshot(AgentDoc, record.conversationId);
    assert.deepEqual(agentState.model, { provider: GLMPLUS_PROVIDER_ID, modelId: "glm-5.3-flash" });
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});
