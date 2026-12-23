"""Local contracts of installed SDKs. Never submit provider jobs or connect to an account."""
from pathlib import Path
import os
import sys
import tempfile
import unittest

TESTS={
    "study-ml":["test_prospective_net.Prospective.test_full_rolling_model",
                "test_covariance_study.WeeklyCovarianceStudy.test_sklearn_on_all_archived_windows"],
    "qpu-iqm":["test_iqm_free.SDKContractTest","test_v2_quantum.QuantumExposure.test_qiskit_aer_independent_backend"],
    "qpu-proveedores":["test_open_quantum_provider.SDKContractTest"],
    "qpu-quandela":["test_quandela_photonic.PhotonicCircuit"]
}


def offline(event,args):
    if event in ("socket.connect","socket.bind","socket.getaddrinfo","socket.sendto"):
        raise PermissionError("Offline unit test")


if __name__=="__main__":
    root=Path(__file__).resolve().parents[1]
    sys.path[:0]=[str(root),str(root/"tests")]
    profile,=sys.argv[1:]
    keep={"SYSTEMROOT","PATH","TEMP","TMP","COMSPEC","WINDIR","PATHEXT","PROCESSOR_ARCHITECTURE","NUMBER_OF_PROCESSORS"}
    for k in list(os.environ):
        if k.upper() not in keep:
            del os.environ[k]
    folder=tempfile.mkdtemp(prefix="sdk")
    os.environ.update(HOME=folder,USERPROFILE=folder,APPDATA=folder,LOCALAPPDATA=folder,
        MPLCONFIGDIR=folder,OMP_NUM_THREADS="1",OPENBLAS_NUM_THREADS="1",RAYON_NUM_THREADS="1",
        QISKIT_PARALLEL="FALSE",PYTHONDONTWRITEBYTECODE="1")
    sys.addaudithook(offline)
    suite=unittest.defaultTestLoader.loadTestsFromNames(TESTS[profile])
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() and not result.skipped else 1)
