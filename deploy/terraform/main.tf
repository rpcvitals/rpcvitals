# RPCVitals (Core RPC Vitals): 8 third-party public-cloud probes + 1 independent aggregator + Cloudflare edge.
# Probes and the aggregator are push-only: the sole inbound rule is the management SSH allowlist.

terraform {
  # >= 1.9: variable validations may reference other variables (redirect_hosts vs public_domain).
  required_version = ">= 1.9.0"
  required_providers {
    digitalocean = { source = "digitalocean/digitalocean", version = "~> 2.40" }
    vultr        = { source = "vultr/vultr", version = "~> 2.21" }
    cloudflare   = { source = "cloudflare/cloudflare", version = "~> 4.48" }
  }
}

# Credentials come from DIGITALOCEAN_TOKEN / VULTR_API_KEY / CLOUDFLARE_API_TOKEN.
provider "digitalocean" {}
provider "cloudflare" {}
provider "vultr" {
  rate_limit  = 100
  retry_limit = 3
}

locals {
  vultr_tags = ["env=${var.env_tag}", "app=${var.project}"]
  # Canonical 301 hosts grouped per zone (one dynamic-redirect ruleset per zone); "" = the primary zone.
  redirect_zones = { for h, z in var.redirect_hosts : (z == "" ? var.cloudflare_zone_id : z) => h... }
  cf_zone_ids    = toset(concat([var.cloudflare_zone_id], keys(local.redirect_zones)))
  # No secrets in user data: credentials are delivered later over SSH (0600).
  cloud_init_base = {
    package_update  = true
    package_upgrade = true
    ssh_pwauth      = false
    disable_root    = true
    users = [{ name = "ops", groups = ["sudo"], shell = "/bin/bash", sudo = "ALL=(ALL) NOPASSWD:ALL",
    lock_passwd = true, ssh_authorized_keys = [var.ssh_public_key] }]
    packages = ["chrony", "python3", "git", "curl", "ca-certificates"]
    runcmd   = [["systemctl", "enable", "--now", "chrony"], ["systemctl", "reload", "ssh"]]
  }
  sshd_hardening = {
    path        = "/etc/ssh/sshd_config.d/10-rpcvitals.conf"
    permissions = "0600"
    content     = "PermitRootLogin no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nAllowUsers ops\n"
  }
  # Non-secret runtime pins read by bootstrap-aggregator.sh (official Node tarball, exact wrangler).
  aggregator_runtime = {
    path        = "/etc/rpcvitals/runtime.env"
    permissions = "0644"
    content     = "RPCVITALS_ENV=${var.env_tag}\nNODE_VERSION=${var.aggregator_node_version}\nWRANGLER_VERSION=${var.wrangler_version}\n"
  }
  probe_user_data      = "#cloud-config\n${yamlencode(merge(local.cloud_init_base, { write_files = [local.sshd_hardening] }))}"
  aggregator_user_data = "#cloud-config\n${yamlencode(merge(local.cloud_init_base, { write_files = [local.sshd_hardening, local.aggregator_runtime] }))}"
}

# ---------------------------------------------------------------- DigitalOcean
resource "digitalocean_ssh_key" "admin" {
  name       = "${var.project}-admin"
  public_key = var.ssh_public_key
}

# DigitalOcean tag names cannot contain "=", so the label is rendered env:<value>.
resource "digitalocean_tag" "env" { name = "env:${var.env_tag}" }
resource "digitalocean_tag" "app" { name = var.project }

resource "digitalocean_droplet" "probe" {
  for_each = var.do_probe_regions
  name       = "${var.project}-probe-${each.value.probe_id}"
  region     = each.key
  size       = var.do_probe_size
  image      = var.do_image
  ipv6       = true
  backups    = false
  monitoring = false
  ssh_keys   = [digitalocean_ssh_key.admin.fingerprint]
  tags       = [digitalocean_tag.env.id, digitalocean_tag.app.id, "role-probe"]
  user_data  = local.probe_user_data
}

resource "digitalocean_droplet" "aggregator" {
  name       = "${var.project}-aggregator"
  region     = var.aggregator_region
  size       = var.aggregator_size
  image      = var.do_image
  ipv6       = true
  backups    = false
  monitoring = false
  ssh_keys   = [digitalocean_ssh_key.admin.fingerprint]
  tags       = [digitalocean_tag.env.id, digitalocean_tag.app.id, "role-aggregator"]
  user_data  = local.aggregator_user_data
}

resource "digitalocean_firewall" "mgmt_ssh_only" {
  name = "${var.project}-mgmt-ssh-only"
  tags = [digitalocean_tag.app.id]
  inbound_rule {
    protocol         = "tcp"
    port_range       = "22"
    source_addresses = var.admin_ssh_cidrs
  }
  # Egress only: HTTPS/TCP to probed endpoints and R2, DNS, NTP (chrony) and ICMP.
  dynamic "outbound_rule" {
    for_each = [["tcp", "1-65535"], ["udp", "53"], ["udp", "123"], ["icmp", null]]
    content {
      protocol              = outbound_rule.value[0]
      port_range            = outbound_rule.value[1]
      destination_addresses = ["0.0.0.0/0", "::/0"]
    }
  }
}

# ----------------------------------------------------------------------- Vultr
resource "vultr_ssh_key" "admin" {
  name    = "${var.project}-admin"
  ssh_key = var.ssh_public_key
}

# Vultr firewall groups drop every inbound packet that matches no rule.
resource "vultr_firewall_group" "mgmt_ssh_only" {
  description = "${var.project}-mgmt-ssh-only"
}

resource "vultr_firewall_rule" "admin_ssh" {
  for_each = toset(var.admin_ssh_cidrs)
  firewall_group_id = vultr_firewall_group.mgmt_ssh_only.id
  protocol          = "tcp"
  ip_type           = strcontains(each.value, ":") ? "v6" : "v4"
  subnet            = split("/", each.value)[0]
  subnet_size       = tonumber(split("/", each.value)[1])
  port              = "22"
  notes             = "management ssh allowlist"
}

resource "vultr_instance" "probe" {
  for_each = var.vultr_probe_regions
  label             = "${var.project}-probe-${each.value.probe_id}"
  hostname          = "${var.project}-probe-${each.value.probe_id}"
  region            = each.key
  plan              = var.vultr_probe_plan
  os_id             = var.vultr_os_id
  enable_ipv6       = true
  backups           = "disabled"
  ddos_protection   = false
  activation_email  = false
  ssh_key_ids       = [vultr_ssh_key.admin.id]
  firewall_group_id = vultr_firewall_group.mgmt_ssh_only.id
  tags              = concat(local.vultr_tags, ["role=probe"])
  user_data         = local.probe_user_data
}

# ------------------------------------------------------------------ Cloudflare
# TLS 1.3 security baseline: every independent zone (primary + redirect-only) serves TLS 1.3 only. The production entry is
# public_domain on the primary zone; *.pages.dev is Cloudflare-owned and is never the public entry.
resource "cloudflare_zone_settings_override" "tls13_only" {
  for_each = local.cf_zone_ids
  zone_id  = each.value
  settings {
    min_tls_version          = "1.3"
    tls_1_3                  = "on"
    ssl                      = "strict"
    always_use_https         = "on"
    automatic_https_rewrites = "on"
    security_header {
      enabled            = true
      max_age            = 31536000
      include_subdomains = true
      preload            = false
      nosniff            = true
    }
  }
}

# Permanent 301 of www / alternate brand domains to https://<public_domain>, full path + query preserved.
# Each host needs an orange-cloud DNS record in its zone (see deploy/README.md) for the rule to match.
resource "cloudflare_ruleset" "canonical_301" {
  for_each = var.attach_public_domain ? local.redirect_zones : {}
  zone_id  = each.key
  name     = "${var.project}-canonical-301"
  kind     = "zone"
  phase    = "http_request_dynamic_redirect"
  rules {
    action      = "redirect"
    description = "301 ${join(", ", each.value)} -> https://${var.public_domain}"
    expression  = "(http.host in {${join(" ", [for h in each.value : "\"${h}\""])}})"
    enabled     = true
    action_parameters {
      from_value {
        status_code           = 301
        preserve_query_string = true
        target_url {
          expression = "concat(\"https://${var.public_domain}\", http.request.uri.path)"
        }
      }
    }
  }
}

resource "cloudflare_r2_bucket" "ingest" {
  account_id = var.cloudflare_account_id
  name       = var.ingest_bucket_name
  location   = var.r2_location
}

# Public bucket: only the redacted evidence_public.jsonl is ever written here (publish-pages.sh).
resource "cloudflare_r2_bucket" "evidence" {
  account_id = var.cloudflare_account_id
  name       = var.evidence_bucket_name
  location   = var.r2_location
}

# Direct-upload project: the aggregator publishes dist/ + functions/ (hosted /mcp) after the neutrality gate.
resource "cloudflare_pages_project" "site" {
  account_id        = var.cloudflare_account_id
  name              = var.pages_project_name
  production_branch = var.pages_production_branch
}

resource "cloudflare_pages_domain" "public" {
  count        = var.attach_public_domain ? 1 : 0
  account_id   = var.cloudflare_account_id
  project_name = cloudflare_pages_project.site.name
  domain       = var.public_domain
}

# Non-production branches (*.<project>.pages.dev aliases and per-deployment hashes) are private previews.
resource "cloudflare_zero_trust_access_policy" "preview_operators" {
  account_id       = var.cloudflare_account_id
  name             = "${var.project}-preview-operators"
  decision         = "allow"
  session_duration = var.preview_access_session_duration
  include {
    email = var.preview_access_emails
  }
}

# Application type stays at the provider default (hostname-protected web application).
resource "cloudflare_zero_trust_access_application" "pages_preview" {
  account_id                 = var.cloudflare_account_id
  name                       = "${var.project}-pages-preview"
  domain                     = "*.${cloudflare_pages_project.site.subdomain}"
  session_duration           = var.preview_access_session_duration
  app_launcher_visible       = false
  auto_redirect_to_identity  = false
  enable_binding_cookie      = true
  http_only_cookie_attribute = true
  same_site_cookie_attribute = "lax"
  policies                   = [cloudflare_zero_trust_access_policy.preview_operators.id]
}
