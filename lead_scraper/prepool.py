"""Process pool for pure-CPU HTML / prompt-input work (page render, build_input).

The runner is one process; its worker threads share one GIL. The functions run here take plain picklable
inputs and return plain picklable outputs (no db access, no shared mutable state), so they can run in
worker processes on other cores. Any pool problem (broken pool, worker exception, pickling) falls back to
computing in-process: a lead never fails because of the pool.

Env: LS_PREP_PROCS (default 4; 0 = disabled, everything in-process), LS_PREP_CPUS (default '12-15';
skipped when the machine has 12 CPUs or fewer), LS_PREP_MIN_BYTES (default 20000: smaller inputs are
computed in-process because IPC would dominate).
"""
from __future__ import annotations

import logging
import multiprocessing
import os
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

log = logging.getLogger(__name__)

_lock = threading.Lock()
_pool: ProcessPoolExecutor | None = None
_breaks = 0
MAX_BREAKS = 2             # pool recreated once after a break; the second break disables it for good
_disabled = False


def procs() -> int:
    try:
        return max(0, int(os.environ.get('LS_PREP_PROCS', '4')))
    except ValueError:
        return 4


def min_bytes() -> int:
    try:
        return int(os.environ.get('LS_PREP_MIN_BYTES', '20000'))
    except ValueError:
        return 20000


def _init_worker(cpus: str) -> None:
    try:
        if (os.cpu_count() or 0) > 12 and cpus:
            os.sched_setaffinity(0, _parse_cpus(cpus))
    except (OSError, ValueError, AttributeError):
        pass
    try:
        os.nice(10)
    except OSError:
        pass


def _parse_cpus(spec: str) -> set[int]:
    out: set[int] = set()
    for part in spec.split(','):
        part = part.strip()
        if not part:
            continue
        if '-' in part:
            a, b = part.split('-', 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return out


def _get_pool() -> ProcessPoolExecutor | None:
    global _pool
    n = procs()
    if n <= 0 or _disabled:
        return None
    with _lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max_workers=n, mp_context=multiprocessing.get_context('forkserver'),
                                        initializer=_init_worker,
                                        initargs=(os.environ.get('LS_PREP_CPUS', '12-15'),))
        return _pool


def _discard(pool) -> None:
    """Drop a broken pool; after MAX_BREAKS breaks stay in-process."""
    global _pool, _breaks, _disabled
    with _lock:
        if _pool is pool:
            _pool = None
            _breaks += 1
            if _breaks >= MAX_BREAKS:
                _disabled = True
                log.warning('prepool: pool broke %d times, computing in-process from now on', _breaks)
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass


def shutdown() -> None:
    global _pool
    with _lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def reset() -> None:
    """Tests: forget breakage state and drop the pool."""
    global _breaks, _disabled
    shutdown()
    _breaks, _disabled = 0, False


def run(fn, *args, size: int = 0, **kwargs):
    """fn(*args, **kwargs) in a pool worker; in-process when the pool is off / the input is small /
    anything about the pool fails. fn must be a module-level function; args and result picklable."""
    if size < min_bytes():
        return fn(*args, **kwargs)
    pool = _get_pool()
    if pool is None:
        return fn(*args, **kwargs)
    try:
        return pool.submit(fn, *args, **kwargs).result()
    except BrokenProcessPool:
        _discard(pool)
    except Exception as e:            # worker raised / pickling failed: recompute here (raises as before if real)
        log.debug('prepool: %s in worker, falling back in-process', type(e).__name__)
    return fn(*args, **kwargs)
