"""Public contract tests for the differential privacy budget package."""

import pytest

from dpbudget import (
    apply_noise,
    check_remaining,
    parse_budget,
    query_batch,
    spend,
)


def test_parse_budget_reads_total_and_sensitivity():
    parsed = parse_budget(
        {
            "total": 12.5,
            "epsilon": 1.5,
            "sensitivity": {"count": 1.0, "sum": 4.0},
            "persist": True,
        }
    )
    assert parsed["total"] == pytest.approx(12.5)
    assert parsed["used"] == pytest.approx(0.0)
    assert parsed["remaining"] == pytest.approx(12.5)
    assert parsed["epsilon"] == pytest.approx(1.5)
    assert parsed["sensitivities"] == {"count": 1.0, "sum": 4.0}
    assert parsed["default_sensitivity"] is None
    assert parsed["persist"] is True


def test_spend_uses_epsilon_and_sensitivity():
    assert spend(2.0, 0.5, 3.0) == pytest.approx(3.5)
    assert spend(0.0, 1.5, 2.0) == pytest.approx(3.0)
    assert spend(4.0, 2.0, 0.25) == pytest.approx(4.5)


def test_check_remaining_rejects_exact_exhaustion():
    assert check_remaining(2.5, 10.0) is True
    assert check_remaining(10.0, 10.0) is False
    assert check_remaining(11.0, 10.0) is False


def test_apply_noise_varies_between_queries():
    offsets = [apply_noise(100.0, 1.0, 1.0) - 100.0 for _ in range(24)]
    assert len(set(offsets)) >= 8


def test_query_batch_checks_each_request_sequentially(tmp_path):
    ledger = tmp_path / "ledger.json"
    store = {
        "total": 1.0,
        "path": ledger,
        "subjects": {"alice": {"used": 0.0, "requests": 0}},
    }
    batch = query_batch(
        [
            {
                "id": "first",
                "subject": "alice",
                "epsilon": 0.6,
                "sensitivity": 1.0,
            },
            {
                "id": "second",
                "subject": "alice",
                "epsilon": 0.6,
                "sensitivity": 1.0,
            },
        ],
        store,
    )
    assert [row["allowed"] for row in batch["results"]] == [True, False]
    assert batch["results"][0]["used"] == pytest.approx(0.6)
    assert batch["results"][0]["remaining"] == pytest.approx(0.4)
    assert batch["results"][1]["reason"] == "budget-exhausted"
    assert batch["used"] == pytest.approx(0.6)
    assert batch["remaining"] == pytest.approx(0.4)