from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as app_module


def test_same_lib_mode_runs_concurrently():
    entered = threading.Barrier(3)
    release = threading.Event()
    state_lock = threading.Lock()
    active = 0
    max_active = 0

    def worker():
        nonlocal active, max_active
        with app_module._LIB_MODE_GUARD.shared("batch", ensure_fn=lambda: None):
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            entered.wait(timeout=5)
            release.wait(timeout=5)
            with state_lock:
                active -= 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        entered.wait(timeout=5)
        release.set()
        for future in futures:
            future.result(timeout=5)

    assert max_active == 2


def test_first_shared_mode_runs_ensure():
    guard = app_module._LibModeGuard()
    seen = []

    with guard.shared("agent", ensure_fn=lambda: seen.append("agent-ensure")):
        assert guard._mode == "agent"

    assert seen == ["agent-ensure"]


def test_same_thread_rejects_nested_cross_mode():
    guard = app_module._LibModeGuard()

    with pytest.raises(RuntimeError):
        with guard.shared("batch", ensure_fn=lambda: None):
            with guard.shared("agent", ensure_fn=lambda: None):
                pass


def test_batch_and_agent_modes_are_exclusive():
    agent_entered = threading.Event()
    release_agent = threading.Event()
    batch_finished = threading.Event()
    order = []

    def agent_worker():
        with app_module._LIB_MODE_GUARD.shared("agent", ensure_fn=lambda: None):
            order.append("agent")
            agent_entered.set()
            release_agent.wait(timeout=5)
            order.append("agent-done")

    with ThreadPoolExecutor(max_workers=1) as pool:
        agent_future = pool.submit(agent_worker)
        assert agent_entered.wait(timeout=5)
        time.sleep(0.05)

        def switch_to_batch():
            app_module._LIB_MODE_GUARD.switch_to("batch", ensure_fn=lambda: None)
            order.append("batch")
            batch_finished.set()

        with ThreadPoolExecutor(max_workers=1) as switch_pool:
            switch_future = switch_pool.submit(switch_to_batch)
            time.sleep(0.05)
            assert "batch" not in order
            release_agent.set()
            assert batch_finished.wait(timeout=5)
            switch_future.result(timeout=5)

        agent_future.result(timeout=5)

    assert order.index("agent") < order.index("agent-done")
    assert order.index("agent-done") <= order.index("batch")
