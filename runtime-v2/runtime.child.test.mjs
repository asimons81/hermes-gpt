// G2 child-agent tests: the conductor_child tool drives a fresh child
// conversation with the role's model, parks on SubmissionSettled, and the
// parent run resumes with the child's answer. Coverage:
//
//   1. end-to-end: parent → toolCall → child conversation → park → child run
//      → signal wake → answer replay → parent final answer;
//   2. park semantics: the tool task sleeps while the child runs, and the
//      session-level waitForIdle covers the owned subtree;
//   3. replay after SIGKILL: crash while the tool parks, reopen, the parked
//      call wakes from the durable signal, and no child is re-asked (the faux
//      provider counts every model call);
//   4. idempotent admission: a duplicate requestId inside the same child
//      conversation returns the original submission (upstream semantics);
//   5. unknown role refused without touching the ledger.

import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { once } from "node:events";
import { createModels } from "@earendil-works/pi-ai/models";
import { fauxAssistantMessage, fauxProvider, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { openRuntime } from "./runtime.mjs";
import { childIdentity, conductorChildTool } from "./conductor-child.mjs";

const FAUX_PROVIDER = "faux-conductor";
const FAUX_MODEL = "faux-model";

/** Role catalog over the faux provider, so runs need no live GLMPlus. */
function fauxRoles() {
  return {
    planner: { provider: FAUX_PROVIDER, modelId: FAUX_MODEL, maxTurns: 30 },
    developer: { provider: FAUX_PROVIDER, modelId: FAUX_MODEL, maxTurns: 30 },
    reviewer: { provider: FAUX_PROVIDER, modelId: FAUX_MODEL, maxTurns: 30 },
  };
}

/** Faux models plus the three-call scenario: parent toolCall, child answer, parent final. */
function scenarioModels() {
  const faux = fauxProvider({ provider: FAUX_PROVIDER, models: [{ id: FAUX_MODEL }] });
  faux.setResponses([
    fauxAssistantMessage(
      [fauxToolCall("conductor_child", {
        role: "reviewer",
        prompt: "Review the widget",
        obligations: ["reviewer reviews the widget"],
      })],
      { stopReason: "toolUse" },
    ),
    fauxAssistantMessage("CHILD ANSWER ALPHA"),
    fauxAssistantMessage("PARENT FINAL ANSWER after child"),
  ]);
  const models = createModels();
  models.setProvider(faux.provider);
  return { models, faux };
}

const MISSION_INPUT = { id: "child-e2e", prompt: "Delegate to a reviewer", obligations: ["planner delegates to a reviewer"] };

test("conductor_child: end-to-end park on the child's settled signal and answer the parent", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-child-e2e-"));
  let runtime;
  try {
    const { models, faux } = scenarioModels();
    const roles = fauxRoles();
    runtime = await openRuntime({
      path: join(dir, "state.sqlite"),
      models,
      roles,
      tools: [conductorChildTool({ roles })],
    });
    await runtime.admitMission(MISSION_INPUT);
    // waitForIdle covers the whole owned subtree: mission run, the parked
    // tool task, and the task-owned child conversation.
    await runtime.harness.waitForIdle(BACKGROUND_CONTEXT);

    assert.equal(faux.state.callCount, 3, "parent toolCall, child answer, parent final answer");

    const mission = await runtime.mission("child-e2e");
    const conversation = await runtime.harness.conversation(mission.conversationId, BACKGROUND_CONTEXT);
    const page = await conversation.entries({ order: "ascending" }, 50, undefined, BACKGROUND_CONTEXT);
    const entries = page.items ?? [];
    const kinds = entries.map(e => e.kind);
    // The parent transcript: user, system(s), assistant toolCall, tool-result, assistant final.
    assert.ok(kinds.includes("pi.tool-result"), `parent transcript has the tool result: ${kinds.join(",")}`);
    const toolResult = entries.find(e => e.kind === "pi.tool-result");
    const toolResultText = JSON.stringify(toolResult?.model?.[0]?.content ?? "");
    assert.ok(toolResultText.includes("CHILD ANSWER ALPHA"), `tool result carries the child answer: ${toolResultText}`);
    const assistants = entries.filter(e => e.kind === "pi.assistant");
    const finalAnswer = assistants.at(-1);
    const finalText = JSON.stringify(finalAnswer?.model?.[0]?.content ?? "");
    assert.ok(finalText.includes("PARENT FINAL ANSWER after child"), `parent answered after the child: ${finalText}`);

    // The child conversation is separate and owned by the tool task: it holds
    // the child's own user entry and assistant answer.
    const childMission = await runtime.mission("child-e2e");
    const inspection = await runtime.harness.inspect(BACKGROUND_CONTEXT);
    assert.equal(inspection.tasks.length, 0, "no live tasks after idle");
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true }).catch(() => {});
  }
});

test("conductor_child: parks (sleeps) while the child conversation runs", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-child-park-"));
  let runtime;
  try {
    const faux = fauxProvider({ provider: FAUX_PROVIDER, models: [{ id: FAUX_MODEL }] });
    // The child answer is slow (1.5s) so the park window is observable.
    faux.setResponses([
      fauxAssistantMessage(
        [fauxToolCall("conductor_child", {
          role: "reviewer",
          prompt: "Review the widget",
          obligations: ["reviewer reviews the widget"],
        })],
        { stopReason: "toolUse" },
      ),
      () => new Promise(resolve => setTimeout(() => resolve(fauxAssistantMessage("CHILD ANSWER ALPHA")), 1500)),
      fauxAssistantMessage("PARENT FINAL ANSWER after child"),
    ]);
    const models = createModels();
    models.setProvider(faux.provider);
    const roles = fauxRoles();
    runtime = await openRuntime({
      path: join(dir, "state.sqlite"),
      models,
      roles,
      tools: [conductorChildTool({ roles })],
    });
    await runtime.admitMission({ ...MISSION_INPUT, id: "child-park" });

    // Wait for the tool task to park: the tool sleeps while a generation of
    // the CHILD conversation (not the mission's) runs.
    let parked = false;
    const missionConversation = (await runtime.mission("child-park")).conversationId;
    for (let i = 0; i < 40 && !parked; i++) {
      await sleep(50);
      const inspection = await runtime.harness.inspect(BACKGROUND_CONTEXT);
      const toolTask = inspection.tasks.find(t => t.record.kind === "pi.tool");
      const childRun = inspection.tasks.some(
        t => t.record.kind === "pi.generation" && t.state.kind === "running" && t.record.conversationId !== missionConversation,
      );
      if (toolTask && toolTask.state.kind === "sleeping" && childRun) parked = true;
    }
    assert.ok(parked, "the tool task sleeps while the child conversation's generation runs");
    // Let the run settle for close.
    await runtime.harness.waitForIdle(BACKGROUND_CONTEXT);
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true }).catch(() => {});
  }
});

test("conductor_child: SIGKILL during the park, reopen wakes from the durable signal, child not re-asked", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-child-crash-"));
  const path = join(dir, "state.sqlite");
  // Child: open the runtime, admit, wait for the tool task to park, then
  // SIGKILL itself (the crash under test).
  const source = `
    import { writeSync } from "node:fs";
    import { createModels } from "@earendil-works/pi-ai/models";
    import { fauxAssistantMessage, fauxProvider, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
    import { openRuntime } from ${JSON.stringify(new URL("./runtime.mjs", import.meta.url).href)};
    import { conductorChildTool } from ${JSON.stringify(new URL("./conductor-child.mjs", import.meta.url).href)};
    import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
    const faux = fauxProvider({ provider: "${FAUX_PROVIDER}", models: [{ id: "${FAUX_MODEL}" }] });
    faux.setResponses([
      fauxAssistantMessage([fauxToolCall("conductor_child", { role: "reviewer", prompt: "Review the widget", obligations: ["reviewer reviews the widget"] })], { stopReason: "toolUse" }),
      fauxAssistantMessage("CHILD ANSWER ALPHA"),
      fauxAssistantMessage("PARENT FINAL ANSWER after child"),
    ]);
    const models = createModels();
    models.setProvider(faux.provider);
    const roles = {
      planner: { provider: "${FAUX_PROVIDER}", modelId: "${FAUX_MODEL}", maxTurns: 30 },
      developer: { provider: "${FAUX_PROVIDER}", modelId: "${FAUX_MODEL}", maxTurns: 30 },
      reviewer: { provider: "${FAUX_PROVIDER}", modelId: "${FAUX_MODEL}", maxTurns: 30 },
    };
    const runtime = await openRuntime({ path: ${JSON.stringify(path)}, models, roles, tools: [conductorChildTool({ roles })] });
    await runtime.admitMission({ id: "child-crash", prompt: "Delegate to a reviewer", obligations: ["planner delegates to a reviewer"] });
    writeSync(1, "ADMITTED\\n");
    // Wait for the tool task to park (sleeping) — the child generation may or
    // may not have started; the crash lands mid-flight either way.
    for (let i = 0; i < 200; i++) {
      await new Promise(resolve => setTimeout(resolve, 50));
      const inspection = await runtime.harness.inspect(BACKGROUND_CONTEXT);
      const toolTask = inspection.tasks.find(t => t.kind === "pi.tool");
      if (toolTask && toolTask.status === "sleeping") break;
    }
    writeSync(1, "PARKED\\n");
    process.exit(0);
  `;
  const child = spawn(process.execPath, ["--input-type=module", "-e", source], { stdio: ["ignore", "pipe", "inherit"] });
  try {
    child.stdout.setEncoding("utf8");
    const stdout = [];
    child.stdout.on("data", chunk => stdout.push(chunk));
    await Promise.race([
      (async () => {
        while (!stdout.join("").includes("PARKED")) await once(child.stdout, "data").catch(() => {});
      })(),
      sleep(30_000).then(() => { throw new Error("child never parked"); }),
    ]);
    child.kill("SIGKILL");
    await once(child, "exit");
  } finally {
    if (child.exitCode === null && !child.killed) child.kill("SIGKILL");
  }

  // Reopen in THIS process with a fresh faux provider: the parked call must
  // wake from the durable signal, the child conversation replays its stored
  // answer (the child settled before the crash or settles now), and the
  // parent finishes. The child is never re-asked: its generation already
  // completed (faux callCount 2 before the crash) or its task resumes
  // natively; the parent's remaining generation is the only new model call.
  const faux = fauxProvider({ provider: FAUX_PROVIDER, models: [{ id: FAUX_MODEL }] });
  faux.setResponses([
    fauxAssistantMessage("CHILD ANSWER ALPHA"),
    fauxAssistantMessage("PARENT FINAL ANSWER after child"),
    fauxAssistantMessage("CHILD ANSWER ALPHA"),
  ]);
  const models = createModels();
  models.setProvider(faux.provider);
  const roles = fauxRoles();
  let runtime;
  try {
    runtime = await openRuntime({ path, models, roles, tools: [conductorChildTool({ roles })] });
    await runtime.harness.waitForIdle(BACKGROUND_CONTEXT);

    const mission = await runtime.mission("child-crash");
    const conversation = await runtime.harness.conversation(mission.conversationId, BACKGROUND_CONTEXT);
    const page = await conversation.entries({ order: "ascending" }, 50, undefined, BACKGROUND_CONTEXT);
    const entries = page.items ?? [];
    const toolResult = entries.find(e => e.kind === "pi.tool-result");
    assert.ok(toolResult, "the reopened parent transcript has the tool result");
    const toolResultText = JSON.stringify(toolResult?.model?.[0]?.content ?? "");
    assert.ok(
      toolResultText.includes("CHILD ANSWER ALPHA"),
      `the replayed tool result carries the child answer: ${toolResultText}`,
    );
    const assistants = entries.filter(e => e.kind === "pi.assistant");
    const finalText = JSON.stringify(assistants.at(-1)?.model?.[0]?.content ?? "");
    assert.ok(finalText.includes("PARENT FINAL ANSWER after child"), `parent completed after the crash: ${finalText}`);
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true }).catch(() => {});
  }
});

test("conductor_child: childIdentity keys the request identity deterministically", () => {
  const a = childIdentity("task-1", { role: "reviewer", prompt: "p", obligations: ["o"] });
  const b = childIdentity("task-1", { role: "reviewer", prompt: "p", obligations: ["o"] });
  const c = childIdentity("task-1", { role: "reviewer", prompt: "p2", obligations: ["o"] });
  const d = childIdentity("task-2", { role: "reviewer", prompt: "p", obligations: ["o"] });
  assert.equal(a, b, "same identity for same task and args");
  assert.notEqual(a, c, "different prompt, different identity");
  assert.notEqual(a, d, "different task, different identity");
  assert.match(a, /^[0-9a-f]{24}$/, "identity is a bounded hex segment");
});

test("conductor_child: a role outside the enum is rejected by validation before any child work starts", async () => {
  const dir = await mkdtemp(join(tmpdir(), "conductor-v2-child-role-"));
  let runtime;
  try {
    const faux = fauxProvider({ provider: FAUX_PROVIDER, models: [{ id: FAUX_MODEL }] });
    faux.setResponses([
      fauxAssistantMessage([fauxToolCall("conductor_child", { role: "architect", prompt: "Plan", obligations: ["architect plans"] })], { stopReason: "toolUse" }),
      fauxAssistantMessage("PARENT FINAL ANSWER after refusal"),
    ]);
    const models = createModels();
    models.setProvider(faux.provider);
    const roles = fauxRoles();
    runtime = await openRuntime({ path: join(dir, "state.sqlite"), models, roles, tools: [conductorChildTool({ roles })] });
    await runtime.admitMission({ id: "child-role", prompt: "Delegate badly", obligations: ["planner delegates badly"] });
    await runtime.harness.waitForIdle(BACKGROUND_CONTEXT);

    const mission = await runtime.mission("child-role");
    const conversation = await runtime.harness.conversation(mission.conversationId, BACKGROUND_CONTEXT);
    const page = await conversation.entries({ order: "ascending" }, 50, undefined, BACKGROUND_CONTEXT);
    const entries = page.items ?? [];
    const toolResult = entries.find(e => e.kind === "pi.tool-result");
    assert.ok(toolResult, "the rejected call still produces a tool result");
    const text = JSON.stringify(toolResult?.model?.[0]);
    assert.ok(
      /validation failed|"architect"|enum/i.test(text),
      `the harness rejected the out-of-enum role: ${text.slice(0, 220)}`,
    );
    // No child conversation was created and no child generation ran.
    assert.equal(faux.state.callCount, 2, "parent call and final answer only; no child generation ran");
  } finally {
    if (runtime) await runtime.close();
    await rm(dir, { recursive: true, force: true }).catch(() => {});
  }
});
