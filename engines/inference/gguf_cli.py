"""Restricted CPU-only adapter for the pinned local SmolLM2/llama.cpp profile."""

import hashlib
import os
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2] / ".tools" / "inference"
EXE = ROOT / "llama-b12931" / "llama-completion.exe"
MODEL = ROOT / "SmolLM2-135M-Instruct-Q4_K_M.gguf"
DIGEST = "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d"


def infer(file, returns):
    with file.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DIGEST:
            raise ValueError("Huella del modelo distinta de la verificada")
    numbers = ", ".join(f"{r:+.6g}" for r in returns)
    prompt = (
        "<|im_start|>system\nClassify the net direction of daily returns as up, down, or flat."
        "<|im_end|>\n<|im_start|>user\nReturns: " + numbers + ". Direction?"
        "<|im_end|>\n<|im_start|>assistant\n"
    )
    args = [
        str(EXE),
        "-m",
        str(file),
        "--offline",
        "--no-display-prompt",
        "--no-conversation",
        "--no-warmup",
        "-t",
        "1",
        "-tb",
        "1",
        "-ngl",
        "0",
        "-c",
        "512",
        "-n",
        "6",
        "--temp",
        "0",
        "--seed",
        "1",
        "--grammar",
        'root ::= "up" | "down" | "flat"',
        "-p",
        prompt,
    ]
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("LLAMA_ARG_", "HF_"))
    }
    try:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=True,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.SubprocessError as exc:
        raise RuntimeError("Falló la inferencia local") from exc
    match = re.fullmatch(rb"(up|down|flat)(?: \[end of text\])?", result.stdout.strip())
    if not match:
        raise ValueError("Etiqueta generada inválida")
    return match[1].decode("ascii")
