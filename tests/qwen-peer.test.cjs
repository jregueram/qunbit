const test=require("node:test");
const assert=require("node:assert/strict");
const create=require("../dashboard/qwen-peer.js");
function setup(){
  let now=100000,owner="session",prompt;
  const calls=[];
  const job={id:"42",expires:145,prompt:"Caso paper",token:"lease"};
  const bridge={status(){},peer(raw){prompt=JSON.parse(raw);}};
  const worker=create({api:async(_,body)=>{calls.push(body);return body.action==="peer_task"?{task:job}:{accepted:true};},
    bridge:()=>bridge,session:()=>owner,clock:()=>now,randomId:()=>"request"});
  return {worker,calls,job,ready:async()=>{await worker.tick();worker.onLocal({status:"ready",deviceId:"device-1"});await worker.tick();},
    getPrompt:()=>prompt,setTime:n=>now=n,setOwner:n=>owner=n};
}
test("submits only an identified verdict for the unexpired lease",async()=>{
  const x=setup();await x.ready();assert.equal(x.getPrompt().context,x.job.prompt);
  x.worker.onLocal({id:"unrelated",status:"answer",text:"WAIT"});
  assert.equal(x.calls.length,1);
  x.worker.onLocal({id:"peer-request",status:"answer",text:"WAIT"});
  await new Promise(setImmediate);
  assert.deepEqual(x.calls[1],{action:"peer_vote",device_id:"device-1",task_id:"42",opinion:"WAIT",token:"lease"});
  assert.match(x.worker.status(),/esperar/);
});
test("an abstention, malformed reply, logout or expiry never casts a vote",async()=>{
  for(const sample of ["ABSTAIN","PASS and WAIT","expired","logout"]){
    const x=setup();await x.ready();
    if(sample==="expired")x.setTime(150000);
    if(sample==="logout"){x.setOwner(null);x.worker.reset();}
    x.worker.onLocal({id:"peer-request",status:"answer",text:["expired","logout"].includes(sample)?"PASS":sample});
    await new Promise(setImmediate);
    assert.ok(x.calls.every(c=>c.action!=="peer_vote"));
  }
});
test("visible receipt acknowledged once even across repeated renders",async()=>{
  const calls=[];
  const worker=create({api:async(_,body)=>{calls.push(body);return {accepted:true};},bridge:()=>null,session:()=>"owner"});
  await worker.acknowledge("market-9");
  assert.equal(calls.length,0);
  worker.onLocal({status:"ready",deviceId:"device-1"});
  await Promise.all([worker.acknowledge("market-9"),worker.acknowledge("market-9")]);
  await worker.acknowledge("market-9");
  assert.deepEqual(calls,[{action:"peer_render",device_id:"device-1",receipt_id:"market-9"}]);
});
