const test=require("node:test");
const assert=require("node:assert/strict");
const create=require("../dashboard/qwen-peer.js");

function setup(){
  let now=100000,active=true,owner="owner",raw;
  const calls=[],job={id:"a".repeat(32),token:"b".repeat(64),expires:200,kind:"public_direction_5m_v1",payload:{prompt:"Public BTC/CHF returns"}};
  const bridge={status(){},peer(){},general:()=>active?"on":"off",capacity:()=>({protocol:1,context_tokens:2048}),
    publicDirection:v=>{raw=JSON.parse(v);}};
  const w=create({bridge:()=>bridge,session:()=>owner,clock:()=>now,randomId:()=>"test",
    api:async(_,b)=>{calls.push(b);return b.action==="peer_task_general"?{task:null,general:job}:{accepted:true};}});
  return {w,calls,job,raw:()=>raw,activate:async()=>{await w.tick();w.onLocal({status:"ready",deviceId:"native"});await w.tick();},
    setActive:v=>active=v,setTime:v=>now=v,setOwner:v=>owner=v};
}
test("native public direction is returned against its signed lease and never becomes a private vote",async()=>{
  const x=setup();await x.activate();
  assert.deepEqual(x.raw(),{id:"public-test",context:x.job.payload.prompt,expires:200});
  assert.equal(x.calls[0].capacity.context_tokens,2048);
  x.setTime(120000);await x.w.tick();assert.equal(x.calls[1].action,"peer_task");
  x.w.onLocal({id:"public-test",status:"answer",text:"DOWN"});await new Promise(setImmediate);
  assert.deepEqual(x.calls[2],{action:"general_result",device_id:"native",task_id:x.job.id,token:x.job.token,result:{direction:"DOWN"}});
});
test("expired, revoked, logged-out and invalid public results cannot be submitted",async()=>{
  for(const scenario of ["expired","revoked","logout","invalid"]){
    const x=setup();await x.activate();
    if(scenario==="expired")x.setTime(200000);
    if(scenario==="revoked")x.setActive(false);
    if(scenario==="logout"){x.setOwner(null);x.w.reset();}
    x.w.onLocal({id:"public-test",status:"answer",text:scenario==="invalid"?"PASS":"FLAT"});
    await new Promise(setImmediate);
    assert.ok(x.calls.every(c=>c.action!=="general_result" && c.action!=="peer_vote"));
  }
});
