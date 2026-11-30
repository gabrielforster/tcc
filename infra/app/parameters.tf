# deploy.sh renders every parameter under the prefix into /opt/tcc/.env.

locals {
  plain_parameters = {
    AWS_REGION     = var.region
    S3_BUCKET      = aws_s3_bucket.app.bucket
    APP_DOMAIN     = var.app_domain
    RTC_DOMAIN     = var.rtc_domain
    TURN_DOMAIN    = var.turn_domain
    GRAFANA_DOMAIN = var.grafana_domain
    LLM_PROVIDER   = var.llm_provider
    LLM_MODEL      = var.llm_model
    DATA_SOURCE    = "synthetic"
  }

  # Values are set out of band with `aws ssm put-parameter --overwrite`.
  secret_parameters = toset([
    "ANTHROPIC_API_KEY",
    "LLM_API_KEY",
    "ANONYMIZATION_SALT",
    "LIVEKIT_API_KEY",
    "LIVEKIT_API_SECRET",
    "POSTGRES_PASSWORD",
    "GRAFANA_ADMIN_PASSWORD",
    "GRAFANA_VIEWER_PASSWORD",
  ])
}

resource "aws_ssm_parameter" "plain" {
  for_each = local.plain_parameters

  name = "${local.param_prefix}/${each.key}"
  type = "String"
  # Visible so a change is readable in the PR plan.
  insecure_value = each.value
}

resource "aws_ssm_parameter" "secret" {
  for_each = local.secret_parameters

  name = "${local.param_prefix}/${each.key}"
  type = "SecureString"
  # deploy.sh matches this exact value.
  value = "placeholder-set-me-with-aws-ssm-put-parameter"

  # Keeps the next apply from writing the placeholder back over the real value.
  lifecycle {
    ignore_changes = [value]
  }
}
