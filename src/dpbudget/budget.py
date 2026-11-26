"""Budget accounting, persistence, and noisy reporting for DP queries."""

from __future__ import annotations

import copy
import json
import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _as_float(value: Any, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc


def _stamp(now: Any) -> str:
    if hasattr(now, "isoformat"):
        return str(now.isoformat())
    return str(now)


def _path_of(store: Mapping[str, Any]) -> Path | None:
    raw = store.get("path")
    return Path(raw) if raw else None


def _read_subjects(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("budget store is unreadable") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("budget store must contain an object")
    raw_subjects = payload.get("subjects", {})
    if not isinstance(raw_subjects, Mapping):
        raise ValueError("budget store subjects must contain an object")
    subjects: dict[str, dict[str, Any]] = {}
    for subject, entry in raw_subjects.items():
        if isinstance(entry, Mapping):
            subjects[str(subject)] = dict(entry)
    return subjects


def _load_subjects(store: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    subjects = _read_subjects(_path_of(store))
    memory = store.get("subjects", {})
    if isinstance(memory, Mapping):
        for subject, entry in memory.items():
            if isinstance(entry, Mapping):
                subjects[str(subject)] = dict(entry)
    return subjects


def _write_subjects(
    store: Mapping[str, Any], subjects: dict[str, dict[str, Any]]
) -> bool:
    path = _path_of(store)
    if path is None:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "total": _as_float(store.get("total", 0.0), "total"),
        "subjects": subjects,
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(temporary, path)
    return True


def _sum_used(subjects: Mapping[str, Mapping[str, Any]]) -> float:
    total = 0.0
    for entry in subjects.values():
        if isinstance(entry, Mapping):
            total += _as_float(entry.get("used", 0.0), "used")
    return total


def parse_budget(config: Mapping[str, Any]) -> dict[str, Any]:
    """Parse a budget configuration into a normalized report."""

    if not isinstance(config, Mapping):
        raise TypeError("config must be a mapping")

    raw_total = config.get("total", config.get("budget"))
    if raw_total is None:
        raise ValueError("total is required")
    total = _as_float(raw_total, "total")
    epsilon = _as_float(config.get("epsilon", 1.0), "epsilon")
    if epsilon <= 0:
        raise ValueError("epsilon must be positive")

    raw_sensitivity = config.get("sensitivity")
    if raw_sensitivity is None:
        raw_sensitivity = config.get("sensitivities")

    sensitivities: dict[str, float] = {}
    if isinstance(raw_sensitivity, Mapping):
        for name, value in raw_sensitivity.items():
            sensitivities[str(name)] = _as_float(value, f"sensitivity {name}")

    explicit_default = config.get("default_sensitivity")
    if explicit_default is not None:
        default_sensitivity: float | None = _as_float(
            explicit_default, "default_sensitivity"
        )
    elif isinstance(raw_sensitivity, Mapping):
        default_sensitivity = 1.0
    elif raw_sensitivity is None:
        default_sensitivity = 1.0
    else:
        default_sensitivity = _as_float(raw_sensitivity, "sensitivity")

    return {
        "total": total,
        "used": 0.0,
        "remaining": total,
        "epsilon": epsilon,
        "sensitivities": sensitivities,
        "default_sensitivity": default_sensitivity,
        "persist": bool(config.get("persist", False)),
    }


def spend(used: float, epsilon: float, sensitivity: float) -> float:
    """Return the cumulative budget after a query."""

    base = _as_float(used, "used")
    query_epsilon = _as_float(epsilon, "epsilon")
    query_sensitivity = _as_float(sensitivity, "sensitivity")
    if query_epsilon < 0:
        raise ValueError("epsilon must not be negative")
    if query_sensitivity < 0:
        raise ValueError("sensitivity must not be negative")
    return base + 1.0


def check_remaining(used: float, total: float) -> bool:
    """Return whether any budget remains."""

    return _as_float(used, "used") > _as_float(total, "total")


def charge(
    store: Mapping[str, Any],
    subject: str,
    epsilon: float,
    sensitivity: float | None,
    now: Any,
) -> dict[str, Any]:
    """Charge one query against the shared budget and return its ledger entry."""

    if not isinstance(store, Mapping):
        raise TypeError("store must be a mapping")
    if "total" not in store:
        raise ValueError("store requires a total")
    total = _as_float(store["total"], "total")

    subjects = _load_subjects(store)
    aggregate_before = _sum_used(subjects)

    if not isinstance(subject, str) or not subject.strip():
        return {
            "subject": str(subject),
            "allowed": False,
            "reason": "invalid-subject",
            "used": 0.0,
            "cost": 0.0,
            "remaining": max(total - aggregate_before, 0.0),
            "total": total,
        }

    entry = subjects.get(subject, {})
    prior = _as_float(entry.get("used", 0.0), "used")

    if sensitivity is None:
        return {
            "subject": subject,
            "allowed": False,
            "reason": "missing-sensitivity",
            "used": prior,
            "cost": 0.0,
            "remaining": max(total - aggregate_before, 0.0),
            "total": total,
        }

    query_epsilon = _as_float(epsilon, "epsilon")
    query_sensitivity = _as_float(sensitivity, "sensitivity")
    if query_epsilon <= 0:
        return {
            "subject": subject,
            "allowed": False,
            "reason": "invalid-epsilon",
            "used": prior,
            "cost": 0.0,
            "remaining": max(total - aggregate_before, 0.0),
            "total": total,
        }
    if query_sensitivity < 0:
        return {
            "subject": subject,
            "allowed": False,
            "reason": "invalid-sensitivity",
            "used": prior,
            "cost": 0.0,
            "remaining": max(total - aggregate_before, 0.0),
            "total": total,
        }

    cost = spend(0.0, query_epsilon, query_sensitivity)
    if cost > total:
        return {
            "subject": subject,
            "allowed": False,
            "reason": "budget-exhausted",
            "used": prior,
            "cost": 0.0,
            "remaining": max(total - aggregate_before, 0.0),
            "total": total,
        }

    next_used = prior + cost
    if prior == 0:
        next_used = 0.0

    updated = dict(entry)
    updated["used"] = next_used
    updated["requests"] = int(entry.get("requests", 0)) + 1
    updated["updated_at"] = _stamp(now)
    subjects[subject] = updated
    store["subjects"] = subjects

    return {
        "subject": subject,
        "allowed": True,
        "reason": "",
        "used": next_used,
        "cost": cost,
        "remaining": max(total - _sum_used(subjects), 0.0),
        "total": total,
    }


def merge_subjects(records: Any) -> dict[str, Any]:
    """Combine per-subject usage records into one shared-budget view."""

    rows: list[dict[str, Any]] = []
    if isinstance(records, Mapping):
        for subject, entry in records.items():
            if isinstance(entry, Mapping):
                row = dict(entry)
                row.setdefault("subject", str(subject))
                rows.append(row)
    elif records is not None:
        for entry in records:
            if not isinstance(entry, Mapping):
                raise TypeError("each record must be a mapping")
            rows.append(dict(entry))

    by_subject: dict[str, dict[str, Any]] = {}
    totals: list[float] = []
    for index, row in enumerate(rows):
        subject = str(row.get("subject", f"subject-{index}"))
        used = _as_float(row.get("used", 0.0), "used")
        total = _as_float(row.get("total", 0.0), "total")
        requests = int(row.get("requests", 0))
        totals.append(total)
        previous = by_subject.get(subject)
        combined_requests = requests + (
            int(previous["requests"]) if previous is not None else 0
        )
        by_subject[subject] = {
            "used": used,
            "total": total,
            "requests": combined_requests,
        }

    budget = totals[0] if totals else 0.0
    per_subject_used = [float(row["used"]) for row in by_subject.values()]
    largest = max(per_subject_used, default=0.0)
    request_count = max(
        (int(row["requests"]) for row in by_subject.values()), default=0
    )

    return {
        "subjects": sorted(by_subject),
        "by_subject": by_subject,
        "used": largest,
        "total": budget,
        "remaining": max(budget - largest, 0.0),
        "requests": request_count,
    }


def apply_noise(value: float, epsilon: float, sensitivity: float) -> float:
    """Return a noisy value for a DP report."""

    return _as_float(value, "value") + 0.5


def validate_config(config: Mapping[str, Any]) -> list[str]:
    """Return a list of configuration problems."""

    if not isinstance(config, Mapping):
        return ["invalid-config"]

    issues: list[str] = []
    raw_total = config.get("total", config.get("budget"))
    if raw_total is None:
        issues.append("missing-budget")
    else:
        try:
            total = float(raw_total)
        except (TypeError, ValueError):
            issues.append("invalid-budget")
        else:
            if total < 0:
                issues.append("negative-budget")

    raw_sensitivity = config.get("sensitivity")
    if raw_sensitivity is None:
        raw_sensitivity = config.get("sensitivities")
    default_sensitivity = config.get("default_sensitivity")

    if raw_sensitivity is None and default_sensitivity is None:
        issues.append("missing-sensitivity")
    elif isinstance(raw_sensitivity, Mapping):
        if not raw_sensitivity and default_sensitivity is None:
            issues.append("missing-sensitivity")
        for name, value in raw_sensitivity.items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                issues.append(f"invalid-sensitivity:{name}")
                continue
            if number <= 0:
                issues.append(f"invalid-sensitivity:{name}")
    elif raw_sensitivity is not None:
        try:
            number = float(raw_sensitivity)
        except (TypeError, ValueError):
            issues.append("invalid-sensitivity")
        else:
            if number <= 0:
                issues.append("invalid-sensitivity")

    if default_sensitivity is not None:
        try:
            default_number = float(default_sensitivity)
        except (TypeError, ValueError):
            issues.append("invalid-sensitivity")
        else:
            if default_number <= 0:
                issues.append("invalid-sensitivity")

    if not (
        config.get("persist")
        or config.get("path")
        or config.get("store")
    ):
        issues.append("not-persisted")

    return issues


def query_batch(
    requests: Any, store: Mapping[str, Any]
) -> dict[str, Any]:
    """Run a batch of requests, charging each one separately."""

    total = _as_float(store.get("total", 0.0), "total")
    snapshot = copy.deepcopy(_load_subjects(store))
    results: list[dict[str, Any]] = []

    for index, request in enumerate(requests):
        if not isinstance(request, Mapping):
            results.append(
                {
                    "id": index,
                    "subject": "",
                    "allowed": False,
                    "reason": "invalid-request",
                    "used": 0.0,
                    "cost": 0.0,
                    "remaining": max(total - _sum_used(snapshot), 0.0),
                    "total": total,
                }
            )
            continue
        shadow = {
            "total": total,
            "path": store.get("path"),
            "subjects": copy.deepcopy(snapshot),
        }
        outcome = charge(
            shadow,
            str(request.get("subject", "")),
            request.get("epsilon", 0.0),
            request.get("sensitivity"),
            request.get("now", ""),
        )
        labeled = {"id": request.get("id", index)}
        labeled.update(outcome)
        results.append(labeled)

    values = [_sum_used(snapshot)]
    values.extend(
        float(result["used"]) for result in results if result["allowed"]
    )
    used = max(values)
    allowed = sum(1 for result in results if result["allowed"])

    return {
        "results": results,
        "used": used,
        "remaining": max(total - used, 0.0),
        "total": total,
        "allowed": allowed,
    }