"""Audit available benchmark dependencies and hardware. Read-only."""

import json
import platform
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import psutil

results = {
    "python": sys.version,
    "platform": platform.platform(),
    "cpu_count": psutil.cpu_count(),
    "memory_gb": round(psutil.virtual_memory().total / (1024 ** 3), 2),
    "dependencies": {},
}

def check(name, import_name=None):
    import_name = import_name or name
    try:
        mod = __import__(import_name)
        version = getattr(mod, "__version__", "unknown")
        results["dependencies"][name] = {"available": True, "version": version}
    except Exception as exc:
        results["dependencies"][name] = {"available": False, "error": str(exc)}

for dep, imp in [("easyocr", "easyocr"), ("paddleocr", "paddleocr"), ("paddlepaddle", "paddlepaddle"),
                 ("opencv", "cv2"), ("pyzbar", "pyzbar"), ("zxing", "zxing"),
                 ("pytesseract", "pytesseract"), ("psutil", "psutil"), ("pandas", "pandas"),
                 ("Pillow", "PIL")]:
    check(dep, imp)

# ZBar native library check
zbar_native = False
zbar_error = ""
try:
    from pyzbar import pyzbar as _  # noqa: F401
    zbar_native = True
except Exception as exc:
    zbar_error = str(exc)
results["zbar_native_library"] = {"available": zbar_native, "error": zbar_error}

# OpenCV barcode module
import cv2
results["opencv_barcode_module"] = {
    "available": hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector"),
}

out_dir = APP_DIR / "reports"
out_dir.mkdir(exist_ok=True)
(out_dir / "env_audit.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
print(json.dumps(results, indent=2))