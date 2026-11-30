/** Bounded project memory; mutation is an explicit, developer-only contract effect. */
import {spawn} from "node:child_process";
import {fileURLToPath} from "node:url";
import {defineTool} from "@earendil-works/pi-durable";
import {boundMemoryAuthority} from "./magic-context-tools.mjs";
import {operatorRedact} from "./workspace-tools.mjs";
export const HEADLESS_MEMORY_VERSION="0.46.0-conductor.1";
const worker=fileURLToPath(new URL("./magic-context-memory-worker.mjs",import.meta.url));
const props={ids:{type:"array",minItems:1,maxItems:20,items:{type:"integer",minimum:1}},content:{type:"string",minLength:1,maxLength:3000},category:{type:"string",maxLength:64}};
export async function executeProjectMemory({database,authority,conversationId,args,signal,redactOutput=operatorRedact}){
 const action=args.action;
 if(!["get","write","update"].includes(action)||!Number.isSafeInteger(conversationId)||conversationId<1)throw Error("Invalid memory action");
 if(!authority||!/^git:[0-9a-f]{40,64}$/.test(authority.project))throw Error("Invalid memory project");
 const mutation=action!=="get";
 if(mutation&&authority.allowMutation!==true)throw Error("Project memory mutation not authorized");
 const ids=args.ids??[];
 if(!Array.isArray(ids)||ids.length>20||ids.some(id=>!Number.isSafeInteger(id)||id<1)||new Set(ids).size!==ids.length)throw Error("Invalid memory IDs");
 if((action==="get"&&!ids.length)||(action==="update"&&ids.length!==1)||(action==="write"&&ids.length))throw Error("Invalid memory identity");
 if(mutation&&(typeof args.content!=="string"||!args.content.trim()||args.content.length>3000||await redactOutput(args.content)!==args.content))throw Error("Invalid or sensitive memory content");
 if((action==="write"&&typeof args.category!=="string")||(args.category!==undefined&&(typeof args.category!=="string"||args.category.length>64)))throw Error("Invalid memory category");
 const request={database,project:authority.project,sessionId:"conductor-v2:"+conversationId,allowMutation:mutation,action,...(ids.length?{ids}:{}),...(mutation?{content:args.content}:{}),...(args.category!==undefined?{category:args.category}:{})};
 const result=await new Promise((resolve,reject)=>{
  if(signal?.aborted){reject(Error("Memory action aborted before dispatch"));return;}
  const proc=spawn(process.execPath,[worker],{stdio:["pipe","pipe","ignore"],env:{PATH:"/usr/bin:/bin",LANG:"C.UTF-8"}});
  let output="",failed=false,settled=false;
  const abort=()=>{if(!settled){failed=true;proc.kill("SIGKILL");}};
  const timer=setTimeout(abort,15000);
  signal?.addEventListener("abort",abort,{once:true});
  proc.stdout.setEncoding("utf8");
  proc.stdout.on("data",c=>{output+=c;if(Buffer.byteLength(output)>125000)abort();});
  proc.stdin.on("error",abort);
  const cleanup=()=>{settled=true;clearTimeout(timer);signal?.removeEventListener("abort",abort);};
  proc.once("error",()=>{cleanup();reject(Error("Memory worker unavailable"));});
  proc.once("close",code=>{cleanup();if(failed||code!==0)reject(Error(mutation?"Memory mutation not confirmed; inspect stored state before retry":"Memory retrieval unavailable"));else resolve(output);});
  proc.stdin.end(JSON.stringify(request));
 });
 const r=JSON.parse(result);
 if(r.source!=="magic-context"||r.project!==authority.project||r.action!==action)throw Error("Invalid memory receipt");
 if(action==="get"&&(!Array.isArray(r.rows)||r.rows.length!==ids.length||r.rows.some(x=>!ids.includes(x.id))))throw Error("Invalid memory read receipt");
 if(mutation&&(typeof r.text!=="string"||!r.text.trim()))throw Error("Memory mutation not confirmed; inspect stored state before retry");
 const clean=await redactOutput(JSON.stringify({...r,advisory:true}));
 if(typeof clean!=="string"||Buffer.byteLength(clean)>131072)throw Error("Memory output filter unavailable");
 return clean;
}
export function createProjectMemoryTools({stateDirectory,database,redactOutput=operatorRedact}){
 async function execute(args,api,context){
  const agent=await api.agent(context);
  const authority=await boundMemoryAuthority({stateDirectory,workspace:agent.cwd});
  const text=await executeProjectMemory({database,authority,conversationId:api.conversationId,args,signal:context.abortSignal,redactOutput});
  return {output:[{type:"text",text}]};
 }
 const get=defineTool({name:"ctx_memory_get",description:"Read specific memory IDs in the exact authorized project. Advisory history only.",parameters:{type:"object",properties:{ids:props.ids},required:["ids"],additionalProperties:false},callers:["model"],replay:"safe",executionMode:"sequential",execute:(args,api,ctx)=>execute({...args,action:"get"},api,ctx)});
 const mutate=defineTool({name:"ctx_memory",description:"Authorized developer-only project memory write or update. Explicit contract memory_write authority required. Persist only durable, verified project facts; never secrets or unverified claims. A failed/ambiguous mutation must be inspected before retry.",parameters:{type:"object",properties:{action:{type:"string",enum:["write","update"]},...props},required:["action","content"],additionalProperties:false},callers:["model"],replay:"unsafe",executionMode:"sequential",execute});
 return Object.freeze({get,mutate});
}
