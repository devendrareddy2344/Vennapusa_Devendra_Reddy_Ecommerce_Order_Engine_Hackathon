"""
Thin wrapper to match the requested microservice layout.

The underlying implementation lives in `order_engine.py`.
"""

from order_engine import ProductService

__all__ = ["ProductService"]

