"""
reporter.py
-----------
Generates a structured weekly cost report.

Pulls 7 days of daily cost data, computes:
  - Total spend for the week
  - Day-over-day trend
  - Top 10 services by spend
  - Comparison vs the previous week (week-on-week delta)
  - Projected monthly spend based on daily average

Output is a dict that can be rendered as plain text, HTML, or JSON
(the notifier picks the right format per channel).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from src.detector import CostAnomalyDetector, DailyCost

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class WeeklyReport:
    """Structured weekly cost report."""

    # Period
    week_start: str
    week_end: str

    # This week
    total_usd: float
    daily_average_usd: float
    projected_monthly_usd: float

    # Previous week comparison
    prev_week_total_usd: float
    week_on_week_delta_usd: float
    week_on_week_delta_pct: float

    # Breakdown
    daily_costs: list[dict]                         # [{date, total_usd}, ...]
    top_services: list[tuple[str, float]]           # [(service, usd), ...]
    most_expensive_day: dict                        # {date, total_usd}
    cheapest_day: dict                              # {date, total_usd}

    # Anomalies found during the week (if any)
    anomalies_this_week: list[str] = field(default_factory=list)

    def trend_emoji(self) -> str:
        if self.week_on_week_delta_pct > 10:
            return "📈"
        elif self.week_on_week_delta_pct < -10:
            return "📉"
        return "➡️"

    def severity_color(self) -> str:
        """For HTML emails."""
        if self.week_on_week_delta_pct > 30:
            return "#E24B4A"
        elif self.week_on_week_delta_pct > 10:
            return "#BA7517"
        return "#1D9E75"

    def to_text(self) -> str:
        """Plain text rendering for Slack / SNS SMS."""
        lines = [
            f"📊 Weekly AWS Cost Report  {self.week_start} → {self.week_end}",
            f"",
            f"This week:     ${self.total_usd:,.2f}",
            f"Last week:     ${self.prev_week_total_usd:,.2f}",
            f"WoW change:    {self.trend_emoji()} {self.week_on_week_delta_pct:+.1f}%  (${self.week_on_week_delta_usd:+,.2f})",
            f"Daily average: ${self.daily_average_usd:,.2f}",
            f"Proj. monthly: ${self.projected_monthly_usd:,.2f}",
            f"",
            f"Top services:",
        ]
        for i, (svc, cost) in enumerate(self.top_services[:5], 1):
            lines.append(f"  {i}. {svc:<40} ${cost:,.2f}")

        if self.anomalies_this_week:
            lines.append("")
            lines.append(f"⚠️  {len(self.anomalies_this_week)} anomaly(ies) detected this week:")
            for a in self.anomalies_this_week:
                lines.append(f"   • {a}")

        return "\n".join(lines)

    def to_html(self) -> str:
        """HTML rendering for email via SES."""
        trend_color = self.severity_color()
        rows = "".join(
            f"<tr><td style='padding:6px 12px;'>{i}. {svc}</td>"
            f"<td style='padding:6px 12px; text-align:right; font-weight:500;'>${cost:,.2f}</td></tr>"
            for i, (svc, cost) in enumerate(self.top_services, 1)
        )

        anomaly_section = ""
        if self.anomalies_this_week:
            items = "".join(f"<li>{a}</li>" for a in self.anomalies_this_week)
            anomaly_section = f"""
            <div style='background:#FAEEDA; border-left:4px solid #BA7517;
                        padding:12px 16px; margin:16px 0; border-radius:4px;'>
              <strong style='color:#633806;'>⚠️ {len(self.anomalies_this_week)} anomaly(ies) detected</strong>
              <ul style='margin:8px 0 0; color:#633806;'>{items}</ul>
            </div>"""

        return f"""
        <html><body style='font-family:Arial,sans-serif; max-width:640px; margin:auto; color:#2C2C2A;'>
          <div style='background:#0F6E56; padding:20px 24px; border-radius:8px 8px 0 0;'>
            <h2 style='color:#fff; margin:0;'>📊 Weekly AWS Cost Report</h2>
            <p style='color:#A8D8CB; margin:4px 0 0;'>{self.week_start} &rarr; {self.week_end}</p>
          </div>

          <div style='padding:20px 24px; background:#F7F5EF;'>
            <div style='display:flex; gap:16px; flex-wrap:wrap;'>
              <div style='background:#fff; border-radius:8px; padding:16px 20px; flex:1; min-width:130px;'>
                <p style='margin:0; font-size:12px; color:#888780;'>This week</p>
                <p style='margin:4px 0 0; font-size:24px; font-weight:600;'>${self.total_usd:,.2f}</p>
              </div>
              <div style='background:#fff; border-radius:8px; padding:16px 20px; flex:1; min-width:130px;'>
                <p style='margin:0; font-size:12px; color:#888780;'>WoW change</p>
                <p style='margin:4px 0 0; font-size:24px; font-weight:600; color:{trend_color};'>
                  {self.trend_emoji()} {self.week_on_week_delta_pct:+.1f}%</p>
              </div>
              <div style='background:#fff; border-radius:8px; padding:16px 20px; flex:1; min-width:130px;'>
                <p style='margin:0; font-size:12px; color:#888780;'>Proj. monthly</p>
                <p style='margin:4px 0 0; font-size:24px; font-weight:600;'>${self.projected_monthly_usd:,.2f}</p>
              </div>
            </div>

            {anomaly_section}

            <h3 style='margin:20px 0 8px; font-size:14px; color:#444441;'>TOP SERVICES THIS WEEK</h3>
            <table style='width:100%; border-collapse:collapse; background:#fff; border-radius:8px; overflow:hidden;'>
              <thead>
                <tr style='background:#E1F5EE;'>
                  <th style='padding:8px 12px; text-align:left; font-size:12px; color:#0F6E56;'>Service</th>
                  <th style='padding:8px 12px; text-align:right; font-size:12px; color:#0F6E56;'>Cost (USD)</th>
                </tr>
              </thead>
              <tbody>{rows}</tbody>
            </table>
          </div>

          <div style='background:#2C2C2A; padding:12px 24px; border-radius:0 0 8px 8px;'>
            <p style='color:#888780; font-size:11px; margin:0;'>
              Generated by aws-cost-anomaly-detector &mdash; Shreeram MK
            </p>
          </div>
        </body></html>
        """

    def to_dict(self) -> dict:
        """JSON-serialisable dict for Lambda response / testing."""
        return {
            "week_start": self.week_start,
            "week_end": self.week_end,
            "total_usd": self.total_usd,
            "daily_average_usd": self.daily_average_usd,
            "projected_monthly_usd": self.projected_monthly_usd,
            "prev_week_total_usd": self.prev_week_total_usd,
            "week_on_week_delta_usd": self.week_on_week_delta_usd,
            "week_on_week_delta_pct": self.week_on_week_delta_pct,
            "top_services": [{"service": s, "cost_usd": c} for s, c in self.top_services],
            "daily_costs": self.daily_costs,
            "anomalies": self.anomalies_this_week,
        }


# ── Reporter ──────────────────────────────────────────────────────────────────

class WeeklyReporter:
    """
    Builds a WeeklyReport by fetching 14 days of cost data:
      - Days 1-7:  previous week (baseline)
      - Days 8-14: current week (this week)

    Uses CostAnomalyDetector for data fetching and detection.
    """

    def __init__(self, detector: Optional[CostAnomalyDetector] = None):
        self.detector = detector or CostAnomalyDetector(lookback_days=14, check_days=7)

    def generate(self) -> WeeklyReport:
        """Fetch data and build the weekly report."""
        end_date = date.today()
        start_date = end_date - timedelta(days=14)

        logger.info("Generating weekly report for %s to %s", start_date, end_date)

        all_costs: list[DailyCost] = self.detector.get_daily_costs(start_date, end_date)

        if len(all_costs) < 7:
            raise ValueError(f"Insufficient data: only {len(all_costs)} days available.")

        # Split into two weeks
        prev_week = all_costs[:7]
        this_week = all_costs[7:] if len(all_costs) >= 14 else all_costs

        # Aggregate totals
        this_total = round(sum(d.total_usd for d in this_week), 2)
        prev_total = round(sum(d.total_usd for d in prev_week), 2)
        daily_avg = round(this_total / len(this_week), 2)
        projected = round(daily_avg * 30, 2)

        wow_delta = round(this_total - prev_total, 2)
        wow_pct = round((wow_delta / prev_total * 100) if prev_total > 0 else 0.0, 1)

        # Aggregate per-service spend across this week
        service_totals: dict[str, float] = {}
        for day in this_week:
            for svc, cost in day.by_service.items():
                service_totals[svc] = round(service_totals.get(svc, 0) + cost, 2)

        top_services = sorted(service_totals.items(), key=lambda x: x[1], reverse=True)[:10]

        # Daily cost list (for charts if needed)
        daily_list = [{"date": d.date, "total_usd": d.total_usd} for d in this_week]

        # Most / cheapest day
        sorted_days = sorted(this_week, key=lambda d: d.total_usd)
        cheapest = {"date": sorted_days[0].date, "total_usd": sorted_days[0].total_usd}
        priciest = {"date": sorted_days[-1].date, "total_usd": sorted_days[-1].total_usd}

        # Run anomaly detection over this week
        anomalies = self.detector.run()
        anomaly_summaries = [a.summary() for a in anomalies]

        report = WeeklyReport(
            week_start=this_week[0].date,
            week_end=this_week[-1].date,
            total_usd=this_total,
            daily_average_usd=daily_avg,
            projected_monthly_usd=projected,
            prev_week_total_usd=prev_total,
            week_on_week_delta_usd=wow_delta,
            week_on_week_delta_pct=wow_pct,
            daily_costs=daily_list,
            top_services=top_services,
            most_expensive_day=priciest,
            cheapest_day=cheapest,
            anomalies_this_week=anomaly_summaries,
        )

        logger.info(
            "Report generated: week total=$%.2f, WoW=%+.1f%%, anomalies=%d",
            this_total, wow_pct, len(anomalies)
        )
        return report
