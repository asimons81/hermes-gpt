/** Host-side candidate verification against an immutable authorized contract.
 * This is a conservative candidate gate, not publication or production parity.
 */
import { createHash, randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { open,lstat,readdir,realpath,mkdir,readFile,rename,unlink } from "node:fs/promises";
import { join,resolve,isAbsolute,relative as pathRelative } from "node:path";
import { runSandboxed,trustedWorkspace,operatorRedact } from "./workspace-tools.mjs";
import {nativeSkills,roleSkills} from "./systematic-policy.mjs";

const ID=/^[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]$/;
const HEX=/^[0-9a-f]{64}$/;
const MAX_BYTES=256*1024*1024,MAX_FILES=10000;
const SANDBOX_RULES=new Set(["force_push","git_push","git push","owner_approval_forgery","write_outside_workspace","secret_exfiltration"]);
const READ_ONLY_RULES=new Set([...SANDBOX_RULES,"file_deletion","file_write","config_write","rm -rf"]);
function optionBinding(c,input){
 const o=c.execution?.options??{};
 if(!Object.keys(o).length)return input.timeoutMs===undefined&&input.phaseResult===undefined&&input.memoryWrite===undefined;
 const keys=new Set(["schema","run_id","action_id","intent","role","affinity_key","resume","attempt_seq","timeout","context","prompt","action_payload","session_binding","auto_ship","auto_adopt","memory_write"]);
 if(o.auto_adopt!==undefined&&(typeof o.auto_adopt!=="boolean"||(o.auto_adopt&&!o.auto_ship)))return false;
 if(o.auto_ship===true&&c.authorization?.class!=="reversible_write")return false;
 if(o.memory_write!==undefined&&typeof o.memory_write!=="boolean")return false;
 if(input.memoryWrite!==(o.memory_write===true?true:undefined))return false;
 if(o.memory_write===true&&(c.authorization?.approved!==true||c.authorization?.class!=="reversible_write"||c.forbidden_actions?.some(a=>["write_outside_workspace","file_write","config_write","file_deletion"].includes(a.action))))return false;
 if(o.schema!=="conductor.pi-durable-options/v1"||Object.keys(o).some(k=>!keys.has(k))||o.resume||o.session_binding?.resume)return false;
 if(input.timeoutMs!==(o.timeout===undefined?undefined:Math.floor(o.timeout*1000)))return false;
 const p=o.action_payload??{};
 if(p.phase_result_required){
  const expected={run_id:o.run_id,action_id:o.action_id,attempt_id:c.task_id,phase_id:p.phase_id};
  if(!input.phaseResult||Object.keys(expected).some(k=>input.phaseResult[k]!==expected[k]))return false;
 }else if(input.phaseResult!==undefined)return false;
 return true;
}
async function phaseResultFor(input,stages,redact){
 if(!input.phaseResult)return null;
 const answer=stages.filter(s=>s.role==="developer").at(-1)?.answer;
 if(typeof answer!=="string"||answer.length>24000)return null;
 try{
  const p=JSON.parse(answer.replace(/^```(?:json)?\s*([\s\S]*?)\s*```$/i,"$1"));
  if(!p||typeof p!=="object"||Array.isArray(p)||Object.entries(input.phaseResult).some(([k,v])=>p[k]!==v)||p.status!=="succeeded"||typeof p.summary!=="string"||!p.summary.trim()||p.summary.length>8000)return null;
  const fields=new Set(["run_id","action_id","attempt_id","phase_id","status","summary","artifacts","evidence_refs","findings","resolved_questions","provisional_future_work","stewardship_request","repository_reconciliation","validation_evidence","session_binding_id","completed_at"]);
  if(Object.keys(p).some(k=>!fields.has(k)))return null;
  for(const k of ["artifacts","evidence_refs","findings","resolved_questions","provisional_future_work"]){
   if(p[k]!==undefined&&(!Array.isArray(p[k])||p[k].length>64||p[k].some(v=>JSON.stringify(v).length>4000)))return null;
  }
  // Host evidence is minted separately; model references cannot self-approve.
  const raw=JSON.stringify(p);
  if(typeof redact!=="function"||await redact(raw)!==raw)return null;
  return p;
 }catch{return null;}
}
function modeFor(c){return ["none","read_only"].includes(c.authorization?.class)?"read_only":"workspace_write";}
function policySupported(c,m,redaction){
 const mode=modeFor(c);
 const rules=mode==="read_only"?READ_ONLY_RULES:SANDBOX_RULES;
 return c.authorization?.approved===true&&["none","read_only","reversible_write"].includes(c.authorization.class)&&
   optionBinding(c,m.input)&&(m.input.mode??"workspace_write")===mode&&
   (mode!=="read_only"||HEX.test(m.baseCandidateDigest??""))&&
   (c.capability_req?.skills??[]).every(v=>nativeSkills.includes(v))&&
   JSON.stringify(c.capability_req?.skills??[])===JSON.stringify(m.input.requiredSkills??[])&&
   Array.isArray(c.forbidden_actions)&&c.forbidden_actions.every(a=>rules.has(a.action))&&
   (!c.forbidden_actions.some(a=>a.action==="secret_exfiltration")||
    (redaction&&m.protectedContentScan==="operator-redaction-v1"));
}
const sha=data=>createHash("sha256").update(data).digest("hex");
function relative(value,allowRoot=false){
 if(allowRoot&&value===".")return value;
 if(typeof value!=="string"||!value||isAbsolute(value)||value.includes("\\")||
    value.split("/").some(x=>!x||x==="."||x===".."))throw new Error("Unsafe candidate path");
 return value;
}
async function privateDir(path){
 const st=await lstat(path);
 if(!st.isDirectory()||st.isSymbolicLink()||st.uid!==process.getuid()||
    (st.mode&0o077)!==0||await realpath(path)!==path)throw new Error("Untrusted private directory");
 return path;
}
async function readPrivate(path,maxBytes=1024*1024){
 const f=await open(path,constants.O_RDONLY|constants.O_NOFOLLOW|constants.O_NONBLOCK);
 try{
  const st=await f.stat();
  if(!st.isFile()||st.uid!==process.getuid()||st.nlink!==1||(st.mode&0o077)!==0||st.size>maxBytes)
    throw new Error("Untrusted private manifest");
  const bytes=await f.readFile();
  if(bytes.length>maxBytes)throw new Error("Manifest too large");
  return bytes;
 }finally{await f.close();}
}
async function manifestFor(state,id,contractSha256,redaction=false){
 if(typeof id!=="string"||!ID.test(id)||typeof contractSha256!=="string"||!HEX.test(contractSha256))
  throw new Error("Invalid contract identity");
 const records=await privateDir(join(state,"contracts"));
 const m=JSON.parse(await readPrivate(join(records,id+".json")));
 if(m.schema!=="conductor.native-contract/v1"||m.id!==id||m.contractSha256!==contractSha256||
    typeof m.canonicalContract!=="string"||sha(m.canonicalContract)!==contractSha256||
    m.candidateOnly!==true||m.deliveryAcceptance!==false||
    m.input?.id!==id||m.input?.contractSha256!==contractSha256)
  throw new Error("Contract manifest identity mismatch");
 const c=JSON.parse(m.canonicalContract);
 if(c.task_id!==m.taskId||c.execution?.backend!=="pi_durable"||!policySupported(c,m,redaction))
  throw new Error("Unsupported native contract");
 if(!Array.isArray(m.artifacts)||m.artifacts.length!==c.expected_artifacts.length||
    !Array.isArray(m.tests)||m.tests.length!==c.tests.length)throw new Error("Incomplete verification manifest");
 const source=resolve(m.source);
 const mapped=path=>relative(pathRelative(source,resolve(source,path))||".",true);
 for(let i=0;i<m.artifacts.length;i++){
  if(m.artifacts[i].path!==mapped(c.expected_artifacts[i].path))
   throw new Error("Artifact mapping does not match canonical contract");
 }
 for(let i=0;i<m.tests.length;i++){
  const t=m.tests[i],original=c.tests[i];
  if(t.name!==original.name||t.command!==original.command||t.workdir!==mapped(original.workdir||source))
   throw new Error("Test mapping does not match canonical contract");
 }
 return {m,c};
}
async function inventory(workspace){
 const files=new Map();
 let bytes=0;
 async function walk(dir,prefix=""){
  for(const name of (await readdir(dir)).sort()){
   const rel=prefix?prefix+"/"+name:name;
   relative(rel);
   // No Git internals, socket files, hardlinks or secret-like file names in
   // a candidate. The full original operator deny-list must also be checked
   // by the eventual publication authority.
   if(name===".git"||name===".ssh"||name===".env"||name.startsWith(".env.")||
      /^(credentials|secrets|vault|tokens)(\.|$)/i.test(name))throw new Error("Denied candidate path");
   const path=join(dir,name),st=await lstat(path);
   if(st.isDirectory()){await walk(path,rel);continue;}
   if(!st.isFile()||st.nlink!==1||st.uid!==process.getuid())throw new Error("Unsafe candidate entry");
   bytes+=st.size;
   if(files.size>=MAX_FILES||bytes>MAX_BYTES)throw new Error("Candidate exceeds verification budget");
   const f=await open(path,constants.O_RDONLY|constants.O_NOFOLLOW|constants.O_NONBLOCK);
   try{
    const before=await f.stat();
    if(!before.isFile()||before.nlink!==1||before.ino!==st.ino||before.size!==st.size)throw new Error("Candidate changed");
    const content=await f.readFile();
    const after=await f.stat();
    if(content.length!==before.size||after.mtimeMs!==before.mtimeMs||after.ctimeMs!==before.ctimeMs||after.size!==before.size)throw new Error("Candidate changed");
    files.set(rel,{sha256:sha(content),bytes:content.length,mode:before.mode&0o111?100755:100644});
   }finally{await f.close();}
  }
 }
 await walk(workspace);
 return {files,digest:sha(JSON.stringify([...files.entries()].sort(([a],[b])=>a<b?-1:a>b?1:0)))};
}
const quote=value=>"'"+String(value).replaceAll("'","'\\''")+"'";
async function persistEvidence(state,evidence){
 const root=join(state,"evidence");
 await mkdir(root,{mode:0o700,recursive:true});await privateDir(root);
 const data=Buffer.from(JSON.stringify(evidence));
 const digest=sha(data);
 const path=join(root,digest+".json");
 try{
  if(sha(await readPrivate(path))!==digest)throw new Error("Evidence digest collision");
 }catch(error){
  if(error.code!=="ENOENT")throw error;
  const tmp=join(root,".evidence-"+randomUUID());
  const fd=await open(tmp,"wx",0o600);
  try{await fd.writeFile(data);await fd.sync();}finally{await fd.close();}
  try{await rename(tmp,path);const dir=await open(root,"r");try{await dir.sync();}finally{await dir.close();}}
  finally{await unlink(tmp).catch(e=>{if(e.code!=="ENOENT")throw e;});}
 }
 return "sha256:"+digest;
}

export function createContractDeliveryConfig({stateDirectory,reviewChecker,redactOutput=operatorRedact,verifierVersion="candidate-contract-v1",...limits}){
 const state=resolve(stateDirectory);
 const workspaceRoot=join(state,"workspace");
 const redaction=typeof redactOutput==="function";
 return {...limits,verifierVersion,redactOutput,
  async authorize({id,contractSha256}){
   try{
    const {m}=await manifestFor(state,id,contractSha256,redaction);
    await trustedWorkspace(workspaceRoot,join(workspaceRoot,id));
    return m.input;
   }catch{return null;}
  },
  async verify({input,stages,round,taskId,signal}){
   const {m,c}=await manifestFor(state,input.id,input.contractSha256,redaction);
   const mode=modeFor(c);
   const workspace=await trustedWorkspace(workspaceRoot,input.workspace);
   const checks=[];
   const check=(kind,ok,detail)=>checks.push({kind,ok,detail});
   const required=c.completion_criteria;
   const stageIds=stages.map(s=>s.conversationId);
   const last=stages.slice(-2);
   const nativeOK=stages[0]?.role==="planner"&&last[0]?.role==="developer"&&last[1]?.role==="reviewer"&&
      new Set(stageIds).size===stageIds.length&&stages.every(s=>Number.isSafeInteger(s.submissionId)&&HEX.test(s.answerSha256));
   check("run_state",nativeOK&&required.run_state.outcome_ok.some(s=>["completed","done","succeeded"].includes(s)),"native owned stage receipts");
   const skills=c.capability_req?.skills??[];
   if(skills.length)check("required_skills",!!limits.rolePolicy?.assetsDigest&&skills.every(skill=>stages.some(s=>s.systematicSkill===skill&&roleSkills[s.role]===skill&&s.systematicAssetsSha256===limits.rolePolicy.assetsDigest&&HEX.test(s.systematicPolicySha256))),{required:skills,source:limits.rolePolicy?.sourceCommit??null});
   check("authorization",policySupported(c,m,redaction)&&(input.mode??"workspace_write")===mode,"canonical approved authority and immutable mode");
   check("forbidden",policySupported(c,m,redaction),{rules:c.forbidden_actions.map(a=>a.action),posture:mode,
     network:"isolated",hostCredentials:"not mounted",approvalAuthority:"outside candidate",
     outputRedaction:redaction?"operator-redaction-v1":"not configured",
     protectedContentScan:m.protectedContentScan??null});
   let tree;
   try{tree=await inventory(workspace);}catch{check("workspace",false,"unsafe or changing candidate tree");}
   if(tree){
    if(mode==="read_only")check("immutable_source",tree.digest===m.baseCandidateDigest,"candidate matches staged immutable source");
    for(let i=0;i<m.artifacts.length;i++){
     const a=m.artifacts[i],original=c.expected_artifacts[i];
     if(!original.must_exist)continue;
     try{
      const rel=relative(a.path);
      const actual=tree.files.get(rel);
      let ok=!!actual&&actual.bytes>=original.min_bytes&&
        (original.max_bytes===undefined||actual.bytes<=original.max_bytes)&&
        (original.sha256===undefined||actual.sha256===original.sha256);
      if(ok&&original.forbid_null_fields?.length){
       const parsed=JSON.parse(await readFile(join(workspace,rel),"utf8"));
       ok=parsed!==null&&typeof parsed==="object"&&!Array.isArray(parsed)&&
         original.forbid_null_fields.every(field=>parsed[field]!==null&&parsed[field]!==undefined);
      }
      check("artifact:"+i,ok,actual??"missing");
     }catch{check("artifact:"+i,false,"invalid or missing artifact");}
    }
    if(required.tests_pass&&!m.tests.length)check("tests",false,"required tests absent");
    for(let i=0;i<m.tests.length;i++){
     const t=m.tests[i];
     try{
      if(!Array.isArray(t.argv)||!t.argv.length||t.argv.some(x=>typeof x!=="string"))throw new Error("invalid argv");
      const workdir=relative(t.workdir,true);
      const command="cd -- "+quote(workdir)+" && exec "+t.argv.map(quote).join(" ");
      const result=await runSandboxed({root:workspaceRoot,workspace,command,timeoutMs:120000,signal});
      check("test:"+i,result.exitCode===0&&result.reason===null,{exitCode:result.exitCode,reason:result.reason,outputSha256:sha(result.output)});
     }catch{check("test:"+i,false,"test refused or unavailable");}
    }
    try{check("candidate_unchanged",(await inventory(workspace)).digest===tree.digest,"post-test tree identity");}
    catch{check("candidate_unchanged",false,"candidate changed");}
   }
   const needsReview=c.review_requirements.required||required.review_satisfied;
   let reviewOK=!needsReview;
   if(needsReview&&reviewChecker){
    try{const r=await reviewChecker({canonicalContract:m.canonicalContract,contractSha256:input.contractSha256});
      reviewOK=r?.contractSha256===input.contractSha256&&r?.status==="PASS";}
    catch{reviewOK=false;}
   }
   check("review",reviewOK,needsReview?"existing authorized review authority":"independent reviewer stage plus optional legacy review");
   const phaseResult=await phaseResultFor(input,stages,redactOutput);
   if(input.phaseResult)check("phase_result",!!phaseResult,"structured phase result bound to exact dispatch identity");
   const accepted=!!tree&&checks.every(x=>x.ok);
   const evidence={schema:"conductor.candidate-evidence/v1",id:input.id,contractSha256:input.contractSha256,
    taskId,baseSha:m.baseSha,candidateDigest:tree?.digest??null,mode,baseCandidateDigest:m.baseCandidateDigest??null,accepted,deliveryAcceptance:false,round,
    ...(phaseResult?{phaseResult}:{}),stages:stages.map(({role,round,conversationId,submissionId,answerSha256,systematicPolicySha256,systematicAssetsSha256,systematicSkill})=>({role,round,conversationId,submissionId,answerSha256,...(systematicPolicySha256?{systematicPolicySha256,systematicAssetsSha256,systematicSkill}:{})})),checks};
   const ref=await persistEvidence(state,evidence);
   return {accepted,contractSha256:input.contractSha256,evidence:[ref],
    reason:checks.filter(x=>!x.ok).map(x=>x.kind).join(", ")||"Verified candidate",
    retryable:reviewOK};
  }
 };
}
