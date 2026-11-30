# SendCommand is authorized on document and instance: only AWS-RunShellScript, only Project=tcc.
resource "aws_iam_role" "ci_deploy" {
  name                 = "tcc-ci-deploy"
  description          = "GitHub Actions, environment production: run deploy.sh on the tcc instance via SSM."
  assume_role_policy   = data.aws_iam_policy_document.github_trust["deploy"].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "ci_deploy" {
  statement {
    sid       = "RunShellScriptDocument"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ssm:${var.region}::document/AWS-RunShellScript"]
  }

  statement {
    sid       = "OnlyProjectInstances"
    actions   = ["ssm:SendCommand"]
    resources = ["${local.ec2_arn_prefix}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/Project"
      values   = ["tcc"]
    }
  }

  # SSM has no resource-level permissions for reading results.
  statement {
    sid = "CommandResults"
    actions = [
      "ssm:GetCommandInvocation",
      "ssm:ListCommandInvocations",
      "ssm:ListCommands",
    ]
    resources = ["*"]
  }

  # Resolves the instance by tag, so no instance id goes stale in a repo variable.
  statement {
    sid       = "FindInstance"
    actions   = ["ec2:DescribeInstances"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "ci_deploy" {
  name   = "ssm-run-deploy"
  role   = aws_iam_role.ci_deploy.id
  policy = data.aws_iam_policy_document.ci_deploy.json
}
