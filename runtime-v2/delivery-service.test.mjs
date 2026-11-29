import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer,request} from "node:http";
import {mkdtemp,mkdir,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {createModels} from "@earendil-works/pi-ai/models";
import {installGlmPlusProvider} from "./provider-glmplus.mjs";
import {openConductorService} from "./native-service.mjs";

function call(socketPath,method,path,body){
 return new Promise((resolve,reject)=>{
  const payload=body===undefined?undefined:JSON.stringify(body);
  const req=request({socketPath,method,path,headers:payload===undefined?{}:{"content-type":"application/json","content-length":Buffer.byteLength(payload)}},res=>{
   let raw="";res.on("data",chunk=>raw+=chunk);res.on("end",()=>{try{resolve({status:res.statusCode,body:JSON.parse(raw)});}catch(e){reject(e);}});res.on("error",reject);
  });req.on("error",reject);req.setTimeout(5000,()=>req.destroy(new Error("request timeout")));req.end(payload);
 });
}
test("delivery ingress requires authorized digest, rejects raw prompts, and never claims shipment", {timeout:30000},async()=>{
 const dir=await mkdtemp(join(tmpdir(),"cv2-delivery-api-"));
 const id="delivery-api-fixture",contractSha256="c".repeat(64);
 const input={id,contractSha256,prompt:"Fixture workflow",obligations:["independent evidence"]};
 const root=join(dir,"workspace");
 await mkdir(root,{mode:0o700});await mkdir(join(root,id),{mode:0o700});
 let calls=0;
 const proxy=createServer((req,res)=>{
  let raw="";req.on("data",c=>raw+=c);req.on("end",()=>{
   const data=JSON.parse(raw);
   res.writeHead(200,{"content-type":"application/json"});
   res.end(JSON.stringify({id:"msg_"+(++calls),type:"message",role:"assistant",model:data.model,content:[{type:"text",text:"Fixture reply"}],stop_reason:"end_turn",stop_sequence:null,usage:{input_tokens:10,output_tokens:5}}));
  });
 });
 await new Promise(r=>proxy.listen(0,"127.0.0.1",r));
 const models=()=>installGlmPlusProvider(createModels(),{baseUrl:"http://127.0.0.1:"+proxy.address().port,apiKey:"fixture"});
 const config={verifierVersion:"delivery-api-fixture-v1",
  authorize:async request=>request.id===id&&request.contractSha256===contractSha256?input:null,
  verify:async({input})=>({accepted:true,contractSha256:input.contractSha256,evidence:["fixture:verified"]})};
 let svc;
 try{
  svc=await openConductorService({stateDirectory:dir,runtimeOptions:{models:models()},deliveryConfig:config});
  const path=svc.socketPath;
  assert.equal((await call(path,"GET","/health")).body.deliveryMode,true);
  assert.equal((await call(path,"POST","/v1/missions",{id,prompt:"bypass",obligations:["x"]})).status,403);
  assert.equal((await call(path,"POST","/v1/deliveries",{id,contractSha256:"d".repeat(64)})).status,403);
  assert.equal((await call(path,"POST","/v1/deliveries",{id,contractSha256,prompt:"override"})).status,400);
  const a=await call(path,"POST","/v1/deliveries",{id,contractSha256});
  assert.equal(a.status,202);
  assert.ok(a.body.taskId);
  assert.equal(a.body.deliveryAcceptance,false);
  const b=await call(path,"POST","/v1/deliveries",{id,contractSha256});
  assert.equal(b.body.taskId,a.body.taskId);
  const until=Date.now()+10000;
  let observed;
  do{
   observed=await call(path,"GET","/v1/deliveries/"+id);
   if(observed.body.execution==="terminal")break;
   await new Promise(r=>setTimeout(r,30));
  }while(Date.now()<until);
  assert.equal(observed.body.verification,"verified",JSON.stringify(observed.body));
  assert.equal(observed.body.outcome,"completed");
  assert.equal(observed.body.deliveryAcceptance,false);
  assert.equal(calls,3);
  const terminalCancel=await call(path,"POST","/v1/deliveries/"+id+"/cancel",{contractSha256});
  assert.equal(terminalCancel.status,200);
  assert.equal(terminalCancel.body.outcome,"completed");
  assert.equal(terminalCancel.body.verification,"verified");
  assert.equal(terminalCancel.body.abortRequested,false);

  await svc.close();
  svc=await openConductorService({stateDirectory:dir,runtimeOptions:{models:models()},deliveryConfig:config});
  const reopened=await call(svc.socketPath,"GET","/v1/deliveries/"+id);
  assert.equal(reopened.body.taskId,a.body.taskId);
  assert.equal(reopened.body.verification,"verified");
  assert.equal(reopened.body.deliveryAcceptance,false);
 }finally{
  if(svc)await svc.close();
  proxy.closeAllConnections();await new Promise(r=>proxy.close(r));
  await rm(dir,{recursive:true,force:true});
 }
});
