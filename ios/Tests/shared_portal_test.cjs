const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const template = fs.readFileSync(path.join(__dirname, "../Qunbit/SharedPortal.js"), "utf8");
const source = template.replace("__QUNBIT_PINNED_HOST__", "fixture.tailtest.ts.net");
const flush = () => new Promise(resolve => setImmediate(resolve));
function fixture(hash="", pathname="/aportacion.html", hostname="fixture.tailtest.ts.net") {
  const nodes = new Map(), calls = [];
  function el(id) {
    if (!nodes.has(id)) nodes.set(id, {id, hidden:true, disabled:false, textContent:"", valueAsNumber:4,
      append(child){if(child?.id) nodes.set(child.id,child);}});
    return nodes.get(id);
  }
  const doc = {readyState:"complete",getElementById:el,createTextNode:text=>({text}),
    createElement:()=>({hidden:false,disabled:false,textContent:""})};
  const state = {mode:"off",hourly:4,model:false,working:false,busy:false};
  const channel = {async postMessage(req){calls.push(req);if(req.action==="enable")state.mode="on";if(req.action==="disable")state.mode="off";
    if(req.action==="limits"){state.hourly=req.hourly;state.model=req.model;}
    return {...state};}};
  const ctx = {document:doc,location:{protocol:"https:",hostname,port:"",pathname,search:"",hash},
    window:{webkit:{messageHandlers:{qunbitCompute:channel}},addEventListener(){}},
    setInterval(){return 1},clearInterval(){},console};
  vm.runInNewContext(source,ctx);
  return {el,calls,state};
}
test("shared compute page uses native worker, never silently enrolls",async()=>{
 const x=fixture();await flush();await flush();
 assert.deepEqual(x.calls.map(v=>v.action),["status","refresh"]);
 assert.equal(x.el("enable").hidden,false);
 assert.equal(x.el("allow-model").disabled,true);
 assert.equal(x.el("compute-thanks").hidden,false);
 x.el("enable").onclick({isTrusted:false});await flush();
 assert.equal(x.state.mode,"off");
 x.el("enable").onclick({isTrusted:true});await flush();
 assert.equal(x.state.mode,"on");
 assert.equal(x.el("disable").hidden,false);
 x.el("hourly").valueAsNumber=8;x.el("allow-model").checked=true;x.el("save-limits").onclick({isTrusted:true});await flush();
 assert.equal(x.state.hourly,8);assert.equal(x.state.model,true);
 x.el("disable").onclick({isTrusted:true});await flush();
 assert.equal(x.state.mode,"off");
});
test("no native bridge use on owner panel, other origins or account views",async()=>{
 for(const x of [fixture("#panel"),fixture("","/mi-cuenta.html"),fixture("","/aportacion.html","other.test"),fixture("","/aportacion.html","qunbit-relay.onrender.com"),fixture("","/aportacion.html","other.tailtest.ts.net")]){
  await flush();assert.equal(x.calls.length,0);
 }
});
