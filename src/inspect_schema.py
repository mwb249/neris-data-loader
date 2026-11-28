import json
import os
from pathlib import Path
import requests
from dotenv import load_dotenv

USER_AGENT = "ClintonCRRTest/1.0"
OPENAPI_URL = "https://api-test.neris.fsri.org/openapi.json"


def get_access_token(base_url: str, client_id: str, client_secret: str) -> str:
    token_url = f"{base_url.rstrip('/')}/token"
    resp = requests.post(
        token_url,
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


def find_refs(obj, found=None):
    if found is None:
        found = set()
    if isinstance(obj, dict):
        if "$ref" in obj:
            found.add(obj["$ref"].split("/")[-1])
        for v in obj.values():
            find_refs(v, found)
    elif isinstance(obj, list):
        for item in obj:
            find_refs(item, found)
    return found


def main():
    # 1. Fetch CreateUnitPayload and any referenced schemas
    spec_resp = requests.get(OPENAPI_URL, headers={"User-Agent": USER_AGENT}, timeout=30)
    spec_resp.raise_for_status()
    schemas = spec_resp.json().get("components", {}).get("schemas", {})

    unit_schema = schemas.get("CreateUnitPayload", {})
    print("=== CreateUnitPayload ===")
    print(json.dumps(unit_schema, indent=2))

    for ref_name in sorted(find_refs(unit_schema)):
        print(f"\n=== Referenced Schema: {ref_name} ===")
        print(json.dumps(schemas.get(ref_name, {}), indent=2))

    # 2. Fetch your test department's stations to get their assigned NERIS IDs
    load_dotenv(dotenv_path=Path(__file__).parent / ".env")
    client_id = os.getenv("NERIS_CLIENT_ID")
    client_secret = os.getenv("NERIS_CLIENT_SECRET")
    base_url = os.getenv("NERIS_BASE_URL", "https://api-test.neris.fsri.org/v1").rstrip("/")
    entity_id = os.getenv("NERIS_ENTITY_ID")

    token = get_access_token(base_url, client_id, client_secret)
    entity_resp = requests.get(
        f"{base_url}/entity/{entity_id}",
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        timeout=30,
    )
    entity_resp.raise_for_status()
    entity_data = entity_resp.json()

    print("\n=== EXISTING STATIONS IN TEST DEPARTMENT ===")
    for st in entity_data.get("stations", []):
        print(f"  - station_id: {st.get('station_id')} | neris_id: {st.get('neris_id')}")


if __name__ == "__main__":
    main()
