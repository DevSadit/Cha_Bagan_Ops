"""Small driven adapters: clocks, in-app notifier, YAML/.env configuration."""
from __future__ import annotations

import os
import re
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ..core.config import AgentConfig, SloConfig
from ..core.model import Dataset
from ..core.timeutil import parse_ts


class SystemClock:
    name = "system"

    def now(self, dataset: Dataset | None = None) -> datetime:
        return datetime.now(timezone.utc)


class ReplayClock:
    """Decision time for a replayed fixture: the fixture's declared decision_time, else its window end."""
    name = "replay"

    def now(self, dataset: Dataset | None = None) -> datetime:
        if dataset is None:
            return datetime.now(timezone.utc)
        dt = dataset.context.get("decision_time")
        return parse_ts(dt) if dt else dataset.window.end


class InAppNotifier:
    def __init__(self, maxlen: int = 200):
        self.items: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def notify(self, kind: str, entity_id: str, message: str) -> None:
        with self._lock:
            self.items.appendleft({"at": datetime.now(timezone.utc).isoformat(), "kind": kind,
                                   "entity_id": entity_id, "message": message})


def load_env(path: Path) -> None:
    """Minimal .env reader (no secret ever lives in git; .env is ignored)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


class ConfigSource:
    """Reads config/slo.yaml on demand so a reload recomputes from stored data with no restart."""

    def __init__(self, slo_path: Path, agent_path: Path):
        self.slo_path, self.agent_path = Path(slo_path), Path(agent_path)
        self._slo: SloConfig | None = None
        self._lock = threading.Lock()
        self.reload()

    def reload(self) -> SloConfig:
        with self._lock:
            raw = yaml.safe_load(self.slo_path.read_text(encoding="utf-8")) or {}
            self._slo = SloConfig.from_dict(raw)
            agent = self.agent()
            if os.environ.get("AGENT_STEP_DELAY_SECONDS"):          # tests and scripted demos run without pauses
                agent.setdefault("agent", {})["step_delay_seconds"] = float(os.environ["AGENT_STEP_DELAY_SECONDS"])
            self._agent = AgentConfig.from_dict(agent)
            return self._slo

    def agent_config(self) -> AgentConfig:
        return self._agent

    def slo(self) -> SloConfig:
        return self._slo  # type: ignore[return-value]

    def agent(self) -> dict[str, Any]:
        return yaml.safe_load(self.agent_path.read_text(encoding="utf-8")) or {}

    def set_objective(self, service: str, objective: float) -> SloConfig:
        """Edit only the objective line of one service, keeping comments, then reload."""
        if not 0 < objective < 1:
            raise ValueError("objective must be between 0 and 1 (e.g. 0.999)")
        text = self.slo_path.read_text(encoding="utf-8")
        block = re.search(rf"(?ms)^  {re.escape(service)}:\n(.*?)(?=^\S|^  \S|\Z)", text)
        if not block:
            raise KeyError(service)
        new_block = re.sub(r"(?m)^(\s+objective:\s*)[0-9.]+", rf"\g<1>{objective}", block.group(0), count=1)
        self.slo_path.write_text(text[: block.start()] + new_block + text[block.end():], encoding="utf-8")
        return self.reload()
