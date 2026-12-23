const {test} = require("node:test");
const assert = require("node:assert/strict");
const {runInNewContext} = require("node:vm");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");

const src=readFileSync(join(__dirname,"../dashboard/app.js"),"utf8");
const start=src.indexOf("  const privateAndroid =");
const end=src.indexOf("  async function start(",start);
assert.ok(start>0 && end>start);

function setup(host="https://machine.network.ts.net",agent="Android QunbitUpdates/1") {
  const url=new URL(host);
  const notice={hidden:true,dataset:{},children:[],append(...args){this.children=args}};
  const fixture={version:"2026.12.21.19",reloads:0,queries:0,fields:[]};
  const config=()=>({origin:url.origin,mode:"paper",engine_connected:true,ai_engine_version:fixture.version,
                    verified_android_release:{versionName:"2.0.0-beta.92"}});
  const context={
    navigator:{userAgent:agent},pending:false,accountBusy:false,fundIntent:null,exportsInProgress:new Set(),
    location:{hostname:url.hostname,protocol:url.protocol,origin:url.origin,port:url.port,
              reload(){fixture.reloads++;}},
    document:{readyState:"complete",hidden:false,getElementById(){return notice;},
              createElement(){return {};},querySelector(){return null;},querySelectorAll(){return fixture.fields;},
              addEventListener(name,fn){if(name==="visibilitychange") fixture.visible=fn;}},
    setInterval(fn,period){assert.equal(period,60000);fixture.poll=fn;},
    who:"owner",requestEpoch:0,async api(name){assert.equal(name,"config");fixture.queries++;return config();}
  };
  runInNewContext(src.slice(start,end),context);
  return {context,notice,fixture,config};
}

test("private Android separates engine from APK and refreshes only on an explicit safe action",async()=>{
  const {context,notice,fixture,config}=setup();
  context.showHpRelease(config());
  assert.equal(notice.hidden,false);
  assert.match(notice.textContent,/2026\.12\.21\.19/);
  assert.doesNotMatch(notice.textContent,/APK|Android|beta/);
  assert.equal(notice.children.length,0);
  fixture.version="2026.12.21.20";
  context.document.hidden=true;
  await fixture.poll();
  assert.equal(fixture.queries,0);
  context.document.hidden=false;
  await fixture.visible();
  const [button,status]=notice.children;
  assert.match(notice.textContent,/Servidor actualizado/);
  assert.match(notice.textContent,/2026\.12\.21\.20/);
  await fixture.poll();
  assert.equal(notice.children[0],button);
  context.pending=true;
  button.onclick();
  context.pending=false;
  fixture.fields=[{value:"borrador",defaultValue:"",matches(){return false;}}];
  button.onclick();
  assert.match(status.textContent,/guarda/);
  assert.equal(fixture.reloads,0);
  fixture.fields=[];
  button.onclick();
  assert.equal(fixture.reloads,1);
});

test("no private notices on other origins, ports or browsers, or if the engine is unverified",()=>{
  for(const [url,agent] of [["http://machine.ts.net"],["https://machine.ts.net:444"],
      ["https://machine.ts.net.invalid"],["https://machine.ts.net","Desktop"]]){
    const {context,notice,fixture,config}=setup(url,agent);
    context.showHpRelease(config());
    assert.equal(fixture.poll,undefined);
    assert.equal(notice.hidden,true);
  }
  const {context,notice,config}=setup();
  for(const override of [{origin:"https://other.ts.net"},{mode:"live"},{engine_connected:false},
                         {ai_engine_version:"invalid"}]) {
    context.showHpRelease({...config(),...override});
    assert.equal(notice.hidden,true);
  }
});

test("late configuration after logout is ignored and local desktop information is retained",async()=>{
  const {context,notice,fixture}=setup();
  const response=fixture.poll();
  context.requestEpoch++;
  context.who=null;
  await response;
  assert.equal(notice.hidden,true);
  const desktop=setup("http://127.0.0.1:8765","Desktop");
  desktop.context.showHpRelease(desktop.config());
  assert.match(desktop.notice.textContent,/APK publicada/);
  assert.match(desktop.notice.textContent,/beta\.92/);
});
