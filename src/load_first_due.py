import json
import os
import sys
from pathlib import Path
import requests
from dotenv import load_dotenv

# Repo root (assumes this script is saved at src/load_first_due.py)
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
JURIS_FILE = DATA_DIR / "jurisdiction.geojson"
FIRST_DUE_FILE = DATA_DIR / "first_due.geojson"

USER_AGENT = "ClintonCRRTest/1.0"

# Candidate GeoJSON property keys for naming each First Due polygon (checked in order)
FIRST_DUE_NAME_KEYS = ("name", "Name", "station_name", "station_id", "FIRST_DUE", "FacilityID")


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


def load_geojson(path: Path) -> dict:
    if not path.exists():
        print(f"ERROR: File not found: {path}")
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def strip_to_2d(rings: list) -> list:
    """Recursively truncate [lon, lat, ...] coordinates to 2D [lon, lat] for NERIS."""
    if not rings:
        return rings
    if isinstance(rings[0], (int, float)):
        return [rings[0], rings[1]]
    return [strip_to_2d(item) for item in rings]


def to_2d_multipolygon(geometry: dict) -> dict:
    """Ensure geometry is a 2D GeoJSON MultiPolygon."""
    if not geometry or "type" not in geometry or "coordinates" not in geometry:
        raise ValueError("Feature has missing or invalid geometry.")

    geom_type = geometry["type"]
    coords = geometry["coordinates"]

    if geom_type == "Polygon":
        coords = [coords]
    elif geom_type != "MultiPolygon":
        raise ValueError(f"Expected Polygon or MultiPolygon, got {geom_type}")

    return {
        "type": "MultiPolygon",
        "coordinates": strip_to_2d(coords),
    }


def resolve_feature_name(props: dict, name_keys: tuple[str, ...], fallback: str) -> str:
    for key in name_keys:
        val = props.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return fallback


def build_regions(
    geojson_data: dict,
    name_keys: tuple[str, ...],
    fallback_prefix: str,
) -> list[dict]:
    """Convert GeoJSON features into NERIS RegionPayload dictionaries."""
    features = geojson_data.get("features", [])
    if not features:
        raise ValueError(f"No features found for {fallback_prefix}.")

    regions = []
    for idx, feat in enumerate(features, start=1):
        props = feat.get("properties") or {}
        region = {
            "crs": 4326,
            "geometry": to_2d_multipolygon(feat.get("geometry")),
            "name": resolve_feature_name(props, name_keys, f"{fallback_prefix} {idx}"),
        }
        internal_id = props.get("internal_id")
        if internal_id is not None and str(internal_id).strip():
            region["internal_id"] = str(internal_id).strip()
        regions.append(region)

    return regions


def main():
    load_dotenv(dotenv_path=BASE_DIR / ".env")

    client_id = os.getenv("NERIS_CLIENT_ID")
    client_secret = os.getenv("NERIS_CLIENT_SECRET")
    base_url = os.getenv("NERIS_BASE_URL", "https://api-test.neris.fsri.org/v1").rstrip("/")
    entity_id = os.getenv("NERIS_ENTITY_ID")

    if not all([client_id, client_secret, entity_id]):
        print("ERROR: Missing NERIS_CLIENT_ID, NERIS_CLIENT_SECRET, or NERIS_ENTITY_ID in .env")
        sys.exit(1)

    # 1. Load both Jurisdiction (to preserve it) and First Due GeoJSONs
    juris_data = load_geojson(JURIS_FILE)
    first_due_data = load_geojson(FIRST_DUE_FILE)

    juris_regions = build_regions(
        juris_data,
        name_keys=("name",),
        fallback_prefix="MWB Fire Department",
    )
    first_due_regions = build_regions(
        first_due_data,
        name_keys=FIRST_DUE_NAME_KEYS,
        fallback_prefix="First Due",
    )

    dept_name = juris_regions[0]["name"]

    # 2. Build RegionSetPayload list (include JURISDICTION + FIRST_DUE so neither is overwritten)
    patch_payload = {
        "region_sets": [
            {
                "name": f"{dept_name} Jurisdiction",
                "primary": True,
                "coverage": True,
                "juris": True,
                "type": "JURISDICTION",
                "regions": juris_regions,
            },
            {
                "name": f"{dept_name} First Due",
                "primary": False,
                "coverage": False,
                "juris": False,
                "type": "FIRST_DUE",
                "regions": first_due_regions,
            },
        ]
    }

    print(f"Prepared {len(juris_regions)} JURISDICTION region(s) and {len(first_due_regions)} FIRST_DUE region(s):")
    for r in first_due_regions:
        print(f"  - {r['name']}")

    # 3. Authenticate and PATCH /entity/{entity_id}
    token = get_access_token(base_url, client_id, client_secret)
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }

    print(f"\nPatching region_sets on entity {entity_id}...")
    patch_resp = requests.patch(
        f"{base_url}/entity/{entity_id}",
        headers=headers,
        json=patch_payload,
        timeout=30,
    )
    if not patch_resp.ok:
        print(f"FAILED ({patch_resp.status_code}): {patch_resp.text}")
        sys.exit(1)

    print(f"SUCCESS ({patch_resp.status_code}): region_sets updated.")

    # 4. Verify via GET /entity/{entity_id}
    verify_resp = requests.get(
        f"{base_url}/entity/{entity_id}",
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        timeout=30,
    )
    verify_resp.raise_for_status()
    entity = verify_resp.json()

    print(f"\nVerified region_sets on {entity.get('name')} ({entity_id}):")
    for rs in entity.get("region_sets", []):
        print(f"  - {rs.get('name')} | type={rs.get('type')} | primary={rs.get('primary')} | coverage={rs.get('coverage')} | juris={rs.get('juris')}")
        for reg in rs.get("regions", []):
            print(f"      * {reg.get('name')} -> {reg.get('url')}")


if __name__ == "__main__":
    main()
