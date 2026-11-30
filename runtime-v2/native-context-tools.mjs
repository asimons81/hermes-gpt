/** Native context operations. Pi Durable alone owns transcript and compaction.
 * No tag database, alternate context renderer, or legacy agent is started.
 */
import {defineTool} from "@earendil-works/pi-durable";
import {operatorRedact} from "./workspace-tools.mjs";

export function createNativeContextTools({getConversation,redactOutput=operatorRedact}){
 if(typeof getConversation!=="function")throw Error("Native conversation resolver required");
 async function own(api,context){
  const c=await getConversation(api.conversationId,context);
  if(!c||c.id!==api.conversationId)throw Error("Native conversation unavailable");
  return c;
 }
 const compact=defineTool({
  name:"ctx_compact",
  description:"Request Pi Durable's native background context compaction for this conversation only. Give instructions describing facts, constraints, and evidence that must be preserved. This does not selectively delete tags or erase history; completion occurs at a native turn boundary.",
  parameters:{type:"object",properties:{instructions:{type:"string",maxLength:2000}},additionalProperties:false},
  callers:["model"],replay:"unsafe",executionMode:"sequential",
  async execute(args,api,context){
   const c=await own(api,context);
   const instruction=args.instructions??"Preserve user constraints, current plan, verified evidence, unresolved obligations, and tool errors.";
   if(typeof instruction!=="string"||instruction.length>2000)throw Error("Invalid compaction instructions");
   if(context.abortSignal?.aborted)throw Error("Compaction request aborted");
   const taskId=await c.compact(instruction,context);
   return {output:[{type:"text",text:JSON.stringify({source:"pi-durable",taskId,requested:true,completed:false,placement:"native-turn-boundary"})}]};
  }
 });
 const expand=defineTool({
  name:"ctx_expand",
  description:"Recover retained text from your own Pi Durable conversation only. Omit entryId to list up to 20 recent message entry IDs. Supply one ID to recover its bounded, redacted text. Never accesses another conversation, system prompts, hidden reasoning, or external sessions.",
  parameters:{type:"object",properties:{entryId:{type:"integer",minimum:1}},additionalProperties:false},
  callers:["model"],replay:"safe",executionMode:"sequential",
  async execute(args,api,context){
   const c=await own(api,context);
   const id=args.entryId;
   if(id!==undefined&&(!Number.isSafeInteger(id)||id<1))throw Error("Invalid native entry ID");
   const page=await c.entries(id===undefined?{}:{minEntryId:id,maxEntryId:id},id===undefined?20:1,undefined,context);
   const entries=page.items.filter(e=>e.conversationId===api.conversationId&&["pi.user","pi.assistant","pi.tool-result"].includes(e.kind));
   if(id===undefined)return {output:[{type:"text",text:JSON.stringify({source:"pi-durable",entries:entries.map(e=>({id:e.id,kind:e.kind}))})}]};
   const e=entries.find(x=>x.id===id);
   if(!e)throw Error("Native entry not available in this conversation");
   const parts=[];
   for(const m of e.model??[]){
    if(!["user","assistant","toolResult"].includes(m.role))continue;
    if(typeof m.content==="string")parts.push(m.content);
    else for(const b of m.content??[])if(b.type==="text"&&typeof b.text==="string")parts.push(b.text);
   }
   const full=parts.join("\n"),bounded=full.slice(0,16000);
   const clean=await redactOutput(bounded);
   if(typeof clean!=="string"||Buffer.byteLength(clean)>131072)throw Error("Context output filter unavailable");
   return {output:[{type:"text",text:JSON.stringify({source:"pi-durable",entryId:id,truncated:bounded.length<full.length,text:clean})}]};
  }
 });
 return Object.freeze([compact,expand]);
}
