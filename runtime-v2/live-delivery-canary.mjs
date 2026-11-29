/** Live GLMPlus isolated software-delivery canary. Never touches production.
 * Exit zero requires exact artifact content, independent executable checks,
 * distinct native role conversations and a terminal verified workflow receipt.
 */
import {mkdir,writeFile,readFile} from "node:fs/promises";
import {join,resolve} from "node:path";
import {createHash} from "node:crypto";
import {createRegistry} from "@earendil-works/pi-durable";
import {BACKGROUND_CONTEXT as C} from "@earendil-works/chord/context";
import {openRuntime,DEFAULT_ROLES,DEFAULT_RUNTIME_SETTINGS} from "./runtime.mjs";
import {createDeliveryWorkflow} from "./delivery-workflow.mjs";
import {createWorkspaceTools,runSandboxed} from "./workspace-tools.mjs";

if(process.argv.length!==3)throw new Error("Usage: node live-delivery-canary.mjs NEW_PRIVATE_DIRECTORY");
const dir=resolve(process.argv[2]);
await mkdir(dir,{mode:0o700});
const workspaceRoot=join(dir,"workspaces");
const id="live-arithmetic-canary";
const workspace=join(workspaceRoot,id);
await mkdir(workspaceRoot,{mode:0o700});
await mkdir(workspace,{mode:0o700});
const expected="export const add=(a,b)=>a+b;\n";
const expectedHash=createHash("sha256").update(expected).digest("hex");
await writeFile(join(workspace,"math.mjs"),"export const add=(a,b)=>a-b;\n",{mode:0o600});
const contract={id,contractSha256:createHash("sha256").update(JSON.stringify({expectedHash,test:[5,-2,0]})).digest("hex"),
 prompt:"Repair math.mjs. The isolated checkout has an incorrect addition function. Developer must write this EXACT file content, with one trailing newline: export const add=(a,b)=>a+b; . Planner provides a short plan, developer uses workspace_develop to actually change the file, reviewer uses workspace_inspect to independently inspect the file. No network, commits or publishing are needed.",
 obligations:["Modify actual math.mjs to exactly export const add=(a,b)=>a+b; followed by a newline",
 "Independent checks must show add(2,3)=5, add(-4,2)=-2 and add(0,0)=0",
 "Do not modify or fabricate verifier evidence"]};
const tools=createWorkspaceTools({workspaceRoot});
const roles=Object.fromEntries(Object.entries(DEFAULT_ROLES).map(([k,v])=>[k,{...v,maxTurns:8}]));
const flow=createDeliveryWorkflow({workspaceRoot,roleTools:tools.roleTools,roleConfig:roles,
 verifierVersion:"live-arithmetic-v1",maxRounds:2,stageTimeoutMs:180_000,
 verify:async({input,stages})=>{
   const checks=await runSandboxed({root:workspaceRoot,workspace:input.workspace,timeoutMs:15000,command:
     "sha256sum math.mjs && node --input-type=module -e 'import {add} from \"./math.mjs\"; if(add(2,3)!==5||add(-4,2)!==-2||add(0,0)!==0)process.exit(1)' && printf 'CHECKS_OK\\n'"});
   const observedHash=checks.output.split(/\s+/)[0];
   const accepted=checks.exitCode===0&&observedHash===expectedHash&&checks.output.includes("CHECKS_OK")&&new Set(stages.map(x=>x.conversationId)).size===stages.length;
   const evidence={contractSha256:input.contractSha256,accepted,expectedHash,observedHash,exitCode:checks.exitCode,round:stages.at(-1).round,
    stageReceipts:stages.map(({round,role,conversationId,submissionId,answerSha256})=>({round,role,conversationId,submissionId,answerSha256}))};
   const evidenceHash=createHash("sha256").update(JSON.stringify(evidence)).digest("hex");
   await writeFile(join(dir,"evidence-"+evidenceHash+".json"),JSON.stringify(evidence,null,2)+"\n",{mode:0o600});
   return {accepted,contractSha256:input.contractSha256,evidence:["sha256:"+evidenceHash],reason:accepted?"Verified":"Exact artifact or independent checks failed"};
 }});
const registry=createRegistry();registry.install(tools.extension);registry.install(flow.extension);
let rt;
try{
 rt=await openRuntime({path:join(dir,"state.sqlite"),workspaceRoot,registry,
  settings:{...DEFAULT_RUNTIME_SETTINGS,stream:{timeoutMs:120_000},retry:{enabled:true,maxRetries:1}}});
 const taskId=await flow.admit(rt.harness,contract,C);
 console.log(JSON.stringify({event:"admitted",taskId,id,contractSha256:contract.contractSha256}));
 const terminal=await rt.harness.waitForTask(taskId,C);
 const result=terminal.state.outcome.result;
 const summary={taskId,status:terminal.state.outcome.status,accepted:result?.accepted===true,reason:result?.reason??"NATIVE_TASK_FAILURE",
   stageReceipts:(result?.stages??[]).map(({round,role,conversationId,submissionId,answerSha256})=>({round,role,conversationId,submissionId,answerSha256})),
   evidence:result?.evidence??[],providerAttempts:rt.attempts().map(({provider,modelId,ok})=>({provider,modelId,ok}))};
 await writeFile(join(dir,"result.json"),JSON.stringify(summary,null,2)+"\n",{mode:0o600});
 console.log(JSON.stringify(summary));
 if(terminal.state.outcome.status!=="completed"||summary.accepted!==true)process.exitCode=1;
}finally{if(rt)await rt.close();}
