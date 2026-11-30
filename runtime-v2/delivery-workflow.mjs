/** Native, host-driven delivery workflow. No model may advance acceptance.
 * A planner, developer and independent reviewer run in separate task-owned
 * conversations; the scheduler, not a model, selects each next stage.
 * The verification callback must be trusted, read-only and replay-safe.
 */
import { createHash } from "node:crypto";
import { join, resolve } from "node:path";
import { trustedWorkspace } from "./workspace-tools.mjs";
import { configure, defineDoc, defineTask, defineExtension, SubmissionSettled } from "@earendil-works/pi-durable";
import { contentText } from "@earendil-works/pi-ai";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { DEFAULT_ROLES } from "./runtime.mjs";
import {nativeSkills} from "./systematic-policy.mjs";

const digest = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]$/;
const HEX = /^[0-9a-f]{64}$/;
const roles = ["planner","developer","reviewer"];

export const DeliveryDoc = defineDoc({
  kind:"conductor.delivery", version:1, scope:"conversation", history:"latest",
  fork:"initial", initial:()=>({workflows:[]}), checkpointWhen:()=>true,
});

function validate(input) {
  if (!input || typeof input.id !== "string" || !SAFE_ID.test(input.id) ||
      typeof input.contractSha256 !== "string" || !HEX.test(input.contractSha256) ||
      typeof input.prompt !== "string" || !input.prompt.trim() || input.prompt.length > 64_000 ||
      !Array.isArray(input.obligations) || !input.obligations.length ||
      input.obligations.some(x=>typeof x!=="string" || !x.trim() || x.length>4000) ||
      new Set(input.obligations).size!==input.obligations.length ||
      input.obligations.length>64) throw new Error("Invalid delivery workflow input");
  if(input.mode!==undefined&&input.mode!=="read_only"&&input.mode!=="workspace_write")throw new Error("Invalid workflow mode");
  if(input.memoryWrite!==undefined&&(input.memoryWrite!==true||input.mode==="read_only"))throw new Error("Invalid project memory authority");
  if(input.timeoutMs!==undefined&&(!Number.isSafeInteger(input.timeoutMs)||input.timeoutMs<1000||input.timeoutMs>86400000))throw new Error("Invalid workflow deadline");
  if(input.phaseResult!==undefined){
    const p=input.phaseResult;
    if(!p||Object.keys(p).sort().join(",")!=="action_id,attempt_id,phase_id,run_id"||Object.values(p).some(v=>typeof v!=="string"||!v||v.length>128))throw new Error("Invalid phase result identity");
  }
  if(input.requiredSkills!==undefined&&(!Array.isArray(input.requiredSkills)||!input.requiredSkills.length||new Set(input.requiredSkills).size!==input.requiredSkills.length||input.requiredSkills.some(v=>!nativeSkills.includes(v))))throw new Error("Unsupported required native skill");
  return {id:input.id,contractSha256:input.contractSha256,prompt:input.prompt,obligations:[...input.obligations],
    ...(input.requiredSkills===undefined?{}:{requiredSkills:[...input.requiredSkills]}),
    ...(input.memoryWrite===true?{memoryWrite:true}:{}),
    ...(input.timeoutMs===undefined?{}:{timeoutMs:input.timeoutMs}),
    ...(input.phaseResult===undefined?{}:{phaseResult:{...input.phaseResult}}),
    ...(input.mode===undefined?{}:{mode:input.mode})};
}

function outcome(task, state, accepted, reason, evidence=[]) {
  const result={id:task.input.id,contractSha256:task.input.contractSha256,
    accepted,reason,evidence,stages:state.stages??[],round:state.round};
  return {status:"terminal",outcome:accepted
    ? {status:"completed",result}
    : {status:"failed",error:{message:reason},result}};
}
function stageKey(state) {return "round:"+state.round+":"+state.role;}
function instructions(role,mode) {
  if(mode==="read_only")return {
    planner:"Plan the requested read-only analysis. Use only bounded file inspection. Do not edit, execute commands or claim acceptance.",
    developer:"Perform the requested analysis and provide concrete findings with source references. No file changes or command execution. Do not self-approve.",
    reviewer:"Independently check analysis against the immutable source files. No file changes or command execution. Do not claim acceptance.",
  }[role];
  return {
    planner:"Develop a concrete implementation plan for the entire contract. Do not edit files or claim acceptance.",
    developer:"Implement the full plan and repair the verifier's findings. Record actual changes and test outcomes. Do not self-approve or claim acceptance.",
    reviewer:"Independently review the implementation and test evidence against the contract. Identify omissions and regressions. Do not edit files or claim delivery acceptance.",
  }[role];
}
function prompt(task, state) {
  return JSON.stringify({role:state.role,contractSha256:task.input.contractSha256,
    objective:task.input.prompt,obligations:task.input.obligations,round:state.round,
    ...(task.input.phaseResult&&state.role==="developer"?{requiredFinalAnswer:{...task.input.phaseResult,status:"succeeded",summary:"Describe actual results and evidence",artifacts:[],findings:[],evidence_refs:[],resolved_questions:[],provisional_future_work:[]},finalAnswerInstruction:"Return one JSON object matching the required identity and actual results. Report failed if not completed. No invented evidence."}:{}),
    priorStages:state.stages.slice(-3),rework:state.rework??null});
}
function expires(task){return task.input.timeoutMs===undefined?Infinity:(task.startedAt??0)+task.input.timeoutMs;}
function next(state, phase, patch={}) {return {status:"running",checkpoint:{...state,phase,...patch}};}

export function createDeliveryWorkflow({ roleConfig=DEFAULT_ROLES, roleTools={}, readOnlyTools=[], workspaceRoot, verify, verifierVersion="unversioned-fixture", maxRounds=3, maxActive=4, stageTimeoutMs=900_000, rolePolicy }={}) {
  if (!Number.isSafeInteger(maxRounds)||maxRounds<1||maxRounds>10||
      !Number.isSafeInteger(maxActive)||maxActive<1||maxActive>16||
      !Number.isSafeInteger(stageTimeoutMs)||stageTimeoutMs<100||stageTimeoutMs>3_600_000) throw new Error("Invalid workflow limits");
  for (const role of roles) {
    const c=roleConfig[role];
    if (!c?.provider || !c?.modelId || !Number.isSafeInteger(c.maxTurns) || c.maxTurns<1) throw new Error("Invalid role configuration");
    if (roleTools[role]!==undefined&&!Array.isArray(roleTools[role])) throw new Error("Invalid role tool list");
  }
  if (verify!==undefined&&typeof verify!=="function") throw new Error("Invalid trusted verifier");
  if (typeof verifierVersion!=="string"||!verifierVersion.trim()) throw new Error("Invalid verifier version");
  const canonicalRoot=workspaceRoot?resolve(workspaceRoot):null;
  if (!canonicalRoot&&roles.some(role=>roleTools[role]?.length)) throw new Error("Role tools require a private workspace root");
  const policyDigest=digest([roles.map(role=>[role,roleConfig[role],(roleTools[role]??[]).map(t=>t.name)]),
    canonicalRoot,maxRounds,stageTimeoutMs,verifierVersion,!!verify]);
  const readOnlyDigest=digest([policyDigest,"read_only",readOnlyTools.map(t=>t.name)]);
  const legacyDigestFor=input=>input.mode==="read_only"?readOnlyDigest:policyDigest;
  if(rolePolicy&&(!HEX.test(rolePolicy.digest)||roles.some(r=>typeof rolePolicy.contexts?.[r]!=="string"||!rolePolicy.tools?.[r])))throw new Error("Invalid role policy");
  const digestFor=input=>rolePolicy?digest([legacyDigestFor(input),rolePolicy.digest]):legacyDigestFor(input);
  const pinnedPolicy=input=>rolePolicy&&input.policyDigest===digestFor(input)?rolePolicy:null;
  // Old admitted tasks retain their original policy, rather than silently changing or restarting.
  const policyMatches=input=>input.policyDigest===digestFor(input)||(!input.requiredSkills?.length&&input.policyDigest===legacyDigestFor(input));
  const definition=defineTask({
    name:"conductor.delivery.run",version:1,
    initial:()=>({phase:"create",round:1,role:"planner",stages:[]}),
    phases:{
      create:async(task,runtime,context)=>{
        const s=task.state.checkpoint;
        if(!policyMatches(task.input)){
          await runtime.commit(()=>outcome(task,s,false,"WORKFLOW_POLICY_CHANGED"),context);
          return;
        }
        if(runtime.now()>=expires(task)){await runtime.commit(()=>outcome(task,s,false,"WORKFLOW_TIMEOUT"),context);return;}
        if(task.input.workspace) await trustedWorkspace(canonicalRoot,task.input.workspace);
        // Creation and the stage's checkpoint are one atomic commit; recovery
        // cannot create a second child for this stage.
        await runtime.commit(async tx=>{
          const child=await tx.createConversation({ownership:{kind:"task",taskId:task.id}});
          const cfg=roleConfig[s.role];
          const policy=pinnedPolicy(task.input);
          const baseTools=task.input.mode==="read_only"?readOnlyTools:roleTools[s.role]??[];
          const selectedTools=policy?[...baseTools,policy.tools[s.role],...(policy.extraTools??[]),...(s.role==="developer"&&task.input.memoryWrite===true?(policy.developerTools??[]):[])]:baseTools;
          await configure(tx,child.id,{
            model:{provider:cfg.provider,modelId:cfg.modelId},maxTurns:cfg.maxTurns,
            tools:selectedTools,modelTools:selectedTools,
            instructions:(policy?policy.contexts[s.role]+"\n\nAuthoritative role constraints: ":"")+instructions(s.role,task.input.mode)+(task.input.workspace?" Use only the assigned isolated workspace tools.":""),
            ...(task.input.workspace?{cwd:task.input.workspace}:{}),
          });
          return next(s,"admit",{child:child.id,deadline:Math.min(runtime.now()+stageTimeoutMs,expires(task))});
        },context);
      },
      admit:async(task,runtime,context)=>{
        const s=task.state.checkpoint;
        if(!policyMatches(task.input)){await runtime.commit(()=>outcome(task,s,false,"WORKFLOW_POLICY_CHANGED"),context);return;}
        if(runtime.now()>=s.deadline){await runtime.commit(()=>outcome(task,s,false,"WORKFLOW_TIMEOUT"),context);return;}
        const key=stageKey(s);
        const child=await runtime.conversation(s.child,context);
        if(!child)throw new Error("Missing durable stage conversation");
        // Admission and sleeping state share a commit. An early settled signal
        // is durable, including a crash before this invocation returns.
        await runtime.commit(async tx=>{
          const submission=await child.admit(tx,{type:"input",
            requestId:"delivery:"+task.id+":"+key,
            content:prompt(task,s),notify:{taskId:task.id,key}});
          return {status:"sleeping",checkpoint:{...s,phase:"collect",submission},
            signals:[SubmissionSettled.key(key)],until:s.deadline};
        },context);
      },
      collect:async(task,runtime,context)=>{
        const s=task.state.checkpoint;
        const signal=await runtime.readSignal(SubmissionSettled,stageKey(s),context);
        if(signal?.kind!=="value"||runtime.now()>=expires(task)){
          // End the actual owned conversation, not just the wait.
          const child=await runtime.conversation(s.child,context);
          if(child) await child.abort(context);
          await runtime.commit(()=>outcome(task,s,false,"STAGE_TIMEOUT"),context);
          return;
        }
        const settled=signal.value;
        await runtime.commit(async tx=>{
          if(settled.id!==s.submission||settled.conversationId!==s.child||
             settled.status!=="done"||settled.answer===undefined)
            return outcome(task,s,false,"STAGE_UNANSWERED");
          const entry=await tx.entry(settled.answer);
          const msg=entry?.model?.find(x=>x.role==="assistant");
          const answer=msg?contentText(msg.content).trim():"";
          if(!answer) return outcome(task,s,false,"STAGE_EMPTY_ANSWER");
          const stage={round:s.round,role:s.role,conversationId:s.child,
            submissionId:s.submission,answerEntryId:settled.answer,answerSha256:digest(answer),
            answer:answer.slice(0,24000),...(pinnedPolicy(task.input)?{systematicPolicySha256:rolePolicy.digest,systematicAssetsSha256:rolePolicy.assetsDigest,systematicSkill:rolePolicy.skills[s.role]}:{})};
          const updated={...s,stages:[...s.stages,stage]};
          const i=roles.indexOf(s.role);
          if(i<2)return next(updated,"create",{role:roles[i+1]});
          return next(updated,"verify");
        },context);
      },
      verify:async(task,runtime,context)=>{
        const s=task.state.checkpoint;
        if(!policyMatches(task.input)){await runtime.commit(()=>outcome(task,s,false,"WORKFLOW_POLICY_CHANGED"),context);return;}
        if(runtime.now()>=expires(task)){await runtime.commit(()=>outcome(task,s,false,"WORKFLOW_TIMEOUT"),context);return;}
        if(!verify){await runtime.commit(()=>outcome(task,s,false,"VERIFIER_UNAVAILABLE"),context);return;}
        let verdict;
        try{
          // Host-side verifier: must re-observe the actual target, run checks
          // under existing authority and bind evidence to this exact contract.
          const remaining=expires(task)-runtime.now();
          const signal=Number.isFinite(remaining)?AbortSignal.any([runtime.signal,AbortSignal.timeout(Math.max(1,remaining))]):runtime.signal;
          verdict=await verify({input:structuredClone(task.input),stages:structuredClone(s.stages),round:s.round,taskId:task.id,signal});
        }catch{await runtime.commit(()=>outcome(task,s,false,"VERIFIER_ERROR"),context);return;}
        if(runtime.now()>=expires(task)){await runtime.commit(()=>outcome(task,s,false,"WORKFLOW_TIMEOUT"),context);return;}
        const valid=verdict&&typeof verdict.accepted==="boolean"&&
          verdict.contractSha256===task.input.contractSha256&&
          Array.isArray(verdict.evidence)&&verdict.evidence.length>0&&verdict.evidence.length<=64&&
          verdict.evidence.every(x=>typeof x==="string"&&x.trim()&&x.length<=1024)&&
          new Set(verdict.evidence).size===verdict.evidence.length;
        if(!valid){await runtime.commit(()=>outcome(task,s,false,"INVALID_VERIFICATION_EVIDENCE"),context);return;}
        if(verdict.accepted){await runtime.commit(()=>outcome(task,s,true,"VERIFIED",verdict.evidence),context);return;}
        if(verdict.retryable===false){await runtime.commit(()=>outcome(task,s,false,"EXTERNAL_GATE_REQUIRED",verdict.evidence),context);return;}
        if(s.round>=maxRounds){await runtime.commit(()=>outcome(task,s,false,"REWORK_LIMIT",verdict.evidence),context);return;}
        // Failure remains explicit; a new round is a distinct native child.
        await runtime.commit(()=>next(s,"create",{round:s.round+1,role:"developer",rework:
          {reason:typeof verdict.reason==="string"?verdict.reason.slice(0,4000):"Verification failed",evidence:verdict.evidence}}),context);
      },
    },
    abort:async(task,runtime,context)=>runtime.commit(()=>({status:"terminal",outcome:{status:"aborted",
      result:{id:task.input.id,contractSha256:task.input.contractSha256,accepted:false,reason:"ABORTED"}}}),context),
  });
  const extension=defineExtension({name:"conductor-delivery",tasks:[definition],...(rolePolicy?{tools:[...roles.map(r=>rolePolicy.tools[r]),...(rolePolicy.extraTools??[]),...(rolePolicy.developerTools??[])]}:{})});
  async function admit(harness,raw,context=BACKGROUND_CONTEXT){
    const input=validate(raw);
    if(input.requiredSkills?.length&&(!rolePolicy||input.requiredSkills.some(v=>!Object.values(rolePolicy.skills??{}).includes(v))))throw new Error("Required native skill policy unavailable");
    if(input.memoryWrite===true&&!rolePolicy?.developerTools?.some(t=>t.name==="ctx_memory"))throw new Error("Native project memory mutation unavailable");
    input.policyDigest=digestFor(input);
    if(input.mode==="read_only"&&(!canonicalRoot||!readOnlyTools.length))throw new Error("Read-only workspace tools required");
    if(canonicalRoot) input.workspace=await trustedWorkspace(canonicalRoot,join(canonicalRoot,input.id));
    const fingerprint=digest(input);
    const root=await harness.root(context);
    const taskId=await harness.commit(async tx=>{
      const doc=await tx.doc(DeliveryDoc,root.id);
      const existing=doc.workflows.find(x=>x.id===input.id);
      if(existing){
        if(existing.fingerprint!==fingerprint){
          // Policy upgrades must not create a new execution or invalidate an exact retry.
          // Compare the stored immutable task inputs, not the new policy version.
          const prior=await tx.task(existing.taskId);
          const identity=({policyDigest,...fields})=>digest(fields);
          if(!prior?.input||existing.contractSha256!==input.contractSha256||identity(prior.input)!==identity(input))throw new Error("Workflow ID already bound to different contract");
        }
        return existing.taskId;
      }
      let active=0;
      for(const item of doc.workflows){
        const task=await tx.task(item.taskId);
        if(!task||task.state.status!=="terminal")active++;
      }
      if(active>=maxActive){const error=new Error("Delivery capacity reached");error.code="CONDUCTOR_CAPACITY";throw error;}
      const parent=await tx.createConversation({ownership:{kind:"ownerless"}});
      const id=await tx.createTask(definition,input,{ownership:{kind:"conversation"},conversationId:parent.id});
      doc.workflows.push({id:input.id,contractSha256:input.contractSha256,fingerprint,taskId:id,conversationId:parent.id});
      return id;
    },context);
    harness.resume();
    return taskId;
  }
  async function observe(harness,id,context=BACKGROUND_CONTEXT){
    const root=await harness.root(context);
    const doc=await harness.snapshot(DeliveryDoc,root.id,context);
    const record=doc?.workflows.find(x=>x.id===id);
    if(!record)return null;
    const task=await harness.getTask(record.taskId,context);
    return {record,task};
  }
  async function cancel(harness,id,contractSha256,context=BACKGROUND_CONTEXT){
    const value=await observe(harness,id,context);
    if(!value)return null;
    if(value.record.contractSha256!==contractSha256)
      throw Object.assign(new Error("Cancellation identity conflict"),{code:"DELIVERY_IDENTITY_CONFLICT"});
    if(!value.task)throw new Error("Missing durable cancellation target");
    // Native abort cascades to the owned child scope. A mark is not a
    // terminal cancellation receipt; callers must observe the outcome.
    if(value.task.state.status!=="terminal")
      await harness.abortTask(value.record.taskId,context);
    return observe(harness,id,context);
  }
  return {extension,definition,admit,observe,cancel};
}
