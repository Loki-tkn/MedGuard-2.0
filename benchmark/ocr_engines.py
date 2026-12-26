"""OCR engine wrappers for benchmarking. Engines are optional and never replace production."""

import time
from dataclasses import dataclass, asdict, field
from typing import Any, Dict, List

import numpy as np
import psutil
from PIL import Image

from recognition.ocr import EasyOCREngine as _Easy, PaddleOCREngine as _Paddle, OCRRunResult
from recognition.preprocessing import preprocess_variants


@dataclass
class OCRResult:
    engine: str
    available: bool
    text: str = ""
    confidence: float = 0.0
    regions: List[Dict[str, Any]] = field(default_factory=list)
    variants: Dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    memory_delta_mb: float = 0.0
    error: str = ""

    def to_dict(self):
        return asdict(self)


def _convert(result: OCRRunResult) -> OCRResult:
    return OCRResult(
        engine=result.engine,
        available=result.available,
        text=result.text,
        confidence=result.confidence,
        regions=[r.to_dict() for r in result.regions],
        variants=result.variants,
        elapsed_ms=result.elapsed_ms,
        memory_delta_mb=result.memory_delta_mb,
        error=result.error,
    )


class EasyOCREngine:
    name = "easyocr"

    def __init__(self, languages=("en",)):
        self._engine = _Easy(languages=languages)

    def available(self) -> bool:
        return self._engine.available()

    def run(self, image: Image.Image) -> OCRResult:
        return _convert(self._engine.run(image, variants=preprocess_variants(image)))


class PaddleOCREngine:
    name = "paddleocr"

    def __init__(self, lang="en"):
        self._engine = _Paddle(lang=lang)

    def available(self) -> bool:
        return self._engine.available()

    def run(self, image: Image.Image) -> OCRResult:
        return _convert(self._engine.run(image, variants=preprocess_variants(image)))


def available_ocr_engines():
    return [e for e in (EasyOCREngine(), PaddleOCREngine()) if e.available()]