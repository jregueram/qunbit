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

test("forwards valid native measurement with the corresponding vote",async()=>{
  for(const ms of [4287,undefined,-3,180001,2.4]){
    const x=setup();await x.ready();
    x.worker.onLocal({id:"peer-request",status:"answer",text:"PASS",inference_ms:ms});
    await new Promise(setImmediate);
    assert.equal(x.calls[1].opinion,"PASS");
    assert.equal(x.calls[1].inference_ms,ms===4287?4287:undefined);
  }
});

test("finishes abstained, invalid, failed and late work with one authenticated observation",async()=>{
  for(const [status,text,now,expected] of [
    ["answer","ABSTAIN",120000,"abstained"], ["answer","?",120000,"error"],
    ["error","device interrupted",120000,"error"], ["answer","WAIT",150000,"late"]
  ]) {
    const x=setup();
    await x.ready();
    x.setTime(now);
    // Polling at expiry must keep the in-flight callback paired with its original lease.
    await x.worker.tick();
    x.worker.onLocal({id:"peer-request",status,text,inference_ms:status==="error"?undefined:2400});
    await new Promise(setImmediate);
    assert.equal(x.calls.length,2);
    assert.deepEqual(x.calls[1],{action:"peer_observation",status:expected,device_id:"device-1",task_id:"42",
      token:"lease",...(status==="error"?{}:{inference_ms:2400})});
    assert.ok(x.calls.every(c=>!("opinion" in c)));
  }
});

test("logout invalidates an outstanding observation just like a vote",async()=>{
  const x=setup();
  await x.ready();
  x.setOwner(null);
  x.worker.reset();
  x.worker.onLocal({id:"peer-request",status:"answer",text:"ABSTAIN",inference_ms:1200});
  await new Promise(setImmediate);
  assert.deepEqual(x.calls.map(body=>body.action),["peer_task"]);
});
