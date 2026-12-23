"""IBM Open Plan only. Runtime dependencies load exclusively inside the QPU worker."""

import cmath
from math import fsum
import os
from time import monotonic

SHOTS = 512
MAX_SECONDS = 20
# Maximum diagonal operator-norm error, up to a physically irrelevant common phase.
GLOBAL_PHASE_TOLERANCE = 1e-14


class BudgetUnavailable(Exception):
    pass


class OpenPlanUnavailable(BudgetUnavailable):
    pass


class ReserveProtected(BudgetUnavailable):
    """The verified free balance cannot cover the research ceiling and reserve."""


def build_circuit(spec):
    from qiskit import QuantumCircuit
    from qiskit.circuit.library import DiagonalGate

    bits = (len(spec["energies"]) - 1).bit_length()
    wires = list(range(bits))
    q = QuantumCircuit(bits)
    q.h(wires)
    q.append(
        DiagonalGate([cmath.exp(-1j * spec["gamma"] * e) for e in spec["energies"]]),
        wires,
    )
    q.rx(2 * spec["beta"], wires)
    q.measure_all()
    return q


def phase_masks(bits):
    """Order Pauli Z parities by target and cyclic Gray code on its controls."""
    for target in range(bits):
        controls = bits - target - 1
        for i in range(1 << controls):
            gray = i ^ (i >> 1)
            mask = (1 << target) | (gray << (target + 1))
            following = (i + 1) % (1 << controls)
            transition = gray ^ (following ^ (following >> 1))
            yield target, mask, target + transition.bit_length() if transition else None


def phase_angles(spec):
    energies = spec["energies"]
    n = len(energies)
    if n not in (4, 8):
        raise ValueError("El circuito de exposición requiere dos o tres cúbits.")
    scale = 2 * spec["gamma"] / n
    return [
        scale * fsum(e if (mask & state).bit_count() % 2 == 0 else -e
                     for state, e in enumerate(energies))
        for _, mask, _ in phase_masks(n.bit_length() - 1)
    ]


def parameterized_circuit(bits):
    from qiskit import QuantumCircuit
    from qiskit.circuit import Parameter, ParameterVector

    q = QuantumCircuit(bits)
    q.h(range(bits))
    angles = ParameterVector("phase", (1 << bits) - 1)
    mixer = Parameter("mixer")
    for i, (target, _, control) in enumerate(phase_masks(bits)):
        q.rz(angles[i], target)
        if control is not None:
            # The last CNOT in each block restores the target's original parity.
            q.cx(control, target)
    q.rx(mixer, range(bits))
    q.measure_all()
    return q, tuple(angles), mixer


class PhysicalCircuits:
    """Transpile one reusable dense topology per width and physical target."""

    def __init__(self, backend):
        from qiskit.transpiler import generate_preset_pass_manager

        self.compiler = generate_preset_pass_manager(
            backend=backend, optimization_level=1, seed_transpiler=19
        )
        self.templates = {}

    def bind(self, spec):
        values = phase_angles(spec)
        bits = len(spec["energies"]).bit_length() - 1
        # Compare unit complex numbers so whole turns and negative phases are
        # handled without losing precision to a subtraction of large energies.
        scale = -1j * spec["gamma"]
        phases = (cmath.exp(scale * energy) for energy in spec["energies"])
        reference = next(phases)
        if all(abs(phase - reference) <= GLOBAL_PHASE_TOLERANCE for phase in phases):
            values = [0.0] * len(values)
        if any(angle == 0 for angle in values):
            from qiskit import QuantumCircuit

            active = [(t, mask, angle) for (t, mask, _), angle in
                      zip(phase_masks(bits), values, strict=True) if angle != 0]
            if 2 * sum(mask.bit_count() - 1 for _, mask, _ in active) <= (1 << bits) - 2:
                # Direct parity rotations avoid entanglers for missing interactions.
                q = QuantumCircuit(bits)
                q.h(range(bits))
                for target, mask, angle in active:
                    controls = [k for k in range(target + 1, bits) if mask & (1 << k)]
                    for control in controls:
                        q.cx(control, target)
                    q.rz(angle, target)
                    for control in reversed(controls):
                        q.cx(control, target)
                q.rx(2 * spec["beta"], range(bits))
                q.measure_all()
                return self.compiler.run(q)
        if bits not in self.templates:
            q, angles, mixer = parameterized_circuit(bits)
            self.templates[bits] = self.compiler.run(q), angles, mixer
        circuit, angles, mixer = self.templates[bits]
        bindings = dict(zip(angles, values, strict=True))
        bindings[mixer] = 2 * spec["beta"]
        return circuit.assign_parameters(bindings)


class IBMOpen:
    def __init__(self):
        from qiskit_ibm_runtime import QiskitRuntimeService

        token = os.getenv("QUNBIT_IBM_TOKEN")
        saved = {}
        if not token and os.name == "nt":
            from security.ibm_local import load

            saved = load() or {}
            token = saved.get("token")
        instance = os.getenv("QUNBIT_IBM_INSTANCE") or saved.get("instance")
        options = {
            "channel": "ibm_quantum_platform",
            "plans_preference": ["open"],
            "instance": instance or "auto",
        }
        self.service = QiskitRuntimeService(
            **({"token": token} if token else {"name": "qunbit-open"}), **options
        )
        instances = [
            i["crn"] for i in self.service.instances() if i.get("plan") == "open"
        ]
        if not instances:
            raise OpenPlanUnavailable("No hay instancia Open Plan.")
        self.instance = instance or instances[0]
        if self.instance not in instances:
            raise OpenPlanUnavailable(
                "La instancia indicada no tiene Open Plan verificable."
            )
        self.backend = self.service.least_busy(
            instance=self.instance, operational=True, simulator=False, min_num_qubits=3
        )
        if (
            self.backend.configuration().simulator
            or self.backend.is_mock
            or not self.backend.status().operational
            or self.service.active_instance() != self.instance
        ):
            raise RuntimeError("No se pudo verificar el procesador físico Open Plan.")
        self.circuits = None
        self.compiled_at = 0.0

    def prefer_alternate(self, previous):
        """Diversify shadow batches only within the same verified Open Plan."""
        if self.circuits is not None or previous != self.backend.name:
            return
        try:
            limit = self.backend.status().pending_jobs + 3
            options = []
            for device in self.service.backends(instance=self.instance, simulator=False,
                                                operational=True, min_num_qubits=3):
                if (device.name == previous or device.is_mock or
                        device.configuration().simulator):
                    continue
                state = device.status()
                if state.operational and 0 <= state.pending_jobs <= limit:
                    options.append((state.pending_jobs, device.name, device))
        except Exception:
            # Optional discovery cannot change the active instance or force a retry.
            options = []
        if self.service.active_instance() != self.instance:
            raise OpenPlanUnavailable("Instancia de IBM sin verificar.")
        if options:
            self.backend = min(options, key=lambda x: x[:2])[2]

    def remaining(self):
        usage = self.service.usage()
        if self.service.active_instance() != self.instance:
            raise OpenPlanUnavailable(
                "No se pudo verificar el ámbito de la lectura de cuota."
            )
        if usage.get("usage_limit_reached"):
            return 0
        available = usage.get("usage_remaining_seconds")
        if not isinstance(available, (int, float)) or not 0 <= available < float("inf"):
            raise BudgetUnavailable("No se pudo verificar el saldo en segundos.")
        return available

    def connection_probe(self):
        state = self.backend.status()
        if (
            not state.operational
            or self.backend.configuration().simulator
            or self.backend.is_mock
        ):
            raise RuntimeError("IBM no confirma que el procesador esté operativo.")
        return self.remaining()

    def usage_of(self, job_id):
        job = self.service.job(job_id)
        if job.instance != self.instance:
            raise ValueError("Trabajo de otra instancia.")
        return job.metrics().get("usage", {}).get("qpu_charge_time_seconds")

    def submit(self, tag, specs, *, reserve_seconds=0):
        from qiskit_ibm_runtime import SamplerV2

        remaining = self.remaining()
        if remaining < 1:
            raise BudgetUnavailable("Sin cuota gratuita verificable.")
        now = monotonic()
        if self.circuits is None or now - self.compiled_at >= 3600:
            self.circuits = PhysicalCircuits(self.backend)
            self.compiled_at = now
        batch = [self.circuits.bind(spec) for spec in specs]
        sampler = SamplerV2(
            mode=self.backend,
            options={
                "max_execution_time": min(MAX_SECONDS, int(remaining)),
                "environment": {"job_tags": [tag]},
            },
        )
        if reserve_seconds:
            if self.remaining() < MAX_SECONDS + reserve_seconds:
                raise ReserveProtected("La reserva de uso gratuito tiene prioridad.")
        job = sampler.run(batch, shots=SHOTS)
        return job.job_id(), self.backend.name

    def find(self, tag):
        jobs = self.service.jobs(
            limit=2, instance=self.instance, job_tags=[tag], include_mocks=False
        )
        return (jobs[0].job_id(), jobs[0].backend().name) if len(jobs) == 1 else None

    def poll(self, job_id, backend_name, tag):
        job = self.service.job(job_id)
        backend = job.backend()
        if (
            backend.name != backend_name
            or backend.configuration().simulator
            or backend.is_mock
            or tag not in job.tags
            or job.instance != self.instance
        ):
            raise ValueError("No se verificó la identidad del trabajo físico.")
        status = job.status()
        self.remote_status = status
        if status == "DONE":
            result = job.result()
            metrics = job.metrics()
            finished = metrics.get("timestamps", {}).get("finished")
            return (
                "completed",
                [pub.data.meas.get_counts() for pub in result],
                finished,
                metrics.get("usage", {}).get("qpu_charge_time_seconds"),
            )
        if status in ("ERROR", "CANCELLED"):
            return "failed", None
        return "pending", None
