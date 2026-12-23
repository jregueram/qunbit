const {Worker}=require("node:worker_threads");
const assert=require("node:assert/strict"), fs=require("node:fs");
const js=fs.readFileSync("dashboard/aportacion.js","utf8");
const solve=Function(js.slice(js.indexOf("  function solve("),js.indexOf("  function scheduleWork"))+";return solve")();
const workers=Array.from({length:4},()=>new Worker(`
const {parentPort}=require("node:worker_threads");
global.self={postMessage:x=>parentPort.postMessage(x)};
${js}
parentPort.on("message",data=>self.onmessage({data}));
`,{eval:true}));
(async()=>{
 for(let i=0;i<110;i++){
  for(const job of [
   {kind:"public_history_5m_v1",payload:{returns_bp:Array.from({length:32+i},(_,j)=>j*i%103-50)}},
   {kind:"public_news_overlap_v1",payload:{rows:Array.from({length:1+i%48},(_,j)=>[j%32,j%5,j%7])}}
  ]){
   const parts=await Promise.all(workers.map((w,lane)=>new Promise(resolve=>{
    w.once("message",resolve);w.postMessage({job,lane,width:4});
   })));
   assert.deepEqual(solve(job,true,parts),solve(job,true));
  }
 }
 console.log("220 equivalent jobs across threads",workers.map(w=>w.threadId));
})().finally(()=>workers.forEach(w=>w.terminate()));