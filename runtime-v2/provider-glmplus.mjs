// Native GLMPlus provider for the Conductor V2 durable runtime (G2 slice).
//
// GLMPlus is a local loopback proxy (default http://127.0.0.1:4567) that exposes the
// Anthropic Messages protocol (`POST /v1/messages`, `x-api-key` auth) while its
// `streaming.enabled=false` configuration buffers responses: even when the request
// body sets `stream: true`, it answers with one complete `application/json` message
// body instead of an SSE stream. This module adapts that wire behavior to pi-ai's
// anthropic-messages API so the durable Harness can drive GLMPlus models like any
// other Anthropic-protocol provider.
//
// Wire facts verified live 2026-11-28:
//   * `POST /v1/messages` with `x-api-key` + `anthropic-version: 2023-06-01` responds
//     fast with a valid Anthropic message JSON, `stream: true` or not. Raw curl
//     replies can be degenerate ("Continue.", output_tokens 1) but wire-valid; assert
//     on response shape, not on specific text.
//   * `POST /v1/chat/completions` (OpenAI protocol) times out on this listener — the
//     openai-completions provider variant was observed hanging and is not used here.
//   * `GET /v1/models` for the cliproxyapi key lists glm-5.3, glm-5.3-flash,
//     glm-5.2, glm-5.1, glm-4.7, glm-4.7-flash, glm-4.6, glm-4.6v and the
//     glm-high/glm-med/glm-low routing groups; the ccglm key sees only
//     glm-5.3, glm-4.7, glm-4.6v and its /v1/messages replies are degenerate
//     (output_tokens 1, "Continue.") for every model.
//   * Primary key: ~/.config/opencode/cliproxyapi.key (Bearer-style). The ccglm
//     settings key (~/.ccglm/settings.json auth.apiKeys[0]) is a fallback that
//     lists models but does not generate useful completions on this listener.
//
// Auth precedence in createGlmPlusProvider: explicit `apiKey` option, then the
// `CONDUCTOR_GLMPLUS_API_KEY` environment variable, then the cliproxyapi key
// file (~/.config/opencode/cliproxyapi.key), then the ccglm settings file.
// Wire evidence 2026-11-28: with the ccglm x-api-key the anthropic endpoint
// answers degenerate 1-token replies for every model, while the cliproxyapi
// Bearer key generates real completions (and /v1/models lists glm-5.3-flash,
// glm-5.3, glm-5.2, glm-5.1, glm-4.7, glm-4.7-flash, glm-4.6, glm-4.6v and the
// glm-high/glm-med/glm-low routing groups). The key is read at auth resolution
// time, never persisted, never printed.

import { createProvider } from "@earendil-works/pi-ai";
import { anthropicMessagesApi } from "@earendil-works/pi-ai/api/anthropic-messages.lazy";
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";

export const GLMPLUS_PROVIDER_ID = "glmplus";
export const GLMPLUS_BASE_URL = "http://127.0.0.1:4567";
export const GLMPLUS_API = "anthropic-messages";

/**
 * Canonical role→model policy for the conductor role workflow (owner direction:
 * glm-5.3 for systematic planning, glm-5.3-flash for developer/reviewer work).
 * Wire-verified live 2026-11-28: glm-4.7/glm-4.6v requests on this proxy are
 * silently served by other models (observed: glm-4.7 → glm-4.6), so only the
 * glm-5.3 family is eligible; glm-5.3-flash is listed for the proxy key.
 */
export const GLMPLUS_ROLE_MODEL_IDS = Object.freeze({
  planner: "glm-5.3",
  developer: "glm-5.3-flash",
  reviewer: "glm-5.3-flash",
});

/**
 * GLMPlus-specific model metadata. `reasoning: false` models `reasoningMode: "none"`;
 * `samplingParams` carries the GLMPlus defaults (temperature, presencePenalty).
 * Context windows and maxTokens are conservative local defaults: the proxy does not
 * advertise limits through /v1/models.
 */
export const GLMPLUS_MODEL_METADATA = Object.freeze({
  "glm-5.3": Object.freeze({
    name: "GLM 5.3",
    input: Object.freeze(["text"]),
    contextWindow: 131_072,
    maxTokens: 16_384,
    temperature: 0.7,
    presencePenalty: 0,
  }),
  "glm-5.3-flash": Object.freeze({
    name: "GLM 5.3 Flash",
    input: Object.freeze(["text"]),
    contextWindow: 131_072,
    maxTokens: 16_384,
    temperature: 0.7,
    presencePenalty: 0,
  }),
});

export const GLMPLUS_MODEL_IDS = Object.freeze(Object.keys(GLMPLUS_MODEL_METADATA));

/** Default settings file holding the fallback GLMPlus API key (ccglm). */
export function defaultGlmPlusSettingsPath() {
  return join(homedir(), ".ccglm", "settings.json");
}

/** Default path of the primary cliproxyapi Bearer key file. */
export function defaultGlmPlusKeyFilePath() {
  return join(homedir(), ".config", "opencode", "cliproxyapi.key");
}

/** Read the primary cliproxyapi key from its file; null when absent/blank. */
export async function loadGlmPlusKeyFile({ keyPath = defaultGlmPlusKeyFilePath() } = {}) {
  try {
    const raw = await readFile(keyPath, "utf8");
    const key = raw.trim();
    return key ? key : null;
  } catch {
    return null;
  }
}

/**
 * Read the fallback GLMPlus API key from the ccglm settings file.
 * Returns null when the file or key is absent; throws when the file is unreadable
 * JSON (corruption should be loud, absence is just "not configured").
 */
export async function loadGlmPlusApiKey({ settingsPath = defaultGlmPlusSettingsPath() } = {}) {
  let raw;
  try {
    raw = await readFile(settingsPath, "utf8");
  } catch {
    return null;
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    throw new Error(`GLMPlus settings file is not valid JSON: ${settingsPath} (${error.message})`);
  }
  const key = parsed?.auth?.apiKeys?.[0];
  return typeof key === "string" && key.trim() ? key.trim() : null;
}

/** Conductor failure taxonomy for provider errors surfaced through runtime.retried(). */
export const GLMPLUS_FAILURE_TYPES = Object.freeze([
  "provider_unreachable",
  "provider_aborted",
  "provider_auth",
  "rate_limit",
  "model_not_found",
  "provider_timeout",
  "provider_overloaded",
  "invalid_request",
  "unknown",
]);

/** Classify a provider error (Error, string, or status-ish value) for the Conductor. */
export function classifyProviderFailure(error) {
  const text = typeof error === "string" ? error : String(error?.message ?? error ?? "");
  const status = typeof error?.status === "number" ? error.status : null;
  const haystack = `${text} ${status ?? ""}`.toLowerCase();
  if (/\babort(?:ed)?\b|\bcancell?ed\b/.test(haystack)) return "provider_aborted";
  if (
    /econnrefused|fetch failed|enotfound|eai_again|econnreset|socket hang up|network|connection refused|connection (?:closed|error|reset|terminated)/.test(
      haystack,
    )
  ) {
    return "provider_unreachable";
  }
  if (/\b401\b|\b403\b|unauthorized|invalid api key|invalid_api_key|authentication|api key/.test(haystack)) {
    return "provider_auth";
  }
  if (/\b429\b|rate.?limit|too many requests|quota/.test(haystack)) {
    return "rate_limit";
  }
  if (/\b404\b|not found|model_not_found|unknown model/.test(haystack)) {
    return "model_not_found";
  }
  if (/timeout|timed out|etimedout|deadline/.test(haystack)) {
    return "provider_timeout";
  }
  if (/\b529\b|overloaded|\b503\b|service unavailable|\b502\b|bad gateway/.test(haystack)) {
    return "provider_overloaded";
  }
  if (/\b400\b|invalid_request_error|invalid request/.test(haystack)) {
    return "invalid_request";
  }
  return "unknown";
}

/**
 * The proxy buffers: a complete Anthropic message JSON arrives where SSE was
 * requested. Replayed here as the equivalent Anthropic SSE event sequence so
 * pi-ai's anthropic-messages decoder can consume it. Text, tool_use and thinking
 * blocks are mapped; anything else is passed through unchanged as JSON.
 */
export function glmPlusCompatFetch(nextFetch = globalThis.fetch) {
  return async (url, init) => {
    const response = await nextFetch(url, init);
    const contentType = String(response.headers?.get("content-type") ?? "");
    if (!contentType.includes("application/json")) return response;
    const text = await response.text();
    let body = null;
    try {
      body = JSON.parse(text);
    } catch {
      body = null;
    }
    if (!body || body.type !== "message" || !Array.isArray(body.content)) {
      // Error bodies and anything unexpected: pass through byte-identical.
      return new Response(text, {
        status: response.status,
        statusText: response.statusText,
        headers: response.headers,
      });
    }
    return new Response(messageJsonToSseText(body), {
      status: response.status,
      statusText: response.statusText,
      headers: { "content-type": "text/event-stream" },
    });
  };
}

function messageJsonToSseText(message) {
  const events = [];
  const usage = message.usage ?? {};
  events.push([
    "message_start",
    {
      type: "message_start",
      message: {
        id: message.id,
        type: "message",
        role: "assistant",
        model: message.model,
        content: [],
        stop_reason: null,
        stop_sequence: null,
        usage: {
          input_tokens: usage.input_tokens ?? 0,
          output_tokens: usage.output_tokens ?? 0,
          cache_read_input_tokens: usage.cache_read_input_tokens ?? 0,
          cache_creation_input_tokens: usage.cache_creation_input_tokens ?? 0,
        },
      },
    },
  ]);
  const content = Array.isArray(message.content) ? message.content : [];
  content.forEach((block, index) => {
    if (block?.type === "text") {
      events.push(["content_block_start", { type: "content_block_start", index, content_block: { type: "text", text: "" } }]);
      events.push(["content_block_delta", { type: "content_block_delta", index, delta: { type: "text_delta", text: block.text ?? "" } }]);
    } else if (block?.type === "tool_use") {
      events.push([
        "content_block_start",
        { type: "content_block_start", index, content_block: { type: "tool_use", id: block.id, name: block.name, input: {} } },
      ]);
      events.push([
        "content_block_delta",
        { type: "content_block_delta", index, delta: { type: "input_json_delta", partial_json: JSON.stringify(block.input ?? {}) } },
      ]);
    } else if (block?.type === "thinking") {
      events.push([
        "content_block_start",
        { type: "content_block_start", index, content_block: { type: "thinking", thinking: "", signature: block.signature ?? "" } },
      ]);
      events.push([
        "content_block_delta",
        { type: "content_block_delta", index, delta: { type: "thinking_delta", thinking: block.thinking ?? "" } },
      ]);
    }
    events.push(["content_block_stop", { type: "content_block_stop", index }]);
  });
  events.push([
    "message_delta",
    {
      type: "message_delta",
      delta: { stop_reason: message.stop_reason ?? "end_turn", stop_sequence: message.stop_sequence ?? null },
      usage: { output_tokens: usage.output_tokens ?? 0 },
    },
  ]);
  events.push(["message_stop", { type: "message_stop" }]);
  return events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join("");
}

/** One GLMPlus chat model entry in pi-ai catalog shape. */
export function glmPlusModel(modelId, { baseUrl = GLMPLUS_BASE_URL } = {}) {
  const meta = GLMPLUS_MODEL_METADATA[modelId];
  if (!meta) throw new Error(`Unknown GLMPlus model: ${modelId}`);
  return {
    id: modelId,
    name: meta.name,
    api: GLMPLUS_API,
    provider: GLMPLUS_PROVIDER_ID,
    baseUrl,
    type: "chat",
    reasoning: false, // reasoningMode: none
    input: [...meta.input],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, // GLMPlus does not advertise pricing; rated locally.
    contextWindow: meta.contextWindow,
    maxTokens: meta.maxTokens,
    samplingParams: { temperature: meta.temperature, presencePenalty: meta.presencePenalty },
  };
}

function errorMessage(error) {
  if (typeof error === "string") return error;
  return error?.message ?? String(error);
}

/**
 * Create the GLMPlus provider. `instrument` receives one event per observed
 * generation attempt: `{ at, finishedAt, provider, modelId, api, ok, failure? }`,
 * where `failure` is `{ type, message? }` classified for the Conductor. Attempts
 * are recorded from the provider's own stream implementations, so both direct
 * `Models` calls and Harness generation tasks flow through it.
 */
export function createGlmPlusProvider({
  baseUrl = GLMPLUS_BASE_URL,
  apiKey,
  settingsPath,
  keyPath,
  env = process.env,
  instrument,
  fetchImpl,
} = {}) {
  const resolveKey = async () => {
    if (typeof apiKey === "string" && apiKey.trim()) {
      return { key: apiKey.trim(), source: "explicit configuration" };
    }
    const envKey = env?.CONDUCTOR_GLMPLUS_API_KEY;
    if (typeof envKey === "string" && envKey.trim()) {
      return { key: envKey.trim(), source: "CONDUCTOR_GLMPLUS_API_KEY" };
    }
    const fileKey = await loadGlmPlusKeyFile({ keyPath });
    if (fileKey) return { key: fileKey, source: "~/.config/opencode/cliproxyapi.key" };
    const fromFile = await loadGlmPlusApiKey({ settingsPath });
    if (fromFile) return { key: fromFile, source: "~/.ccglm/settings.json auth.apiKeys[0] (fallback)" };
    return null;
  };

  const api = anthropicMessagesApi();
  const recordAttempt = (model, apiMethod, stream) => {
    if (!instrument) return stream;
    const at = Date.now();
    stream.result().then(
      message => {
        instrument(attemptEvent(model, apiMethod, at, message, undefined));
      },
      error => {
        instrument(attemptEvent(model, apiMethod, at, undefined, error));
      },
    );
    return stream;
  };
  const attemptEvent = (model, apiMethod, at, message, error) => {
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
      provider: GLMPLUS_PROVIDER_ID,
      modelId: model.id,
      api: apiMethod,
      ok,
      ...(failure ? { failure } : {}),
    });
  };
  const withCompat = options => {
    const next = options?.fetch ?? fetchImpl ?? globalThis.fetch;
    return { ...options, fetch: glmPlusCompatFetch(next) };
  };

  return createProvider({
    id: GLMPLUS_PROVIDER_ID,
    name: "GLMPlus",
    baseUrl,
    auth: {
      apiKey: {
        name: "GLMPlus API key",
        login: async interaction => {
          interaction.signal?.throwIfAborted?.();
          const key = await interaction.prompt({ type: "secret", message: "Enter GLMPlus API key" });
          return { type: "api_key", key };
        },
        resolve: async ({ credential, signal } = {}) => {
          signal?.throwIfAborted?.();
          if (credential?.key) {
            return { auth: { apiKey: credential.key, baseUrl }, source: "stored credential" };
          }
          const resolved = await resolveKey();
          if (!resolved) return undefined;
          return { auth: { apiKey: resolved.key, baseUrl }, source: resolved.source };
        },
      },
    },
    models: GLMPLUS_MODEL_IDS.map(id => glmPlusModel(id, { baseUrl })),
    api: {
      stream: (model, context, options) =>
        recordAttempt(model, "stream", api.stream(model, context, withCompat(options))),
      streamSimple: (model, context, options) =>
        recordAttempt(model, "streamSimple", api.streamSimple(model, context, withCompat(options))),
    },
  });
}

/** Install the GLMPlus provider into a pi-ai Models catalog. */
export function installGlmPlusProvider(models, options = {}) {
  models.setProvider(createGlmPlusProvider(options));
  return models;
}
