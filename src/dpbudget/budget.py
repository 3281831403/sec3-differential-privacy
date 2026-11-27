"""Budget accounting, persistence, and noisy reporting for DP queries."""

from __future__ import annotations

import copy
import json
import math
import os
import random
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Floating point slack for budget comparisons. A cost that lands within this
# distance of the total (e.g. 0.1 + 0.2 vs. 0.3) still fits the budget.
_EPS = 1e-12

# Module-local RNG so noise draws neither consume nor depend on the global
# random state owned by application code.
_rng = random.Random()


def _as_float(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _is_number(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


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
    if total <= 0:
        raise ValueError("total must be positive")
    epsilon = _as_float(config.get("epsilon", 1.0), "epsilon")
    if epsilon <= 0:
        raise ValueError("epsilon must be positive")

    raw_sensitivity = config.get("sensitivity")
    if raw_sensitivity is None:
        raw_sensitivity = config.get("sensitivities")

    sensitivities: dict[str, float] = {}
    if isinstance(raw_sensitivity, Mapping):
        if not raw_sensitivity:
            raise ValueError("sensitivity mapping must not be empty")
        for name, value in raw_sensitivity.items():
            parsed = _as_float(value, f"sensitivity {name}")
            if parsed <= 0:
                raise ValueError(f"sensitivity {name} must be positive")
            sensitivities[str(name)] = parsed

    explicit_default = config.get("default_sensitivity")
    if explicit_default is not None:
        default_sensitivity: float | None = _as_float(
            explicit_default, "default_sensitivity"
        )
        if default_sensitivity <= 0:
            raise ValueError("default_sensitivity must be positive")
    elif raw_sensitivity is None:
        # No sensitivity information at all: do not invent a default of 1,
        # otherwise every query silently costs epsilon.
        default_sensitivity = None
    elif isinstance(raw_sensitivity, Mapping):
        # A named sensitivity table without an explicit default: the caller
        # must name a sensitivity, so there is no implicit fallback.
        default_sensitivity = None
    else:
        default_sensitivity = _as_float(raw_sensitivity, "sensitivity")
        if default_sensitivity <= 0:
            raise ValueError("sensitivity must be positive")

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
    """Return the cumulative budget after a query.

    Each query costs ``epsilon * sensitivity`` privacy budget, charged on top
    of the budget already consumed.
    """

    base = _as_float(used, "used")
    query_epsilon = _as_float(epsilon, "epsilon")
    query_sensitivity = _as_float(sensitivity, "sensitivity")
    if query_epsilon < 0:
        raise ValueError("epsilon must not be negative")
    if query_sensitivity < 0:
        raise ValueError("sensitivity must not be negative")
    return base + query_epsilon * query_sensitivity


def check_remaining(used: float, total: float) -> bool:
    """Return whether any budget remains.

    Exact exhaustion (``used == total``) leaves no budget, so the answer is
    ``False``.
    """

    return _as_float(used, "used") < _as_float(total, "total")


def charge(
    store: Mapping[str, Any],
    subject: str,
    epsilon: float,
    sensitivity: float | None,
    now: Any,
) -> dict[str, Any]:
    """Charge one query against the shared budget and return its ledger entry.

    Every subject draws from the same budget book, so the aggregate usage
    across all subjects is what must stay within ``total``. A rejected query
    never mutates the in-memory ledger and is never persisted.
    """

    if not isinstance(store, Mapping):
        raise TypeError("store must be a mapping")
    if "total" not in store:
        raise ValueError("store requires a total")
    total = _as_float(store["total"], "total")

    subjects = _load_subjects(store)
    aggregate_before = _sum_used(subjects)

    def reject(reason: str, prior: float) -> dict[str, Any]:
        return {
            "subject": str(subject),
            "allowed": False,
            "reason": reason,
            "used": prior,
            "cost": 0.0,
            "remaining": max(total - aggregate_before, 0.0),
            "total": total,
        }

    if not isinstance(subject, str) or not subject.strip():
        return reject("invalid-subject", 0.0)

    entry = subjects.get(subject, {})
    prior = _as_float(entry.get("used", 0.0), "used")

    if sensitivity is None:
        return reject("missing-sensitivity", prior)
    if not _is_number(epsilon):
        return reject("invalid-epsilon", prior)
    if not _is_number(sensitivity):
        return reject("invalid-sensitivity", prior)

    query_epsilon = _as_float(epsilon, "epsilon")
    query_sensitivity = _as_float(sensitivity, "sensitivity")
    if query_epsilon <= 0:
        return reject("invalid-epsilon", prior)
    if query_sensitivity < 0:
        return reject("invalid-sensitivity", prior)

    cost = query_epsilon * query_sensitivity
    # The budget is shared: the whole ledger, not just this subject's line,
    # must stay within the initial total.
    if aggregate_before + cost > total + _EPS:
        return reject("budget-exhausted", prior)

    next_used = prior + cost
    updated = dict(entry)
    updated["used"] = next_used
    updated["requests"] = int(entry.get("requests", 0)) + 1
    updated["updated_at"] = _stamp(now)
    subjects[subject] = updated
    store["subjects"] = subjects
    _write_subjects(store, subjects)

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
    """Combine per-subject usage records into one shared-budget view.

    All subjects share one budget book, so aggregate usage is the sum across
    subjects; repeated rows for a subject are accumulated, not overwritten.
    """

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
    budget = 0.0
    for index, row in enumerate(rows):
        subject = str(row.get("subject", f"subject-{index}"))
        used = _as_float(row.get("used", 0.0), "used")
        row_total = _as_float(row.get("total", 0.0), "total")
        requests = int(row.get("requests", 0))
        if index == 0:
            budget = row_total
        previous = by_subject.get(subject)
        if previous is None:
            by_subject[subject] = {
                "used": used,
                "total": row_total,
                "requests": requests,
            }
        else:
            previous["used"] += used
            previous["requests"] += requests

    aggregate_used = sum(float(row["used"]) for row in by_subject.values())
    request_count = sum(int(row["requests"]) for row in by_subject.values())

    return {
        "subjects": sorted(by_subject),
        "by_subject": by_subject,
        "used": aggregate_used,
        "total": budget,
        "remaining": max(budget - aggregate_used, 0.0),
        "requests": request_count,
    }


def apply_noise(value: float, epsilon: float, sensitivity: float) -> float:
    """Return a noisy value for a DP report.

    Uses the Laplace mechanism: noise scale is ``sensitivity / epsilon`` and
    every draw is independent, so repeating a query cannot be averaged into a
    deterministic offset.
    """

    base = _as_float(value, "value")
    query_epsilon = _as_float(epsilon, "epsilon")
    query_sensitivity = _as_float(sensitivity, "sensitivity")
    if query_epsilon <= 0:
        raise ValueError("epsilon must be positive")
    if query_sensitivity < 0:
        raise ValueError("sensitivity must not be negative")
    if query_sensitivity == 0.0:
        return base

    scale = query_sensitivity / query_epsilon
    # Inverse-CDF sampling of Laplace(0, scale) from a uniform draw.
    uniform = _rng.uniform(-0.5, 0.5)
    noise = -scale * math.copysign(
        math.log1p(-2.0 * abs(uniform)), uniform
    )
    return base + noise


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
            if not math.isfinite(total):
                issues.append("invalid-budget")
            elif total < 0:
                issues.append("negative-budget")
            elif total == 0:
                issues.append("budget-zero")

    raw_epsilon = config.get("epsilon", 1.0)
    try:
        epsilon_number = float(raw_epsilon)
    except (TypeError, ValueError):
        issues.append("invalid-epsilon")
    else:
        if not math.isfinite(epsilon_number) or epsilon_number <= 0:
            issues.append("invalid-epsilon")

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
            if not math.isfinite(number) or number <= 0:
                issues.append(f"invalid-sensitivity:{name}")
    elif raw_sensitivity is not None:
        try:
            number = float(raw_sensitivity)
        except (TypeError, ValueError):
            issues.append("invalid-sensitivity")
        else:
            if not math.isfinite(number) or number <= 0:
                issues.append("invalid-sensitivity")

    if default_sensitivity is not None:
        try:
            default_number = float(default_sensitivity)
        except (TypeError, ValueError):
            issues.append("invalid-sensitivity")
        else:
            if not math.isfinite(default_number) or default_number <= 0:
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
    """Run a batch of requests, charging each one separately.

    Every request is checked against the ledger left by the requests before
    it, including earlier requests in the same batch, so the cumulative spend
    of any query sequence can never exceed the initial budget. The settled
    ledger is persisted once at the end.
    """

    if not isinstance(store, Mapping):
        raise TypeError("store must be a mapping")

    total = _as_float(store.get("total", 0.0), "total")
    working = copy.deepcopy(_load_subjects(store))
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
                    "remaining": max(total - _sum_used(working), 0.0),
                    "total": total,
                }
            )
            continue
        # Deliberately no "path" here: each request mutates only the
        # in-memory ledger, and the whole batch is persisted once at the end.
        shadow = {
            "total": total,
            "subjects": copy.deepcopy(working),
        }
        outcome = charge(
            shadow,
            str(request.get("subject", "")),
            request.get("epsilon", 0.0),
            request.get("sensitivity"),
            request.get("now", ""),
        )
        working = shadow["subjects"]
        labeled = {"id": request.get("id", index)}
        labeled.update(outcome)
        results.append(labeled)

    used = _sum_used(working)
    store["subjects"] = working
    _write_subjects(store, working)

    allowed = sum(1 for result in results if result["allowed"])

    return {
        "results": results,
        "used": used,
        "remaining": max(total - used, 0.0),
        "total": total,
        "allowed": allowed,
    }
