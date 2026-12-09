"""Actor lifecycle states and legal transitions (PROJECT_SPEC section 5)."""

from __future__ import annotations

from enum import StrEnum


class ActorStatus(StrEnum):
    CREATED = "CREATED"
    QUEUED = "QUEUED"
    RESTORING = "RESTORING"
    RUNNING = "RUNNING"
    IDLE = "IDLE"
    CHECKPOINTING = "CHECKPOINTING"
    SUSPENDED = "SUSPENDED"
    RECOVERING = "RECOVERING"
    FAILED = "FAILED"


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class SlotState(StrEnum):
    FREE = "FREE"
    WARMING = "WARMING"
    STANDBY = "STANDBY"
    RESERVED = "RESERVED"
    ASSIGNED = "ASSIGNED"
    RELEASING = "RELEASING"
    QUARANTINED = "QUARANTINED"


class QueueReason(StrEnum):
    FIRST_RUN = "FIRST_RUN"
    RESUME = "RESUME"
    RECOVERY = "RECOVERY"


A = ActorStatus

# Spec state diagram, plus two documented additions:
#  - RESTORING -> IDLE: worker ready but no pending task (defensive; normally a task exists)
#  - FAILED -> QUEUED: a new task on a failed actor restarts from its last committed RP
ALLOWED_TRANSITIONS: dict[ActorStatus, frozenset[ActorStatus]] = {
    A.CREATED: frozenset({A.QUEUED}),
    A.QUEUED: frozenset({A.RESTORING, A.FAILED}),
    A.RESTORING: frozenset({A.RUNNING, A.IDLE, A.RECOVERING}),
    A.RUNNING: frozenset({A.IDLE, A.RECOVERING}),
    A.IDLE: frozenset({A.RUNNING, A.CHECKPOINTING, A.RECOVERING}),
    A.CHECKPOINTING: frozenset({A.SUSPENDED, A.RECOVERING}),
    A.SUSPENDED: frozenset({A.QUEUED}),
    A.RECOVERING: frozenset({A.QUEUED, A.SUSPENDED, A.FAILED}),
    A.FAILED: frozenset({A.QUEUED}),
}

# States in which the Actor legitimately holds a worker slot.
HOLDS_WORKER = frozenset({A.RESTORING, A.RUNNING, A.IDLE, A.CHECKPOINTING})


class IllegalTransition(Exception):  # noqa: N818
    def __init__(self, actor_id: str, current: str, target: str) -> None:
        super().__init__(f"actor {actor_id}: illegal transition {current} -> {target}")
        self.current = current
        self.target = target


def check_transition(actor_id: str, current: str, target: str) -> None:
    cur, tgt = ActorStatus(current), ActorStatus(target)
    if tgt not in ALLOWED_TRANSITIONS[cur]:
        raise IllegalTransition(actor_id, cur, tgt)
