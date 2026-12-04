"""Inspect NERIS OpenAPI schemas and endpoint paths from the command line.

Examples:
    python src/inspect_schema.py IncidentPayload
    python src/inspect_schema.py DispatchPayload --refs
    python src/inspect_schema.py --search incident
    python src/inspect_schema.py --paths incident
"""

from __future__ import annotations

import argparse
import json
import sys

try:
    from neris_client import fetch_openapi_spec
except ImportError:
    from src.neris_client import fetch_openapi_spec


def find_refs(obj, found: set[str] | None = None) -> set[str]:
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect NERIS OpenAPI schemas and paths.")
    parser.add_argument("schemas", nargs="*", help="Exact schema name(s) to print.")
    parser.add_argument(
        "--refs",
        action="store_true",
        help="Also print directly referenced component schemas.",
    )
    parser.add_argument(
        "--search",
        metavar="SUBSTR",
        help="List schema names containing SUBSTR (case-insensitive).",
    )
    parser.add_argument(
        "--paths",
        metavar="SUBSTR",
        nargs="?",
        const="",
        help="List OpenAPI paths (optionally filtered by SUBSTR).",
    )
    args = parser.parse_args()

    if not args.schemas and args.search is None and args.paths is None:
        parser.print_help()
        sys.exit(0)

    spec = fetch_openapi_spec()
    schemas = spec.get("components", {}).get("schemas", {})

    if args.paths is not None:
        needle = args.paths.lower()
        print("=== OPENAPI PATHS ===")
        for path, methods in sorted(spec.get("paths", {}).items()):
            if needle in path.lower():
                print(f"  {path}: {list(methods.keys())}")

    if args.search is not None:
        needle = args.search.lower()
        matches = [name for name in sorted(schemas) if needle in name.lower()]
        print(f"=== MATCHING SCHEMAS ({len(matches)}) ===")
        for name in matches:
            print(f"  - {name}")

    for schema_name in args.schemas:
        schema = schemas.get(schema_name)
        if schema is None:
            print(f"ERROR: Schema '{schema_name}' not found.", file=sys.stderr)
            suggestions = [n for n in sorted(schemas) if schema_name.lower() in n.lower()][:10]
            if suggestions:
                print(f"Did you mean: {', '.join(suggestions)}", file=sys.stderr)
            sys.exit(1)

        print(f"=== {schema_name} ===")
        print(json.dumps(schema, indent=2))

        if args.refs:
            for ref_name in sorted(find_refs(schema)):
                print(f"\n=== Referenced Schema: {ref_name} ===")
                print(json.dumps(schemas.get(ref_name, {}), indent=2))


if __name__ == "__main__":
    main()
