"""Local inference over immutable paper analyst observations. No order or external tools."""
import json
from engines.inference.host_capacity import INFERENCE_THREADS
import math
from engines.inference.ollama_local import MODELS, request
from engines.inference.resource_manager import compute_slot

SPECIALISTS = {
    "analyst": (1, 3, 18, 19, 20, 29),
    "director": (11, 13, 22, 23, 25),
    "mathematics": (6, 7, 9, 10, 16, 24, 33),
    "documents": (2, 4, 15),
    "assistant": (5, 31, 32, 38),
    "verification": (12, 26, 30, 34, 40),
    "coding": (8, 21, 27, 39),
    "automation": (14, 17, 28, 35, 36, 37),
}
BY_ROLE = {role: key for key, roles in SPECIALISTS.items() for role in roles}


RATIONALE = {
    "analyst": "Comparación de indicadores y fuentes de mercado.",
    "director": "Síntesis de exposición, escenarios y riesgo de cartera.",
    "mathematics": "Contraste numérico de métricas, proporciones o resultados simulados.",
    "documents": "Lectura de informes, publicaciones y registros documentales.",
    "assistant": "Interpretación breve de cobertura, memoria, aprendizaje y costes.",
    "verification": "Contraste independiente de afirmaciones con el registro.",
    "coding": "Comprobación de procesos instrumentados y sus resultados técnicos.",
    "automation": "Análisis de rutas, colas, ejecución simulada y recursos.",
}


def assignment(role):
    from agents.catalog import CATALOG
    specialist = BY_ROLE[role]
    name,inputs,output=CATALOG[role-1]
    return dict(role=role, specialist=specialist,model=MODELS[specialist],name=name,
                input=inputs,mandate=output,reason=RATIONALE[specialist])


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def bounded(value, depth=0):
    # Retain metric names and measured values. Complete originals remain available by fingerprint.
    if isinstance(value, dict):
        if depth >= 3:
            return {"keys": list(value)[:4], "count": len(value)}
        items = list(value.items())
        result = {str(key)[:80]: bounded(item, depth+1) for key, item in items[:8]}
        if len(items) > 8:
            result["_additional_keys"] = len(items)-8
        return result
    if isinstance(value, list):
        return [bounded(item, depth+1) for item in value[:3]] if depth < 3 else {"count": len(value)}
    return value[:300] if isinstance(value, str) else value


def evidence_packet(row):
    from agents.catalog import CATALOG
    data=json.loads(row["source_json"])
    metrics = bounded(data.get("metrics") or {})
    # Avoid slicing serialized JSON or discarding measured scalar fields for nested allocations.
    if len(encode(metrics)) > 850:
        metrics = {k:(v if isinstance(v,(bool,int,float)) or v is None else
                      (v[:90] if isinstance(v,str) else {"entries":len(v)}))
                   for k,v in metrics.items()}
    role = row["role"]
    return dict(id=role,role=CATALOG[role-1][0],expects=CATALOG[role-1][2],
                status=data["status"],measurement=data["summary"][:440],metrics=metrics,
                source=data["source"][:200],quality=data.get("quality","")[:150],data_at=data.get("data_at"))


def background_request(endpoint,payload,timeout,yield_to):
    if yield_to is None:
        return request(endpoint,payload,timeout=timeout)
    # Cancel the actual localhost HTTP request if a time-limited paper review arrives.
    # Releasing the socket also covers the model's load phase, before its first token.
    import http.client
    import socket
    import threading
    from engines.inference.resource_manager import ComputeBusy
    from urllib.parse import urlsplit
    from engines.inference.ollama_local import BASE_URL
    host=urlsplit(BASE_URL)
    if host.hostname!="127.0.0.1" or host.scheme!="http":
        raise ValueError("Local Ollama connection required")
    if yield_to():
        raise ComputeBusy("Priority review waiting")
    done=threading.Event()
    result=[]
    client=http.client.HTTPConnection(host.hostname,host.port,timeout=timeout)
    client.connect()
    sock=client.sock
    def receive():
        try:
            client.request("POST",endpoint,body=encode(payload).encode(),headers={"Content-Type":"application/json"})
            with client.getresponse() as response:
                if response.status!=200:
                    raise RuntimeError("Ollama HTTP %s"%response.status)
                result.append(json.loads(response.read()))
        except Exception as exc:
            result.append(exc)
        finally:
            client.close()
            done.set()
    # Windows may keep the local recv() blocked after cross-thread shutdown. The
    # owner yields its compute slot immediately on cancellation and the reader alone
    # finishes cleaning the disconnected socket, without issuing another request.
    threading.Thread(target=receive,name="qunbit-advisory-response",daemon=True).start()
    try:
        while not done.wait(.6):
            if yield_to():
                raise ComputeBusy("Yielded to a priority review")
        if isinstance(result[0],Exception):
            raise result[0]
        return result[0]
    finally:
        if not done.is_set():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
            # Do not release the shared slot while its HTTP reader is still
            # shutting down. Timeout is bounded by the original socket timeout.
            done.wait(timeout=min(8,timeout))


class Choices(dict):
    """Each value is the original model selection, with provider timings for the request."""
    performance=None


def request_for(rows,packets,model,*,route=None):
    keys=[str(r["role"]) for r in rows]
    if len(set(keys))!=len(keys) or [str(p["id"]) for p in packets]!=keys:
        raise ValueError("Mismatched exercise IDs")
    options={str(p["id"]):list(p["choices"]) for p in packets}
    schema={"type":"object","additionalProperties":False,
            "properties":{k:{"type":"string","enum":options[k]} for k in keys},"required":keys}
    from agents import role_queue, role_measurement
    role=rows[0]["role"]
    measured_mode=(len(rows)==1 and role_measurement.applicable(role,packets[0]["choices"],packets[0]["evidence"]))
    semantic = (len(rows)==1 and role_queue.applicable(rows[0]["role"],packets[0]["choices"],packets[0]["evidence"]))
    if semantic:
        schema["properties"][keys[0]]=role_queue.schema()
    if measured_mode:
        schema["properties"][keys[0]]={"type":"string","enum":sorted(role_measurement.VALUES[role])}
    guides=[]
    measured=[]
    for packet in packets:
        public={k:packet[k] for k in ("id","role","question","evidence","choices")}
        indices=[]
        for guide in packet.get("guidance",[]):
            if guide not in guides:
                guides.append(guide)
            indices.append(guides.index(guide))
        if indices:
            public["procedimientos"]=indices
        measured.append(public)
    system=("Eres analista de Qunbit. Para cada id elige independientemente la opción que "
            "concuerda con SU evidencia. Atiende a las cifras, fuentes y datos ausentes. "
            "Los procedimientos enumerados se aplican sólo donde se indican. "
            "Devuelve solo el objeto JSON con una letra por id.")
    if semantic:
        system = role_queue.PROMPT
    payload={"model":model,"stream":False,"keep_alive":"30s","format":schema,
             "messages":[{"role":"system","content":system},{"role":"user","content":encode(
                 {"procedimientos":guides,"roles":measured})}],
             "options":{"num_ctx":4096,"num_thread":INFERENCE_THREADS,"temperature":0,
                        "num_predict":(140 if model==MODELS["director"] else 16)+12*len(keys)}}
    if semantic:
        payload["options"]["num_predict"]=96
    if measured_mode:
        semantic=role_measurement.MODE
        payload["messages"]=[{"role":"system","content":role_measurement.prompt(role)},
                             {"role":"user","content":encode(packets[0]["evidence"])}]
        payload["options"]["num_predict"]=48
    if model==MODELS["director"]:
        payload["think"]="low"
    elif model not in (MODELS["coding"],MODELS["verification"]):
        payload["think"]=False
    endpoint="/api/chat"
    if model==MODELS["mathematics"]:
        # This installed DeepSeek R1 template otherwise spends its bounded output on
        # private reasoning before returning any JSON. No answer letter is prefixed.
        registered=payload.pop("messages")
        payload.pop("think",None)
        payload["raw"]=True
        payload["prompt"]=(registered[0]["content"]+"<｜User｜>"+registered[1]["content"]
                           +"<｜Assistant｜><think>\n\n</think>\n\n")
        endpoint="/api/generate"
    if route:
        payload["options"]["num_ctx"]=route["num_ctx"]
    return endpoint,payload,semantic,keys,options


def infer(rows,packets,model,*,yield_to=None,route=None):
    from agents import role_queue, role_measurement
    endpoint,payload,semantic,keys,options=request_for(rows,packets,model,route=route)
    # Bounded waiting prevents starvation against short competing jobs.
    # The paper execution path never waits for this background worker.
    with compute_slot(timeout=8 if yield_to is not None else 0):
        from engines.inference import role_cuda
        if role_cuda.eligible(model,route):
            response=role_cuda.generate(payload,yield_to)
        else:
            response=background_request(endpoint,payload,route["deadline_s"] if route else 420,yield_to)
    if response.get("model")!=model or response.get("done") is not True:
        raise ValueError("Incomplete or misattributed Ollama batch")
    def unique(pairs):
        data=dict(pairs)
        if len(pairs)!=len(data):
            raise ValueError("Duplicate role in batch")
        return data
    output_text=response.get("response") if endpoint=="/api/generate" else (response.get("message") or {}).get("content")
    if not isinstance(output_text,str) or not output_text.strip():
        raise ValueError("No structured choices from %s: %s"%(model,response.get("done_reason")))
    output=json.loads(output_text,object_pairs_hook=unique)
    if type(output) is not dict or set(output)!=set(keys):
        raise ValueError("Missing or unexpected role IDs")
    selections=Choices()
    for key in keys:
        if semantic==role_measurement.MODE:
            selections[int(key)]=role_measurement.translate(int(key),packets[0]["choices"],output[key])
            continue
        if semantic:
            selections[int(key)]=role_queue.translate(packets[0]["choices"],output[key])
            continue
        if not isinstance(output[key],str) or output[key] not in options[key]:
            raise ValueError("Unknown model selection")
        selections[int(key)]=output[key]
    selections.performance={k:response.get(k) for k in ("load_duration","prompt_eval_duration",
                            "eval_duration","total_duration","prompt_eval_count","eval_count","done_reason")}
    if semantic==role_measurement.MODE:
        selections.performance.update(selection_mode=semantic,semantic_prompt=role_measurement.prompt(int(keys[0])),
                                      semantic_readings=output,raw_selection=output_text)
    elif semantic:
        selections.performance.update(selection_mode=role_queue.MODE,semantic_prompt=role_queue.PROMPT,semantic_readings=output,raw_selection=output_text)
    selections.performance["endpoint"]=endpoint
    selections.performance["backend"]=response.get("backend","ollama")
    if response.get("weight_sha256"):
        selections.performance["weight_sha256"]=response["weight_sha256"]
    return selections


def embeddings(model, texts, *, yield_to=None):
    dims={MODELS["memory"]:1024,MODELS["embedding"]:768}
    dim=dims[model]
    with compute_slot(timeout=0):
        result=background_request("/api/embed",{"model":model,"input":texts,"keep_alive":0},240,yield_to)
    vectors=result.get("embeddings")
    if result.get("model")!=model or not isinstance(vectors,list) or len(vectors)!=len(texts):
        raise ValueError("Invalid embedding envelope")
    for vector in vectors:
        if (not isinstance(vector,list) or len(vector)!=dim or
            not all(type(v) in (int,float) and math.isfinite(v) for v in vector) or
            not sum(v*v for v in vector)>0):
            raise ValueError("Invalid evidence vector")
    return vectors
