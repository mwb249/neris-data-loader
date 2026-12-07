"""Shared NERIS API client, configuration loaders, safety guards, and GeoJSON helpers."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CONFIG_DIR = BASE_DIR / "config"
DEFAULT_DEPT_CONFIG = CONFIG_DIR / "department.json"
DEFAULT_BASE_URL = "https://api-test.neris.fsri.org/v1"
DEFAULT_USER_AGENT = "NerisTestDataLoader/1.0"


def get_user_agent() -> str:
    """Return the custom User-Agent header configured in .env (or a safe default)."""
    load_dotenv(dotenv_path=BASE_DIR / ".env")
    return (os.getenv("NERIS_USER_AGENT") or DEFAULT_USER_AGENT).strip()


def load_config() -> dict[str, str]:
    """Load and validate required NERIS settings from the repo root .env file."""
    load_dotenv(dotenv_path=BASE_DIR / ".env")

    client_id = os.getenv("NERIS_CLIENT_ID")
    client_secret = os.getenv("NERIS_CLIENT_SECRET")
    base_url = os.getenv("NERIS_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    entity_id = os.getenv("NERIS_ENTITY_ID")
    user_agent = (os.getenv("NERIS_USER_AGENT") or DEFAULT_USER_AGENT).strip()

    missing = [
        name
        for name, val in [
            ("NERIS_CLIENT_ID", client_id),
            ("NERIS_CLIENT_SECRET", client_secret),
            ("NERIS_ENTITY_ID", entity_id),
        ]
        if not val
    ]
    if missing:
        print(f"ERROR: Missing required .env variable(s): {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "base_url": base_url,
        "entity_id": entity_id,
        "user_agent": user_agent,
    }


def load_department_config(path: Path | None = None, *, required: bool = True) -> dict[str, Any]:
    """Load department setup & locale settings from config/department.json."""
    cfg_path = path or DEFAULT_DEPT_CONFIG
    if not cfg_path.exists():
        if not required:
            return {}
        example_path = CONFIG_DIR / "department.example.json"
        print(
            f"ERROR: Department config not found: {cfg_path}\n"
            f"Copy {example_path} to {cfg_path} and customize it for your test department.",
            file=sys.stderr,
        )
        sys.exit(1)
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)


def openapi_url_for_base(base_url: str | None = None) -> str:
    """Derive the OpenAPI spec URL from NERIS_BASE_URL."""
    load_dotenv(dotenv_path=BASE_DIR / ".env")
    base = (base_url or os.getenv("NERIS_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
    parsed = urlparse(base)
    return f"{parsed.scheme}://{parsed.netloc}/openapi.json"


def fetch_openapi_spec(timeout: int = 30, base_url: str | None = None) -> dict[str, Any]:
    """Fetch the NERIS OpenAPI JSON specification (no auth required)."""
    url = openapi_url_for_base(base_url)
    resp = requests.get(url, headers={"User-Agent": get_user_agent()}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


class NerisClient:
    """Thin authenticated wrapper around the NERIS REST API."""

    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        entity_id: str,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: int = 30,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.entity_id = entity_id
        self.user_agent = user_agent
        self.timeout = timeout
        self._token: str | None = None

    @classmethod
    def from_env(cls) -> "NerisClient":
        cfg = load_config()
        return cls(
            base_url=cfg["base_url"],
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            entity_id=cfg["entity_id"],
            user_agent=cfg["user_agent"],
        )

    def is_test_environment(self) -> bool:
        """Return True if base_url targets the NERIS test API or a local mock server."""
        host = (urlparse(self.base_url).hostname or "").lower()
        return host in ("api-test.neris.fsri.org", "localhost", "127.0.0.1") or "test" in host

    def assert_test_environment(self, *, allow_non_test: bool = False) -> None:
        """Guard against accidentally writing synthetic test data to production NERIS."""
        if allow_non_test or self.is_test_environment():
            return
        print(
            f"SAFETY BLOCK: Refusing write operation against non-test NERIS URL '{self.base_url}'.\n"
            "Set NERIS_BASE_URL=https://api-test.neris.fsri.org/v1 in .env, or pass "
            "--allow-non-test if you explicitly intend to target this endpoint.",
            file=sys.stderr,
        )
        sys.exit(1)

    @property
    def token(self) -> str:
        if self._token is None:
            self._token = self.authenticate()
        return self._token

    def authenticate(self) -> str:
        """Obtain an OAuth 2.0 access token via client_credentials + HTTP Basic Auth."""
        resp = requests.post(
            f"{self.base_url}/token",
            auth=(self.client_id, self.client_secret),
            headers={
                "User-Agent": self.user_agent,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        self._token = resp.json()["access_token"]
        return self._token

    def headers(self, json_body: bool = False) -> dict[str, str]:
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": self.user_agent,
        }
        if json_body:
            hdrs["Content-Type"] = "application/json"
        return hdrs

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        json_payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> requests.Response:
        url = (
            path_or_url
            if path_or_url.startswith(("http://", "https://"))
            else f"{self.base_url}/{path_or_url.lstrip('/')}"
        )
        return requests.request(
            method,
            url,
            headers=self.headers(json_body=json_payload is not None),
            json=json_payload,
            params=params,
            timeout=self.timeout,
        )

    # --- Entity / Station / Unit helpers ---

    def get_entity(self, entity_id: str | None = None) -> dict[str, Any]:
        eid = entity_id or self.entity_id
        resp = self.request("GET", f"/entity/{eid}")
        resp.raise_for_status()
        return resp.json()

    def patch_entity(self, payload: dict[str, Any], entity_id: str | None = None) -> requests.Response:
        eid = entity_id or self.entity_id
        return self.request("PATCH", f"/entity/{eid}", json_payload=payload)

    def create_station(self, payload: dict[str, Any], entity_id: str | None = None) -> requests.Response:
        eid = entity_id or self.entity_id
        return self.request("POST", f"/entity/{eid}/station", json_payload=payload)

    def patch_station(
        self, station_neris_id: str, payload: dict[str, Any], entity_id: str | None = None
    ) -> requests.Response:
        eid = entity_id or self.entity_id
        return self.request("PATCH", f"/entity/{eid}/station/{station_neris_id}", json_payload=payload)

    def create_unit(
        self, station_neris_id: str, payload: dict[str, Any], entity_id: str | None = None
    ) -> requests.Response:
        eid = entity_id or self.entity_id
        return self.request(
            "POST", f"/entity/{eid}/station/{station_neris_id}/unit", json_payload=payload
        )

    # --- Incident helpers ---

    def validate_incident(
        self, payload: dict[str, Any], entity_id: str | None = None
    ) -> requests.Response:
        eid = entity_id or self.entity_id
        return self.request("POST", f"/incident/{eid}/validate", json_payload=payload)

    def create_incident(
        self, payload: dict[str, Any], entity_id: str | None = None
    ) -> requests.Response:
        eid = entity_id or self.entity_id
        return self.request("POST", f"/incident/{eid}", json_payload=payload)


# --- GeoJSON & Formatting Helpers ---


def load_geojson(path: Path) -> dict[str, Any]:
    if not path.exists():
        print(f"ERROR: File not found: {path}", file=sys.stderr)
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def normalize_zip(zip_val: str | None) -> str | None:
    """Convert space-separated ZIP+4 (e.g. '48038 1789') to hyphenated ('48038-1789')."""
    if not zip_val:
        return None
    return str(zip_val).strip().replace(" ", "-")


def strip_to_2d(coords: list) -> list:
    """Recursively truncate [lon, lat, ...] coordinates to 2D [lon, lat] for NERIS."""
    if not coords:
        return coords
    if isinstance(coords[0], (int, float)):
        return [coords[0], coords[1]]
    return [strip_to_2d(item) for item in coords]


def to_2d_point(geometry: dict[str, Any]) -> dict[str, Any]:
    """Ensure geometry is a 2D GeoJSON Point."""
    if not geometry or geometry.get("type") != "Point":
        raise ValueError(f"Expected Point geometry, got {geometry}")
    return {"type": "Point", "coordinates": strip_to_2d(geometry["coordinates"])}


def to_2d_multipolygon(geometry: dict[str, Any]) -> dict[str, Any]:
    """Ensure geometry is a 2D GeoJSON MultiPolygon."""
    if not geometry or "type" not in geometry or "coordinates" not in geometry:
        raise ValueError("Feature has missing or invalid geometry.")

    geom_type = geometry["type"]
    coords = geometry["coordinates"]
    if geom_type == "Polygon":
        coords = [coords]
    elif geom_type != "MultiPolygon":
        raise ValueError(f"Expected Polygon or MultiPolygon, got {geom_type}")

    return {"type": "MultiPolygon", "coordinates": strip_to_2d(coords)}


def iter_points(coords: list):
    """Yield (lon, lat) pairs from nested GeoJSON coordinate arrays."""
    if not coords:
        return
    if isinstance(coords[0], (int, float)):
        yield coords[0], coords[1]
    else:
        for item in coords:
            yield from iter_points(item)


def compute_bbox(geometry: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """Return (min_lon, min_lat, max_lon, max_lat) for a GeoJSON geometry."""
    pts = list(iter_points(geometry.get("coordinates", [])))
    if not pts:
        return None
    lons = [p[0] for p in pts]
    lats = [p[1] for p in pts]
    return (min(lons), min(lats), max(lons), max(lats))
