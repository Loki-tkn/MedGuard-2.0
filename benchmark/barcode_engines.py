"""Barcode engine wrappers for benchmarking. Engines are optional."""

import time
from dataclasses import dataclass, asdict
from typing import Any, Dict, List

from recognition.barcode import normalize_barcode

import cv2
import numpy as np
import psutil
from PIL import Image


@dataclass
class BarcodeResult:
    engine: str
    available: bool
    codes: List[Dict[str, Any]]
    elapsed_ms: float = 0.0
    error: str = ""

    def to_dict(self):
        return asdict(self)


def _normalize_code(code):
    norm = normalize_barcode(code["data"], code.get("type", ""))
    return {**code, "normalized": norm}


def _memory_snapshot():
    return psutil.Process().memory_info().rss / (1024 * 1024)


class BaseBarcodeEngine:
    name = "base"

    def available(self) -> bool:
        return False

    def run(self, image: Image.Image) -> BarcodeResult:
        raise NotImplementedError


class OpenCVBarcodeEngine(BaseBarcodeEngine):
    name = "opencv"

    def available(self) -> bool:
        return hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector")

    def run(self, image: Image.Image) -> BarcodeResult:
        result = BarcodeResult(engine=self.name, available=True, codes=[])
        if not self.available():
            result.available = False
            result.error = "OpenCV BarcodeDetector not available"
            return result
        try:
            t0 = time.perf_counter()
            gray = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
            detector = cv2.barcode.BarcodeDetector()
            codes = []
            # Multi-scale like production.
            img_h, img_w = gray.shape[:2]
            for scale in (1.0, 0.75, 0.5, 1.5):
                if scale != 1.0:
                    nw, nh = int(img_w * scale), int(img_h * scale)
                    if nw < 80 or nh < 80:
                        continue
                    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
                    trial_gray = cv2.resize(gray, (nw, nh), interpolation=interp)
                else:
                    trial_gray = gray
                res = detector.detectAndDecode(trial_gray)
                # Normalize return.
                decoded_info = None
                if isinstance(res, (tuple, list)):
                    if len(res) >= 2:
                        decoded_info = res[1]
                    else:
                        decoded_info = res[0]
                if isinstance(decoded_info, str):
                    decoded_info = [decoded_info]
                if isinstance(decoded_info, (list, tuple)):
                    for info in decoded_info:
                        info = str(info).strip()
                        if info and not any(c["data"] == info for c in codes):
                            codes.append({"data": info, "type": "BARCODE", "engine": self.name})
                if codes:
                    break
            # QR
            try:
                qr = cv2.QRCodeDetector()
                retval, qinfo, _, _ = qr.detectAndDecodeMulti(gray)
                if retval and qinfo:
                    for info in qinfo:
                        info = str(info).strip()
                        if info and not any(c["data"] == info for c in codes):
                            codes.append({"data": info, "type": "QRCODE", "engine": self.name})
            except Exception:
                pass
            result.codes = [_normalize_code(c) for c in codes]
            result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            result.error = str(exc)
        return result


class PyzbarEngine(BaseBarcodeEngine):
    name = "pyzbar"

    def available(self) -> bool:
        try:
            from pyzbar import pyzbar as _  # noqa: F401
            return True
        except Exception:
            return False

    def run(self, image: Image.Image) -> BarcodeResult:
        result = BarcodeResult(engine=self.name, available=True, codes=[])
        if not self.available():
            result.available = False
            result.error = "pyzbar not available"
            return result
        try:
            from pyzbar import pyzbar as pz
            import numpy as np
            t0 = time.perf_counter()
            gray = np.array(image.convert("L"))
            decoded = pz.decode(gray)
            codes = []
            for d in decoded:
                info = d.data.decode("utf-8", errors="replace").strip()
                if info and not any(c["data"] == info for c in codes):
                    codes.append({"data": info, "type": getattr(d, "type", "UNKNOWN"), "engine": self.name})
            result.codes = [_normalize_code(c) for c in codes]
            result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            result.available = False
            result.error = str(exc)
        return result


class ZXingEngine(BaseBarcodeEngine):
    name = "zxing"

    def available(self) -> bool:
        try:
            import zxing  # noqa: F401
            return True
        except Exception:
            return False

    def run(self, image: Image.Image) -> BarcodeResult:
        result = BarcodeResult(engine=self.name, available=True, codes=[])
        if not self.available():
            result.available = False
            result.error = "zxing not available"
            return result
        result.error = "zxing wrapper not implemented"
        return result


def available_barcode_engines():
    engines = [OpenCVBarcodeEngine(), PyzbarEngine(), ZXingEngine()]
    return [e for e in engines if e.available()]