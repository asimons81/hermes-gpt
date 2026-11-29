import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createModels } from "@earendil-works/pi-ai/models";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { openRuntime } from "./runtime.mjs";

const input = id => ({id, prompt:"test bounded admission", obligations:["receipt"]});
test("bounded reservations survive reopen and concurrent admission cannot exceed capacity", async () => {
  const dir = await mkdtemp(join(tmpdir(),"cv2-capacity-"));
  const path = join(dir,"state.sqlite");
  let runtime;
  try {
    runtime = await openRuntime({path,models:createModels(),maxActiveMissions:2});
    const a = await runtime.reserveMission(input("mission-a"));
    const results = await Promise.allSettled(["mission-b","mission-c","mission-d"].map(id=>runtime.reserveMission(input(id))));
    assert.equal(results.filter(r=>r.status==="fulfilled").length,1);
    for (const r of results.filter(r=>r.status==="rejected")) assert.equal(r.reason.code,"CONDUCTOR_CAPACITY");
    assert.equal(await runtime.reserveMission(input("mission-a")),a);
    await assert.rejects(runtime.reserveMission(input("extra")),/capacity reached/);
    await runtime.close();
    runtime = await openRuntime({path,models:createModels(),maxActiveMissions:2});
    assert.equal((await runtime.mission("mission-a")).conversationId,a);
    const record=await runtime.mission("mission-a");
    const submission=await runtime.harness.submission(record.submissionId,BACKGROUND_CONTEXT);
    const settled=await submission.wait(BACKGROUND_CONTEXT);
    assert.equal(settled.status,"unanswered");
    assert.ok(await runtime.reserveMission(input("extra")));
  } finally {if(runtime)await runtime.close();await rm(dir,{recursive:true,force:true});}
});
test("repeated close of old owner does not release successor ownership", async () => {
  const dir=await mkdtemp(join(tmpdir(),"cv2-close-"));
  const path=join(dir,"state.sqlite");
  let a,b;
  try {
    a=await openRuntime({path,models:createModels()});await a.close();
    b=await openRuntime({path,models:createModels()});await a.close();
    await assert.rejects(openRuntime({path,models:createModels()}),/owned by live pid/);
  } finally {if(a)await a.close();if(b)await b.close();await rm(dir,{recursive:true,force:true});}
});
