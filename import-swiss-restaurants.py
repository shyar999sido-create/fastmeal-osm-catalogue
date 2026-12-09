#!/usr/bin/env python3
"""Build an attributed catalogue from a complete Geofabrik Switzerland PBF."""
import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
import re
import unicodedata

import osmium

CANTONS = set("AG AI AR BE BL BS FR GE GL GR JU LU NE NW OW SG SH SO SZ TG TI UR VD VS ZG ZH".split())
TYPES = {"restaurant", "fast_food", "cafe", "food_court"}


def clean(value, limit=150):
    return " ".join((value or "").split())[:limit]


def inside_ring(x, y, ring):
    inside = False
    for (ax, ay), (bx, by) in zip(ring, ring[1:]):
        if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
            inside = not inside
    return inside


def inside_polygon(x, y, polygon):
    return inside_ring(x, y, polygon[0]) and not any(inside_ring(x, y, ring) for ring in polygon[1:])


def venue(tags, object_id, x, y):
    name = clean(tags.get("name"))
    if not name:
        return None
    street = clean(tags.get("addr:street") or tags.get("addr:place"))
    number = clean(tags.get("addr:housenumber"), 24)
    website = clean(tags.get("contact:website") or tags.get("website"), 200)
    return {
        "id": object_id, "name": name, "type": tags["amenity"],
        "longitude": round(x, 6), "latitude": round(y, 6),
        "city": clean(tags.get("addr:city") or tags.get("addr:place")),
        "address": f"{street} {number}".strip() if street else "",
        "postcode": clean(tags.get("addr:postcode"), 12),
        "website": website if re.match(r"^https?://", website, re.I) else "",
        "openingHours": clean(tags.get("opening_hours"), 220),
    }


def import_catalogue(source):
    factory = osmium.geom.GeoJSONFactory()
    candidates = [
        *(("ISO3166-2", "CH-" + code) for code in sorted(CANTONS)),
        *(("amenity", category) for category in sorted(TYPES)),
    ]
    scanner = osmium.FileProcessor(str(source)).with_areas(osmium.filter.TagFilter(*candidates))
    scanner.with_filter(osmium.filter.EntityFilter(osmium.osm.NODE | osmium.osm.AREA))
    scanner.with_filter(osmium.filter.TagFilter(*candidates))
    boundaries = defaultdict(list)
    venues = []
    for obj in scanner:
        category = obj.tags.get("amenity")
        if obj.is_node():
            if category in TYPES and obj.location.valid():
                row = venue(obj.tags, f"node/{obj.id}", obj.location.lon, obj.location.lat)
                if row:
                    venues.append(row)
            continue
        code = (obj.tags.get("ISO3166-2") or "").removeprefix("CH-")
        canton = code in CANTONS and obj.tags.get("admin_level") == "4"
        if not canton and category not in TYPES:
            continue
        try:
            polygons = json.loads(factory.create_multipolygon(obj))["coordinates"]
        except (RuntimeError, ValueError):
            continue
        if canton:
            for polygon in polygons:
                xs, ys = zip(*polygon[0])
                boundaries[code].append((min(xs), min(ys), max(xs), max(ys), polygon))
            continue
        kind = "way" if obj.from_way() else "relation"
        for polygon in polygons:
            xs, ys = zip(*polygon[0])
            x, y = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
            if inside_polygon(x, y, polygon):
                row = venue(obj.tags, f"{kind}/{obj.orig_id()}", x, y)
                if row:
                    venues.append(row)
                break

    if set(boundaries) != CANTONS:
        raise RuntimeError(f"Kantonsgrenzen unvollständig: {sorted(CANTONS - set(boundaries))}")

    bins = defaultdict(list)
    rows = []
    for row in sorted(venues, key=lambda row: (not row["id"].startswith("node/"), row["id"])):
        x, y = row["longitude"], row["latitude"]
        canton = next((code for code, parts in boundaries.items() if any(
            west <= x <= east and south <= y <= north and inside_polygon(x, y, polygon)
            for west, south, east, north, polygon in parts
        )), None)
        if canton is None:
            continue
        name = unicodedata.normalize("NFKC", row["name"]).casefold()
        gx, gy = int(x * 4000), int(y * 5000)
        nearby = (point for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                  for point in bins[(name, gx + dx, gy + dy)])
        if any(((px - x) * 76000) ** 2 + ((py - y) * 111000) ** 2 <= 15 ** 2 for px, py in nearby):
            continue
        bins[(name, gx, gy)].append((x, y))
        rows.append({**row, "canton": canton})
    return sorted(rows, key=lambda row: (row["canton"], row["name"].casefold(), row["id"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--import-date", required=True)
    parser.add_argument("--snapshot", required=True, help="Source timestamp or Geofabrik snapshot identifier")
    parser.add_argument("--compare", type=Path, help="Create a change summary against an existing catalogue")
    args = parser.parse_args()
    rows = import_catalogue(args.source)
    if not rows:
        raise RuntimeError("Es wurden keine Standorte importiert.")
    summary = Counter(row["canton"] for row in rows)
    data = {
        "source": "© OpenStreetMap contributors, Geofabrik Switzerland",
        "license": "ODbL-1.0",
        "sourceUrl": "https://download.geofabrik.de/europe/switzerland.html",
        "snapshot": args.snapshot,
        "importDate": date.fromisoformat(args.import_date).isoformat(),
        "cantons": {code: summary[code] for code in sorted(CANTONS)},
        "rows": rows,
    }
    if args.compare:
        prior = json.loads(args.compare.read_text(encoding="utf8"))
        old = {row["id"]: row for row in prior["rows"]}
        new = {row["id"]: row for row in rows}
        data["changes"] = {
            "priorSnapshot": prior["snapshot"],
            "newLocations": len(new.keys() - old.keys()),
            "noLongerInSource": len(old.keys() - new.keys()),
            "updatedLocations": sum(old[key] != new[key] for key in old.keys() & new.keys()),
            "addressChanges": sum(
                any(old[key][field] != new[key][field] for field in ("address", "postcode", "city"))
                for key in old.keys() & new.keys()
            ),
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf8")
    temporary.replace(args.output)
    print(len(rows), "Standorte;", len(summary), "Kantone mit Daten;", dict(sorted(summary.items())))


if __name__ == "__main__":
    main()
