"""Verify the shared desktop/Android dashboard with current and previous API schemas."""

from pathlib import Path

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def main():
    state = dict(cycle=1, balances=[], orders=[], signals={}, decisions={}, books={})
    context = dict(state=state, stats=dict(equity=[]), agents=[], online=True)
    forecast = dict(classical_prediction=.01, quantum_feature_prediction=.012,
                    combined_return_prediction=.0105, training_samples=58)
    fixture = {
        "aggregate_risk": {"autonomous_paper": True},
        "screen": {"BTC": {"hybrid_allocation": {
            "target_fraction": 1, "method": "ridge_pqfm_cpu", "source_at": 1800000000,
            "forecast": forecast, "observation_count": 80, "estimated_one_way_cost": .0013,
        }}},
        "universe_strategy": {"markets": {"gate:DOGE_USDT": {"hybrid_allocation": {
            "target_fraction": None, "quote_currency": "USDT", "method": "ridge_pqfm_cpu",
            "reason": "Esperando datos de mercado.",
        }}}},
    }
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge")
        try:
            for width in (1440, 1024, 390):
                page = browser.new_page(viewport={"width": width, "height": 864})
                page.set_content('<meta charset="utf-8"><main id="view"></main>')
                page.add_style_tag(path=str(ROOT / "dashboard/style.css"))
                page.add_script_tag(path=str(ROOT / "dashboard/views.js"))
                report = dict(phase="INACTIVO",last_cycle=1000,next_cycle=2000,history=[],
                              report=dict(financial=dict(net_pnl_chf=-154.23,diagnostics=[],instruments=[]),
                                          resources=dict(external_cost_eur=0),experiments={},quantum=dict(current_offers=0)))
                page.evaluate("d => document.querySelector('#view').replaceChildren(UI.optimizerPanel(d,null))",report)
                assert page.get_by_text("-154,23 CHF",exact=True).is_visible()
                page.get_by_text("Oportunidades y participación física",exact=True).click()
                assert page.locator(".optimizer-panel details[open] dd").first.inner_text() == "0"
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                report = dict(status="no_current_opportunity", inventory=[
                    dict(provider="Quandela Cloud", backend="qpu:belenos", adapter="physical_jobs",
                         direct_hardware_adapter=True, jobs_by_state={"failed":1},
                         dispatch=dict(reason="La propuesta ha caducado", eligible_offers=0),
                         history=dict(measurement=dict(job_id="A"*120, received=100, accepted=False, expired=True)))],
                    physical_learning=dict(trained_samples=0, pending=1, promoted=False))
                page.evaluate("q => document.querySelector('#view').replaceChildren(UI.quantumEvidencePanel(q))", report)
                page.locator(".qpu-provider summary").click()
                assert page.get_by_text("La propuesta ha caducado", exact=False).is_visible()
                assert page.get_by_text("descartado · caducado", exact=False).is_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                render = "ctx => document.querySelector('#view').replaceChildren(UI.overview(ctx))"
                page.evaluate(render, context)
                assert page.locator(".hybrid-allocations").count() == 0
                page.evaluate(render, {**context, "state": {**state, **fixture}})
                panel = page.locator(".hybrid-allocations")
                summaries = panel.locator("summary")
                assert summaries.count() == 2
                for summary in summaries.all():
                    summary.click()
                rendered = panel.inner_text()
                for expected in ("100", "Ridge", "58", "Esperando datos", "CPU", "Sin asignación"):
                    assert expected in rendered
                assert panel.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                print(f"{width} px: ambos mercados legibles; cliente anterior compatible.")
                page.evaluate("""() => {
                  const agents = Array.from({length:40}, (_,i) => ({
                    id:i+1,name:"Especialista "+(i+1),status:"registrado",runs:0
                  }));
                  const contributors=agents.slice(0,39).map((a,i)=>({...a,reason:i?"Sin fuente vigente":"Exceso de riesgo",
                    veto:i===0, applied:i===0, weight_bps:i===0?10000:0}));
                  const verdict={veto:true,factor:0,contributors,unallocated_bps:0};
                  const state={committee:{signal_cycle:16,assets:{BTC:{buy:verdict}}},orders:[]};
                  const ctx={agents,state,opened:new Set(),onFilter:()=>{},loadCommittees:async()=>({markets:[
                    {market:"gate:USD",side:"sell",signal_cycle:17,verdict,
                     provider_measurements:[{provider:"IQM Resonance",backend:"garnet",target_pct:50,job_id:"test-job"}]}]})};
                  document.querySelector("#view").replaceChildren(UI.agentsView(ctx));
                }""")
                committee=page.locator("#committee-opportunities")
                committee.locator("summary").click()
                committee.locator("tbody tr").first.wait_for()
                assert committee.locator("tbody tr").count()==40
                assert "100 %" in committee.inner_text() and "Sin registro" in committee.inner_text()
                committee.locator("select").select_option(index=1)
                assert "test-job" in committee.inner_text() and "IQM Resonance" in committee.inner_text()
                assert committee.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                page.close()
        finally:
            browser.close()


if __name__ == "__main__":
    main()
