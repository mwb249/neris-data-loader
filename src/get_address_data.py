"""Download Clinton Township address points from the ArcGIS Online FeatureServer.

Saves a WGS 84 GeoJSON FeatureCollection to data/address_points.geojson.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import requests

try:
    from neris_client import DATA_DIR, USER_AGENT
except ImportError:
    from src.neris_client import DATA_DIR, USER_AGENT

LAYER_URL = (
    "https://services6.arcgis.com/LWWSNCucr3D0hVDA/arcgis/rest/services/Parcels/FeatureServer/3"
)
QUERY_URL = f"{LAYER_URL}/query"
OUTPUT_FILE = DATA_DIR / "address_points.geojson"
DEFAULT_BATCH_SIZE = 16000
TIMEOUT_SECONDS = 60


def fetch_json(session: requests.Session, url: str, params: dict) -> dict:
    resp = session.get(url, params=params, timeout=TIMEOUT_SECONDS)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"ArcGIS API error: {data['error']}")
    return data


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download Clinton Township address points to data/address_points.geojson."
    )
    parser.add_argument(
        "--where",
        default="1=1",
        help="SQL WHERE clause for the ArcGIS query (default: '1=1').",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Records per page (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_FILE,
        help=f"Output GeoJSON path (default: {OUTPUT_FILE}).",
    )
    args = parser.parse_args()

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    # 1. Check layer maxRecordCount and total matching record count
    meta = fetch_json(session, LAYER_URL, {"f": "json"})
    oid_field = meta.get("objectIdField", "OBJECTID")
    max_record_count = meta.get("maxRecordCount") or args.batch_size
    batch_size = min(args.batch_size, max_record_count)

    count_resp = fetch_json(
        session,
        QUERY_URL,
        {"where": args.where, "returnCountOnly": "true", "f": "json"},
    )
    total_expected = count_resp.get("count", 0)
    print(
        f"Layer: {meta.get('name', 'Address Points')} | "
        f"Expected features: {total_expected:,} | Batch size: {batch_size:,}"
    )
    if total_expected == 0:
        print("No features matched the query; exiting without writing.", file=sys.stderr)
        sys.exit(1)

    # 2. Paginate deterministically by OBJECTID in WGS 84 (EPSG:4326)
    all_features: list[dict] = []
    seen_oids: set = set()
    offset = 0

    while True:
        params = {
            "where": args.where,
            "outFields": "*",
            "outSR": "4326",
            "orderByFields": f"{oid_field} ASC",
            "resultOffset": offset,
            "resultRecordCount": batch_size,
            "f": "geojson",
        }
        data = fetch_json(session, QUERY_URL, params)
        features = data.get("features", [])
        if not features:
            break

        for feat in features:
            oid = (feat.get("properties") or {}).get(oid_field, feat.get("id"))
            if oid is None or oid not in seen_oids:
                if oid is not None:
                    seen_oids.add(oid)
                all_features.append(feat)

        offset += len(features)
        print(f"  Downloaded {len(all_features):,} / {total_expected:,} features...")

        exceeded = data.get("exceededTransferLimit") or (data.get("properties") or {}).get(
            "exceededTransferLimit"
        )
        if not exceeded and (len(features) < batch_size or offset >= total_expected):
            break

    # 3. Write GeoJSON FeatureCollection to data/
    args.output.parent.mkdir(parents=True, exist_ok=True)
    geojson_output = {
        "type": "FeatureCollection",
        "features": all_features,
    }
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(geojson_output, f)

    size_mb = args.output.stat().st_size / (1024 * 1024)
    print(f"\nSaved {len(all_features):,} features to {args.output} ({size_mb:.1f} MB)")

    if len(all_features) != total_expected:
        print(
            f"WARNING: Expected {total_expected:,} features, got {len(all_features):,}.",
            file=sys.stderr,
        )

    # 4. Print quick data quality summary
    missing_geom = sum(1 for feat in all_features if not feat.get("geometry"))
    valid_counts = Counter((feat.get("properties") or {}).get("VALID") for feat in all_features)
    comm_counts = Counter(
        ((feat.get("properties") or {}).get("COMMUNITY") or "").strip() for feat in all_features
    )
    print(f"  Missing geometry: {missing_geom}")
    print(f"  VALID breakdown:  {dict(valid_counts)}")
    print(f"  Top communities:  {comm_counts.most_common(5)}")


if __name__ == "__main__":
    main()
