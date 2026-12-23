"""Read-only local capability probe. Tiny deterministic MLP, no trained model or trading data."""
import os

# Run in a disposable interpreter; never set persistent environment variables.
os.environ["OPENBLAS_NUM_THREADS"]="1"
os.environ["OMP_NUM_THREADS"]="1"
os.environ["INTEL_OPENVINO_TELEMETRY_DISABLED"]="1"

import json
from pathlib import Path
import statistics
import tempfile
import time


def run():
    import numpy as np
    import onnx
    import onnxruntime as ort
    import openvino as ov
    from onnx import helper as h, TensorProto as tp
    ort.disable_telemetry_events()
    rng=np.random.default_rng(17977)
    x=rng.normal(size=(16,64)).astype("float32")
    w=rng.normal(scale=.08,size=(64,128)).astype("float32")
    v=rng.normal(scale=.08,size=(128,16)).astype("float32")
    expect=np.maximum(x@w,0)@v
    graph=h.make_graph([
        h.make_node("MatMul", ["x","w"],["a"]),
        h.make_node("Relu",["a"],["b"]),
        h.make_node("MatMul",["b","v"],["z"])],
        "Qunbit-probe",[h.make_tensor_value_info("x",tp.FLOAT,list(x.shape))],
        [h.make_tensor_value_info("z",tp.FLOAT,list(expect.shape))],
        [onnx.numpy_helper.from_array(w,"w"),onnx.numpy_helper.from_array(v,"v")])
    model=h.make_model(graph,ir_version=9,opset_imports=[h.make_opsetid("",17)])
    onnx.checker.check_model(model)
    core=ov.Core()
    results=dict(ov=ov.__version__,ort=ort.__version__,available=core.available_devices,
        providers=ort.get_available_providers(),trials=[],batch=16,dims=[64,128,16],
        scope="Synthetic MLP capability test, not LLM inference or predictive accuracy")
    def test(backend,device,load):
        t=time.perf_counter()
        try:
            infer=load()
            compiled=time.perf_counter()-t
            t=time.perf_counter()
            first=infer()
            first_s=time.perf_counter()-t
            error=float(np.abs(expect-first).max())
            times=[]
            for _ in range(25):
                t=time.perf_counter()
                infer()
                times.append((time.perf_counter()-t)*1e6)
            result=dict(compile_s=round(compiled,4),first_s=round(first_s,6),
                median_us=round(statistics.median(times),2),p95_us=round(sorted(times)[23],2),
                max_abs_error=error,accepted=bool(error<.005))
        except (RuntimeError,ValueError,TypeError,OSError) as exc:
            result=dict(accepted=False,error=type(exc).__name__)
        results["trials"].append(dict(backend=backend,device=device,**result))
    def cpu():
        config=ort.SessionOptions()
        config.intra_op_num_threads=1
        config.inter_op_num_threads=1
        ort_model=ort.InferenceSession(model.SerializeToString(),sess_options=config,providers=["CPUExecutionProvider"])
        return lambda:ort_model.run(None,{"x":x})[0]
    test("onnxruntime","CPU",cpu)
    with tempfile.TemporaryDirectory() as folder:
        f=Path(folder)/"probe.onnx"
        f.write_bytes(model.SerializeToString())
        ov_model=core.read_model(f)
        for device in core.available_devices:
            if not device.startswith(("NPU","GPU","CPU")):
                continue
            def load():
                cfg={"INFERENCE_NUM_THREADS":1} if device=="CPU" else {}
                session=core.compile_model(ov_model,device,cfg)
                return lambda:session([x])[0]
            test("openvino",device,load)
    return results


if __name__=="__main__":
    print(json.dumps(run(),allow_nan=False))
