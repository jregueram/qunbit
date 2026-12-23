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
const example={minutes:15,budget:100,pairs:3,control_bps:-67,measured:0,wins:0,mean_bps:null,
  opposite:3,rebound_wins:2,rebound_bps:23,thin:1};
data.cost_study={counts:{cases:6,paired:3,pending:1,missing:1},rows:[example]};
const result=ctx.intraday(data).words();
assert.match(result,/Comparar importes y plazos/);
assert.match(result,/3 casos comparables/);
assert.match(result,/2\/3/);
assert.match(result,/-0[.,]67 %/);
assert.match(result,/0[.,]23 %/);
assert.match(result,/—/);
assert.doesNotMatch(result,/NaN|undefined|0\/0/);
console.log("Cost panel OK");