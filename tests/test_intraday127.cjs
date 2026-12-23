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
const row={arm:"breakout",venue:"gate",currency:"USDT",signals:2,measured:1,wins:0,mean_bps:-132,pending:1,missing:0};
data.rows=[row,{...row,venue:"kraken",currency:"EUR",arm:"pressure",mean_bps:null}];
const result=ctx.intraday(data).words();
assert.match(result,/Ruptura de volatilidad/);
assert.match(result,/Presión compradora/);
assert.match(result,/-1[.,]32 %/);
assert.match(result,/—/);
assert.match(result,/gate · USDT/);
assert.match(result,/kraken · EUR/);
assert.doesNotMatch(result,/NaN|undefined/);
console.log("Intraday panel OK");
