import { test } from "node:test";
import assert from "node:assert/strict";
import { request } from "node:http";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, stat, mkdir, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createModels } from "@earendil-works/pi-ai/models";
import { openConductorService } from "./native-service.mjs";

const input = { id:"service-mission", prompt:"Fixture mission", obligations:["test receipt"] };
const open = dir => openConductorService({stateDirectory:dir,runtimeOptions:{models:createModels()}});
function call(socketPath, method, path, body) {
  return new Promise((resolve,reject)=>{
    const payload = body === undefined ? undefined : JSON.stringify(body);
    const req = request({socketPath,method,path,headers:payload===undefined?{}:{
      "content-type":"application/json","content-length":Buffer.byteLength(payload),
    }},res=>{
      let text="";
      res.setEncoding("utf8");
      res.on("data",s=>text+=s);
      res.on("end",()=>{try{resolve({status:res.statusCode,body:JSON.parse(text)});}catch(e){reject(e);}});
      res.on("error",reject);
    });
    req.setTimeout(5000,()=>req.destroy(new Error("fixture request timed out")));
    req.on("error",reject);
    req.end(payload);
  });
}
test("Unix ingress is private; native admission is idempotent across service restart", {timeout:30000},async()=>{
  const dir=await mkdtemp(join(tmpdir(),"cv2-svc-"));
  let svc;
  try {
    svc=await open(dir);
    assert.equal((await stat(svc.socketPath)).mode & 0o777,0o600);
    assert.equal((await call(svc.socketPath,"GET","/health")).body.ready,true);
    const a=await call(svc.socketPath,"POST","/v1/missions",input);
    assert.equal(a.status,202);
    assert.ok(a.body.submissionId);
    assert.ok(a.body.conversationId);
    assert.equal(a.body.acceptance,"unverified");
    assert.equal(a.body.admitted,true);
    const duplicate=await call(svc.socketPath,"POST","/v1/missions",input);
    assert.equal(duplicate.body.submissionId,a.body.submissionId);
    const conflict=await call(svc.socketPath,"POST","/v1/missions",{...input,prompt:"different"});
    assert.equal(conflict.status,409);
    const invalid=await call(svc.socketPath,"POST","/v1/missions",{...input,id:"../../bad"});
    assert.equal(invalid.status,400);
    const forged=await call(svc.socketPath,"POST","/v1/missions",{...input,acceptance:"verified"});
    assert.equal(forged.status,400);
    assert.equal((await call(svc.socketPath,"GET","/v1/missions/missing-id")).status,404);
    await assert.rejects(open(dir),/owned by live pid/);
    await svc.close();
    svc=await open(dir);
    const after=await call(svc.socketPath,"GET","/v1/missions/"+input.id);
    assert.equal(after.status,200);
    assert.equal(after.body.submissionId,a.body.submissionId);
    assert.equal(after.body.acceptance,"unverified");
    const retry=await call(svc.socketPath,"POST","/v1/missions",input);
    assert.equal(retry.body.submissionId,a.body.submissionId);
  } finally {if(svc) await svc.close();await rm(dir,{recursive:true,force:true});}
});
test("service refuses a nonprivate state directory and never replaces a regular file",{timeout:30000},async()=>{
  const dir=await mkdtemp(join(tmpdir(),"cv2-svc-bad-"));
  try {
    const shared=join(dir,"shared");
    await mkdir(shared,{mode:0o755});
    await assert.rejects(open(shared),/owner-only/);
    const socket=join(dir,"runtime.sock");
    await writeFile(socket,"sentinel");
    await assert.rejects(open(dir),/non-owned socket path/);
    assert.ok((await stat(socket)).isFile());
    await rm(socket);
    const svc=await open(dir);
    await svc.close();
  } finally {await rm(dir,{recursive:true,force:true});}
});
test("SIGKILL releases service ownership and stale Unix socket recovers without duplicate admission",{timeout:30000},async()=>{
  const dir=await mkdtemp(join(tmpdir(),"cv2-svc-crash-"));
  const serviceUrl=JSON.stringify(new URL("./native-service.mjs",import.meta.url).href);
  const modelsUrl=JSON.stringify(new URL("./node_modules/@earendil-works/pi-ai/dist/models.js",import.meta.url).href);
  const source=`
    import {openConductorService} from ${serviceUrl};
    import {createModels} from ${modelsUrl};
    const svc=await openConductorService({stateDirectory:${JSON.stringify(dir)},runtimeOptions:{models:createModels()}});
    console.log("READY");
  `;
  const child=spawn(process.execPath,["--input-type=module","-e",source],{stdio:["ignore","pipe","inherit"]});
  const exited=once(child,"exit");
  let svc;
  try {
    await new Promise((resolve,reject)=>{
      let s="";
      child.stdout.setEncoding("utf8");
      child.stdout.on("data",chunk=>{s+=chunk;if(s.includes("READY"))resolve();});
      child.once("error",reject);
      child.once("exit",code=>reject(new Error("child exited "+code)));
    });
    const first=await call(join(dir,"runtime.sock"),"POST","/v1/missions",input);
    assert.equal(first.status,202);
    child.kill("SIGKILL");
    await exited;
    svc=await open(dir);
    const retry=await call(svc.socketPath,"POST","/v1/missions",input);
    assert.equal(retry.body.submissionId,first.body.submissionId);
    assert.equal(retry.body.acceptance,"unverified");
  } finally {
    if(child.exitCode===null&&child.signalCode===null){child.kill("SIGKILL");await exited;}
    if(svc)await svc.close();
    await rm(dir,{recursive:true,force:true});
  }
});
