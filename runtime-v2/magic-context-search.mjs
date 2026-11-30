/**
 * Read-only native Magic Context project-memory retrieval.
 * Reuse the existing Magic Context SQLite/FTS index and its upstream ranking
 * and tokenization rules, without loading Pi's host lifecycle or compaction.
 * Upstream: cortexkit/magic-context v0.46.0, 651c105a90934850bab21e8585e315e90aca7434,
 * packages/plugin/src/features/magic-context/memory/storage-memory-fts.ts.
 * MIT license: magic-context-LICENSE.txt.
 */
import {DatabaseSync} from "node:sqlite";
import {lstatSync,realpathSync} from "node:fs";
import {isAbsolute} from "node:path";
export const SOURCE_COMMIT="651c105a90934850bab21e8585e315e90aca7434";
export const SCHEMA_VERSION=95;
export function sanitizeFtsQuery(query){
 const tokens=query.replaceAll("\0"," ").split(/\s+/).filter(token=>token.length>0);
 return tokens.map(token=>`"${token.replace(/"/g,'""')}"`).join(" ");
}
export function relaxedFtsQuery(query){
 const tokens=[...new Set(query.match(/[\p{L}\p{N}_]+/gu)??[])].filter(token=>token.length>2||/\d/.test(token)).slice(0,16);
 return tokens.map(token=>`"${token.replace(/"/g,'""')}"`).join(" OR ");
}
export function queryProjectMemory(database,project,query,limit=10){
 if(typeof database!=="string"||!isAbsolute(database)||realpathSync(database)!==database)throw Error("Untrusted Magic Context database path");
 const st=lstatSync(database);
 if(!st.isFile()||st.isSymbolicLink()||st.uid!==process.getuid()||(st.mode&0o077)!==0)throw Error("Untrusted Magic Context database");
 if(!/^git:[0-9a-f]{40,64}$/.test(project)||typeof query!=="string"||!query.trim()||query.length>512||!Number.isSafeInteger(limit)||limit<1||limit>10)throw Error("Invalid project-memory request");
 const db=new DatabaseSync(database,{readOnly:true});
 try{
  db.exec("PRAGMA query_only=ON; PRAGMA busy_timeout=1000");
  const version=db.prepare("SELECT max(version) AS v FROM schema_migrations").get().v;
  if(version!==SCHEMA_VERSION)throw Error("Unsupported Magic Context schema");
  // Deliberately narrower than upstream cross-project visibility: the exact
  // authorized Git identity only. Never expose universe/ecosystem memories,
  // other project histories, flagged entries or superseded entries.
  const stmt=db.prepare("SELECT memories.id,memories.category,substr(memories.content,1,3000) AS content,memories.verification_status,memories.updated_at FROM memories_fts INNER JOIN memories ON memories.id=memories_fts.rowid WHERE memories.project_path=? AND memories.scope='project' AND memories.status IN ('active','permanent') AND (memories.expires_at IS NULL OR memories.expires_at>?) AND memories.verification_status!='flagged' AND memories.superseded_by_memory_id IS NULL AND memories_fts MATCH ? ORDER BY bm25(memories_fts),memories.updated_at DESC,memories.id ASC LIMIT ?");
  const now=Date.now();
  let rows=stmt.all(project,now,sanitizeFtsQuery(query),limit);
  if(!rows.length){const relaxed=relaxedFtsQuery(query);if(relaxed)rows=stmt.all(project,now,relaxed,limit);}
  return rows;
 }finally{db.close();}
}
