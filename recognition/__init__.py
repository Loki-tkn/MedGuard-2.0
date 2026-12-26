"""Optional recognition helpers for MedGuard 2.0.

These helpers do not change production scanning behavior. They provide
robustness experiments, structured extraction and candidate enrichment.
"""

from .pipeline import recognize_medicine

__all__ = ["recognize_medicine"]