"""Read amenity=fuel objects from an OSM extract and normalise them for the catalog.

Pure functions plus one reader; no database and no network, so the rules can be checked on
the small test sample (lab2/tests/data/import-sample.osm) and on a real Geofabrik extract.

Source key: the pair (osm_type, osm_id). node/42 and way/42 are different objects in OSM
and stay different stations here and in the catalog.

What one station becomes (the catalog batch item, catalog.v1.json):
* location   node: its coordinates; way: mean of its distinct node coordinates (the station
             outline is small, so the mean lies inside it). Degrees WGS 84, 7 decimals
             (OSM precision, about 1 cm).
* name       name → brand → "АЗС" (the catalog requires a name; many OSM stations have none).
* brand      brand tag, spaces collapsed, or null. Operator (the company) is not a brand.
* fuel_types fuel:* = yes mapped to petrol / diesel / lpg / cng, sorted, without duplicates.
             Only unsupported fuel:*=yes (e85, electricity, octane …) → rejected as
             "unsupported_fuel_types", never guessed.
             No fuel:* = yes at all (79 % of Romanian stations, romania-261214) and the brand
             is a known full-service chain (CHAIN_FUELS) → ["diesel", "petrol"] minus every
             type the source denies (fuel:diesel=no), counted as fuel_inferred. This is an assumption chosen by the student on 2026-12-15 to keep
             the map usable; LPG and CNG are never assumed. Otherwise rejected as
             "no_fuel_types": the catalog and planner need a fuel type.
* opening_hours  the OSM string with spaces collapsed, or null ("график неизвестен").
* timezone   IANA zone of the region (all of one Geofabrik region is in one zone here).
Relations (multipolygon stations) are counted and rejected as "relation_unsupported".
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

NAME_FALLBACK = "АЗС"
TEXT_MAX = 200
HOURS_MAX = 255
# OSM key after "fuel:" → catalog fuel type. Values other than "yes" (no, unknown, …) do not
# count. e85, biodiesel and similar blends are left out: not every car may use them.
FUEL_KEYS = {
    "octane_80": "petrol", "octane_91": "petrol", "octane_92": "petrol", "octane_95": "petrol",
    "octane_98": "petrol", "octane_100": "petrol", "octane_102": "petrol",
    "e5": "petrol", "e10": "petrol",
    "diesel": "diesel", "HGV_diesel": "diesel", "GTL_diesel": "diesel",
    "lpg": "lpg",
    "cng": "cng",
}
REASONS = ("no_fuel_types", "unsupported_fuel_types", "no_location", "relation_unsupported")
# Full-service chains of the demo region that sell both petrol and diesel at every station.
# Compared in lower case ("LukOil", "SOCAR" match). Only used when fuel:* says nothing.
CHAIN_FUELS = {
    brand: ["diesel", "petrol"]
    for brand in ("petrom", "omv", "rompetrol", "lukoil", "mol", "socar", "gazprom", "oscar",
                  "shell", "aral", "eni")
}


def clean_text(value: str | None, limit: int = TEXT_MAX) -> str | None:
    """Collapse whitespace; empty → None; cut to `limit` characters."""
    if value is None:
        return None
    text = " ".join(value.split())
    return text[:limit] or None


def has_positive_fuel_tag(tags: dict[str, str]) -> bool:
    """Any fuel:*=yes, supported or not (fuel:e85, fuel:electricity, fuel:octane …)."""
    return any(key.startswith("fuel:") and value.strip().lower() == "yes"
               for key, value in tags.items())


def fuel_types(tags: dict[str, str]) -> list[str]:
    found = {FUEL_KEYS[key[5:]] for key, value in tags.items()
             if key.startswith("fuel:") and key[5:] in FUEL_KEYS
             and value.strip().lower() == "yes"}
    return sorted(found)


# An assumed fuel is dropped when the source denies its main grade. Narrow on purpose:
# fuel:HGV_diesel=no (no truck pump) or fuel:octane_98=no say nothing about car diesel or 95.
DENY_KEYS = {"diesel": "fuel:diesel", "petrol": "fuel:octane_95"}


def denied_fuels(tags: dict[str, str]) -> set[str]:
    """Fuel types the source explicitly denies (fuel:diesel=no): never assumed."""
    return {fuel for fuel, key in DENY_KEYS.items()
            if tags.get(key, "").strip().lower() == "no"}


def normalize(osm_type: str, osm_id: int, tags: dict[str, str],
              location: tuple[float, float] | None, tz: str) -> tuple[dict | None, str | None]:
    """One OSM object → (catalog batch item, None | "fuel_inferred") or (None, rejection reason)."""
    if osm_type == "relation":
        return None, "relation_unsupported"
    if location is None:
        return None, "no_location"
    lat, lon = location
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        return None, "no_location"
    brand = clean_text(tags.get("brand"))
    fuels, note = fuel_types(tags), None
    if not fuels and has_positive_fuel_tag(tags):
        # The source lists fuels, just none the catalog knows (E85 only, electricity only,
        # a non-standard fuel:octane). Guessing diesel/petrol here would contradict it
        # (Codex review of cd65676: MOL with only fuel:electricity=yes was found by diesel).
        return None, "unsupported_fuel_types"
    if not fuels and brand and brand.lower() in CHAIN_FUELS:
        # The assumption never overrides the source: LukOil with fuel:diesel=no gets petrol
        # only, and with both denied it is rejected as no_fuel_types (Codex review of 0b919d2).
        denied = denied_fuels(tags)
        fuels = [f for f in CHAIN_FUELS[brand.lower()] if f not in denied]
        note = "fuel_inferred" if fuels else None
    if not fuels:
        return None, "no_fuel_types"
    return {
        "osm_type": osm_type,
        "osm_id": osm_id,
        "name": clean_text(tags.get("name")) or brand or NAME_FALLBACK,
        "brand": brand,
        "location": {"lat": round(lat, 7), "lon": round(lon, 7)},
        "fuel_types": fuels,
        "opening_hours": clean_text(tags.get("opening_hours"), HOURS_MAX),
        "timezone": tz,
    }, note


def way_location(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Mean of the distinct node coordinates of a way (closing node counted once)."""
    distinct = list(dict.fromkeys(points))
    if not distinct:
        return None
    return (sum(p[0] for p in distinct) / len(distinct), sum(p[1] for p in distinct) / len(distinct))


@dataclass
class Extract:
    """Everything the import keeps from one file."""
    stations: list[dict] = field(default_factory=list)      # sorted by (osm_type, osm_id)
    seen: int = 0                                           # amenity=fuel objects in the file
    invalid: dict[str, int] = field(default_factory=dict)  # reason → count
    fuel_inferred: int = 0                                  # fuel types assumed from the brand
    data_timestamp: datetime | None = None                  # osmosis_replication_timestamp
    sequence: str | None = None                             # osmosis_replication_sequence_number


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def read_extract(path: str, tz: str) -> Extract:
    """Two passes over the file:

    1. objects tagged amenity=fuel (TagFilter, inside libosmium): nodes with coordinates,
       ways with their node ids;
    2. every node, keeping the coordinates of only the nodes those ways reference.
    Memory stays proportional to the number of fuel stations, not to the whole region.
    Measured on romania-261214 (335 MB, 41.9 M nodes, 1 CPU, 256 MB limit): pass 1 4 s,
    pass 2 37 s, peak 58 MB. Rejected: osmium.filter.IdFilter in pass 2 (a dense bit set
    over the whole OSM node id range, 1.5 GB) and a node location index (16 bytes per node,
    about 670 MB for Romania).
    Raises RuntimeError (from libosmium) if the file is not a readable OSM file.
    """
    import osmium  # imported here: the API and OpenAPI generation do not need libosmium

    # One decoding thread and a short queue: the default pool buffers many decoded blocks
    # (Romania: 219 MB peak, killed at the 256 MB container limit; with this pool 58 MB and
    # faster: 4.1 s instead of 10.2 s for pass 1 on one CPU, measured 2026-12-15).
    pool = osmium.io.ThreadPool(1, 4)
    fuel_filter = osmium.filter.TagFilter(("amenity", "fuel"))
    nodes: dict[int, tuple[dict, tuple[float, float] | None]] = {}
    ways: dict[int, tuple[dict, list[int]]] = {}
    relations: dict[int, dict] = {}
    processor = osmium.FileProcessor(path, thread_pool=pool).with_filter(fuel_filter)
    header = processor.header
    for obj in processor:
        tags = {t.k: t.v for t in obj.tags}
        if obj.is_node():
            loc = obj.location
            nodes[obj.id] = (tags, (loc.lat, loc.lon) if loc.valid() else None)
        elif obj.is_way():
            ways[obj.id] = (tags, [n.ref for n in obj.nodes])
        elif obj.is_relation():
            relations[obj.id] = tags

    refs = {ref for _, way_refs in ways.values() for ref in way_refs}
    coords: dict[int, tuple[float, float]] = {}
    if refs:
        low, high = min(refs), max(refs)
        for node in osmium.FileProcessor(path, osmium.osm.NODE, thread_pool=pool):
            node_id = node.id
            if low <= node_id <= high and node_id in refs and node.location.valid():
                coords[node_id] = (node.location.lat, node.location.lon)

    out = Extract(data_timestamp=_parse_ts(header.get("osmosis_replication_timestamp")),
                  sequence=header.get("osmosis_replication_sequence_number") or None)
    candidates: list[tuple[str, int, dict, tuple[float, float] | None]] = []
    candidates += [("node", i, tags, loc) for i, (tags, loc) in nodes.items()]
    candidates += [("way", i, tags, way_location([coords[r] for r in way_refs if r in coords]))
                   for i, (tags, way_refs) in ways.items()]
    candidates += [("relation", i, tags, None) for i, tags in relations.items()]
    for osm_type, osm_id, tags, loc in candidates:
        out.seen += 1
        station, reason = normalize(osm_type, osm_id, tags, loc, tz)
        if station:
            out.stations.append(station)
            out.fuel_inferred += reason == "fuel_inferred"
        else:
            out.invalid[reason] = out.invalid.get(reason, 0) + 1
    out.stations.sort(key=lambda s: (s["osm_type"], s["osm_id"]))
    return out
