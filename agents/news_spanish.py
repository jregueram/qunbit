"""Traducción editorial persistente y asíncrona, fuera del hilo de trading."""

from pathlib import Path
import json
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / ".tools/news-models/en_es"
PYTHON = ROOT / ".tools/news-es/Scripts/python.exe"


class SpanishEdition:
    def __init__(self, path):
        self.path = Path(path)
        try:
            self.entries = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self.entries, dict):
                self.entries = {}
        except ValueError, OSError:
            self.entries = {}
        self.lock = threading.Lock()
        self.thread = None
        self.retry_after = 0

    def translate(self, texts):
        payload = subprocess.run(
            [str(PYTHON), "-X", "utf8", str(Path(__file__).resolve()), "--worker"],
            input=json.dumps(texts, ensure_ascii=False),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            timeout=240,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        result = json.loads(payload.stdout)
        if len(result) != len(texts) or not all(
            isinstance(s, str) and s.strip() for s in result
        ):
            raise ValueError("El traductor devolvió una respuesta incompleta")
        return result

    def _refresh(self, texts):
        try:
            values = self.translate(texts)
            with self.lock:
                new = dict(
                    list((self.entries | dict(zip(texts, values))).items())[-2400:]
                )
                temp = self.path.with_suffix(".tmp")
                temp.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
                temp.replace(self.path)
                self.entries = new
        except OSError, ValueError, subprocess.SubprocessError:
            with self.lock:
                self.retry_after = time.monotonic() + 60

    def display(self, panel):
        rows = []
        todo = []
        unavailable = 0
        with self.lock:
            for article in panel["items"]:
                if article.get("language") == "es":
                    rows.append(article)
                    continue
                title, desc = article["title"], article.get("summary", "")
                if title in self.entries and (not desc or desc in self.entries):
                    rows.append(
                        {
                            **article,
                            "title": self.entries[title],
                            "summary": self.entries.get(desc, ""),
                            "language": "es",
                            "translation": "Traducción automática",
                        }
                    )
                else:
                    unavailable += 1
                    todo.extend(s for s in (title, desc) if s and s not in self.entries)
                    rows.append({**article, "translation": "Texto original"})
            if (
                todo
                and time.monotonic() >= self.retry_after
                and not (self.thread and self.thread.is_alive())
                and PYTHON.is_file()
                and MODEL.is_dir()
            ):
                self.thread = threading.Thread(
                    target=self._refresh, args=(list(dict.fromkeys(todo)),), daemon=True
                )
                self.thread.start()
        return {
            **panel,
            "items": rows,
            "language": "es",
            "pending_translations": unavailable,
        }


if __name__ == "__main__":
    import sys
    import ctranslate2
    from sentencepiece import SentencePieceProcessor

    tokenizer = SentencePieceProcessor(model_file=str(MODEL / "sentencepiece.model"))
    translator = ctranslate2.Translator(
        str(MODEL / "model"),
        device="cpu",
        compute_type="int8",
        inter_threads=1,
        intra_threads=2,
    )
    texts = json.load(sys.stdin)
    outputs = translator.translate_batch(
        [tokenizer.encode(t, out_type=str) for t in texts],
        beam_size=3,
        max_batch_size=8,
        max_decoding_length=256,
    )
    print(
        json.dumps(
            [tokenizer.decode(r.hypotheses[0]) for r in outputs], ensure_ascii=False
        )
    )
