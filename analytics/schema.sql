-- RPCVitals first-party, cookie-free analytics (Cloudflare D1 / SQLite). Apply with:
--   wrangler d1 execute <ANALYTICS_DB name> --file analytics/schema.sql
-- Privacy contract (enforced by analytics/event_contract.mjs before any write):
--   * no IP, email, token, query string or user agent is ever stored;
--   * country is the 2-letter edge code ('XX' when unknown); device is a coarse class;
--   * sid is an optional random per-tab id (6-16 [a-z0-9]), never a cookie or fingerprint.
-- All writes use parameterized statements only (`?` bindings), see recordAnalyticsEvent().

-- Aggregated daily counters: one row per distinct dimension tuple, incremented via UPSERT.
-- Bots and agents are counted here too (device = 'bot' / 'agent') so AI-crawler reach stays visible.
CREATE TABLE IF NOT EXISTS daily_rollup (
  day TEXT NOT NULL,          -- UTC day, YYYY-MM-DD
  event TEXT NOT NULL,        -- ALLOWED_EVENTS member
  path TEXT NOT NULL,         -- site path without query/hash, <= 96 chars
  source_type TEXT NOT NULL,  -- organic_search | ai_search | developer_community | social | referral | direct
  source_host TEXT NOT NULL,  -- referrer host (lowercase, no www., '' for direct / same-site)
  campaign TEXT NOT NULL,     -- utm_source/utm_medium/utm_campaign/ref joined by '/', <= 64 chars
  target TEXT NOT NULL,       -- event target (chain, preset, tier, link host+path), <= 64 chars
  country TEXT NOT NULL,      -- ISO 3166-1 alpha-2 or 'XX'
  device TEXT NOT NULL,       -- desktop | mobile | bot | agent | other
  count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, event, path, source_type, source_host, campaign, target, country, device)
);

-- Per-session funnel detail for humans and MCP agents only; pure crawlers never land here.
CREATE TABLE IF NOT EXISTS funnel_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_utc TEXT NOT NULL,       -- server receive time, ISO 8601 UTC (second precision)
  day TEXT NOT NULL,
  sid TEXT NOT NULL,          -- '' when the client sent no valid sid
  event TEXT NOT NULL,
  path TEXT NOT NULL,
  source_type TEXT NOT NULL,
  source_host TEXT NOT NULL,
  campaign TEXT NOT NULL,
  target TEXT NOT NULL,
  country TEXT NOT NULL,
  device TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rollup_day_event ON daily_rollup (day, event);
CREATE INDEX IF NOT EXISTS idx_rollup_source ON daily_rollup (day, source_type, source_host);
CREATE INDEX IF NOT EXISTS idx_funnel_day_sid ON funnel_events (day, sid);
CREATE INDEX IF NOT EXISTS idx_funnel_day_event ON funnel_events (day, event);
