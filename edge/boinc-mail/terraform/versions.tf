terraform {
  required_version = ">= 1.10"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.29"
    }
  }

  # State lives in the R2 bucket usnm-tfstate, beside infra/cloudflare's. The endpoint carries the account id,
  # which stays out of the repository: `terraform init` takes it from backend.hcl (../README.md).
  backend "s3" {
    bucket                      = "usnm-tfstate"
    key                         = "boinc-mail/terraform.tfstate"
    region                      = "auto"
    use_path_style              = true
    use_lockfile                = true
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_s3_checksum            = true
  }
}

# Reads CLOUDFLARE_API_TOKEN from the environment.
provider "cloudflare" {}
