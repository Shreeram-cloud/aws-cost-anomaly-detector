# aws-cost-anomaly-detector

A Python tool that detects AWS cost anomalies using statistical z-score analysis, generates weekly cost reports, and dispatches alerts to **Slack** and **AWS SNS**.

Deploys as an **AWS Lambda** function triggered by EventBridge on a daily schedule. No third-party monitoring services required — runs entirely within your AWS account.

Inspired by real cost optimisation work delivering a **35% reduction** in cloud infrastructure costs.

---

## How it works

```
EventBridge (daily cron)
        │
        ▼
  Lambda handler
        │
        ├── detector.py   Pull 30 days of costs from Cost Explorer
        │                 Compute rolling mean + std dev (baseline)
        │                 Z-score each recent day → flag anomalies
        │
        ├── reporter.py   Aggregate weekly totals, WoW delta,
        │                 top services, projected monthly spend
        │
        └── notifier.py   Dispatch to Slack (Block Kit) + SNS (email/SMS)
```

### Anomaly detection algorithm

1. Fetch daily costs for the last 30 days from AWS Cost Explorer
2. Use days 1–27 as the **baseline window** — compute mean and standard deviation
3. For each of the last 3 days, compute: `z_score = (actual - mean) / std_dev`
4. Flag as anomaly if `z_score > 2.0` **OR** `delta_pct > 20%`
5. Severity: LOW (<30%) → MEDIUM (<50%) → HIGH (<100%) → CRITICAL (≥100%)

---

## Project structure

```
aws-cost-anomaly-detector/
├── src/
│   ├── detector.py     Core anomaly detection (Cost Explorer + z-score)
│   ├── reporter.py     Weekly cost report builder
│   └── notifier.py     Slack + SNS dispatcher
├── lambda/
│   └── handler.py      Lambda entry point (routes anomaly_detection / weekly_report)
├── tests/
│   ├── test_detector.py
│   └── test_notifier.py
├── .github/workflows/
│   └── ci-cd.yml       Lint → test → security scan → build → deploy
├── requirements.txt
└── requirements-dev.txt
```

---

## Setup

### Prerequisites
- Python 3.11+
- AWS account with Cost Explorer enabled (there is a small per-API-call cost)
- Lambda function created in AWS console or via Terraform
- SNS topic + Slack Incoming Webhook (optional but recommended)

### IAM permissions for Lambda

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Action": ["ce:GetCostAndUsage"], "Resource": "*" },
    { "Effect": "Allow", "Action": ["sns:Publish"], "Resource": "arn:aws:sns:*:*:*" },
    { "Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], "Resource": "*" }
  ]
}
```

### Environment variables

| Variable | Required | Description |
|----------|----------|-------------|
| `SLACK_WEBHOOK_URL` | Optional | Slack Incoming Webhook URL |
| `SNS_TOPIC_ARN` | Optional | SNS topic for email/SMS alerts |
| `LOOKBACK_DAYS` | Optional | Days of history for baseline (default: 30) |
| `CHECK_DAYS` | Optional | Recent days to check (default: 3) |
| `Z_THRESHOLD` | Optional | Z-score threshold (default: 2.0) |
| `PCT_THRESHOLD` | Optional | Percentage spike threshold (default: 20.0) |

### Run locally

```bash
git clone https://github.com/shreerammk/aws-cost-anomaly-detector
cd aws-cost-anomaly-detector

pip install -r requirements.txt -r requirements-dev.txt

# Set env vars
export SLACK_WEBHOOK_URL="https://hooks.slack.com/services/..."
export SNS_TOPIC_ARN="arn:aws:sns:ap-south-1:123456789012:cost-alerts"
export AWS_DEFAULT_REGION="ap-south-1"

# Run tests
pytest tests/ --cov=src -v

# Invoke locally (needs AWS credentials with ce:GetCostAndUsage)
python -c "
from lambda.handler import lambda_handler
class Ctx: aws_request_id = 'local'
print(lambda_handler({'task': 'anomaly_detection'}, Ctx()))
"
```

### Deploy to Lambda manually

```bash
mkdir -p dist/package
pip install -r requirements.txt --target dist/package
cp -r src/ lambda/ dist/package/
cd dist/package && zip -r9 ../lambda-package.zip . && cd ../..

aws lambda update-function-code \
  --function-name cost-anomaly-detector \
  --zip-file fileb://dist/lambda-package.zip
```

Or push to `main` — the GitHub Actions pipeline deploys automatically.

---

## CI/CD pipeline

| Stage | Trigger | What it does |
|-------|---------|--------------|
| Lint + type check | Every PR | Ruff lint/format + Mypy |
| Unit tests | Every PR | Pytest across Python 3.11 + 3.12, 80% coverage required |
| Security scan | Every PR | Bandit (code) + pip-audit (CVEs in dependencies) |
| Build | After tests pass | Zips Lambda package with dependencies |
| Deploy | Merge to main | Updates Lambda code + env vars, smoke tests |
| Anomaly detection | Daily cron | Invokes Lambda directly from GitHub Actions |
| Weekly report | Manual dispatch | Invokes Lambda with weekly_report task |

---

## Tech stack

- **Python 3.12** with type hints throughout
- **boto3** — AWS SDK (Cost Explorer, SNS)
- **AWS Lambda** — serverless execution, no server to manage
- **EventBridge** — cron scheduling
- **Slack Block Kit** — rich alert formatting
- **AWS SNS** — fan-out to email/SMS
- **GitHub Actions** — CI/CD with OIDC auth (no stored AWS keys)
- **Ruff** — linting and formatting
- **Bandit + pip-audit** — security scanning

---

Built by [Shreeram MK](https://www.linkedin.com/in/shreerammk) — DevOps Engineer | AWS Certified Security Specialist
