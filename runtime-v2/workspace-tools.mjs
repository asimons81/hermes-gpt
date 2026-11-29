/** Linux workspace execution for V2 role agents.
 *
 * No ambient host environment, credentials, home, network or arbitrary host
 * mounts. Each tool has a fixed read-only or writable workspace permission.
 * Production still requires service-level cgroups and trusted workspace staging
 * (no external hardlinks, nested mounts, special files or shared checkout).
 * Mutating commands are deliberately replay-unsafe; interruption is visible.
 */
import { spawn } from "node:child_process";
import { constants } from "node:fs";
import { lstat, realpath, open, readdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { join, resolve, dirname, basename } from "node:path";
import { defineTool, defineExtension } from "@earendil-works/pi-durable";

const SAFE_ID=/^[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]$/;
const MAX_OUTPUT=64*1024;

export async function trustedWorkspace(root,candidate) {
  const canonical=resolve(root);
  const st=await lstat(canonical);
  if(!st.isDirectory()||st.isSymbolicLink()||st.uid!==process.getuid()||
     (st.mode&0o077)!==0||await realpath(canonical)!==canonical)
    throw new Error("Workspace root must be private and canonical");
  if(typeof candidate!=="string"||dirname(candidate)!==canonical||!SAFE_ID.test(basename(candidate)))
    throw new Error("Workspace must be one authorized mission directory");
  const ws=await lstat(candidate);
  if(!ws.isDirectory()||ws.isSymbolicLink()||ws.uid!==process.getuid()||
     (ws.mode&0o077)!==0||await realpath(candidate)!==candidate)
    throw new Error("Workspace directory must be private and canonical");
  return candidate;
}

export async function runSandboxed({root,workspace,command,writable=false,timeoutMs=120000,signal}) {
  if(typeof command!=="string"||!command.trim()||command.length>16000||
     !Number.isSafeInteger(timeoutMs)||timeoutMs<100||timeoutMs>120000)
    throw new Error("Invalid sandbox command or timeout");
  const target=await trustedWorkspace(root,workspace);
  if(signal?.aborted) return {exitCode:null,reason:"aborted",output:"",truncated:false};
  // The command is an argument to a shell INSIDE the namespace. Host paths and
  // mount flags are never taken from model input. No unsandboxed fallback.
  const args=["--unshare-all","--die-with-parent","--new-session","--cap-drop","ALL",
    "--clearenv","--ro-bind","/usr","/usr","--symlink","usr/bin","/bin",
    "--symlink","usr/lib","/lib","--symlink","usr/lib64","/lib64",
    "--proc","/proc","--dev","/dev","--tmpfs","/tmp","--dir","/tmp/home",
    writable?"--bind":"--ro-bind",target,"/workspace",
    "--setenv","PATH","/usr/bin:/bin","--setenv","HOME","/tmp/home",
    "--setenv","LANG","C.UTF-8","--setenv","GIT_CONFIG_NOSYSTEM","1",
    "--setenv","GIT_TERMINAL_PROMPT","0","--chdir","/workspace",
    "/usr/bin/prlimit","--nofile=256","--fsize=67108864","--cpu=120","--",
    "/usr/bin/bash","--noprofile","--norc","-c",command];
  return new Promise((resolveResult,reject)=>{
    const proc=spawn("/usr/bin/bwrap",args,{env:{PATH:"/usr/bin:/bin"},stdio:["ignore","pipe","pipe"],detached:true});
    let reason=null,bytes=0,truncated=false;
    const chunks=[];
    const collect=chunk=>{
      const room=MAX_OUTPUT-bytes;
      if(room>0){const kept=chunk.subarray(0,room);chunks.push(kept);bytes+=kept.length;}
      if(chunk.length>room)truncated=true;
    };
    proc.stdout.on("data",collect);proc.stderr.on("data",collect);
    function stop(why){
      if(reason)return;
      reason=why;
      try{process.kill(-proc.pid,"SIGKILL");}catch(error){if(error.code!=="ESRCH")proc.kill("SIGKILL");}
    }
    const abort=()=>stop("aborted");
    const timer=setTimeout(()=>stop("timeout"),timeoutMs);
    signal?.addEventListener("abort",abort,{once:true});
    if(signal?.aborted)abort();
    const cleanup=()=>{clearTimeout(timer);signal?.removeEventListener("abort",abort);};
    proc.once("error",error=>{cleanup();reject(error);});
    proc.once("close",(code,killed)=>{
      cleanup();
      resolveResult({exitCode:code,reason:reason??(killed?"signal":null),
        output:Buffer.concat(chunks).toString("utf8"),truncated});
    });
  });
}

// Existing Python operator redaction policy is the canonical filter. No
// unfiltered tool output is returned if the helper fails or is unavailable.
export async function operatorRedact(value){
  if(typeof value!=="string"||Buffer.byteLength(value)>131072)throw new Error("Output exceeds filter bound");
  const helper=join(dirname(fileURLToPath(import.meta.url)),"..","operator_conductor_v2_redact.py");
  return new Promise((resolve,reject)=>{
    const child=spawn("/usr/bin/python3",["-B",helper],{stdio:["pipe","pipe","ignore"],env:{PATH:"/usr/bin:/bin",LANG:"C.UTF-8"}});
    let output="",failed=false;
    const timer=setTimeout(()=>{failed=true;child.kill("SIGKILL");},5000);
    child.stdout.setEncoding("utf8");
    child.stdout.on("data",chunk=>{output+=chunk;if(Buffer.byteLength(output)>131072){failed=true;child.kill("SIGKILL");}});
    child.stdin.on("error",()=>{failed=true;});
    child.once("error",error=>{clearTimeout(timer);reject(error);});
    child.once("close",code=>{clearTimeout(timer);if(failed||code!==0)reject(new Error("Operator output filter unavailable"));else resolve(output);});
    child.stdin.end(value);
  });
}

export function createWorkspaceTools({workspaceRoot,redactOutput=operatorRedact}) {
  async function filtered(value){
    if(typeof redactOutput!=="function")throw new Error("Output filter unavailable");
    const filtered=await redactOutput(value);
    if(typeof filtered!=="string"||Buffer.byteLength(filtered)>131072)throw new Error("Output filter failed");
    return filtered;
  }
  async function target(api,context,path){
    const agent=await api.agent(context);
    const root=await trustedWorkspace(workspaceRoot,agent.cwd);
    if(path==="." )return root;
    if(typeof path!=="string"||!path||path.includes("\\")||path.split("/").some(p=>!p||p==="."||p===".."))
      throw new Error("Invalid relative workspace path");
    const file=join(root,path);
    if(await realpath(file)!==file)throw new Error("Workspace symlinks are not permitted");
    return file;
  }
  const read=defineTool({name:"workspace_read",description:"Read a bounded UTF-8 text file from the authorized immutable workspace. No shell.",
    parameters:{type:"object",properties:{path:{type:"string"},offset:{type:"integer",minimum:0},maxBytes:{type:"integer",minimum:1,maximum:32768}},required:["path"],additionalProperties:false},
    callers:["model"],replay:"safe",executionMode:"sequential",
    async execute(args,api,context){
      const file=await target(api,context,args.path);
      const fd=await open(file,constants.O_RDONLY|constants.O_NOFOLLOW|constants.O_NONBLOCK);
      try{
        const before=await fd.stat();
        if(!before.isFile()||before.nlink!==1||before.uid!==process.getuid())throw new Error("Unsafe workspace file");
        const bytes=Buffer.alloc(args.maxBytes??32768);
        const offset=args.offset??0;
        const n=(await fd.read(bytes,0,bytes.length,offset)).bytesRead;
        const after=await fd.stat();
        if(before.ino!==after.ino||before.size!==after.size||before.mtimeMs!==after.mtimeMs||before.ctimeMs!==after.ctimeMs)throw new Error("Workspace file changed");
        const text=bytes.subarray(0,n).toString("utf8");
        return {output:[{type:"text",text:JSON.stringify({text:await filtered(text),offset,bytes:n,eof:offset+n>=after.size})}]};
      }finally{await fd.close();}
    }});
  const list=defineTool({name:"workspace_list",description:"List a bounded directory in the immutable workspace. No shell.",
    parameters:{type:"object",properties:{path:{type:"string"}},required:["path"],additionalProperties:false},
    callers:["model"],replay:"safe",executionMode:"sequential",
    async execute(args,api,context){
      const file=await target(api,context,args.path);
      const st=await lstat(file);
      if(!st.isDirectory()||st.isSymbolicLink())throw new Error("Expected workspace directory");
      const entries=(await readdir(file,{withFileTypes:true})).sort((a,b)=>a.name<b.name?-1:a.name>b.name?1:0);
      return {output:[{type:"text",text:await filtered(JSON.stringify({entries:entries.slice(0,256).filter(e=>e.isFile()||e.isDirectory()).map(e=>({name:e.name,kind:e.isDirectory()?"directory":"file"})),truncated:entries.length>256}))}]};
    }});
  function make(name,writable){
    return defineTool({
      name,description:writable
        ?"Run a bounded command in this mission's isolated writable checkout. No network or host credentials."
        :"Inspect the mission's isolated read-only checkout. No network, host credentials or checkout modifications.",
      parameters:{type:"object",properties:{command:{type:"string"},timeoutMs:{type:"integer",minimum:100,maximum:120000}},required:["command"],additionalProperties:false},
      callers:["model"],replay:"unsafe",executionMode:"sequential",
      async execute(args,api,context){
        const agent=await api.agent(context);
        const result=await runSandboxed({root:workspaceRoot,workspace:agent.cwd,
          command:args.command,writable,timeoutMs:args.timeoutMs??120000,signal:context.abortSignal});
        result.output=await filtered(result.output);
        return {output:[{type:"text",text:JSON.stringify(result)}],isError:result.exitCode!==0||result.reason!==null};
      },
    });
  }
  const inspect=make("workspace_inspect",false);
  const develop=make("workspace_develop",true);
  return {extension:defineExtension({name:"conductor-workspace",tools:[inspect,develop,read,list]}),
    roleTools:{planner:[inspect],developer:[develop],reviewer:[inspect]},readOnlyTools:[read,list]};
}
