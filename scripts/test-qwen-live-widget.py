"""Exercise the real widget in Edge with deterministic local responses and a four-second state poll."""
from pathlib import Path

from playwright.sync_api import sync_playwright, expect


def main():
    source = (Path(__file__).resolve().parents[1] / "dashboard/app.js").read_text("utf8")
    widget = source[source.index("  let deviceTurn="):source.index("  function connectionStatus(")]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge")
        page = browser.new_page(viewport={"width":1280,"height":800})
        page.set_content("<main></main>")
        page.evaluate("""() => {
          window.state={qwen_decision_revision:0};
          window.requestEpoch=0;
          window.calls=0;
          window.revision=0;
          window.err=e=>String(e);
          window.node=(tag,text,cls)=>{const el=document.createElement(tag);el.textContent=text;
            if(cls)el.className=cls;return el};
          const event=n=>({id:String(n),at:n,title:"Actividad "+n,detail:"Detalle "+n,kind:"decision"});
          const receipt={id:"wallet-1",at:0,kind:"wallet",title:"Compra paper recibida",detail:"10 CHF"};
          window.fixtureFeed=body=>body.before?{items:[event(2),event(1),receipt],next:null}
            :{items:revision?[event(4),event(3)]:[event(3),event(2)],next:"cursor",latest_trade:receipt};
          window.api=async(endpoint,body)=>{if(body?.action==="activity")return fixtureFeed(body);calls++;return {audit:{},rules:[],decisions:[],jobs:[],proposals:[],chat:[],
            recent:revision?[{side:"buy",market:"MARKET-NEW",at:100,physical:[],action:"pass"}]:[]}};
        }""")
        page.add_script_tag(content=widget)
        page.evaluate("document.querySelector('main').append(qwenWidget())")
        panel = page.locator("#qwen-widget")
        expect(panel.locator(".qwen-feed li")).to_have_count(2)
        panel.get_by_role("button", name="Ver actividad anterior").click()
        expect(panel.locator(".qwen-feed li")).to_have_count(3)
        expect(panel.locator(".qwen-latest-trade")).to_be_visible()
        expect(panel.get_by_text("Compra paper recibida", exact=True)).to_have_count(1)
        panel.get_by_label("Tu pregunta").fill("Borrador pendiente")
        panel.locator(".qwen-activity > summary").click()
        expect(panel).to_contain_text("Todav")
        page.evaluate("""() => {let p=document.querySelector('#qwen-widget');p.updateDecision();
          setInterval(()=>{state.qwen_decision_revision=revision;p.updateDecision()},4000);
          window.changedAt=performance.now();
          const obs=new MutationObserver(()=>{if(p.textContent.includes('MARKET-NEW')){
            window.elapsed=performance.now()-changedAt;obs.disconnect();}});
          obs.observe(p,{subtree:true,childList:true});
          revision=1;}""")
        expect(panel).to_contain_text("MARKET-NEW", timeout=5500)
        expect(panel.locator(".qwen-feed li")).to_have_count(4)
        expect(panel.locator(".qwen-feed li").first).to_contain_text("Actividad 4")
        expect(panel.get_by_label("Tu pregunta")).to_have_value("Borrador pendiente")
        expect(panel.locator(".qwen-feed [role=status]")).to_contain_text("Nueva actividad")
        elapsed = page.evaluate('elapsed')/1000
        page.evaluate("document.querySelector('#qwen-widget').updateDecision()")
        assert page.evaluate("calls") == 2
        print(f"Decision visible after {elapsed:.2f} seconds; unchanged revision skipped.")
        page.evaluate("""() => {
          let saved=[];
          window.api=async(endpoint,body)=>{
            if(body?.action==="activity")return fixtureFeed(body);
            if(body?.question){saved=[{role:"user",text:body.question},{role:"assistant",text:"Respuesta del HP"}];
              return {accepted:true};}
            return {audit:{},rules:[],decisions:[],jobs:[],proposals:[],chat:saved,recent:[]};};
        }""")
        panel.get_by_label("Tu pregunta").fill("¿Qué revisaste?")
        panel.get_by_role("button", name="Enviar").click()
        expect(panel.get_by_role("log")).to_contain_text("Respuesta del HP")
        expect(panel.locator(".qwen-user")).to_have_count(1)
        page.set_viewport_size({"width":800,"height":1280})
        page.add_style_tag(path="dashboard/personal.css")
        page.evaluate("""() => {
          window.QunbitLocalQwen={
            status:()=>dispatchEvent(new CustomEvent("qunbit-local-qwen",{detail:{status:"ready"}})),
            ask:raw=>{const {id}=JSON.parse(raw);setTimeout(()=>dispatchEvent(
              new CustomEvent("qunbit-local-qwen",{detail:{id,status:"answer",text:"Respuesta local verificada"}})),10);}};
          let saved=[];
          window.api=async(endpoint,body)=>{
            if(body?.action==="activity")return fixtureFeed(body);
            if(body?.action==="device_turn"){
              saved=[{id:body.id,role:"user",text:body.question},{id:body.id,role:"assistant",text:body.answer}];
              window.saves=(window.saves||0)+1;return {accepted:true};}
            return {audit:{},rules:[],decisions:[],jobs:[],proposals:[],chat:saved,recent:[]};};
          document.querySelector("main").replaceChildren(qwenWidget());
        }""")
        panel.get_by_label("Tu pregunta").fill("¿Qué ocurrió?")
        panel.get_by_role("button", name="Enviar").click()
        expect(panel.get_by_role("log")).to_contain_text("Respuesta local verificada")
        expect(panel.locator(".qwen-status")).to_contain_text("guardada")
        assert page.evaluate("saves") == 1
        assert panel.locator(".qwen-user").count()==panel.locator(".qwen-assistant").count()==1
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


if __name__ == "__main__":
    main()
