/** Immutable data-only Systematic role guidance; never installs legacy Pi plugins. */
import {readFileSync,lstatSync} from "node:fs";
import {createHash} from "node:crypto";
import {join} from "node:path";
import {fileURLToPath} from "node:url";
import {defineTool} from "@earendil-works/pi-durable";
const sha=b=>createHash("sha256").update(b).digest("hex");
const roles=["planner","developer","reviewer"];
export const roleSkills=Object.freeze({planner:"ce-plan",developer:"ce-work",reviewer:"ce-review"});
export const nativeSkills=Object.freeze(Object.values(roleSkills));
const root=fileURLToPath(new URL("./systematic-assets/",import.meta.url));
export function loadSystematicPolicy(){
 const raw=readFileSync(join(root,"manifest.json"));
 const m=JSON.parse(raw);
 if(m.schema!=="conductor.systematic-assets/v1"||!/^[a-f0-9]{40}$/.test(m.sourceCommit))throw new Error("Invalid Systematic asset manifest");
 const data=new Map();
 for(const [path,hash] of Object.entries(m.files)){
  if(!/^(?:[A-Za-z0-9_-]+\/)*[A-Za-z0-9_.-]+$/.test(path)||path.split("/").some(x=>x==="."||x===".."))throw new Error("Invalid Systematic asset path");
  const file=join(root,path), st=lstatSync(file);
  if(!st.isFile()||st.isSymbolicLink()||st.size>256000)throw new Error("Invalid Systematic asset file");
  const bytes=readFileSync(file);
  if(sha(bytes)!==hash)throw new Error("Systematic asset hash mismatch: "+path);
  data.set(path,bytes.toString("utf8"));
 }
 const contexts={},tools={};
 for(const role of roles){
  const {skill,persona}=m.roles[role];
  if(skill!==roleSkills[role]||!/^systematic-[a-z0-9-]+\.md$/.test(persona))throw new Error("Invalid Systematic role mapping");
  const main="skills/"+skill+"/SKILL.md", person="pi-agents/"+persona;
  if(!data.has(main)||!data.has(person))throw new Error("Missing Systematic role assets");
  const allowed=[...data.keys()].filter(x=>x===person||x.startsWith("skills/"+skill+"/"));
  const toolName="systematic_"+role+"_reference";
  contexts[role]="Systematic role guidance (source "+m.sourceCommit+"). Conductor's durable stage, contract, role permissions and independent verifier take precedence. Do not invoke legacy orchestrators, spawn agents, publish, commit, request interactive confirmation, or use tools absent from the current role. Adapt the skill to the authorized task; report unavailable steps as limitations, not completed work.\nPersona "+persona+":\n"+data.get(person)+"\nSkill "+skill+":\n"+data.get(main)+"\nRead applicable data-only references with "+toolName+". Available references: "+JSON.stringify(allowed);
  tools[role]=defineTool({name:toolName,description:"Read pinned Systematic guidance for this role only. No workspace or host access.",parameters:{type:"object",properties:{path:{type:"string",enum:allowed},offset:{type:"integer",minimum:0}},required:["path"],additionalProperties:false},callers:["model"],replay:"safe",executionMode:"sequential",
   async execute(args){if(!allowed.includes(args.path)||!Number.isSafeInteger(args.offset??0)||(args.offset??0)<0)throw new Error("Systematic reference not allowed");
    const text=data.get(args.path),offset=args.offset??0,end=Math.min(text.length,offset+16000);
    return {output:[{type:"text",text:JSON.stringify({text:text.slice(offset,end),offset,nextOffset:end,eof:end>=text.length})}]};}});
 }
 return Object.freeze({digest:sha(raw),assetsDigest:sha(raw),skills:roleSkills,sourceCommit:m.sourceCommit,contexts:Object.freeze(contexts),tools:Object.freeze(tools)});
}
