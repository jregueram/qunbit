"""Package the verified upstream Android CPU build of llama.cpp. No model in APK."""
import hashlib
import os
from pathlib import Path
import tarfile
import tempfile
import urllib.request
from zipfile import ZIP_DEFLATED

TAG = "b12986"
DIGEST = "20dd938f647f10974b6b2928410017fcf908076c685f53f8a784c6c3d3a2981f"
URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{TAG}/llama-{TAG}-bin-android-arm64.tar.gz"
NAMES = ("llama-completion","llama-tokenize","libllama-completion-impl.so","libllama-common.so","libmtmd.so",
         "libllama.so","libggml-base.so","libggml.so","libggml-cpu-android_armv8.0_1.so")


def package(apk):
    directory=Path(os.environ["LOCALAPPDATA"])/"Qunbit/android-qwen"
    directory.mkdir(parents=True,exist_ok=True)
    file=directory/"runtime.tar.gz"
    if not file.exists():
        with tempfile.NamedTemporaryFile(dir=directory,delete=False) as tmp:
            name=Path(tmp.name)
        try:
            urllib.request.urlretrieve(URL,name)
            if hashlib.sha256(name.read_bytes()).hexdigest()!=DIGEST:
                raise ValueError("Firma de contenido del paquete Android inesperada.")
            os.replace(name,file)
        finally:
            name.unlink(missing_ok=True)
    if hashlib.sha256(file.read_bytes()).hexdigest()!=DIGEST:
        raise ValueError("El lote de bibliotecas ARM64 no coincide con la versión fijada.")
    android=Path(__file__).resolve().parents[1]/"android"
    for abi in ("arm64-v8a","armeabi-v7a","x86","x86_64"):
        capability=android/"native"/abi/"libqunbit-capability.so"
        apk.write(capability,"lib/"+abi+"/"+capability.name,compress_type=ZIP_DEFLATED)
    model_license=android/"licenses/Qwen-Apache-2.0.txt"
    apk.write(model_license,"assets/licenses/Qwen-Apache-2.0.txt",compress_type=ZIP_DEFLATED)
    with tarfile.open(file) as archive:
        for name in (*NAMES,"LICENSE"):
            stream=archive.extractfile(f"llama-{TAG}/{name}")
            target=("assets/licenses/llama.cpp.txt" if name=="LICENSE" else
                    "lib/arm64-v8a/"+({"llama-completion":"libqwen-runner.so","llama-tokenize":"libqwen-tokenizer.so"}.get(name,name)))
            apk.writestr(target,stream.read(),compress_type=ZIP_DEFLATED)
