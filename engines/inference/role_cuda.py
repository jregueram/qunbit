"""Optional local GPU backend. Only pinned Qwen text weights, no server or network."""
from functools import lru_cache
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from engines.inference.resource_manager import ComputeBusy

ROOT = Path(__file__).resolve().parents[3]/"private"/"router-v2"
BIN = ROOT/"cuda-b13526"
EXE = BIN/"llama-completion.exe"
BINARY_SET = "0937a4a5418a39fc2e95299fcc73543836ce27355b9acf0f2441d84d2bff7a92"
GGUF = {
    "qwen3.5:4b":"a9d0a3e1d8c91732a3812becd31f8d4a8ff57414903f226306069f0437e2ac50",
    "qwen3.5:9b":"02d45dc1cf451ba2475ac33b301c2dd8f985abe4c182ce04a1f2f5bf0260278d",
}
_BACKOFF = {}


@lru_cache(maxsize=6)
def _check(files, model):
    digests = sha256()
    for path, stamp, size in files:
        with path.open("rb") as stream:
            digest = file_digest(stream,"sha256")
        if path == model:
            if "sha256-"+digest.hexdigest() != path.name:
                return False
        else:
            digests.update(path.name.encode())
            digests.update(digest.digest())
    return digests.hexdigest()==BINARY_SET


def telemetry():
    """A missing sensor cannot authorise a new GPU job."""
    if os.name!="nt":
        return {}
    import ctypes as ct
    class Memory(ct.Structure):
        _fields_=[(k,ct.c_ulonglong) for k in ("total","free","used")]
    class Util(ct.Structure):
        _fields_=[(k,ct.c_uint) for k in ("gpu","memory")]
    try:
        api=ct.CDLL(str(Path(os.environ["SystemRoot"])/"System32"/"nvml.dll"))
        if api.nvmlInit_v2():
            return {}
        try:
            handle=ct.c_void_p()
            mem, util, temp, power=Memory(), Util(), ct.c_uint(), ct.c_uint()
            name=ct.create_string_buffer(128)
            if (api.nvmlDeviceGetHandleByIndex_v2(0,ct.byref(handle))
                    or api.nvmlDeviceGetName(handle,name,len(name))
                    or api.nvmlDeviceGetMemoryInfo(handle,ct.byref(mem))
                    or api.nvmlDeviceGetTemperature(handle,0,ct.byref(temp))):
                return {}
            ok = not api.nvmlDeviceGetUtilizationRates(handle,ct.byref(util))
            valid_power = not api.nvmlDeviceGetPowerUsage(handle,ct.byref(power)) and 0<power.value<=70000
            return dict(name=name.value.decode(),temp_c=temp.value,free_vram_mib=mem.free//1048576,
                        vram_mib=mem.total//1048576,used_vram_mib=mem.used//1048576,
                        gpu_pct=util.gpu if ok else None,watts=power.value/1000 if valid_power else None)
        finally:
            api.nvmlShutdown()
    except (OSError,AttributeError,ValueError,KeyError):
        return {}


def eligible(model, route):
    if not (os.name=="nt" and model in GGUF and EXE.is_file() and route and not route.get("retry")
            and not route["resident"] and not route["priority"] and route["num_ctx"]<=4096
            and time.monotonic()>=_BACKOFF.get(model,0)):
        return False
    try:
        if model not in (ROOT/"enabled.txt").read_text(encoding="ascii").splitlines():
            return False
        hw=telemetry()
        return bool(hw and "RTX 2000 Ada" in hw["name"] and 0<hw["temp_c"]<78
                    and hw["free_vram_mib"]>=(6500 if model.endswith("9b") else 4000)
                    and hw["gpu_pct"] is not None and hw["gpu_pct"]<60)
    except OSError:
        return False


def generate(payload, yield_to, *, device="CUDA0"):
    """Called only inside the existing inference lock, with prompt bytes outside argv."""
    name = payload["model"]
    try:
        return _run(payload, yield_to, device)
    except ComputeBusy:
        raise
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
        _BACKOFF[name] = time.monotonic()+600
        raise


def _run(payload, yield_to, device):
    t0 = time.monotonic()
    name = payload["model"]
    if name not in GGUF or device not in ("CUDA0","none"):
        raise ValueError("unknown_backend")
    model = Path.home()/".ollama"/"models"/"blobs"/("sha256-"+GGUF[name])
    files = sorted(BIN.glob("*.dll"))+[EXE,model]
    if not _check(tuple((p,p.stat().st_mtime_ns,p.stat().st_size) for p in files),model):
        raise ValueError("invalid_backend")
    if yield_to and yield_to():
        raise ComputeBusy("Priority review")
    info = payload["options"]
    sys, usr = (m["content"] for m in payload["messages"])
    if "<|" in sys+usr:
        raise ValueError("reserved_token")
    prompt = ("<|im_start|>system\n"+sys+"<|im_end|>\n<|im_start|>user\n"+usr+
              "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n")
    env = {k:v for k,v in os.environ.items() if not k.startswith(("LLAMA_ARG_","HF_","GGML_"))}
    with TemporaryDirectory(prefix="qunbit-local-") as td:
        file = Path(td)/"task.txt"
        file.write_bytes(prompt.encode("utf-8"))
        args = [str(EXE),"-m",str(model),"--offline","--no-display-prompt","--no-conversation",
                "--no-warmup","-t","5","-tb","5","-dev",device,"-ngl","99" if device=="CUDA0" else "0",
                "-c",str(info["num_ctx"]),"-n",str(info["num_predict"]+16),"--temp","0","--seed","1",
                "--json-schema",json.dumps(payload["format"]),"-f",str(file)]
        with subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              env=env, cwd=BIN,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as process:
            try:
                while True:
                    try:
                        out,err=process.communicate(timeout=.4)
                        break
                    except subprocess.TimeoutExpired:
                        if yield_to and yield_to():
                            raise ComputeBusy("Priority review")
                        if time.monotonic()-t0>45:
                            raise TimeoutError("GPU deadline")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
    if process.returncode or b"[end of text]" not in out:
        raise RuntimeError("incomplete_gpu_reply")
    text=out.decode("utf-8").strip().removesuffix("[end of text]").strip()
    perf={}
    for label, prefix in ((rb"prompt eval time","prompt_"),(rb":\s+eval time","")):
        result=re.search(label+rb"\s*=\s*([\d.]+) ms\s*/\s*(\d+)",err)
        if result:
            perf[prefix+"eval_duration"]=int(float(result[1])*1e6)
            perf[prefix+"eval_count"]=int(result[2])
    return dict(model=name,message=dict(content=text),done=True,done_reason="stop",
                backend="llama.cpp-b13526-"+device,weight_sha256=GGUF[name],
                total_duration=int((time.monotonic()-t0)*1e9),**perf)
