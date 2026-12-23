from backend.compute_metrics import guarded_period
import json


def test_monitor_continues_after_three_wins_if_still_underwater(tmp_path):
    state=dict(epoch="a",cycle=12,at=48,open_positions={},cash_usd="95.23",initial_usd="100.00",
               episodes=[dict(automatic=True,start=t,net_usd=1) for t in (10,20,30,40)])
    assert guarded_period(tmp_path,state) is None
    start=tmp_path/"entry-guard19-start.json"
    start.write_text(json.dumps(dict(epoch="a",at=15,cycle=1,cash_usd="92.23")))
    result=guarded_period(tmp_path,state)
    assert result["wins"]==3 and not result["recovered"]
    state["cash_usd"]="100.23"
    state["episodes"][-1]["net_usd"]=6
    assert guarded_period(tmp_path,state)["recovered"]
    state["open_positions"]={"X":"1"}
    assert not guarded_period(tmp_path,state)["recovered"]
    state["epoch"]="new"
    assert guarded_period(tmp_path,state) is None
