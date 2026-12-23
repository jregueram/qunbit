"""Translate an intraday Qunbit proposal to a Perceval payload in the isolated SDK."""

import json
import os
import sys

from engines.quantum.quandela_cloud import HOST
from engines.quantum.quandela_photonic import build_photonic_circuit


def payload(spec, tag, shots, platform="qpu:belenos"):
    from perceval import BasicState
    from perceval.algorithm import Sampler
    from perceval.providers.quandela.rpc_handler import RPCHandler
    from perceval.runtime.legacy.remote_processor import RemoteProcessor

    class Prepared(Exception):
        pass

    class CompileOnly(RPCHandler):
        def create_job(self, data):
            raise Prepared(data)

    if platform not in ("qpu:ascella", "qpu:belenos"):
        raise ValueError("Plataforma Explorer desconocida.")
    rpc = CompileOnly(platform, HOST, os.environ["QUNBIT_QUANDELA_TOKEN"])
    processor = RemoteProcessor(rpc_handler=rpc)
    circuit = build_photonic_circuit(spec)
    processor.set_circuit(circuit)
    processor.with_input(BasicState([1] + [0] * (circuit.m - 1)))
    processor.min_detected_photons_filter(1)
    sampler = Sampler(processor, max_shots_per_call=shots)
    sampler.default_job_name = tag
    try:
        sampler.sample_count.execute_async(shots)
    except Prepared as finished:
        return finished.args[0]
    raise RuntimeError("Perceval no produjo el circuito.")


if __name__ == "__main__":
    data = json.load(sys.stdin)
    if "result" in data:
        from engines.quantum.belenos_receipt import decode_response

        output = decode_response(data["result"], data["modes"])
    else:
        output = payload(data["spec"], data["tag"], data["shots"], data.get("platform", "qpu:belenos"))
    print(json.dumps(output, allow_nan=False))
