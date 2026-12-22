terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }

  # Remote state in a private S3 bucket (approved exception to the no-S3 rule),
  # so GitHub Actions can plan and apply against the real infrastructure.
  # bucket and region are passed at init time via -backend-config, keeping the
  # bucket name out of source control. Native S3 lockfiles (use_lockfile)
  # require Terraform >= 1.10 and avoid a DynamoDB lock table.
  backend "s3" {
    key          = "harpy-iac/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project   = var.project_name
      ManagedBy = "terraform"
    }
  }
}
