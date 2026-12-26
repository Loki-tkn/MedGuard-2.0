"""Ground-truth annotation loading for the recognition benchmark."""

import csv
import json
import re
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, Dict, List

from db.normalize import normalize_text


@dataclass
class GroundTruth:
    image: str
    expected_brand: str = ""
    expected_ingredients: List[str] = field(default_factory=list)
    expected_strength: str = ""
    expected_dosage_form: str = ""
    expected_barcode: str = ""
    expected_manufacturer: str = ""
    expected_product: str = ""
    market: str = "unknown"
    quality: str = "unknown"
    expected_no_match: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _split_list(value) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    if not text:
        return []
    return [part.strip() for part in text.replace(",", ";").split(";") if part.strip()]


def load_ground_truth(path) -> List[GroundTruth]:
    """Load annotations from a CSV or JSON file."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Ground-truth file not found: {path}")
    suffix = path.suffix.lower()
    rows: List[GroundTruth] = []
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("annotations", data.get("items", []))
        for item in data:
            rows.append(_from_item(item))
        return rows
    if suffix == ".csv":
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                rows.append(_from_row(row))
        return rows
    raise ValueError(f"Unsupported ground-truth format: {suffix}")


def _from_item(item: Dict[str, Any]) -> GroundTruth:
    return GroundTruth(
        image=str(item.get("image", item.get("filename", ""))),
        expected_brand=str(item.get("expected_brand", item.get("brand", ""))),
        expected_ingredients=_split_list(item.get("expected_ingredients", item.get("ingredients", []))),
        expected_strength=str(item.get("expected_strength", item.get("strength", ""))),
        expected_dosage_form=str(item.get("expected_dosage_form", item.get("dosage_form", ""))),
        expected_barcode=str(item.get("expected_barcode", item.get("barcode", ""))),
        expected_manufacturer=str(item.get("expected_manufacturer", item.get("manufacturer", ""))),
        expected_product=str(item.get("expected_product", item.get("product", ""))),
        market=str(item.get("market", item.get("language", "unknown"))),
        quality=str(item.get("quality", item.get("image_quality", "unknown"))),
        expected_no_match=bool(item.get("expected_no_match", item.get("no_match", False))),
    )


def _from_row(row: Dict[str, Any]) -> GroundTruth:
    return GroundTruth(
        image=str(row.get("image", row.get("filename", ""))).strip(),
        expected_brand=str(row.get("expected_brand", row.get("brand", ""))).strip(),
        expected_ingredients=_split_list(row.get("expected_ingredients", row.get("ingredients", ""))),
        expected_strength=str(row.get("expected_strength", row.get("strength", ""))).strip(),
        expected_dosage_form=str(row.get("expected_dosage_form", row.get("dosage_form", ""))).strip(),
        expected_barcode=str(row.get("expected_barcode", row.get("barcode", ""))).strip(),
        expected_manufacturer=str(row.get("expected_manufacturer", row.get("manufacturer", ""))).strip(),
        expected_product=str(row.get("expected_product", row.get("product", ""))).strip(),
        market=str(row.get("market", row.get("language", "unknown"))).strip(),
        quality=str(row.get("quality", row.get("image_quality", "unknown"))).strip(),
        expected_no_match=str(row.get("expected_no_match", row.get("no_match", ""))).strip().lower() in ("1", "true", "yes"),
    )


def write_template(path, fmt="json"):
    """Write an empty annotation template."""
    path = Path(path)
    sample = [GroundTruth(
        image="example.jpg",
        expected_brand="Example Brand",
        expected_ingredients=["paracetamol"],
        expected_strength="500 mg",
        expected_dosage_form="tablet",
        expected_barcode="",
        expected_manufacturer="",
        expected_product="",
        market="international",
        quality="clear",
        expected_no_match=False,
    )]
    if fmt == "json":
        path.write_text(json.dumps([g.to_dict() for g in sample], indent=2), encoding="utf-8")
    elif fmt == "csv":
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(sample[0].to_dict().keys()))
            writer.writeheader()
            for g in sample:
                row = g.to_dict()
                row["expected_ingredients"] = ";".join(row["expected_ingredients"])
                writer.writerow(row)
    else:
        raise ValueError(f"Unsupported format: {fmt}")


VALID_MARKETS = {"vi", "international", "unknown"}
VALID_QUALITIES = {"clear", "blurry", "rotated", "low_light", "unknown"}


def validate_ground_truth(annotations: List[GroundTruth], image_dir=None, require_images=True) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    seen_images = set()
    image_path = Path(image_dir) if image_dir else None

    for index, gt in enumerate(annotations, start=1):
        label = f"annotation {index} ({gt.image or '<missing image>'})"
        if not gt.image.strip():
            errors.append(f"{label}: image filename is required.")
            continue
        if gt.image in seen_images:
            errors.append(f"{label}: duplicate image filename.")
        seen_images.add(gt.image)

        if gt.market not in VALID_MARKETS:
            errors.append(f"{label}: invalid market '{gt.market}'.")
        if gt.quality not in VALID_QUALITIES:
            errors.append(f"{label}: invalid quality '{gt.quality}'.")
        if gt.expected_barcode and not re.fullmatch(r"\d{8,14}", gt.expected_barcode):
            errors.append(f"{label}: expected_barcode must contain 8 to 14 digits.")

        has_expected = any([
            gt.expected_brand, gt.expected_ingredients, gt.expected_strength,
            gt.expected_dosage_form, gt.expected_barcode, gt.expected_manufacturer,
            gt.expected_product,
        ])
        if not has_expected and not gt.expected_no_match:
            errors.append(f"{label}: at least one expected field is required unless expected_no_match is true.")

        if gt.expected_no_match and has_expected:
            warnings.append(f"{label}: expected_no_match is true, but expected fields are also present.")

        if image_path is not None and require_images:
            candidate = image_path / gt.image
            if not candidate.exists():
                errors.append(f"{label}: image file not found at {candidate}.")
            else:
                try:
                    from PIL import Image
                    with Image.open(candidate) as img:
                        img.verify()
                except Exception as exc:
                    errors.append(f"{label}: image file is not readable ({exc}).")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "annotation_count": len(annotations),
        "summary": {
            "valid": len(errors) == 0,
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
    }