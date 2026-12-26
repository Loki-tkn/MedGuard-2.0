"""Barcode detection and normalization helpers."""

import time
from dataclasses import dataclass, asdict, field
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
from PIL import Image

from .preprocessing import to_rgb_array


@dataclass
class BarcodeDetection:
    engine: str
    original_value: str
    normalized_value: str
    symbology: str
    format: str
    valid_checksum: Optional[bool]
    attempt: str = ""
    bbox: Any = None

    def to_dict(self):
        return asdict(self)


def _checksum_ok(code: str) -> Optional[bool]:
    if not code.isdigit():
        return None
    if len(code) not in (8, 12, 13, 14):
        return None
    body = [int(d) for d in code[:-1]]
    check = int(code[-1])
    total = 0
    for index, digit in enumerate(reversed(body)):
        total += digit * (3 if index % 2 == 0 else 1)
    expected = (10 - (total % 10)) % 10
    return expected == check


def _expand_upc_e(code: str) -> str:
    """Expand 8-digit UPC-E to 12-digit UPC-A."""
    if len(code) != 8 or not code.isdigit():
        return code
    # Standard UPC-E expansion.
    d0, d1, d2, d3, d4, d5, d6, check = code
    if d6 in ("0", "1", "2"):
        upc_a = d0 + d6 + "0000" + d1 + d2 + d3 + d4 + d5 + check
    elif d6 == "3":
        upc_a = d0 + d1 + d2 + d3 + "00000" + d4 + d5 + check
    elif d6 == "4":
        upc_a = d0 + d1 + d2 + d3 + d4 + "00000" + d5 + check
    else:
        upc_a = d0 + d1 + d2 + d3 + d4 + d5 + "0000" + check
    return upc_a


def normalize_barcode(code: str, symbology: str = "") -> Dict[str, Any]:
    original = str(code or "").strip()
    digits = "".join(ch for ch in original if ch.isdigit())
    sym = str(symbology or "").strip()
    fmt = "unknown"
    normalized = original

    if len(digits) == 13:
        fmt = "EAN-13"
        normalized = digits
    elif len(digits) == 8:
        # Could be EAN-8 or UPC-E. Prefer UPC-E expansion only if symbology says so.
        if "UPC" in sym.upper() and ("E" in sym.upper() or "UPCE" in sym.upper().replace("-", "")):
            expanded = _expand_upc_e(digits)
            fmt = "UPC-E"
            normalized = expanded
        else:
            fmt = "EAN-8"
            normalized = digits
    elif len(digits) == 12:
        fmt = "UPC-A"
        normalized = "0" + digits  # canonical GTIN-13 form
    elif len(digits) == 14:
        fmt = "GTIN-14"
        normalized = digits
    else:
        fmt = "unknown"
        normalized = original

    return {
        "original_value": original,
        "normalized_value": normalized,
        "symbology": sym or fmt,
        "format": fmt,
        "valid_checksum": _checksum_ok(normalized if normalized.isdigit() else digits),
        "digit_count": len(digits),
    }


def _opencv_decode(gray: np.ndarray) -> List[Dict[str, Any]]:
    results = []
    if not (hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector")):
        return results
    try:
        detector = cv2.barcode.BarcodeDetector()
        res = detector.detectAndDecode(gray)
        decoded_info = None
        if isinstance(res, (tuple, list)):
            decoded_info = res[1] if len(res) >= 2 else res[0]
        if isinstance(decoded_info, str):
            decoded_info = [decoded_info]
        decoded_type = None
        if isinstance(res, (tuple, list)) and len(res) >= 3:
            decoded_type = res[2]
        if isinstance(decoded_type, str):
            decoded_type = [decoded_type]
        if not isinstance(decoded_type, (list, tuple)):
            decoded_type = []
        for i, info in enumerate(decoded_info or []):
            info = str(info).strip()
            if not info:
                continue
            sym = str(decoded_type[i]) if i < len(decoded_type) and decoded_type[i] else "BARCODE"
            results.append({"data": info, "type": sym, "engine": "opencv"})
    except Exception:
        pass
    # QR
    try:
        qr = cv2.QRCodeDetector()
        retval, qinfo, _, _ = qr.detectAndDecodeMulti(gray)
        if retval and qinfo:
            for info in qinfo:
                info = str(info).strip()
                if info:
                    results.append({"data": info, "type": "QRCODE", "engine": "opencv"})
    except Exception:
        try:
            info_str, _, _ = qr.detectAndDecode(gray)
            if info_str and str(info_str).strip():
                results.append({"data": str(info_str).strip(), "type": "QRCODE", "engine": "opencv"})
        except Exception:
            pass
    return results


def _pyzbar_decode(gray: np.ndarray) -> List[Dict[str, Any]]:
    results = []
    try:
        from pyzbar import pyzbar as pz
    except Exception:
        return results
    try:
        for d in pz.decode(gray):
            info = d.data.decode("utf-8", errors="replace").strip()
            if info:
                results.append({"data": info, "type": getattr(d, "type", "UNKNOWN"), "engine": "pyzbar"})
    except Exception:
        pass
    return results


def _make_transforms(image: Image.Image) -> List[Tuple[str, Image.Image]]:
    transforms = [("original", image)]
    # Rotations
    for angle in (90, 180, 270):
        transforms.append((f"rotate_{angle}", image.rotate(angle, expand=True)))
    # Scales
    for scale in (0.5, 2.0):
        w, h = image.size
        nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
        interp = Image.BILINEAR if scale < 1 else Image.BICUBIC
        transforms.append((f"scale_{scale}", image.resize((nw, nh), interp)))
    # Center crop
    w, h = image.size
    cw, ch = int(w * 0.8), int(h * 0.8)
    if cw > 20 and ch > 20:
        left = (w - cw) // 2
        top = (h - ch) // 2
        transforms.append(("center_crop", image.crop((left, top, left + cw, top + ch))))
    return transforms


def detect_barcodes(image: Image.Image, engines: Optional[List[str]] = None) -> List[BarcodeDetection]:
    """Try multiple engines, scales, rotations and crops. Does not raise on missing engines."""
    if engines is None:
        engines = ["opencv", "pyzbar", "zxing"]
    detections: List[BarcodeDetection] = []
    seen = set()

    for attempt_name, variant in _make_transforms(image):
        gray = np.array(variant.convert("L"))
        for engine in engines:
            raw_list = []
            if engine == "opencv":
                raw_list = _opencv_decode(gray)
            elif engine == "pyzbar":
                raw_list = _pyzbar_decode(gray)
            elif engine == "zxing":
                raw_list = []  # not installed in this environment
            for raw in raw_list:
                norm = normalize_barcode(raw["data"], raw.get("type", ""))
                key = (norm["normalized_value"], raw.get("type", ""))
                if key in seen:
                    continue
                seen.add(key)
                detections.append(BarcodeDetection(
                    engine=engine,
                    original_value=raw["data"],
                    normalized_value=norm["normalized_value"],
                    symbology=norm["symbology"],
                    format=norm["format"],
                    valid_checksum=norm["valid_checksum"],
                    attempt=attempt_name,
                    bbox=None,
                ))
    return detections


def engine_available(engine: str) -> bool:
    if engine == "opencv":
        return hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector")
    if engine == "pyzbar":
        try:
            from pyzbar import pyzbar as _  # noqa: F401
            return True
        except Exception:
            return False
    if engine == "zxing":
        try:
            import zxing  # noqa: F401
            return True
        except Exception:
            return False
    return False