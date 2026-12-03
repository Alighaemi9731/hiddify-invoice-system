"""Validate Docker Compose ps JSON for all services in the rendered staging config."""
import json
import sys
from pathlib import Path


def unhealthy(expected, rows, healthchecked=()):
    seen = set()
    bad = set()
    for row in rows:
        service = row["Service"]
        seen.add(service)
        health = row.get("Health", "")
        if row.get("State") != "running" or health not in ("", "healthy") or (service in healthchecked and not health):
            bad.add(service)
    return sorted(bad | (set(expected) - seen))


if __name__ == "__main__":
    raw = sys.stdin.read().strip()
    rows = json.loads(raw) if raw.startswith("[") else [json.loads(line) for line in raw.splitlines() if line]
    failures = unhealthy(Path(sys.argv[1]).read_text().splitlines(), rows, sys.argv[2:])
    if failures:
        sys.exit("Unhealthy or missing services: " + ", ".join(failures))
