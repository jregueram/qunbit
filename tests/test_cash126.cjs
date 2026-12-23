const fs=require("node:fs"), vm=require("node:vm"), assert=require("node:assert/strict");
const ctx=vm.createContext({Intl,Date,Number,console});
vm.runInContext(fs.readFileSync("dashboard/views.js","utf8")
  .replace("  function nativeCapitalSheet(","  globalThis.note = cycleNote; globalThis.explain = cashExplanation; function nativeCapitalSheet("),ctx);
const p={positions:[],valuation_fresh:true,balances:[{currency:"EUR",amount:"371.39127254"},
  {currency:"USD",amount:"400"},{currency:"USDT",amount:"1166.52"}],
  eur_usd:{bid:"1.07728"},usdt_usd:{bid:"0.99895"}};
assert.match(ctx.explain(p),/Sin posiciones abiertas/);
assert.match(ctx.explain(p),/EUR/);
assert.match(ctx.explain(p),/USDT/);
assert.equal(ctx.explain({...p,positions:[{market:"X"}]}),"");
assert.equal(ctx.explain({...p,valuation_fresh:false}),"");
assert.equal(ctx.explain({...p,balances:[{currency:"USD",amount:"400"}]}),"");
assert.equal(ctx.explain({...p,positions:null}),"");
assert.equal(ctx.note({results:[]}),"");
assert.match(ctx.note({finished_at:1797353084,results:[{forecast:{target_fraction:0}},{status:"native_forecast_wait"}]}),/2 evaluaciones · 1 con objetivo del 0 % · 0 ejecuciones paper/);
console.log("cash explanation ok");
