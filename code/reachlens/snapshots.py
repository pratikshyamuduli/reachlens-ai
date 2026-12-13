"""Temporal selection: replace cumulative snapshots, never add them together."""

from collections import defaultdict
from typing import Any, Iterable

from .models import DatasetError, iso_date


def latest_snapshots(
    records: Iterable[dict[str, Any]], keys: tuple[str, ...], as_of: str,
    *, effective_field: str | None = None,
) -> list[dict[str, Any]]:
    """Select the latest visible version of each logical record.

    Null counts remain authoritative. A promised settlement date is not a result.
    Effective dates take precedence for operational limits; publication must also
    be at/before the cutoff. Equal-time conflicting versions fail explicitly.
    """
    iso_date(as_of)
    groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        published = iso_date(record["reported_on"])
        if published > as_of:
            continue
        if effective_field and iso_date(record[effective_field]) > as_of:
            continue
        groups[tuple(record[key] for key in keys)].append(record)
    selected = []
    for key, versions in sorted(groups.items()):
        def order(record: dict[str, Any]) -> tuple:
            return ((record[effective_field],) if effective_field else ()) + (record["reported_on"],)
        latest_time = max(map(order, versions))
        latest = [r for r in versions if order(r) == latest_time]
        if any(r != latest[0] for r in latest[1:]):
            raise DatasetError(f"Conflicting snapshots at {latest_time}: {key}")
        selected.append(latest[0])
    return selected


def qualifying_snapshots(records: Iterable[dict], event: str, as_of: str) -> tuple[list[dict], list[dict]]:
    """Reject explicitly incompatible measurement series before version selection.

    This deliberately small rule set covers definitions present in the release.
    Unknown free-text definitions are preserved for review, not semantically
    rewritten. Different event names are never treated as synonyms.
    """
    accepted, excluded = [], []
    incompatible = (
        "operational dashboard export.", "dashboard placeholder.",
        "provisional browser-session completions.", "session denominator for this dashboard.",
    )
    for row in records:
        if row["reported_on"] > as_of or row["event"] != event or row["stage"] != "outcome":
            continue
        definition = (row.get("measurement_definition") or "").strip().lower()
        if definition.startswith(incompatible):
            excluded.append({"source_id": row["report_id"], "reason": "incompatible_measurement_definition",
                             "measurement_definition": row["measurement_definition"]})
        else:
            accepted.append(row)
    return latest_snapshots(accepted, ("delivery_id", "event"), as_of), excluded
