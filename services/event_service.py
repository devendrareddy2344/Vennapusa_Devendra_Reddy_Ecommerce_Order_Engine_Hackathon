"""
Event-driven simulation wrapper.

The actual event execution logic lives inside `order_engine.py`.
"""

from __future__ import annotations

from typing import Any, Dict, List

from order_engine import Event


class EventService:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def process_events(self, events: List[Event], handlers: Dict[str, Any]) -> None:
        # Uses the engine's internal event processor.
        self.engine._process_events(events, handlers)


__all__ = ["Event", "EventService"]

