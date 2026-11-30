terraform {
  # 1.11: S3 backend native locking (`use_lockfile`) is GA.
  required_version = ">= 1.11, < 2.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.73"
    }
  }

  # Backend blocks cannot read variables; keep equal to bootstrap's `state_bucket_name`.
  backend "s3" {
    bucket       = "tcc-tfstate-gabrielforster"
    key          = "app/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}
