terraform {
  required_version = ">= 1.10"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.29"
    }
  }

  # State lives in the R2 bucket usnm-tfstate. R2 speaks the S3 API: the access key id is the Cloudflare API
  # token's id and the secret is the SHA-256 of the token's value (AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY).
  # The endpoint carries the account id, which stays out of the repository: `terraform init` takes it from
  # backend.hcl, which the workflow writes (README.md, "Running it").
  backend "s3" {
    bucket                      = "usnm-tfstate"
    key                         = "cloudflare/terraform.tfstate"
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
