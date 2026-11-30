import {test} from "node:test";
import assert from "node:assert/strict";
import {createNativeContextTools} from "./native-context-tools.mjs";
import {openRuntime} from "./runtime.mjs";
import {createModels} from "@earendil-works/pi-ai/models";
import {BACKGROUND_CONTEXT} from "@earendil-works/chord/context";
import {mkdtemp,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";

test("Native context requests compact via the same conversation; scope and redaction fail closed",async()=>{
 const requests=[];
 const entries=[
  {id:7,conversationId:3,kind:"pi.assistant",model:[{role:"assistant",content:[{type:"text",text:"visible"},{type:"thinking",thinking:"hidden"}]}]},
  {id:8,conversationId:99,kind:"pi.user",model:[{role:"user",content:"foreign"}]},
  {id:9,conversationId:3,kind:"pi.system",model:[{role:"user",content:"system-only"}]},
 ];
 const conversation={id:3,compact:async(i,c)=>{requests.push(i);return 44;},entries:async(q,n)=>({items:entries.filter(e=>(q.minEntryId===undefined||e.id>=q.minEntryId)&&(q.maxEntryId===undefined||e.id<=q.maxEntryId)).slice(0,n)})};
 const [compact,expand]=createNativeContextTools({getConversation:async()=>conversation,redactOutput:async v=>v.replaceAll("visible","redacted")});
 const api={conversationId:3},ctx={};
 assert.equal(compact.replay,"unsafe");
 const response=JSON.parse((await compact.execute({instructions:"Preserve tests"},api,ctx)).output[0].text);
 assert.deepEqual(response,{source:"pi-durable",taskId:44,requested:true,completed:false,placement:"native-turn-boundary"});
 assert.deepEqual(requests,["Preserve tests"]);
 assert.deepEqual(JSON.parse((await expand.execute({},api,ctx)).output[0].text).entries,[{id:7,kind:"pi.assistant"}]);
 const recovered=JSON.parse((await expand.execute({entryId:7},api,ctx)).output[0].text);
 assert.equal(recovered.text,"redacted");assert.equal(recovered.truncated,false);
 await assert.rejects(expand.execute({entryId:8},api,ctx),/not available/);
 await assert.rejects(expand.execute({entryId:9},api,ctx),/not available/);
 await assert.rejects(compact.execute({}, {conversationId:99},ctx),/unavailable/);
});

test("actual Pi Durable context adapter lists and recovers own retained entries", {timeout:20000},async()=>{
 const dir=await mkdtemp(join(tmpdir(),"cv2-native-context-"));
 let runtime;
 try{
  runtime=await openRuntime({path:join(dir,"state.sqlite"),models:createModels()});
  const c=runtime.root;
  // A native write places a retained user entry without invoking a provider.
  const submission=await c.submit({type:"write",entry:{kind:"pi.user",model:[{role:"user",content:"retained fixture",timestamp:Date.now()}]}},BACKGROUND_CONTEXT);
  await submission.wait(BACKGROUND_CONTEXT);
  const [compact,expand]=createNativeContextTools({getConversation:(id,ctx)=>runtime.harness.conversation(id,ctx),redactOutput:async v=>v});
  const api={conversationId:c.id};
  const list=JSON.parse((await expand.execute({},api,BACKGROUND_CONTEXT)).output[0].text);
  assert.ok(list.entries.length>0);
  const text=JSON.parse((await expand.execute({entryId:list.entries[0].id},api,BACKGROUND_CONTEXT)).output[0].text);
  assert.equal(text.text,"retained fixture");
  const requested=JSON.parse((await compact.execute({instructions:"retain fixture"},api,BACKGROUND_CONTEXT)).output[0].text);
  assert.ok(requested.taskId);assert.equal(requested.completed,false);
  const task=await runtime.harness.waitForTask(requested.taskId,BACKGROUND_CONTEXT);
  assert.equal(task.state.status,"terminal");
  // Small input has nothing worth summarizing. Admission and settlement still
  // belong to the native scheduler; old text remains recoverable.
  assert.equal(JSON.parse((await expand.execute({entryId:list.entries[0].id},api,BACKGROUND_CONTEXT)).output[0].text).text,"retained fixture");
 }finally{if(runtime)await runtime.close();await rm(dir,{recursive:true,force:true});}
});
