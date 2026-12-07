# neris-data-loader

A Python toolkit for bootstrapping a realistic fire department in the **NERIS (National Emergency Response Information System) test API** and generating schema-valid synthetic incident datasets for application development, analytics, and Community Risk Reduction (CRR) prototyping.

> **Test Environment Safety:** This repository is designed for the NERIS **test API** (`https://api-test.neris.fsri.org/v1`). Both `sync_department.py` and `generate_incidents.py --submit` include a built-in safety guard that blocks write operations against non-test NERIS endpoints unless `--allow-non-test` is explicitly passed.

---

## Features

- **Idempotent Department Sync (`src/sync_department.py`)** — Configures department metadata, `JURISDICTION` + `FIRST_DUE` MultiPolygon service areas, stations (with `internal_id` and staffing), and apparatus units from a single JSON config + WGS 84 GeoJSON files. Supports `--dry-run`.
- **Health & Geometry Verification (`src/verify_department.py`)** — Verifies OAuth 2.0 auth, station/unit staffing rules, `FIRST_DUE` `internal_id` alignment, and live pygeoapi MultiPolygon bounding boxes.
- **Address Point Ingestion & Spatial Join (`src/fetch_addresses.py`, `src/prepare_addresses.py`)** — Downloads municipal address points from any ArcGIS Online FeatureServer (`--url`) or consumes your own WGS 84 GeoJSON, spatially joins points to first-due districts, normalizes USPS abbreviations to NERIS `TypeLocSnPrePostValue`, and classifies occupancy (`TypeLocationUseValue`).
- **Realistic Synthetic Incident Generator (`src/generate_incidents.py`)** — Dynamically discovers your live stations, units, dispatch center ID, and time zone from NERIS (`GET /v1/entity/{id}`), then generates chronologically realistic incidents with:
  - Variable daily, day-of-week, diurnal, and seasonal call volume
  - Configurable volume and date range (default: 15,000 incidents across a year)
  - 70% EMS (24 subtypes with matching ProQA MPDS determinant codes and hospital transport timestamps), 5% Fire (structure fires with required alarm/sprinkler/cooking suppression modules, plus vehicle & outside fires), 5% HazSit (with chemical/release details), 5% Rescue (MVA extrication, elevator, water rescue), 5% Alarms, 5% Public Service, and 5% Non-Emergency / Law Enforcement
  - Haversine distance-based response times and multi-unit box-alarm dispatches
  - **Validate-only by default** (`POST /v1/incident/{id}/validate`), with a resumable, checkpointed `--submit` flag
- **OpenAPI Schema Inspector (`src/inspect_schema.py`)** — Lightweight CLI for exploring live NERIS OpenAPI schemas and paths.

---

## Prerequisites

1. **Python 3.11+**
2. **NERIS Test Environment Account & OAuth 2.0 Integration:**
   - Create an OAuth 2.0 client integration in the NERIS test portal and enroll it in your test fire department entity (`FDxxxxxxxx`).
   - Note your `client_id`, `client_secret`, and `neris_id` (`FDxxxxxxxx`).
3. **Department GeoJSON Files (WGS 84 / EPSG:4326):**
   - You can export real department/station/jurisdiction geometries from the NERIS Public Fire Departments ArcGIS service (or draw your own in QGIS) using the included templates in `data/*.example`.

---

## Quick Start

### 1. Clone and install dependencies

```bash
git clone <your-repo-url>
cd neris-data-loader
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Configure credentials (`.env`)

```bash
cp .env.example .env
```

Edit `.env` with your NERIS test API credentials:

```env
NERIS_CLIENT_ID=your-client-id
NERIS_CLIENT_SECRET=your-client-secret
NERIS_BASE_URL=https://api-test.neris.fsri.org/v1
NERIS_ENTITY_ID=FD00000000
NERIS_USER_AGENT=MyNerisTestLoader/1.0
```

### 3. Configure your department (`config/department.json`)

```bash
cp config/department.example.json config/department.json
```

Edit `config/department.json` to define your department name, locale (`municipality`, `county`, `state`, `default_postal_code`), receiving hospitals, fire services, dispatch protocol overrides, stations (`station_id`, `internal_id`, `staffing`), and apparatus units.

> Both `.env`, `config/department.json`, and all non-`.example` files in `data/` are excluded by `.gitignore` so your credentials and local datasets stay out of version control.

### 4. Prepare GeoJSON files in `data/`

Create the following WGS 84 GeoJSON files in `data/` following the structure in the `*.example` templates:

| File | Geometry | Purpose |
| :--- | :--- | :--- |
| `data/department.geojson` | `Point` (1 feature) | Department headquarters location & address |
| `data/stations.geojson` | `Point` (N features) | Station locations & addresses (`station_name` matches `config/department.json`) |
| `data/jurisdiction.geojson` | `Polygon` / `MultiPolygon` | Overall department service boundary (`JURISDICTION`) |
| `data/first_due.geojson` | `Polygon` / `MultiPolygon` | First-due response district per station (`FIRST_DUE`, `name` matches `station_id`) |

---

## End-to-End Pipeline

### Step 1: Sync Department, Service Areas, Stations, and Units

Preview changes first with `--dry-run`, then sync:

```bash
python src/sync_department.py --dry-run
python src/sync_department.py
```

Verify the live NERIS configuration and every uploaded MultiPolygon geometry:

```bash
python src/verify_department.py
```

### Step 2: Fetch & Spatially Join Address Points

Download address points from a municipal/county ArcGIS Online FeatureServer (must support `/query` and GeoJSON output):

```bash
python src/fetch_addresses.py --url "https://services.arcgis.com/.../FeatureServer/0"
```

*(Alternatively, set `ARCGIS_ADDRESS_URL` in `.env`, set `arcgis_address_url` in `config/department.json`, or drop any WGS 84 `Point` GeoJSON exported from QGIS / OpenAddresses at `data/address_points.geojson` following `data/address_points.geojson.example`.)*

Spatially join addresses to your `first_due.geojson` districts and precompute station distances:

```bash
python src/prepare_addresses.py
```

This writes `data/addresses_joined.json`.

### Step 3: Generate & Validate Synthetic Incidents (Validate-Only Default)

By default, `generate_incidents.py` generates the dataset locally to `data/synthetic_incidents.jsonl`, runs fast local invariant checks on all records, and validates a stratified sample covering every generated incident subtype against `POST /v1/incident/{id}/validate` — **without submitting anything**:

```bash
# Default: generate 15,000 incidents (2026-01-01 to 2026-12-03) and validate a stratified sample
python src/generate_incidents.py

# Custom count / date range / full live validation
python src/generate_incidents.py --count 1000 --start-date 2026-01-01 --end-date 2026-06-30 --validate-all
```

### Step 4: Smoke-Test & Submit to NERIS Test API

Start with a small smoke test and inspect the results in the NERIS test UI before loading the full dataset:

```bash
# Submit the first 10 incidents from data/synthetic_incidents.jsonl
python src/generate_incidents.py --reuse --submit --limit 10

# Submit the remaining incidents (automatically skips already-submitted IDs via data/submitted_incidents.log)
python src/generate_incidents.py --reuse --submit --workers 6
```

### Bonus: Inspect Live NERIS OpenAPI Schemas

```bash
python src/inspect_schema.py --paths incident
python src/inspect_schema.py --search Fire
python src/inspect_schema.py IncidentPayload --refs
```

---

## Key NERIS API Notes & Gotchas

These API behaviors were discovered while building and validating this loader against `api-test.neris.fsri.org`:

1. **OAuth 2.0 Token Endpoint:** `POST /v1/token` expects `grant_type=client_credentials` in the form body with `client_id` and `client_secret` passed via **HTTP Basic Auth**.
2. **WAF `User-Agent` Requirement:** Always send a custom `User-Agent` header (`NERIS_USER_AGENT` in `.env`) to avoid `403 Forbidden` responses from the API gateway.
3. **2D WGS 84 Spatial Payloads:**
   - Points use a `GeoPoint` wrapper: `{"crs": 4326, "geometry": {"type": "Point", "coordinates": [lon, lat]}}`.
   - Service areas require 2D `MultiPolygon` coordinates (strip Z/M values if exported from 3D GIS layers).
4. **`PATCH /entity/{id}` Replaces `region_sets`:** Always send all desired `region_sets` together (e.g., both `JURISDICTION` and `FIRST_DUE`) so existing sets are not overwritten.
5. **Unit Staffing Validation:** `dedicated_staffing` cannot be `true` when `staffing` is `0` (use `dedicated_staffing: false` for reserve or cross-staffed specialty units).
6. **Confirmed Department Legal Name:** On a `CONFIRMED` entity, `PATCH /entity/{id}` returns `200` but leaves the legal department `name` unchanged (must be edited in the NERIS UI if needed).
7. **Incident Validation Rules:**
   - All timestamps must be **after Jan 1, 2025 EST**, **prior to request time**, and strictly ordered (`call_arrival <= call_answered <= call_create`).
   - `LocationPayload.street_postfix` requires spelled-out street types (`AVENUE`, `DRIVE`, `ROAD`), not USPS abbreviations (`AVE`, `DR`, `RD`).
   - `FIRE||STRUCTURE_FIRE` incidents require `smoke_alarm`, `fire_alarm`, `other_alarm`, and `fire_suppression`; `CONFINED_COOKING_APPLIANCE_FIRE` also requires `cooking_fire_suppression`.
   - `fire_detail`, `medical_details`, and `hazsit_detail` are only permitted when a matching `FIRE`, `MEDICAL`, or `HAZSIT` incident type is present.

---

## Repository Structure

```text
neris-data-loader/
├── config/
│   └── department.example.json       # Template for department, station, unit & locale config
├── data/
│   ├── address_points.geojson.example
│   ├── department.geojson.example
│   ├── first_due.geojson.example
│   ├── jurisdiction.geojson.example
│   └── stations.geojson.example
├── src/
│   ├── neris_client.py               # Shared OAuth 2.0 client, safety guard, config & GeoJSON helpers
│   ├── sync_department.py            # Idempotent department, region_sets, station & unit sync
│   ├── verify_department.py          # Read-only entity, unit & pygeoapi geometry verification
│   ├── fetch_addresses.py            # ArcGIS FeatureServer address point downloader (--url)
│   ├── prepare_addresses.py          # Spatial join to FIRST_DUE districts & NERIS address normalizer
│   ├── generate_incidents.py         # Dynamic synthetic incident generator, validator & submitter
│   └── inspect_schema.py             # CLI NERIS OpenAPI schema & endpoint inspector
├── .env.example
├── .gitignore
├── GEMINI.md
├── LICENSE
├── README.md
└── requirements.txt
```

---

## License

See [LICENSE](LICENSE).
