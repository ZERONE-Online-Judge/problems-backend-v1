"""Read advisory queue telemetry with the scoped Problems service token."""

from math import ceil
from threading import Lock
from time import monotonic

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError

from . import core_judge


class QueueSnapshot(BaseModel):
    waiting_count: int = Field(ge=0)
    active_count: int = Field(ge=0)
    online_nodes: int = Field(ge=0)
    eligible_slots: int = Field(ge=0)
    free_slots: int = Field(ge=0)
    paused: bool
    competing_work: bool
    typical_job_seconds: float | None = Field(ge=0, allow_inf_nan=False)
    uncontested_free_slots: int | None = Field(default=None, ge=0)
    shared_delay_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    waiting_positions: dict[str, int]


_lock = Lock()
_snapshot: QueueSnapshot | None = None
_next_refresh = 0.0


def snapshot() -> QueueSnapshot | None:
    if not core_judge.enabled():
        return None
    global _snapshot, _next_refresh
    with _lock:
        if monotonic() >= _next_refresh:
            try:
                _snapshot = QueueSnapshot.model_validate(core_judge.request("/queue-status", timeout=2))
            except (HTTPException, ValidationError):
                _snapshot = None
            _next_refresh = monotonic() + 4
        return _snapshot


def estimate(queue: QueueSnapshot | None, ahead: int):
    """Estimate when a worker slot becomes available for this queue position."""
    if queue is None:
        return None, "offline"
    if queue.paused:
        return None, "paused"
    if not queue.online_nodes or not queue.eligible_slots:
        return None, "offline"
    free_slots = queue.uncontested_free_slots
    if free_slots is None:
        free_slots = 0 if queue.competing_work else queue.free_slots
    if free_slots > ahead:
        return 0, "ready"
    if queue.competing_work:
        if queue.shared_delay_seconds is None:
            return None, "insufficient_data"
        own_backlog = ahead + queue.active_count + 1 - queue.eligible_slots
        if own_backlog > 0 and queue.typical_job_seconds is None:
            return None, "insufficient_data"
        own_rounds = ceil(max(0, own_backlog) / queue.eligible_slots)
        return max(1, ceil(queue.shared_delay_seconds + own_rounds * (queue.typical_job_seconds or 0))), "estimated"
    if queue.typical_job_seconds is None or (not queue.active_count and not queue.free_slots):
        return None, "insufficient_data"
    rounds = ceil((ahead - queue.free_slots + 1) / queue.eligible_slots)
    return max(1, ceil(rounds * queue.typical_job_seconds)), "estimated"
