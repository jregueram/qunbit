const {test} = require("node:test");
const assert = require("node:assert/strict");
const {runInNewContext} = require("node:vm");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");

const dashboard = name => readFileSync(join(__dirname,"../dashboard",name),"utf8");
const root = dashboard("app.js");
function extract(start,end) {
  const a=root.indexOf(start), b=root.indexOf(end,a);
  assert.ok(a>=0 && b>a);
  return root.slice(a,b);
}
function ui() {
  const nodes = new Map();
  return id => {
    if (!nodes.has(id)) nodes.set(id,{textContent:"",hidden:false,disabled:false,
      value:"",checked:false,replaceChildren(){},reset(){},setAttribute(){},removeAttribute(){},checkValidity(){return true;}});
    return nodes.get(id);
  };
}
function entry({hash="",host="qunbit-relay.onrender.com",owner=true,allow=false,connected=true,authenticated=false}={}) {
  const el=ui(), redirects=[],calls=[];
  const location={hash,hostname:host,search:"",replace: x=>redirects.push(x)};
  const config={owner_exists:owner,registration_available:allow,engine_connected:connected};
  const context={location,config:{registration_available:false},configLoaded:false,verificationToken:null,
    connectionIssue:"",checking:false,accountBusy:false,requestEpoch:0,who:null,$:el,
    showBiometricControls(){},showHpRelease(){},engineUnavailable:"offline",portalUnavailable:"offline",
    async api(endpoint){calls.push(endpoint);if(endpoint==="config")return config;
      if(authenticated)return {email:"owner@example.invalid"};
      throw Object.assign(new Error("not authenticated"),{status:401});},
    async enter(user){context.who=user.email;}
  };
  context.connectionStatus = message=>{context.connectionIssue=message;context.authMode();};
  runInNewContext(extract("  function memberDestination(","  $(\"#google\").onclick =")+
    extract("  async function start(","  let bioState ="),context);
  return {context,el,redirects,calls};
}
test("a fresh public installation enters the normal account area after rejection of an owner session",async()=>{
  const {context,redirects,calls,el}=entry();
  await context.start();
  assert.deepEqual(calls,["config","me"]);
  assert.deepEqual(redirects,["/mi-cuenta.html"]);
  assert.equal(el("#create-account").href,"/mi-cuenta.html#crear-cuenta");
});
test("legacy owner registration is redirected to ordinary registration, before any submission",async()=>{
  const {context,redirects,calls}=entry({hash:"#alta-correo"});
  await context.start();
  assert.deepEqual(redirects,["/mi-cuenta.html#crear-cuenta"]);
  assert.deepEqual(calls,["config"]);
});
test("owner session restoration and explicit owner login remain intact",async()=>{
  const owner=entry({authenticated:true});
  await owner.context.start();
  assert.equal(owner.context.who,"owner@example.invalid");
  assert.deepEqual(owner.redirects,[]);
  const explicit=entry({hash:"#administrador"});
  await explicit.context.start();
  assert.deepEqual(explicit.redirects,[]);
  assert.equal(explicit.el("#auth-title").textContent,"Acceso del administrador");
  assert.equal(explicit.el("#auth-submit").disabled,false);
});
test("local bootstrap remains available and an offline public service is not mistaken for rejected credentials",async()=>{
  const fresh=entry({host:"127.0.0.1",hash:"#alta-correo",owner:false,allow:true});
  await fresh.context.start();
  assert.deepEqual(fresh.redirects,[]);
  assert.equal(fresh.el("#create-account").href,"#alta-correo");
  assert.equal(fresh.el("#auth-submit").disabled,false);
  const local=entry({host:"127.0.0.1"});
  await local.context.start();
  assert.deepEqual(local.redirects,[]);
  const disconnected=entry({connected:false});
  await disconnected.context.start();
  assert.deepEqual(disconnected.redirects,[]);
  assert.deepEqual(disconnected.calls,["config"]);
  assert.equal(disconnected.el("#auth-submit").disabled,true);
});
test("the registration link is visible without an owner session and uses the individual endpoint",async()=>{
  assert.match(dashboard("index.html"),/id="create-account" href="\/mi-cuenta\.html#crear-cuenta"/);
  assert.match(dashboard("mi-cuenta.html"),/href="\/#administrador"/);
  const html=dashboard("mi-cuenta.html");
  assert.ok(html.indexOf('src="/views.js"')>=0 && html.indexOf('src="/views.js"')<html.indexOf('src="/mi-cuenta.js"'));
  const el=ui(),calls=[],route=[];
  const location={hash:"#crear-cuenta",pathname:"/mi-cuenta.html"};
  const member={cash_chf:100,trades:[]};
  const history={replaceState(a,b,c){location.hash=c.startsWith("#")?c:"";}};
  runInNewContext(dashboard("mi-cuenta.js"),{
    document:{getElementById:el},window:{addEventListener(){}},
    location,history,Intl,setTimeout,clearTimeout,AbortController,UI:{setDisplayReference(){}},PersonalFinance:{clear(){},titles:{inicio:"Inicio"},mount(...args){route.push(args[1]);}},
    async fetch(url,options){
      calls.push({url,body:options.body&&JSON.parse(options.body)});
      if(url.endsWith("/me"))return {ok:false,status:401,json:async()=>({error:"not signed in"})};
      if(url.endsWith("/register"))return {ok:true,status:200,json:async()=>member};
      if(url.endsWith("/email/status"))return {ok:true,status:200,json:async()=>({verified:false,email_delivery_available:false})};
      throw new Error("unexpected "+url);
    }
  });
  await new Promise(setImmediate);
  assert.equal(el("heading").textContent,"Crear cuenta individual");
  el("email").value="individual@example.invalid";el("password").value="test-credential-only";el("remember").checked=true;
  await el("credentials").onsubmit({preventDefault(){}});
  assert.equal(calls.find(x=>x.url.endsWith("/register")).url,"/api/community/register");
  assert.deepEqual(calls.find(x=>x.url.endsWith("/register")).body,{email:"individual@example.invalid",password:"test-credential-only",remember:true});
  assert.ok(calls.every(x=>x.url.startsWith("/api/community/")));
  assert.equal(el("workspace").hidden,false);
  assert.equal(el("gate").hidden,true);
  assert.equal(location.hash,"#inicio");
});
