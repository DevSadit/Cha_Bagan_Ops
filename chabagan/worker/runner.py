"""Runs agent loops in the background so an operator can watch a run step by step and stop it
(take over, or press the kill switch) while it is running. Also sweeps approval timeouts.
Checkpoint 3 moves this into the separate worker process behind the outbox."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from ..core.agent import AgentLoop


class AgentRunner:
    def __init__(self, service: Any, factories: dict[str, Callable[[], Any]]):
        self.svc, self.factories = service, factories
        self._lock = threading.Lock()
        self._runs: dict[str, dict] = {}            # incident id -> run info
        self._sweeper: threading.Thread | None = None

    def adapters(self) -> list[str]:
        return list(self.factories)

    def status(self, iid: str) -> dict | None:
        with self._lock:
            r = self._runs.get(iid)
            return None if r is None else {k: v for k, v in r.items() if k not in ("thread", "stop")}

    def running(self, iid: str) -> bool:
        with self._lock:
            r = self._runs.get(iid)
            return bool(r and r["state"] == "running")

    def start(self, iid: str, adapter: str = "configured", background: bool = True) -> dict:
        if adapter not in self.factories:
            raise ValueError(f"unknown reasoning adapter {adapter!r}; use one of {', '.join(self.factories)}")
        inc = self.svc.incident(iid)                    # 404 for unknown incidents
        if inc.get('analysis_pending'):
            raise self.svc.Conflict("The initial investigation is still running. Wait before starting the agent.",
                                    code="ANALYSIS_IN_PROGRESS")
        with self._lock:
            if iid in self._runs and self._runs[iid]["state"] == "running":
                return {k: v for k, v in self._runs[iid].items() if k not in ("thread", "stop")} | {"already_running": True}
            run_id = self.svc.store.next_id("RUN")
            stop = threading.Event()
            info = {"run_id": run_id, "incident_id": iid, "adapter": adapter, "state": "running", "stop": stop,
                    "started_at": time.time()}
            self._runs[iid] = info
        reasoning = self.factories[adapter]()
        self.svc.store.set_setting(f'agent_stop:{iid}', False)
        loop = AgentLoop(self.svc, reasoning, run_id,
                         should_stop=lambda: stop.is_set() or self.svc.store.get_setting(f'agent_stop:{iid}', False),
                         sleep=(lambda s: stop.wait(s)) if background else (lambda s: None))

        def work() -> None:
            try:
                loop.run(iid)
                info["state"] = "stopped" if stop.is_set() else "finished"
            except Exception as exc:          # recorded; never kills the API
                info["state"], info["error"] = "failed", repr(exc)
            info["steps"] = len(loop.steps)

        if background:
            t = threading.Thread(target=work, name=f"agent-{iid}", daemon=True)
            info["thread"] = t
            t.start()
        else:
            work()
        return {k: v for k, v in info.items() if k not in ("thread", "stop")}

    def take_over(self, iid: str) -> bool:
        self.svc.store.set_setting(f'agent_stop:{iid}', True)
        with self._lock:
            r = self._runs.get(iid)
            if not r or r["state"] != "running":
                return False
            r["stop"].set()
            return True

    def stop_all(self) -> int:
        with self._lock:
            n = 0
            for r in self._runs.values():
                if r["state"] == "running":
                    r["stop"].set()
                    n += 1
            return n

    def start_sweeper(self, every_seconds: float = 15.0) -> None:
        if self._sweeper:
            return

        def loop() -> None:
            while True:
                try:
                    self.svc.sweep_approvals()
                except Exception:              # noqa: BLE001 - a failed sweep is retried next tick
                    pass
                time.sleep(every_seconds)

        self._sweeper = threading.Thread(target=loop, name="approval-sweeper", daemon=True)
        self._sweeper.start()
