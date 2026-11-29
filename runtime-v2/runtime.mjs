import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { createModels } from "@earendil-works/pi-ai/models";
import {
  DEFAULT_COMPACTION_POLICY,
  DEFAULT_PROGRESS_POLICY,
  DEFAULT_RESTART_LIMIT,
  DEFAULT_RETRY_POLICY,
  configure,
  createRegistry,
  defineDoc,
  defineExtension,
  Harness,
} from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import { NodeExecutionEnv } from "@earendil-works/pi-durable/env/node";
import { createCodingTools } from "@earendil-works/pi-durable/tools";
import { createHash } from "node:crypto";
import { mkdir, open as openFileAsync } from "node:fs/promises";
import { constants, realpathSync, statSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { dirname, isAbsolute, join } from "node:path";
import { GLMPLUS_PROVIDER_ID, GLMPLUS_ROLE_MODEL_IDS, classifyProviderFailure, installGlmPlusProvider } from "./provider-glmplus.mjs";

export const MissionDoc = defineDoc({
  kind: "conductor.missions",
  version: 1,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  initial: () => ({ missions: [] }),
  checkpointWhen: () => true,
});

/** Conductor agent roles of the G2 workflow, in canonical order. */
export const CONDUCTOR_ROLE_IDS = Object.freeze(["planner", "developer", "reviewer"]);

/** Default role configuration: model, provider and turn budget per role. */
export const DEFAULT_ROLES = Object.freeze({
  planner: Object.freeze({ provider: GLMPLUS_PROVIDER_ID, modelId: GLMPLUS_ROLE_MODEL_IDS.planner, maxTurns: 30 }),
  developer: Object.freeze({ provider: GLMPLUS_PROVIDER_ID, modelId: GLMPLUS_ROLE_MODEL_IDS.developer, maxTurns: 30 }),
  reviewer: Object.freeze({ provider: GLMPLUS_PROVIDER_ID, modelId: GLMPLUS_ROLE_MODEL_IDS.reviewer, maxTurns: 30 }),
});

/**
 * Durable runtime settings pinned for the G2 slice (pi-durable resolves them over
 * its built-in defaults): generation retry, stream timeout, compaction reserve,
 * progress commit pacing, retention windows, parallel tool execution and the
 * task restart limit.
 */
export const DEFAULT_RUNTIME_SETTINGS = Object.freeze({
  retry: Object.freeze({ enabled: true, maxRetries: 3 }),
  stream: Object.freeze({ timeoutMs: 120_000 }),
  compaction: Object.freeze({ reserveTokens: 16_384 }),
  progress: Object.freeze({ partialIntervalMs: 100, outputIntervalMs: 100, persistWithinMs: 1_000 }),
  contextRetentionMs: 600_000,
  documentRetentionMs: 600_000,
  restartLimit: 5,
  toolExecution: "parallel",
});

/** Resolve host settings the way pi-durable does: every field over its built-in default. */
export function resolveRuntimeSettings(settings) {
  const s = settings ?? DEFAULT_RUNTIME_SETTINGS;
  return Object.freeze({
    stream: Object.freeze({ ...s.stream }),
    retry: Object.freeze({ ...DEFAULT_RETRY_POLICY, ...s.retry }),
    compaction: Object.freeze({
      ...DEFAULT_COMPACTION_POLICY,
      ...s.compaction,
      ...(s.compaction?.modelOverrides ? { modelOverrides: s.compaction.modelOverrides } : {}),
    }),
    progress: Object.freeze({
      partialIntervalMs: s.progress?.partialIntervalMs ?? DEFAULT_PROGRESS_POLICY.partialIntervalMs,
      outputIntervalMs: s.progress?.outputIntervalMs ?? DEFAULT_PROGRESS_POLICY.outputIntervalMs,
      persistWithinMs: s.progress?.persistWithinMs ?? DEFAULT_PROGRESS_POLICY.persistWithinMs,
    }),
    toolExecution: s.toolExecution ?? "parallel",
    steeringMode: s.steeringMode ?? "one-at-a-time",
    followUpMode: s.followUpMode ?? "one-at-a-time",
    contextRetentionMs: s.contextRetentionMs ?? 600_000,
    documentRetentionMs: s.documentRetentionMs ?? 600_000,
    afterFailedRun: s.afterFailedRun ?? "keep",
    restartLimit:
      typeof s.restartLimit === "number" && s.restartLimit >= 1 ? Math.floor(s.restartLimit) : DEFAULT_RESTART_LIMIT,
  });
}

const ROLE_HINT = /(^|[^a-z0-9])(planner|developer|reviewer)(?![a-z0-9])/i;

/**
 * Per-mission role assignment: obligations carry role hints (a whole word
 * `planner`, `developer` or `reviewer`, e.g. "role:developer implements the plan");
 * the first hint wins, in obligation order. Without a hint the mission plans:
 * default role `planner`.
 */
export function roleHintFromObligations(obligations) {
  for (const obligation of obligations) {
    const match = typeof obligation === "string" ? ROLE_HINT.exec(obligation) : null;
    if (match) return match[2].toLowerCase();
  }
  return "planner";
}

/** Directory of one mission inside the runtime workspace; resolved against workspaceRoot. */
export function missionWorkspace(missionId) {
  return join("missions", missionId);
}

/**
 * Stable mission IDs are bounded safe path segments: 1–64 chars, ASCII letters,
 * digits, `.`, `-`, `_`, first and last char not a dot (no `.`/`..`, no
 * separators, no traversal). The guard is lexical and canonical resolution is
 * enforced again in `defaultEnvFactory` below.
 */
const SAFE_MISSION_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]$/;

function validate({ id, prompt, obligations }) {
  if (typeof id !== "string" || !SAFE_MISSION_ID.test(id) || typeof prompt !== "string" || !prompt.trim() ||
      !Array.isArray(obligations) || !obligations.length ||
      obligations.some(x => typeof x !== "string" || !x.trim()) ||
      new Set(obligations).size !== obligations.length) {
    throw new Error("Stable mission ID (bounded safe segment), prompt and unique nonempty obligations are required");
  }
  return createHash("sha256").update(JSON.stringify([prompt, obligations])).digest("hex");
}

function validateRoles(roles) {
  for (const role of CONDUCTOR_ROLE_IDS) {
    const config = roles?.[role];
    if (!config || typeof config.provider !== "string" || !config.provider ||
        typeof config.modelId !== "string" || !config.modelId ||
        !Number.isInteger(config.maxTurns) || config.maxTurns < 1) {
      throw new Error(`Role configuration for "${role}" requires provider, modelId and integer maxTurns >= 1`);
    }
  }
  return roles;
}

const ATTEMPTS_KEPT = 256;

/**
 * Linux kernel flock on a permanent sidecar, held by this Node process.
 * The child inherits the open file description on fd 3, acquires its lock,
 * and exits; our descriptor retains the lock until closed or process death.
 * Never delete or replace the lock inode. Use a separate sidecar so closing
 * its descriptor cannot release SQLite POSIX locks on the database inode.
 * A hardlinked database is rejected because its WAL paths would diverge.
 */
async function acquireStorageOwnership(path) {
  const canonicalPath = canonicalizeStoragePath(path);
  if (statSync(canonicalPath).nlink !== 1) throw new Error("Hardlinked storage path is unsupported");
  const ownerFile = canonicalPath + ".owner";
  const handle = await openFileAsync(ownerFile, constants.O_CREAT | constants.O_RDWR | constants.O_NOFOLLOW, 0o600);
  try {
    const result = spawnSync("/usr/bin/flock", ["-n", "-E", "73", "3"], {
      stdio: ["ignore", "ignore", "pipe", handle.fd],
      encoding: "utf8",
      timeout: 15000,
    });
    if (result.error) throw result.error;
    if (result.status === 73) {
      throw new Error(`Storage ${path} is owned by live pid (kernel flock held); single owner required`);
    }
    if (result.status !== 0) throw new Error(`Unable to acquire storage flock: ${result.stderr ?? result.signal ?? result.status}`);
    return { pid: process.pid, ownerFile, canonicalPath, handle };
  } catch (error) {
    await handle.close();
    throw error;
  }
}

/** Canonical identity of a storage path: absolute, symlink-resolved, normalized. */
export function canonicalizeStoragePath(path) {
  const absolute = isAbsolute(path) ? path : join(process.cwd(), path);
  return realpathSync(absolute);
}

/**
 * Resolve and verify a mission cwd inside the workspace: the canonical real
 * path must be the workspace root itself or a directory strictly below it
 * (no symlink escapes, no traversal outside the confinement). Unknown mission
 * directories are NOT auto-created for relative mission cwds: the env factory
 * can be called for arbitrary conversation ids, so confinement failures are
 * loud instead of silently widening the boundary.
 */
function defaultEnvFactory({ workspaceRoot }) {
  const canonicalWorkspace = realpathSync(workspaceRoot);
  const envs = new Map();
  return ({ conversationId, cwd }, _context) => {
    let env = envs.get(conversationId);
    if (!env) {
      const resolved = cwd ? (isAbsolute(cwd) ? cwd : join(workspaceRoot, cwd)) : workspaceRoot;
      const canonical = realpathSync(resolved);
      if (canonical !== canonicalWorkspace && !canonical.startsWith(canonicalWorkspace + "/")) {
        throw new Error(
          `Mission cwd escapes the workspace confinement: ${resolved} -> ${canonical} is outside ${canonicalWorkspace}`,
        );
      }
      env = new NodeExecutionEnv({ cwd: canonical });
      envs.set(conversationId, env);
    }
    return env;
  };
}

function errorMessage(error) {
  if (typeof error === "string") return error;
  return error?.message ?? String(error);
}

/**
 * Generation-attempt diagnostics at the Models layer, so retry observability
 * (`runtime.retried()`) covers caller-provided catalogs and the runtime's own
 * default GLMPlus catalog alike. Every attempt through `stream()`,
 * `streamSimple()` or `complete()` is recorded as
 * `{ at, finishedAt, provider, modelId, api, ok, failure? }`.
 */
function instrumentedModels(models, record) {
  const wrap = {};
  for (const name of Object.getOwnPropertyNames(Object.getPrototypeOf(models))) {
    const value = models[name];
    if (typeof value === "function") wrap[name] = value.bind(models);
  }
  for (const [key, value] of Object.entries(models)) wrap[key] = value;
  const attemptEvent = (model, at, message, error) => {
    const ok = !error && ["stop", "length", "toolUse", "deferred"].includes(message?.stopReason);
    const failure = error
      ? { type: classifyProviderFailure(error), message: errorMessage(error) }
      : !ok
        ? {
            type: message?.stopReason === "aborted" ? "provider_aborted" : classifyProviderFailure(message?.errorMessage ?? message?.rawStopReason ?? message?.stopReason ?? "error"),
            ...(message?.errorMessage ? { message: message.errorMessage } : {}),
          }
        : undefined;
    return Object.freeze({
      at,
      finishedAt: Date.now(),
      provider: model.provider,
      modelId: model.id,
      api: "stream",
      ok,
      ...(failure ? { failure } : {}),
    });
  };
  const observe = (stream, model) => {
    const at = Date.now();
    stream.result().then(
      message => record(attemptEvent(model, at, message, undefined)),
      error => record(attemptEvent(model, at, undefined, error)),
    );
    return stream;
  };
  wrap.stream = (model, context, options) => observe(models.stream(model, context, options), model);
  wrap.streamSimple = (model, context, options) => observe(models.streamSimple(model, context, options), model);
  wrap.complete = async (model, context, options) => wrap.stream(model, context, options).result();
  return wrap;
}

// Foundation plus G2: the caller must supply the sole storage path and may bring
// their own models/registry; otherwise the GLMPlus provider and conductor defaults
// apply. No production ingress yet.
export async function openRuntime({
  path,
  models,
  registry = createRegistry(),
  agent,
  roles = DEFAULT_ROLES,
  settings = DEFAULT_RUNTIME_SETTINGS,
  tools = [],
  workspaceRoot,
  env,
  maxActiveMissions = 4,
  context = BACKGROUND_CONTEXT,
}) {
  if (typeof path !== "string" || !path || path === ":memory:") throw new Error("Persistent storage path required");
  if (!Number.isSafeInteger(maxActiveMissions) || maxActiveMissions < 1 || maxActiveMissions > 64) {
    throw new Error("maxActiveMissions must be an integer from 1 to 64");
  }
  validateRoles(roles);
  const effectiveRoles = roles;
  const attempts = [];
  const recordAttempt = event => {
    attempts.push(event);
    if (attempts.length > ATTEMPTS_KEPT) attempts.shift();
  };
  // Generation-attempt diagnostics cover any catalog: the runtime wraps the
  // Models access, default (GLMPlus) or caller-provided alike.
  const baseModels = models ?? installGlmPlusProvider(createModels());
  const effectiveModels = instrumentedModels(baseModels, recordAttempt);
  const workspace = workspaceRoot ?? join(dirname(path), "missions");
  // The workspace root must exist for canonical confinement checks in the env
  // factory and for mission workspace creation at reservation.
  await mkdir(workspace, { recursive: true });
  const envFactory = env ?? defaultEnvFactory({ workspaceRoot: workspace });

  const installedTools = [];
  const installTools = toolList => {
    for (const tool of toolList) {
      if (!tool || typeof tool.name !== "string" || !tool.name || typeof tool.execute !== "function") {
        throw new Error(`Invalid tool registration: ${String(tool?.name ?? tool)}`);
      }
      const at = installedTools.findIndex(existing => existing.name === tool.name);
      if (at !== -1) installedTools[at] = tool;
      else installedTools.push(tool);
    }
    registry.install(defineExtension({ name: "conductor", tools: [...installedTools] }));
  };
  installTools(tools);

  // The storage path must exist before its realpath can be canonicalized for
  // ownership; create the file if absent so concurrent first-opens agree.
  await mkdir(dirname(path), { recursive: true });
  await openFileAsync(path, "wx").then(handle => handle.close()).catch(error => {
    if (error.code !== "EEXIST") throw error;
  });
  const ownership = await acquireStorageOwnership(path);
  let released = false;
  const releaseOwnership = async () => {
    if (released) return;
    released = true;
    await ownership.handle.close();
  };
  let harness;
  let closePromise;
  try {
    harness = await Harness.open(
      await openNodeSqliteStorage(ownership.canonicalPath),
      { models: effectiveModels, registry, settings, env: envFactory },
      context,
    );
    const root = await harness.root(context);
    const mission = async id => {
      const doc = await harness.snapshot(MissionDoc, root.id, context);
      return doc?.missions.find(m => m.id === id) ?? null;
    };
    // A native conversation and its durable admission intent are committed
    // together, and each mission gets an independent model context: its role's
    // model, its turn budget and its own workspace directory.
    async function reserveMission(input) {
      const { id, prompt, obligations } = input;
      const fingerprint = validate(input);
      const role = roleHintFromObligations(obligations);
      const roleConfig = effectiveRoles[role];
      if (!roleConfig) throw new Error(`No configuration for role "${role}"`);
      const modelRef = { provider: roleConfig.provider, modelId: roleConfig.modelId };
      // The mission workspace directory must exist before the env factory can
      // canonicalize its cwd; create it eagerly at reservation (idempotent).
      await mkdir(join(workspace, "missions", id), { recursive: true });
      return harness.commit(async tx => {
        const doc = await tx.doc(MissionDoc, root.id);
        const existing = doc.missions.find(m => m.id === id);
        if (existing) {
          if (existing.fingerprint !== fingerprint) throw new Error("Mission ID already bound to different input");
          return existing.conversationId;
        }
        // Count pending reservations and nonterminal native submissions inside
        // the same commit that creates the conversation. A duplicate request
        // returns above even at capacity; no new mission is silently dropped.
        let active = 0;
        for (const item of doc.missions) {
          const submission = item.submissionId ? await tx.submission(item.submissionId) : undefined;
          if (!submission || submission.status === "queued" || submission.status === "placed") active++;
          if (active >= maxActiveMissions) {
            const error = new Error(`Mission admission capacity reached (${maxActiveMissions}); retry with the same mission ID`);
            error.code = "CONDUCTOR_CAPACITY";
            throw error;
          }
        }
        const conversation = await tx.createConversation({ ownership: { kind: "ownerless" } });
        await configure(tx, conversation.id, {
          ...agent,
          model: agent?.model ?? modelRef,
          maxTurns: agent?.maxTurns ?? roleConfig.maxTurns,
          cwd: agent?.cwd ?? missionWorkspace(id),
        });
        doc.missions.push({ id, fingerprint, prompt, obligations: [...obligations],
          role, modelRef, conversationId: conversation.id, submissionId: null, acceptance: "unverified" });
        return conversation.id;
      }, context);
    }
    // The native submission and the domain reference commit together.
    // A process killed between reservation and admission can resume here.
    async function admitReserved(id) {
      const record = await mission(id);
      if (!record) throw new Error("Unknown mission");
      if (record.submissionId) return record.submissionId;
      const conversation = await harness.conversation(record.conversationId, context);
      if (!conversation) throw new Error("Missing native mission conversation");
      return harness.commit(async tx => {
        const doc = await tx.doc(MissionDoc, root.id);
        const current = doc.missions.find(m => m.id === id);
        if (current.submissionId) return current.submissionId;
        const submissionId = await conversation.admit(tx, {
          type: "input", requestId: "conductor:" + id,
          content: JSON.stringify({ missionId: id, prompt: current.prompt, obligations: current.obligations }),
        });
        current.submissionId = submissionId;
        delete current.prompt;
        return submissionId;
      }, context);
    }
    async function reconcilePendingAdmissions() {
      const doc = await harness.snapshot(MissionDoc, root.id, context);
      for (const record of doc?.missions ?? []) {
        if (!record.submissionId) await admitReserved(record.id);
      }
    }
    await reconcilePendingAdmissions();
    return {
      harness, registry, root, mission, reserveMission, reconcilePendingAdmissions,
      models: effectiveModels,
      roles() { return effectiveRoles; },
      settings() { return resolveRuntimeSettings(settings); },
      /** Durable retry diagnostics: the current process's GLMPlus generation attempts. */
      retried() {
        let retryCount = 0;
        for (let i = attempts.length - 1; i >= 0 && !attempts[i].ok; i--) retryCount += 1;
        const last = attempts[attempts.length - 1];
        const lastFailure = [...attempts].reverse().find(attempt => !attempt.ok);
        return {
          retryCount,
          lastError: lastFailure?.failure ?? null,
          lastAttempt: last
            ? { at: last.at, provider: last.provider, modelId: last.modelId, api: last.api, ok: last.ok }
            : null,
        };
      },
      attempts() { return [...attempts]; },
      /**
       * Install conductor tool registrations. Every mission conversation offers
       * them: an unset AgentState tool selection enables every installed tool, so
       * the registry publication is the offer (and later installs, such as the
       * coding tools, extend it the same way). Names are merged by tool name.
       */
      addTools(toolList) {
        if (!Array.isArray(toolList) || !toolList.length) throw new Error("At least one tool registration is required");
        installTools(toolList);
        return installedTools.map(tool => tool.name);
      },
      /** Install pi-durable's coding-tools extension (read/write/edit/bash). */
      installCodingTools() {
        registry.install(createCodingTools());
        return ["read", "write", "edit", "bash"];
      },
      env: envFactory,
      owner() {
        return { pid: ownership.pid, ownerFile: ownership.ownerFile, canonicalPath: ownership.canonicalPath, storagePath: path };
      },
      async admitMission(input) {
        await reserveMission(input);
        return admitReserved(input.id);
      },
      resume() { return harness.resume(); },
      close() {
        if (!closePromise) closePromise = (async () => {
          try {
            await harness.close(context);
          } finally {
            await releaseOwnership();
          }
        })();
        return closePromise;
      },
    };
  } catch (e) {
    try {
      if (harness) await harness.close(context);
    } finally {
      await releaseOwnership();
    }
    throw e;
  }
}
