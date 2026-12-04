"""Idempotent full sync for the Clinton Township / MWB Fire Department test entity.

Reconciles department metadata, JURISDICTION + FIRST_DUE region_sets, all 5 stations,
and all 14 apparatus units against the NERIS test API.
"""

from __future__ import annotations

import argparse
import sys
import time

try:
    from neris_client import (
        DATA_DIR,
        NerisClient,
        load_geojson,
        normalize_zip,
        to_2d_multipolygon,
        to_2d_point,
    )
except ImportError:
    from src.neris_client import (
        DATA_DIR,
        NerisClient,
        load_geojson,
        normalize_zip,
        to_2d_multipolygon,
        to_2d_point,
    )

DEPT_FILE = DATA_DIR / "department.geojson"
JURIS_FILE = DATA_DIR / "jurisdiction.geojson"
STATIONS_FILE = DATA_DIR / "stations.geojson"
FIRST_DUE_FILE = DATA_DIR / "first_due.geojson"

DEPT_NAME = "MWB Fire Department"
FIRST_DUE_NAME_KEYS = ("name", "Name", "station_name", "station_id", "FIRST_DUE", "FacilityID")

TARGET_DISPATCH_OVERRIDES = {
    "protocol_fire": "APCO",
    "protocol_med": "PROQA",
}

REQUIRED_FIRE_SERVICES = {
    "ANIMAL_TECHRESCUE",
    "CAUSE_ORIGIN",
    "COLLAPSE_RESCUE",
    "CONFINED_SPACE",
    "HAZMAT_OPS",
    "HIGHRISE_FIREFIGHTING",
    "MACHINERY_RESCUE",
    "ROPE_RESCUE",
    "STRUCTURAL_FIREFIGHTING",
    "TRENCH_RESCUE",
    "VEHICLE_RESCUE",
    "WATERCRAFT_RESCUE",
    "WILDERNESS_SAR",
    "WILDLAND_FIREFIGHTING",
}

STATION_CONFIG = {
    "MWB Fire Department Station 1": {"internal_id": "ST1", "staffing": 5},
    "MWB Fire Department Station 2": {"internal_id": "ST2", "staffing": 5},
    "MWB Fire Department Station 3": {"internal_id": "ST3", "staffing": 5},
    "MWB Fire Department Station 4": {"internal_id": "ST4", "staffing": 6},
    "MWB Fire Department Station 5": {"internal_id": "ST5", "staffing": 5},
}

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


def resolve_feature_name(props: dict, name_keys: tuple[str, ...], fallback: str) -> str:
    for key in name_keys:
        val = props.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return fallback


def build_region_sets() -> list[dict]:
    juris_data = load_geojson(JURIS_FILE)
    first_due_data = load_geojson(FIRST_DUE_FILE)

    juris_regions = [
        {
            "crs": 4326,
            "geometry": to_2d_multipolygon(feat["geometry"]),
            "name": DEPT_NAME,
        }
        for feat in juris_data.get("features", [])
    ]

    first_due_regions = []
    for idx, feat in enumerate(first_due_data.get("features", []), start=1):
        props = feat.get("properties") or {}
        name = resolve_feature_name(props, FIRST_DUE_NAME_KEYS, f"{DEPT_NAME} Station {idx}")
        region = {
            "crs": 4326,
            "geometry": to_2d_multipolygon(feat["geometry"]),
            "name": name,
        }
        cfg = STATION_CONFIG.get(name)
        if cfg:
            region["internal_id"] = cfg["internal_id"]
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


def build_department_patch(live_entity: dict) -> dict:
    dept_feat = load_geojson(DEPT_FILE)["features"][0]
    dept_props = dept_feat.get("properties") or {}

    dispatch = dict(live_entity.get("dispatch") or {})
    dispatch.update(TARGET_DISPATCH_OVERRIDES)

    fire_services = sorted(set(live_entity.get("fire_services") or []) | REQUIRED_FIRE_SERVICES)

    patch = {
        "name": DEPT_NAME,
        "address_line_1": live_entity.get("address_line_1") or dept_props.get("address_line_1"),
        "city": live_entity.get("city") or dept_props.get("city"),
        "state": live_entity.get("state") or dept_props.get("state"),
        "zip_code": normalize_zip(live_entity.get("zip_code") or dept_props.get("zip_code")),
        "mail_zip_code": normalize_zip(
            live_entity.get("mail_zip_code") or dept_props.get("mail_zip_code")
        ),
        "entity_type": live_entity.get("entity_type") or dept_props.get("entity_type"),
        "department_type": live_entity.get("department_type") or dept_props.get("department_type"),
        "location": {
            "crs": 4326,
            "geometry": to_2d_point(dept_feat["geometry"]),
        },
        "dispatch": dispatch,
        "fire_services": fire_services,
        "region_sets": build_region_sets(),
    }
    return {k: v for k, v in patch.items() if v is not None}


def build_station_specs() -> list[dict]:
    stations_data = load_geojson(STATIONS_FILE)
    specs = []
    for idx, feat in enumerate(stations_data.get("features", []), start=1):
        props = feat.get("properties") or {}
        station_id = props.get("station_name") or f"{DEPT_NAME} Station {idx}"
        cfg = STATION_CONFIG.get(station_id, {})
        payload = {
            "station_id": station_id,
            "internal_id": cfg.get("internal_id"),
            "staffing": cfg.get("staffing"),
            "address_line_1": props.get("address_line_1"),
            "address_line_2": props.get("address_line_2"),
            "city": props.get("city"),
            "state": props.get("state"),
            "zip_code": normalize_zip(props.get("zip_code")),
            "in_service": True,
            "location": {
                "crs": 4326,
                "geometry": to_2d_point(feat["geometry"]),
            },
        }
        specs.append({k: v for k, v in payload.items() if v is not None})
    return specs


def main() -> None:
    parser = argparse.ArgumentParser(description="Idempotently sync NERIS test department setup.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created/patched without sending write requests.",
    )
    args = parser.parse_args()

    client = NerisClient.from_env()
    live_entity = client.get_entity()

    # 1. Department + region_sets
    dept_patch = build_department_patch(live_entity)
    region_summary = ", ".join(
        f"{rs['type']}({len(rs['regions'])})" for rs in dept_patch["region_sets"]
    )
    if args.dry_run:
        print(
            f"[DRY-RUN] Would PATCH entity {client.entity_id}: "
            f"protocol_med={dept_patch['dispatch'].get('protocol_med')}, "
            f"fire_services={len(dept_patch['fire_services'])}, regions=[{region_summary}]"
        )
    else:
        print(f"Syncing department {client.entity_id} (metadata + {region_summary})...")
        resp = client.patch_entity(dept_patch)
        if not resp.ok:
            print(f"FAILED department PATCH ({resp.status_code}): {resp.text}", file=sys.stderr)
            sys.exit(1)
        print(f"  [OK] Department & region_sets synced ({resp.status_code}).")

    # 2. Stations (create missing, patch existing)
    existing_stations = {st.get("station_id"): st for st in live_entity.get("stations", [])}
    station_specs = build_station_specs()

    print(f"\nSyncing {len(station_specs)} station(s)...")
    for spec in station_specs:
        st_name = spec["station_id"]
        existing = existing_stations.get(st_name)
        if existing:
            st_neris_id = existing["neris_id"]
            patch_body = {
                k: spec[k]
                for k in ("internal_id", "staffing", "zip_code", "in_service", "location")
                if k in spec
            }
            if args.dry_run:
                print(
                    f"  [DRY-RUN] Would PATCH {st_name} ({st_neris_id}): "
                    f"internal_id={patch_body.get('internal_id')}, staffing={patch_body.get('staffing')}"
                )
            else:
                resp = client.patch_station(st_neris_id, patch_body)
                if not resp.ok:
                    print(
                        f"  [FAILED] PATCH {st_name} ({resp.status_code}): {resp.text}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                print(
                    f"  [PATCHED] {st_name} ({st_neris_id}): "
                    f"internal_id={patch_body.get('internal_id')}, staffing={patch_body.get('staffing')}"
                )
        else:
            if args.dry_run:
                print(f"  [DRY-RUN] Would CREATE station {st_name}")
            else:
                resp = client.create_station(spec)
                if not resp.ok:
                    print(
                        f"  [FAILED] CREATE {st_name} ({resp.status_code}): {resp.text}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                created = resp.json()
                existing_stations[st_name] = created
                print(f"  [CREATED] {st_name} -> {created.get('neris_id')}")

    # Refresh entity if stations were created so we have accurate neris_ids & unit lists
    if not args.dry_run:
        time.sleep(1)
        live_entity = client.get_entity()
        existing_stations = {st.get("station_id"): st for st in live_entity.get("stations", [])}

    # 3. Units (create missing, skip existing by cad_designation_1)
    print("\nSyncing apparatus units...")
    created_units = 0
    skipped_units = 0
    for st_name, unit_list in UNITS_BY_STATION.items():
        station = existing_stations.get(st_name)
        if not station:
            if args.dry_run:
                print(f"  [DRY-RUN] Would CREATE {len(unit_list)} unit(s) on new station {st_name}")
                continue
            print(f"  [ERROR] Station '{st_name}' missing in NERIS.", file=sys.stderr)
            sys.exit(1)

        st_neris_id = station["neris_id"]
        existing_cads = {u.get("cad_designation_1") for u in (station.get("units") or [])}

        for unit in unit_list:
            cad_id = unit["cad_designation_1"]
            if cad_id in existing_cads:
                skipped_units += 1
                continue
            if args.dry_run:
                print(f"  [DRY-RUN] Would CREATE {cad_id} ({unit['type']}) on {st_name}")
                created_units += 1
            else:
                resp = client.create_unit(st_neris_id, unit)
                if not resp.ok:
                    print(
                        f"  [FAILED] {cad_id} on {st_neris_id} ({resp.status_code}): {resp.text}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                print(f"  [CREATED] {cad_id} on {st_name} -> {resp.json().get('neris_id')}")
                created_units += 1

    action = "would create" if args.dry_run else "created"
    print(f"\nUnits summary: {action}={created_units}, already_present={skipped_units}")
    print("Sync complete. Run `python src/verify_department.py` to validate the live state.")


if __name__ == "__main__":
    main()
