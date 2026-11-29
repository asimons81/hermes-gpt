import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer,request} from "node:http";
import {mkdtemp,mkdir,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {createModels} from "@earendil-works/pi-ai/models";
import {installGlmPlusProvider} from "./provider-glmplus.mjs";
import {openConductorService} from "./native-service.mjs";
const call=(socketPath,method,path,body)=>new Promise((resolve,reject)=>{
 const b=body===undefined?undefined:JSON.stringify(body);
 const req=request({socketPath,method,path,headers:b===undefined?{}:{"content-type":"application/json","content-length":Buffer.byteLength(b)}},res=>{
  let data="";res.on("data",x=>data+=x);res.on("end",()=>resolve({status:res.statusCode,body:JSON.parse(data)}));
 });req.on("error",reject);req.setTimeout(5000,()=>req.destroy(new Error("timeout")));req.end(b);
});
test("native cancellation fences exact contract, aborts active child, persists across restart and does not replay",{timeout:30000},async()=>{
 const dir=await mkdtemp(join(tmpdir(),"cv2-cancel-"));
 const id="cancel-test",contractSha256="a".repeat(64);
 const input={id,contractSha256,prompt:"fixture",obligations:["verify"]};
 await mkdir(join(dir,"workspace",id),{recursive:true,mode:0o700});
 let started,closed,calls=0;
 const got=new Promise(r=>started=r), ended=new Promise(r=>closed=r);
 const proxy=createServer((req,res)=>{req.resume();req.on("end",()=>{calls++;started();});res.on("close",closed);});
 await new Promise(r=>proxy.listen(0,"127.0.0.1",r));
 const options={stateDirectory:dir,deliveryConfig:{verifierVersion:"cancel-test",authorize:async r=>r.id===id&&r.contractSha256===contractSha256?input:null,verify:async()=>{throw new Error("Canceled task must not verify");}},runtimeOptions:{models:installGlmPlusProvider(createModels(),{baseUrl:"http://127.0.0.1:"+proxy.address().port,apiKey:"fixture"})}};
 let svc;
 try{
  svc=await openConductorService(options);
  const base="/v1/deliveries/"+id;
  const a=await call(svc.socketPath,"POST","/v1/deliveries",{id,contractSha256});
  assert.equal(a.status,202);await got;
  assert.equal((await call(svc.socketPath,"POST",base+"/cancel",{contractSha256:"b".repeat(64)})).status,409);
  assert.equal((await call(svc.socketPath,"GET",base)).body.abortRequested,false);
  const mark=await call(svc.socketPath,"POST",base+"/cancel",{contractSha256});
  assert.equal(mark.status,200);assert.equal(mark.body.taskId,a.body.taskId);
  let result;
  for(let i=0;i<200;i++){
   result=(await call(svc.socketPath,"GET",base)).body;
   if(result.execution==="terminal")break;
   await new Promise(r=>setTimeout(r,20));
  }
  assert.equal(result.execution,"terminal");
  assert.equal(result.outcome,"aborted");
  assert.equal(result.verification,"unverified");
  assert.equal(result.deliveryAcceptance,false);
  await ended;
  const repeat=await call(svc.socketPath,"POST",base+"/cancel",{contractSha256});
  assert.equal(repeat.body.outcome,"aborted");
  await svc.close();svc=await openConductorService(options);
  const retry=await call(svc.socketPath,"POST","/v1/deliveries",{id,contractSha256});
  assert.equal(retry.body.taskId,a.body.taskId);
  assert.equal(retry.body.outcome,"aborted");assert.equal(calls,1);
 }finally{if(svc)await svc.close();proxy.closeAllConnections();await new Promise(r=>proxy.close(r));await rm(dir,{recursive:true,force:true});}
});
