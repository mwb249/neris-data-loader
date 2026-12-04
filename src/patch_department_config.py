import json
import os
import sys
import time
from pathlib import Path
import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
JURIS_FILE = DATA_DIR / "jurisdiction.geojson"
FIRST_DUE_FILE = DATA_DIR / "first_due.geojson"

USER_AGENT = "ClintonCRRTest/1.0"
DEPT_NAME = "MWB Fire Department"

STATION_UPDATES = {
    "MWB Fire Department Station 1": {"internal_id": "ST1", "staffing": 5},
    "MWB Fire Department Station 2": {"internal_id": "ST2", "staffing": 5},
    "MWB Fire Department Station 3": {"internal_id": "ST3", "staffing": 5},
    "MWB Fire Department Station 4": {"internal_id": "ST4", "staffing": 6},
    "MWB Fire Department Station 5": {"internal_id": "ST5", "staffing": 5},
}

FIRST_DUE_NAME_KEYS = ("name", "Name", "station_name", "station_id", "FIRST_DUE", "FacilityID")


def get_access_token(base_url: str, client_id: str, client_secret: str) -> str:
    resp = requests.post(
        f"{base_url.rstrip('/')}/token",
        auth=(client_id, client_secret),
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={"grant_type": "client_credentials"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def normalize_zip(zip_val: str | None) -> str | None:
    if not zip_val:
        return None
    return str(zip_val).strip().replace(" ", "-")


def load_geojson(path: Path) -> dict:
    if not path.exists():
        print(f"ERROR: File not found: {path}")
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def strip_to_2d(rings: list) -> list:
    if not rings:
        return rings
    if isinstance(rings[0], (int, float)):
        return [rings[0], rings[1]]
    return [strip_to_2d(item) for item in rings]


def to_2d_multipolygon(geometry: dict) -> dict:
    geom_type = geometry["type"]
    coords = geometry["coordinates"]
    if geom_type == "Polygon":
        coords = [coords]
    elif geom_type != "MultiPolygon":
        raise ValueError(f"Expected Polygon or MultiPolygon, got {geom_type}")
    return {"type": "MultiPolygon", "coordinates": strip_to_2d(coords)}


def resolve_feature_name(props: dict, name_keys: tuple[str, ...], fallback: str) -> str:
    for key in name_keys:
        val = props.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return fallback


def build_region_sets() -> list[dict]:
    juris_data = load_geojson(JURIS_FILE)
    first_due_data = load_geojson(FIRST_DUE_FILE)

    juris_regions = []
    for feat in juris_data.get("features", []):
        juris_regions.append({
            "crs": 4326,
            "geometry": to_2d_multipolygon(feat["geometry"]),
            "name": DEPT_NAME,
        })

    first_due_regions = []
    for idx, feat in enumerate(first_due_data.get("features", []), start=1):
        props = feat.get("properties") or {}
        name = resolve_feature_name(props, FIRST_DUE_NAME_KEYS, f"{DEPT_NAME} Station {idx}")
        region = {
            "crs": 4326,
            "geometry": to_2d_multipolygon(feat["geometry"]),
            "name": name,
        }
        station_cfg = STATION_UPDATES.get(name)
        if station_cfg:
            region["internal_id"] = station_cfg["internal_id"]
        first_due_regions.append(region)

    return [
        {
            "name": f"{DEPT_NAME} Jurisdiction",
            "primary": True,
            "coverage": True,
            "juris": True,
            "type": "JURISDICTION",
            "regions": juris_regions,
        },
        {
            "name": f"{DEPT_NAME} First Due",
            "primary": False,
            "coverage": False,
            "juris": False,
            "type": "FIRST_DUE",
            "regions": first_due_regions,
        },
    ]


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
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }

    # 1. Fetch current entity so we preserve existing dispatch and fire_services values
    entity_resp = requests.get(f"{base_url}/entity/{entity_id}", headers=headers, timeout=30)
    entity_resp.raise_for_status()
    entity = entity_resp.json()

    # Build updated dispatch object
    dispatch = dict(entity.get("dispatch") or {})
    dispatch["protocol_med"] = "PROQA"

    # Add WATERCRAFT_RESCUE to existing fire_services
    fire_services = sorted(set(entity.get("fire_services") or []) | {"WATERCRAFT_RESCUE"})

    # 2. PATCH department metadata + region_sets (preserving JURISDICTION and FIRST_DUE with internal_ids)
    dept_patch = {
        "name": DEPT_NAME,
        "zip_code": normalize_zip(entity.get("zip_code")),
        "mail_zip_code": normalize_zip(entity.get("mail_zip_code")),
        "dispatch": dispatch,
        "fire_services": fire_services,
        "region_sets": build_region_sets(),
    }

    print(f"Patching department {entity_id}...")
    patch_resp = requests.patch(
        f"{base_url}/entity/{entity_id}",
        headers=headers,
        json=dept_patch,
        timeout=30,
    )
    if not patch_resp.ok:
        print(f"FAILED department PATCH ({patch_resp.status_code}): {patch_resp.text}")
        sys.exit(1)
    print(f"SUCCESS ({patch_resp.status_code}): Department metadata & region_sets patched.")

    # 3. PATCH each station (staffing, internal_id, hyphenated zip_code)
    print("\nPatching stations...")
    for st in entity.get("stations", []):
        st_name = st.get("station_id")
        st_neris_id = st.get("neris_id")
        cfg = STATION_UPDATES.get(st_name)
        if not cfg:
            print(f"  [SKIP] No update config for station '{st_name}' ({st_neris_id})")
            continue

        st_patch = {
            "internal_id": cfg["internal_id"],
            "staffing": cfg["staffing"],
            "zip_code": normalize_zip(st.get("zip_code")),
        }
        st_resp = requests.patch(
            f"{base_url}/entity/{entity_id}/station/{st_neris_id}",
            headers=headers,
            json=st_patch,
            timeout=30,
        )
        if st_resp.ok:
            print(
                f"  [OK] {st_name} ({st_neris_id}): "
                f"internal_id={st_patch['internal_id']}, staffing={st_patch['staffing']}, zip={st_patch['zip_code']}"
            )
        else:
            print(f"  [FAILED] {st_name} ({st_neris_id}) ({st_resp.status_code}): {st_resp.text}")
            sys.exit(1)

    # 4. Verify live entity after short delay
    time.sleep(2)
    verify_resp = requests.get(f"{base_url}/entity/{entity_id}", headers=headers, timeout=30)
    verify_resp.raise_for_status()
    updated = verify_resp.json()

    print("\n=== VERIFIED DEPARTMENT STATE ===")
    print(f"Name:          {updated.get('name')}")
    print(f"ZIP / MailZIP: {updated.get('zip_code')} / {updated.get('mail_zip_code')}")
    print(f"Dispatch:      {json.dumps(updated.get('dispatch'))}")
    print(f"Fire Services ({len(updated.get('fire_services', []))}): {updated.get('fire_services')}")
    print(f"Aid Agreements: {updated.get('aid_agreements')}")
    print("\nStations:")
    for st in sorted(updated.get("stations", []), key=lambda s: s.get("internal_id") or s.get("station_id", "")):
        print(
            f"  - {st.get('internal_id')} | {st.get('station_id')} ({st.get('neris_id')}) | "
            f"staffing={st.get('staffing')} | zip={st.get('zip_code')} | units={len(st.get('units') or [])}"
        )
    print("\nRegion Sets:")
    for rs in updated.get("region_sets", []):
        print(f"  - [{rs.get('type')}] {rs.get('name')} ({len(rs.get('regions', []))} regions)")
        for reg in rs.get("regions", []):
            print(f"      * {reg.get('internal_id')} | {reg.get('name')} -> {reg.get('url')}")


if __name__ == "__main__":
    main()
