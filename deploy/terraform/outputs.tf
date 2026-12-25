# Public disclosure (cloud + region only, no addresses) vs. operator-only SSH targets.

output "probe_disclosure" {
  description = "Publishable probe inventory: probe id -> cloud / region / label."
  value = merge(
    { for slug, r in var.do_probe_regions : r.probe_id => { cloud = "DigitalOcean", region = slug, label = r.label } },
    { for slug, r in var.vultr_probe_regions : r.probe_id => { cloud = "Vultr", region = slug, label = r.label } },
  )
}

output "ssh_targets" {
  description = "Operator-only host addresses for bootstrap. Never paste into the repository."
  sensitive   = true
  value = merge(
    { for slug, r in var.do_probe_regions : r.probe_id => digitalocean_droplet.probe[slug].ipv4_address },
    { for slug, r in var.vultr_probe_regions : r.probe_id => vultr_instance.probe[slug].main_ip },
    { aggregator = digitalocean_droplet.aggregator.ipv4_address },
  )
}

output "pages_project" {
  description = "Cloudflare Pages project name and *.pages.dev hostname (preview only, never the public entry)."
  value = {
    name      = cloudflare_pages_project.site.name
    subdomain = cloudflare_pages_project.site.subdomain
  }
}

output "r2_buckets" {
  description = "Private ingest bucket and public redacted evidence bucket."
  value = {
    ingest   = cloudflare_r2_bucket.ingest.name
    evidence = cloudflare_r2_bucket.evidence.name
  }
}

output "zone_min_tls_version" {
  description = "Enforced minimum TLS version per independent zone (primary + redirect-only)."
  value       = { for z, s in cloudflare_zone_settings_override.tls13_only : z => s.settings[0].min_tls_version }
}

output "canonical_redirects" {
  description = "Hosts permanently 301-redirected (full path + query) to the production entry."
  value = {
    target = "https://${var.public_domain}"
    hosts  = sort(keys(var.redirect_hosts))
    active = var.attach_public_domain
  }
}

output "production_entry" {
  description = "The only public entry: custom domain bound to Pages on the independent Cloudflare zone (TLS 1.3 only)."
  value = {
    url             = "https://${var.public_domain}"
    zone_id         = var.cloudflare_zone_id
    min_tls_version = cloudflare_zone_settings_override.tls13_only[var.cloudflare_zone_id].settings[0].min_tls_version
    attached        = var.attach_public_domain
    status          = var.attach_public_domain ? "custom domain bound (TLS 1.3 only)" : "private acceptance: previews only"
  }
}

output "preview_access" {
  description = "Cloudflare Access guarding every non-production *.pages.dev preview (allowlist size only, no emails)."
  value = {
    domain             = cloudflare_zero_trust_access_application.pages_preview.domain
    application_id     = cloudflare_zero_trust_access_application.pages_preview.id
    allowed_identities = length(var.preview_access_emails)
  }
}
