"""One-shot private diagnostics. No submission methods or trading permissions."""
import json
import re
import os
import sys
from engines.quantum.setup_free import LocalAccount, NAMES, write_account, account_path

# Separate credentials from any execution grant. Loaded only in this process.
KEYS = {"dirac":"QCI_TOKEN", "felis":"FELIS_API_KEY"}
NAMES.update({"probe_" + k:(v,) for k,v in KEYS.items()})


def link(provider):
    if provider == "tuna":
        from quantuminspire.api import Api
        Api().login(force=True)
        return
    from getpass import getpass
    if provider not in KEYS or not sys.stdin.isatty():
        raise ValueError("interactive console required")
    name = "probe_" + provider
    if account_path(name).exists():
        raise FileExistsError("already linked")
    token = getpass("Credencial local de " + provider + " (oculta): ").strip()
    if not token:
        raise ValueError("empty")
    os.environ[KEYS[provider]] = token
    data = check_grant(provider)
    if not data:
        raise ValueError("no device")
    write_account(name,{KEYS[provider]:token})


def check_grant(provider):
    from engines.quantum.expansion_photonic_grants import sdk
    if provider == "dirac":
        data = sdk(dict(operation="probe",route="qci-dirac3",prepared={},binding={"units":1}))
        if data.get("physical_id") != "dirac-3":
            raise ValueError("unexpected machine")
        return {"dirac-3":"allocation_seen_not_cost_verified"}
    if provider != "felis":
        raise ValueError("unknown provider")
    result = {}
    for suffix in "ABC":
        name = "QPU:1Q:BOSON_4"+suffix
        try:
            data = sdk(dict(operation="probe",route="alicebob-boson4",prepared={},binding={"machine":name}))
        except RuntimeError:
            continue
        if data.get("physical_id")==name:
            result[name]="catalog_only"
    return result


def spark_inventory(adapter):
    org = adapter._account()
    from engines.quantum.open_quantum import OpenQuantumUnavailable
    try:
        adapter._balance(org)
        label = "spark_catalog_only"
    except OpenQuantumUnavailable:
        label = "blocked_balance"
    rows = {}
    for item in adapter._pages("/v1/backends/classes", "backend_classes"):
        name = item.get("short_code")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9._:-]{1,80}", name):
            continue
        if (str(item.get("type")).lower() == "qpu"
                and str(item.get("status")).lower() == "online"
                and item.get("accepting_jobs") is True
                and item.get("spark_available") is True):
            rows[name] = label
    return rows


def inventory(provider):
    if provider == "spark":
        from engines.quantum.open_quantum import OpenQuantum
        return spark_inventory(LocalAccount("openquantum", OpenQuantum).get())
    if provider in KEYS:
        LocalAccount("probe_"+provider,lambda:None).get()
        if not os.getenv(KEYS[provider]):
            return {"account":"login_required"}
        return check_grant(provider)
    if provider == "tuna":
        from engines.quantum import tuna_research93 as qi
        from quantuminspire.api import Api
        api = Api()
        if not qi.authenticated(api):
            return {"account":"login_required"}
        rows = {}
        for b in qi.public_backends(api):
            if b["physical"] and b["enabled"] and b["name"] in qi.NAMES:
                try:
                    api.get_queue(b["id"],user_only=True)
                except Exception as exc:
                    if type(exc).__name__=="AuthorisationError":
                        return {"account":"login_required"}
                    rows[b["name"]]="unverified"
                    continue
                rows[b["name"]] = b["status"]
        return rows
    if provider == "quandela":
        from engines.quantum.quandela_cloud import QuandelaCloud
        client = LocalAccount("quandela", QuandelaCloud).get()
        return {name:bool(client.readiness(platform=name).get("ready"))
                for name in ("qpu:belenos","qpu:lucy")}
    raise ValueError("unknown provider")


if __name__ == "__main__":
    import sys
    from contextlib import redirect_stdout, redirect_stderr
    from io import StringIO
    try:
        if sys.argv[2:] == ["--link"]:
            link(sys.argv[1])
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            data = inventory(sys.argv[1])
    except Exception as exc:
        print(json.dumps({"unverified":type(exc).__name__}))
        sys.exit(1)
    print(json.dumps({"submission":False,"catalog":data}))
