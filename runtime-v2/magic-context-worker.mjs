import {queryProjectMemory} from "./magic-context-search.mjs";
let raw="";
process.stdin.setEncoding("utf8");
for await(const chunk of process.stdin){raw+=chunk;if(raw.length>8192)throw Error("Invalid memory request");}
try{
 const r=JSON.parse(raw);
 console.log(JSON.stringify({rows:queryProjectMemory(r.database,r.project,r.query,r.limit)}));
}catch{process.exitCode=1;}
