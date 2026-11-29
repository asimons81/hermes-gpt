import { test } from "node:test";
import assert from "node:assert/strict";
import {createServer,request} from "node:http";
import {spawn} from "node:child_process";
import {once} from "node:events";
import {mkdtemp,mkdir,readFile,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const call=(socketPath,method,path,body)=>new Promise((resolve,reject)=>{
 const b=body===undefined?undefined:JSON.stringify(body);
 const req=request({socketPath,method,path,headers:b===undefined?{}:{"content-type":"application/json","content-length":Buffer.byteLength(b)}},res=>{
  let data="";res.on("data",x=>data+=x);res.on("end",()=>{try{resolve({status:res.statusCode,body:JSON.parse(data)});}catch(e){reject(e);}});
 });req.on("error",reject);req.setTimeout(5000,()=>req.destroy(new Error("timeout")));req.end(b);
});
async function until(fn, ms=10000){
 const deadline=Date.now()+ms;
 do{const value=await fn();if(value)return value;await sleep(30);}while(Date.now()<deadline);
 throw new Error("fault fixture deadline");
}
test("SIGKILL during mutating delivery tool leaves no surviving mutation, no duplicate admission or false acceptance",{timeout:45000},async()=>{
 const dir=await mkdtemp(join(tmpdir(),"cv2-delivery-kill-")), id="crash-delivery", contractSha256="a".repeat(64);
 const ws=join(dir,"workspace",id), sock=join(dir,"runtime.sock");
 await mkdir(ws,{recursive:true,mode:0o700});
 let count=0, offered=false;
 const proxy=createServer((req,res)=>{
  let body="";req.on("data",c=>body+=c);req.on("end",()=>{
   const d=JSON.parse(body);
   const developer=(d.tools??[]).some(t=>t.name==="workspace_develop");
   const tool=developer&&!offered;
   if(tool)offered=true;
   const content=tool?[{type:"tool_use",id:"toolu_fault",name:"workspace_develop",input:{command:"printf X >> attempt.txt; sleep 3; printf done > finished.txt",timeoutMs:30000}}]:[{type:"text",text:"Fixture role response"}];
   res.writeHead(200,{"content-type":"application/json"});
   res.end(JSON.stringify({id:"msg_"+(++count),type:"message",role:"assistant",model:d.model,content,stop_reason:tool?"tool_use":"end_turn",stop_sequence:null,usage:{input_tokens:10,output_tokens:5}}));
  });
 });
 await new Promise(r=>proxy.listen(0,"127.0.0.1",r));
 const script=`
  import {createModels} from "@earendil-works/pi-ai/models";
  import {installGlmPlusProvider} from "./provider-glmplus.mjs";
  import {openConductorService} from "./native-service.mjs";
  const input=${JSON.stringify({id,contractSha256,prompt:"fixture",obligations:["independent verification"]})};
  const models=installGlmPlusProvider(createModels(),{baseUrl:${JSON.stringify("http://127.0.0.1:"+proxy.address().port)},apiKey:"fixture"});
  const service=await openConductorService({stateDirectory:${JSON.stringify(dir)},runtimeOptions:{models},deliveryConfig:{
    verifierVersion:"kill-test-v1",maxRounds:1,stageTimeoutMs:30000,
    authorize:async r=>r.id===input.id&&r.contractSha256===input.contractSha256?input:null,
    verify:async({input})=>({accepted:false,contractSha256:input.contractSha256,evidence:["fixture:incomplete"]})
  }});
  console.log("READY");
 `;
 let child;
 async function start(){
  child=spawn(process.execPath,["--input-type=module","-e",script],{cwd:new URL(".",import.meta.url),stdio:["ignore","pipe","inherit"]});
  let stdout="";child.stdout.setEncoding("utf8");child.stdout.on("data",c=>stdout+=c);
  await until(()=>{if(child.exitCode!==null||child.signalCode!==null)throw new Error("service exited");return stdout.includes("READY");});
 }
 async function kill(){
  if(!child||child.exitCode!==null||child.signalCode!==null)return;
  const exited=once(child,"exit");child.kill("SIGKILL");const [code,signal]=await exited;assert.equal(code,null);assert.equal(signal,"SIGKILL");
 }
 try{
  await start();
  const first=await call(sock,"POST","/v1/deliveries",{id,contractSha256});assert.equal(first.status,202);
  await until(async()=>{try{return await readFile(join(ws,"attempt.txt"),"utf8")==="X";}catch{return false;}});
  await kill();
  await start();
  const retry=await call(sock,"POST","/v1/deliveries",{id,contractSha256});
  assert.equal(retry.status,202);assert.equal(retry.body.taskId,first.body.taskId);
  const result=await until(async()=>{const r=await call(sock,"GET","/v1/deliveries/"+id);return r.body.execution==="terminal"?r.body:null;},20000);
  assert.equal(result.deliveryAcceptance,false);assert.equal(result.verification,"unverified");
  assert.notEqual(result.outcome,"completed");
  assert.equal(await readFile(join(ws,"attempt.txt"),"utf8"),"X","unsafe tool must not be replayed");
  await sleep(3500); // Wait beyond the original tool deadline to detect surviving children.
  await assert.rejects(readFile(join(ws,"finished.txt")),e=>e.code==="ENOENT");
 }finally{await kill();proxy.closeAllConnections();await new Promise(r=>proxy.close(r));await rm(dir,{recursive:true,force:true});}
});
