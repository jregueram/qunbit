"""Instala el traductor local inglés-español utilizado por las fuentes internacionales."""

import hashlib
from pathlib import Path
import subprocess
import sys
import zipfile

import requests

ROOT = Path(__file__).resolve().parents[1]
URL = "https://argos-net.com/v1/translate-en_es-1_0.argosmodel"
DIGEST = "d698d0ef87ad70d5d184b7fa6965905bf4368f09a2bb9ffb165a79bac96af0c4"


def main():
    directory = ROOT / ".tools/news-models"
    directory.mkdir(parents=True, exist_ok=True)
    env = ROOT / ".tools/news-es"
    python = env / "Scripts/python.exe"
    if not python.is_file():
        subprocess.run(["uv", "venv", "--python", "3.12", str(env)], check=True)
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(python),
            "ctranslate2==4.9.1",
            "sentencepiece==0.2.3",
        ],
        check=True,
    )
    archive = directory / "en_es.argosmodel"
    if not archive.is_file():
        with (
            requests.get(URL, stream=True, timeout=90) as response,
            archive.with_suffix(".part").open("wb") as file,
        ):
            response.raise_for_status()
            for chunk in response.iter_content(262144):
                file.write(chunk)
        archive.with_suffix(".part").replace(archive)
    with archive.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != DIGEST:
            sys.exit("El modelo descargado no coincide con la versión verificada.")
    with zipfile.ZipFile(archive) as z:
        for name in (
            "en_es/metadata.json",
            "en_es/sentencepiece.model",
            "en_es/model/model.bin",
            "en_es/model/shared_vocabulary.txt",
        ):
            z.extract(name, directory)


if __name__ == "__main__":
    main()
