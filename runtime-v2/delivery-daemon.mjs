/** Candidate-only daemon: no legacy dispatch or publication authority. */
import { spawn } from "node:child_process";
import { resolve,dirname,join } from "node:path";
import {homedir} from "node:os";
import { fileURLToPath } from "node:url";
import { openConductorService } from "./native-service.mjs";
import {loadSystematicPolicy} from "./systematic-policy.mjs";
import { createContractDeliveryConfig } from "./contract-verifier.mjs";

process.umask(0o077);
if(process.argv.length!==4)throw new Error("Usage: node delivery-daemon.mjs PRIVATE_STATE_DIR HERMES_ROOT");
const stateDirectory=resolve(process.argv[2]);
const hermesRoot=resolve(process.argv[3]);
const checker=join(dirname(fileURLToPath(import.meta.url)),"..","operator_conductor_v2_review_check.py");
async function reviewChecker(input){
 return new Promise((resolve,reject)=>{
  const proc=spawn("/usr/bin/python3",["-B",checker,"--hermes-root",hermesRoot],{stdio:["pipe","pipe","ignore"],env:{PATH:"/usr/bin:/bin",HOME:process.env.HOME??"/nonexistent",LANG:"C.UTF-8"}});
  let output="",failed=false;
  const timer=setTimeout(()=>{failed=true;proc.kill("SIGKILL");},15000);
  proc.stdout.setEncoding("utf8");
  proc.stdout.on("data",chunk=>{output+=chunk;if(output.length>16384){failed=true;proc.kill("SIGKILL");}});
  proc.stdin.on("error",()=>{failed=true;});
  proc.once("error",error=>{clearTimeout(timer);reject(error);});
  proc.once("close",code=>{
   clearTimeout(timer);
   if(failed||code!==0){reject(new Error("Existing review authority unavailable"));return;}
   try{resolve(JSON.parse(output));}catch(error){reject(error);}
  });
  proc.stdin.end(JSON.stringify(input));
 });
}
const service=await openConductorService({stateDirectory,deliveryConfig:createContractDeliveryConfig({
 stateDirectory,reviewChecker,rolePolicy:loadSystematicPolicy(),enableAft:true,magicContextDatabase:join(homedir(),".local/share/cortexkit/magic-context/context.db"),verifierVersion:"candidate-contract-v1",maxRounds:3,maxActive:4,stageTimeoutMs:300000
})});
console.log(JSON.stringify({ready:true,mode:"candidate-only",socket:service.socketPath}));
let closing=false;
async function stop(){
 if(closing)return;
 closing=true;
 try{await service.close();process.exitCode=0;}
 catch{process.exitCode=1;}
}
process.on("SIGTERM",stop);
process.on("SIGINT",stop);
