"""
notifier.py
-----------
Multi-channel notification dispatcher.

Supports:
  - Slack  (via Incoming Webhook URL)
  - AWS SNS (email / SMS / SQS fan-out)

Each channel has its own format:
  - Slack: rich Block Kit message with colour coding
  - SNS:   plain text (SMS-friendly) or HTML (email via SES subscription)

Environment variables (all optional — channels are skipped if not set):
  SLACK_WEBHOOK_URL   — Slack Incoming Webhook URL
  SNS_TOPIC_ARN       — ARN of the SNS topic to publish to
  AWS_DEFAULT_REGION  — AWS region (default: us-east-1)
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
import urllib.error
from typing import Optional

import boto3
from botocore.exceptions import ClientError

from src.detector import Anomaly
from src.reporter import WeeklyReport

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# ── Slack notifier ─────────────────────────────────────────────────────────────

class SlackNotifier:
    """
    Sends messages to Slack using Incoming Webhooks.
    No third-party SDK required — uses stdlib urllib only.
    """

    SEVERITY_COLORS = {
        "LOW":      "#BA7517",
        "MEDIUM":   "#E07B00",
        "HIGH":     "#E24B4A",
        "CRITICAL": "#7B0000",
    }

    def __init__(self, webhook_url: Optional[str] = None):
        self.webhook_url = webhook_url or os.environ.get("SLACK_WEBHOOK_URL", "")
        if not self.webhook_url:
            logger.warning("SLACK_WEBHOOK_URL not set — Slack notifications disabled.")

    def _post(self, payload: dict) -> bool:
        """POST JSON payload to Slack webhook. Returns True on success."""
        if not self.webhook_url:
            return False
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.webhook_url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode()
                if resp.status == 200 and body == "ok":
                    logger.info("Slack notification sent successfully.")
                    return True
                logger.error("Slack returned unexpected response: %s %s", resp.status, body)
                return False
        except urllib.error.HTTPError as e:
            logger.error("Slack HTTP error: %s %s", e.code, e.read().decode())
            return False
        except Exception as e:
            logger.error("Slack request failed: %s", e)
            return False

    def send_anomaly_alert(self, anomaly: Anomaly) -> bool:
        """Send a rich Block Kit anomaly alert to Slack."""
        color = self.SEVERITY_COLORS.get(anomaly.severity, "#888780")

        service_lines = "\n".join(
            f"• *{svc}*: ${cost:,.2f}"
            for svc, cost in anomaly.top_services[:5]
        )

        payload = {
            "attachments": [{
                "color": color,
                "blocks": [
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": f"🚨 Cost Anomaly Detected — {anomaly.severity}",
                        }
                    },
                    {
                        "type": "section",
                        "fields": [
                            {"type": "mrkdwn", "text": f"*Date*\n{anomaly.date}"},
                            {"type": "mrkdwn", "text": f"*Actual Spend*\n${anomaly.actual_usd:,.2f}"},
                            {"type": "mrkdwn", "text": f"*Baseline*\n${anomaly.baseline_usd:,.2f}"},
                            {"type": "mrkdwn", "text": f"*Spike*\n+${anomaly.delta_usd:,.2f} ({anomaly.delta_pct:+.1f}%)"},
                            {"type": "mrkdwn", "text": f"*Z-Score*\n{anomaly.z_score:.2f}"},
                        ]
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"*Top contributing services:*\n{service_lines}"
                        }
                    },
                    {
                        "type": "context",
                        "elements": [{
                            "type": "mrkdwn",
                            "text": "aws-cost-anomaly-detector | Review in AWS Cost Explorer"
                        }]
                    }
                ]
            }]
        }
        return self._post(payload)

    def send_weekly_report(self, report: WeeklyReport) -> bool:
        """Send a weekly summary digest to Slack."""
        trend = report.trend_emoji()
        delta_text = f"{report.week_on_week_delta_pct:+.1f}%  (${report.week_on_week_delta_usd:+,.2f})"

        top_svcs = "\n".join(
            f"{i}. *{svc}* — ${cost:,.2f}"
            for i, (svc, cost) in enumerate(report.top_services[:5], 1)
        )

        anomaly_block = []
        if report.anomalies_this_week:
            items = "\n".join(f"• {a}" for a in report.anomalies_this_week)
            anomaly_block = [{
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"⚠️ *{len(report.anomalies_this_week)} anomaly(ies) this week:*\n{items}"
                }
            }]

        payload = {
            "blocks": [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": f"📊 Weekly AWS Cost Report  {report.week_start} → {report.week_end}"
                    }
                },
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": f"*This week*\n${report.total_usd:,.2f}"},
                        {"type": "mrkdwn", "text": f"*Last week*\n${report.prev_week_total_usd:,.2f}"},
                        {"type": "mrkdwn", "text": f"*WoW change*\n{trend} {delta_text}"},
                        {"type": "mrkdwn", "text": f"*Proj. monthly*\n${report.projected_monthly_usd:,.2f}"},
                    ]
                },
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"*Top services:*\n{top_svcs}"}
                },
                *anomaly_block,
                {"type": "divider"},
                {
                    "type": "context",
                    "elements": [{
                        "type": "mrkdwn",
                        "text": "aws-cost-anomaly-detector | Built by Shreeram MK"
                    }]
                }
            ]
        }
        return self._post(payload)


# ── SNS notifier ──────────────────────────────────────────────────────────────

class SNSNotifier:
    """
    Publishes notifications to an SNS topic.
    SNS fans out to email/SMS/SQS/Lambda subscribers automatically.
    """

    def __init__(
        self,
        topic_arn: Optional[str] = None,
        region: Optional[str] = None,
    ):
        self.topic_arn = topic_arn or os.environ.get("SNS_TOPIC_ARN", "")
        self.region = region or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")

        if not self.topic_arn:
            logger.warning("SNS_TOPIC_ARN not set — SNS notifications disabled.")
            self._client = None
        else:
            self._client = boto3.client("sns", region_name=self.region)

    def _publish(self, subject: str, message: str, message_structure: Optional[str] = None) -> bool:
        if not self._client or not self.topic_arn:
            return False
        try:
            kwargs = {
                "TopicArn": self.topic_arn,
                "Subject": subject,
                "Message": message,
            }
            if message_structure:
                kwargs["MessageStructure"] = message_structure
            self._client.publish(**kwargs)
            logger.info("SNS message published to %s", self.topic_arn)
            return True
        except ClientError as e:
            logger.error("SNS publish error: %s", e)
            return False

    def send_anomaly_alert(self, anomaly: Anomaly) -> bool:
        """Publish anomaly alert. Uses different message per protocol via MessageStructure."""
        subject = f"[{anomaly.severity}] AWS Cost Anomaly — {anomaly.date}"

        plain_text = "\n".join([
            f"COST ANOMALY DETECTED — {anomaly.severity}",
            f"",
            f"Date:      {anomaly.date}",
            f"Actual:    ${anomaly.actual_usd:,.2f}",
            f"Baseline:  ${anomaly.baseline_usd:,.2f}",
            f"Spike:     +${anomaly.delta_usd:,.2f} ({anomaly.delta_pct:+.1f}%)",
            f"Z-Score:   {anomaly.z_score:.2f}",
            f"",
            f"Top services:",
            *[f"  • {svc}: ${cost:,.2f}" for svc, cost in anomaly.top_services],
            f"",
            f"Review at: https://console.aws.amazon.com/cost-management/home",
        ])

        # Use per-protocol messages: email gets HTML, SMS/default gets plain text
        message = json.dumps({
            "default": plain_text,
            "email": plain_text,
            "sms": (
                f"[{anomaly.severity}] AWS cost spike on {anomaly.date}: "
                f"${anomaly.actual_usd:,.2f} (+{anomaly.delta_pct:.0f}%)"
            ),
        })

        return self._publish(subject, message, message_structure="json")

    def send_weekly_report(self, report: WeeklyReport) -> bool:
        """Publish weekly report as plain text SNS message."""
        subject = f"Weekly AWS Cost Report: {report.week_start} → {report.week_end}"
        return self._publish(subject, report.to_text())


# ── Dispatcher ─────────────────────────────────────────────────────────────────

class NotificationDispatcher:
    """
    Facade that dispatches to all configured channels.
    Channels are silently skipped if not configured (no env var).
    """

    def __init__(
        self,
        slack: Optional[SlackNotifier] = None,
        sns: Optional[SNSNotifier] = None,
    ):
        self.slack = slack or SlackNotifier()
        self.sns = sns or SNSNotifier()

    def alert_anomalies(self, anomalies: list[Anomaly]) -> dict[str, int]:
        """
        Send anomaly alerts across all channels.
        Returns a summary dict: {channel: count_sent}.
        """
        results = {"slack": 0, "sns": 0}

        for anomaly in anomalies:
            logger.info("Dispatching alert for anomaly on %s (%s)", anomaly.date, anomaly.severity)

            if self.slack.send_anomaly_alert(anomaly):
                results["slack"] += 1
            if self.sns.send_anomaly_alert(anomaly):
                results["sns"] += 1

        logger.info("Alert dispatch complete: %s", results)
        return results

    def send_weekly_report(self, report: WeeklyReport) -> dict[str, bool]:
        """
        Send weekly report across all channels.
        Returns {channel: success}.
        """
        results = {
            "slack": self.slack.send_weekly_report(report),
            "sns": self.sns.send_weekly_report(report),
        }
        logger.info("Weekly report dispatch complete: %s", results)
        return results
