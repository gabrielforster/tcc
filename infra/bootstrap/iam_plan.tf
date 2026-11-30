# Not ReadOnlyAccess: that reads every bucket's objects and every parameter.
resource "aws_iam_role" "ci_plan" {
  name                 = "tcc-ci-plan"
  description          = "GitHub Actions, pull requests: terraform plan of infra/app (read-only)."
  assume_role_policy   = data.aws_iam_policy_document.github_trust["plan"].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "ci_plan" {
  statement {
    sid       = "StateBucketList"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.state.arn]
  }

  statement {
    sid       = "AppStateRead"
    actions   = ["s3:GetObject"]
    resources = [local.app_state_object]
  }

  # `plan -lock=false` could read a state an apply is halfway through writing.
  statement {
    sid       = "AppStateLock"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = [local.app_state_lockobj]
  }

  # EC2 Describe* has no resource-level permissions.
  statement {
    sid       = "Ec2Read"
    actions   = ["ec2:Describe*"]
    resources = ["*"]
  }

  statement {
    sid     = "IamRead"
    actions = ["iam:Get*", "iam:List*"]
    resources = [
      local.app_role_arn,
      local.app_profile_arn,
      aws_iam_policy.app_boundary.arn,
      local.ssm_managed_policy_arn,
    ]
  }

  # Bucket ARN only: s3:Get* reads configuration, never an object.
  statement {
    sid       = "AppBucketConfigRead"
    actions   = ["s3:Get*", "s3:ListBucket"]
    resources = [local.app_bucket_arn]
  }

  statement {
    sid       = "ParametersList"
    actions   = ["ssm:DescribeParameters"]
    resources = ["*"]
  }

  # The provider reads SecureStrings decrypted. Accepted: fork PRs get no token, and the
  # same values are in the state this role reads anyway.
  statement {
    sid       = "ParametersRead"
    actions   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:ListTagsForResource"]
    resources = [local.ssm_param_arn]
  }

  statement {
    sid       = "DecryptSecureStringsViaSsm"
    actions   = ["kms:Decrypt"]
    resources = ["arn:aws:kms:${var.region}:${local.account_id}:key/*"]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid       = "BudgetRead"
    actions   = ["budgets:ViewBudget", "budgets:ListTagsForResource"]
    resources = [local.budget_arn]
  }
}

resource "aws_iam_role_policy" "ci_plan" {
  name   = "terraform-plan-app"
  role   = aws_iam_role.ci_plan.id
  policy = data.aws_iam_policy_document.ci_plan.json
}
