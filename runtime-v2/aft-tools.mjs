/** Native read-only AFT tools. The upstream bridge owns its transport.
 * Pi Durable remains the only execution/replay authority; each call ends its
 * sandboxed AFT child, with no persistent cross-mission cache or shell surface.
 */
import {BinaryBridge} from "@cortexkit/aft-bridge";
import {fileURLToPath} from "node:url";
import {realpath,lstat} from "node:fs/promises";
import {join} from "node:path";
import {defineTool} from "@earendil-works/pi-durable";
import {trustedWorkspace,operatorRedact} from "./workspace-tools.mjs";

const launcher=fileURLToPath(new URL("./aft-sandbox.sh",import.meta.url));
const binary=fileURLToPath(new URL("./node_modules/@cortexkit/aft-linux-x64/bin/aft",import.meta.url));
export const AFT_VERSION="0.68.1";
const bounded=(v,n)=>typeof v==="string"&&v.length>0&&v.length<=n;
async function safePath(workspace,path){
 if(path===".")return ".";
 if(!bounded(path,1024)||path.includes("\\")||path.includes(":")||path.split("/").some(p=>!p||p==="."||p===".."))throw new Error("Invalid AFT workspace-relative target");
 const full=join(workspace,path),st=await lstat(full);
 if(await realpath(full)!==full||st.isSymbolicLink()||(!st.isFile()&&!st.isDirectory()))throw new Error("Unsafe AFT target");
 return path;
}
export async function runAftRead({workspaceRoot,workspace,operation,args,signal,redactOutput=operatorRedact}){
 const cwd=await trustedWorkspace(workspaceRoot,workspace);
 if(signal?.aborted)throw new Error("AFT request aborted");
 let params;
 if(operation==="outline")params={target:await safePath(cwd,args.target),...(args.files===true?{files:true}:{})};
 else if(operation==="zoom"){
  if(!Array.isArray(args.batch)||args.batch.length<1||args.batch.length>8)throw new Error("Invalid AFT zoom batch");
  params={batch:await Promise.all(args.batch.map(async item=>{
   if(!bounded(item.symbols,512))throw new Error("Invalid AFT symbol");
   return {target:await safePath(cwd,item.target),symbols:item.symbols};
  }))};
 }else if(operation==="semantic_search"){
  if(!bounded(args.pattern,512)||!Number.isInteger(args.topK??10)||(args.topK??10)<1||(args.topK??10)>20)throw new Error("Invalid AFT search");
  // Lexical/regex lane does not need a network embedding service.
  params={pattern:args.pattern,topK:args.topK??10};
 }else throw new Error("Unsupported AFT operation");
 const bridge=new BinaryBridge(launcher,cwd,{timeoutMs:20000,minVersion:AFT_VERSION,maxRestarts:0},{harness:"runner",project_root:"/workspace"});
 try{
  const reply=await bridge.toolCall("conductor-v2",operation,params,{signal});
  const raw=typeof reply.text==="string"?reply.text:"AFT returned no text";
  const text=await redactOutput(raw.slice(0,64000));
  if(typeof text!=="string"||Buffer.byteLength(text)>131072)throw new Error("AFT output filter failed");
  return {text,truncated:raw.length>64000,ok:reply.success===true};
 }finally{await bridge.shutdown();}
}
export async function createAftTools({workspaceRoot,redactOutput=operatorRedact}){
 const st=await lstat(binary);
 if(!st.isFile()||st.isSymbolicLink()||!(st.mode&0o111))throw new Error("Pinned AFT binary unavailable");
 const schemas={
  outline:{name:"aft_outline",description:"Structural code outline inside the isolated workspace.",properties:{target:{type:"string"},files:{type:"boolean"}},required:["target"]},
  zoom:{name:"aft_zoom",description:"Inspect named source symbols or document headings inside the isolated workspace.",properties:{batch:{type:"array",minItems:1,maxItems:8,items:{type:"object",properties:{target:{type:"string"},symbols:{type:"string"}},required:["target","symbols"],additionalProperties:false}}},required:["batch"]},
  semantic_search:{name:"aft_search",description:"AFT ranked lexical/regex code search in the isolated workspace; no external embeddings or network.",properties:{pattern:{type:"string"},topK:{type:"integer",minimum:1,maximum:20}},required:["pattern"]}
 };
 return Object.entries(schemas).map(([operation,s])=>defineTool({name:s.name,description:s.description,
  parameters:{type:"object",properties:s.properties,required:s.required,additionalProperties:false},
  callers:["model"],replay:"safe",executionMode:"sequential",async execute(args,api,context){
   const agent=await api.agent(context);
   const result=await runAftRead({workspaceRoot,workspace:agent.cwd,operation,args,signal:context.abortSignal,redactOutput});
   return {output:[{type:"text",text:JSON.stringify(result)}],isError:!result.ok};
  }}));
}
