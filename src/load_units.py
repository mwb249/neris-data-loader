import os
import sys
import time
from pathlib import Path
import requests
from dotenv import load_dotenv

# Repo root (assumes this script is saved at src/load_units.py)
BASE_DIR = Path(__file__).resolve().parent.parent
USER_AGENT = "ClintonCRRTest/1.0"

# Recommended 14-unit roster keyed by NERIS station_id
UNITS_BY_STATION = {
    "MWB Fire Department Station 1": [
        {
            "cad_designation_1": "E1",
            "cad_designation_2": "Engine 1",
            "type": "ENGINE_STRUCT",
            "staffing": 3,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "R1",
            "cad_designation_2": "Rescue 1",
            "type": "ALS_AMB",
            "staffing": 2,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "E11",
            "cad_designation_2": "Reserve Engine 11",
            "type": "ENGINE_STRUCT",
            "staffing": 0,
            "dedicated_staffing": False,
            "in_service": True,
        },
    ],
    "MWB Fire Department Station 2": [
        {
            "cad_designation_1": "E2",
            "cad_designation_2": "Engine 2",
            "type": "ENGINE_STRUCT",
            "staffing": 3,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "R2",
            "cad_designation_2": "Rescue 2",
            "type": "ALS_AMB",
            "staffing": 2,
            "dedicated_staffing": True,
            "in_service": True,
        },
    ],
    "MWB Fire Department Station 3": [
        {
            "cad_designation_1": "E3",
            "cad_designation_2": "Engine 3",
            "type": "ENGINE_STRUCT",
            "staffing": 3,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "R3",
            "cad_designation_2": "Rescue 3",
            "type": "ALS_AMB",
            "staffing": 2,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "BOAT3",
            "cad_designation_2": "Boat 3",
            "type": "RESCUE_WATER",
            "staffing": 0,
            "dedicated_staffing": False,
            "in_service": True,
        },
    ],
    "MWB Fire Department Station 4": [
        {
            "cad_designation_1": "Q4",
            "cad_designation_2": "Quint 4",
            "type": "LADDER_QUINT",
            "staffing": 3,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "R4",
            "cad_designation_2": "Rescue 4",
            "type": "ALS_AMB",
            "staffing": 2,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "BC1",
            "cad_designation_2": "Battalion 1",
            "type": "CHIEF_STAFF_COMMAND",
            "staffing": 1,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "HM1",
            "cad_designation_2": "HazMat 1",
            "type": "HAZMAT",
            "staffing": 0,
            "dedicated_staffing": False,
            "in_service": True,
        },
    ],
    "MWB Fire Department Station 5": [
        {
            "cad_designation_1": "E5",
            "cad_designation_2": "Engine 5",
            "type": "ENGINE_STRUCT",
            "staffing": 3,
            "dedicated_staffing": True,
            "in_service": True,
        },
        {
            "cad_designation_1": "R5",
            "cad_designation_2": "Rescue 5",
            "type": "ALS_AMB",
            "staffing": 2,
            "dedicated_staffing": True,
            "in_service": True,
        },
    ],
}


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

    # 1. Fetch existing stations and units to resolve station neris_ids and avoid duplicates
    entity_resp = requests.get(f"{base_url}/entity/{entity_id}", headers=headers, timeout=30)
    entity_resp.raise_for_status()
    entity = entity_resp.json()

    stations_by_name = {
        st.get("station_id"): st for st in entity.get("stations", [])
    }

    created_count = 0
    skipped_count = 0
    failed_count = 0

    # 2. Create units per station
    for station_name, unit_list in UNITS_BY_STATION.items():
        station = stations_by_name.get(station_name)
        if not station:
            print(f"ERROR: Station '{station_name}' not found on {entity_id}.")
            failed_count += len(unit_list)
            continue

        station_neris_id = station["neris_id"]
        existing_cads = {
            u.get("cad_designation_1") for u in (station.get("units") or [])
        }

        print(f"\n{station_name} ({station_neris_id}):")
        for unit in unit_list:
            cad_id = unit["cad_designation_1"]
            if cad_id in existing_cads:
                print(f"  [SKIP] {cad_id} already exists on {station_neris_id}")
                skipped_count += 1
                continue

            post_resp = requests.post(
                f"{base_url}/entity/{entity_id}/station/{station_neris_id}/unit",
                headers=headers,
                json=unit,
                timeout=30,
            )
            if post_resp.ok:
                created = post_resp.json()
                print(
                    f"  [CREATED] {cad_id} ({unit['cad_designation_2']}, {unit['type']}, staffing={unit['staffing']}) "
                    f"-> {created.get('neris_id')}"
                )
                created_count += 1
            else:
                print(f"  [FAILED] {cad_id} ({post_resp.status_code}): {post_resp.text}")
                failed_count += 1

    print(f"\nSummary: created={created_count}, skipped={skipped_count}, failed={failed_count}")
    if failed_count:
        sys.exit(1)

    # 3. Pause briefly for backend propagation, then print full station/unit roster
    time.sleep(2)
    verify_resp = requests.get(f"{base_url}/entity/{entity_id}", headers=headers, timeout=30)
    verify_resp.raise_for_status()
    verified_entity = verify_resp.json()

    print(f"\nVerified unit roster on {verified_entity.get('name')} ({entity_id}):")
    total_units = 0
    for st in verified_entity.get("stations", []):
        units = st.get("units") or []
        total_units += len(units)
        print(f"  {st.get('station_id')} ({st.get('neris_id')}) - {len(units)} unit(s):")
        for u in units:
            print(
                f"    * {u.get('cad_designation_1')} ({u.get('cad_designation_2')}) | "
                f"neris_id={u.get('neris_id')} | type={u.get('type')} | "
                f"staffing={u.get('staffing')} | dedicated={u.get('dedicated_staffing')} | "
                f"in_service={u.get('in_service')}"
            )
    print(f"\nTotal units registered in NERIS: {total_units}")


if __name__ == "__main__":
    main()
