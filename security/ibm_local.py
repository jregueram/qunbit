"""Credencial del titular protegida con DPAPI CurrentUser de Windows."""

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import tempfile


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("buffer", ctypes.c_void_p)]


def transform(raw, *, decrypt):
    if os.name != "nt":
        raise RuntimeError("DPAPI requiere Windows")
    data = ctypes.create_string_buffer(raw)
    src = Blob(len(raw), ctypes.addressof(data))
    dst = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    name = "CryptUnprotectData" if decrypt else "CryptProtectData"
    api = getattr(crypt, name)
    api.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    if not api(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ctypes.WinError(ctypes.get_last_error())
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(dst.buffer, dst.size)
    finally:
        ctypes.memset(dst.buffer, 0, dst.size)
        free(dst.buffer)


def location():
    return Path(os.environ["LOCALAPPDATA"]) / "Qunbit" / "ibm-quantum.dpapi"


def save(token, instance=""):
    if (
        not isinstance(token, str)
        or not 20 <= len(token.strip()) <= 512
        or any(c.isspace() for c in token.strip())
    ):
        raise ValueError("Revisa la clave API de IBM Cloud.")
    instance = instance.strip()
    if instance and not instance.startswith("crn:v1:"):
        raise ValueError("El CRN comienza por crn:v1:. También puedes dejarlo vacío.")
    dest = location()
    dest.parent.mkdir(parents=True, exist_ok=True)
    sealed = transform(
        json.dumps({"token": token.strip(), "instance": instance}).encode(),
        decrypt=False,
    )
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        f.write(sealed)
    os.replace(f.name, dest)


def load():
    if os.name != "nt" or not location().is_file():
        return {}
    return json.loads(transform(location().read_bytes(), decrypt=True))
