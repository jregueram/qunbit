const assert=require("node:assert/strict");
const fs=require("node:fs"),vm=require("node:vm");
const context=vm.createContext({Intl,Date,Number,console});
vm.runInContext(fs.readFileSync("dashboard/views.js","utf8")+"\nglobalThis.testUI=UI;",context);
const ui=context.testUI;
ui.setDisplayReference({display_reference:{primary:"USD",legacy_unit_to_usd:1.25}});
assert.equal(ui.legacyUSD(88),110);
assert.equal(ui.legacyUSD(-12),-15);
assert.match(ui.equivalent(88),/USD/);
assert.equal(ui.legacyUSD(null),null);
ui.setDisplayReference({display_reference:{primary:"USD",legacy_unit_to_usd:null}});
assert.equal(ui.legacyUSD(88),null);
assert.equal(ui.equivalent(88),"—");
ui.setDisplayReference(null);
assert.equal(ui.legacyUSD(88),null);
console.log("USD presentation: observed conversion and missing-rate isolation passed");

assert.equal(ui.nativeFees({fees_by_currency:{USD:"0.15", USDT:"0.20"}}),
  new Intl.NumberFormat("es-CH",{minimumFractionDigits:2}).format(0.15)+" USD / "+
  new Intl.NumberFormat("es-CH",{minimumFractionDigits:2}).format(0.20)+" USDT");
assert.equal(ui.nativeFees({fees_by_currency:{USD:"1.01"}}),"Pendiente de lectura");
assert.equal(ui.nativeFees({fees_chf:12}),"Pendiente de lectura");
context.document={createElement(tag){return {tag,children:[],classList:{add(){}},
  append(...children){this.children.push(...children);}}}};
const panel=ui.optimizerPanel({report:{financial:{operations:77}}},null,{kind:"native_portfolio_v1"});
const archive=panel.children.find(n => n.tag==="details" && n.children[0]?.textContent==="Informe financiero archivado");
assert.ok(archive);
function containsText(node,text){
  return node.textContent===text || node.children.some(child=>containsText(child,text));
}
assert.ok(containsText(archive,"Operaciones"));
assert.ok(!panel.children.filter(n=>n!==archive).some(n=>containsText(n,"Operaciones")));
console.log("Comisiones por moneda e informe financiero archivado verificados");
