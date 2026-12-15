lambda_name     = "ebird-mcp-prod"
stage_name      = "prod"
aws_region      = "us-west-2"
config_file     = "config.yaml"

# Lambda settings — overridden by config.yaml:aws.* if set there.
lambda_memory = 512
# Kept in sync with config.yaml, which WINS for this variable (main.tf reads
# `local.config.aws.lambda_timeout` first and only falls back to this var).
# 28s sits just under API Gateway's hard, non-adjustable 29s integration
# timeout so the Lambda self-terminates before the gateway gives up.
lambda_timeout = 28

# Capacity sized to measured traffic, not to a viral spike.
#
# Concurrent Lambdas. Over the 14 days to 2026-12-14 prod never ran more than
# 2 at once and was never throttled; 10 leaves five times that, and at
# ~1.5s per call is ~6 rps, just above the stage throttle below.
lambda_reserved_concurrency = 10

# API Gateway throttling.
#
# api_rate_limit / api_burst_limit are the stage-wide throttle and ARE
# enforced, across all callers. They are the real ceiling on request volume
# and so on the worst-case bill: 5 rps is ~430k requests/day. Measured prod
# traffic is about 1,000 requests/day, and its busiest 15 minutes in the
# 14 days to 2026-12-14 averaged 0.3 rps. Raise these deliberately if real
# traffic grows; a throttled caller gets HTTP 429.
#
# api_quota_limit is NOT enforced. It sets a usage-plan quota, and API
# Gateway applies usage plans only to requests carrying an API key; this
# endpoint is keyless. See the usage plan in api_gateway.tf.
api_quota_limit = 50000
api_rate_limit  = 5
api_burst_limit = 10

# WAF per-IP rate (rolling 5-minute window).
#
# 50 / 5min = 10 req/min per IP. Sized against the *upstream* eBird quota
# (1000 calls/day), NOT against AWS-side capacity. At 10 req/min one IP
# could in theory drain the entire daily eBird budget in ~100 minutes —
# already much friendlier than the previous 1000/5min cap, which let a
# single IP drain the budget in five minutes. Real conversational use
# (one MCP call per LLM turn) is well under one req/min, so this is not
# a user-visible limit for legitimate clients.
#
# If a single IP needs more headroom (e.g. a partner running batch jobs),
# raise this deliberately and coordinate with them, or have them
# self-host via scripts/deploy.sh.
waf_rate_limit_per_5min = 50

# Custom domain for the API Gateway. Setting this triggers:
#   - ACM cert issuance (DNS-validated, in us-west-2)
#   - aws_api_gateway_domain_name + base path mapping
#   - Two outputs you must wire up at DreamHost manually:
#       acm_validation_cname_name / _value  (validates the cert)
#       custom_domain_target                (routes ebird.codeforanchorage.org -> API GW)
# Final URL will be: https://ebird.codeforanchorage.org/mcp
custom_domain = "ebird.codeforanchorage.org"

# Optional: route CloudWatch alarms to an SNS topic so on-call gets paged.
# Create the topic once with:
#   aws sns create-topic --name ebird-mcp-alarms --region us-west-2
#   aws sns subscribe --topic-arn <arn> --protocol email \
#       --notification-endpoint you@example.com
# Then uncomment and set:
# alarm_sns_topic_arn = "arn:aws:sns:us-west-2:<ACCOUNT_ID>:ebird-mcp-alarms"

# Use the fleet-wide WAF instead of a dedicated ACL for this MCP. A dedicated
# ACL costs ~$8/mo in fixed AWS charges regardless of traffic; the shared ACL
# keeps this MCP's 50/5min limit as its own counter, aggregated on
# (IP, Host) so it stays independent of the other MCPs sharing that limit.
#
# The effective limit now lives in mcp-stats' `fleet_waf_members` under the key
# `ebird` — change it there, not here. The rate-limit value above is retained
# so that rolling back (use_shared_waf = false) restores the original limit.
# See mcp-stats/docs/waf-consolidation.md.
use_shared_waf = true
