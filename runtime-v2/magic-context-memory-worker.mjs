/** Stable public headless package entry; no legacy extension lifecycle. */
import {executeHeadlessProjectMemory} from "@cortexkit/pi-magic-context/headless-project-memory";
let raw="";
try{
 for await(const chunk of process.stdin){raw+=chunk;if(Buffer.byteLength(raw)>16384)throw Error("Oversized request");}
 const result=await executeHeadlessProjectMemory(JSON.parse(raw));
 process.stdout.write(JSON.stringify(result));
}catch{process.exitCode=1;}
