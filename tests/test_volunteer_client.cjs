const {test} = require("node:test");
const assert = require("node:assert/strict");
const {runInNewContext} = require("node:vm");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {webcrypto} = require("node:crypto");

const source = readFileSync(join(__dirname,"../dashboard/aportacion.js"),"utf8");
function client(agent, hash="") {
  const nodes = new Map(), memory = new Map(), calls = [];
  const element = name => {
    if (!nodes.has(name)) nodes.set(name, {hidden:true, append(){}, replaceChildren(){}});
    return nodes.get(name);
  };
  const data = {claim:{job:{id:"a".repeat(32), token:"b".repeat(64), kind:"public_return_summary_v1",
    payload:{returns_bp:[4,-7,0,9]}, expires:Date.now()/1000+30}}, enroll:{enrolled:true}, revoke:{revoked:true}, complete:{accepted:true}};
  const count={tasks:1,numerical_tasks:1,returns:4,forecasts:0};
  data.totals={as_of:Date.now()/1000,global_total:count,mine:null};
  data.stats={as_of:Date.now()/1000,global_total:count,mine:count};
  runInNewContext(source, {
    window:{addEventListener(){}}, document:{getElementById:element}, navigator:{userAgent:agent, hardwareConcurrency:6},
    crypto:webcrypto, location:{hash}, setInterval(){}, clearInterval(){}, AbortSignal,
    localStorage:{getItem:k=>memory.get(k), setItem:(k,v)=>memory.set(k,v), removeItem:k=>memory.delete(k)},
    async fetch(url, options) {
      const action = url.split("/").pop();
      calls.push({action, credentials:options.credentials, body:options.body && JSON.parse(options.body)});
      return {ok: action!=="report",status:action==="report"?401:200, json:async()=>data[action]||{error:"Inicia sesión"}};
    }
  });
  return {element, calls, memory};
}
test("browser only contributes after affirmative enrollment, omits accounts on work, revokes", async () => {
  const {element, calls, memory} = client("Browser");
  assert.deepEqual(calls.map(c=>c.action),["totals"]);
  await element("enable").onclick();
  const workCalls=calls.filter(c=>["enroll","claim","complete"].includes(c.action));
  assert.deepEqual(workCalls.map(c=>c.action),["enroll","claim","complete"]);
  const [enroll, claim, complete] = workCalls;
  assert.equal(enroll.credentials,"same-origin");
  assert.equal(enroll.body.cores,"5-8");
  assert.equal(enroll.body.consent,true);
  assert.match(enroll.body.credential,/^[a-f0-9]{64}$/);
  assert.equal(claim.credentials,"omit");
  assert.equal(complete.credentials,"omit");
  assert.deepEqual(complete.body.result,{count:4,minimum_bp:-7,maximum_bp:9,sum_bp:6,positive:2});
  await element("refresh-compute").onclick();
  const stats=calls.find(c=>c.action==="stats");
  assert.equal(stats.credentials,"omit");
  assert.match(element("my-compute").textContent,/4 rendimientos/);
  assert.match(element("global-compute").textContent,/4 rendimientos/);
  await element("disable").onclick();
  assert.equal(calls.find(c=>c.action==="revoke").credentials,"omit");
  assert.equal(memory.size,0);
  assert.equal(element("enable").hidden,false);
});
test("iOS presents native control and leaves browser worker dormant", () => {
  const {element,calls,memory} = client("iPhone QunbitIOS/1.0");
  assert.match(element("conditions").textContent,/barra de la app/);
  assert.deepEqual(calls,[]);
  assert.equal(memory.size,0);
  assert.equal(element("enable").onclick,undefined);
});
test("private reports use signed-in context and show authorization failure", async () => {
  const {element,calls} = client("Browser","#panel");
  await element("refresh").onclick();
  assert.equal(calls[0].credentials,"same-origin");
  assert.equal(element("summary").textContent,"Inicia sesión");
  assert.equal(element("volunteer").hidden,true);
});
