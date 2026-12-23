"""Install only the recovery code before an official push; the existing HP task remains intact."""
import hashlib
import json
from scripts.release_host import install_plan, put, restore_files
from scripts.release_transition import event

# Dependencies first, the old scheduler entry point last. Every name is pinned in the reviewed tree.
RECOVERY_CODE=(
    "scripts/maintenance_coordination.py", "scripts/specialized_maintenance.py",
    "scripts/release_transition.py", "scripts/release_recovery.py","scripts/release_host.py",
    "scripts/release_bootstrap.py", "scripts/tailnet_release.py", "scripts/tablet_delivery.py",
    "scripts/publish_android.py", "scripts/publish_verified_client.py","scripts/health_interval.py",
)


def arm(root,source,previous,revision,meta):
    folder,files=install_plan(root,source,previous,revision,meta)
    expected={name:hashlib.sha256(files[name][1]).hexdigest() for name in RECOVERY_CODE if name in files and files[name][1] is not None}
    plan={"revision":revision,"files":expected}
    pin=folder/"bootstrap-plan.json"
    if pin.is_file() and json.loads(pin.read_bytes())!=plan:
        raise ValueError("La recuperación fijada no coincide con la revisión")
    if not pin.is_file():put(pin,json.dumps(plan,sort_keys=True).encode())
    deployed={}
    try:
        for name in RECOVERY_CODE:
            if name not in files:continue
            old,new=files[name]
            if new is None:raise ValueError("No se puede suprimir la recuperación durante la publicación")
            path=root/name
            actual=path.read_bytes() if path.exists() else None
            if actual==new:continue
            if actual!=old:raise ValueError("La herramienta operativa se ha modificado: "+name)
            put(path,new)
            deployed[name]=new
            if path.read_bytes()!=new:raise ValueError("La recuperación instalada no coincide")
    except BaseException:
        restore_files(root,folder,deployed)
        raise
    event(root,meta,"publication","recovery_armed",{"source":revision,"backup":folder.name,"files":list(deployed)})
    return folder
