/** Local, single-owner native runtime ingress.
 *
 * This is an internal transport, not a public mission-policy API. The socket's
 * private directory is the host trust boundary. Only the existing authorized
 * contract/controller adapter may call it in production. No model may call this
 * socket to attest delivery. Admission and execution outcome are NOT acceptance.
 * No production router is switched by installing this module.
 */
import {createHash} from "node:crypto";
import {createAftTools,AFT_VERSION} from "./aft-tools.mjs";
import {createMagicContextTool} from "./magic-context-tools.mjs";
import {createProjectMemoryTools,HEADLESS_MEMORY_VERSION} from "./magic-context-memory-tools.mjs";
import {createNativeContextTools} from "./native-context-tools.mjs";
import {SOURCE_COMMIT as MAGIC_CONTEXT_SOURCE} from "./magic-context-search.mjs";
import { createServer } from "node:http";
import { createConnection } from "node:net";
import { mkdir, lstat, chmod, realpath, unlink } from "node:fs/promises";
import { resolve, join } from "node:path";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { openRuntime } from "./runtime.mjs";
import { createRegistry } from "@earendil-works/pi-durable";
import { createDeliveryWorkflow } from "./delivery-workflow.mjs";
import { createWorkspaceTools } from "./workspace-tools.mjs";

const ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]$/;
const MAX_BODY = 128 * 1024;

class RequestError extends Error {
  constructor(status, code) { super(code); this.status = status; this.code = code; }
}

function send(res, status, value) {
  const body = JSON.stringify(value);
  res.writeHead(status, {
    "content-type": "application/json",
    "content-length": Buffer.byteLength(body),
    "cache-control": "no-store",
    connection: "close",
  });
  res.end(body);
}

async function privateDirectory(path) {
  if (typeof path !== "string" || !path) throw new Error("Private service state directory required");
  const dir = resolve(path);
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const st = await lstat(dir);
  if (!st.isDirectory() || st.isSymbolicLink() || st.uid !== process.getuid() ||
      (st.mode & 0o077) !== 0 || await realpath(dir) !== dir) {
    throw new Error("Service state directory must be canonical, owner-only, and not a symlink");
  }
  return dir;
}

async function clearStaleSocket(path) {
  let st;
  try { st = await lstat(path); }
  catch (e) { if (e.code === "ENOENT") return; throw e; }
  if (!st.isSocket() || st.uid !== process.getuid()) throw new Error("Refusing to replace non-owned socket path");
  // Caller already holds the storage ownership lock. Still probe an existing
  // listener; never remove a live endpoint, including a non-V2 service.
  const outcome = await new Promise((resolve, reject) => {
    const s = createConnection({ path });
    s.setTimeout(2000, () => { s.destroy(); reject(new Error("Socket ownership probe timed out")); });
    s.once("connect", () => { s.destroy(); resolve("live"); });
    s.once("error", error => {
      if (error.code === "ECONNREFUSED" || error.code === "ENOENT") resolve("stale");
      else reject(error);
    });
  });
  if (outcome === "live") throw new Error("Refusing to replace active service socket");
  try {
    const now = await lstat(path);
    if (now.dev !== st.dev || now.ino !== st.ino || !now.isSocket()) throw new Error("Socket identity changed");
    await unlink(path);
  } catch (error) { if (error.code !== "ENOENT") throw error; }
}

async function readJson(req) {
  if ((req.headers["content-type"] ?? "").split(";")[0].trim() !== "application/json")
    throw new RequestError(415, "JSON_REQUIRED");
  const length = Number(req.headers["content-length"]);
  if (Number.isFinite(length) && length > MAX_BODY) throw new RequestError(413, "REQUEST_TOO_LARGE");
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY) throw new RequestError(413, "REQUEST_TOO_LARGE");
    chunks.push(chunk);
  }
  let input;
  try { input = JSON.parse(Buffer.concat(chunks).toString("utf8")); }
  catch { throw new RequestError(400, "INVALID_JSON"); }
  return input;
}

async function requestBody(req) {
  const input = await readJson(req);
  if (!input || typeof input !== "object" || Array.isArray(input) ||
      Object.keys(input).sort().join(",") !== "id,obligations,prompt" ||
      typeof input.id !== "string" || !ID.test(input.id) ||
      typeof input.prompt !== "string" || !input.prompt.trim() ||
      !Array.isArray(input.obligations) || !input.obligations.length ||
      input.obligations.some(x => typeof x !== "string" || !x.trim()) ||
      new Set(input.obligations).size !== input.obligations.length) {
    throw new RequestError(400, "INVALID_MISSION");
  }
  return input;
}

async function observed(runtime, id) {
  const record = await runtime.mission(id);
  if (!record) return null;
  const submission = record.submissionId
    ? await runtime.harness.submission(record.submissionId, BACKGROUND_CONTEXT) : undefined;
  const native = submission ? await submission.status(BACKGROUND_CONTEXT) : null;
  return {
    id: record.id,
    fingerprint: record.fingerprint,
    conversationId: record.conversationId,
    submissionId: record.submissionId,
    execution: native?.status ?? (record.submissionId ? "unknown" : "reserved"),
    reason: native?.reason ?? null,
    // Delivery acceptance belongs to independent deterministic contract gates.
    acceptance: record.acceptance ?? "unverified",
  };
}

async function observedDelivery(flow,runtime,id) {
  const observed=await flow.observe(runtime.harness,id,BACKGROUND_CONTEXT);
  if(!observed)return null;
  const {record,task}=observed;
  const state=task?.state;
  const result=state?.outcome?.result;
  return {id,contractSha256:record.contractSha256,taskId:record.taskId,
    conversationId:record.conversationId,execution:state?.status??"unknown",
    outcome:state?.outcome?.status??null,abortRequested:task?.abortRequested===true,
    startedAt:task?.startedAt??null,endedAt:task?.endedAt??null,
    verification:state?.outcome?.status==="completed"&&result?.accepted===true?"verified":"unverified",
    reason:result?.reason??null,evidence:result?.evidence??[],
    // A verified checkout is not a GitHub/deployment receipt.
    deliveryAcceptance:false};
}

export async function openConductorService({ stateDirectory, runtimeOptions = {}, deliveryConfig }) {
  const dir = await privateDirectory(stateDirectory);
  const socketPath = join(dir, "runtime.sock");
  if (Buffer.byteLength(socketPath) >= 104) throw new Error("Service socket path is too long");
  // Force the DB and workspace identity from private host configuration.
  const workspaceRoot=join(dir,"workspace");
  let flow,runtime;
  const registry=runtimeOptions.registry??createRegistry();
  if(deliveryConfig){
    if(typeof deliveryConfig.authorize!=="function"||typeof deliveryConfig.verify!=="function"||
       typeof deliveryConfig.verifierVersion!=="string"||!deliveryConfig.verifierVersion.trim())
      throw new Error("Delivery mode requires trusted admission and versioned verification");
    await mkdir(workspaceRoot,{mode:0o700,recursive:true});
    const tools=createWorkspaceTools({workspaceRoot,redactOutput:deliveryConfig.redactOutput});
    let rolePolicy=deliveryConfig.rolePolicy;
    if(deliveryConfig.enableAft){
      if(!rolePolicy)throw new Error("AFT requires a pinned native role policy");
      const extraTools=await createAftTools({workspaceRoot,redactOutput:deliveryConfig.redactOutput});
      rolePolicy=Object.freeze({...rolePolicy,extraTools:Object.freeze(extraTools),digest:createHash("sha256").update(JSON.stringify([rolePolicy.digest,"aft-read-only-v1",AFT_VERSION,extraTools.map(t=>t.name)])).digest("hex")});
    }
    if(deliveryConfig.magicContextDatabase){
      if(!rolePolicy)throw new Error("Magic Context requires a pinned native role policy");
      const memory=createProjectMemoryTools({stateDirectory:dir,database:deliveryConfig.magicContextDatabase,redactOutput:deliveryConfig.redactOutput});
      const extraTools=[...(rolePolicy.extraTools??[]),createMagicContextTool({stateDirectory:dir,database:deliveryConfig.magicContextDatabase,redactOutput:deliveryConfig.redactOutput}),memory.get];
      const developerTools=[memory.mutate];
      rolePolicy=Object.freeze({...rolePolicy,extraTools:Object.freeze(extraTools),developerTools:Object.freeze(developerTools),digest:createHash("sha256").update(JSON.stringify([rolePolicy.digest,"magic-context-project-memory-v2",MAGIC_CONTEXT_SOURCE,HEADLESS_MEMORY_VERSION,extraTools.map(t=>t.name),developerTools.map(t=>t.name)])).digest("hex")});
    }
    if(rolePolicy){
      const contextTools=createNativeContextTools({getConversation:(id,context)=>runtime?.harness.conversation(id,context),redactOutput:deliveryConfig.redactOutput});
      const extraTools=[...(rolePolicy.extraTools??[]),...contextTools];
      rolePolicy=Object.freeze({...rolePolicy,extraTools:Object.freeze(extraTools),digest:createHash("sha256").update(JSON.stringify([rolePolicy.digest,"pi-durable-context-v1",extraTools.map(t=>t.name)])).digest("hex")});
    }
    flow=createDeliveryWorkflow({
      ...deliveryConfig,rolePolicy,workspaceRoot,roleTools:tools.roleTools,readOnlyTools:tools.readOnlyTools,
    });
    registry.install(tools.extension);
    registry.install(flow.extension);
  }
  runtime = await openRuntime({
    ...runtimeOptions,registry,
    path: join(dir, "state.sqlite"),
    workspaceRoot,
  });
  let server;
  let closePromise;
  try {
    await clearStaleSocket(socketPath);
    server = createServer({ requestTimeout: 15_000, headersTimeout: 10_000, keepAliveTimeout: 1000 }, async (req, res) => {
      try {
        const url = req.url ?? "";
        if (req.method === "GET" && url === "/health") {
          return send(res, 200, { ready: true, apiVersion: 1, ownerPid: process.pid, deliveryAcceptance: false, deliveryMode: !!flow });
        }
        if(flow&&req.method==="POST"&&url==="/v1/deliveries"){
          const request=await readJson(req);
          if(!request||typeof request!=="object"||Array.isArray(request)||
             Object.keys(request).sort().join(",")!=="contractSha256,id"||
             typeof request.id!=="string"||!ID.test(request.id)||
             typeof request.contractSha256!=="string"||!/^[0-9a-f]{64}$/.test(request.contractSha256))
            throw new RequestError(400,"INVALID_DELIVERY");
          const authorized=await deliveryConfig.authorize(request);
          if(!authorized||authorized.id!==request.id||authorized.contractSha256!==request.contractSha256)
            throw new RequestError(403,"DELIVERY_NOT_AUTHORIZED");
          await flow.admit(runtime.harness,authorized);
          return send(res,202,{admitted:true,...(await observedDelivery(flow,runtime,request.id))});
        }
        const cancelMatch=/^\/v1\/deliveries\/([A-Za-z0-9._-]+)\/cancel$/.exec(url);
        if(flow&&req.method==="POST"&&cancelMatch&&ID.test(cancelMatch[1])){
          const body=await readJson(req);
          if(!body||typeof body!=="object"||Array.isArray(body)||
             Object.keys(body).join(",")!=="contractSha256"||
             typeof body.contractSha256!=="string"||!/^[0-9a-f]{64}$/.test(body.contractSha256))
            throw new RequestError(400,"INVALID_DELIVERY");
          const value=await flow.cancel(runtime.harness,cancelMatch[1],body.contractSha256);
          if(!value)return send(res,404,{code:"UNKNOWN_DELIVERY"});
          return send(res,200,await observedDelivery(flow,runtime,cancelMatch[1]));
        }
        const deliveryMatch=/^\/v1\/deliveries\/([A-Za-z0-9._-]+)$/.exec(url);
        if(flow&&req.method==="GET"&&deliveryMatch&&ID.test(deliveryMatch[1])){
          const value=await observedDelivery(flow,runtime,deliveryMatch[1]);
          return value?send(res,200,value):send(res,404,{code:"UNKNOWN_DELIVERY"});
        }
        if (req.method === "POST" && url === "/v1/missions") {
          if(flow)throw new RequestError(403,"RAW_MISSION_DISABLED");
          const input = await requestBody(req);
          await runtime.admitMission(input);
          return send(res, 202, { admitted: true, ...(await observed(runtime, input.id)) });
        }
        const match = /^\/v1\/missions\/([A-Za-z0-9._-]+)$/.exec(url);
        if (req.method === "GET" && match && ID.test(match[1])) {
          const value = await observed(runtime, match[1]);
          return value ? send(res, 200, value) : send(res, 404, { code: "UNKNOWN_MISSION" });
        }
        return send(res, 404, { code: "UNKNOWN_ROUTE" });
      } catch (error) {
        if (res.destroyed || res.headersSent) return;
        if (error instanceof RequestError) return send(res, error.status, { code: error.code });
        if (error.code === "DELIVERY_IDENTITY_CONFLICT") return send(res,409,{code:"DELIVERY_IDENTITY_CONFLICT"});
        if (error.code === "CONDUCTOR_CAPACITY") return send(res, 429, { code: "CONDUCTOR_CAPACITY", retrySameId: true });
        if (error.message === "Mission ID already bound to different input" || error.message === "Workflow ID already bound to different contract") return send(res, 409, { code: "MISSION_ID_CONFLICT" });
        // Internal errors, model output, and credentials never leave this API.
        return send(res, 500, { code: "RUNTIME_FAILURE", retrySameId: true });
      }
    });
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(socketPath, () => { server.off("error", reject); resolve(); });
    });
    await chmod(socketPath, 0o600);
    runtime.resume();
    return {
      socketPath,
      close() {
        if (!closePromise) closePromise = (async () => {
          // Drain bounded ingress requests before shutting down the sole writer.
          await new Promise((resolve, reject) => {
            server.close(error => error ? reject(error) : resolve());
            server.closeIdleConnections();
          });
          await runtime.close();
        })();
        return closePromise;
      },
    };
  } catch (error) {
    if (server?.listening) await new Promise(resolve => server.close(resolve));
    await runtime.close();
    throw error;
  }
}
