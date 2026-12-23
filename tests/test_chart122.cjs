const fs=require("node:fs"), vm=require("node:vm"), assert=require("node:assert/strict");
const paths=[];
const draw=new Proxy({measureText:()=>({width:33}),createLinearGradient:()=>({addColorStop(){}}),
  lineTo(x,y){if(this.strokeStyle==="#69d7ff")paths.push([x,y]);}}, {
  get:(o,k)=>k in o ? o[k]:()=>{}});
const document={createElement(tag){
  return {tag,children:[],classList:{add(){}},append(...nodes){this.children.push(...nodes)},
    setAttribute(){},addEventListener(k,f){this[k]=f},getContext:()=>draw,isConnected:true,
    getBoundingClientRect:()=>({width:320,height:140,left:0})};
}};
const ctx=vm.createContext({document,Intl,Date,Number,console,devicePixelRatio:1,requestAnimationFrame:()=>{}});
vm.runInContext(fs.readFileSync("dashboard/views.js","utf8")
  .replace("  function canvasPlot(","  globalThis.plot = canvasPlot; function canvasPlot("),ctx);
const fig=ctx.plot("equity",[null,1990.65,null,1994,1996].map((exit_value_usd,i)=>({
  value_usd:i?2000:2025.69,at:new Date(i*20000).toISOString(),exit_value_usd,
  exit_status:exit_value_usd===null?"not_sampled":"l2_estimate",
  time_source:i?"valuation":"cycle_end"
})),true,true);
fig.repaint();
const text=fig.children.map(x=>x.textContent).join(" ");
assert.match(text,/fin del ciclo.*Salida neta sin medir/);
assert.match(text,/3 de 5 lecturas/);
assert.equal(paths.length,1,"do not join across missing exit samples");
const canvas=fig.children.find(n=>n.tag==="canvas");
canvas.pointermove({clientX:5});
assert.match(fig.children.find(n=>n.tag==="figcaption").textContent,/Salida neta sin medir/);
console.log("Paired chart gaps, peak and historic readout passed");
