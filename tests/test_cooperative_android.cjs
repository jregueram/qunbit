"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const create=require("../dashboard/qwen-peer.js");

function device({consent="on",background="off",assignment={},clock=1000,serverError=null}={}){
  const calls=[],native=[];
  const local={general:()=>consent, background:()=>background, status(){}, peer:raw=>native.push(JSON.parse(raw))};
  const peer=create({
    api:async (_,body)=>{
      calls.push(body);
      if(serverError)throw serverError;
      return body.action==="general_result"?{accepted:true}:assignment;
    },
    bridge:()=>local,session:()=>"test-session",clock:()=>clock,randomId:()=>"stable",
  });
  return {calls,native,async tick(){
    await peer.tick();
    peer.onLocal({status:"ready",deviceId:"fixture"});
    await peer.tick();
  }};
}

const publicJob={id:"1".repeat(32),token:"2".repeat(64),kind:"public_return_summary_v1",expires:20,
                 payload:{returns_bp:[100,-99,0,5]}};

test("opted in Android computes exactly one verified public job",async()=>{
  const d=device({assignment:{task:null,general:publicJob}}); await d.tick();
  assert.equal(d.calls[0].action,"peer_task_general");
  assert.deepEqual(d.calls[1].result,{count:4,minimum_bp:-99,maximum_bp:100,sum_bp:6,positive:2});
  assert.equal(d.calls[1].action,"general_result");
  assert.equal(d.native.length,0);
});

test("no consent and expired assignments never send a public result",async()=>{
  const off=device({consent:"off",assignment:{general:publicJob}}); await off.tick();
  assert.deepEqual(off.calls.map(row=>row.action),["peer_task"]);
  const busy=device({background:"on",consent:"off"}); await busy.tick();
  assert.equal(busy.calls.length,0);
  const expired=device({clock:21000,assignment:{general:publicJob}}); await expired.tick();
  assert.deepEqual(expired.calls.map(row=>row.action),["peer_task_general"]);
});

test("background handles paper while the foreground completes a public job only once",async()=>{
  const mixed={task:{id:"7",prompt:"issued to native",token:"x",expires:20},general:publicJob};
  for(const [assignment,actions] of [
    [{general:publicJob}, ["general_task","general_result"]],
    [mixed, ["general_task"]]
  ]){
    const d=device({background:"on",assignment});
    await d.tick();
    assert.deepEqual(d.calls.map(c=>c.action),actions);
    assert.equal(d.native.length,0);
    assert.deepEqual(d.calls[0],{action:"general_task",device_id:"fixture"});
  }
});

test("older servers leave background paper to native when the general-only action is absent",async()=>{
  const d=device({background:"on",serverError:{status:400}});
  await d.tick();
  assert.deepEqual(d.calls.map(c=>c.action),["general_task"]);
  assert.equal(d.native.length,0);
});

test("paper work takes priority even if a server includes both",async()=>{
  const d=device({assignment:{task:{id:"1",prompt:"Fixtura paper",token:"mock",expires:20},general:publicJob}});
  await d.tick();
  assert.equal(d.native.length,1);
  assert.equal(d.native[0].context,"Fixtura paper");
  assert.deepEqual(d.calls.map(row=>row.action),["peer_task_general"]);
});

test("concurrent refresh and opt-out during a general-only lease never send a result",async()=>{
  let consent="on", finish;
  const calls=[];
  const local={status(){},background:()=>"on",general:()=>consent,peer:()=>assert.fail("Unexpected native review")};
  const peer=create({bridge:()=>local,session:()=>"owner",clock:()=>1000,api:async (_,body)=>{
    calls.push(body.action);
    return new Promise(resolve=>{finish=resolve;});
  }});
  await peer.tick();
  peer.onLocal({status:"ready",deviceId:"fixture"});
  const pending=peer.tick();
  await peer.tick();
  consent="off";
  finish({general:publicJob});
  await pending;
  assert.deepEqual(calls,["general_task"]);
});
