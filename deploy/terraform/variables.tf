# RPCVitals (Core RPC Vitals) multi-cloud deployment inputs.
# Cloud API credentials are NEVER Terraform variables: export DIGITALOCEAN_TOKEN,
# VULTR_API_KEY and CLOUDFLARE_API_TOKEN in the operator shell instead.

variable "project" {
  description = "Resource name prefix."
  type        = string
  default     = "rpcvitals"
}

variable "env_tag" {
  description = "Monitoring/alerting isolation label value (env=<value>)."
  type        = string
  default     = "rpcvitals-prod"
}

variable "admin_ssh_cidrs" {
  description = "Management SSH allowlist (CIDR). The only inbound rule on every host."
  type        = list(string)

  validation {
    condition = length(var.admin_ssh_cidrs) > 0 && alltrue([
      for c in var.admin_ssh_cidrs : can(cidrhost(c, 0)) && !contains(["0.0.0.0/0", "::/0"], c)
    ])
    error_message = "admin_ssh_cidrs must be non-empty, valid CIDRs and must not open SSH to the whole internet."
  }
}

variable "ssh_public_key" {
  description = "Operator SSH public key (ecdsa-sha2-nistp384 recommended)."
  type        = string
}

variable "do_probe_regions" {
  description = "DigitalOcean probe regions -> public probe id / disclosure label."
  type        = map(object({ probe_id = string, label = string }))
  default = {
    fra1 = { probe_id = "eu-fra", label = "Frankfurt" }
    sgp1 = { probe_id = "ap-sin", label = "Singapore" }
    syd1 = { probe_id = "oc-syd", label = "Sydney" }
  }
}

variable "vultr_probe_regions" {
  description = "Vultr probe regions -> public probe id / disclosure label."
  type        = map(object({ probe_id = string, label = string }))
  default = {
    ewr = { probe_id = "na-ewr", label = "Newark (US-East)" }
    sjc = { probe_id = "na-sjc", label = "San Jose" }
    nrt = { probe_id = "ap-nrt", label = "Tokyo" }
    icn = { probe_id = "ap-sel", label = "Seoul" }
    gru = { probe_id = "sa-gru", label = "Sao Paulo" }
  }
}

variable "do_image" {
  description = "DigitalOcean base image slug."
  type        = string
  default     = "debian-12-x64"
}

variable "do_probe_size" {
  description = "DigitalOcean probe droplet size."
  type        = string
  default     = "s-1vcpu-512mb-10gb"
}

variable "vultr_probe_plan" {
  description = "Vultr probe plan."
  type        = string
  default     = "vc2-1c-1gb"
}

variable "vultr_os_id" {
  description = "Vultr OS id (2136 = Debian 12 x64)."
  type        = number
  default     = 2136
}

variable "aggregator_region" {
  description = "DigitalOcean region of the single independent aggregator VPS."
  type        = string
  default     = "fra1"
}

variable "aggregator_node_version" {
  description = "Official Node.js release installed on the aggregator (requires >= 22.24.0; never Debian apt Node 18)."
  type        = string
  default     = "22.24.0"

  validation {
    condition = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.aggregator_node_version)) && try(
      tonumber(split(".", var.aggregator_node_version)[0]) > 22 || (
        tonumber(split(".", var.aggregator_node_version)[0]) == 22 &&
        tonumber(split(".", var.aggregator_node_version)[1]) >= 24
      ), false)
    error_message = "aggregator_node_version must be an exact x.y.z release >= 22.24.0."
  }
}

variable "wrangler_version" {
  description = "Exact wrangler pin installed per service user on the aggregator."
  type        = string
  default     = "4.176.0"

  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.wrangler_version))
    error_message = "wrangler_version must be an exact x.y.z pin (no ranges)."
  }
}

variable "aggregator_size" {
  description = "Aggregator droplet size (SQLite 30d rolling + static materialization)."
  type        = string
  default     = "s-1vcpu-1gb"
}

variable "cloudflare_account_id" {
  description = "Independent Cloudflare account id (never shared with any benchmarked provider)."
  type        = string
}

variable "cloudflare_zone_id" {
  description = "Zone id of the independent brand domain."
  type        = string
}

variable "public_domain" {
  description = "Canonical production entry https://<public_domain> served by Cloudflare Pages (TLS 1.3 only)."
  type        = string
  default     = "rpcvitals.com"
}

variable "redirect_hosts" {
  description = "Hosts 301-redirected (full path + query) to https://<public_domain> -> zone id (\"\" = cloudflare_zone_id)."
  type        = map(string)
  default     = { "www.rpcvitals.com" = "", "rpcvitals.org" = "", "rpcvitals.io" = "" }

  validation {
    condition = !contains(keys(var.redirect_hosts), var.public_domain) && alltrue([
      for h, z in var.redirect_hosts : z != "" || endswith(h, ".${var.public_domain}")
    ])
    error_message = "redirect_hosts must not contain public_domain; hosts outside it (rpcvitals.org / .io) need their own zone id."
  }
}

variable "pages_project_name" {
  description = "Cloudflare Pages project (direct upload, no git integration)."
  type        = string
  default     = "rpcvitals"
}

variable "pages_production_branch" {
  description = "Pages production branch; any other branch deploys to an Access-protected *.pages.dev preview."
  type        = string
  default     = "main"
}

variable "preview_access_emails" {
  description = "Operator emails allowed through Cloudflare Access on *.pages.dev previews (neutral domain mailboxes only)."
  type        = list(string)

  validation {
    condition = length(var.preview_access_emails) > 0 && alltrue([
      for e in var.preview_access_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[a-z]{2,}$", e))
    ])
    error_message = "preview_access_emails must list at least one valid email address."
  }
}

variable "preview_access_session_duration" {
  description = "Cloudflare Access session lifetime for preview viewers."
  type        = string
  default     = "8h"
}

variable "attach_public_domain" {
  description = "Bind public_domain to Pages. Keep false during the 72h private acceptance."
  type        = bool
  default     = false
}

variable "ingest_bucket_name" {
  description = "Private R2 bucket receiving raw probe uploads (push-only)."
  type        = string
  default     = "rpcvitals-ingest"
}

variable "evidence_bucket_name" {
  description = "Public R2 bucket holding redacted .jsonl evidence."
  type        = string
  default     = "rpcvitals-evidence"
}

variable "r2_location" {
  description = "R2 location hint."
  type        = string
  default     = "WEUR"
}
