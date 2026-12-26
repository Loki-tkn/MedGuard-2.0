"""MedGuard 2.0 recognition benchmark package.

This package is independent of the production Streamlit app. It only reads the
medicine database and image files. It never writes to the database or changes
production scanning behavior.
"""

from .runner import BenchmarkRunner

__all__ = ["BenchmarkRunner"]