"""Generate, validate, and optionally submit synthetic NERIS incidents.

Dynamically discovers your department's NERIS ID, dispatch center ID, time zone,
stations, and live apparatus units from GET /v1/entity/{NERIS_ENTITY_ID}, combined
with locale settings (hospitals, incident prefix) from config/department.json.

Default behavior is VALIDATE-ONLY (generates JSONL, runs local invariant checks on
all incidents, and validates a stratified sample against POST /incident/{id}/validate).
Pass --submit to POST incidents to the NERIS test API (resumable via checkpoint log).

Examples:
    python src/generate_incidents.py                              # Generate 15,000 & validate (default)
    python src/generate_incidents.py --count 500 --validate-all   # Generate & live-validate 500
    python src/generate_incidents.py --reuse --submit --limit 10  # Smoke-test submitting 10 incidents
    python src/generate_incidents.py --reuse --submit --workers 6 # Submit all (resumable)
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from neris_client import (
        DATA_DIR,
        DEFAULT_DEPT_CONFIG,
        NerisClient,
        load_department_config,
    )
    from prepare_addresses import OUTPUT_FILE as JOINED_ADDR_FILE
    from prepare_addresses import build_joined_addresses
except ImportError:
    from src.neris_client import (
        DATA_DIR,
        DEFAULT_DEPT_CONFIG,
        NerisClient,
        load_department_config,
    )
    from src.prepare_addresses import OUTPUT_FILE as JOINED_ADDR_FILE
    from src.prepare_addresses import build_joined_addresses

DEFAULT_OUTPUT = DATA_DIR / "synthetic_incidents.jsonl"
DEFAULT_CHECKPOINT = DATA_DIR / "submitted_incidents.log"

DEFAULT_HOSPITALS = [
    ("Regional Medical Center", 0.65),
    ("County General Hospital", 0.35),
]

# Exact target proportions (sum = 1.00)
CATEGORY_WEIGHTS = [
    ("MEDICAL", 0.70),
    ("FIRE", 0.05),
    ("HAZSIT", 0.05),
    ("NOEMERG_LAW", 0.05),
    ("PUBSERV", 0.05),
    ("ALARMS", 0.05),
    ("RESCUE", 0.05),
]

# Realistic 24-hour call arrival curve (00:00 through 23:00 local time)
HOUR_WEIGHTS = [
    0.024, 0.020, 0.017, 0.015, 0.016, 0.021,  # 00-05
    0.030, 0.041, 0.051, 0.057, 0.060, 0.061,  # 06-11
    0.060, 0.059, 0.059, 0.060, 0.061, 0.060,  # 12-17
    0.056, 0.050, 0.043, 0.034, 0.026, 0.019,  # 18-23
]

# Day-of-week multipliers (Mon=0 .. Sun=6)
DOW_MULTIPLIERS = [1.02, 1.01, 1.00, 1.01, 1.06, 1.01, 0.89]

# Month seasonality multipliers (Jan=1 .. Dec=12)
MONTH_MULTIPLIERS = {
    1: 1.06,
    2: 1.03,
    3: 0.99,
    4: 0.96,
    5: 0.99,
    6: 1.02,
    7: 1.05,
    8: 1.04,
    9: 0.99,
    10: 0.98,
    11: 1.01,
    12: 1.05,
}

# Realistic EMS subtypes with matching ProQA MPDS determinant codes, acuity, and transport rate
# (incident_type, weight, [(proqa_code, code_weight, emergent, needs_engine, transport_prob), ...], cad_code)
EMS_SUBTYPES = [
    (
        "MEDICAL||INJURY||FALL",
        14.0,
        [("17-A-1", 0.30, False, False, 0.55), ("17-B-1", 0.40, True, False, 0.72), ("17-B-3", 0.15, True, False, 0.65), ("17-D-1", 0.10, True, True, 0.88), ("17-D-4", 0.05, True, True, 0.90)],
        "EMS-FALL",
    ),
    (
        "MEDICAL||ILLNESS||BREATHING_PROBLEMS",
        11.0,
        [("06-C-1", 0.25, True, True, 0.82), ("06-D-1", 0.30, True, True, 0.88), ("06-D-2", 0.35, True, True, 0.90), ("06-E-1", 0.10, True, True, 0.95)],
        "EMS-DIFFBR",
    ),
    (
        "MEDICAL||ILLNESS||SICK_CASE",
        10.0,
        [("26-A-1", 0.40, False, False, 0.62), ("26-A-5", 0.20, False, False, 0.58), ("26-C-1", 0.28, True, False, 0.78), ("26-D-1", 0.12, True, True, 0.86)],
        "EMS-SICK",
    ),
    (
        "MEDICAL||ILLNESS||CHEST_PAIN_NON_TRAUMA",
        8.5,
        [("10-A-1", 0.10, False, False, 0.70), ("10-C-1", 0.30, True, True, 0.86), ("10-D-1", 0.25, True, True, 0.90), ("10-D-4", 0.35, True, True, 0.92)],
        "EMS-CHEST",
    ),
    (
        "MEDICAL||ILLNESS||UNCONSCIOUS_VICTIM",
        6.5,
        [("31-A-1", 0.15, False, False, 0.65), ("31-C-1", 0.30, True, True, 0.82), ("31-D-2", 0.42, True, True, 0.90), ("31-E-1", 0.13, True, True, 0.94)],
        "EMS-UNCON",
    ),
    (
        "MEDICAL||INJURY||MOTOR_VEHICLE_COLLISION",
        5.5,
        [("29-B-1", 0.45, True, True, 0.60), ("29-B-4", 0.25, True, True, 0.50), ("29-D-2", 0.30, True, True, 0.82)],
        "EMS-MVA",
    ),
    (
        "MEDICAL||ILLNESS||HEART_PROBLEMS",
        4.5,
        [("19-A-1", 0.12, False, False, 0.72), ("19-C-2", 0.48, True, True, 0.86), ("19-D-1", 0.40, True, True, 0.90)],
        "EMS-HEART",
    ),
    (
        "MEDICAL||ILLNESS||CONVULSIONS_SEIZURES",
        4.5,
        [("12-A-1", 0.22, False, False, 0.65), ("12-C-1", 0.33, True, True, 0.80), ("12-D-2", 0.45, True, True, 0.88)],
        "EMS-SEIZ",
    ),
    (
        "MEDICAL||ILLNESS||STROKE_CVA",
        4.0,
        [("28-C-1", 0.45, True, True, 0.94), ("28-C-3", 0.35, True, True, 0.94), ("28-C-5", 0.20, True, True, 0.92)],
        "EMS-CVA",
    ),
    (
        "MEDICAL||ILLNESS||ABDOMINAL_PAIN",
        4.0,
        [("01-A-1", 0.55, False, False, 0.72), ("01-C-3", 0.35, True, False, 0.84), ("01-D-1", 0.10, True, True, 0.90)],
        "EMS-ABDPN",
    ),
    (
        "MEDICAL||ILLNESS||OVERDOSE",
        4.0,
        [("23-B-1", 0.20, True, False, 0.75), ("23-C-1", 0.40, True, True, 0.85), ("23-D-1", 0.30, True, True, 0.90), ("23-O-1", 0.10, False, False, 0.55)],
        "EMS-OD",
    ),
    (
        "MEDICAL||ILLNESS||PSYCHOLOGICAL_BEHAVIOR_ISSUES",
        3.5,
        [("25-A-1", 0.35, False, False, 0.60), ("25-B-1", 0.45, True, False, 0.72), ("25-D-1", 0.20, True, True, 0.82)],
        "EMS-PSYCH",
    ),
    (
        "MEDICAL||INJURY||OTHER_TRAUMATIC_INJURY",
        3.0,
        [("30-A-1", 0.45, False, False, 0.62), ("30-B-1", 0.40, True, False, 0.76), ("30-D-1", 0.15, True, True, 0.88)],
        "EMS-TRAUM",
    ),
    (
        "MEDICAL||INJURY||HEMORRHAGE_LACERATION",
        2.8,
        [("21-A-1", 0.35, False, False, 0.65), ("21-B-1", 0.45, True, False, 0.78), ("21-D-2", 0.20, True, True, 0.90)],
        "EMS-BLEED",
    ),
    (
        "MEDICAL||ILLNESS||DIABETIC_PROBLEMS",
        2.5,
        [("13-A-1", 0.25, False, False, 0.45), ("13-C-1", 0.55, True, True, 0.60), ("13-D-1", 0.20, True, True, 0.78)],
        "EMS-DIAB",
    ),
    (
        "MEDICAL||ILLNESS||ALTERED_MENTAL_STATUS",
        2.5,
        [("26-C-2", 0.50, True, True, 0.86), ("31-C-2", 0.50, True, True, 0.88)],
        "EMS-AMS",
    ),
    (
        "MEDICAL||ILLNESS||CARDIAC_ARREST",
        2.0,
        [("09-E-1", 0.60, True, True, 0.72), ("09-E-2", 0.25, True, True, 0.70), ("09-D-1", 0.15, True, True, 0.75)],
        "EMS-CODE",
    ),
    (
        "MEDICAL||ILLNESS||BACK_PAIN_NON_TRAUMA",
        1.8,
        [("05-A-1", 0.70, False, False, 0.65), ("05-C-1", 0.30, True, False, 0.80)],
        "EMS-BACK",
    ),
    (
        "MEDICAL||ILLNESS||ALLERGIC_REACTION_STINGS",
        1.4,
        [("02-A-1", 0.25, False, False, 0.55), ("02-C-1", 0.45, True, True, 0.78), ("02-D-1", 0.30, True, True, 0.88)],
        "EMS-ALLRG",
    ),
    (
        "MEDICAL||ILLNESS||HEADACHE",
        1.2,
        [("18-A-1", 0.55, False, False, 0.62), ("18-C-1", 0.45, True, False, 0.78)],
        "EMS-HEAD",
    ),
    (
        "MEDICAL||INJURY||ASSAULT",
        1.0,
        [("04-B-1", 0.65, True, False, 0.72), ("04-D-1", 0.35, True, True, 0.86)],
        "EMS-ASSLT",
    ),
    (
        "MEDICAL||ILLNESS||PREGNANCY_CHILDBIRTH",
        0.8,
        [("24-B-1", 0.30, True, False, 0.85), ("24-C-1", 0.45, True, True, 0.92), ("24-D-1", 0.25, True, True, 0.95)],
        "EMS-OB",
    ),
    (
        "MEDICAL||INJURY||CHOKING",
        0.5,
        [("11-A-1", 0.20, False, False, 0.50), ("11-D-1", 0.50, True, True, 0.78), ("11-E-1", 0.30, True, True, 0.86)],
        "EMS-CHOKE",
    ),
    (
        "MEDICAL||ILLNESS||WELL_PERSON_CHECK",
        0.5,
        [("32-B-2", 0.60, False, False, 0.35), ("32-B-3", 0.40, False, False, 0.30)],
        "EMS-WELL",
    ),
]

FIRE_SUBTYPES = [
    ("FIRE||STRUCTURE_FIRE||CONFINED_COOKING_APPLIANCE_FIRE", 0.24, "COOKF", "structure"),
    ("FIRE||STRUCTURE_FIRE||ROOM_AND_CONTENTS_FIRE", 0.16, "STRF1", "structure"),
    ("FIRE||STRUCTURE_FIRE||STRUCTURAL_INVOLVEMENT_FIRE", 0.08, "STRF2", "structure"),
    ("FIRE||STRUCTURE_FIRE||CHIMNEY_FIRE", 0.04, "CHIMF", "structure"),
    ("FIRE||TRANSPORTATION_FIRE||VEHICLE_FIRE_PASSENGER", 0.16, "VEHF", "outside"),
    ("FIRE||OUTSIDE_FIRE||VEGETATION_GRASS_FIRE", 0.12, "BRUSH", "outside"),
    ("FIRE||OUTSIDE_FIRE||DUMPSTER_OUTDOOR_CONTAINER_FIRE", 0.10, "DUMPF", "outside"),
    ("FIRE||OUTSIDE_FIRE||TRASH_RUBBISH_FIRE", 0.06, "TRASH", "outside"),
    ("FIRE||OUTSIDE_FIRE||OTHER_OUTSIDE_FIRE", 0.04, "OUTSF", "outside"),
]

HAZSIT_SUBTYPES = [
    ("HAZSIT||HAZARDOUS_MATERIALS||GAS_LEAK_ODOR", 0.28, "GASLK", True),
    ("HAZSIT||HAZARDOUS_MATERIALS||CARBON_MONOXIDE_RELEASE", 0.20, "COINC", True),
    ("HAZSIT||HAZARD_NONCHEM||ELEC_POWER_LINE_DOWN_ARCING_MALFUNC", 0.18, "WIRES", False),
    ("HAZSIT||HAZARDOUS_MATERIALS||FUEL_SPILL_ODOR", 0.12, "FUELS", True),
    ("HAZSIT||INVESTIGATION||ODOR", 0.08, "ODOR", False),
    ("HAZSIT||INVESTIGATION||SMOKE_INVESTIGATION", 0.06, "SMKINV", False),
    ("HAZSIT||HAZARD_NONCHEM||ELEC_HAZARD_SHORT_CIRCUIT", 0.04, "ELECH", False),
    ("HAZSIT||HAZARDOUS_MATERIALS||HAZMAT_RELEASE_FACILITY", 0.025, "HAZM1", True),
    ("HAZSIT||HAZARDOUS_MATERIALS||HAZMAT_RELEASE_TRANSPORT", 0.015, "HAZM2", True),
]

NOEMERG_LAW_SUBTYPES = [
    ("NOEMERG||CANCELLED", 0.32, "CANC"),
    ("NOEMERG||GOOD_INTENT||NO_INCIDENT_FOUND_LOCATION_ERROR", 0.18, "NOFND"),
    ("NOEMERG||GOOD_INTENT||SMOKE_FROM_NONHOSTILE_SOURCE", 0.14, "NONHS"),
    ("NOEMERG||GOOD_INTENT||CONTROLLED_BURNING_AUTHORIZED", 0.08, "CTRLB"),
    ("NOEMERG||FALSE_ALARM||ACCIDENTAL_ALARM", 0.08, "FACC"),
    ("LAWENFORCE", 0.20, "LAWAS"),
]

PUBSERV_SUBTYPES = [
    ("PUBSERV||CITIZEN_ASSIST||LIFT_ASSIST", 0.44, "LIFT"),
    ("PUBSERV||CITIZEN_ASSIST||CITIZEN_ASSIST_SERVICE_CALL", 0.24, "PSVC"),
    ("PUBSERV||CITIZEN_ASSIST||LEAK_FLOOD", 0.10, "WATER"),
    ("PUBSERV||CITIZEN_ASSIST||PERSON_IN_DISTRESS", 0.08, "DIST"),
    ("PUBSERV||CITIZEN_ASSIST||OBSTRUCTION_DEBRIS", 0.06, "DEBRIS"),
    ("PUBSERV||ALARMS_NONMED||CO_ALARM", 0.04, "PSCO"),
    ("PUBSERV||OTHER||DAMAGED_HYDRANT", 0.04, "HYDR"),
]

ALARMS_SUBTYPES = [
    ("ALARMS||ALARMS_NONMED||FIRE_ALARM", 0.34, "FALM"),
    ("ALARMS||FALSE_ALARM||ACCIDENTAL_ALARM", 0.24, "FACC"),
    ("ALARMS||FALSE_ALARM||MALFUNCTIONING_ALARM", 0.18, "FMALF"),
    ("ALARMS||ALARMS_NONMED||CO_ALARM", 0.12, "COALM"),
    ("ALARMS||MEDICAL||MEDICAL_ALARM", 0.08, "MEDAL"),
    ("ALARMS||FALSE_ALARM||INTENTIONAL_FALSE_ALARM", 0.04, "FINT"),
]

RESCUE_SUBTYPES = [
    ("RESCUE||TRANSPORTATION||MOTOR_VEHICLE_EXTRICATION_ENTRAPPED", 0.48, "MVAEX"),
    ("RESCUE||STRUCTURE||ELEVATOR_ESCALATOR_RESCUE", 0.24, "ELEVR"),
    ("RESCUE||WATER||WATERCRAFT_IN_DISTRESS", 0.09, "WTRCR"),
    ("RESCUE||WATER||PERSON_IN_WATER_STANDING", 0.05, "WTRSC"),
    ("RESCUE||WATER||ICE_RESCUE", 0.04, "ICERS"),
    ("RESCUE||STRUCTURE||EXTRICATION_ENTRAPPED", 0.05, "EXTRC"),
    ("RESCUE||OUTSIDE||LOW_ANGLE_RESCUE", 0.03, "ROPER"),
    ("RESCUE||STRUCTURE||CONFINED_SPACE_RESCUE", 0.02, "CSRES"),
]


class DepartmentRoster:
    """Live department apparatus roster & locale context resolved from NERIS + department config."""

    def __init__(self, entity: dict, dept_cfg: dict) -> None:
        self.department_neris_id: str = entity["neris_id"]
        dispatch_cfg = entity.get("dispatch") or {}
        self.dispatch_center_id: str | None = dispatch_cfg.get("center_id")

        tz_name = dept_cfg.get("time_zone") or entity.get("time_zone") or "America/New_York"
        self.tz = ZoneInfo(tz_name)
        self.incident_prefix: str = (dept_cfg.get("incident_prefix") or "INC").strip()

        raw_hosps = dept_cfg.get("hospitals") or []
        if raw_hosps:
            self.hospitals = [(h["name"], float(h.get("weight", 1.0))) for h in raw_hosps]
        else:
            self.hospitals = list(DEFAULT_HOSPITALS)

        self.water_rescue_stations: set[str] = set(dept_cfg.get("water_rescue_stations") or [])

        self.units: dict[str, dict] = {}
        self.primary_engine: dict[str, str] = {}
        self.primary_rescue: dict[str, str] = {}
        self.ladder_units: list[str] = []
        self.command_units: list[str] = []
        self.hazmat_units: list[str] = []
        self.water_units: list[str] = []
        self.reserve_engines: list[str] = []

        # Map station_id -> internal_id from config as fallback if station.internal_id is unset
        cfg_st_ids = {
            st["station_id"]: st["internal_id"]
            for st in dept_cfg.get("stations", [])
            if st.get("station_id") and st.get("internal_id")
        }

        for idx, st in enumerate(entity.get("stations") or [], start=1):
            if not st.get("in_service", True):
                continue
            st_code = st.get("internal_id") or cfg_st_ids.get(st.get("station_id", "")) or f"ST{idx}"
            for u in st.get("units") or []:
                if not u.get("in_service", True):
                    continue
                cad = u.get("cad_designation_1")
                neris_id = u.get("neris_id")
                utype = u.get("type") or ""
                if not cad or not neris_id:
                    continue

                raw_staff = u.get("staffing") or 0
                dedicated = bool(u.get("dedicated_staffing"))
                # Cross-staffed / reserve units deploy with realistic crew when dispatched
                if raw_staff > 0:
                    deploy_staff = raw_staff
                elif utype in ("RESCUE_WATER", "BOAT", "BOAT_LARGE"):
                    deploy_staff = 2
                else:
                    deploy_staff = 3

                self.units[cad] = {
                    "neris_id": neris_id,
                    "station": st_code,
                    "type": utype,
                    "staffing": deploy_staff,
                    "dedicated": dedicated,
                }

                if utype in ("ENGINE_STRUCT", "ENGINE_WUI"):
                    if dedicated or raw_staff > 0:
                        self.primary_engine.setdefault(st_code, cad)
                    else:
                        self.reserve_engines.append(cad)
                elif utype in ("LADDER_QUINT", "LADDER_SMALL", "LADDER_TALL", "LADDER_TILLER", "PLATFORM", "PLATFORM_QUINT", "QUINT_TALL"):
                    self.ladder_units.append(cad)
                    if dedicated or raw_staff > 0:
                        self.primary_engine.setdefault(st_code, cad)
                elif utype in ("ALS_AMB", "BLS_AMB", "EMS_NOTRANS"):
                    self.primary_rescue.setdefault(st_code, cad)
                elif utype in ("CHIEF_STAFF_COMMAND", "EMS_SUPV"):
                    self.command_units.append(cad)
                elif utype == "HAZMAT":
                    self.hazmat_units.append(cad)
                elif utype in ("RESCUE_WATER", "BOAT", "BOAT_LARGE"):
                    self.water_units.append(cad)

        if not self.units:
            print(
                f"ERROR: No in-service units found on NERIS entity {self.department_neris_id}. "
                "Run `python src/sync_department.py` first.",
                file=sys.stderr,
            )
            sys.exit(1)

        # Fallback: ensure every station resolves to at least one engine/rescue if available
        any_engine = next(iter(self.primary_engine.values()), next(iter(self.units)))
        any_rescue = next(iter(self.primary_rescue.values()), any_engine)
        self._fallback_engine = any_engine
        self._fallback_rescue = any_rescue

    def engine_for(self, st_order: list[tuple[str, float]], exclude: set[str] | None = None) -> str:
        exclude = exclude or set()
        for st_code, _ in st_order:
            cand = self.primary_engine.get(st_code)
            if cand and cand not in exclude:
                return cand
        for cand in self.primary_engine.values():
            if cand not in exclude:
                return cand
        return self._fallback_engine

    def rescue_for(self, st_order: list[tuple[str, float]], exclude: set[str] | None = None) -> str:
        exclude = exclude or set()
        for st_code, _ in st_order:
            cand = self.primary_rescue.get(st_code)
            if cand and cand not in exclude:
                return cand
        for cand in self.primary_rescue.values():
            if cand not in exclude:
                return cand
        return self._fallback_rescue

    def nearest_of(self, unit_codes: list[str], dist_map: dict[str, float], exclude: set[str] | None = None) -> str | None:
        exclude = exclude or set()
        cands = [u for u in unit_codes if u not in exclude]
        if not cands:
            return None
        return min(cands, key=lambda u: dist_map.get(self.units[u]["station"], 99.0))


def weighted_choice(rng: random.Random, items: list, weights: list[float]):
    return rng.choices(items, weights=weights, k=1)[0]


def fmt_dt(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def build_daily_counts(rng: random.Random, start_d: date, end_d: date, total: int) -> list[tuple[date, int]]:
    """Generate realistic varying daily call volumes summing exactly to `total`."""
    days: list[date] = []
    cur = start_d
    while cur <= end_d:
        days.append(cur)
        cur += timedelta(days=1)

    raw_weights: list[float] = []
    for d in days:
        base = DOW_MULTIPLIERS[d.weekday()] * MONTH_MULTIPLIERS[d.month]
        noise = rng.gammavariate(38.0, 1.0 / 38.0)
        if rng.random() < 0.04:
            noise *= rng.uniform(1.30, 1.60)
        raw_weights.append(base * noise)

    weight_sum = sum(raw_weights)
    scaled = [w / weight_sum * total for w in raw_weights]
    counts = [int(math.floor(x)) for x in scaled]
    rem = total - sum(counts)

    if rem > 0:
        order = sorted(range(len(days)), key=lambda i: scaled[i] - counts[i], reverse=True)
        for i in order[:rem]:
            counts[i] += 1
    elif rem < 0:
        order = sorted(range(len(days)), key=lambda i: counts[i], reverse=True)
        for i in order[: -rem]:
            counts[i] -= 1

    return list(zip(days, counts))


def build_category_sequence(rng: random.Random, total: int) -> list[str]:
    """Build exact category list matching CATEGORY_WEIGHTS and shuffle it."""
    cats: list[str] = []
    assigned = 0
    for idx, (cat, weight) in enumerate(CATEGORY_WEIGHTS):
        if idx == len(CATEGORY_WEIGHTS) - 1:
            n = total - assigned
        else:
            n = int(round(total * weight))
            assigned += n
        cats.extend([cat] * n)
    rng.shuffle(cats)
    return cats


def pick_address(
    rng: random.Random,
    pools: dict[str, list[dict]],
    *,
    category: str,
    subtype: str,
) -> dict:
    """Select an address matched to the incident category/subtype."""
    if subtype.startswith("RESCUE||WATER||") and pools["water"]:
        return rng.choice(pools["water"] if rng.random() < 0.78 else pools["all"])

    if subtype == "RESCUE||STRUCTURE||ELEVATOR_ESCALATOR_RESCUE" and pools["commercial_multi"]:
        return rng.choice(pools["commercial_multi"])

    if subtype == "HAZSIT||HAZARDOUS_MATERIALS||HAZMAT_RELEASE_FACILITY" and pools["industrial_comm"]:
        return rng.choice(pools["industrial_comm"])

    if subtype == "FIRE||STRUCTURE_FIRE||CHIMNEY_FIRE" and pools["sfh"]:
        return rng.choice(pools["sfh"])

    if category == "ALARMS" and subtype in (
        "ALARMS||ALARMS_NONMED||FIRE_ALARM",
        "ALARMS||FALSE_ALARM||MALFUNCTIONING_ALARM",
    ):
        if rng.random() < 0.45 and pools["commercial_multi"]:
            return rng.choice(pools["commercial_multi"])

    if category == "MEDICAL":
        r = rng.random()
        if r < 0.08 and pools["healthcare"]:
            return rng.choice(pools["healthcare"])
        if r < 0.22 and pools["commercial"]:
            return rng.choice(pools["commercial"])
        return rng.choice(pools["all"])

    return rng.choice(pools["all"])


def build_unit_response(
    rng: random.Random,
    roster: DepartmentRoster,
    unit_code: str,
    dist_miles: float,
    call_create: datetime,
    *,
    emergent: bool,
    on_scene_secs: int,
    canceled: bool = False,
    transport_hospital: str | None = None,
    transport_emergent: bool = False,
    is_overnight: bool = False,
    dispatch_delay_offset: int = 0,
) -> tuple[dict, datetime, datetime | None]:
    """Return (DispatchUnitResponsePayload, unit_clear_dt, on_scene_dt_or_None)."""
    u = roster.units[unit_code]
    disp_dt = call_create + timedelta(seconds=rng.randint(10, 28) + dispatch_delay_offset)
    turnout = rng.randint(70, 125) if is_overnight else rng.randint(42, 85)
    enroute_dt = disp_dt + timedelta(seconds=turnout)

    speed_mph = rng.uniform(28.0, 38.0) if emergent else rng.uniform(22.0, 28.0)
    travel_secs = max(65, int((dist_miles / speed_mph) * 3600 + rng.randint(25, 95)))

    resp: dict = {
        "unit_neris_id": u["neris_id"],
        "reported_unit_id": unit_code,
        "staffing": u["staffing"],
        "unable_to_dispatch": False,
        "dispatch": fmt_dt(disp_dt),
        "enroute_to_scene": fmt_dt(enroute_dt),
        "response_mode": "EMERGENT" if emergent else "NON_EMERGENT",
    }

    if canceled:
        cancel_dt = enroute_dt + timedelta(seconds=max(20, int(travel_secs * rng.uniform(0.25, 0.7))))
        clear_dt = cancel_dt + timedelta(seconds=rng.randint(15, 60))
        resp["canceled_enroute"] = fmt_dt(cancel_dt)
        resp["unit_clear"] = fmt_dt(clear_dt)
        return resp, clear_dt, None

    on_scene_dt = enroute_dt + timedelta(seconds=travel_secs)
    resp["on_scene"] = fmt_dt(on_scene_dt)

    if transport_hospital:
        at_pat_dt = on_scene_dt + timedelta(seconds=rng.randint(45, 160))
        enr_hosp_dt = at_pat_dt + timedelta(seconds=max(300, on_scene_secs))
        arr_hosp_dt = enr_hosp_dt + timedelta(seconds=rng.randint(420, 960))
        xfer_dt = arr_hosp_dt + timedelta(seconds=rng.randint(240, 720))
        hosp_clr_dt = xfer_dt + timedelta(seconds=rng.randint(360, 1080))
        clear_dt = hosp_clr_dt + timedelta(seconds=rng.randint(30, 180))

        resp["transport_mode"] = "EMERGENT" if transport_emergent else "NON_EMERGENT"
        resp["med_responses"] = [
            {
                "hospital_destination": transport_hospital,
                "at_patient": fmt_dt(at_pat_dt),
                "enroute_to_hospital": fmt_dt(enr_hosp_dt),
                "arrived_at_hospital": fmt_dt(arr_hosp_dt),
                "transferred_to_facility": fmt_dt(xfer_dt),
                "hospital_cleared": fmt_dt(hosp_clr_dt),
            }
        ]
    else:
        clear_dt = on_scene_dt + timedelta(seconds=max(180, on_scene_secs))

    resp["unit_clear"] = fmt_dt(clear_dt)
    return resp, clear_dt, on_scene_dt


def build_alarm_and_suppression_modules(
    rng: random.Random,
    addr: dict,
    is_confined_cooking: bool,
) -> dict:
    """Build required smoke_alarm, fire_alarm, other_alarm, fire_suppression (+ cooking) modules."""
    is_commercial_or_multi = (
        addr["category"] in ("commercial", "assembly", "healthcare", "industrial")
        or addr["tax_type"] == "A"
    )

    sa_roll = rng.random()
    if sa_roll < 0.78:
        working_roll = rng.random()
        if working_roll < 0.80:
            smoke_alarm = {
                "presence": {
                    "type": "PRESENT",
                    "working": True,
                    "alarm_types": [
                        rng.choice(
                            [
                                "HARDWIRED",
                                "INTERCONNECTED",
                                "LONG_LIFE_BATTERY_POWERED",
                                "REPLACEABLE_BATTERY_POWERED",
                            ]
                        )
                    ],
                    "operation": {
                        "alerted_failed_other": {
                            "type": "OPERATED_ALERTED_OCCUPANT",
                            "occupant_action": rng.choice(
                                ["EVACUATED", "EVACUATED", "EVACUATED", "ATTEMPTED_TO_EXTINGUISH"]
                            ),
                        }
                    },
                }
            }
        elif working_roll < 0.94:
            smoke_alarm = {
                "presence": {
                    "type": "PRESENT",
                    "working": False,
                    "alarm_types": [rng.choice(["REPLACEABLE_BATTERY_POWERED", "HARDWIRED"])],
                    "operation": {
                        "alerted_failed_other": {
                            "type": "FAILED_TO_OPERATE",
                            "failure_reason": rng.choice(
                                ["NO_BATTERY", "EXPIRED", "DEVICE_MALFUNCTION"]
                            ),
                        }
                    },
                }
            }
        else:
            smoke_alarm = {
                "presence": {
                    "type": "PRESENT",
                    "working": True,
                    "alarm_types": ["HARDWIRED"],
                    "operation": {
                        "alerted_failed_other": {
                            "type": "INSUFFICIENT_SOURCE",
                        }
                    },
                }
            }
    else:
        smoke_alarm = {"presence": {"type": "NOT_PRESENT"}}

    if is_commercial_or_multi and rng.random() < 0.75:
        fire_alarm = {
            "presence": {
                "type": "PRESENT",
                "alarm_types": [rng.choice(["AUTOMATIC", "MANUAL_AND_AUTOMATIC"])],
                "operation_type": rng.choice(
                    ["OPERATED_ALERTED_OCCUPANT", "OPERATED_ALERTED_OCCUPANT", "INSUFFICIENT_SOURCE"]
                ),
            }
        }
    else:
        fire_alarm = {"presence": {"type": "NOT_PRESENT"}}

    if rng.random() < 0.35:
        other_alarm = {
            "presence": {
                "type": "PRESENT",
                "alarm_types": ["CARBON_MONOXIDE"],
            }
        }
    else:
        other_alarm = {"presence": {"type": "NOT_PRESENT"}}

    if is_commercial_or_multi and rng.random() < 0.65:
        if rng.random() < 0.70:
            op_eff = {"type": "OPERATED_EFFECTIVE", "sprinklers_activated": rng.randint(1, 3)}
        else:
            op_eff = {"type": "NO_OPERATION", "failure_reason": "INSUFFICIENT_SOURCE"}
        fire_suppression = {
            "presence": {
                "type": "PRESENT",
                "suppression_types": [
                    {"type": "WET_PIPE_SPRINKLER_SYSTEM", "full_partial": "FULL"}
                ],
                "operation_type": {"effectiveness": op_eff},
            }
        }
    else:
        fire_suppression = {"presence": {"type": "NOT_PRESENT"}}

    modules = {
        "smoke_alarm": smoke_alarm,
        "fire_alarm": fire_alarm,
        "other_alarm": other_alarm,
        "fire_suppression": fire_suppression,
    }

    if is_confined_cooking:
        if addr["use_type"] == "COMMERCIAL||RESTAURANT_CAFE" and rng.random() < 0.85:
            modules["cooking_fire_suppression"] = {
                "presence": {
                    "type": "PRESENT",
                    "suppression_types": ["COMMERCIAL_HOOD_SUPPRESSION"],
                    "operation_type": "OPERATED_EFFECTIVE",
                }
            }
        else:
            modules["cooking_fire_suppression"] = {"presence": {"type": "NOT_PRESENT"}}

    return modules


def generate_single_incident(
    rng: random.Random,
    roster: DepartmentRoster,
    seq_num: int,
    call_arrival: datetime,
    category: str,
    pools: dict[str, list[dict]],
) -> dict:
    year_str = call_arrival.strftime("%Y")
    inc_num = f"{roster.incident_prefix}-{year_str}-{seq_num:05d}"
    is_overnight = call_arrival.hour < 6 or call_arrival.hour >= 22

    call_answered = call_arrival + timedelta(seconds=rng.randint(2, 9))
    call_create = call_answered + timedelta(seconds=rng.randint(14, 48))

    determinant_code: str | None = None
    cad_code = "INC"
    emergent = True
    auto_alarm = False
    auto_crash = False
    actions: list[str] = []
    noaction_type: str | None = None
    extra_modules: dict = {}
    outcome_narrative = ""
    displacement_count: int | None = None
    people_present = True
    tactic_timestamps: dict | None = None

    def dist_for(unit_code: str, dist_map: dict[str, float]) -> float:
        return dist_map.get(roster.units[unit_code]["station"], 2.0)

    if category == "MEDICAL":
        ems_row = weighted_choice(rng, EMS_SUBTYPES, [x[1] for x in EMS_SUBTYPES])
        inc_type, _w, code_opts, cad_code = ems_row
        det_code, _cw, emergent, needs_engine, transport_prob = weighted_choice(
            rng, code_opts, [c[1] for c in code_opts]
        )
        determinant_code = det_code
        addr = pick_address(rng, pools, category=category, subtype=inc_type)
        if inc_type == "MEDICAL||INJURY||MOTOR_VEHICLE_COLLISION" and rng.random() < 0.22:
            auto_crash = True

        st_order = addr["station_order"]
        dist_map = dict(st_order)
        rescue_unit = roster.rescue_for(st_order)
        engine_unit = roster.engine_for(st_order, exclude={rescue_unit})

        if inc_type == "MEDICAL||ILLNESS||CARDIAC_ARREST" and rng.random() < 0.22:
            care_eval = "PATIENT_DEAD_ON_ARRIVAL"
            pat_status = "UNCHANGED"
            trans_disp = "NO_TRANSPORT"
            hospital = None
        elif rng.random() < transport_prob:
            care_eval = "PATIENT_EVALUATED_CARE_PROVIDED"
            pat_status = rng.choices(["IMPROVED", "UNCHANGED", "WORSE"], weights=[0.55, 0.38, 0.07], k=1)[0]
            trans_disp = "TRANSPORT_BY_EMS_UNIT"
            hospital = weighted_choice(
                rng, [h[0] for h in roster.hospitals], [h[1] for h in roster.hospitals]
            )
        elif rng.random() < 0.65:
            care_eval = "PATIENT_EVALUATED_REFUSED_CARE"
            pat_status = "UNCHANGED"
            trans_disp = "PATIENT_REFUSED_TRANSPORT"
            hospital = None
        else:
            care_eval = "PATIENT_EVALUATED_NO_CARE_REQUIRED"
            pat_status = "UNCHANGED"
            trans_disp = "NO_TRANSPORT"
            hospital = None

        on_scene_secs = rng.randint(600, 1380)
        trans_emergent = emergent and det_code.split("-")[1] in ("D", "E")

        unit_responses = []
        r_resp, r_clear, _ = build_unit_response(
            rng,
            roster,
            rescue_unit,
            dist_for(rescue_unit, dist_map),
            call_create,
            emergent=emergent,
            on_scene_secs=on_scene_secs,
            transport_hospital=hospital,
            transport_emergent=trans_emergent,
            is_overnight=is_overnight,
        )
        unit_responses.append(r_resp)
        clear_times = [r_clear]

        if engine_unit != rescue_unit and (needs_engine or rng.random() < 0.30):
            e_resp, e_clear, _ = build_unit_response(
                rng,
                roster,
                engine_unit,
                dist_for(engine_unit, dist_map),
                call_create,
                emergent=emergent,
                on_scene_secs=min(on_scene_secs, rng.randint(480, 1080)),
                is_overnight=is_overnight,
                dispatch_delay_offset=rng.randint(0, 6),
            )
            unit_responses.append(e_resp)
            clear_times.append(e_clear)

        if inc_type == "MEDICAL||ILLNESS||CARDIAC_ARREST":
            cmd = roster.nearest_of(roster.command_units, dist_map)
            if cmd:
                bc_resp, bc_clear, _ = build_unit_response(
                    rng,
                    roster,
                    cmd,
                    dist_for(cmd, dist_map),
                    call_create,
                    emergent=True,
                    on_scene_secs=rng.randint(900, 1600),
                    is_overnight=is_overnight,
                    dispatch_delay_offset=rng.randint(5, 15),
                )
                unit_responses.append(bc_resp)
                clear_times.append(bc_clear)

        actions = ["EMERGENCY_MEDICAL_CARE||PATIENT_ASSESSMENT"]
        if care_eval == "PATIENT_EVALUATED_CARE_PROVIDED":
            actions.append(
                "EMERGENCY_MEDICAL_CARE||PROVIDE_ADVANCED_LIFE_SUPPORT"
                if emergent
                else "EMERGENCY_MEDICAL_CARE||PROVIDE_BASIC_LIFE_SUPPORT"
            )
        if hospital:
            actions.append("EMERGENCY_MEDICAL_CARE||PROVIDE_TRANSPORT")

        extra_modules["medical_details"] = [
            {
                "patient_care_evaluation": care_eval,
                "patient_status": pat_status,
                "transport_disposition": trans_disp,
                "patient_care_report_id": f"EPCR-{year_str}-{seq_num:05d}",
            }
        ]
        outcome_narrative = (
            f"{rescue_unit} evaluated patient ({det_code}); transported to {hospital}."
            if hospital
            else f"{rescue_unit} evaluated patient ({det_code}); {trans_disp.lower().replace('_', ' ')}."
        )

    elif category == "FIRE":
        inc_type, _w, cad_code, fire_kind = weighted_choice(
            rng, FIRE_SUBTYPES, [x[1] for x in FIRE_SUBTYPES]
        )
        addr = pick_address(rng, pools, category=category, subtype=inc_type)
        st_order = addr["station_order"]
        dist_map = dict(st_order)

        unit_responses = []
        clear_times = []
        on_scene_times = []

        if fire_kind == "structure":
            is_confined = inc_type == "FIRE||STRUCTURE_FIRE||CONFINED_COOKING_APPLIANCE_FIRE"
            is_major = inc_type == "FIRE||STRUCTURE_FIRE||STRUCTURAL_INVOLVEMENT_FIRE"

            assigned: list[str] = []
            used: set[str] = set()

            def add_unit(u: str | None) -> None:
                if u and u not in used:
                    assigned.append(u)
                    used.add(u)

            add_unit(roster.engine_for(st_order))
            add_unit(roster.rescue_for(st_order, exclude=used))
            add_unit(roster.nearest_of(roster.command_units, dist_map, exclude=used))
            add_unit(roster.nearest_of(roster.ladder_units, dist_map, exclude=used))
            if not is_confined:
                add_unit(roster.engine_for(st_order, exclude=used))
                if len(assigned) < 5:
                    add_unit(roster.engine_for(st_order, exclude=used))
                if is_major and roster.reserve_engines and rng.random() < 0.20:
                    add_unit(roster.nearest_of(roster.reserve_engines, dist_map, exclude=used))

            base_scene_secs = (
                rng.randint(3600, 7200)
                if is_major
                else (rng.randint(1200, 2400) if is_confined else rng.randint(2100, 4200))
            )

            for idx, ucode in enumerate(assigned):
                dur = max(900, int(base_scene_secs * rng.uniform(0.75, 1.05)))
                u_resp, u_clear, u_scene = build_unit_response(
                    rng,
                    roster,
                    ucode,
                    dist_for(ucode, dist_map),
                    call_create,
                    emergent=True,
                    on_scene_secs=dur,
                    is_overnight=is_overnight,
                    dispatch_delay_offset=idx * rng.randint(2, 6),
                )
                unit_responses.append(u_resp)
                clear_times.append(u_clear)
                if u_scene:
                    on_scene_times.append(u_scene)

            first_on_scene = min(on_scene_times)
            sizeup_dt = first_on_scene + timedelta(seconds=rng.randint(45, 120))
            cmd_dt = sizeup_dt + timedelta(seconds=rng.randint(15, 60))
            water_dt = cmd_dt + timedelta(seconds=rng.randint(60, 210))
            srch_b = water_dt + timedelta(seconds=rng.randint(30, 120))
            srch_c = srch_b + timedelta(seconds=rng.randint(180, 480))
            kd_dt = water_dt + timedelta(
                seconds=rng.randint(240, 900) if not is_confined else rng.randint(90, 240)
            )
            uc_dt = kd_dt + timedelta(seconds=rng.randint(180, 600))
            tactic_timestamps = {
                "completed_sizeup": fmt_dt(sizeup_dt),
                "command_established": fmt_dt(cmd_dt),
                "water_on_fire": fmt_dt(water_dt),
                "primary_search_begin": fmt_dt(srch_b),
                "primary_search_complete": fmt_dt(srch_c),
                "fire_knocked_down": fmt_dt(kd_dt),
                "fire_under_control": fmt_dt(uc_dt),
            }

            if is_confined:
                room = "KITCHEN"
                cause = "COOKING"
                arrival_cond = rng.choice(["SMOKE_SHOWING", "FIRE_OUT_UPON_ARRIVAL", "NO_SMOKE_FIRE_SHOWING"])
                dmg = rng.choice(["NO_DAMAGE", "MINOR_DAMAGE"])
                appliances = [rng.choice(["FIRE_EXTINGUISHER", "SMALL_DIAMETER_FIRE_HOSE", "NONE"])]
                water_sup = "TANK_WATER" if appliances != ["NONE"] else "NONE"
                inv_need = "NO"
                inv_types = ["NONE"]
            elif inc_type == "FIRE||STRUCTURE_FIRE||CHIMNEY_FIRE":
                room = "LIVING_SPACE"
                cause = "OPERATING_EQUIPMENT"
                arrival_cond = "SMOKE_SHOWING"
                dmg = "MINOR_DAMAGE"
                appliances = ["FIRE_EXTINGUISHER"]
                water_sup = "TANK_WATER"
                inv_need = "NO"
                inv_types = ["INVESTIGATED_ON_SCENE_RESOURCE"]
            else:
                room = rng.choice(["KITCHEN", "BEDROOM", "LIVING_SPACE", "GARAGE", "BASEMENT", "UTILITY_ROOM", "ATTIC"])
                cause = rng.choices(
                    ["COOKING", "ELECTRICAL", "SMOKING_MATERIALS_ILLICIT_DRUGS", "OPEN_FLAME", "OPERATING_EQUIPMENT", "BATTERY_POWER_STORAGE", "UNABLE_TO_BE_DETERMINED"],
                    weights=[0.28, 0.22, 0.14, 0.10, 0.10, 0.06, 0.10],
                    k=1,
                )[0]
                arrival_cond = "STRUCTURE_INVOLVED" if is_major else rng.choice(["SMOKE_FIRE_SHOWING", "SMOKE_SHOWING"])
                dmg = rng.choice(["MAJOR_DAMAGE", "MODERATE_DAMAGE"]) if is_major else rng.choice(["MINOR_DAMAGE", "MODERATE_DAMAGE"])
                appliances = ["SMALL_DIAMETER_FIRE_HOSE", "MEDIUM_DIAMETER_FIRE_HOSE"] if is_major else ["SMALL_DIAMETER_FIRE_HOSE"]
                water_sup = rng.choice(["HYDRANT_LESS_500", "HYDRANT_GREATER_500"])
                inv_need = "YES" if is_major or cause == "UNABLE_TO_BE_DETERMINED" else "NO_CAUSE_OBVIOUS"
                inv_types = ["INVESTIGATED_BY_FIRE_AND_EXPLOSION_INVESTIGATOR"] if inv_need == "YES" else ["INVESTIGATED_ON_SCENE_RESOURCE"]
                if dmg in ("MODERATE_DAMAGE", "MAJOR_DAMAGE") and addr["category"] == "residential":
                    displacement_count = rng.randint(1, 5)

            extra_modules["fire_detail"] = {
                "location_detail": {
                    "type": "STRUCTURE",
                    "progression_evident": is_major,
                    "floor_of_origin": rng.choice([1, 1, 1, 2, -1]) if not is_confined else 1,
                    "arrival_condition": arrival_cond,
                    "damage_type": dmg,
                    "room_of_origin_type": room,
                    "cause": cause,
                },
                "water_supply": water_sup,
                "investigation_needed": inv_need,
                "investigation_types": inv_types,
                "suppression_appliances": appliances,
            }
            extra_modules.update(build_alarm_and_suppression_modules(rng, addr, is_confined))
            actions = [
                "COMMAND_AND_CONTROL||ESTABLISH_INCIDENT_COMMAND",
                "SUPPRESSION||STRUCTURAL_FIRE_SUPPRESSION||INTERIOR",
                "VENTILATION||POSITIVE_PRESSURE||POST_SUPPRESSION",
                "SALVAGE_AND_OVERHAUL",
            ]
            outcome_narrative = f"Structure fire ({cause.lower().replace('_', ' ')}) in {room.lower().replace('_', ' ')}; extinguished by {', '.join(assigned[:2])}."
        else:
            people_present = False
            first_eng = roster.engine_for(st_order)
            assigned = [first_eng]
            if inc_type == "FIRE||TRANSPORTATION_FIRE||VEHICLE_FIRE_PASSENGER" and rng.random() < 0.35:
                r = roster.rescue_for(st_order, exclude={first_eng})
                if r not in assigned:
                    assigned.append(r)

            for idx, ucode in enumerate(assigned):
                u_resp, u_clear, _ = build_unit_response(
                    rng,
                    roster,
                    ucode,
                    dist_for(ucode, dist_map),
                    call_create,
                    emergent=True,
                    on_scene_secs=rng.randint(900, 2400),
                    is_overnight=is_overnight,
                    dispatch_delay_offset=idx * 4,
                )
                unit_responses.append(u_resp)
                clear_times.append(u_clear)

            out_cause = (
                "EQUIPMENT_VEHICLE_USE"
                if "VEHICLE" in inc_type
                else rng.choice(["DEBRIS_OPEN_BURNING", "SMOKING_MATERIALS_ILLICIT_DRUGS", "UNABLE_TO_BE_DETERMINED", "INCENDIARY"])
            )
            loc_det: dict = {
                "type": "OUTSIDE",
                "cause": out_cause,
                "violated_local_ordinance": out_cause == "DEBRIS_OPEN_BURNING",
            }
            if "VEGETATION" in inc_type:
                loc_det["acres_burned"] = round(rng.uniform(0.05, 1.25), 2)

            extra_modules["fire_detail"] = {
                "location_detail": loc_det,
                "water_supply": "TANK_WATER",
                "investigation_needed": "NO",
                "investigation_types": ["NONE"],
                "suppression_appliances": [rng.choice(["BOOSTER_FIRE_HOSE", "SMALL_DIAMETER_FIRE_HOSE"])],
            }
            actions = ["SUPPRESSION||OUTSIDE_FIRE_SUPPRESSION||FIRE_CONTROL_EXTINGUISHMENT"]
            outcome_narrative = f"Outside/vehicle fire extinguished using tank water by {assigned[0]}."

    elif category == "HAZSIT":
        inc_type, _w, cad_code, has_chem = weighted_choice(
            rng, HAZSIT_SUBTYPES, [x[1] for x in HAZSIT_SUBTYPES]
        )
        addr = pick_address(rng, pools, category=category, subtype=inc_type)
        st_order = addr["station_order"]
        dist_map = dict(st_order)

        is_major_hazmat = inc_type in (
            "HAZSIT||HAZARDOUS_MATERIALS||HAZMAT_RELEASE_FACILITY",
            "HAZSIT||HAZARDOUS_MATERIALS||HAZMAT_RELEASE_TRANSPORT",
        )
        assigned = []
        used = set()
        for u in [roster.engine_for(st_order)]:
            assigned.append(u)
            used.add(u)
        if is_major_hazmat:
            for cand in (
                roster.nearest_of(roster.hazmat_units, dist_map, exclude=used),
                roster.nearest_of(roster.command_units, dist_map, exclude=used),
                roster.rescue_for(st_order, exclude=used),
            ):
                if cand and cand not in used:
                    assigned.append(cand)
                    used.add(cand)
        elif inc_type == "HAZSIT||HAZARDOUS_MATERIALS||GAS_LEAK_ODOR" and rng.random() < 0.45:
            for cand in (
                roster.nearest_of(roster.ladder_units, dist_map, exclude=used),
                roster.nearest_of(roster.command_units, dist_map, exclude=used),
            ):
                if cand and cand not in used:
                    assigned.append(cand)
                    used.add(cand)

        unit_responses = []
        clear_times = []
        base_dur = rng.randint(2400, 5400) if is_major_hazmat else rng.randint(900, 2400)
        for idx, ucode in enumerate(assigned):
            u_resp, u_clear, _ = build_unit_response(
                rng,
                roster,
                ucode,
                dist_for(ucode, dist_map),
                call_create,
                emergent=True,
                on_scene_secs=int(base_dur * rng.uniform(0.8, 1.05)),
                is_overnight=is_overnight,
                dispatch_delay_offset=idx * 4,
            )
            unit_responses.append(u_resp)
            clear_times.append(u_clear)

        haz_detail: dict = {
            "evacuated": rng.randint(4, 30) if is_major_hazmat else (rng.randint(1, 5) if "GAS_LEAK" in inc_type or "CARBON_MONOXIDE" in inc_type else 0),
            "disposition": rng.choice(["RELEASED_TO_PRIVATE_AGENCY", "COMPLETED_FIRE_SERVICE_ONLY", "RELEASED_TO_PROPERTY_OWNER"]),
        }
        if has_chem:
            if "GAS_LEAK" in inc_type:
                haz_detail["chemicals"] = [
                    {
                        "name": "Natural Gas (Methane)",
                        "release_occurred": True,
                        "dot_class": "GASES",
                        "release": {
                            "physical_state": "GAS",
                            "released_into": "AIR",
                            "cause": "CONTAINER_CONTAINMENT_FAILURE",
                        },
                    }
                ]
            elif "CARBON_MONOXIDE" in inc_type:
                haz_detail["chemicals"] = [
                    {
                        "name": "Carbon Monoxide",
                        "release_occurred": True,
                        "dot_class": "GASES",
                        "release": {
                            "physical_state": "GAS",
                            "released_into": "AIR",
                            "cause": "UNINTENTIONAL",
                        },
                    }
                ]
            elif "FUEL_SPILL" in inc_type:
                haz_detail["chemicals"] = [
                    {
                        "name": rng.choice(["Gasoline", "Diesel Fuel"]),
                        "release_occurred": True,
                        "dot_class": "FLAMMABLE_LIQUIDS",
                        "release": {
                            "estimated_amount": round(rng.uniform(2.0, 25.0), 1),
                            "unit_of_measurement": "LIQUID_GALLON",
                            "physical_state": "LIQUID",
                            "released_into": "GROUND",
                            "cause": "UNINTENTIONAL",
                        },
                    }
                ]
            else:
                haz_detail["chemicals"] = [
                    {
                        "name": rng.choice(["Sodium Hypochlorite", "Hydrochloric Acid", "Propane", "Anhydrous Ammonia"]),
                        "release_occurred": True,
                        "dot_class": rng.choice(["CORROSIVES", "GASES", "FLAMMABLE_LIQUIDS"]),
                        "release": {
                            "estimated_amount": round(rng.uniform(5.0, 60.0), 1),
                            "unit_of_measurement": "LIQUID_GALLON",
                            "physical_state": "LIQUID",
                            "released_into": "GROUND",
                            "cause": "CONTAINER_CONTAINMENT_FAILURE",
                        },
                    }
                ]

        extra_modules["hazsit_detail"] = haz_detail
        actions = [
            "HAZARDOUS_SITUATION_MITIGATION||ATMOSPHERIC_MONITORING_INTERIOR"
            if ("GAS_LEAK" in inc_type or "CARBON_MONOXIDE" in inc_type)
            else "HAZARDOUS_SITUATION_MITIGATION||REMOVE_HAZARD"
        ]
        if is_major_hazmat:
            actions.append("HAZARDOUS_SITUATION_MITIGATION||SPILL_CONTROL")
        outcome_narrative = f"Hazardous situation mitigated by {', '.join(assigned)}; scene turned over safely."

    elif category == "RESCUE":
        inc_type, _w, cad_code = weighted_choice(
            rng, RESCUE_SUBTYPES, [x[1] for x in RESCUE_SUBTYPES]
        )
        addr = pick_address(rng, pools, category=category, subtype=inc_type)
        st_order = addr["station_order"]
        dist_map = dict(st_order)

        is_water = inc_type.startswith("RESCUE||WATER||")
        is_mva = inc_type == "RESCUE||TRANSPORTATION||MOTOR_VEHICLE_EXTRICATION_ENTRAPPED"
        if is_mva and rng.random() < 0.30:
            auto_crash = True

        assigned = []
        used = set()

        def add_r_unit(u: str | None) -> None:
            if u and u not in used:
                assigned.append(u)
                used.add(u)

        if is_water:
            water_u = roster.nearest_of(roster.water_units, dist_map)
            if water_u:
                wst = roster.units[water_u]["station"]
                add_r_unit(roster.primary_engine.get(wst) or roster.engine_for(st_order))
                add_r_unit(water_u)
                add_r_unit(roster.primary_rescue.get(wst) or roster.rescue_for(st_order, exclude=used))
            else:
                add_r_unit(roster.engine_for(st_order))
                add_r_unit(roster.rescue_for(st_order, exclude=used))
            add_r_unit(roster.nearest_of(roster.command_units, dist_map, exclude=used))
        elif is_mva:
            add_r_unit(roster.engine_for(st_order))
            add_r_unit(roster.rescue_for(st_order, exclude=used))
            add_r_unit(roster.nearest_of(roster.command_units, dist_map, exclude=used))
            add_r_unit(roster.nearest_of(roster.ladder_units, dist_map, exclude=used))
        else:
            add_r_unit(roster.engine_for(st_order))
            add_r_unit(roster.nearest_of(roster.ladder_units, dist_map, exclude=used))

        unit_responses = []
        clear_times = []
        on_scene_times = []
        base_dur = rng.randint(1500, 3600) if (is_mva or is_water) else rng.randint(900, 1800)
        for idx, ucode in enumerate(assigned):
            u_resp, u_clear, u_scene = build_unit_response(
                rng,
                roster,
                ucode,
                dist_for(ucode, dist_map),
                call_create,
                emergent=True,
                on_scene_secs=int(base_dur * rng.uniform(0.8, 1.05)),
                is_overnight=is_overnight,
                dispatch_delay_offset=idx * 4,
            )
            unit_responses.append(u_resp)
            clear_times.append(u_clear)
            if u_scene:
                on_scene_times.append(u_scene)

        if is_mva and on_scene_times:
            first_on = min(on_scene_times)
            tactic_timestamps = {
                "command_established": fmt_dt(first_on + timedelta(seconds=rng.randint(60, 150))),
                "extrication_complete": fmt_dt(first_on + timedelta(seconds=rng.randint(600, 1400))),
            }
            actions = [
                "HAZARDOUS_SITUATION_MITIGATION||VEHICLE_STABILIZATION",
                "HAZARDOUS_SITUATION_MITIGATION||VEHICLE_ELECTRICAL_DISCONNECTION",
                "FORCIBLE_ENTRY",
            ]
        elif is_water:
            actions = ["NON_STRUCTURE_SEARCH||SEARCH_WATERWAY", "PROVIDE_SERVICES||ASSIST_UNINJURED_PERSON"]
        else:
            actions = ["FORCIBLE_ENTRY", "PROVIDE_SERVICES||ASSIST_UNINJURED_PERSON"]

        outcome_narrative = f"Rescue operation completed by {', '.join(assigned)}."

    elif category == "ALARMS":
        inc_type, _w, cad_code = weighted_choice(
            rng, ALARMS_SUBTYPES, [x[1] for x in ALARMS_SUBTYPES]
        )
        addr = pick_address(rng, pools, category=category, subtype=inc_type)
        st_order = addr["station_order"]
        dist_map = dict(st_order)
        auto_alarm = inc_type in (
            "ALARMS||ALARMS_NONMED||FIRE_ALARM",
            "ALARMS||ALARMS_NONMED||CO_ALARM",
            "ALARMS||MEDICAL||MEDICAL_ALARM",
            "ALARMS||FALSE_ALARM||MALFUNCTIONING_ALARM",
        )

        if inc_type == "ALARMS||MEDICAL||MEDICAL_ALARM":
            assigned = [roster.rescue_for(st_order)]
        else:
            first_eng = roster.engine_for(st_order)
            assigned = [first_eng]
            if addr["category"] in ("commercial", "assembly", "healthcare"):
                lad = roster.nearest_of(roster.ladder_units, dist_map, exclude={first_eng})
                if lad:
                    assigned.append(lad)

        unit_responses = []
        clear_times = []
        for idx, ucode in enumerate(assigned):
            u_resp, u_clear, _ = build_unit_response(
                rng,
                roster,
                ucode,
                dist_for(ucode, dist_map),
                call_create,
                emergent=True,
                on_scene_secs=rng.randint(480, 1200),
                is_overnight=is_overnight,
                dispatch_delay_offset=idx * 4,
            )
            unit_responses.append(u_resp)
            clear_times.append(u_clear)

        actions = ["INVESTIGATION", "PROVIDE_SERVICES||RESTORE_RESET_ALARM_SYSTEM"]
        outcome_narrative = f"Alarm investigated by {assigned[0]}; no active emergency found, system reset."

    elif category == "PUBSERV":
        inc_type, _w, cad_code = weighted_choice(
            rng, PUBSERV_SUBTYPES, [x[1] for x in PUBSERV_SUBTYPES]
        )
        addr = pick_address(rng, pools, category=category, subtype=inc_type)
        st_order = addr["station_order"]
        dist_map = dict(st_order)
        emergent = False

        first_eng = roster.engine_for(st_order)
        assigned = [first_eng]
        if inc_type == "PUBSERV||CITIZEN_ASSIST||LIFT_ASSIST" and rng.random() < 0.35:
            r = roster.rescue_for(st_order, exclude={first_eng})
            if r not in assigned:
                assigned.append(r)
        actions = ["PROVIDE_SERVICES||ASSIST_UNINJURED_PERSON"]

        unit_responses = []
        clear_times = []
        for idx, ucode in enumerate(assigned):
            u_resp, u_clear, _ = build_unit_response(
                rng,
                roster,
                ucode,
                dist_for(ucode, dist_map),
                call_create,
                emergent=False,
                on_scene_secs=rng.randint(480, 1320),
                is_overnight=is_overnight,
                dispatch_delay_offset=idx * 4,
            )
            unit_responses.append(u_resp)
            clear_times.append(u_clear)

        outcome_narrative = f"Public service call ({inc_type.split('||')[-1].lower().replace('_', ' ')}) completed by {assigned[0]}."

    else:
        inc_type, _w, cad_code = weighted_choice(
            rng, NOEMERG_LAW_SUBTYPES, [x[1] for x in NOEMERG_LAW_SUBTYPES]
        )
        addr = pick_address(rng, pools, category=category, subtype=inc_type)
        st_order = addr["station_order"]
        dist_map = dict(st_order)
        emergent = inc_type == "LAWENFORCE"

        assigned = [roster.engine_for(st_order)]
        is_cancelled = inc_type == "NOEMERG||CANCELLED"
        if is_cancelled:
            noaction_type = "CANCELLED"
        elif inc_type == "NOEMERG||GOOD_INTENT||NO_INCIDENT_FOUND_LOCATION_ERROR":
            noaction_type = "NO_INCIDENT_FOUND"
        elif inc_type == "LAWENFORCE":
            actions = ["COMMAND_AND_CONTROL||NOTIFY_OTHER_AGENCIES", "PROVIDE_SERVICES||CONTROL_CROWD"]
        else:
            actions = ["INVESTIGATION"]

        unit_responses = []
        clear_times = []
        for ucode in assigned:
            u_resp, u_clear, _ = build_unit_response(
                rng,
                roster,
                ucode,
                dist_for(ucode, dist_map),
                call_create,
                emergent=emergent,
                on_scene_secs=rng.randint(300, 900),
                canceled=is_cancelled,
                is_overnight=is_overnight,
            )
            unit_responses.append(u_resp)
            clear_times.append(u_clear)

        outcome_narrative = (
            f"{assigned[0]} cancelled enroute prior to arrival."
            if is_cancelled
            else f"{assigned[0]} cleared non-emergency / law enforcement support call."
        )

    incident_clear = max(clear_times) + timedelta(seconds=rng.randint(10, 90))
    geo_point = {
        "crs": 4326,
        "geometry": {"type": "Point", "coordinates": [addr["lon"], addr["lat"]]},
    }

    base_payload: dict = {
        "department_neris_id": roster.department_neris_id,
        "incident_number": inc_num,
        "location": addr["location"],
        "point": geo_point,
        "location_use": {
            "use_type": addr["use_type"],
            "in_use": {"in_use": True, "intended": True},
        },
        "people_present": people_present,
        "outcome_narrative": outcome_narrative,
    }
    if displacement_count is not None:
        base_payload["displacement_count"] = displacement_count

    dispatch_payload: dict = {
        "incident_number": inc_num,
        "incident_code": cad_code,
        "automatic_alarm": auto_alarm,
        "automatic_crash_notification": auto_crash,
        "call_arrival": fmt_dt(call_arrival),
        "call_answered": fmt_dt(call_answered),
        "call_create": fmt_dt(call_create),
        "incident_clear": fmt_dt(incident_clear),
        "location": addr["location"],
        "point": geo_point,
        "unit_responses": unit_responses,
    }
    if roster.dispatch_center_id:
        dispatch_payload["center_id"] = roster.dispatch_center_id
    if determinant_code:
        dispatch_payload["determinant_code"] = determinant_code
    if tactic_timestamps:
        dispatch_payload["tactic_timestamps"] = tactic_timestamps

    if noaction_type:
        actions_tactics = {
            "action_noaction": {
                "type": "NOACTION",
                "noaction_type": noaction_type,
            }
        }
    else:
        actions_tactics = {
            "action_noaction": {
                "type": "ACTION",
                "actions": actions or ["INVESTIGATION"],
            }
        }

    payload: dict = {
        "base": base_payload,
        "incident_types": [{"type": inc_type, "primary": True}],
        "actions_tactics": actions_tactics,
        "dispatch": dispatch_payload,
    }
    payload.update(extra_modules)
    return payload


def generate_dataset(
    roster: DepartmentRoster,
    count: int,
    start_d: date,
    end_d: date,
    seed: int,
    output_path: Path,
    config_path: Path,
) -> list[dict]:
    if not JOINED_ADDR_FILE.exists():
        print("Joined address cache missing; running spatial join first...")
        addresses = build_joined_addresses(JOINED_ADDR_FILE, config_path=config_path)
    else:
        with open(JOINED_ADDR_FILE, "r", encoding="utf-8") as f:
            addresses = json.load(f)

    water_sts = roster.water_rescue_stations or {
        roster.units[u]["station"] for u in roster.water_units
    }
    pools = {
        "all": addresses,
        "sfh": [a for a in addresses if a["use_type"] == "RESIDENTIAL||DETACHED_SINGLE_FAMILY_DWELLING"],
        "commercial": [a for a in addresses if a["category"] in ("commercial", "assembly")],
        "healthcare": [a for a in addresses if a["category"] == "healthcare"],
        "industrial_comm": [a for a in addresses if a["category"] in ("industrial", "commercial")],
        "commercial_multi": [
            a
            for a in addresses
            if a["category"] in ("commercial", "assembly", "healthcare") or a["tax_type"] == "A"
        ],
        "water": [a for a in addresses if a["station"] in water_sts] if water_sts else addresses,
    }

    rng = random.Random(seed)
    daily_counts = build_daily_counts(rng, start_d, end_d, count)
    categories = build_category_sequence(rng, count)

    timestamps: list[datetime] = []
    hours = list(range(24))
    for d, n in daily_counts:
        day_ts = []
        for _ in range(n):
            hr = weighted_choice(rng, hours, HOUR_WEIGHTS)
            minute = rng.randint(0, 59)
            second = rng.randint(0, 59)
            dt = datetime(d.year, d.month, d.day, hr, minute, second, tzinfo=roster.tz)
            day_ts.append(dt)
        day_ts.sort()
        timestamps.extend(day_ts)

    incidents: list[dict] = []
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        for seq_num, (ts, cat) in enumerate(zip(timestamps, categories), start=1):
            inc = generate_single_incident(rng, roster, seq_num, ts, cat, pools)
            incidents.append(inc)
            f.write(json.dumps(inc) + "\n")

    day_vols = [n for _, n in daily_counts]
    cat_counts = Counter(inc["incident_types"][0]["type"].split("||")[0] for inc in incidents)
    unit_counts = Counter(
        u["reported_unit_id"] for inc in incidents for u in inc["dispatch"]["unit_responses"]
    )
    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"Generated {len(incidents):,} incidents -> {output_path} ({size_mb:.1f} MB)")
    print(
        f"  Date range:  {start_d} to {end_d} ({len(daily_counts)} days) | "
        f"Daily calls: min={min(day_vols)}, avg={sum(day_vols)/len(day_vols):.1f}, max={max(day_vols)}"
    )
    print(f"  Categories:  {dict(sorted(cat_counts.items()))}")
    print(f"  Unit runs:   {dict(sorted(unit_counts.items()))}")
    return incidents


def validate_local_invariants(incidents: list[dict], valid_unit_ids: set[str] | None = None) -> int:
    """Fast local sanity check across all generated incidents before calling the live API."""
    t0 = time.time()
    seen_nums: set[str] = set()
    failures = 0

    for inc in incidents:
        errs: list[str] = []
        inc_num = inc["base"]["incident_number"]
        if inc_num in seen_nums:
            errs.append("duplicate incident_number")
        seen_nums.add(inc_num)

        disp = inc["dispatch"]
        ca, cans, ccr, iclr = (
            datetime.fromisoformat(disp["call_arrival"]),
            datetime.fromisoformat(disp["call_answered"]),
            datetime.fromisoformat(disp["call_create"]),
            datetime.fromisoformat(disp["incident_clear"]),
        )
        if not (ca <= cans <= ccr <= iclr):
            errs.append("dispatch timestamps out of order")

        for ur in disp["unit_responses"]:
            if valid_unit_ids and ur.get("unit_neris_id") not in valid_unit_ids:
                errs.append(f"unknown unit_neris_id {ur.get('unit_neris_id')}")
            ud = datetime.fromisoformat(ur["dispatch"])
            ue = datetime.fromisoformat(ur["enroute_to_scene"])
            uc = datetime.fromisoformat(ur["unit_clear"])
            if not (ccr <= ud <= ue <= uc <= iclr):
                errs.append(f"unit {ur.get('reported_unit_id')} timestamps out of order")

        inc_type = inc["incident_types"][0]["type"]
        if inc_type.startswith("FIRE||STRUCTURE_FIRE"):
            for mod in ("fire_detail", "smoke_alarm", "fire_alarm", "other_alarm", "fire_suppression"):
                if mod not in inc:
                    errs.append(f"missing required structure fire module {mod}")
            if inc_type == "FIRE||STRUCTURE_FIRE||CONFINED_COOKING_APPLIANCE_FIRE":
                if "cooking_fire_suppression" not in inc:
                    errs.append("missing cooking_fire_suppression")
        if inc_type.startswith("MEDICAL") and "medical_details" not in inc:
            errs.append("missing medical_details")
        if inc_type.startswith("HAZSIT") and "hazsit_detail" not in inc:
            errs.append("missing hazsit_detail")

        if errs:
            failures += 1
            if failures <= 10:
                print(f"  [LOCAL FAIL] {inc_num} ({inc_type}): {'; '.join(errs)}", file=sys.stderr)

    elapsed = time.time() - t0
    print(
        f"Local invariant checks: {len(incidents) - failures:,}/{len(incidents):,} passed "
        f"({failures} failed) in {elapsed:.1f}s"
    )
    return failures


def pick_stratified_sample(incidents: list[dict], sample_size: int) -> list[dict]:
    """Select a stratified sample covering every distinct incident_type present."""
    by_type: dict[str, list[dict]] = defaultdict(list)
    for inc in incidents:
        by_type[inc["incident_types"][0]["type"]].append(inc)

    selected: list[dict] = []
    for t in sorted(by_type):
        selected.append(by_type[t][0])

    if sample_size <= len(selected):
        return selected

    remaining = sample_size - len(selected)
    chosen_ids = {inc["base"]["incident_number"] for inc in selected}
    pool = [inc for inc in incidents if inc["base"]["incident_number"] not in chosen_ids]
    step = max(1, len(pool) // remaining)
    selected.extend(pool[::step][:remaining])
    return selected


def run_api_batch(
    client: NerisClient,
    incidents: list[dict],
    *,
    mode: str,
    workers: int,
    checkpoint_path: Path | None = None,
) -> tuple[int, int]:
    """Run concurrent /validate or /submit requests with token refresh and retries."""
    assert mode in ("validate", "submit")
    token_lock = threading.Lock()
    checkpoint_lock = threading.Lock()

    _ = client.token

    already_done: set[str] = set()
    if mode == "submit" and checkpoint_path and checkpoint_path.exists():
        with open(checkpoint_path, "r", encoding="utf-8") as f:
            already_done = {line.strip().split("\t")[0] for line in f if line.strip()}
        if already_done:
            print(f"Resuming submit: skipping {len(already_done):,} already-submitted incident(s).")

    pending = [inc for inc in incidents if inc["base"]["incident_number"] not in already_done]
    if not pending:
        print("Nothing to process (all incidents already submitted).")
        return 0, 0

    def send_one(inc: dict) -> tuple[str, str, bool, str]:
        inc_num = inc["base"]["incident_number"]
        inc_type = inc["incident_types"][0]["type"]
        for attempt in range(4):
            try:
                resp = (
                    client.validate_incident(inc)
                    if mode == "validate"
                    else client.create_incident(inc)
                )
            except Exception as exc:
                if attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return inc_num, inc_type, False, f"Exception: {exc}"

            if resp.status_code == 401:
                with token_lock:
                    client.authenticate()
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2.0 * (attempt + 1))
                continue

            if resp.ok:
                neris_inc_id = ""
                try:
                    neris_inc_id = resp.json().get("neris_id", "")
                except Exception:
                    pass
                if mode == "submit" and checkpoint_path:
                    with checkpoint_lock:
                        with open(checkpoint_path, "a", encoding="utf-8") as cf:
                            cf.write(f"{inc_num}\t{neris_inc_id}\n")
                return inc_num, inc_type, True, neris_inc_id

            return inc_num, inc_type, False, f"HTTP {resp.status_code}: {resp.text[:350]}"

        return inc_num, inc_type, False, "Exhausted retries"

    ok_count = 0
    fail_count = 0
    t0 = time.time()
    print(f"Starting API {mode} for {len(pending):,} incident(s) with {workers} worker(s)...")

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(send_one, inc) for inc in pending]
        for idx, fut in enumerate(as_completed(futures), start=1):
            inc_num, inc_type, ok, detail = fut.result()
            if ok:
                ok_count += 1
            else:
                fail_count += 1
                if fail_count <= 15:
                    print(f"  [API FAIL] {inc_num} ({inc_type}): {detail}", file=sys.stderr)
            if idx % 250 == 0 or idx == len(pending):
                elapsed = time.time() - t0
                rate = idx / elapsed if elapsed > 0 else 0
                print(
                    f"  Progress: {idx:,}/{len(pending):,} | ok={ok_count:,} fail={fail_count:,} "
                    f"({rate:.1f}/s)"
                )

    return ok_count, fail_count


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        print(f"ERROR: File not found: {path}", file=sys.stderr)
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate, validate (default), and optionally submit synthetic NERIS incidents."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_DEPT_CONFIG,
        help=f"Path to department config JSON (default: {DEFAULT_DEPT_CONFIG}).",
    )
    parser.add_argument("--count", type=int, default=15000, help="Number of incidents (default: 15000).")
    parser.add_argument("--start-date", default="2026-01-01", help="Start date YYYY-MM-DD (default: 2026-01-01).")
    parser.add_argument("--end-date", default="2026-12-03", help="End date YYYY-MM-DD (default: 2026-12-03).")
    parser.add_argument("--seed", type=int, default=2026, help="Random seed (default: 2026).")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help=f"JSONL output path (default: {DEFAULT_OUTPUT}).")
    parser.add_argument("--reuse", action="store_true", help="Load existing JSONL instead of regenerating.")
    parser.add_argument("--skip-local-validate", action="store_true", help="Skip local invariant checks.")
    parser.add_argument(
        "--validate-sample",
        type=int,
        default=100,
        help="Stratified sample count to validate via live API in validate-only mode (default: 100).",
    )
    parser.add_argument(
        "--validate-all",
        action="store_true",
        help="Validate ALL incidents against live POST /incident/{id}/validate.",
    )
    parser.add_argument(
        "--submit",
        action="store_true",
        help="Submit incidents to POST /incident/{id} (validate-only if omitted).",
    )
    parser.add_argument(
        "--allow-non-test",
        action="store_true",
        help="Bypass the safety guard blocking submissions to non-test NERIS endpoints.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Optional cap on number of incidents to submit when using --submit (0 = all).",
    )
    parser.add_argument("--workers", type=int, default=6, help="Concurrent API workers (default: 6).")
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=DEFAULT_CHECKPOINT,
        help=f"Checkpoint log for resumable --submit runs (default: {DEFAULT_CHECKPOINT}).",
    )
    args = parser.parse_args()

    client = NerisClient.from_env()
    if args.submit:
        client.assert_test_environment(allow_non_test=args.allow_non_test)

    valid_unit_ids: set[str] | None = None
    if args.reuse:
        incidents = load_jsonl(args.output)
        print(f"Loaded {len(incidents):,} incidents from {args.output}")
    else:
        dept_cfg = load_department_config(args.config, required=False)
        print(f"Fetching live station/unit roster from NERIS entity {client.entity_id}...")
        entity = client.get_entity()
        roster = DepartmentRoster(entity, dept_cfg)
        valid_unit_ids = {u["neris_id"] for u in roster.units.values()}
        print(
            f"  Discovered {len(roster.units)} in-service unit(s) | "
            f"center_id={roster.dispatch_center_id} | tz={roster.tz}"
        )
        incidents = generate_dataset(
            roster=roster,
            count=args.count,
            start_d=date.fromisoformat(args.start_date),
            end_d=date.fromisoformat(args.end_date),
            seed=args.seed,
            output_path=args.output,
            config_path=args.config,
        )

    if not args.skip_local_validate:
        local_failures = validate_local_invariants(incidents, valid_unit_ids=valid_unit_ids)
        if local_failures > 0:
            print("Aborting before API calls due to local invariant failures.", file=sys.stderr)
            sys.exit(1)

    if args.submit:
        batch = incidents[: args.limit] if args.limit > 0 else incidents
        ok, fail = run_api_batch(
            client,
            batch,
            mode="submit",
            workers=args.workers,
            checkpoint_path=args.checkpoint,
        )
        print(f"\nSubmit complete: ok={ok:,}, failed={fail:,} (checkpoint: {args.checkpoint})")
        if fail:
            sys.exit(1)
    else:
        to_validate = (
            incidents
            if args.validate_all
            else pick_stratified_sample(incidents, args.validate_sample)
        )
        print(
            f"\nValidate-only mode (pass --submit to POST to NERIS): "
            f"testing {len(to_validate):,} incident(s) covering "
            f"{len({i['incident_types'][0]['type'] for i in to_validate})} unique incident subtypes."
        )
        ok, fail = run_api_batch(client, to_validate, mode="validate", workers=args.workers)
        print(f"\nAPI validation complete: ok={ok:,}, failed={fail:,}")
        if fail:
            sys.exit(1)


if __name__ == "__main__":
    main()
