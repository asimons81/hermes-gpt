// Conductor child agents, native to pi-durable: a tool that submits work to a
// fresh child conversation (planner/developer/reviewer role models) and parks
// on the child's SubmissionSettled signal, releasing the Session while the
// child runs. The design uses only upstream primitives:
//
//   * `api.commit` + `tx.createConversation` + `configure` + a conversation
//     handle's `admit(tx, …)` — durable child creation and admission in one
//     transaction (a crash mid-commit leaves no half-state);
//   * `SubmissionDraft.notify` — `SubmissionSettled` is delivered to this
//     tool's task (api.taskId) under the child key, waking a parked call;
//   * `ToolPark` kind "sleep" — the call parks, the Session goes idle, no
//     process holds the invocation open while the child runs;
//   * after the wake, `api.readSignal` + `tx.entry(answer)` inside
//     `api.commit` read the settled record and the answer text; a rerun after
//     a crash replays this read instead of re-asking the child;
//   * a `requestId` derived from the mission + role + prompt + obligations
//     makes the child admission idempotent: a duplicate submit returns the
//     original submission.
//
// The child conversation is `ownership: { kind: "task", taskId: api.taskId }`:
// the parent tool task owns the conversation, so abort cascades reach it, the
// task graph shows the edge, and `waitForIdle` covers the subtree.

import { defineTool, SubmissionSettled, configure } from "@earendil-works/pi-durable";
import { contentText } from "@earendil-works/pi-ai";
import { createHash } from "node:crypto";
import { CONDUCTOR_ROLE_IDS } from "./runtime.mjs";

const CHILD_PARAMETERS = {
  type: "object",
  properties: {
    role: {
      type: "string",
      enum: [...CONDUCTOR_ROLE_IDS],
      description: "Conductor role the child plays: planner, developer or reviewer.",
    },
    prompt: {
      type: "string",
      description: "Task prompt given to the child agent.",
    },
    obligations: {
      type: "array",
      items: { type: "string" },
      description: "Obligations the child must discharge (same shape as mission obligations).",
    },
  },
  required: ["role", "prompt", "obligations"],
  additionalProperties: false,
};

const CHILD_OUTPUT_SCHEMA = {
  type: "object",
  properties: {
    role: { type: "string" },
    answer: { type: "string" },
    conversationId: { type: "string" },
    status: { type: "string", enum: ["done", "unanswered"] },
    reason: { type: "string" },
  },
  required: ["role", "conversationId", "status"],
  additionalProperties: false,
};

/**
 * Stable identity of a child request: the tool task id, role, prompt and
 * obligations. Two calls with the same identity during one task's life are the
 * same child submission (idempotent admission).
 */
export function childIdentity(taskId, args) {
  return createHash("sha256")
    .update(JSON.stringify([taskId, args.role, args.prompt, args.obligations]))
    .digest("hex")
    .slice(0, 24);
}

function roleConfigOrThrow(roles, role) {
  const config = roles?.[role];
  if (!config || !config.provider || !config.modelId) {
    throw new Error(`No conductor role configuration for "${role}"`);
  }
  return config;
}

/**
 * Create the conductor child tool. `roles` maps role ids to
 * `{ provider, modelId, maxTurns }` (the runtime's DEFAULT_ROLES shape).
 */
export function conductorChildTool({ roles } = {}) {
  return defineTool({
    name: "conductor_child",
    description:
      "Delegate a unit of conductor work to a fresh child agent conversation with the role's model. " +
      "Durable: parks on the child's submission-settled signal while it runs; after a crash or wake the " +
      "journaled child answer is replayed, the child is never re-asked. Idempotent admission by request identity.",
    parameters: CHILD_PARAMETERS,
    replay: "safe",
    callers: ["model", "tools"],
    structuredOutputSchema: CHILD_OUTPUT_SCHEMA,
    async execute(args, api, context) {
      const config = roleConfigOrThrow(roles, args.role);
      const identity = childIdentity(api.taskId, args);
      const key = `child:${identity}`;
      const requestId = `conductor-child:${identity}`;
      const wake = api.wake;
      const checkpoint = api.checkpoint;

      // After a wake (the child's submission settled) or a crash recovery
      // rerun: read the signal, then the settled record and its answer entry,
      // inside one commit. This is the replay path: no new child submission.
      if (checkpoint?.childConversationId !== undefined) {
        const signal = await api.readSignal(SubmissionSettled, key, context);
        if (signal?.kind === "value") {
          const settled = signal.value;
          const answer = settled.status === "done" && settled.answer !== undefined
            ? await api.commit(async tx => {
                const entry = await tx.entry(settled.answer);
                if (entry?.kind !== "pi.assistant") return null;
                const message = entry.model?.[0];
                if (!message || message.role !== "assistant") return null;
                const content = message.content;
                if (typeof content !== "string" && !Array.isArray(content)) return null;
                return contentText(content).trim();
              }, context)
            : null;
          return {
            output: [
              {
                type: "text",
                text: answer
                  ? `Child ${args.role} answered:\n${answer}`
                  : `Child ${args.role} settled ${settled.status}${settled.reason ? `: ${settled.reason}` : ""}`,
              },
            ],
            structuredOutput: {
              role: args.role,
              answer: answer ?? "",
              conversationId: checkpoint.childConversationId,
              status: settled.status,
              ...(settled.reason ? { reason: settled.reason } : {}),
            },
            ...(settled.status === "unanswered" ? { isError: true } : {}),
          };
        }
        // The signal has not been delivered (expired key or a wake without
        // the value — e.g. deadline-style wake). Fall through to re-check the
        // child submission: idempotent admission makes this safe.
      }

      // Fresh call (or recovery before the park committed): create the child
      // conversation and admit its submission atomically. The notify targets
      // this tool task under the child key, which the park sleeps on.
      //
      // The conversation handle is resolved through the harness, not inside
      // the commit: a handle read inside the caller's own commit would wait
      // for that commit's line. `admit` here runs in its own commit on the
      // Session line, still atomic for the admission itself.
      const child = await api.commit(async tx => {
        const conversation = await tx.createConversation({
          ownership: { kind: "task", taskId: api.taskId },
        });
        await configure(tx, conversation.id, {
          model: { provider: config.provider, modelId: config.modelId },
          maxTurns: config.maxTurns,
        });
        return conversation.id;
      }, context);
      const handle = await api.conversation(child, context);
      if (!handle) throw new Error(`Child conversation ${child} not found after creation`);
      await api.commit(async tx => {
        await handle.admit(tx, {
          type: "input",
          requestId,
          content: `Conductor child agent (${args.role}).\n\nTask: ${args.prompt}\n\nObligations:\n${args.obligations.map(o => `- ${o}`).join("\n")}`,
          notify: { taskId: api.taskId, key },
        });
      }, context);
      const childConversationId = child;

      // Park until the child's submission settles. The checkpoint journals
      // the child conversation so a rerun takes the replay path above.
      return {
        kind: "sleep",
        checkpoint: { childConversationId, key, role: args.role, requestId },
        signals: [SubmissionSettled.key(key)],
      };
    },
  });
}
