"""
lambda/handler.py
-----------------
AWS Lambda entry point.

Handles two event types, triggered by EventBridge (CloudWatch Events) schedules:

  1. ANOMALY_DETECTION  — runs daily, checks last 3 days for cost spikes.
     EventBridge rule: rate(1 day)
     Event payload: {"task": "anomaly_detection"}  (or just any event)

  2. WEEKLY_REPORT      — runs every Monday morning.
     EventBridge rule: cron(0 8 ? * MON *)
     Event payload: {"task": "weekly_report"}

Environment variables (configure in Lambda console or via Terraform):
  SLACK_WEBHOOK_URL     Slack Incoming Webhook URL
  SNS_TOPIC_ARN         ARN of SNS topic for email/SMS alerts
  LOOKBACK_DAYS         Days of history for baseline (default: 30)
  CHECK_DAYS            Recent days to check for anomalies (default: 3)
  Z_THRESHOLD           Z-score threshold to flag (default: 2.0)
  PCT_THRESHOLD         Percentage spike threshold to flag (default: 20.0)
  AWS_DEFAULT_REGION    AWS region (default: us-east-1)

IAM permissions required:
  - ce:GetCostAndUsage      (Cost Explorer read)
  - sns:Publish             (SNS publish)
  - logs:CreateLogGroup     (CloudWatch Logs)
  - logs:CreateLogStream
  - logs:PutLogEvents
"""

from __future__ import annotations

import json
import logging
import os

# Local imports — these resolve correctly in Lambda because we deploy
# src/ and lambda/ together into the same zip package.
from src.detector import CostAnomalyDetector
from src.reporter import WeeklyReporter
from src.notifier import NotificationDispatcher

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def lambda_handler(event: dict, context) -> dict:
    """
    Main Lambda handler.

    AWS Lambda calls this function for every invocation.
    'event' contains the EventBridge payload.
    'context' contains runtime info (we only use context.aws_request_id for logging).
    """
    request_id = getattr(context, "aws_request_id", "local")
    logger.info("Lambda invocation started. RequestId=%s Event=%s", request_id, json.dumps(event))

    task = event.get("task", "anomaly_detection").lower()
    logger.info("Task: %s", task)

    try:
        if task == "weekly_report":
            return _run_weekly_report()
        else:
            return _run_anomaly_detection()

    except Exception as e:
        logger.exception("Unhandled error in lambda_handler: %s", e)
        return {
            "statusCode": 500,
            "body": json.dumps({"error": str(e), "task": task}),
        }


# ── Task handlers ──────────────────────────────────────────────────────────────

def _run_anomaly_detection() -> dict:
    """
    Fetch recent costs, detect anomalies, send alerts if any found.
    Invoked daily.
    """
    detector = CostAnomalyDetector(
        lookback_days=int(os.environ.get("LOOKBACK_DAYS", "30")),
        check_days=int(os.environ.get("CHECK_DAYS", "3")),
        z_threshold=float(os.environ.get("Z_THRESHOLD", "2.0")),
        pct_threshold=float(os.environ.get("PCT_THRESHOLD", "20.0")),
    )

    anomalies = detector.run()

    if not anomalies:
        logger.info("No anomalies detected. No notifications sent.")
        return {
            "statusCode": 200,
            "body": json.dumps({
                "task": "anomaly_detection",
                "anomalies_found": 0,
                "message": "All clear — no cost anomalies detected.",
            }),
        }

    logger.info("%d anomaly(ies) found. Dispatching alerts.", len(anomalies))

    dispatcher = NotificationDispatcher()
    dispatch_results = dispatcher.alert_anomalies(anomalies)

    return {
        "statusCode": 200,
        "body": json.dumps({
            "task": "anomaly_detection",
            "anomalies_found": len(anomalies),
            "anomalies": [
                {
                    "date": a.date,
                    "actual_usd": a.actual_usd,
                    "baseline_usd": a.baseline_usd,
                    "delta_pct": a.delta_pct,
                    "severity": a.severity,
                }
                for a in anomalies
            ],
            "notifications_sent": dispatch_results,
        }),
    }


def _run_weekly_report() -> dict:
    """
    Generate weekly cost report and dispatch to all channels.
    Invoked every Monday.
    """
    reporter = WeeklyReporter()
    report = reporter.generate()

    dispatcher = NotificationDispatcher()
    dispatch_results = dispatcher.send_weekly_report(report)

    return {
        "statusCode": 200,
        "body": json.dumps({
            "task": "weekly_report",
            "report": report.to_dict(),
            "notifications_sent": dispatch_results,
        }),
    }
