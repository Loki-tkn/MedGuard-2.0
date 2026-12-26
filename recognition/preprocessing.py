"""Image preprocessing variants for OCR and barcode experiments."""

import math
from typing import Dict, List, Tuple

import cv2
import numpy as np
from PIL import Image


def to_rgb_array(image: Image.Image) -> np.ndarray:
    return np.array(image.convert("RGB"))


def grayscale_contrast(image: Image.Image) -> np.ndarray:
    gray = cv2.cvtColor(to_rgb_array(image), cv2.COLOR_RGB2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    return cv2.cvtColor(clahe.apply(gray), cv2.COLOR_GRAY2RGB)


def denoise_sharpen(image: Image.Image) -> np.ndarray:
    gray = cv2.cvtColor(to_rgb_array(image), cv2.COLOR_RGB2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    contrasted = clahe.apply(gray)
    denoised = cv2.fastNlMeansDenoising(contrasted, h=10)
    kernel = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    sharpened = cv2.filter2D(denoised, -1, kernel)
    return cv2.cvtColor(sharpened, cv2.COLOR_GRAY2RGB)


def upscale_small_text(image: Image.Image, min_side: int = 1000) -> np.ndarray:
    arr = to_rgb_array(image)
    h, w = arr.shape[:2]
    scale = 1.0
    if min(h, w) < min_side:
        scale = min_side / max(1, min(h, w))
        scale = min(scale, 3.0)
    if scale <= 1.0:
        return arr
    new_size = (int(w * scale), int(h * scale))
    return cv2.resize(arr, new_size, interpolation=cv2.INTER_CUBIC)


def deskew_angle(gray: np.ndarray) -> float:
    """Estimate skew angle in degrees. Returns 0 when unreliable."""
    try:
        thr = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
        coords = np.column_stack(np.where(thr > 0))
        if coords.shape[0] < 100:
            return 0.0
        angle = cv2.minAreaRect(coords)[-1]
        if angle < -45:
            angle = 90 + angle
        if abs(angle) > 30:
            return 0.0
        return float(angle)
    except Exception:
        return 0.0


def rotation_correction(image: Image.Image) -> np.ndarray:
    arr = to_rgb_array(image)
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    angle = deskew_angle(gray)
    if abs(angle) < 0.5:
        return arr
    h, w = arr.shape[:2]
    center = (w / 2.0, h / 2.0)
    matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
    return cv2.warpAffine(arr, matrix, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def center_crop(image: Image.Image, fraction: float = 0.85) -> np.ndarray:
    arr = to_rgb_array(image)
    h, w = arr.shape[:2]
    ch, cw = int(h * fraction), int(w * fraction)
    y0 = (h - ch) // 2
    x0 = (w - cw) // 2
    return arr[y0:y0 + ch, x0:x0 + cw]


def preprocess_variants(image: Image.Image) -> Dict[str, np.ndarray]:
    """Return named RGB arrays. All variants are optional and may be skipped."""
    variants = {"original": to_rgb_array(image)}
    try:
        variants["grayscale_contrast"] = grayscale_contrast(image)
    except Exception:
        pass
    try:
        variants["denoise_sharpen"] = denoise_sharpen(image)
    except Exception:
        pass
    try:
        variants["upscale"] = upscale_small_text(image)
    except Exception:
        pass
    try:
        variants["rotation_correction"] = rotation_correction(image)
    except Exception:
        pass
    try:
        variants["center_crop"] = center_crop(image)
    except Exception:
        pass
    return variants