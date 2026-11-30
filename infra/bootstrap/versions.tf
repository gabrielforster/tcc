terraform {
  # 1.11: S3 backend native locking (`use_lockfile`) is GA.
  required_version = ">= 1.11, < 2.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.73"
    }
  }

  # The first apply uses a local backend, then `init -migrate-state` (README.md).
  # Backend blocks cannot read variables; keep equal to `var.state_bucket_name`.
  backend "s3" {
    bucket       = "tcc-tfstate-gabrielforster"
    key          = "bootstrap/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}
