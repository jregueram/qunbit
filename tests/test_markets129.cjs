const assert=require("node:assert/strict"), fs=require("node:fs"), vm=require("node:vm");
class Element {
  constructor(tag){this.tag=tag;this.children=[];this.dataset={};}
  append(...children){this.children.push(...children);}
  make(tag){const child=new Element(tag);this.append(child);return child;}
  createTHead(){return this.make("thead");}
  createTBody(){return this.make("tbody");}
  insertRow(){return this.make("tr");}
  words(){return [this.textContent,...this.children.map(c=>c.words())].join(" ");}
}
const ctx=vm.createContext({Intl,Date,Number,console,document:{createElement:t=>new Element(t)}});
const views=fs.readFileSync("dashboard/views.js","utf8");
vm.runInContext(views.replace("  function hybridResearchPanel(","  globalThis.intraday=intradayPanel; function hybridResearchPanel("),ctx);
const data={since:1797359400,as_of:1797364800,samples:0,skipped:{},duplicates:0,rows:[]};
assert.match(ctx.intraday(data).words(),/primer descarte/);
const a={minutes:15,rule:"turn",venue:"dukascopy",n:1,wins:0,net:-14,stress:-81,pending:1,missing:1};
data.market_study={rows:[a,{...a,venue:"alpaca_iex",n:0,net:null,stress:null}]};
const result=ctx.intraday(data).words();
assert.match(result,/Giro/);
assert.match(result,/Forex · Dukascopy/);
assert.match(result,/Acciones y ETF · Alpaca/);
assert.match(result,/-0[.,]14 %/);
assert.match(result,/-0[.,]81 %/);
assert.match(result,/0\/1/);
assert.match(result,/—/);
assert.doesNotMatch(result,/NaN|undefined|0\/0/);
console.log("Broker terms OK");