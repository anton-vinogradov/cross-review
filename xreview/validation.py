"""Validation helpers and domain value types for cross-review payloads."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import re
from typing import Any

FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
FINDING_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

DEVELOPER_DECISIONS = frozenset({"ready", "needs_human"})
REVIEWER_DECISIONS = frozenset({"accept", "changes_requested", "needs_human"})
CHECK_STATUSES = frozenset({"passed", "failed", "not_run"})
ROLES = frozenset({"developer", "reviewer"})


class ProtocolValidationError(ValueError):
    """Raised when an API payload violates structural or protocol rules."""


class SemanticRuleError(ValueError):
    """Raised when a model JSON output contradicts decision semantics."""


@dataclass(frozen=True)
class FindingItem:
    id: str
    location: str
    problem: str
    verify: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "location": self.location,
            "problem": self.problem,
            "verify": self.verify,
        }


@dataclass(frozen=True)
class CheckOutcome:
    name: str
    status: str
    summary: str = ""
    exit_code: int | None = None
    log_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
        }
        if self.exit_code is not None:
            data["exit_code"] = self.exit_code
        if self.log_path:
            data["log_path"] = self.log_path
        return data


@dataclass(frozen=True)
class DeveloperResult:
    decision: str
    summary: str
    checks: tuple[str, ...]
    files: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "summary": self.summary,
            "checks": list(self.checks),
            "files": list(self.files),
        }


@dataclass(frozen=True)
class ReviewerResult:
    decision: str
    summary: str
    checks: tuple[str, ...]
    findings: tuple[FindingItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "summary": self.summary,
            "checks": list(self.checks),
            "findings": [item.to_dict() for item in self.findings],
        }


def is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_full_sha(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not FULL_SHA_RE.match(value):
        raise ProtocolValidationError(
            f"{field_name} must be a 40-character lowercase hex Git SHA"
        )
    return value


def validate_request_id(value: Any) -> str:
    if not isinstance(value, str) or not REQUEST_ID_RE.match(value):
        raise ProtocolValidationError(
            "request_id must be 1..128 chars of [A-Za-z0-9._:-]"
        )
    return value


def validate_non_empty_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProtocolValidationError(f"{field_name} must be a non-empty string")
    return value.strip()


def validate_relative_repo_path(path_text: Any) -> str:
    if not isinstance(path_text, str) or not path_text.strip():
        raise ProtocolValidationError("file path must be a non-empty string")
    if "\\" in path_text or path_text.startswith("/"):
        raise ProtocolValidationError(f"file path must be relative POSIX path: {path_text!r}")
    pure = PurePosixPath(path_text)
    parts = pure.parts
    if not parts or any(part in ("", ".", "..") for part in parts) or parts[0] == ".git":
        raise ProtocolValidationError(f"unsafe relative file path: {path_text!r}")
    return pure.as_posix()


def _validate_string_list(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ProtocolValidationError(f"{field_name} must be an array of strings")
    return tuple(value)


def _require_exact_keys(obj: Any, expected_keys: set[str], context: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ProtocolValidationError(f"{context} must be a JSON object")
    actual_keys = set(obj.keys())
    if actual_keys != expected_keys:
        missing = sorted(expected_keys - actual_keys)
        extra = sorted(actual_keys - expected_keys)
        raise ProtocolValidationError(
            f"{context} keys mismatch (missing={missing}, extra={extra})"
        )
    return obj


def validate_developer_result(raw: Any) -> DeveloperResult:
    obj = _require_exact_keys(
        raw, {"decision", "summary", "checks", "files"}, "developer result"
    )
    decision = obj["decision"]
    if not isinstance(decision, str) or decision not in DEVELOPER_DECISIONS:
        raise ProtocolValidationError(
            f"developer decision must be one of {sorted(DEVELOPER_DECISIONS)}"
        )
    summary = obj["summary"]
    if not isinstance(summary, str):
        raise ProtocolValidationError("developer summary must be a string")
    checks = _validate_string_list(obj["checks"], "checks")
    raw_files = _validate_string_list(obj["files"], "files")
    normalized_files = tuple(validate_relative_repo_path(item) for item in raw_files)

    if not summary.strip():
        raise SemanticRuleError("developer summary must not be empty")
    return DeveloperResult(
        decision=decision,
        summary=summary.strip(),
        checks=checks,
        files=normalized_files,
    )


def validate_reviewer_result(raw: Any) -> ReviewerResult:
    obj = _require_exact_keys(
        raw, {"decision", "summary", "checks", "findings"}, "reviewer result"
    )
    decision = obj["decision"]
    if not isinstance(decision, str) or decision not in REVIEWER_DECISIONS:
        raise ProtocolValidationError(
            f"reviewer decision must be one of {sorted(REVIEWER_DECISIONS)}"
        )
    summary = obj["summary"]
    if not isinstance(summary, str):
        raise ProtocolValidationError("reviewer summary must be a string")
    checks = _validate_string_list(obj["checks"], "checks")
    raw_findings = obj["findings"]
    if not isinstance(raw_findings, list):
        raise ProtocolValidationError("findings must be an array")

    findings: list[FindingItem] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_findings):
        f_obj = _require_exact_keys(
            item,
            {"id", "location", "problem", "verify"},
            f"findings[{index}]",
        )
        f_id = validate_non_empty_text(f_obj["id"], f"findings[{index}].id")
        if not FINDING_ID_RE.match(f_id):
            raise ProtocolValidationError(f"invalid finding id: {f_id!r}")
        if f_id in seen_ids:
            raise SemanticRuleError(f"duplicate finding id in single review: {f_id!r}")
        seen_ids.add(f_id)
        findings.append(
            FindingItem(
                id=f_id,
                location=validate_non_empty_text(
                    f_obj["location"], f"findings[{index}].location"
                ),
                problem=validate_non_empty_text(
                    f_obj["problem"], f"findings[{index}].problem"
                ),
                verify=validate_non_empty_text(
                    f_obj["verify"], f"findings[{index}].verify"
                ),
            )
        )

    if not summary.strip():
        raise SemanticRuleError("reviewer summary must not be empty")
    if decision == "changes_requested" and not findings:
        raise SemanticRuleError(
            "changes_requested requires at least one open finding"
        )
    if decision == "accept" and findings:
        raise SemanticRuleError("accept requires an empty findings list")

    return ReviewerResult(
        decision=decision,
        summary=summary.strip(),
        checks=checks,
        findings=tuple(findings),
    )


def validate_check_outcomes(raw: Any) -> tuple[CheckOutcome, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ProtocolValidationError("check_outcomes must be an array")
    outcomes: list[CheckOutcome] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ProtocolValidationError(f"check_outcomes[{index}] must be an object")
        name = validate_non_empty_text(item.get("name"), f"check_outcomes[{index}].name")
        status = item.get("status")
        if not isinstance(status, str) or status not in CHECK_STATUSES:
            raise ProtocolValidationError(
                f"check_outcomes[{index}].status must be one of {sorted(CHECK_STATUSES)}"
            )
        summary = item.get("summary", "")
        if not isinstance(summary, str):
            raise ProtocolValidationError(f"check_outcomes[{index}].summary must be string")
        exit_code = item.get("exit_code")
        if exit_code is not None and not is_strict_int(exit_code):
            raise ProtocolValidationError(f"check_outcomes[{index}].exit_code must be int")
        log_path = item.get("log_path", "")
        if not isinstance(log_path, str):
            raise ProtocolValidationError(f"check_outcomes[{index}].log_path must be string")
        outcomes.append(
            CheckOutcome(
                name=name,
                status=status,
                summary=summary,
                exit_code=exit_code,
                log_path=log_path,
            )
        )
    return tuple(outcomes)


def canonical_payload_hash(operation: str, payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        {"operation": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
