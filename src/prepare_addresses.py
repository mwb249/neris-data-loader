"""Spatially join Clinton Township address points to First Due districts and stations.

Reads:
  - data/address_points.geojson
  - data/first_due.geojson
  - data/stations.geojson

Writes:
  - data/clinton_addresses_joined.json
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path

try:
    from neris_client import DATA_DIR, compute_bbox, load_geojson
except ImportError:
    from src.neris_client import DATA_DIR, compute_bbox, load_geojson

ADDRESS_FILE = DATA_DIR / "address_points.geojson"
FIRST_DUE_FILE = DATA_DIR / "first_due.geojson"
STATIONS_FILE = DATA_DIR / "stations.geojson"
OUTPUT_FILE = DATA_DIR / "clinton_addresses_joined.json"

STATION_INTERNAL_IDS = {
    "MWB Fire Department Station 1": "ST1",
    "MWB Fire Department Station 2": "ST2",
    "MWB Fire Department Station 3": "ST3",
    "MWB Fire Department Station 4": "ST4",
    "MWB Fire Department Station 5": "ST5",
}

# USPS street type abbreviations -> NERIS TypeLocSnPrePostValue
STREET_TYPE_MAP = {
    "AVE": "AVENUE",
    "BLVD": "BOULEVARD",
    "CIR": "CIRCLE",
    "CT": "COURT",
    "CV": "COVE",
    "DR": "DRIVE",
    "HWY": "HIGHWAY",
    "LN": "LANE",
    "PKWY": "PARKWAY",
    "PL": "PLACE",
    "PT": "POINT",
    "RD": "ROAD",
    "RDG": "RIDGE",
    "ST": "STREET",
    "TRL": "TRAIL",
    "WAY": "WAY",
}

DIRECTION_MAP = {
    "N": "North",
    "S": "South",
    "E": "East",
    "W": "West",
    "NE": "Northeast",
    "NW": "Northwest",
    "SE": "Southeast",
    "SW": "Southwest",
    "NB": "North",
    "SB": "South",
    "EB": "East",
    "WB": "West",
}


def haversine_miles(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r_miles = 3958.7613
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * r_miles * math.asin(math.sqrt(a))


def point_in_ring(x: float, y: float, ring: list) -> bool:
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def point_in_geom(x: float, y: float, geom: dict, bb: tuple[float, float, float, float]) -> bool:
    if not (bb[0] <= x <= bb[2] and bb[1] <= y <= bb[3]):
        return False
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    for poly in polys:
        if point_in_ring(x, y, poly[0]):
            if not any(point_in_ring(x, y, hole) for hole in poly[1:]):
                return True
    return False


def title_clean(val: str | None) -> str | None:
    if not val:
        return None
    s = " ".join(str(val).strip().split())
    return s.title() if s else None


def classify_location_use(tax_type: str, common_name: str, notes: str) -> tuple[str, str]:
    """Return (NERIS TypeLocationUseValue, coarse category: residential|commercial|assembly|healthcare|industrial)."""
    blob = f"{common_name} {notes}".upper()

    if any(k in blob for k in ("HOSPITAL", "HENRY FORD", "MCLAREN", "URGENT CARE", "MEDICAL CENTER")):
        return "HEALTH_CARE||HOSPITAL_24_HOUR_MEDICAL_FACILITIES", "healthcare"
    if any(k in blob for k in ("NURSING", "ASSISTED LIVING", "SENIOR", "CONVALESCENT", "REHAB", "MEMORY CARE", "ELDERLY", "RETIREMENT")):
        return "HEALTH_CARE||NURSING_HOME_ASSISTED_LIVING_RESIDENCE_ONSITE", "healthcare"
    if any(k in blob for k in ("DENTIST", "SURGICAL", "CLINIC", "MEDICAL", "DOCTOR", "OPTOMETR", "CHIROPRACT", "PHARMACY", "CVS", "WALGREENS")):
        return "HEALTH_CARE||MEDICAL_OFFICE_CLINIC", "healthcare"
    if any(k in blob for k in ("CHURCH", "BAPTIST", "LUTHERAN", "CATHOLIC", "TEMPLE", "MOSQUE", "PARISH")):
        return "ASSEMBLY||RELIGIOUS", "assembly"
    if any(k in blob for k in ("SCHOOL", "ELEMENTARY", "HIGH SCHOOL", "ACADEMY", "COLLEGE")):
        return "EDUCATION||K_12_SCHOOLS", "assembly"
    if any(k in blob for k in ("DAYCARE", "PRESCHOOL", "KINDERCARE")):
        return "EDUCATION||PREK_DAYCARE", "assembly"
    if any(k in blob for k in ("HOTEL", "MOTEL", "INN ", "SUITES")):
        return "RESIDENTIAL||TEMPORARY_LODGING_HOTEL_MOTEL", "commercial"
    if any(k in blob for k in ("PIZZA", "SUBWAY", "BURGER", "MCDONALD", "STARBUCKS", "TACO", "RESTAURANT", "CAFE", "GRILL", "DINER", "BAR ", "PUB", "TAVERN", "WENDY", "CONEY", "COFFEE", "BAKERY", "FOODS")):
        return "COMMERCIAL||RESTAURANT_CAFE", "commercial"
    if any(k in blob for k in ("GAS ", "FUEL", "SHELL", "BP ", "MARATHON", "MOBIL", "SPEEDWAY", "SUNOCO", "7-ELEVEN")):
        return "COMMERCIAL||VEHICLE_FUELING_CHARGING_STATION", "commercial"
    if any(k in blob for k in ("AUTO", "TIRE", "LUBE", "MUFFLER", "COLLISION", "BODY SHOP", "TRANSMISSION", "CAR WASH", "GARAGE")):
        return "COMMERCIAL||VEHICLE_REPAIR_SERVICES", "commercial"
    if any(k in blob for k in ("JAIL", "POLICE", "COURTHOUSE", "TOWNSHIP", "CIVIC")):
        return "GOVERNMENT||GENERAL_SERVICES", "assembly"
    if any(k in blob for k in ("PATTERN", "TOOL", "DIE ", "MANUFACTUR", "MACHINE", "INDUSTRIAL", "METAL", "PLASTIC", "WAREHOUSE", "ACOUSTICAL")):
        return "INDUSTRIAL||LIGHT", "industrial"
    if any(k in blob for k in ("VET", "ANIMAL HOSPITAL")):
        return "COMMERCIAL||VETERINARY_PET", "commercial"
    if any(k in blob for k in ("FITNESS", "GYM", "YMCA")):
        return "COMMERCIAL||FITNESS_GYMNASIUM", "commercial"

    if tax_type == "A":
        return "RESIDENTIAL||MULTI_FAMILY_LOWRISE_DWELLING", "residential"
    if tax_type == "C":
        return "RESIDENTIAL||ATTACHED_SINGLE_FAMILY_DWELLING", "residential"
    if tax_type == "T":
        return "RESIDENTIAL||MANUFACTURED_MOBILE_HOME", "residential"
    if tax_type == "M":
        if any(k in blob for k in ("INSURANCE", "LAW", "ATTORNEY", "REALTY", "ACCOUNT", "BANK", "CREDIT UNION", "OFFICE", "ADVANCE")):
            return "COMMERCIAL||OFFICE_OTHER_TECHNICAL_SERVICES", "commercial"
        return "COMMERCIAL||RETAIL_WHOLESALE_TRADE", "commercial"

    # PT_TAX_TYPE == "B" (single-family residential unless business notes present)
    if notes and not any(k in blob for k in ("MAIN ADDRESS", "VILLAS", "ESTATES", "CONDO")):
        return "COMMERCIAL||RETAIL_WHOLESALE_TRADE", "commercial"
    return "RESIDENTIAL||DETACHED_SINGLE_FAMILY_DWELLING", "residential"


def parse_house_number(raw: str | None) -> tuple[int | None, str | None]:
    if not raw:
        return None, None
    s = str(raw).strip()
    if not s:
        return None, None
    m = re.match(r"^(\d+)", s)
    num = int(m.group(1)) if m else None
    if num is not None and num > 1_000_000:
        num = None
    return num, s


def build_joined_addresses(output_path: Path = OUTPUT_FILE) -> list[dict]:
    addr_data = load_geojson(ADDRESS_FILE)
    fd_data = load_geojson(FIRST_DUE_FILE)
    st_data = load_geojson(STATIONS_FILE)

    # Index First Due polygons
    fd_indexed = []
    for feat in fd_data.get("features", []):
        name = (feat.get("properties") or {}).get("name", "")
        st_code = STATION_INTERNAL_IDS.get(name)
        if not st_code:
            continue
        geom = feat["geometry"]
        bb = compute_bbox(geom)
        if bb:
            fd_indexed.append((st_code, name, geom, bb))

    # Index station coordinates
    station_coords: dict[str, tuple[float, float]] = {}
    for feat in st_data.get("features", []):
        sname = (feat.get("properties") or {}).get("station_name", "")
        st_code = STATION_INTERNAL_IDS.get(sname)
        if st_code and feat.get("geometry"):
            lon, lat = feat["geometry"]["coordinates"][:2]
            station_coords[st_code] = (lon, lat)

    records: list[dict] = []
    skipped_unbuilt = 0
    skipped_outside = 0
    skipped_incomplete = 0

    for feat in addr_data.get("features", []):
        geom = feat.get("geometry")
        props = feat.get("properties") or {}
        if not geom or geom.get("type") != "Point":
            skipped_incomplete += 1
            continue

        notes = (props.get("NOTES") or "").strip()
        if "NOT BUILT" in notes.upper() or "PROPOSED" in notes.upper() or "FUTURE " in notes.upper():
            skipped_unbuilt += 1
            continue

        lon, lat = geom["coordinates"][:2]

        matched_st = None
        for st_code, _name, poly_geom, bb in fd_indexed:
            if point_in_geom(lon, lat, poly_geom, bb):
                matched_st = st_code
                break
        if not matched_st:
            skipped_outside += 1
            continue

        street_name = title_clean(props.get("STREET_NAME"))
        num_int, complete_num = parse_house_number(props.get("HOUSE_NUMBER"))
        if not street_name or not complete_num:
            skipped_incomplete += 1
            continue

        raw_st_type = (props.get("STREET_TYPE") or "").strip().upper()
        street_postfix = STREET_TYPE_MAP.get(raw_st_type)

        raw_pre_dir = (props.get("PREFIX_DIRECTION") or "").strip().upper()
        pre_dir = DIRECTION_MAP.get(raw_pre_dir)

        raw_suf_dir = (props.get("SUFFIX_DIRECTION") or "").strip().upper()
        suf_dir = DIRECTION_MAP.get(raw_suf_dir)

        unit_val = (props.get("UNIT_REF") or props.get("UNIT") or "").strip() or None
        zip5 = (props.get("ZIPCODE") or "").strip()[:5] or "48038"
        tax_type = (props.get("PT_TAX_TYPE") or "").strip().upper()
        common_name = (props.get("COMMON_NAME") or "").strip()
        use_type, coarse_cat = classify_location_use(tax_type, common_name, notes)

        # Precompute sorted distances to all 5 stations (miles)
        dists = sorted(
            (
                (st_code, round(haversine_miles(lon, lat, slon, slat), 2))
                for st_code, (slon, slat) in station_coords.items()
            ),
            key=lambda x: (x[0] != matched_st, x[1]),
        )

        loc: dict = {
            "complete_number": complete_num,
            "street": street_name,
            "incorporated_municipality": "Clinton Township",
            "county": "Macomb",
            "state": "MI",
            "postal_code": zip5,
            "country": "US",
        }
        if num_int is not None:
            loc["number"] = num_int
        if pre_dir:
            loc["street_prefix_direction"] = pre_dir
        if street_postfix:
            loc["street_postfix"] = street_postfix
        if suf_dir:
            loc["street_postfix_direction"] = suf_dir
        if unit_val:
            loc["unit_value"] = unit_val

        records.append(
            {
                "oid": props.get("OBJECTID"),
                "station": matched_st,
                "lon": round(lon, 6),
                "lat": round(lat, 6),
                "location": loc,
                "use_type": use_type,
                "category": coarse_cat,
                "tax_type": tax_type,
                "common_name": common_name or None,
                "notes": notes or None,
                "station_order": dists,  # [(st_code, miles), ...] with first-due first
            }
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(records, f)

    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"Saved {len(records):,} joined Clinton Township addresses to {output_path} ({size_mb:.1f} MB)")
    print(f"  Skipped: outside_first_due={skipped_outside:,}, unbuilt={skipped_unbuilt:,}, incomplete={skipped_incomplete:,}")
    print(f"  By station:  {dict(sorted(Counter(r['station'] for r in records).items()))}")
    print(f"  By category: {dict(Counter(r['category'] for r in records).most_common())}")
    print(f"  Top uses:    {Counter(r['use_type'] for r in records).most_common(8)}")
    return records


if __name__ == "__main__":
    build_joined_addresses()
