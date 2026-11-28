import json
import os
import sys
from pathlib import Path
import requests
from dotenv import load_dotenv

# Paths to your exported QGIS GeoJSON files
DATA_DIR = Path(__file__).parent / "data"
DEPT_FILE = DATA_DIR / "department.geojson"
JURIS_FILE = DATA_DIR / "jurisdiction.geojson"
STATIONS_FILE = DATA_DIR / "stations.geojson"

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


def load_geojson(path: Path) -> dict:
    if not path.exists():
        print(f"ERROR: File not found: {path}")
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def ensure_multipolygon(geometry: dict) -> dict:
    """Wrap a Polygon as a MultiPolygon if QGIS did not force multi-type."""
    if geometry["type"] == "Polygon":
        return {
            "type": "MultiPolygon",
            "coordinates": [geometry["coordinates"]],
        }
    return geometry


def normalize_zip(zip_val: str | None) -> str | None:
    """Convert space-separated ZIP+4 (e.g. '48038 1789') to hyphenated ('48038-1789')."""
    if not zip_val:
        return None
    return str(zip_val).strip().replace(" ", "-")


def main():
    load_dotenv(dotenv_path=Path(__file__).parent / ".env")

    client_id = os.getenv("NERIS_CLIENT_ID")
    client_secret = os.getenv("NERIS_CLIENT_SECRET")
    base_url = os.getenv("NERIS_BASE_URL", "https://api-test.neris.fsri.org/v1").rstrip("/")
    entity_id = os.getenv("NERIS_ENTITY_ID")

    if not all([client_id, client_secret, entity_id]):
        print("ERROR: Missing NERIS_CLIENT_ID, NERIS_CLIENT_SECRET, or NERIS_ENTITY_ID in .env")
        sys.exit(1)

    # 1. Load the three GeoJSON files
    dept_data = load_geojson(DEPT_FILE)
    juris_data = load_geojson(JURIS_FILE)
    stations_data = load_geojson(STATIONS_FILE)

    dept_feature = dept_data["features"][0]
    dept_props = dept_feature.get("properties", {})
    dept_geom = dept_feature.get("geometry")

    # Collect all jurisdiction polygons from jurisdiction.geojson
    region_entries = []
    for feat in juris_data.get("features", []):
        props = feat.get("properties", {})
        region_entries.append({
            "crs": 4326,
            "geometry": ensure_multipolygon(feat["geometry"]),
            "name": props.get("name") or dept_props.get("name"),
        })

    # 2. Build PatchDepartmentPayload
    entity_patch_payload = {
        "name": dept_props.get("name"),
        "address_line_1": dept_props.get("address_line_1"),
        "address_line_2": dept_props.get("address_line_2"),
        "city": dept_props.get("city"),
        "state": dept_props.get("state"),
        "zip_code": normalize_zip(dept_props.get("zip_code")),
        "mail_address_line_1": dept_props.get("mail_address_line_1"),
        "mail_address_line_2": dept_props.get("mail_address_line_2"),
        "mail_city": dept_props.get("mail_city"),
        "mail_state": dept_props.get("mail_state"),
        "mail_zip_code": normalize_zip(dept_props.get("mail_zip_code")),
        "entity_type": dept_props.get("entity_type"),
        "department_type": dept_props.get("department_type"),
        "location": {
            "crs": 4326,
            "geometry": dept_geom,
        },
        "region_sets": [
            {
                "name": f"{dept_props.get('name', 'Department')} Jurisdiction",
                "primary": True,
                "coverage": True,
                "juris": True,
                "type": "JURISDICTION",
                "regions": region_entries,
            }
        ],
    }
    # Remove keys with None values so we don't overwrite fields unnecessarily
    entity_patch_payload = {k: v for k, v in entity_patch_payload.items() if v is not None}

    # 3. Build CreateStationPayload list
    station_payloads = []
    for idx, feat in enumerate(stations_data.get("features", []), start=1):
        props = feat.get("properties", {})
        geom = feat.get("geometry")
        station_payload = {
            "station_id": props.get("station_name") or f"Station {idx}",
            "address_line_1": props.get("address_line_1"),
            "address_line_2": props.get("address_line_2"),
            "city": props.get("city"),
            "state": props.get("state"),
            "zip_code": normalize_zip(props.get("zip_code")),
            "in_service": True,
            "location": {
                "crs": 4326,
                "geometry": geom,
            },
        }
        station_payload = {k: v for k, v in station_payload.items() if v is not None}
        station_payloads.append(station_payload)

    # 4. Authenticate and send requests
    token = get_access_token(base_url, client_id, client_secret)
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }

    # Update Department & Service Area
    print(f"Updating entity {entity_id} (Department + Jurisdiction)...")
    patch_resp = requests.patch(
        f"{base_url}/entity/{entity_id}",
        headers=headers,
        json=entity_patch_payload,
        timeout=30,
    )
    if patch_resp.ok:
        print(f"SUCCESS ({patch_resp.status_code}): Department and jurisdiction updated.")
    else:
        print(f"FAILED ({patch_resp.status_code}): {patch_resp.text}")
        sys.exit(1)

    # Create Stations
    print(f"\nCreating {len(station_payloads)} station(s)...")
    for st in station_payloads:
        post_resp = requests.post(
            f"{base_url}/entity/{entity_id}/station",
            headers=headers,
            json=st,
            timeout=30,
        )
        if post_resp.ok:
            print(f"  SUCCESS ({post_resp.status_code}): Created {st['station_id']}")
        else:
            print(f"  FAILED ({post_resp.status_code}) for {st['station_id']}: {post_resp.text}")


if __name__ == "__main__":
    main()
