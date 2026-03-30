"""
Audit logger wrapper for the requested folder layout.

The engine keeps immutable logs internally; this module provides a simple view.
"""

from __future__ import annotations

from typing import List

from order_engine import OrderEngine


class Logger:
    def __init__(self, engine: OrderEngine) -> None:
        self.engine = engine

    def view_logs(self) -> List[str]:
        return self.engine.view_logs()


__all__ = ["Logger"]

