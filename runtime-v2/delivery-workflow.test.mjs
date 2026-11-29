import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {mkdtemp,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {createModels} from "@earendil-works/pi-ai/models";
import {createRegistry} from "@earendil-works/pi-durable";
import {BACKGROUND_CONTEXT as C} from "@earendil-works/chord/context";
import {openRuntime} from "./runtime.mjs";
import {installGlmPlusProvider} from "./provider-glmplus.mjs";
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
 const flow=createDeliveryWorkflow(options);
 let rt;
 async function open(){
  const registry=createRegistry();
  registry.install(flow.extension);
  const models=installGlmPlusProvider(createModels(),{baseUrl:"http://127.0.0.1:"+server.address().port,apiKey:"fixture"});
  rt=await openRuntime({path,models,registry});
  return rt;
 }
 await open();
 return {calls,flow,get runtime(){return rt;},async reopen(){await rt.close();return open();},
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
