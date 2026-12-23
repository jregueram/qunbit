import json
from unittest.mock import patch
from contextlib import nullcontext
import pytest

from agents import role_checks as checks, role_measurement as measure, role_inference as inference


def inputs(role, metrics):
    if role==7 and metrics:metrics=dict(metrics,physical_sample=8)
    sample=checks.exercise(role,dict(native_specialist=True,status="funcional",metrics=metrics),"f"*64)
    packet={k:sample[k] for k in ("question","evidence","choices")}
    packet.update(id=role,role=inference.assignment(role)["name"])
    return [dict(role=role)],[packet],inference.assignment(role)["model"],sample


@pytest.mark.parametrize("role,metrics,value",[
    (7,dict(accepted_timely=0),"cero"),(7,dict(accepted_timely=1),"uno"),(7,dict(accepted_timely=6),"varios"),
    (8,dict(max_age_s=52,median_age_s=13),"mayor"),(8,dict(max_age_s=1,median_age_s=4),"menor"),
    (8,dict(max_age_s=24,median_age_s=24),"igual")])
def test_typed_model_answers_do_not_receive_the_correct_option(role,metrics,value):
    rows,packets,model,sample=inputs(role,metrics)
    endpoint,payload,mode,_,_=inference.request_for(rows,packets,model)
    assert mode==measure.MODE
    assert "expected" not in json.dumps(payload)
    assert "choices" not in json.dumps(payload)
    assert set(payload["format"]["properties"][str(role)]["enum"])==set(measure.VALUES[role])
    for answer in measure.VALUES[role]:
        raw=json.dumps({str(role):answer})
        with patch.object(inference,"compute_slot",return_value=nullcontext()), patch.object(
                inference,"background_request",return_value=dict(model=model,done=True,response=raw,message={"content":raw})):
            prediction=inference.infer(rows,packets,model)
        assert (prediction[role]==sample["expected"])==(answer==value)
        assert prediction.performance["raw_selection"]==raw
        assert prediction.performance["semantic_prompt"]==measure.prompt(role)
    with pytest.raises(ValueError):
        measure.translate(role,sample["choices"],"A")


def test_missing_values_leave_model_abstention_available():
    for role in [7,8]:
        rows,packets,model,sample=inputs(role,{})
        assert sample["choices"][sample["expected"]]==checks.INSUFFICIENT
        assert not inference.request_for(rows,packets,model)[2]

