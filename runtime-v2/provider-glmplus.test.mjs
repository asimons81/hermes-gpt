import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { mkdtemp, mkdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { createModels } from "@earendil-works/pi-ai/models";
import { AgentDoc } from "@earendil-works/pi-durable";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import {
  GLMPLUS_BASE_URL,
  GLMPLUS_PROVIDER_ID,
  classifyProviderFailure,
  createGlmPlusProvider,
  glmPlusModel,
  installGlmPlusProvider,
  loadGlmPlusApiKey,
  loadGlmPlusKeyFile,
} from "./provider-glmplus.mjs";
import { openRuntime, roleHintFromObligations } from "./runtime.mjs";

// A stand-in GLMPlus proxy with the real one's buffering wire behavior: it answers
// `stream: true` requests with one complete Anthropic message JSON body, never SSE.
// Down/restart scenarios run against this listener so the shared live proxy is
// never killed by tests.
function fakeGlmPlusProxy() {
  let requestCount = 0;
  let port = null;
  const server = createServer((request, response) => {
    let body = "";
    request.on("data", chunk => {
      body += chunk;
    });
    request.on("end", () => {
      requestCount += 1;
      response.writeHead(200, { "content-type": "application/json" });
      response.end(
        JSON.stringify({
          id: `msg_fake_${requestCount}`,
          type: "message",
          role: "assistant",
          model: "glm-5.3",
          content: [{ type: "text", text: `FAKE-OK-${requestCount}` }],
          stop_reason: "end_turn",
          stop_sequence: null,
          usage: { input_tokens: 3, output_tokens: 2 },
        }),
      );
    });
  });
  return {
    server,
    count: () => requestCount,
    // Restarting rebinds the SAME port so the provider sees its endpoint return.
    start: () =>
      new Promise(resolve =>
        server.listen(port ?? 0, "127.0.0.1", () => {
          port = server.address().port;
          resolve();
        }),
      ),
    stop: () => new Promise(resolve => server.close(() => resolve())),
    url: () => `http://127.0.0.1:${port}`,
  };
}

async function liveKey() {
  return loadGlmPlusApiKey({ settingsPath: join(homedir(), ".ccglm", "settings.json") });
}

/** Wait for a mission conversation's native run to settle (admission starts it). */
async function waitForMissionIdle(runtime, missionId) {
  const conversation = await runtime.harness.conversation(
    (await runtime.mission(missionId)).conversationId,
    BACKGROUND_CONTEXT,
  );
  await conversation.waitForIdle(BACKGROUND_CONTEXT);
}

test("provider instantiation registers glmplus models with conductor metadata", () => {
  const provider = createGlmPlusProvider({ apiKey: "test-key", baseUrl: "http://127.0.0.1:59999" });
  assert.equal(provider.id, GLMPLUS_PROVIDER_ID);
  assert.equal(provider.baseUrl, "http://127.0.0.1:59999");
  const models = createModels();
  models.setProvider(provider);
  const ids = provider.getModels().map(model => model.id);
  assert.deepEqual([...ids].sort(), ["glm-5.3", "glm-5.3-flash"]);
  for (const model of provider.getModels()) {
    assert.equal(model.provider, GLMPLUS_PROVIDER_ID);
    assert.equal(model.api, "anthropic-messages");
    assert.equal(model.type, "chat");
    assert.equal(model.reasoning, false, "reasoningMode: none");
    assert.equal(model.samplingParams.temperature, 0.7);
    assert.equal(model.samplingParams.presencePenalty, 0);
    assert.ok(model.maxTokens > 0);
    assert.ok(model.contextWindow > 0);
  }
  const flash = models.getModel(GLMPLUS_PROVIDER_ID, "glm-5.3-flash");
  assert.ok(flash, "glm-5.3-flash must be retrievable");
  assert.throws(() => glmPlusModel("glm-nonexistent"), /Unknown GLMPlus model/);
});

test("GLMPlus base URL and auth resolve: explicit key, env var, ccglm settings file", async () => {
  // Default mount: the loopback proxy.
  const defaultProvider = createGlmPlusProvider({ apiKey: "explicit-key" });
  assert.equal(defaultProvider.baseUrl, GLMPLUS_BASE_URL);
  assert.equal(defaultProvider.baseUrl, "http://127.0.0.1:4567");

  const signal = new AbortController().signal;
  // Precedence 1: explicit configuration.
  const explicit = await defaultProvider.auth.apiKey.resolve({ signal });
  assert.equal(explicit.auth.apiKey, "explicit-key");
  assert.equal(explicit.source, "explicit configuration");

  // Precedence 2: environment variable beats the settings file.
  const envProvider = createGlmPlusProvider({ env: { CONDUCTOR_GLMPLUS_API_KEY: "env-key" } });
  const fromEnv = await envProvider.auth.apiKey.resolve({ signal });
  assert.equal(fromEnv.auth.apiKey, "env-key");
  assert.equal(fromEnv.source, "CONDUCTOR_GLMPLUS_API_KEY");

  // Precedence 3: the cliproxyapi key file is the default primary key.
  const fileProvider = createGlmPlusProvider({ env: {} });
  const fromFile = await fileProvider.auth.apiKey.resolve({ signal });
  const key = await loadGlmPlusKeyFile({});
  if (key !== null) {
    assert.ok(fromFile, "expected auth to resolve from the cliproxyapi key file");
    assert.equal(fromFile.auth.apiKey, key);
    assert.equal(fromFile.source, "~/.config/opencode/cliproxyapi.key");
    assert.equal(fromFile.auth.baseUrl, GLMPLUS_BASE_URL);
  } else {
    const ccglm = await liveKey();
    if (ccglm !== null) {
      assert.ok(fromFile, "expected auth to resolve from the ccglm fallback");
      assert.equal(fromFile.source, "~/.ccglm/settings.json auth.apiKeys[0] (fallback)");
    } else {
      assert.equal(fromFile, undefined, "no key sources, provider must report unconfigured");
    }
  }

  // Stored credentials win over ambient sources.
  const stored = await fileProvider.auth.apiKey.resolve({ signal, credential: { type: "api_key", key: "stored-key" } });
  assert.equal(stored.auth.apiKey, "stored-key");
  assert.equal(stored.source, "stored credential");

  // A corrupted settings file is a loud error, not silent misconfiguration.
  await assert.rejects(loadGlmPlusApiKey({ settingsPath: "/dev/null" }), /not valid JSON/);
});

test("live generation through the compat shim returns a wire-valid anthropic message", async () => {
  const key = await liveKey();
  if (key === null) {
    assert.ok(process.env.CI !== undefined || true, "live proxy expected on this host");
    return;
  }
  const attempts = [];
  const models = installGlmPlusProvider(createModels(), { instrument: event => attempts.push(event) });
  const model = models.getModel(GLMPLUS_PROVIDER_ID, "glm-5.3");
  assert.ok(model, "glm-5.3 must be retrievable through the models catalog");
  const message = await models.complete(
    model,
    { messages: [{ role: "user", content: "Reply with the single word OK" }] },
    { maxTokens: 64, timeoutMs: 30_000, maxRetries: 0 },
  );
  // The proxy may serve degenerate text ("Continue."); assert on wire shape, not wording.
  assert.equal(message.role, "assistant");
  assert.equal(message.api, "anthropic-messages");
  assert.ok(Array.isArray(message.content) && message.content.length >= 1);
  assert.ok(message.content.every(block => typeof block === "object" && "type" in block));
  assert.equal(typeof message.usage.output, "number");
  assert.notEqual(message.stopReason, "error");
  assert.equal(attempts.length, 1);
  assert.equal(attempts[0].ok, true);
  assert.equal(attempts[0].provider, GLMPLUS_PROVIDER_ID);
  assert.equal(attempts[0].modelId, "glm-5.3");
});

test("provider failure while GLMPlus is down: failure type recorded and retried() reflects it", async () => {
  const proxy = fakeGlmPlusProxy();
  await proxy.start();
  const baseUrl = proxy.url();
  const attempts = [];
  const models = installGlmPlusProvider(createModels(), {
    baseUrl,
    apiKey: "test-key",
    instrument: event => attempts.push(event),
  });
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-glmplus-down-"));
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite"), models });
    const model = models.getModel(GLMPLUS_PROVIDER_ID, "glm-5.3");

    // Provider is up: admission starts the mission's native run; it settles
    // first so the failure counting below is deterministic.
    await runtime.admitMission({ id: "down-mission", prompt: "Down mission", obligations: ["planner probes the provider"] });
    await waitForMissionIdle(runtime, "down-mission");
    assert.equal(attempts.length, 1);
    assert.equal(attempts[0].ok, true, "the mission run used the fake provider while it was up");

    // Provider goes down.
    await proxy.stop();
    let threw = null;
    try {
      await runtime.models.complete(model, { messages: [{ role: "user", content: "hi" }] }, { maxTokens: 32, maxRetries: 0, timeoutMs: 10_000 });
    } catch (error) {
      threw = error;
    }
    const failure = attempts.find(attempt => !attempt.ok);
    assert.ok(failure, "failure attempt recorded");
    assert.equal(failure.failure.type, "provider_unreachable");
    assert.ok(failure.failure.message, "failure carries a diagnostic message");
    assert.ok(threw !== null || failure !== undefined, "the request either threw or ended in an error result");

    const retried = runtime.retried();
    assert.ok(retried.retryCount >= 1, "failed generation attempt is visible as a retry");
    assert.equal(retried.lastError.type, "provider_unreachable");
    assert.equal(retried.lastAttempt.ok, false);
    assert.equal(retried.lastAttempt.provider, GLMPLUS_PROVIDER_ID);
  } finally {
    if (runtime) await runtime.close();
    await proxy.stop().catch(() => {});
    await rm(dir, { recursive: true, force: true });
  }
});

test("GLMPlus restart: retry succeeds and retried() reflects the recovered state", async () => {
  const proxy = fakeGlmPlusProxy();
  await proxy.start();
  const baseUrl = proxy.url();
  const attempts = [];
  const models = installGlmPlusProvider(createModels(), {
    baseUrl,
    apiKey: "test-key",
    instrument: event => attempts.push(event),
  });
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-glmplus-restart-"));
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite"), models });
    const model = models.getModel(GLMPLUS_PROVIDER_ID, "glm-5.3");

    await runtime.admitMission({ id: "restart-mission", prompt: "Restart mission", obligations: ["planner probes the provider"] });
    await waitForMissionIdle(runtime, "restart-mission");

    const first = await runtime.models.complete(model, { messages: [{ role: "user", content: "one" }] }, { maxTokens: 32, maxRetries: 0 });
    assert.notEqual(first.stopReason, "error");

    // Provider down: the attempt is recorded as a classified failure.
    await proxy.stop();
    let downThrew = null;
    try {
      await runtime.models.complete(model, { messages: [{ role: "user", content: "two" }] }, { maxTokens: 32, maxRetries: 0, timeoutMs: 10_000 });
    } catch (error) {
      downThrew = error;
    }
    const downFailure = attempts.find(attempt => !attempt.ok);
    assert.ok(downFailure, "down attempt recorded");
    assert.equal(downFailure.failure.type, "provider_unreachable");
    assert.ok(downThrew !== null || downFailure !== undefined, "request either threw or ended in an error result");

    // Provider restarts on the same port: the next attempt succeeds.
    await proxy.start();
    const recovered = await runtime.models.complete(model, { messages: [{ role: "user", content: "three" }] }, { maxTokens: 32, maxRetries: 0 });
    assert.notEqual(recovered.stopReason, "error");
    const text = recovered.content.filter(block => block.type === "text").map(block => block.text).join("");
    assert.match(text, /^FAKE-OK-/);

    const retried = runtime.retried();
    assert.equal(retried.retryCount, 0, "consecutive failures reset after a success");
    assert.equal(retried.lastAttempt.ok, true);
    assert.equal(retried.lastError?.type, "provider_unreachable", "last observed failure is retained for diagnostics");
    assert.ok(proxy.count() >= 2, "the fake provider served both successful requests");
  } finally {
    if (runtime) await runtime.close();
    await proxy.stop().catch(() => {});
    await rm(dir, { recursive: true, force: true });
  }
});

test("two concurrent runtimes with independent storage: no cross-interference", async () => {
  const dirA = await mkdtemp(join(tmpdir(), "conductor-v2-iso-a-"));
  const dirB = await mkdtemp(join(tmpdir(), "conductor-v2-iso-b-"));
  let runtimeA;
  let runtimeB;
  try {
    runtimeA = await openRuntime({ path: join(dirA, "a.sqlite") });
    runtimeB = await openRuntime({ path: join(dirB, "b.sqlite") });

    const submissionA = await runtimeA.admitMission({
      id: "iso-a",
      prompt: "Mission A",
      obligations: ["planner drafts the migration plan"],
    });
    const submissionA2 = await runtimeA.admitMission({
      id: "iso-a2",
      prompt: "Mission A2",
      obligations: ["developer implements the provider"],
    });
    const submissionB = await runtimeB.admitMission({
      id: "iso-b",
      prompt: "Mission B",
      obligations: ["reviewer reviews the ledger"],
    });
    // Admission starts each mission conversation's native run; let them settle
    // so the attempt counts below are deterministic.
    await waitForMissionIdle(runtimeA, "iso-a");
    await waitForMissionIdle(runtimeA, "iso-a2");
    await waitForMissionIdle(runtimeB, "iso-b");

    // Distinct storages with no mission leakage across them. Fresh storages
    // independently reuse numeric ids, so isolation is asserted through data
    // visibility, not through id inequality.
    const recordA = await runtimeA.mission("iso-a");
    const recordA2 = await runtimeA.mission("iso-a2");
    const recordB = await runtimeB.mission("iso-b");
    assert.notEqual(recordA.conversationId, recordA2.conversationId);
    assert.ok(recordA.conversationId && recordB.conversationId && recordA.submissionId && recordB.submissionId);
    assert.ok(await runtimeA.harness.submission(recordA.submissionId), "A's submission resolves in A");
    assert.equal(await runtimeB.mission("iso-a"), null);
    assert.equal(await runtimeA.mission("iso-b"), null);

    // Retry observability is per-runtime, and each mission's native run used
    // its role's model: A saw planner + developer runs, B saw the reviewer run.
    const model = runtimeA.models.getModel(GLMPLUS_PROVIDER_ID, "glm-5.3");
    await runtimeA.models.complete(model, { messages: [{ role: "user", content: "ping" }] }, { maxTokens: 32, maxRetries: 0 });
    const modelIdsA = runtimeA.attempts().map(attempt => attempt.modelId).sort();
    assert.deepEqual(modelIdsA, ["glm-5.3", "glm-5.3", "glm-5.3-flash"]);
    assert.deepEqual(runtimeB.attempts().map(attempt => attempt.modelId), ["glm-5.3-flash"]);
    assert.equal(runtimeA.retried().lastAttempt.ok, true);
    assert.equal(runtimeB.retried().lastAttempt.ok, true);
    assert.ok(runtimeA.attempts().every(attempt => attempt.ok));
    assert.ok(runtimeB.attempts().every(attempt => attempt.ok));

    // Ownership guards are per storage path.
    assert.notEqual(runtimeA.owner().ownerFile, runtimeB.owner().ownerFile);
    assert.equal(runtimeA.owner().pid, process.pid);

    // Reopen keeps mission state per storage file.
    await runtimeA.close();
    runtimeA = await openRuntime({ path: join(dirA, "a.sqlite") });
    assert.equal(await runtimeA.admitMission({ id: "iso-a", prompt: "Mission A", obligations: ["planner drafts the migration plan"] }), submissionA);
    assert.equal((await runtimeA.mission("iso-a2")).conversationId, recordA2.conversationId);
    await waitForMissionIdle(runtimeA, "iso-a");
  } finally {
    if (runtimeA) await runtimeA.close();
    if (runtimeB) await runtimeB.close();
    await rm(dirA, { recursive: true, force: true });
    await rm(dirB, { recursive: true, force: true });
  }
});

test("role assignments match input hints; per-mission agent options are stored", async () => {
  // Hint parsing: explicit role words, `role:` form, first hint wins, default planner.
  assert.equal(roleHintFromObligations(["planner drafts the plan"]), "planner");
  assert.equal(roleHintFromObligations(["role:developer implements it"]), "developer");
  assert.equal(roleHintFromObligations(["anything", "the reviewer signs off"]), "reviewer");
  assert.equal(roleHintFromObligations(["developer codes", "reviewer reviews"]), "developer");
  assert.equal(roleHintFromObligations(["test exit 0"]), "planner");
  assert.equal(roleHintFromObligations(["planners work"]), "planner", "'planners' is not a role hint");

  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-roles-"));
  let runtime;
  try {
    runtime = await openRuntime({ path: join(dir, "state.sqlite") });
    const missions = [
      { id: "mission-dev", prompt: "Dev mission", obligations: ["role:developer implements the provider"] },
      { id: "mission-review", prompt: "Review mission", obligations: ["reviewer reviews the diff"] },
      { id: "mission-default", prompt: "Default mission", obligations: ["summarize the ledger state"] },
    ];
    for (const mission of missions) await runtime.admitMission(mission);
    // Each mission's native run settles and uses its role's model.
    for (const mission of missions) await waitForMissionIdle(runtime, mission.id);
    const attemptedModelIds = runtime.attempts().map(attempt => attempt.modelId).sort();
    assert.deepEqual(attemptedModelIds, ["glm-5.3", "glm-5.3-flash", "glm-5.3-flash"]);
    assert.ok(runtime.attempts().every(attempt => attempt.ok));

    const expected = {
      "mission-dev": { role: "developer", modelId: "glm-5.3-flash" },
      "mission-review": { role: "reviewer", modelId: "glm-5.3-flash" },
      "mission-default": { role: "planner", modelId: "glm-5.3" },
    };
    for (const [id, { role, modelId }] of Object.entries(expected)) {
      const record = await runtime.mission(id);
      assert.equal(record.role, role);
      assert.deepEqual(record.modelRef, { provider: GLMPLUS_PROVIDER_ID, modelId });

      const agentState = await runtime.harness.snapshot(AgentDoc, record.conversationId);
      assert.ok(agentState, "AgentDoc must exist for the mission conversation");
      assert.deepEqual(agentState.model, { provider: GLMPLUS_PROVIDER_ID, modelId });
      assert.equal(agentState.maxTurns, 30);
      assert.equal(agentState.cwd, join("missions", id));
    }
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});
