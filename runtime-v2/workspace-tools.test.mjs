import {test} from "node:test";
import assert from "node:assert/strict";
import {mkdtemp,mkdir,writeFile,readFile,symlink,rm} from "node:fs/promises";
import {join} from "node:path";
import {tmpdir} from "node:os";
import {runSandboxed} from "./workspace-tools.mjs";

test("sandbox isolates host home and secrets, permits developer edits, refuses reviewer edits",{timeout:15000},async()=>{
 const dir=await mkdtemp(join(tmpdir(),"cv2-sandbox-"));
 const root=join(dir,"workspaces");
 const ws=join(root,"mission-one");
 const other=join(root,"mission-two");
 try{
  await mkdir(root,{mode:0o700});await mkdir(ws,{mode:0o700});await mkdir(other,{mode:0o700});
  await writeFile(join(dir,"secret.txt"),"not accessible");
  await writeFile(join(other,"secret.txt"),"not accessible");
  await writeFile(join(ws,"source.txt"),"before");
  await symlink(join(dir,"secret.txt"),join(ws,"outside"));
  let result=await runSandboxed({root,workspace:ws,writable:true,command:"printf after > source.txt; cat source.txt; test ! -e /home/agent/.hermes; test ! -e /workspace/outside; test ! -e "+join(other,"secret.txt")});
  assert.equal(result.exitCode,0,result.output);
  assert.equal(result.output,"after");
  assert.equal(await readFile(join(ws,"source.txt"),"utf8"),"after");
  result=await runSandboxed({root,workspace:ws,writable:false,command:"printf forbidden > source.txt"});
  assert.notEqual(result.exitCode,0);
  assert.equal(await readFile(join(ws,"source.txt"),"utf8"),"after");
  await assert.rejects(runSandboxed({root,workspace:dir,writable:true,command:"true"}),/authorized mission/);
  const alias=join(root,"mission-alias");
  await symlink(other,alias);
  await assert.rejects(runSandboxed({root,workspace:alias,writable:true,command:"true"}),/private and canonical/);
 }finally{await rm(dir,{recursive:true,force:true});}
});
test("sandbox command deadline and output bounds",{timeout:15000},async()=>{
 const root=await mkdtemp(join(tmpdir(),"cv2-sandbox-time-"));
 const ws=join(root,"mission-one");
 try{
  await mkdir(ws,{mode:0o700});
  const timeout=await runSandboxed({root,workspace:ws,command:"sleep 20",timeoutMs:200});
  assert.equal(timeout.reason,"timeout");
  assert.equal(timeout.exitCode,null);
  const flood=await runSandboxed({root,workspace:ws,command:"head -c 100000 /dev/zero",timeoutMs:5000});
  assert.equal(flood.exitCode,0,flood.output.slice(0,200));
  assert.equal(flood.truncated,true);
  assert.equal(flood.output.length,65536);
 }finally{await rm(root,{recursive:true,force:true});}
});
