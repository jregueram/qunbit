"""Bound CPU/memory use separately for paper forecasts and single-model inference."""
import os


def available_mib():
    if os.name == "nt":
        import ctypes
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("other", ctypes.c_uint64 * 5)]
        state = Status()
        state.length = ctypes.sizeof(state)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
            return state.available // 1048576
    return None


def sizing(threads, free_mib):
    # One BLAS thread per interpreter. Keep capacity for the engine, GUI and the OS.
    threads = max(1, threads)
    ram_limit = max(1, (free_mib - 4096) // 512) if free_mib is not None else 2
    return min(8, max(1, threads // 2 - 1), ram_limit), min(8, max(1, threads // 3))


THREADS = os.process_cpu_count() or 1
FORECAST_WORKERS, INFERENCE_THREADS = sizing(THREADS, available_mib())
