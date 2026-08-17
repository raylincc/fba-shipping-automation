"""FBA Box Label PDF Parser (production-ready).

Extracts structured fields from Amazon FBA Box Labels PDF.
Handles both Single SKU and Mixed SKU box types.

Usage:
    from box_label_parser import parse_box_label_pdf
    result = parse_box_label_pdf("/path/to/FBA..._BoxLabels.pdf")
    # result["summary"]  -> aggregated shipment info
    # result["boxes"]    -> per-box details
"""
from __future__ import annotations

import re
import json
from pathlib import Path
from collections import defaultdict
from typing import Any

import pdfplumber


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _split_columns(page, mid_x_ratio: float = 0.50) -> tuple[list[str], list[str]]:
    """Split page into left (SHIP FROM) and right (SHIP TO) columns
    using word x-coordinates. The label layout is two-column."""
    page_width = page.width
    mid_x = page_width * mid_x_ratio

    left_words, right_words = [], []
    for word in page.extract_words():
        x_center = (word["x0"] + word["x1"]) / 2
        (left_words if x_center < mid_x else right_words).append(word)

    def to_lines(words):
        if not words:
            return []
        words = sorted(words, key=lambda w: (round(w["top"]), w["x0"]))
        lines, cur = [], [words[0]]
        for w in words[1:]:
            if abs(w["top"] - cur[-1]["top"]) < 4:
                cur.append(w)
            else:
                lines.append(cur)
                cur = [w]
        lines.append(cur)
        return [" ".join(w["text"] for w in sorted(line, key=lambda w: w["x0"]))
                for line in lines]

    return to_lines(left_words), to_lines(right_words)


# Regex patterns (compiled once)
RE_BOX_NO = re.compile(r"FBA Box (\d+) of (\d+)\s*-\s*(\d+)\s*lb", re.IGNORECASE)
RE_BOX_UID = re.compile(r"\b(FBA[A-Z0-9]+U\d{6})\b")
RE_QTY = re.compile(r"Qty\s+(\d+)", re.IGNORECASE)
RE_ORIGIN = re.compile(r"([A-Za-z]+)\s*-\s*([\u4e00-\u9fff]+)\s*-\s*(\d{6})")
RE_WAREHOUSE = re.compile(r"\b([A-Z]{2,}-[A-Z]{2,})\b")
RE_AMAZON_CO = re.compile(r"(Amazon\.com\s+Services,?\s*Inc\.)", re.IGNORECASE)
RE_CREATED = re.compile(r"Created:\s*([\d/]+\s+[\d:]+\s+[A-Z]+(?:\s*\([^\)]+\))?)")
RE_CSZ = re.compile(
    r"(?:^|\n)\s*(?:(\d+)\s+)?([A-Z][A-Za-z][^\n]*?(?:Township|City|County| Heights| Village| Spring| Falls| Lake| Hill| Park|burg|ville|town|field|wood|land|side|port|mouth|ford|chester|ham|bury|stead|worth))[,\s]+([A-Z]{2})\s*(\d{5}(?:-\d{4})?)"
)
RE_STREET = re.compile(
    r"(\d+\s+[A-Z][A-Za-z\s]+(?:Road|Street|St|Avenue|Ave|Drive|Dr|Lane|Ln|Blvd|Boulevard|Way|Court|Ct|Parkway|Pkwy))",
    re.IGNORECASE,
)
RE_PALLET_BOX = re.compile(r"P(\d+)\s*-\s*B(\d+)")


# ---------------------------------------------------------------------------
# Per-page parser
# ---------------------------------------------------------------------------

def parse_box_page(page) -> dict[str, Any]:
    """Parse one box label page → structured fields."""
    left_lines, right_lines = _split_columns(page)
    full_text = page.extract_text() or ""
    lines = [ln.strip() for ln in full_text.splitlines() if ln.strip()]

    f: dict[str, Any] = {}

    # Box number / total / weight
    if m := RE_BOX_NO.search(full_text):
        f["box_no"] = int(m.group(1))
        f["total_boxes"] = int(m.group(2))
        f["weight_lb"] = int(m.group(3))

    # Box UID + shipment ID
    if m := RE_BOX_UID.search(full_text):
        f["box_uid"] = m.group(1)
        f["shipment_id"] = re.sub(r"U\d{6}$", "", m.group(1))

    # Box type
    if "Single SKU" in full_text or "Single SKUs" in full_text:
        f["box_type"] = "single"
    elif "Mixed SKU" in full_text or "Mixed SKUs" in full_text:
        f["box_type"] = "mixed"
    else:
        f["box_type"] = "unknown"

    # SKU extraction
    if f["box_type"] == "single":
        # SKU is the line right after "Single SKU"
        for i, ln in enumerate(lines):
            if "Single SKU" in ln:
                for j in range(i + 1, min(i + 5, len(lines))):
                    cand = lines[j].strip()
                    if re.match(r"^[A-Z0-9][A-Z0-9\-]*$", cand) and not cand.startswith("Qty"):
                        f["sku"] = cand
                        break
                break
        if qm := RE_QTY.search(full_text):
            f["qty_per_box"] = int(qm.group(1))

    elif f["box_type"] == "mixed":
        # Mixed boxes: label doesn't list per-SKU qty, only pallet/box id
        # Cross-reference with ERP shipment plan is required for full breakdown
        if m := RE_PALLET_BOX.search(full_text):
            f["pallet_no"] = int(m.group(1))
            f["box_in_pallet"] = int(m.group(2))
        f["sku_breakdown_source"] = "erp_required"  # need to cross-ref LingXing ERP
        # Still try to grab total qty if present
        if qm := RE_QTY.search(full_text):
            f["qty_per_box"] = int(qm.group(1))

    # SHIP FROM (left column)
    ship_from = "\n".join(left_lines)
    if m := RE_WAREHOUSE.search(ship_from):
        f["ship_from_warehouse"] = m.group(1)
    if m := RE_ORIGIN.search(ship_from):
        f["origin_province"] = m.group(1)
        f["origin_city_cn"] = m.group(2)
        f["origin_zip"] = m.group(3)

    # SHIP TO (right column)
    ship_to = "\n".join(right_lines)
    if m := RE_AMAZON_CO.search(ship_to):
        f["ship_to_company"] = m.group(1).strip()
    if m := RE_STREET.search(ship_to):
        f["ship_to_street"] = m.group(1).strip()
    if m := RE_CSZ.search(ship_to):
        f["ship_to_fc_code"] = m.group(1)  # e.g. "1123"
        f["ship_to_city"] = m.group(2).strip()
        f["ship_to_state"] = m.group(3)
        f["ship_to_zip"] = m.group(4)
    if "United States" in ship_to:
        f["ship_to_country"] = "United States"

    # Reference codes + created date
    ref_match = re.search(r"^([A-Z0-9\- ]+?)\s+Created:", full_text, re.MULTILINE)
    if ref_match:
        f["reference_codes"] = ref_match.group(1).strip()
    if m := RE_CREATED.search(full_text):
        f["created_at"] = m.group(1).strip()

    return f


# ---------------------------------------------------------------------------
# Full PDF parser + aggregation
# ---------------------------------------------------------------------------

# City normalization map (user's consolidation cities)
CITY_NORMALIZATION = {
    "青岛": "青岛",
    "天津": "天津",
    "义乌": "义乌",
    "广州": "广州",
    "东莞": "东莞深圳",
    "深圳": "东莞深圳",
    "汕头": "汕头",
}


def normalize_city(city_cn: str | None) -> str | None:
    if not city_cn:
        return None
    return CITY_NORMALIZATION.get(city_cn, city_cn)


def parse_box_label_pdf(pdf_path: str) -> dict[str, Any]:
    """Parse FBA box labels PDF → structured shipment + per-box data."""
    pdf_path = Path(pdf_path)
    result: dict[str, Any] = {
        "file_name": pdf_path.name,
        "file_size_bytes": pdf_path.stat().st_size,
        "shipment_id": None,
        "boxes": [],
        "summary": {},
    }

    with pdfplumber.open(pdf_path) as pdf:
        for i, page in enumerate(pdf.pages):
            box = parse_box_page(page)
            box["page"] = i + 1
            result["boxes"].append(box)
            if not result["shipment_id"] and "shipment_id" in box:
                result["shipment_id"] = box["shipment_id"]

    boxes = result["boxes"]
    if not boxes:
        return result

    b0 = boxes[0]

    # SKU aggregation
    sku_aggr: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"box_count": 0, "qty_per_box": None, "total_qty": 0, "needs_erp_cross_ref": False}
    )
    for b in boxes:
        if b.get("box_type") == "single" and "sku" in b:
            s = b["sku"]
            sku_aggr[s]["box_count"] += 1
            sku_aggr[s]["qty_per_box"] = b.get("qty_per_box")
            sku_aggr[s]["total_qty"] += b.get("qty_per_box", 0)
        elif b.get("box_type") == "mixed":
            # Mark that this shipment needs ERP cross-reference for full breakdown
            for s in sku_aggr:
                sku_aggr[s]["needs_erp_cross_ref"] = True

    result["summary"] = {
        "shipment_id": result["shipment_id"],
        "total_boxes_expected": b0.get("total_boxes"),
        "total_boxes_actual": len(boxes),
        "boxes_match": b0.get("total_boxes") == len(boxes),
        "box_type": b0.get("box_type"),
        "ship_from_warehouse": b0.get("ship_from_warehouse"),
        "origin": {
            "province": b0.get("origin_province"),
            "city_cn": b0.get("origin_city_cn"),
            "city_normalized": normalize_city(b0.get("origin_city_cn")),
            "zip": b0.get("origin_zip"),
        },
        "ship_to": {
            "company": b0.get("ship_to_company"),
            "street": b0.get("ship_to_street"),
            "fc_code": b0.get("ship_to_fc_code"),
            "city": b0.get("ship_to_city"),
            "state": b0.get("ship_to_state"),
            "zip": b0.get("ship_to_zip"),
            "country": b0.get("ship_to_country"),
        },
        "created_at": b0.get("created_at"),
        "sku_breakdown": {k: dict(v) for k, v in sku_aggr.items()},
        "sku_count": len(sku_aggr),
        "total_units_confirmed": sum(v["total_qty"] for v in sku_aggr.values()),
        "has_mixed_boxes": any(b.get("box_type") == "mixed" for b in boxes),
        "needs_erp_cross_ref": any(b.get("box_type") == "mixed" for b in boxes),
    }

    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    pdf_path = sys.argv[1] if len(sys.argv) > 1 else "/Users/weihaolin/Downloads/FBA19LR6MVS5_BoxLabels.pdf"
    result = parse_box_label_pdf(pdf_path)

    s = result["summary"]
    print("=" * 72)
    print(f"  Shipment : {s['shipment_id']}")
    print(f"  File     : {result['file_name']} ({result['file_size_bytes']:,} bytes)")
    print("=" * 72)

    print(f"\n📦 Boxes   : {s['total_boxes_actual']} / {s['total_boxes_expected']} expected  {'✅' if s['boxes_match'] else '❌'}")
    print(f"📦 Mixed   : {'YES (needs ERP cross-ref)' if s['has_mixed_boxes'] else 'no'}")

    o = s["origin"]
    print(f"\n📍 Origin  : {o['province']} - {o['city_cn']} ({o['zip']})  → 集货城市: {o['city_normalized']}")

    d = s["ship_to"]
    print(f"\n🎯 Dest    : {d['company']}")
    print(f"            {d['street']}")
    print(f"            FC#{d['fc_code']} {d['city']}, {d['state']} {d['zip']}")

    print(f"\n📊 SKU Breakdown")
    print(f"   {'SKU':<15} {'Boxes':<7} {'Qty/Box':<10} {'Total':<7} {'Note'}")
    print(f"   {'-'*15} {'-'*7} {'-'*10} {'-'*7} {'-'*20}")
    for sku, info in s["sku_breakdown"].items():
        note = "⚠️ needs ERP" if info.get("needs_erp_cross_ref") else ""
        print(f"   {sku:<15} {info['box_count']:<7} {str(info['qty_per_box']):<10} {info['total_qty']:<7} {note}")
    print(f"   {'-'*15} {'-'*7} {'-'*10} {'-'*7}")
    print(f"   {'TOTAL':<15} {sum(v['box_count'] for v in s['sku_breakdown'].values()):<7} {'':10} {s['total_units_confirmed']:<7}")

    print(f"\n📦 Per-Box")
    for b in result["boxes"]:
        if b.get("box_type") == "single":
            sku_str = b.get("sku", "?")
            qty_str = str(b.get("qty_per_box", "?"))
        else:
            sku_str = f"MIXED (P{b.get('pallet_no', '?')}-B{b.get('box_in_pallet', '?')})"
            qty_str = "see ERP"
        print(f"   Box {b.get('box_no', '?'):>2}/{b.get('total_boxes', '?')}: {b.get('box_uid', '?')}  {sku_str:<25}  Qty={qty_str:<6}  Wt={b.get('weight_lb', '?')}lb")

    out = "/tmp/box_label_parsed.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n💾 JSON: {out}")
