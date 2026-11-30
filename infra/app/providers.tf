provider "aws" {
  region = var.region

  # tcc-ci-apply may only create or change EC2 resources tagged Project=tcc.
  default_tags {
    tags = {
      Project     = "tcc"
      Environment = "prod"
      ManagedBy   = "terraform"
    }
  }
}

data "aws_caller_identity" "current" {}
