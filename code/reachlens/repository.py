"""Read-only access to the supplied databases, briefs, and request CSVs."""

import csv
from pathlib import Path
import re
import sqlite3
from typing import Any, Sequence

from .models import DatasetError, MarketingRequest, iso_date
from .snapshots import latest_snapshots, qualifying_snapshots

DATABASES = (
    "case_scopes", "ads", "delivery_report", "outcome_reports",
    "secondary_reports", "ad_limits", "ab_tests", "video_segment_metrics",
)


def load_requests(path: str | Path) -> list[MarketingRequest]:
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or []
        missing = set(MarketingRequest.__dataclass_fields__) - set(fields)
        if missing or len(set(fields)) != len(fields):
            raise DatasetError(f"Invalid request CSV header; missing={sorted(missing)}, duplicate_columns={len(set(fields)) != len(fields)}")
        requests = [MarketingRequest.from_row(row) for row in reader]
    if not requests:
        raise DatasetError("Request CSV contains no requests")
    seen: set[str] = set()
    for request in requests:
        if request.case_id in seen:
            raise DatasetError(f"Duplicate case_id: {request.case_id}")
        seen.add(request.case_id)
    return requests  # Preserve actual CSV identifiers and ordering.


class DatasetRepository:
    def __init__(self, dataset: str | Path):
        self.dataset = Path(dataset).resolve()
        self._connections: dict[str, sqlite3.Connection] = {}
        self._briefs: dict[str, tuple[Path, str]] | None = None

    def _query(self, database: str, sql: str, parameters: Sequence[Any] = ()) -> list[dict]:
        if database not in DATABASES:
            raise DatasetError(f"Unknown database: {database}")
        if database not in self._connections:
            path = self.dataset / f"{database}.sqlite"
            if not path.is_file():
                raise DatasetError(f"Missing evidence database: {path}")
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            self._connections[database] = connection
        try:
            return [dict(row) for row in self._connections[database].execute(sql, parameters)]
        except sqlite3.Error as exc:
            raise DatasetError(f"Cannot read {database} evidence: {exc}") from exc

    def close(self) -> None:
        for connection in self._connections.values():
            connection.close()
        self._connections.clear()

    def __enter__(self) -> "DatasetRepository":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def get_brief(self, campaign_id: str) -> dict:
        if self._briefs is None:
            self._briefs = {}
            for path in sorted((self.dataset / "campaign_briefs").glob("*.md")):
                text = path.read_text(encoding="utf-8")
                match = re.search(r"\*\*Campaign ID\*\*\s+`(campaign_\d+)`", text)
                if match:
                    if match[1] in self._briefs:
                        raise DatasetError(f"Duplicate brief for {match[1]}")
                    self._briefs[match[1]] = path, text
        if campaign_id not in self._briefs:
            raise DatasetError(f"No campaign brief for {campaign_id}")
        path, text = self._briefs[campaign_id]
        return {"campaign_id": campaign_id, "source_id": path.relative_to(self.dataset).as_posix(), "text": text}

    def get_scopes(self, case_id: str) -> list[dict]:
        return self._query("case_scopes", "SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", (case_id,))

    def get_ads(self, campaign_id: str) -> list[dict]:
        return self._query("ads", "SELECT * FROM ads WHERE campaign_id=? ORDER BY ad_id", (campaign_id,))

    def media_paths(self, ad: dict) -> list[Path]:
        result = []
        for relative in (ad.get("media_path") or "").splitlines():
            if not relative.strip():
                continue
            path = (self.dataset / relative.strip()).resolve()
            if not path.is_relative_to(self.dataset):
                raise DatasetError(f"Media path escapes dataset: {relative}")
            if not path.is_file():
                raise DatasetError(f"Missing media: {relative}")
            result.append(path)
        return result

    def get_deliveries(self, scope_ids: Sequence[str], as_of: str) -> list[dict]:
        return self._by_ids("delivery_report", "scope_id", scope_ids, "delivery_date", as_of)

    def _by_ids(self, database: str, key: str, ids: Sequence[str], date_field: str, as_of: str) -> list[dict]:
        iso_date(as_of)
        # Identifiers are internal constants; values are always parameters.
        result = []
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            marks = ",".join("?" for _ in chunk)
            result.extend(self._query(database,
                f"SELECT * FROM {database} WHERE {key} IN ({marks}) AND {date_field}<=? ORDER BY {key},{date_field}",
                (*chunk, as_of)))
        return result

    def get_outcomes(self, delivery_ids: Sequence[str], as_of: str) -> list[dict]:
        return self._by_ids("outcome_reports", "delivery_id", delivery_ids, "reported_on", as_of)

    def get_secondary_reports(self, delivery_ids: Sequence[str], as_of: str) -> list[dict]:
        return self._by_ids("secondary_reports", "delivery_id", delivery_ids, "reported_on", as_of)

    def get_ad_limits(self, scope_ids: Sequence[str], as_of: str) -> list[dict]:
        rows = self._by_ids("ad_limits", "scope_id", scope_ids, "reported_on", as_of)
        return latest_snapshots(rows, ("scope_id", "ad_id"), as_of, effective_field="effective_on")

    def get_video_segments(self, delivery_ids: Sequence[str], as_of: str) -> list[dict]:
        rows = self._by_ids("video_segment_metrics", "delivery_id", delivery_ids, "reported_on", as_of)
        return latest_snapshots(rows, ("delivery_id", "segment_start_ms", "segment_end_ms"), as_of)

    def get_comparisons(self, delivery_ids: Sequence[str], as_of: str) -> list[dict]:
        relevant = self._by_ids("ab_tests", "delivery_id", delivery_ids, "reported_on", as_of)
        ids = sorted({row["comparison_id"] for row in relevant})
        return self._by_ids("ab_tests", "comparison_id", ids, "reported_on", as_of)

    def comparison_deliveries(self, ids: Sequence[str], as_of: str) -> list[dict]:
        return self._by_ids("delivery_report", "delivery_id", ids, "delivery_date", as_of)

    def reference_delivery(self, request, ad_ids, delivery_id=None):
        """A named extract or a standalone peer cohort, never another scored case."""
        rows = (self.comparison_deliveries([delivery_id], request.as_of) if delivery_id
                else self._by_ids("delivery_report", "ad_id", ad_ids, "delivery_date", request.as_of))
        for row in sorted(rows, key=lambda x: x["delivery_date"], reverse=True):
            if row["ad_id"] not in ad_ids:
                continue
            scopes = self._query("case_scopes", "SELECT * FROM case_scopes WHERE scope_id=?",
                                 (row["scope_id"],))
            if scopes and scopes[0]["case_id"] in (None, request.case_id):
                return row, scopes[0]
        return None

    def case_evidence(self, request: MarketingRequest) -> dict:
        scopes = self.get_scopes(request.case_id)
        if not scopes:
            raise DatasetError(f"No scopes for case {request.case_id}")
        scope_ids = [row["scope_id"] for row in scopes]
        deliveries = self.get_deliveries(scope_ids, request.as_of)
        delivery_ids = [row["delivery_id"] for row in deliveries]
        ads = self.get_ads(request.campaign_id)
        ad_ids = {row["ad_id"] for row in ads}
        # Foreign campaign IDs must never leak into metrics or budget decisions.
        foreign = {row["ad_id"] for row in deliveries} - ad_ids
        if foreign:
            raise DatasetError(f"Case deliveries reference ads outside campaign {request.campaign_id}: {sorted(foreign)}")
        outcomes, rejected = qualifying_snapshots(self.get_outcomes(delivery_ids, request.as_of), request.success_event, request.as_of)
        secondary = latest_snapshots(self.get_secondary_reports(delivery_ids, request.as_of), ("delivery_id", "metric"), request.as_of)
        return {
            "brief": self.get_brief(request.campaign_id), "scopes": scopes, "ads": ads,
            "deliveries": deliveries, "outcomes": outcomes, "secondary": secondary,
            "limits": self.get_ad_limits(scope_ids, request.as_of),
            "segments": self.get_video_segments(delivery_ids, request.as_of),
            "comparisons": self.get_comparisons(delivery_ids, request.as_of),
            "rejected_reports": rejected,
        }
