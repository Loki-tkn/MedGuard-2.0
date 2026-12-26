"""Comparable image preprocessing for OCR benchmarking."""

import cv2
import numpy as np
from PIL import Image


def preprocess_for_ocr(image: Image.Image) -> np.ndarray:
    """Same pipeline used by production scan_ocr_text (copied, not imported)."""
    img_np = np.array(image.convert("RGB"))
    gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    contrasted = clahe.apply(gray)
    denoised = cv2.fastNlMeansDenoising(contrasted, h=10)
    sharpen_kernel = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
    sharpened = cv2.filter2D(denoised, -1, sharpen_kernel)
    return cv2.cvtColor(sharpened, cv2.COLOR_GRAY2RGB)