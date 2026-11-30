# Ceiling for every role infra/app creates, so tcc-ci-apply cannot mint an admin role.
# Lives here, outside CI's write reach. SsmAgent is AmazonSSMManagedInstanceCore minus
# its account-wide ssm:GetParameter*.
data "aws_iam_policy_document" "app_boundary" {
  statement {
    sid       = "AppBucketList"
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = [local.app_bucket_arn]
  }

  statement {
    sid       = "AppBucketObjects"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${local.app_bucket_arn}/*"]
  }

  statement {
    sid = "ProjectParameters"
    actions = [
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:GetParametersByPath",
    ]
    resources = [
      "arn:aws:ssm:${var.region}:${local.account_id}:parameter/tcc",
      local.ssm_param_arn,
    ]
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
    sid = "SsmAgent"
    actions = [
      "ssm:DescribeAssociation",
      "ssm:DescribeDocument",
      "ssm:GetDeployablePatchSnapshotForInstance",
      "ssm:GetDocument",
      "ssm:GetManifest",
      "ssm:ListAssociations",
      "ssm:ListInstanceAssociations",
      "ssm:PutComplianceItems",
      "ssm:PutConfigurePackageResult",
      "ssm:PutInventory",
      "ssm:UpdateAssociationStatus",
      "ssm:UpdateInstanceAssociationStatus",
      "ssm:UpdateInstanceInformation",
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
      "ec2messages:AcknowledgeMessage",
      "ec2messages:DeleteMessage",
      "ec2messages:FailMessage",
      "ec2messages:GetEndpoint",
      "ec2messages:GetMessages",
      "ec2messages:SendReply",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_policy" "app_boundary" {
  # Not tcc-app-*: the apply role must not be able to touch its own ceiling.
  name        = "tcc-permissions-boundary"
  description = "Ceiling for roles created by infra/app (tcc-ci-apply may only create roles carrying it)."
  policy      = data.aws_iam_policy_document.app_boundary.json
}
