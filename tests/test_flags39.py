import json,pytest
from agents import role_measurement as reader
from scripts import verify_role_coverage as verify
from agents import role_checks, role_inference
from agents.role_retry import accepted_questions

@pytest.mark.parametrize("role,field",[(23,"complete"),(34,"beats_references")])
@pytest.mark.parametrize("value",[True,False])
@pytest.mark.parametrize("reading",["verdadero","falso","sin_datos"])
@pytest.mark.parametrize("rotation",[0,1,2])
def test_flags(role,field,value,reading,rotation):
    sample=role_checks.exercise(role,dict(native_specialist=True,status="funcional",metrics={field:value}),"d"*64)
    letters="ABC"
    options={l:sample["choices"][letters[(i+rotation)%3]] for i,l in enumerate(letters)}
    assert reader.applicable(role,options,sample["evidence"])
    packet=dict(id=role,role="test",question=sample["question"],evidence=sample["evidence"],choices=options)
    _,payload,mode,_,_=role_inference.request_for([dict(role=role)],[packet],"qwen3.5:9b")
    assert mode==reader.MODE and "expected" not in json.dumps(payload) and "choices" not in json.dumps(payload)
    answer=reader.translate(role,options,reading)
    correct=reading==("verdadero" if value else "falso")
    assert (options[answer]==sample["choices"][sample["expected"]])==correct
    documented=accepted_questions(role,sample)
    assert verify.checked_measurement_attempt(role,dict(question=sample["question"],batch_performance='{}'),options,sample,documented) is None
    record={str(role):reading}
    batch=dict(selection_mode=reader.MODE,semantic_readings=record,semantic_prompt=reader.prompt(role),raw_selection=json.dumps(record))
    entry=dict(question=sample["question"]+"\n"+reader.prompt(role),choice=answer,batch_performance=json.dumps(batch))
    assert verify.checked_measurement_attempt(role,entry,options,sample,documented)==correct
    batch["raw_selection"]=json.dumps(record)[:-1]+","+json.dumps(record)[1:]
    with pytest.raises(ValueError):
        verify.checked_measurement_attempt(role,dict(entry,batch_performance=json.dumps(batch)),options,sample,documented)

@pytest.mark.parametrize("role,field",[(23,"complete"),(34,"beats_references")])
@pytest.mark.parametrize("value",[None,0,1,"true","false",{}])
def test_missing(role,field,value):
    sample=role_checks.exercise(role,dict(native_specialist=True,status="funcional",metrics={field:value}),"e"*64)
    assert not reader.applicable(role,sample["choices"],sample["evidence"])
    assert sample["choices"][sample["expected"]]==role_checks.INSUFFICIENT
    with pytest.raises(ValueError):
        reader.translate(role,sample["choices"],True)
