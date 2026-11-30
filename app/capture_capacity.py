"""Resource budget for screenshot workers; no plugin is loaded to calculate it."""
import ctypes
import os

MIB = 1024 ** 2
GIB = 1024 ** 3
MAX_LANES = 8
RESERVE_BYTES = GIB
WORKER_BUDGET_BYTES = GIB


class _MemoryStatus(ctypes.Structure):
    _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32),
                *[(name, ctypes.c_uint64) for name in ('total_physical', 'available_physical',
                  'total_page', 'available_page', 'total_virtual', 'available_virtual', 'extended')]]


def available_memory() -> int | None:
    if os.name != 'nt':
        return None
    status = _MemoryStatus()
    status.length = ctypes.sizeof(status)
    return int(status.available_physical) if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None


def plan(available: int | None = None, cpus: int | None = None, worker_gb: int = 1) -> dict:
    available = available_memory() if available is None else available
    cpus = cpus or os.cpu_count() or 2
    cpu_lanes = max(1, cpus // 2)
    budget = max(WORKER_BUDGET_BYTES, worker_gb * GIB)
    memory_lanes = max(1, (available - RESERVE_BYTES) // budget) if available is not None else 2
    return {'lanes': min(MAX_LANES, cpu_lanes, memory_lanes), 'logical_cpus': cpus,
            'available_mb': round(available / MIB) if available is not None else None,
            'worker_budget_mb': budget // MIB, 'reserve_mb': RESERVE_BYTES // MIB}
