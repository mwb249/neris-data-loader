import json
import os
import sys
from pathlib import Path
import requests
from dotenv import load_dotenv

# Repo root (assumes this script is saved at src/verify_first_due.py)
BASE_DIR = Path(__file__).resolve().parent.parent
FIRST_DUE_FILE = BASE_DIR / "data" / "first_due.geojson"

USER_AGENT = "ClintonCRRTest/1.0"


def get_access_token(base_url: str, client_id: str, client_secret: str) -> str:
    """Authenticate via OAuth 2.0 client_credentials using HTTP Basic Auth."""
    token_url = f"{base_url.rstrip('/')}/token"
    response = requests.post(
        token_url,
        auth=(client_id, client_secret),
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={"grant_type": "client_credentials"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def iter_points(coords):
    """Yield [lon, lat] pairs from nested MultiPolygon coordinates."""
    if not coords:
        return
    if isinstance(coords[0], (int, float)):
        yield coords[0], coords[1]
    else:
        for item in coords:
            yield from iter_points(item)


def compute_bbox(geometry: dict) -> tuple[float, float, float, float] | None:
    """Return (min_lon, min_lat, max_lon, max_lat) for a GeoJSON geometry."""
    pts = list(iter_points(geometry.get("coordinates", [])))
    if not pts:
        return None
    lons = [p[0] for p in pts]
    lats = [p[1] for p in pts]
    return (min(lons), min(lats), max(lons), max(lats))


def verify_region_geometry(url: str, headers: dict) -> tuple[bool, str]:
    """Fetch the pygeoapi MultiPolygon item and validate geometry type and WGS 84 bbox."""
    resp = requests.get(url, headers=headers, timeout=30)
    if not resp.ok:
        return False, f"HTTP {resp.status_code}"

    feature = resp.json()
    geom = feature.get("geometry") or {}
    geom_type = geom.get("type")
    props = feature.get("properties") or {}
    bbox = compute_bbox(geom)

    if geom_type != "MultiPolygon" or bbox is None:
        return False, f"Invalid geometry: type={geom_type}, bbox={bbox}"

    min_lon, min_lat, max_lon, max_lat = bbox
    in_wgs84_range = (-180 <= min_lon <= max_lon <= 180) and (-90 <= min_lat <= max_lat <= 90)
    if not in_wgs84_range:
        return False, f"Coordinates outside WGS 84 bounds: {bbox}"

    poly_count = len(geom.get("coordinates", []))
    return (
        True,
        f"type={geom_type}, polygons={poly_count}, crs={props.get('crs')}, "
        f"bbox=({min_lon:.5f}, {min_lat:.5f}, {max_lon:.5f}, {max_lat:.5f})",
    )


def main():
    load_dotenv(dotenv_path=BASE_DIR / ".env")

    client_id = os.getenv("NERIS_CLIENT_ID")
    client_secret = os.getenv("NERIS_CLIENT_SECRET")
    base_url = os.getenv("NERIS_BASE_URL", "https://api-test.neris.fsri.org/v1").rstrip("/")
    entity_id = os.getenv("NERIS_ENTITY_ID")

    if not all([client_id, client_secret, entity_id]):
        print("ERROR: Missing NERIS_CLIENT_ID, NERIS_CLIENT_SECRET, or NERIS_ENTITY_ID in .env")
        sys.exit(1)

    token = get_access_token(base_url, client_id, client_secret)
    headers = {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}

    resp = requests.get(f"{base_url}/entity/{entity_id}", headers=headers, timeout=30)
    resp.raise_for_status()
    entity = resp.json()

    print(f"Department: {entity.get('name')} ({entity.get('neris_id', entity_id)})")
    region_sets = entity.get("region_sets") or []
    print(f"Total region_sets: {len(region_sets)}\n")

    found_types = set()
    first_due_count = 0
    errors = []

    for rs in region_sets:
        rs_type = rs.get("type")
        found_types.add(rs_type)
        regions = rs.get("regions") or []
        print(
            f"[{rs_type}] {rs.get('name')} | "
            f"primary={rs.get('primary')} coverage={rs.get('coverage')} juris={rs.get('juris')} | "
            f"regions={len(regions)}"
        )

        if rs_type == "FIRST_DUE":
            first_due_count += len(regions)

        for reg in regions:
            reg_name = reg.get("name")
            reg_url = reg.get("url")
            ok, detail = verify_region_geometry(reg_url, headers)
            status = "OK" if ok else "FAIL"
            print(f"  - [{status}] {reg_name} (internal_id={reg.get('internal_id')}): {detail}")
            if not ok:
                errors.append(f"{rs_type} / {reg_name}: {detail}")
        print()

    # Check expected region sets
    if "JURISDICTION" not in found_types:
        errors.append("Missing JURISDICTION region_set (was it overwritten?).")
    if "FIRST_DUE" not in found_types or first_due_count == 0:
        errors.append("Missing FIRST_DUE region_set or it contains 0 regions.")

    # Compare count against local data/first_due.geojson if present
    if FIRST_DUE_FILE.exists():
        with open(FIRST_DUE_FILE, "r", encoding="utf-8") as f:
            local_count = len(json.load(f).get("features", []))
        print(f"Local {FIRST_DUE_FILE.name} feature count: {local_count} | NERIS FIRST_DUE count: {first_due_count}")
        if local_count != first_due_count:
            errors.append(f"Count mismatch: local file has {local_count}, NERIS has {first_due_count}.")

    if errors:
        print("\nVERIFICATION FAILED:")
        for err in errors:
            print(f"  - {err}")
        sys.exit(1)

    print("\nSUCCESS: All JURISDICTION and FIRST_DUE region_sets and geometries verified.")


if __name__ == "__main__":
    main()
