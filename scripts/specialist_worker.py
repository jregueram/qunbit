"""Resident private specialist client for the owner's Debian node."""
import json
import time
from urllib.error import HTTPError

from scripts.cluster_node import CONFIG, ROOT, api, atomic
from scripts import specialist_kernel as kernel


def work(cfg, request=api):
    import resource
    def send(action, **params):
        return request(cfg["origin"], action, dict(credential=cfg["credential"],
                       specialists=dict(version=kernel.VERSION, **params)))

    task = send("claim")
    if not task.get("job"):
        return {"state": task.get("reason", "idle")}
    packet = kernel.unpack(task["packet"])
    if kernel.digest(packet) != task["job"] or packet["cycle"] != task["cycle"]:
        raise ValueError("Invalid assignment")
    start = time.time()
    begin = time.perf_counter()
    cpu = time.process_time_ns()
    output = kernel.calculate(packet)
    if len(output) != len(packet["roles"]):
        raise ValueError("Incomplete batch")
    usage = dict(ms=round((time.perf_counter()-begin)*1000, 3),
                 cpu_us=(time.process_time_ns()-cpu)//1000, at=start,
                 rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    encoded = kernel.pack(output)
    parts = [encoded[i:i+6000] for i in range(0, len(encoded), 6000)]
    if len(parts) > 20:
        raise ValueError("Report length exceeded")
    for i, part in enumerate(parts):
        reply = send("complete", job=task["job"], token=task["token"], index=i,
                     count=len(parts), chunk=part, usage=usage)
        if i+1 < len(parts) and reply.get("part") != i:
            raise ValueError("Incomplete receipt")
    if reply.get("accepted") is not True or reply.get("proof") != kernel.digest(output):
        return dict(state="unverified", cycle=task["cycle"])
    return dict(state="accepted", cycle=task["cycle"], proof=reply["proof"],
                evaluated=sum(v["status"]=="funcional" for v in output.values()),
                reports=len(output), usage=usage)


def main():
    status = ROOT/"specialist-status.json"
    state = {"version": kernel.VERSION, "accepted_this_session": 0, "started": time.time()}
    delay = 6
    while True:
        try:
            result = work(json.loads(CONFIG.read_text(encoding="utf-8")))
            delay = 6
            if result["state"] == "accepted":
                state["last"] = result
                state["accepted_this_session"] += 1
        except Exception as exc:
            result = dict(state="error", error=str(exc.code) if isinstance(exc, HTTPError)
                          else type(exc).__name__)
            delay = min(60, delay*2)
        state.update(poll=result, seen=time.time())
        atomic(status, state)
        time.sleep(delay)


if __name__ == "__main__":
    main()

