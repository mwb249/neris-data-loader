"""Idempotent full sync for a NERIS test department.

Reads department/station/unit configuration from config/department.json and GeoJSON
geometries from data/, then reconciles department metadata, JURISDICTION + FIRST_DUE
region_sets, stations, and apparatus units against the NERIS API.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

try:
    from neris_client import (
        DATA_DIR,
        DEFAULT_DEPT_CONFIG,
        NerisClient,
        load_department_config,
        load_geojson,
        normalize_zip,
        to_2d_multipolygon,
        to_2d_point,
    )
except ImportError:
    from src.neris_client import (
        DATA_DIR,
        DEFAULT_DEPT_CONFIG,
        NerisClient,
        load_department_config,
        load_geojson,
        normalize_zip,
        to_2d_multipolygon,
        to_2d_point,
    )

DEPT_FILE = DATA_DIR / "department.geojson"
JURIS_FILE = DATA_DIR / "jurisdiction.geojson"
STATIONS_FILE = DATA_DIR / "stations.geojson"
FIRST_DUE_FILE = DATA_DIR / "first_due.geojson"

FIRST_DUE_NAME_KEYS = ("name", "Name", "station_name", "station_id", "FIRST_DUE", "FacilityID")


def resolve_feature_name(props: dict, name_keys: tuple[str, ...], fallback: str) -> str:
    for key in name_keys:
        val = props.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return fallback


def build_region_sets(dept_name: str, station_cfg_by_name: dict[str, dict]) -> list[dict]:
    juris_data = load_geojson(JURIS_FILE)
    first_due_data = load_geojson(FIRST_DUE_FILE)

    juris_regions = [
        {
            "crs": 4326,
            "geometry": to_2d_multipolygon(feat["geometry"]),
            "name": dept_name,
        }
        for feat in juris_data.get("features", [])
    ]

    first_due_regions = []
    for idx, feat in enumerate(first_due_data.get("features", []), start=1):
        props = feat.get("properties") or {}
        name = resolve_feature_name(props, FIRST_DUE_NAME_KEYS, f"{dept_name} Station {idx}")
        region = {
            "crs": 4326,
            "geometry": to_2d_multipolygon(feat["geometry"]),
            "name": name,
        }
        cfg = station_cfg_by_name.get(name)
        internal_id = (cfg or {}).get("internal_id") or props.get("internal_id")
        if internal_id:
            region["internal_id"] = str(internal_id).strip()
        first_due_regions.append(region)

    return [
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


def build_department_patch(
    live_entity: dict,
    dept_cfg: dict,
    station_cfg_by_name: dict[str, dict],
) -> dict:
    dept_feat = load_geojson(DEPT_FILE)["features"][0]
    dept_props = dept_feat.get("properties") or {}
    dept_name = dept_cfg.get("department_name") or dept_props.get("name") or live_entity.get("name") or "Test Fire Department"

    dispatch = dict(live_entity.get("dispatch") or {})
    dispatch.update(dept_cfg.get("dispatch_overrides") or {})

    fire_services = sorted(
        set(live_entity.get("fire_services") or []) | set(dept_cfg.get("fire_services") or [])
    )

    patch = {
        "name": dept_name,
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
        "dispatch": dispatch or None,
        "fire_services": fire_services or None,
        "region_sets": build_region_sets(dept_name, station_cfg_by_name),
    }
    return {k: v for k, v in patch.items() if v is not None}


def build_station_specs(dept_name: str, station_cfg_by_name: dict[str, dict]) -> list[dict]:
    stations_data = load_geojson(STATIONS_FILE)
    specs = []
    for idx, feat in enumerate(stations_data.get("features", []), start=1):
        props = feat.get("properties") or {}
        station_id = props.get("station_name") or props.get("name") or f"{dept_name} Station {idx}"
        cfg = station_cfg_by_name.get(station_id, {})
        payload = {
            "station_id": station_id,
            "internal_id": cfg.get("internal_id") or props.get("internal_id"),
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
    parser = argparse.ArgumentParser(description="Idempotently sync a NERIS test department setup.")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_DEPT_CONFIG,
        help=f"Path to department config JSON (default: {DEFAULT_DEPT_CONFIG}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created/patched without sending write requests.",
    )
    parser.add_argument(
        "--allow-non-test",
        action="store_true",
        help="Bypass the safety guard blocking writes to non-test NERIS endpoints.",
    )
    args = parser.parse_args()

    dept_cfg = load_department_config(args.config)
    station_cfg_by_name = {
        st["station_id"]: st for st in dept_cfg.get("stations", []) if st.get("station_id")
    }
    dept_name = dept_cfg.get("department_name", "Test Fire Department")

    client = NerisClient.from_env()
    if not args.dry_run:
        client.assert_test_environment(allow_non_test=args.allow_non_test)

    live_entity = client.get_entity()

    # 1. Department + region_sets
    dept_patch = build_department_patch(live_entity, dept_cfg, station_cfg_by_name)
    region_summary = ", ".join(
        f"{rs['type']}({len(rs['regions'])})" for rs in dept_patch["region_sets"]
    )
    if args.dry_run:
        print(
            f"[DRY-RUN] Would PATCH entity {client.entity_id}: "
            f"protocol_med={(dept_patch.get('dispatch') or {}).get('protocol_med')}, "
            f"fire_services={len(dept_patch.get('fire_services') or [])}, regions=[{region_summary}]"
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
    station_specs = build_station_specs(dept_name, station_cfg_by_name)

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

    # Refresh entity if not dry-run so we have accurate neris_ids & unit lists
    if not args.dry_run:
        time.sleep(1)
        live_entity = client.get_entity()
        existing_stations = {st.get("station_id"): st for st in live_entity.get("stations", [])}

    # 3. Units (create missing, skip existing by cad_designation_1)
    print("\nSyncing apparatus units...")
    created_units = 0
    skipped_units = 0
    for st_name, st_cfg in station_cfg_by_name.items():
        unit_list = st_cfg.get("units") or []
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
