/** End-to-end fixture: real native tasks, tool calls, namespace-isolated
 * repository modification and independent executable evidence. The model
 * responses are deterministic fixtures; live GLMPlus is tested separately. */
import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {mkdtemp,mkdir,writeFile,readFile,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {createHash} from "node:crypto";
import {createModels} from "@earendil-works/pi-ai/models";
import {createRegistry} from "@earendil-works/pi-durable";
import {BACKGROUND_CONTEXT as C} from "@earendil-works/chord/context";
import {openRuntime} from "./runtime.mjs";
import {installGlmPlusProvider} from "./provider-glmplus.mjs";
import {createDeliveryWorkflow} from "./delivery-workflow.mjs";
import {createWorkspaceTools,runSandboxed} from "./workspace-tools.mjs";

test("native delivery modifies a real isolated repository and verifies executable evidence", {timeout:45000},async()=>{
 const dir=await mkdtemp(join(tmpdir(),"cv2-e2e-"));
 const root=join(dir,"workspaces");
 const id="fixture-delivery";
 const workspace=join(root,id);
 await mkdir(root,{mode:0o700});await mkdir(workspace,{mode:0o700});
 await writeFile(join(workspace,"math.mjs"),"export const add=(a,b)=>a-b;\n");
 const calls=[];
 let failure;
 const server=createServer((req,res)=>{
  let body="";req.on("data",c=>body+=c);
  req.on("end",()=>{
   try{
    const data=JSON.parse(body), offered=(data.tools??[]).map(t=>t.name);
    const messages=JSON.stringify(data.messages);
    const role=messages.includes('\\\"role\\\":\\\"developer\\\"')?"developer":
      messages.includes('\\\"role\\\":\\\"reviewer\\\"')?"reviewer":"planner";
    const isDev=offered.includes("workspace_develop");
    const hasResult=messages.includes('"type":"tool_result"');
    calls.push({offered,isDev,hasResult});
    let content,stop="end_turn";
    if(isDev&&!hasResult){
      content=[{type:"tool_use",id:"toolu_dev",name:"workspace_develop",input:{command:"printf 'export const add=(a,b)=>a+b;\\n' > math.mjs"}}];
      stop="tool_use";
    }else if(isDev){
      assert.ok(messages.includes("exitCode"), "developer tool result must contain real execution receipt");
      assert.ok(!messages.includes("content.filter is not a function"));
      content=[{type:"text",text:"Implementation executed."}];
    }else{
      assert.deepEqual(offered,["workspace_inspect"]);
      content=[{type:"text",text:"Fixture plan or independent review."}];
    }
    res.writeHead(200,{"content-type":"application/json"});
    res.end(JSON.stringify({id:"msg_"+calls.length,type:"message",role:"assistant",model:data.model,
     content,stop_reason:stop,stop_sequence:null,usage:{input_tokens:10,output_tokens:5}}));
   }catch(error){failure=error;res.writeHead(500);res.end("fixture error");}
  });
 });
 await new Promise(r=>server.listen(0,"127.0.0.1",r));
 const input={id,contractSha256:"b".repeat(64),prompt:"Repair the addition function",obligations:["add(2,3) must equal 5","add(-4,2) must equal -2"]};
 const tools=createWorkspaceTools({workspaceRoot:root});
 const flow=createDeliveryWorkflow({workspaceRoot:root,roleTools:tools.roleTools,
   verifierVersion:"arithmetic-fixture-v1",maxRounds:1,
   verify:async({input,stages})=>{
    assert.equal(stages.length,3);
    const result=await runSandboxed({root,workspace:input.workspace,command:
      "node --input-type=module -e 'import {add} from \"./math.mjs\"; if(add(2,3)!==5||add(-4,2)!==-2)process.exit(1)' && sha256sum math.mjs"});
    return {accepted:result.exitCode===0,contractSha256:input.contractSha256,
      evidence:["fixture-executable:"+createHash("sha256").update(JSON.stringify(result)).digest("hex")]};
   }});
 const registry=createRegistry();registry.install(tools.extension);registry.install(flow.extension);
 const models=installGlmPlusProvider(createModels(),{baseUrl:"http://127.0.0.1:"+server.address().port,apiKey:"fixture"});
 let rt;
 try{
  rt=await openRuntime({path:join(dir,"state.sqlite"),workspaceRoot:root,models,registry});
  const taskId=await flow.admit(rt.harness,input,C);
  const done=await rt.harness.waitForTask(taskId,C);
  if(failure)throw failure;
  assert.equal(done.state.outcome.status,"completed",JSON.stringify(done.state.outcome));
  assert.equal(done.state.outcome.result.accepted,true);
  assert.equal(await readFile(join(workspace,"math.mjs"),"utf8"),"export const add=(a,b)=>a+b;\n");
  assert.equal(calls.filter(c=>c.isDev).length,2);
  assert.equal(calls.filter(c=>!c.isDev).length,2);
  assert.equal(calls.filter(c=>c.isDev&&c.hasResult).length,1);
 }finally{
  if(rt)await rt.close();
  server.closeAllConnections();
  await new Promise(r=>server.close(r));
  await rm(dir,{recursive:true,force:true});
 }
});
