"""
tests/test_notifier.py
Unit tests for Slack and SNS notifiers.
No real HTTP calls or AWS API calls are made.
"""

import json
import pytest
from unittest.mock import MagicMock, patch

from src.detector import Anomaly
from src.notifier import SlackNotifier, SNSNotifier, NotificationDispatcher
from src.reporter import WeeklyReport


# ── Fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture
def sample_anomaly() -> Anomaly:
    return Anomaly(
        date="2024-01-15",
        actual_usd=1500.0,
        baseline_usd=1000.0,
        delta_usd=500.0,
        delta_pct=50.0,
        z_score=2.8,
        top_services=[("Amazon EC2", 900.0), ("Amazon RDS", 600.0)],
        severity="HIGH",
    )


@pytest.fixture
def sample_report() -> WeeklyReport:
    return WeeklyReport(
        week_start="2024-01-08",
        week_end="2024-01-14",
        total_usd=7000.0,
        daily_average_usd=1000.0,
        projected_monthly_usd=30000.0,
        prev_week_total_usd=6000.0,
        week_on_week_delta_usd=1000.0,
        week_on_week_delta_pct=16.7,
        daily_costs=[{"date": "2024-01-08", "total_usd": 1000.0}],
        top_services=[("Amazon EC2", 4000.0), ("Amazon RDS", 2000.0), ("Amazon S3", 1000.0)],
        most_expensive_day={"date": "2024-01-12", "total_usd": 1200.0},
        cheapest_day={"date": "2024-01-08", "total_usd": 800.0},
        anomalies_this_week=[],
    )


# ── SlackNotifier tests ────────────────────────────────────────────────────────

class TestSlackNotifier:

    def test_no_webhook_returns_false(self, sample_anomaly):
        notifier = SlackNotifier(webhook_url="")
        result = notifier.send_anomaly_alert(sample_anomaly)
        assert result is False

    @patch("src.notifier.urllib.request.urlopen")
    def test_send_anomaly_alert_success(self, mock_urlopen, sample_anomaly):
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status = 200
        mock_resp.read.return_value = b"ok"
        mock_urlopen.return_value = mock_resp

        notifier = SlackNotifier(webhook_url="https://hooks.slack.com/fake")
        result = notifier.send_anomaly_alert(sample_anomaly)

        assert result is True
        call_args = mock_urlopen.call_args
        request_obj = call_args[0][0]
        body = json.loads(request_obj.data.decode())
        assert "attachments" in body
        # Verify severity is in the header
        header_text = body["attachments"][0]["blocks"][0]["text"]["text"]
        assert "HIGH" in header_text

    @patch("src.notifier.urllib.request.urlopen")
    def test_send_weekly_report_success(self, mock_urlopen, sample_report):
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status = 200
        mock_resp.read.return_value = b"ok"
        mock_urlopen.return_value = mock_resp

        notifier = SlackNotifier(webhook_url="https://hooks.slack.com/fake")
        result = notifier.send_weekly_report(sample_report)

        assert result is True
        body = json.loads(mock_urlopen.call_args[0][0].data.decode())
        assert "blocks" in body

    @patch("src.notifier.urllib.request.urlopen")
    def test_slack_http_error_returns_false(self, mock_urlopen, sample_anomaly):
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="", code=400, msg="Bad Request", hdrs={}, fp=None
        )
        notifier = SlackNotifier(webhook_url="https://hooks.slack.com/fake")
        result = notifier.send_anomaly_alert(sample_anomaly)
        assert result is False


# ── SNSNotifier tests ──────────────────────────────────────────────────────────

class TestSNSNotifier:

    def test_no_topic_arn_returns_false(self, sample_anomaly):
        notifier = SNSNotifier(topic_arn="")
        result = notifier.send_anomaly_alert(sample_anomaly)
        assert result is False

    @patch("src.notifier.boto3.client")
    def test_send_anomaly_alert_publishes_to_sns(self, mock_boto, sample_anomaly):
        mock_client = MagicMock()
        mock_boto.return_value = mock_client

        notifier = SNSNotifier(topic_arn="arn:aws:sns:us-east-1:123456789012:alerts")
        result = notifier.send_anomaly_alert(sample_anomaly)

        assert result is True
        mock_client.publish.assert_called_once()
        call_kwargs = mock_client.publish.call_args[1]
        assert "HIGH" in call_kwargs["Subject"]
        assert call_kwargs["MessageStructure"] == "json"

    @patch("src.notifier.boto3.client")
    def test_send_weekly_report_publishes(self, mock_boto, sample_report):
        mock_client = MagicMock()
        mock_boto.return_value = mock_client

        notifier = SNSNotifier(topic_arn="arn:aws:sns:us-east-1:123456789012:alerts")
        result = notifier.send_weekly_report(sample_report)

        assert result is True
        mock_client.publish.assert_called_once()


# ── NotificationDispatcher tests ──────────────────────────────────────────────

class TestNotificationDispatcher:

    @patch("src.notifier.urllib.request.urlopen")
    @patch("src.notifier.boto3.client")
    def test_alert_anomalies_dispatches_to_all(self, mock_boto, mock_urlopen, sample_anomaly):
        mock_client = MagicMock()
        mock_boto.return_value = mock_client

        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status = 200
        mock_resp.read.return_value = b"ok"
        mock_urlopen.return_value = mock_resp

        dispatcher = NotificationDispatcher(
            slack=SlackNotifier(webhook_url="https://hooks.slack.com/fake"),
            sns=SNSNotifier(topic_arn="arn:aws:sns:us-east-1:123:topic"),
        )
        results = dispatcher.alert_anomalies([sample_anomaly])

        assert results["slack"] == 1
        assert results["sns"] == 1

    def test_alert_anomalies_empty_list(self):
        dispatcher = NotificationDispatcher(
            slack=SlackNotifier(webhook_url=""),
            sns=SNSNotifier(topic_arn=""),
        )
        results = dispatcher.alert_anomalies([])
        assert results == {"slack": 0, "sns": 0}
