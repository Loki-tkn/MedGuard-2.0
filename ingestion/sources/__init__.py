"""Registry of MedGuard ingestion source adapters."""
from .dailymed import DailyMedAdapter
from .dav import DAVAdapter
from .ema import EMAAdapter
from .italy import AIFAItalyAdapter
from .openfda import OpenFDAAdapter
from .poland import PolandAdapter
from .rxnorm import RxNormAdapter

ADAPTER_CLASSES = [
    OpenFDAAdapter,
    DailyMedAdapter,
    DAVAdapter,
    EMAAdapter,
    AIFAItalyAdapter,
    PolandAdapter,
    RxNormAdapter,
]

SOURCE_CODES = [cls.code for cls in ADAPTER_CLASSES]


def get_adapter(code):
    wanted = str(code or "").strip().upper()
    for cls in ADAPTER_CLASSES:
        if cls.code == wanted:
            return cls()
    raise KeyError(f"Unknown source: {code}")


def all_adapters(include_disabled=False):
    adapters = [cls() for cls in ADAPTER_CLASSES]
    if include_disabled:
        return adapters
    return [a for a in adapters if a.enabled_by_default]
