# Project Context: NERIS Data Loader

## Goal
Provide a reusable Python toolkit to configure a realistic test fire department in the **NERIS (National Emergency Response Information System) test API** and generate/validate/submit realistic synthetic incident data to support Community Risk Reduction (CRR) application development and analytics testing.

## Environment & Configuration
- **Language/Runtime:** Python 3.11+ virtual environment (`.venv`) in the project root (`pip install -r requirements.txt`).
- **Secrets & Target Entity (`.env`, excluded from Git — template in `.env.example`):**
  - `NERIS_CLIENT_ID`
  - `NERIS_CLIENT_SECRET`
  - `NERIS_BASE_URL=https://api-test.neris.fsri.org/v1`
  - `NERIS_ENTITY_ID=FD00000000`
  - `NERIS_USER_AGENT=NerisTestDataLoader/1.0`
  - `ARCGIS_ADDRESS_URL` *(optional; can also be passed via `--url` or `config/department.json`)*
- **Department Config (`config/department.json`, excluded from Git — template in `config/department.example.json`):**
  - Holds department name, locale (`municipality`, `county`, `state`, `default_postal_code`), time zone, receiving hospitals, dispatch protocol overrides, fire services, stations (`station_id`, `internal_id`, `staffing`), and apparatus units.

## Critical NERIS API Rules
1. **Authentication:** `POST /v1/token` requires `grant_type=client_credentials` in the form body and `client_id`/`client_secret` passed via **HTTP Basic Auth** (`auth=(client_id, client_secret)`).
2. **WAF Requirement:** Every request must include a custom `User-Agent` header (`NERIS_USER_AGENT`) to avoid `403 Forbidden`.
3. **Test-API Safety Guard:** `NerisClient.assert_test_environment()` blocks write/submit operations if `NERIS_BASE_URL` does not target a test or local endpoint (override only with `--allow-non-test`).
4. **Spatial Schemas:**
   - All coordinates must be 2D WGS 84 (`crs: 4326`, `[lon, lat]`).
   - `location` / `point` requires a `GeoPoint` wrapper: `{"crs": 4326, "geometry": {"type": "Point", "coordinates": [lon, lat]}}`.
   - Service area boundaries are updated via `PATCH /entity/{neris_id_entity}` under `region_sets` (`MultiPolygon` geometry). Because `PATCH` replaces `region_sets` as a whole, always send all desired sets together (e.g., both `JURISDICTION` and `FIRST_DUE`).
5. **Unit Validation Rule:** `dedicated_staffing` cannot be `true` when `staffing` is `0`.
6. **Department `PATCH` Note:** On a `CONFIRMED` entity, `PATCH /entity/{id}` returns `200` but leaves the legal `name` unchanged (must be changed in the NERIS UI if needed).
7. **Incident Validation Rules:**
   - All timestamps must be after Jan 1, 2025 EST, prior to request time, and strictly ordered (`call_arrival <= call_answered <= call_create`).
   - `LocationPayload.street_postfix` uses spelled-out `TypeLocSnPrePostValue` enums (`AVENUE`, `DRIVE`, `ROAD`), not USPS abbreviations.
   - `FIRE||STRUCTURE_FIRE` requires `smoke_alarm`, `fire_alarm`, `other_alarm`, and `fire_suppression`; `CONFINED_COOKING_APPLIANCE_FIRE` also requires `cooking_fire_suppression`.
   - `fire_detail`, `medical_details`, and `hazsit_detail` are only allowed when a corresponding `FIRE`, `MEDICAL`, or `HAZSIT` incident type is present.

## Repository Layout (`src/`, `config/`, `data/`)
- **`config/department.example.json`:** Template department, station, unit, and locale configuration (copy to `config/department.json`).
- **`data/*.example`:** Anonymized WGS 84 GeoJSON templates (`department`, `stations`, `jurisdiction`, `first_due`, `address_points`). Local datasets and outputs (`address_points.geojson`, `addresses_joined.json`, `synthetic_incidents.jsonl`, `submitted_incidents.log`) are gitignored via `data/*`.
- **`src/neris_client.py`:** Shared OAuth 2.0 client (`NerisClient`), `.env` & department config loaders, test-environment safety guard, OpenAPI spec fetcher, GeoJSON/ZIP utilities, and incident endpoints (`validate_incident`, `create_incident`).
- **`src/sync_department.py`:** Idempotent config-driven setup script (`--dry-run` supported) reconciling entity metadata, `JURISDICTION` + `FIRST_DUE` `region_sets`, stations, and apparatus units.
- **`src/verify_department.py`:** Read-only health check verifying OAuth auth, department/station/unit configuration, `internal_id` alignment, and all `JURISDICTION` + `FIRST_DUE` pygeoapi MultiPolygon geometries against `data/first_due.geojson`.
- **`src/fetch_addresses.py`:** Downloads WGS 84 address points from any ArcGIS Online FeatureServer (`--url`, `ARCGIS_ADDRESS_URL`, or `config/department.json`) to `data/address_points.geojson`.
- **`src/prepare_addresses.py`:** Spatially joins `data/address_points.geojson` to `data/first_due.geojson` and `data/stations.geojson`, filters unbuilt/out-of-district points, normalizes addresses to NERIS `LocationPayload`, classifies `location_use`, and writes `data/addresses_joined.json`.
- **`src/generate_incidents.py`:** Dynamically discovers live stations, units, dispatch center ID, and time zone from `GET /v1/entity/{NERIS_ENTITY_ID}` and generates realistic synthetic incidents (70% EMS with ProQA determinant codes, 5% Fire, 5% HazSit, 5% NoEmerg/LawEnforce, 5% PubServ, 5% Alarms, 5% Rescue). Runs **validate-only by default** (`POST /incident/{id}/validate`); supports `--validate-all` and resumable `--submit` (`--limit`, `--workers`, checkpointed to `data/submitted_incidents.log`).
- **`src/inspect_schema.py`:** Generalized CLI tool to inspect live NERIS OpenAPI schemas and paths (`--refs`, `--search`, `--paths`).
