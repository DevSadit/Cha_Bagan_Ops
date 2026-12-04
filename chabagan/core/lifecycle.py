"""Incident lifecycle (Section 9) as the State pattern: each status is a class that knows the
only statuses it may move to. Invalid transitions are impossible by construction - the only
way to change status is `IncidentState.transition`, which refuses anything else."""
from __future__ import annotations

from enum import Enum


class Status(str, Enum):
    DETECTED = "DETECTED"
    ATTRIBUTING = "ATTRIBUTING"
    ATTRIBUTED = "ATTRIBUTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    RESOLVED = "RESOLVED"
    ESCALATED = "ESCALATED"


class InvalidTransition(Exception):
    def __init__(self, current: Status, target: Status, allowed: frozenset[Status]):
        self.current, self.target, self.allowed = current, target, allowed
        super().__init__(f"cannot move from {current.value} to {target.value}; "
                         f"allowed from {current.value}: {', '.join(sorted(s.value for s in allowed)) or 'none'}")


class _State:
    status: Status
    allowed: frozenset[Status] = frozenset()
    terminal_requires: str | None = None

    def can(self, target: Status) -> bool:
        return target in self.allowed


class Detected(_State):
    status = Status.DETECTED
    allowed = frozenset({Status.ATTRIBUTING, Status.ESCALATED})


class Attributing(_State):
    status = Status.ATTRIBUTING
    allowed = frozenset({Status.ATTRIBUTED, Status.NEEDS_REVIEW, Status.ESCALATED})


class Attributed(_State):
    status = Status.ATTRIBUTED
    allowed = frozenset({Status.PLANNING, Status.NEEDS_REVIEW, Status.ESCALATED})


class NeedsReview(_State):
    status = Status.NEEDS_REVIEW
    allowed = frozenset({Status.ATTRIBUTING, Status.ESCALATED})


class Planning(_State):
    status = Status.PLANNING
    allowed = frozenset({Status.AWAITING_APPROVAL, Status.EXECUTING, Status.ESCALATED, Status.NEEDS_REVIEW})


class AwaitingApproval(_State):
    status = Status.AWAITING_APPROVAL
    allowed = frozenset({Status.EXECUTING, Status.NEEDS_REVIEW, Status.ESCALATED})   # escalate on approval timeout


class Executing(_State):
    status = Status.EXECUTING
    allowed = frozenset({Status.VERIFYING, Status.ESCALATED})


class Verifying(_State):
    status = Status.VERIFYING
    allowed = frozenset({Status.RESOLVED, Status.PLANNING, Status.ESCALATED})


class Resolved(_State):
    status = Status.RESOLVED
    allowed = frozenset({Status.ATTRIBUTING})   # reopen, keeping the original closure


class Escalated(_State):
    status = Status.ESCALATED
    allowed = frozenset({Status.PLANNING})      # a human resumes


_STATES: dict[Status, _State] = {cls.status: cls() for cls in
                                 (Detected, Attributing, Attributed, NeedsReview, Planning, AwaitingApproval,
                                  Executing, Verifying, Resolved, Escalated)}


class IncidentState:
    def __init__(self, status: Status | str):
        self._state = _STATES[Status(status)]

    @property
    def status(self) -> Status:
        return self._state.status

    def allowed(self) -> frozenset[Status]:
        return self._state.allowed

    def transition(self, target: Status | str, *, verification_recorded: bool = False,
                   closure_recorded: bool = False) -> Status:
        target = Status(target)
        if not self._state.can(target):
            raise InvalidTransition(self.status, target, self._state.allowed)
        if target == Status.RESOLVED and not (verification_recorded and closure_recorded):
            raise InvalidTransition(self.status, target, frozenset())
        self._state = _STATES[target]
        return target
