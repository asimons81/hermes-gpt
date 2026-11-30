import {test} from "node:test";
import assert from "node:assert/strict";
import {mkdtemp,mkdir,writeFile,readFile,rm,symlink,access} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {runAftRead,createAftTools} from "./aft-tools.mjs";

test("native AFT uses real pinned binary for structural inspection and lexical search; no out-of-scope targets", {timeout:60000},async t=>{
 if(process.platform!=="linux"||process.arch!=="x64")return t.skip("AFT Linux x64 runtime only");
 // The same production sandbox is required; no unsandboxed fallback.
 try{await access("/usr/bin/bwrap");}catch{return t.skip("bubblewrap unavailable");}
 const root=await mkdtemp(join(tmpdir(),"aft-v2-test-")),workspace=join(root,"fixture-mission");
 try{
  await mkdir(workspace,{mode:0o700});
  const source="export function migrationProbe(){return 42;}\n";
  await writeFile(join(workspace,"fixture.js"),source);
  const options={workspaceRoot:root,workspace,redactOutput:async x=>x};
  const outline=await runAftRead({...options,operation:"outline",args:{target:"fixture.js"}});
  assert.equal(outline.ok,true);assert.match(outline.text,/migrationProbe/);
  const zoom=await runAftRead({...options,operation:"zoom",args:{batch:[{target:"fixture.js",symbols:"migrationProbe"}]}});
  assert.equal(zoom.ok,true);assert.match(zoom.text,/return 42/);
  const search=await runAftRead({...options,operation:"semantic_search",args:{pattern:"migrationProbe",topK:3}});
  assert.equal(search.ok,true);assert.match(search.text,/fixture\.js/);
  await assert.rejects(runAftRead({...options,operation:"outline",args:{target:"../outside"}}),/relative target/);
  await assert.rejects(runAftRead({...options,operation:"outline",args:{target:"https://example.com"}}),/relative target/);
  await symlink("/usr/bin",join(workspace,"outside"));
  await assert.rejects(runAftRead({...options,operation:"outline",args:{target:"outside"}}),/Unsafe AFT target/);
  assert.equal(await readFile(join(workspace,"fixture.js"),"utf8"),source);
  assert.deepEqual((await createAftTools(options)).map(t=>t.name),["aft_outline","aft_zoom","aft_search"]);
 }finally{await rm(root,{recursive:true,force:true});}
});
