// Conductor-specific tools for the G2 role/tool workflow, defined with pi-durable's
// defineTool. Two tools ship in this slice, both read-only and replay-safe:
//
//   * read_ledger        — read the durable mission ledger document.
//   * exec_conductor_api — allowlisted read-only GET against the Conductor API.
//
// Mutating conductor actions remain opt-in and dry-run-first per the product
// invariants; they are deliberately out of this slice. Coding tools
// (read/write/edit/bash) come from pi-durable's createCodingTools() and are
// installed as the `coding-tools` extension, nothing more.

import { defineTool } from "@earendil-works/pi-durable";
import { ROOT_CONVERSATION_ID } from "@earendil-works/pi-durable";
import { MissionDoc } from "./runtime.mjs";

const LEDGER_PARAMETERS = {
  type: "object",
  properties: {
    missionId: {
      type: "string",
      description: "Optional mission ID to filter the ledger to a single mission.",
    },
  },
  additionalProperties: false,
};

/** Read the durable conductor mission ledger (roles, obligations, acceptance). */
export const readLedgerTool = defineTool({
  name: "read_ledger",
  description:
    "Read the Conductor mission ledger: the durable mission records with their role, " +
    "obligations, conversation identity and acceptance state. Read-only.",
  parameters: LEDGER_PARAMETERS,
  replay: "safe",
  callers: ["model", "tools"],
  async execute(args, api, context) {
    const ledger = (await api.snapshot(MissionDoc, ROOT_CONVERSATION_ID, context)) ?? { missions: [] };
    const missions = args?.missionId
      ? ledger.missions.filter(mission => mission.id === args.missionId)
      : ledger.missions;
    return {
      output: JSON.stringify(missions, null, 2),
      details: { count: missions.length },
    };
  },
});

const CONDUCTOR_API_BASE_ENV = "CONDUCTOR_API_BASE_URL";
const ALLOWED_PATH_PATTERN = /^\/(missions|ledger|health)(\/[A-Za-z0-9._-]*)?$/;
const CONDUCTOR_API_TIMEOUT_MS = 10_000;

/**
 * Read-only GET against the Conductor service API. The base URL comes from
 * CONDUCTOR_API_BASE_URL; without it the tool reports that it is unconfigured
 * instead of guessing. Only allowlisted read paths are permitted; the tool has
 * no mutating capability in this slice.
 */
export const execConductorApiTool = defineTool({
  name: "exec_conductor_api",
  description:
    "Perform a read-only GET against the Conductor service API. Allowed paths: " +
    "/missions, /ledger, /health and their direct subpaths. Mutations are not permitted.",
  parameters: {
    type: "object",
    properties: {
      path: {
        type: "string",
        description: "API path to query, e.g. /missions or /health.",
      },
    },
    required: ["path"],
    additionalProperties: false,
  },
  replay: "safe",
  callers: ["model", "tools"],
  async execute(args) {
    const path = args?.path;
    if (typeof path !== "string" || !ALLOWED_PATH_PATTERN.test(path)) {
      return { output: `Refused: path is not an allowlisted read-only Conductor API path: ${String(path)}`, isError: true };
    }
    const baseUrl = process.env[CONDUCTOR_API_BASE_ENV];
    if (!baseUrl) {
      return {
        output: `Conductor API is not configured (${CONDUCTOR_API_BASE_ENV} is unset); read-only query not performed.`,
        isError: true,
      };
    }
    let response;
    try {
      response = await fetch(new URL(path, baseUrl), {
        signal: AbortSignal.timeout(CONDUCTOR_API_TIMEOUT_MS),
        headers: { accept: "application/json" },
      });
    } catch (error) {
      return { output: `Conductor API request failed: ${error.message}`, isError: true };
    }
    const body = (await response.text()).slice(0, 8192);
    return {
      output: `HTTP ${response.status}\n${body}`,
      details: { status: response.status, path },
    };
  },
});

/** Both conductor-specific tools, in stable order. */
export const CONDUCTOR_TOOLS = Object.freeze([readLedgerTool, execConductorApiTool]);
