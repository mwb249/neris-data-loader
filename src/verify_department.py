"""Verify NERIS authentication, department configuration, stations/units, and region geometries."""

from __future__ import annotations

import json
import sys

try:
    from neris_client import DATA_DIR, NerisClient, compute_bbox
except ImportError:
    from src.neris_client import DATA_DIR, NerisClient, compute_bbox

FIRST_DUE_FILE = DATA_DIR / "first_due.geojson"


def verify_region_geometry(client: NerisClient, url: str) -> tuple[bool, str]:
    """Fetch a pygeoapi MultiPolygon item and validate geometry type and WGS 84 bbox."""
    resp = client.request("GET", url)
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
    if not ((-180 <= min_lon <= max_lon <= 180) and (-90 <= min_lat <= max_lat <= 90)):
        return False, f"Coordinates outside WGS 84 bounds: {bbox}"

    poly_count = len(geom.get("coordinates", []))
    return (
        True,
        f"type={geom_type}, polygons={poly_count}, crs={props.get('crs')}, "
        f"bbox=({min_lon:.5f}, {min_lat:.5f}, {max_lon:.5f}, {max_lat:.5f})",
    )


def main() -> None:
    client = NerisClient.from_env()
    entity = client.get_entity()
    errors: list[str] = []

    # 1. Department overview
    dispatch = entity.get("dispatch") or {}
    fire_services = entity.get("fire_services") or []
    ems_services = entity.get("ems_services") or []

    print(f"=== DEPARTMENT: {entity.get('name')} ({entity.get('neris_id')}) ===")
    print(
        f"  Status: {entity.get('onboarding_status')} | "
        f"Type: {entity.get('department_type')}/{entity.get('entity_type')} | "
        f"TZ: {entity.get('time_zone')} | v{entity.get('version')}"
    )
    print(
        f"  Address: {entity.get('address_line_1')}, {entity.get('city')}, "
        f"{entity.get('state')} {entity.get('zip_code')} "
        f"(Mail ZIP: {entity.get('mail_zip_code')})"
    )
    print(
        f"  Dispatch: center_id={dispatch.get('center_id')} | "
        f"fire={dispatch.get('protocol_fire')} | med={dispatch.get('protocol_med')} | "
        f"psap={dispatch.get('psap_type')}/{dispatch.get('psap_capability')}"
    )
    print(
        f"  Services: {len(fire_services)} fire, {len(ems_services)} EMS ({', '.join(ems_services)}) | "
        f"Aid agreements: {len(entity.get('aid_agreements') or [])}"
    )

    # 2. Stations & units
    stations = sorted(
        entity.get("stations") or [],
        key=lambda s: s.get("internal_id") or s.get("station_id") or "",
    )
    station_ids_by_name: dict[str, str | None] = {}
    total_units = 0
    total_unit_staffing = 0

    print(f"\n=== STATIONS & UNITS ({len(stations)} stations) ===")
    for st in stations:
        st_name = st.get("station_id")
        st_internal = st.get("internal_id")
        station_ids_by_name[st_name] = st_internal
        units = sorted(st.get("units") or [], key=lambda u: u.get("cad_designation_1") or "")
        st_unit_staff = sum(u.get("staffing") or 0 for u in units)
        total_units += len(units)
        total_unit_staffing += st_unit_staff

        print(
            f"  [{st_internal or 'NONE'}] {st_name} ({st.get('neris_id')}) | "
            f"staffing={st.get('staffing')} (units sum={st_unit_staff}) | "
            f"in_service={st.get('in_service')} | {st.get('address_line_1')}, {st.get('zip_code')}"
        )
        for u in units:
            print(
                f"      * {u.get('cad_designation_1'):<6} ({u.get('cad_designation_2')}) | "
                f"{u.get('neris_id')} | {u.get('type')} | "
                f"staffing={u.get('staffing')} dedicated={u.get('dedicated_staffing')}"
            )
            if u.get("staffing") == 0 and u.get("dedicated_staffing"):
                errors.append(f"Unit {u.get('cad_designation_1')} has dedicated_staffing=True with staffing=0.")

    print(f"\n  Totals: {len(stations)} stations, {total_units} units, {total_unit_staffing} dedicated unit positions")

    # 3. Region sets & geometry validation
    region_sets = entity.get("region_sets") or []
    found_types: set[str] = set()
    first_due_count = 0

    print(f"\n=== REGION SETS ({len(region_sets)}) ===")
    for rs in region_sets:
        rs_type = rs.get("type")
        found_types.add(rs_type)
        regions = rs.get("regions") or []
        print(
            f"  [{rs_type}] {rs.get('name')} | "
            f"primary={rs.get('primary')} coverage={rs.get('coverage')} juris={rs.get('juris')} | "
            f"regions={len(regions)}"
        )

        if rs_type == "FIRST_DUE":
            first_due_count += len(regions)

        for reg in sorted(regions, key=lambda r: r.get("internal_id") or r.get("name") or ""):
            reg_name = reg.get("name")
            reg_internal = reg.get("internal_id")
            ok, detail = verify_region_geometry(client, reg.get("url"))
            status = "OK" if ok else "FAIL"
            print(f"      - [{status}] {reg_internal or 'NONE'} | {reg_name}: {detail}")
            if not ok:
                errors.append(f"{rs_type} / {reg_name}: {detail}")

            if rs_type == "FIRST_DUE":
                if reg_name not in station_ids_by_name:
                    errors.append(f"FIRST_DUE region '{reg_name}' does not match any station_id.")
                elif station_ids_by_name[reg_name] != reg_internal:
                    errors.append(
                        f"internal_id mismatch for '{reg_name}': "
                        f"station={station_ids_by_name[reg_name]} vs region={reg_internal}"
                    )

    if "JURISDICTION" not in found_types:
        errors.append("Missing JURISDICTION region_set.")
    if "FIRST_DUE" not in found_types or first_due_count == 0:
        errors.append("Missing FIRST_DUE region_set or it contains 0 regions.")

    if FIRST_DUE_FILE.exists():
        with open(FIRST_DUE_FILE, "r", encoding="utf-8") as f:
            local_count = len(json.load(f).get("features", []))
        print(f"\n  Local {FIRST_DUE_FILE.name} features: {local_count} | NERIS FIRST_DUE: {first_due_count}")
        if local_count != first_due_count:
            errors.append(f"FIRST_DUE count mismatch: local={local_count}, NERIS={first_due_count}")

    if errors:
        print("\nVERIFICATION FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        sys.exit(1)

    print("\nSUCCESS: Department, stations, units, and all region geometries verified.")


if __name__ == "__main__":
    main()
