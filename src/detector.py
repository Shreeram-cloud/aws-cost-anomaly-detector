"""
detector.py
-----------
Core anomaly detection engine.

Pulls daily cost data from AWS Cost Explorer for the last N days,
computes a rolling baseline (mean + std dev), and flags any day
where actual spend exceeds baseline by more than a configured
threshold (z-score or percentage).

Supports filtering by service, account, and region.
"""

from __future__ import annotations

import logging
import os
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class DailyCost:
    """Cost for a single day, optionally broken down by service."""
    date: str               # ISO format: 2024-01-15
    total_usd: float
    by_service: dict[str, float] = field(default_factory=dict)

    def top_services(self, n: int = 5) -> list[tuple[str, float]]:
        """Return the top N services by cost, descending."""
        return sorted(self.by_service.items(), key=lambda x: x[1], reverse=True)[:n]


@dataclass
class Anomaly:
    """A detected cost anomaly."""
    date: str
    actual_usd: float
    baseline_usd: float
    delta_usd: float
    delta_pct: float
    z_score: float
    top_services: list[tuple[str, float]]
    severity: str           # LOW, MEDIUM, HIGH, CRITICAL

    def summary(self) -> str:
        return (
            f"{self.date}: ${self.actual_usd:,.2f} actual vs "
            f"${self.baseline_usd:,.2f} baseline "
            f"(+${self.delta_usd:,.2f} / +{self.delta_pct:.1f}%) "
            f"[{self.severity}]"
        )


# ── Detector ──────────────────────────────────────────────────────────────────

class CostAnomalyDetector:
    """
    Detects cost anomalies using a rolling z-score approach.

    Algorithm:
        1. Fetch daily costs for the last `lookback_days` days.
        2. Use the first (lookback_days - check_days) days as the baseline window.
        3. Compute mean and std dev of baseline spend.
        4. For each day in the check window, compute z-score = (actual - mean) / std_dev.
        5. Flag as anomaly if z-score > threshold OR percentage increase > pct_threshold.

    This mirrors how AWS Cost Anomaly Detection works internally, but gives you
    full control and auditability.
    """

    def __init__(
        self,
        lookback_days: int = 30,
        check_days: int = 3,
        z_threshold: float = 2.0,
        pct_threshold: float = 20.0,
        services: Optional[list[str]] = None,
        region: Optional[str] = None,
    ):
        """
        Args:
            lookback_days:  Total days of history to fetch.
            check_days:     How many recent days to check for anomalies.
            z_threshold:    Z-score above which a day is flagged (default 2.0 = ~95th pct).
            pct_threshold:  Percentage above baseline to flag regardless of z-score.
            services:       Optional list of AWS service names to filter. None = all.
            region:         AWS region for the Cost Explorer client.
        """
        self.lookback_days = lookback_days
        self.check_days = check_days
        self.z_threshold = z_threshold
        self.pct_threshold = pct_threshold
        self.services = services
        self.region = region or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")

        self._client = boto3.client("ce", region_name=self.region)

    # ── Public API ────────────────────────────────────────────────────────────

    def run(self) -> list[Anomaly]:
        """
        Full detection pipeline. Returns a list of Anomaly objects.
        Empty list means no anomalies detected.
        """
        end_date = date.today()
        start_date = end_date - timedelta(days=self.lookback_days)

        logger.info(
            "Fetching costs from %s to %s (lookback=%d days, check=%d days)",
            start_date, end_date, self.lookback_days, self.check_days
        )

        daily_costs = self._fetch_daily_costs(start_date, end_date)

        if len(daily_costs) < self.lookback_days // 2:
            logger.warning(
                "Only %d days of data available, expected ~%d. Results may be unreliable.",
                len(daily_costs), self.lookback_days
            )

        anomalies = self._detect(daily_costs)

        logger.info(
            "Detection complete. %d anomaly(ies) found in the last %d days.",
            len(anomalies), self.check_days
        )
        return anomalies

    def get_daily_costs(self, start_date: date, end_date: date) -> list[DailyCost]:
        """Public accessor for raw daily cost data (used by reporter)."""
        return self._fetch_daily_costs(start_date, end_date)

    # ── Private helpers ───────────────────────────────────────────────────────

    def _fetch_daily_costs(self, start_date: date, end_date: date) -> list[DailyCost]:
        """
        Call AWS Cost Explorer GetCostAndUsage API.
        Returns one DailyCost per day, with per-service breakdown.

        Cost Explorer does not include the end_date in its range (it is exclusive),
        so we do not need to adjust.
        """
        params = {
            "TimePeriod": {
                "Start": start_date.isoformat(),
                "End": end_date.isoformat(),
            },
            "Granularity": "DAILY",
            "Metrics": ["UnblendedCost"],
            "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
        }

        # Optional service filter
        if self.services:
            params["Filter"] = {
                "Dimensions": {
                    "Key": "SERVICE",
                    "Values": self.services,
                    "MatchOptions": ["EQUALS"],
                }
            }

        daily_costs: list[DailyCost] = []

        try:
            paginator = self._client.get_paginator("get_cost_and_usage")
            pages = paginator.paginate(**params)

            for page in pages:
                for result in page["ResultsByTime"]:
                    day_str = result["TimePeriod"]["Start"]
                    by_service: dict[str, float] = {}

                    for group in result.get("Groups", []):
                        service_name = group["Keys"][0]
                        amount = float(group["Metrics"]["UnblendedCost"]["Amount"])
                        if amount > 0.001:          # skip sub-cent noise
                            by_service[service_name] = round(amount, 4)

                    total = round(sum(by_service.values()), 4)
                    daily_costs.append(DailyCost(
                        date=day_str,
                        total_usd=total,
                        by_service=by_service,
                    ))

        except ClientError as e:
            code = e.response["Error"]["Code"]
            logger.error("Cost Explorer API error (%s): %s", code, e)
            raise

        # Sort chronologically
        daily_costs.sort(key=lambda d: d.date)
        return daily_costs

    def _detect(self, daily_costs: list[DailyCost]) -> list[Anomaly]:
        """
        Split daily_costs into a baseline window and a check window,
        compute z-scores, return anomalies.
        """
        if len(daily_costs) <= self.check_days:
            logger.warning("Not enough data to establish a baseline.")
            return []

        baseline_window = daily_costs[: -self.check_days]
        check_window = daily_costs[-self.check_days :]

        baseline_values = [d.total_usd for d in baseline_window]
        baseline_mean = statistics.mean(baseline_values)
        baseline_std = statistics.stdev(baseline_values) if len(baseline_values) > 1 else 0.0

        logger.info(
            "Baseline: mean=$%.2f, std=$%.2f over %d days",
            baseline_mean, baseline_std, len(baseline_window)
        )

        anomalies: list[Anomaly] = []

        for day in check_window:
            delta_usd = day.total_usd - baseline_mean
            delta_pct = (delta_usd / baseline_mean * 100) if baseline_mean > 0 else 0.0
            z_score = (delta_usd / baseline_std) if baseline_std > 0 else 0.0

            is_anomaly = (
                z_score > self.z_threshold
                or delta_pct > self.pct_threshold
            )

            if is_anomaly:
                anomalies.append(Anomaly(
                    date=day.date,
                    actual_usd=day.total_usd,
                    baseline_usd=round(baseline_mean, 2),
                    delta_usd=round(delta_usd, 2),
                    delta_pct=round(delta_pct, 1),
                    z_score=round(z_score, 2),
                    top_services=day.top_services(5),
                    severity=self._severity(delta_pct),
                ))
                logger.info("Anomaly detected: %s", anomalies[-1].summary())

        return anomalies

    @staticmethod
    def _severity(delta_pct: float) -> str:
        """Map percentage spike to a human-readable severity label."""
        if delta_pct >= 100:
            return "CRITICAL"
        elif delta_pct >= 50:
            return "HIGH"
        elif delta_pct >= 30:
            return "MEDIUM"
        else:
            return "LOW"
