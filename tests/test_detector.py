"""
tests/test_detector.py
Unit tests for the anomaly detection engine.
All AWS API calls are mocked — no real AWS account needed.
"""

import pytest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from src.detector import CostAnomalyDetector, DailyCost, Anomaly


# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_daily_costs(values: list[float], start: date | None = None) -> list[DailyCost]:
    """Build a list of DailyCost objects from a list of floats."""
    start = start or date(2024, 1, 1)
    return [
        DailyCost(
            date=(start + timedelta(days=i)).isoformat(),
            total_usd=v,
            by_service={"Amazon EC2": v * 0.7, "Amazon RDS": v * 0.3},
        )
        for i, v in enumerate(values)
    ]


def _ce_response(values: list[float], start: date | None = None) -> dict:
    """Build a fake Cost Explorer GetCostAndUsage response."""
    start = start or date(2024, 1, 1)
    results = []
    for i, v in enumerate(values):
        day = start + timedelta(days=i)
        results.append({
            "TimePeriod": {
                "Start": day.isoformat(),
                "End": (day + timedelta(days=1)).isoformat(),
            },
            "Groups": [
                {
                    "Keys": ["Amazon EC2"],
                    "Metrics": {"UnblendedCost": {"Amount": str(v * 0.7)}},
                },
                {
                    "Keys": ["Amazon RDS"],
                    "Metrics": {"UnblendedCost": {"Amount": str(v * 0.3)}},
                },
            ],
        })
    return {"ResultsByTime": results}


# ── Tests: DailyCost ───────────────────────────────────────────────────────────

class TestDailyCost:
    def test_top_services_sorted(self):
        dc = DailyCost(
            date="2024-01-01",
            total_usd=100.0,
            by_service={"EC2": 60.0, "RDS": 30.0, "S3": 10.0},
        )
        top = dc.top_services(2)
        assert top == [("EC2", 60.0), ("RDS", 30.0)]

    def test_top_services_n_exceeds_available(self):
        dc = DailyCost(date="2024-01-01", total_usd=50.0, by_service={"EC2": 50.0})
        assert len(dc.top_services(10)) == 1


# ── Tests: CostAnomalyDetector ────────────────────────────────────────────────

class TestCostAnomalyDetector:

    def _make_detector(self, **kwargs) -> CostAnomalyDetector:
        defaults = dict(lookback_days=10, check_days=2, z_threshold=2.0, pct_threshold=20.0)
        defaults.update(kwargs)
        return CostAnomalyDetector(**defaults)

    @patch("src.detector.boto3.client")
    def test_no_anomaly_when_costs_stable(self, mock_boto):
        """Stable costs should produce zero anomalies."""
        stable = [100.0] * 10
        mock_client = MagicMock()
        mock_boto.return_value = mock_client
        mock_client.get_paginator.return_value.paginate.return_value = [_ce_response(stable)]

        detector = self._make_detector()
        anomalies = detector.run()

        assert anomalies == []

    @patch("src.detector.boto3.client")
    def test_detects_spike_above_pct_threshold(self, mock_boto):
        """A 50% spike over baseline should be flagged."""
        # 8 baseline days at $100, then 2 days at $160 (+60%)
        values = [100.0] * 8 + [160.0, 160.0]
        mock_client = MagicMock()
        mock_boto.return_value = mock_client
        mock_client.get_paginator.return_value.paginate.return_value = [_ce_response(values)]

        detector = self._make_detector(pct_threshold=20.0, z_threshold=99.0)
        anomalies = detector.run()

        assert len(anomalies) == 2
        for a in anomalies:
            assert a.delta_pct == pytest.approx(60.0, abs=1.0)
            assert a.severity in ("HIGH", "CRITICAL", "MEDIUM")

    @patch("src.detector.boto3.client")
    def test_detects_spike_above_z_threshold(self, mock_boto):
        """A large z-score spike should be flagged even if pct_threshold is high."""
        # Baseline has slight natural variance so std_dev > 0, then a big spike
        values = [98.0, 101.0, 99.5, 100.5, 97.0, 102.0, 100.0, 101.0] + [200.0, 200.0]
        mock_client = MagicMock()
        mock_boto.return_value = mock_client
        mock_client.get_paginator.return_value.paginate.return_value = [_ce_response(values)]

        detector = self._make_detector(z_threshold=2.0, pct_threshold=999.0)
        anomalies = detector.run()

        assert len(anomalies) == 2
        for a in anomalies:
            assert a.z_score > 2.0

    @patch("src.detector.boto3.client")
    def test_no_false_positive_on_gradual_increase(self, mock_boto):
        """Gradual daily increases should not trigger anomalies."""
        # Each day is slightly more expensive — no sudden spike
        values = [100 + i * 2 for i in range(10)]   # 100, 102, 104 ... 118
        mock_client = MagicMock()
        mock_boto.return_value = mock_client
        mock_client.get_paginator.return_value.paginate.return_value = [_ce_response(values)]

        detector = self._make_detector(pct_threshold=30.0, z_threshold=2.5)
        anomalies = detector.run()

        assert anomalies == []

    @patch("src.detector.boto3.client")
    def test_insufficient_data_returns_empty(self, mock_boto):
        """When there is not enough data for a baseline, return empty."""
        values = [100.0, 120.0]   # only 2 days, check_days=2 means 0 baseline days
        mock_client = MagicMock()
        mock_boto.return_value = mock_client
        mock_client.get_paginator.return_value.paginate.return_value = [_ce_response(values)]

        detector = self._make_detector(lookback_days=10, check_days=2)
        anomalies = detector.run()

        assert anomalies == []

    def test_severity_levels(self):
        assert CostAnomalyDetector._severity(15.0)  == "LOW"
        assert CostAnomalyDetector._severity(35.0)  == "MEDIUM"
        assert CostAnomalyDetector._severity(60.0)  == "HIGH"
        assert CostAnomalyDetector._severity(120.0) == "CRITICAL"


# ── Tests: Anomaly ─────────────────────────────────────────────────────────────

class TestAnomaly:
    def test_summary_format(self):
        a = Anomaly(
            date="2024-01-15",
            actual_usd=150.0,
            baseline_usd=100.0,
            delta_usd=50.0,
            delta_pct=50.0,
            z_score=2.5,
            top_services=[("EC2", 100.0), ("RDS", 50.0)],
            severity="HIGH",
        )
        summary = a.summary()
        assert "2024-01-15" in summary
        assert "$150.00" in summary
        assert "$100.00" in summary
        assert "HIGH" in summary
        assert "+50.0%" in summary
