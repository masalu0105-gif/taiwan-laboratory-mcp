from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from uuid import uuid4

from .canonical import canonical_json_bytes, sha256_bytes
from .fetch import FetchedArtifact, FetchError
from .importers.nhi import (
    NHI_COLUMNS,
    NHI_PARSER_VERSION,
    NHIImportError,
    NHIParsedRow,
    NHIParseResult,
    parse_nhi_csv,
)
from .nhi_source import (
    fetch_nhi_source,
    nhi_discovery_metadata_sha256,
    nhi_raw_revision_id,
)
from .publish import publish_operational_check

SyncClock = Callable[[], datetime]


class SyncError(ValueError):
    def __init__(self, code: str, stage: str) -> None:
        self.code = code
        self.stage = stage
        super().__init__(f"{stage}: {code}")


def _discovery_with_metadata(
    discovery: dict[str, Any] | None, metadata: FetchedArtifact | None
) -> dict[str, Any] | None:
    if discovery is None and metadata is None:
        return None
    result = dict(discovery or {})
    if metadata is not None:
        result.update(
            {
                "metadata_final_url": metadata.final_url,
                "metadata_sha256": metadata.sha256,
                "metadata_fetched_at": metadata.fetched_at,
            }
        )
    return result


def _utc_now(clock: SyncClock | None) -> datetime:
    value = clock() if clock else datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("sync clock must include a timezone")
    return value.astimezone(timezone.utc).replace(microsecond=0)


def _write_new_file(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _write_immutable_json(path: Path, value: dict[str, Any]) -> None:
    payload = canonical_json_bytes(value)
    if path.exists():
        if path.read_bytes() != payload:
            raise SyncError("IMMUTABLE_REPORT_CONFLICT", "write")
        return
    _write_new_file(path, payload)


def _write_raw_revision(
    data_root: Path,
    *,
    raw_revision_id: str,
    payload: bytes,
    fetched_artifact: FetchedArtifact,
    discovery: dict[str, Any] | None,
    media_type_verified: str,
) -> tuple[str, str]:
    """Keep the fetched bytes and first fetch evidence under the immutable raw revision."""

    if fetched_artifact.sha256 != sha256_bytes(payload):
        raise SyncError("RAW_ARTIFACT_HASH_MISMATCH", "fetch")
    revision_dir = PurePosixPath("raw", "nhi_fee", raw_revision_id)
    artifact_relative = revision_dir / "artifacts" / "source.csv"
    fetch_relative = revision_dir / "fetch.json"
    artifact_path = data_root / artifact_relative
    if artifact_path.exists():
        if artifact_path.read_bytes() != payload:
            raise SyncError("IMMUTABLE_RAW_CONFLICT", "fetch")
    else:
        _write_new_file(artifact_path, payload)
        if sha256_bytes(artifact_path.read_bytes()) != fetched_artifact.sha256:
            raise SyncError("RAW_ARTIFACT_READBACK_MISMATCH", "fetch")
    fetch_path = data_root / fetch_relative
    # The same raw revision can be fetched again later; volatile evidence from later
    # attempts stays in their staged reports and never rewrites the first record.
    if not fetch_path.exists():
        _write_immutable_json(
            fetch_path,
            {
                "fetch_record_schema_version": 1,
                "source_id": "nhi_fee",
                "raw_revision_id": raw_revision_id,
                "discovery": discovery,
                "artifact": {
                    "artifact_id": "nhi-primary-csv",
                    "role": "primary",
                    "data_root_relative_path": str(artifact_relative),
                    "requested_url": fetched_artifact.requested_url,
                    "final_url": fetched_artifact.final_url,
                    "status_code": fetched_artifact.status_code,
                    "headers": fetched_artifact.headers,
                    "redirect_trace": list(fetched_artifact.redirect_trace),
                    "media_type_verified": media_type_verified,
                    "bytes": len(payload),
                    "sha256": fetched_artifact.sha256,
                    "fetched_at": fetched_artifact.fetched_at,
                },
            },
        )
    return str(artifact_relative), str(fetch_relative)


def _attempt_id(source_id: str, payload_sha256: str | None, started_at: datetime) -> str:
    timestamp = started_at.strftime("%Y%m%dT%H%M%SZ")
    return f"{timestamp}-{uuid4().hex}"


def _candidate_build_id(payload_sha256: str) -> str:
    return f"nhi_fee-candidate-build-{payload_sha256}"


def _base_report(
    *,
    attempt_id: str,
    started_at: datetime,
    completed_at: datetime,
    stage: str,
    status: str,
    error_code: str | None,
    payload_sha256: str | None,
    raw_revision_id: str | None,
    candidate_build_id: str | None,
    parsed: NHIParseResult | None,
    report_relative_path: str,
    discovery: dict[str, Any] | None = None,
    fetched_artifact: FetchedArtifact | None = None,
    raw_artifact_relative_path: str | None = None,
    raw_fetch_record_relative_path: str | None = None,
) -> dict[str, Any]:
    row_count = len(parsed.rows) if parsed else 0
    warnings = list(parsed.warnings) if parsed else []
    artifact_hashes = []
    if payload_sha256:
        artifact_hashes.append(
            {
                "artifact_id": "nhi-primary-csv",
                "role": "primary",
                "sha256": payload_sha256,
                "local_artifact_available": raw_artifact_relative_path is not None,
                "data_root_relative_path": raw_artifact_relative_path,
            }
        )
    report = {
        "sync_report_schema_version": 1,
        "attempt_id": attempt_id,
        "source_id": "nhi_fee",
        "stage": stage,
        "started_at": started_at.isoformat().replace("+00:00", "Z"),
        "completed_at": completed_at.isoformat().replace("+00:00", "Z"),
        "status": status,
        "error_code": error_code,
        "raw_revision_id": raw_revision_id,
        "discovery_metadata_sha256": nhi_discovery_metadata_sha256(discovery),
        "build_attempt_id": attempt_id,
        "candidate_curated_build_id": candidate_build_id,
        "candidate_status": "review_pending" if candidate_build_id else "none",
        "subject_digest": None,
        "artifact_hashes": artifact_hashes,
        "raw_fetch_record_data_root_relative_path": raw_fetch_record_relative_path,
        "transform": {
            "parser_version": NHI_PARSER_VERSION,
            "schema_version": "nhi-7-v1",
            "normalization_version": "text-v1",
        },
        "row_counts": {
            "input_rows": row_count,
            "curated_rows": 0,
            "quarantined_rows": 0,
        },
        "header_hash": None,
        "null_rates": {},
        "status_distributions": {},
        "current_drift": None,
        "blocking_errors": [error_code] if error_code else [],
        "warnings": warnings,
        "quarantine_count": 0,
        "golden_qualification": None,
        "report_data_root_relative_path": report_relative_path,
    }
    if discovery is not None:
        report["discovery"] = discovery
    if fetched_artifact is not None:
        report["fetch"] = {
            "requested_url": fetched_artifact.requested_url,
            "final_url": fetched_artifact.final_url,
            "status_code": fetched_artifact.status_code,
            "size_bytes": len(fetched_artifact.payload),
            "sha256": fetched_artifact.sha256,
            "fetched_at": fetched_artifact.fetched_at,
            "headers": fetched_artifact.headers,
            "redirect_trace": list(fetched_artifact.redirect_trace),
        }
    return report


def run_nhi_sync(
    payload: bytes | None,
    data_root: Path,
    *,
    fail_stage: str | None = None,
    clock: SyncClock | None = None,
    initial_error: str | None = None,
    initial_stage: str = "discover",
    discovery: dict[str, Any] | None = None,
    fetched_artifact: FetchedArtifact | None = None,
) -> dict[str, Any]:
    """Run the NHI discover-to-validate path without auto-publish.

    Only bytes fetched from the upstream source are kept as an immutable raw revision;
    caller-supplied offline input has no upstream provenance and stays report-only.
    """

    data_root = Path(data_root)
    if initial_stage not in {"discover", "fetch"}:
        raise ValueError("initial_stage must be discover or fetch")
    started_at = _utc_now(clock)
    payload_sha256 = sha256_bytes(payload) if payload is not None else None
    attempt_id = _attempt_id("nhi_fee", payload_sha256, started_at)
    report_relative = str(PurePosixPath("staged", "nhi_fee", attempt_id, "validation.json"))
    parsed: NHIParseResult | None = None
    media_type_verified = "text/csv"
    if fetched_artifact is not None:
        media_type_verified = (
            fetched_artifact.headers.get("content-type", "text/csv")
            .split(";", 1)[0]
            .strip()
            .lower()
            or "text/csv"
        )
    raw_revision_id = (
        nhi_raw_revision_id(
            payload_sha256=payload_sha256,
            payload_size=len(payload),
            discovery=discovery,
            media_type_verified=media_type_verified,
        )
        if payload_sha256
        else None
    )
    candidate_build_id = _candidate_build_id(payload_sha256) if payload_sha256 else None
    raw_artifact_relative: str | None = None
    raw_fetch_record_relative: str | None = None
    stage = initial_stage
    status = "failed"
    error_code = initial_error
    if error_code is None and fail_stage == "discover":
        error_code = "DISCOVERY_INJECTED_FAILURE"
    if error_code is None and payload is None:
        error_code = "DISCOVERY_INPUT_REQUIRED"
    if error_code is None:
        stage = "fetch"
        if fail_stage == "fetch":
            error_code = "FETCH_INJECTED_FAILURE"
        elif fetched_artifact is not None and raw_revision_id is not None:
            try:
                raw_artifact_relative, raw_fetch_record_relative = _write_raw_revision(
                    data_root,
                    raw_revision_id=raw_revision_id,
                    payload=payload,
                    fetched_artifact=fetched_artifact,
                    discovery=discovery,
                    media_type_verified=media_type_verified,
                )
            except SyncError as exc:
                error_code = exc.code
    if error_code is None:
        stage = "parse"
        if fail_stage == "parse":
            error_code = "PARSE_INJECTED_FAILURE"
        else:
            try:
                parsed = parse_nhi_csv(payload)
            except NHIImportError as exc:
                error_code = exc.code
    if error_code is None:
        stage = "normalize"
        if fail_stage == "normalize":
            error_code = "NORMALIZATION_INJECTED_FAILURE"
    if error_code is None:
        stage = "validate"
        if fail_stage == "validate":
            error_code = "VALIDATION_INJECTED_FAILURE"
        elif parsed is None or not parsed.rows:
            error_code = "ZERO_ROWS"
        else:
            status = "passed"
    completed_at = _utc_now(clock)
    report = _base_report(
        attempt_id=attempt_id,
        started_at=started_at,
        completed_at=completed_at,
        stage=stage,
        status=status,
        error_code=error_code,
        payload_sha256=payload_sha256,
        raw_revision_id=raw_revision_id,
        candidate_build_id=candidate_build_id if status == "passed" else None,
        parsed=parsed,
        report_relative_path=report_relative,
        discovery=discovery,
        fetched_artifact=fetched_artifact,
        raw_artifact_relative_path=raw_artifact_relative,
        raw_fetch_record_relative_path=raw_fetch_record_relative,
    )
    _write_immutable_json(data_root / PurePosixPath(report_relative), report)
    return report


def run_nhi_upstream_sync(
    data_root: Path,
    *,
    expected_publisher_oid: str,
    metadata_url: str | None = None,
    max_metadata_bytes: int = 2 * 1024 * 1024,
    max_csv_bytes: int = 16 * 1024 * 1024,
    timeout_seconds: float = 30.0,
    max_redirects: int = 3,
    opener=None,
    clock: SyncClock | None = None,
) -> dict[str, Any]:
    """Fetch NHI metadata/CSV, keep the raw revision and stop at a candidate report."""

    try:
        fetched = fetch_nhi_source(
            expected_publisher_oid=expected_publisher_oid,
            metadata_url=metadata_url or "https://data.gov.tw/api/v2/rest/dataset/174450",
            max_metadata_bytes=max_metadata_bytes,
            max_csv_bytes=max_csv_bytes,
            timeout_seconds=timeout_seconds,
            max_redirects=max_redirects,
            opener=opener,
            clock=clock,
        )
    except FetchError as exc:
        return run_nhi_sync(
            None,
            data_root,
            clock=clock,
            initial_error=exc.code,
            initial_stage=exc.stage or "fetch",
            discovery=_discovery_with_metadata(exc.discovery, exc.metadata),
        )

    metadata = fetched["metadata"]
    discovery = _discovery_with_metadata(fetched["discovery"], metadata)
    return run_nhi_sync(
        fetched["artifact"].payload,
        data_root,
        clock=clock,
        discovery=discovery,
        fetched_artifact=fetched["artifact"],
    )


_SUMMARY_LIST_LIMIT = 50


def _read_serving_state(data_root: Path) -> dict[str, Any] | None:
    descriptor_path = data_root / "manifests" / "current" / "nhi_fee.json"
    if not descriptor_path.is_file():
        return None
    try:
        descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
        serving_id = descriptor["serving_curated_build_id"]
        if serving_id is None:
            return None
        manifest_path = data_root / PurePosixPath(descriptor["manifest_data_root_relative_path"])
        manifest_bytes = manifest_path.read_bytes()
        if sha256_bytes(manifest_bytes) != descriptor["manifest_sha256"]:
            raise SyncError("CURRENT_POINTER_INTEGRITY", "check")
        artifact = json.loads(manifest_bytes.decode("utf-8"))["artifacts"][0]
        return {
            "descriptor": descriptor,
            "serving_id": serving_id,
            "artifact_sha256": artifact["sha256"],
            "artifact_relative": artifact["data_root_relative_path"],
        }
    except (KeyError, IndexError, OSError, TypeError, UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, SyncError):
            raise
        raise SyncError("CURRENT_POINTER_INTEGRITY", "check") from exc


def _read_hashed_raw(data_root: Path, relative: str, expected_sha256: str) -> bytes:
    payload = (data_root / PurePosixPath(relative)).read_bytes()
    if sha256_bytes(payload) != expected_sha256:
        raise SyncError("RAW_ARTIFACT_READBACK_MISMATCH", "check")
    return payload


def _raw_values(row: Any) -> list[str]:
    return [
        row.code_raw,
        row.points_raw,
        row.effective_start_raw,
        row.effective_end_raw,
        row.name_en_raw,
        row.name_zh_raw,
        row.note_raw,
    ]


def _exceeds_ten_percent(before: int, after: int) -> bool:
    # Integer arithmetic keeps the report canonical-JSON friendly (no floats).
    return abs(after - before) * 10 > before


def _period_snapshot(row: NHIParsedRow) -> dict:
    return {
        "code": row.code_raw,
        "code_normalized": row.code_normalized,
        "effective_start_raw": row.effective_start_raw,
        "effective_end_raw": row.effective_end_raw,
        "points_raw": row.points_raw,
        "source_row_sha256": row.source_row_sha256,
        "raw_fields": dict(zip(NHI_COLUMNS, _raw_values(row))),
    }


def _nhi_upstream_diff(serving_payload: bytes, candidate_payload: bytes) -> dict:
    def index(payload):
        periods = {}
        codes = {}
        for row in parse_nhi_csv(payload).rows:
            # The parser rejects overlapping periods, including identical start dates.
            periods[row.code_normalized, row.effective_start] = row
            codes.setdefault(row.code_normalized, set()).add(row.code_raw)
        return periods, {code: min(raw) for code, raw in codes.items()}

    serving, old_codes = index(serving_payload)
    candidate, new_codes = index(candidate_payload)
    added = sorted(candidate.keys() - serving.keys())
    removed = sorted(serving.keys() - candidate.keys())
    changed_periods = []
    changed_fields = {}
    for key in sorted(serving.keys() & candidate.keys()):
        before, after = serving[key], candidate[key]
        fields = [
            field
            for field, old, new in zip(NHI_COLUMNS, _raw_values(before), _raw_values(after))
            if old != new
        ]
        if fields:
            changed_periods.append(
                {
                    "before": _period_snapshot(before),
                    "after": _period_snapshot(after),
                    "fields": fields,
                }
            )
            changed_fields.setdefault(key[0], set()).update(fields)

    # Keep the original code-level summary useful to readers of older diffs.
    surviving_codes = old_codes.keys() & new_codes.keys()
    for code, _ in added + removed:
        if code in surviving_codes:
            changed_fields.setdefault(code, set()).add("生效起日")

    return {
        "added_codes": sorted(new_codes[k] for k in new_codes.keys() - old_codes.keys()),
        "removed_codes": sorted(old_codes[k] for k in old_codes.keys() - new_codes.keys()),
        "changed": [
            {"code": new_codes[k], "fields": [f for f in NHI_COLUMNS if f in changed_fields[k]]}
            for k in sorted(changed_fields, key=new_codes.__getitem__)
        ],
        "added_periods": [_period_snapshot(candidate[key]) for key in added],
        "removed_periods": [_period_snapshot(serving[key]) for key in removed],
        "changed_periods": changed_periods,
        "row_counts": {"serving": len(serving), "candidate": len(candidate)},
        "unique_code_counts": {"serving": len(old_codes), "candidate": len(new_codes)},
        "review_gate": {
            "row_count_change_exceeds_10_percent": _exceeds_ten_percent(
                len(serving), len(candidate)
            ),
            "unique_code_change_exceeds_10_percent": _exceeds_ten_percent(
                len(old_codes), len(new_codes)
            ),
        },
    }


def _short(value: str, limit: int = 120) -> str:
    text = " ".join((value or "").split())
    if not text:
        return "（空白）"
    return text if len(text) <= limit else text[:limit] + "…"


def _diff_summary_markdown(diff: dict, *, checked_at: str, serving_id: str) -> str:
    gate = diff["review_gate"]
    checked_local = datetime.fromisoformat(checked_at.replace("Z", "+00:00")).astimezone(
        timezone(timedelta(hours=8))
    )
    lines = [
        "# 健保支付標準表：上游有新版",
        "",
        f"- 台北檢查時間 {checked_local:%Y-%m-%d %H:%M:%S}（UTC+08:00）",
        f"- 目前 MCP 服務中的版本：`{serving_id}`",
        f"- 筆數：服務中 {diff['row_counts']['serving']:,} 筆 → 新版 {diff['row_counts']['candidate']:,} 筆",
        f"- 代碼：新增 {len(diff['added_codes'])} 個、刪除 {len(diff['removed_codes'])} 個",
        "- 筆數變動超過 10%：" + ("是" if gate["row_count_change_exceeds_10_percent"] else "否"),
        "- 代碼數變動超過 10%："
        + ("是" if gate["unique_code_change_exceeds_10_percent"] else "否"),
        "",
    ]

    def describe_period(row: dict) -> str:
        return (
            f"- `{row['code']}` {_short(row['raw_fields']['中文項目名稱'], 60)}"
            f"｜{row['effective_start_raw']} 至 {row['effective_end_raw']}｜{row['points_raw']} 點"
        )

    for title, key in (
        ("新增的給付期間", "added_periods"),
        ("刪除的給付期間", "removed_periods"),
        ("內容有改的給付期間", "changed_periods"),
    ):
        entries = diff[key]
        lines.extend([f"## {title}（{len(entries)} 筆）", ""])
        for item in entries[:_SUMMARY_LIST_LIMIT]:
            if key == "changed_periods":
                old, new = item["before"]["raw_fields"], item["after"]["raw_fields"]
                details = "；".join(
                    f"{field}：{_short(old[field])} → {_short(new[field])}"
                    for field in item["fields"]
                )
                lines.append(f"{describe_period(item['after'])}｜{details}")
            else:
                lines.append(describe_period(item))
        if not entries:
            lines.append("（無）")
        if len(entries) > _SUMMARY_LIST_LIMIT:
            lines.append(f"- …另外 {len(entries) - _SUMMARY_LIST_LIMIT} 筆，完整清單見 diff.json")
        lines.append("")
    return "\n".join(lines)


def run_nhi_upstream_check(
    data_root: Path,
    *,
    expected_publisher_oid: str,
    actor: str,
    metadata_url: str | None = None,
    opener=None,
    clock: SyncClock | None = None,
) -> dict[str, Any]:
    """Check upstream once and record the result without switching the serving snapshot.

    Same raw bytes as the serving build record a successful check. Different bytes keep
    serving the approved build, mark a review-pending candidate and write a diff report.
    Failed fetch or validation keeps serving the approved build and marks it stale.
    """

    data_root = Path(data_root)
    serving = _read_serving_state(data_root)
    report = run_nhi_upstream_sync(
        data_root,
        expected_publisher_oid=expected_publisher_oid,
        metadata_url=metadata_url,
        opener=opener,
        clock=clock,
    )
    summary: dict[str, Any] = {
        "result": None,
        "sync_report_data_root_relative_path": report["report_data_root_relative_path"],
        "diff_data_root_relative_path": None,
        "diff_summary_data_root_relative_path": None,
        "candidate_raw_revision_id": None,
        "failed_stage": None if report["status"] == "passed" else report["stage"],
        "error_code": report["error_code"],
        "check_id": None,
        "generation": None,
        "stale": None,
        "stale_reason_codes": None,
    }
    if serving is None:
        summary["result"] = "no_serving_snapshot"
        return summary

    descriptor = serving["descriptor"]
    artifact = report["artifact_hashes"][0] if report["artifact_hashes"] else None
    candidate_id = None
    candidate_status = "none"
    if report["status"] != "passed":
        result = "failed"
        check_result = "failed"
        reasons = ["upstream_verification_failed"]
        if artifact is not None and artifact["sha256"] != serving["artifact_sha256"]:
            candidate_status = "rejected"
            candidate_id = report["raw_revision_id"]
            reasons.append("newer_candidate_rejected")
        seen_sha256 = artifact["sha256"] if artifact else descriptor["latest_seen_artifact_sha256"]
    elif artifact["sha256"] == serving["artifact_sha256"]:
        result = "unchanged"
        check_result = "success"
        reasons = []
        seen_sha256 = artifact["sha256"]
    else:
        result = "changed"
        check_result = "success"
        candidate_status = "review_pending"
        candidate_id = report["raw_revision_id"]
        reasons = ["newer_candidate_pending_review"]
        seen_sha256 = artifact["sha256"]
        serving_payload = _read_hashed_raw(
            data_root, serving["artifact_relative"], serving["artifact_sha256"]
        )
        candidate_payload = _read_hashed_raw(
            data_root, artifact["data_root_relative_path"], artifact["sha256"]
        )
        diff = _nhi_upstream_diff(serving_payload, candidate_payload)
        attempt_dir = PurePosixPath(report["report_data_root_relative_path"]).parent
        diff_relative = str(attempt_dir / "diff.json")
        summary_relative = str(attempt_dir / "diff-summary.md")
        _write_immutable_json(
            data_root / PurePosixPath(diff_relative),
            {
                "diff_schema_version": 1,
                "source_id": "nhi_fee",
                "checked_at": report["completed_at"],
                "serving_snapshot_id": serving["serving_id"],
                "serving_raw_artifact_sha256": serving["artifact_sha256"],
                "candidate_raw_revision_id": candidate_id,
                "candidate_raw_artifact_sha256": artifact["sha256"],
                **diff,
            },
        )
        _write_new_file(
            data_root / PurePosixPath(summary_relative),
            _diff_summary_markdown(
                diff,
                checked_at=report["completed_at"],
                serving_id=serving["serving_id"],
            ).encode("utf-8"),
        )
        summary["diff_data_root_relative_path"] = diff_relative
        summary["diff_summary_data_root_relative_path"] = summary_relative

    check = {
        "check_schema_version": 1,
        "check_id": f"nhi_fee-check-{report['attempt_id'].lower()}",
        "source_id": "nhi_fee",
        "generation": descriptor["generation"] + 1,
        "serving_snapshot_id": serving["serving_id"],
        "serving_curated_build_id": serving["serving_id"],
        "checked_at": report["completed_at"],
        "latest_seen_version": None,
        "latest_seen_artifact_sha256": seen_sha256,
        "latest_candidate_id": candidate_id,
        "latest_candidate_status": candidate_status,
        "check_result": check_result,
        "failed_stage": summary["failed_stage"],
        "error_code": summary["error_code"],
        "stale": bool(reasons),
        "stale_reason_codes": reasons,
        "freshness_policy_version": descriptor["freshness_policy_version"],
        "content_age_status": descriptor["content_age_status"],
        "content_age_evidence": descriptor["content_age_evidence"],
    }
    event = publish_operational_check(
        data_root,
        "nhi_fee",
        check,
        expected_generation=descriptor["generation"],
        actor=actor,
    )
    summary.update(
        {
            "result": result,
            "candidate_raw_revision_id": candidate_id,
            "check_id": check["check_id"],
            "generation": event["generation"],
            "stale": check["stale"],
            "stale_reason_codes": reasons,
        }
    )
    return summary
