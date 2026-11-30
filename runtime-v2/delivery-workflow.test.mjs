import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {mkdtemp,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {createModels} from "@earendil-works/pi-ai/models";
import {createRegistry,defineTool} from "@earendil-works/pi-durable";
import {BACKGROUND_CONTEXT as C} from "@earendil-works/chord/context";
import {openRuntime} from "./runtime.mjs";
import {installGlmPlusProvider} from "./provider-glmplus.mjs";
import {loadSystematicPolicy} from "./systematic-policy.mjs";
import {createDeliveryWorkflow} from "./delivery-workflow.mjs";

const input={id:"delivery-fixture",contractSha256:"a".repeat(64),prompt:"Implement the fixture",obligations:["Test receipt"]};
async function fixture(options){
 const dir=await mkdtemp(join(tmpdir(),"cv2-flow-"));
 const calls=[];
 const server=createServer((req,res)=>{
  let body="";
  req.on("data",c=>body+=c);
  req.on("end",()=>{
   const data=JSON.parse(body);
   calls.push(data);
   res.writeHead(200,{"content-type":"application/json"});
   res.end(JSON.stringify({id:"msg_"+calls.length,type:"message",role:"assistant",model:data.model,
    content:[{type:"text",text:"Fixture response "+calls.length}],stop_reason:"end_turn",stop_sequence:null,
    usage:{input_tokens:10,output_tokens:5}}));
  });
 });
 await new Promise(r=>server.listen(0,"127.0.0.1",r));
 const path=join(dir,"state.sqlite");
 let flow=createDeliveryWorkflow(options);
 let rt;
 async function open(){
  const registry=createRegistry();
  registry.install(flow.extension);
  const models=installGlmPlusProvider(createModels(),{baseUrl:"http://127.0.0.1:"+server.address().port,apiKey:"fixture"});
  rt=await openRuntime({path,models,registry});
  return rt;
 }
 await open();
 return {calls,get flow(){return flow;},get runtime(){return rt;},async reopen(nextOptions){await rt.close();if(nextOptions)flow=createDeliveryWorkflow(nextOptions);return open();},
  async close(){await rt.close();await new Promise(r=>server.close(r));await rm(dir,{recursive:true,force:true});}};
}

test("native workflow executes three distinct stages, then trusted verifier accepts; duplicate is idempotent", {timeout:30000},async()=>{
 const f=await fixture({verify:async({input,stages})=>{
  assert.deepEqual(stages.map(s=>s.role),["planner","developer","reviewer"]);
  assert.equal(new Set(stages.map(s=>s.conversationId)).size,3);
  return {accepted:true,contractSha256:input.contractSha256,evidence:["fixture:verified"]};
 }});
 try{
  const id=await f.flow.admit(f.runtime.harness,input,C);
  assert.equal(await f.flow.admit(f.runtime.harness,input,C),id);
  const done=await f.runtime.harness.waitForTask(id,C);
  assert.equal(done.state.outcome.status,"completed");
  assert.equal(done.state.outcome.result.accepted,true);
  assert.equal(f.calls.length,3);
  await f.reopen();
  assert.equal(await f.flow.admit(f.runtime.harness,input,C),id);
  const observed=await f.flow.observe(f.runtime.harness,input.id,C);
  assert.equal(observed.task.state.outcome.result.accepted,true);
  assert.equal(f.calls.length,3);
  await assert.rejects(f.flow.admit(f.runtime.harness,{...input,prompt:"different"},C),/bound to different/);
 }finally{await f.close();}
});
test("model completion cannot substitute for independent verification", {timeout:30000},async()=>{
 const f=await fixture({});
 try{
  const id=await f.flow.admit(f.runtime.harness,input,C);
  const done=await f.runtime.harness.waitForTask(id,C);
  assert.equal(done.state.outcome.status,"failed");
  assert.equal(done.state.outcome.result.accepted,false);
  assert.equal(done.state.outcome.result.reason,"VERIFIER_UNAVAILABLE");
  assert.equal(f.calls.length,3);
 }finally{await f.close();}
});
test("negative verification triggers bounded developer/reviewer rework, then explicit failure", {timeout:30000},async()=>{
 const f=await fixture({maxRounds:2,verify:async({input})=>({accepted:false,contractSha256:input.contractSha256,evidence:["fixture:failed"],reason:"Missing evidence"})});
 try{
  const id=await f.flow.admit(f.runtime.harness,input,C);
  const done=await f.runtime.harness.waitForTask(id,C);
  assert.equal(done.state.outcome.status,"failed");
  assert.equal(done.state.outcome.result.reason,"REWORK_LIMIT");
  assert.deepEqual(done.state.outcome.result.stages.map(s=>s.role),["planner","developer","reviewer","developer","reviewer"]);
  assert.equal(f.calls.length,5);
 }finally{await f.close();}
});

test("pinned Systematic guidance is delivered with role-isolated native reference tools", {timeout:30000},async()=>{
 const rolePolicy=loadSystematicPolicy();
 const f=await fixture({rolePolicy,verify:async({input,stages})=>{
  assert.equal(stages.length,3);
  for(const s of stages)assert.equal(s.systematicPolicySha256,rolePolicy.digest);
  return {accepted:true,contractSha256:input.contractSha256,evidence:["fixture:policy"]};
 }});
 try{
  const id=await f.flow.admit(f.runtime.harness,input,C);
  const done=await f.runtime.harness.waitForTask(id,C);
  assert.equal(done.state.outcome.status,"completed");
  assert.equal(f.calls.length,3);
  for(const [i,role,skill] of [[0,"planner","ce-plan"],[1,"developer","ce-work"],[2,"reviewer","ce-review"]]){
   const body=f.calls[i];
   assert.ok(JSON.stringify(body.system).includes("Skill "+skill));
   assert.ok(JSON.stringify(body.system).includes("Authoritative role constraints"));
   assert.deepEqual(body.tools.map(t=>t.name).filter(n=>n.startsWith("systematic_")),["systematic_"+role+"_reference"]);
  }
 }finally{await f.close();}
});

test("policy upgrade preserves existing legacy delivery identity and enables guidance only on new admissions", {timeout:30000},async()=>{
 const verify=async({input})=>({accepted:true,contractSha256:input.contractSha256,evidence:["fixture:verified"]});
 const f=await fixture({verify});
 try{
  const id=await f.flow.admit(f.runtime.harness,input,C);
  const done=await f.runtime.harness.waitForTask(id,C);
  assert.equal(done.state.outcome.status,"completed");
  const rolePolicy=loadSystematicPolicy();
  await f.reopen({verify,rolePolicy});
  assert.equal(await f.flow.admit(f.runtime.harness,input,C),id);
  assert.equal(f.calls.length,3);
  await assert.rejects(f.flow.admit(f.runtime.harness,{...input,prompt:"different"},C),/bound to different/);
  const next=await f.flow.admit(f.runtime.harness,{...input,id:"delivery-upgrade-fixture"},C);
  const updated=await f.runtime.harness.waitForTask(next,C);
  assert.equal(updated.state.outcome.status,"completed");
  assert.equal(f.calls.length,6);
  assert.ok(updated.state.outcome.result.stages.every(s=>s.systematicPolicySha256===rolePolicy.digest));
 }finally{await f.close();}
});

test("successive policy upgrade preserves exact required-skill task; new mutation tool is developer-only", {timeout:30000},async()=>{
 const policy=loadSystematicPolicy();
 const verify=async({input})=>({accepted:true,contractSha256:input.contractSha256,evidence:["fixture:verified"]});
 const f=await fixture({rolePolicy:policy,verify});
 try{
  const required={...input,requiredSkills:["ce-plan","ce-work","ce-review"]};
  const id=await f.flow.admit(f.runtime.harness,required,C);
  await f.runtime.harness.waitForTask(id,C);
  const tool=defineTool({name:"ctx_memory",description:"Fixture memory mutation",parameters:{type:"object",properties:{},additionalProperties:false},callers:["model"],replay:"unsafe",executionMode:"sequential",execute:async()=>({output:[]})});
  const updated={...policy,digest:"b".repeat(64),developerTools:[tool]};
  await f.reopen({verify,rolePolicy:updated});
  assert.equal(await f.flow.admit(f.runtime.harness,required,C),id);
  assert.equal(f.calls.length,3);
  await assert.rejects(f.flow.admit(f.runtime.harness,{...required,memoryWrite:true},C),/bound to different/);
  await assert.rejects(f.flow.admit(f.runtime.harness,{...required,id:"read-only-memory",mode:"read_only",memoryWrite:true},C),/Invalid project memory authority/);
  const next=await f.flow.admit(f.runtime.harness,{...required,id:"memory-fixture",memoryWrite:true},C);
  assert.equal((await f.runtime.harness.waitForTask(next,C)).state.outcome.status,"completed");
  assert.deepEqual(f.calls.slice(3).map(c=>c.tools.some(t=>t.name==="ctx_memory")),[false,true,false]);
  const without=await f.flow.admit(f.runtime.harness,{...required,id:"no-memory-fixture"},C);
  assert.equal((await f.runtime.harness.waitForTask(without,C)).state.outcome.status,"completed");
  assert.deepEqual(f.calls.slice(6).map(c=>c.tools.some(t=>t.name==="ctx_memory")),[false,false,false]);
 }finally{await f.close();}
});

test("required native skills bind actual stage policy, unknown or missing policy fails closed", {timeout:30000},async()=>{
 const rolePolicy=loadSystematicPolicy();
 const verify=async({input,stages})=>{
  assert.deepEqual(input.requiredSkills,["ce-plan","ce-work","ce-review"]);
  assert.deepEqual(stages.map(s=>s.systematicSkill),input.requiredSkills);
  assert.ok(stages.every(s=>s.systematicAssetsSha256===rolePolicy.assetsDigest));
  return {accepted:true,contractSha256:input.contractSha256,evidence:["fixture:required-skills"]};
 };
 const f=await fixture({rolePolicy,verify});
 try{
  const required={...input,requiredSkills:["ce-plan","ce-work","ce-review"]};
  const id=await f.flow.admit(f.runtime.harness,required,C);
  const done=await f.runtime.harness.waitForTask(id,C);
  assert.equal(done.state.outcome.status,"completed");
  await assert.rejects(f.flow.admit(f.runtime.harness,{...input,requiredSkills:["unknown"]},C),/Unsupported required native skill/);
  await assert.rejects(f.flow.admit(f.runtime.harness,{...input,requiredSkills:["ce-plan"]},C),/bound to different/);
 }finally{await f.close();}
 const noPolicy=await fixture({verify});
 try{await assert.rejects(noPolicy.flow.admit(noPolicy.runtime.harness,{...input,requiredSkills:["ce-plan"]},C),/Required native skill policy unavailable/);}finally{await noPolicy.close();}
});
