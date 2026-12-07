# Scoped by EC2 tag Project=tcc, IAM/S3/SSM/budget name prefixes and the boundary.
# Accepted gaps: Describe* is account-wide, and RunInstances side resources cannot be tag-gated.
resource "aws_iam_role" "ci_apply" {
  name                 = "tcc-ci-apply"
  description          = "GitHub Actions, environment production: terraform apply of infra/app."
  assume_role_policy   = data.aws_iam_policy_document.github_trust["apply"].json
  max_session_duration = 3600
}

locals {
  # All accept TagSpecifications, which makes aws:RequestTag usable as the gate.
  ec2_create_actions = [
    "ec2:AllocateAddress",
    "ec2:AuthorizeSecurityGroupEgress",
    "ec2:AuthorizeSecurityGroupIngress",
    "ec2:CreateInternetGateway",
    "ec2:CreateRouteTable",
    "ec2:CreateSecurityGroup",
    "ec2:CreateSubnet",
    "ec2:CreateVolume",
    "ec2:CreateVpc",
    "ec2:RunInstances",
  ]

  # Checked against an existing resource's tag. Creating a subnet, route table or security
  # group is also authorized on the parent VPC, which carries no request tag.
  ec2_tagged_actions = [
    "ec2:AssociateAddress",
    "ec2:AssociateRouteTable",
    "ec2:AttachInternetGateway",
    "ec2:AttachVolume",
    "ec2:AuthorizeSecurityGroupEgress",
    "ec2:AuthorizeSecurityGroupIngress",
    "ec2:CreateRoute",
    "ec2:CreateRouteTable",
    "ec2:CreateSecurityGroup",
    "ec2:CreateSubnet",
    "ec2:DeleteInternetGateway",
    "ec2:DeleteRoute",
    "ec2:DeleteRouteTable",
    "ec2:DeleteSecurityGroup",
    "ec2:DeleteSubnet",
    "ec2:DeleteTags",
    "ec2:DeleteVolume",
    "ec2:DeleteVpc",
    "ec2:DetachInternetGateway",
    "ec2:DetachVolume",
    "ec2:DisassociateAddress",
    "ec2:DisassociateRouteTable",
    "ec2:ModifyInstanceAttribute",
    "ec2:ModifyInstanceCreditSpecification",
    "ec2:ModifyInstanceMetadataOptions",
    "ec2:ModifySecurityGroupRules",
    "ec2:ModifySubnetAttribute",
    "ec2:ModifyVolume",
    "ec2:ModifyVpcAttribute",
    "ec2:ReleaseAddress",
    "ec2:ReplaceRoute",
    "ec2:RevokeSecurityGroupEgress",
    "ec2:RevokeSecurityGroupIngress",
    "ec2:StartInstances",
    "ec2:StopInstances",
    "ec2:TerminateInstances",
    "ec2:UpdateSecurityGroupRuleDescriptionsEgress",
    "ec2:UpdateSecurityGroupRuleDescriptionsIngress",
  ]
}

data "aws_iam_policy_document" "ci_apply" {
  statement {
    sid       = "StateBucketList"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.state.arn]
  }

  statement {
    sid       = "AppStateReadWrite"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = [local.app_state_object]
  }

  statement {
    sid       = "AppStateLock"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = [local.app_state_lockobj]
  }

  statement {
    sid       = "Ec2Read"
    actions   = ["ec2:Describe*"]
    resources = ["*"]
  }

  # Covers the instance; the next statement covers the rest of RunInstances.
  statement {
    sid       = "Ec2CreateTagged"
    actions   = local.ec2_create_actions
    resources = ["${local.ec2_arn_prefix}:*"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/Project"
      values   = ["tcc"]
    }
  }

  # Untaggable, but unusable without the tagged instance above.
  statement {
    sid     = "Ec2RunInstancesSideResources"
    actions = ["ec2:RunInstances"]
    resources = [
      "arn:aws:ec2:${var.region}::image/*",
      "${local.ec2_arn_prefix}:subnet/*",
      "${local.ec2_arn_prefix}:security-group/*",
      "${local.ec2_arn_prefix}:network-interface/*",
      "${local.ec2_arn_prefix}:volume/*",
    ]
  }

  statement {
    sid       = "Ec2TagOnCreate"
    actions   = ["ec2:CreateTags"]
    resources = ["${local.ec2_arn_prefix}:*"]
    condition {
      test     = "StringEquals"
      variable = "ec2:CreateAction"
      # The key holds the bare API name ("CreateVpc"), not the IAM action ("ec2:CreateVpc").
      values = [for action in local.ec2_create_actions : trimprefix(action, "ec2:")]
    }
  }

  statement {
    sid       = "Ec2ManageTagged"
    actions   = concat(local.ec2_tagged_actions, ["ec2:CreateTags"])
    resources = ["${local.ec2_arn_prefix}:*"]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/Project"
      values   = ["tcc"]
    }
  }

  # Authorized alongside the tagged instance/group but not tagged by the provider.
  statement {
    sid = "Ec2UntaggedSubResources"
    actions = [
      "ec2:AssociateAddress",
      "ec2:DisassociateAddress",
      "ec2:AuthorizeSecurityGroupEgress",
      "ec2:AuthorizeSecurityGroupIngress",
      "ec2:ModifySecurityGroupRules",
      "ec2:RevokeSecurityGroupEgress",
      "ec2:RevokeSecurityGroupIngress",
    ]
    resources = [
      "${local.ec2_arn_prefix}:network-interface/*",
      "${local.ec2_arn_prefix}:security-group-rule/*",
    ]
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

  statement {
    sid = "IamRoleWithBoundary"
    actions = [
      "iam:CreateRole",
      "iam:PutRolePermissionsBoundary",
      "iam:PutRolePolicy",
    ]
    resources = [local.app_role_arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = [aws_iam_policy.app_boundary.arn]
    }
  }

  statement {
    sid       = "IamAttachSsmCore"
    actions   = ["iam:AttachRolePolicy", "iam:DetachRolePolicy"]
    resources = [local.app_role_arn]
    condition {
      test     = "ArnEquals"
      variable = "iam:PolicyARN"
      values   = [local.ssm_managed_policy_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = [aws_iam_policy.app_boundary.arn]
    }
  }

  # Deliberately no iam:DeleteRolePermissionsBoundary.
  statement {
    sid = "IamRoleMaintain"
    actions = [
      "iam:DeleteRole",
      "iam:DeleteRolePolicy",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:UpdateRole",
      "iam:UpdateRoleDescription",
    ]
    resources = [local.app_role_arn]
  }

  statement {
    sid = "IamInstanceProfile"
    actions = [
      "iam:AddRoleToInstanceProfile",
      "iam:CreateInstanceProfile",
      "iam:DeleteInstanceProfile",
      "iam:RemoveRoleFromInstanceProfile",
      "iam:TagInstanceProfile",
      "iam:UntagInstanceProfile",
    ]
    resources = [local.app_profile_arn]
  }

  statement {
    sid       = "IamPassInstanceRole"
    actions   = ["iam:PassRole"]
    resources = [local.app_role_arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ec2.amazonaws.com"]
    }
  }

  # Bucket ARN only: no object access to the app's data.
  statement {
    sid = "AppBucketManage"
    actions = [
      "s3:CreateBucket",
      "s3:DeleteBucket",
      "s3:DeleteBucketPolicy",
      "s3:Get*",
      "s3:List*",
      "s3:Put*",
    ]
    resources = [local.app_bucket_arn]
  }

  statement {
    sid       = "ParametersList"
    actions   = ["ssm:DescribeParameters"]
    resources = ["*"]
  }

  statement {
    sid = "ParametersManage"
    actions = [
      "ssm:AddTagsToResource",
      "ssm:DeleteParameter",
      "ssm:DeleteParameters",
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:ListTagsForResource",
      "ssm:PutParameter",
      "ssm:RemoveTagsFromResource",
    ]
    resources = [local.ssm_param_arn]
  }

  statement {
    sid       = "SecureStringsViaSsm"
    actions   = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey"]
    resources = ["arn:aws:kms:${var.region}:${local.account_id}:key/*"]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${var.region}.amazonaws.com"]
    }
  }

  # Creating a budget is budgets:ModifyBudget in IAM.
  statement {
    sid = "BudgetManage"
    actions = [
      "budgets:ListTagsForResource",
      "budgets:ModifyBudget",
      "budgets:TagResource",
      "budgets:UntagResource",
      "budgets:ViewBudget",
    ]
    resources = [local.budget_arn]
  }
}

resource "aws_iam_role_policy" "ci_apply" {
  name   = "terraform-apply-app"
  role   = aws_iam_role.ci_apply.id
  policy = data.aws_iam_policy_document.ci_apply.json
}
