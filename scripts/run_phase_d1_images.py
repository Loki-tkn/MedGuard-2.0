import json
import sys
import time
from pathlib import Path
from PIL import Image

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from db.connection import connect
from db.repository import MedicineRepository
from benchmark.ground_truth import load_ground_truth
from recognition.pipeline import recognize_medicine
from recognition.extraction import extract_identity
from benchmark.matching_eval import is_top1_correct, is_candidate_correct

IMAGES_DIR = APP_DIR / "benchmark" / "datasets" / "real_medicines" / "images"
ANNOTATIONS = APP_DIR / "benchmark" / "datasets" / "real_medicines" / "annotations" / "annotations.json"
OUT_JSON = APP_DIR / "reports" / "phase_d1_image_results_raw.json"

gt_list = load_ground_truth(ANNOTATIONS)
gt_map = {g.image: g for g in gt_list}

repo = MedicineRepository(db_path=str(APP_DIR / "medguard.db"))
rows = repo.to_legacy_dataframe().to_dict("records")
repo.close()

images = sorted(p for p in IMAGES_DIR.iterdir() if p.is_file())
results = []
if OUT_JSON.exists():
    try:
        results = json.loads(OUT_JSON.read_text(encoding="utf-8"))
    except Exception:
        results = []
done = {r["image"] for r in results}

for img_path in images:
    name = img_path.name
    if name in done:
        continue
    gt = gt_map.get(name)
    rec = {
        "image": name,
        "expected": gt.to_dict() if gt else {},
        "ocr_text": "",
        "identity": {},
        "local_match_type": None,
        "local_confidence": 0,
        "local_candidates": [],
        "external_status": None,
        "external_query_terms": [],
        "external_cached_count": 0,
        "external_sources": {},
        "external_candidates": [],
        "final_candidate": None,
        "local_correct": False,
        "external_brand_match": False,
        "error": "",
        "elapsed_seconds": 0,
    }
    t0 = time.time()
    conn = None
    try:
        image = Image.open(img_path).convert("RGB")
        conn = connect(str(APP_DIR / "medguard.db"))
        market = gt.market if gt else "international"
        country_code = "VN" if market == "vi" else "US"
        out = recognize_medicine(
            image, rows, ocr_engine="easyocr", external_lookup=True,
            conn=conn, country_code=country_code,
        )
        rec["ocr_text"] = out.get("ocr", {}).get("text", "")
        rec["identity"] = out.get("identity", {}) or {}
        lm = out.get("local_matching", {}) or {}
        rec["local_match_type"] = lm.get("match_type")
        rec["local_confidence"] = lm.get("confidence", 0)
        rec["local_candidates"] = lm.get("candidates", []) or []
        rec["local_correct"] = bool(is_top1_correct(lm, gt)) if gt else False
        ext = out.get("external") or {}
        rec["external_status"] = ext.get("status")
        rec["external_query_terms"] = ext.get("query_terms", []) or []
        rec["external_cached_count"] = ext.get("cached_count", 0)
        rec["external_sources"] = ext.get("sources", {}) or {}
        rec["external_candidates"] = ext.get("candidates", []) or []
        # final candidate: local match if present else first external candidate
        if lm.get("match") is not None:
            rec["final_candidate"] = lm.get("match")
        elif rec["external_candidates"]:
            rec["final_candidate"] = rec["external_candidates"][0]
        # external brand match
        exp_brand = (gt.expected_brand or "").lower() if gt else ""
        for c in rec["external_candidates"]:
            if exp_brand and exp_brand in str(c.get("drug_name", "")).lower():
                rec["external_brand_match"] = True
                break
    except Exception as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        rec["elapsed_seconds"] = round(time.time() - t0, 1)
    results.append(rec)
    OUT_JSON.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"DONE {name} local={rec['local_match_type']} ext={rec['external_status']} cands={len(rec['external_candidates'])} elapsed={rec['elapsed_seconds']}", flush=True)

print("ALL DONE", len(results))
