"""
Thin wrapper to match the requested microservice layout.

The underlying implementation lives in `order_engine.py`.
"""

from order_engine import CartService

__all__ = ["CartService"]

