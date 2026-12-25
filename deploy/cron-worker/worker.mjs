// Zero-dependency Cloudflare Worker Cron Trigger for RPCVitals live-refresh.

const GITHUB_API = "https://api.github.com";
const DEFAULT_MIN_INTERVAL_MINUTES = 90;
const PLACEHOLDER_OWNERS = new Set(["", "CHANGE_ME", "rpcvitals-org"]);
const ACTIVE_STATUSES = new Set(["in_progress", "queued", "waiting"]);

export function isPlaceholderOwner(owner) {
  return PLACEHOLDER_OWNERS.has(String(owner || "").trim());
}

function parseMinInterval(raw) {
  const n = Number.parseFloat(String(raw ?? ""));
  return Number.isFinite(n) && n > 0 ? n : DEFAULT_MIN_INTERVAL_MINUTES;
}

export async function dispatchLiveRefresh(env, { fetchImpl = fetch, nowMs = Date.now() } = {}) {
  const token = String(env?.GH_DISPATCH_TOKEN || "").trim();
  if (!token) {
    return { dispatched: false, reason: "missing_token" };
  }

  const owner = String(env?.GH_OWNER || "").trim();
  const repo = String(env?.GH_REPO || "").trim();
  const workflowFile = String(env?.GH_WORKFLOW_FILE || "").trim();
  const ref = String(env?.GH_REF || "").trim();
  if (isPlaceholderOwner(owner) || !repo || !workflowFile || !ref) {
    return { dispatched: false, reason: "missing_config" };
  }

  const minIntervalMinutes = parseMinInterval(env?.MIN_INTERVAL_MINUTES);
  const headers = {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${token}`,
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "rpcvitals-cron-trigger/1.0",
  };

  const base = `${GITHUB_API}/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/actions/workflows/${encodeURIComponent(workflowFile)}`;
  const runsUrl = `${base}/runs?branch=${encodeURIComponent(ref)}&per_page=5`;
  const runsRes = await fetchImpl(runsUrl, { method: "GET", headers });

  if (runsRes.status === 401 || runsRes.status === 403) {
    throw new Error(`GitHub runs check failed: HTTP ${runsRes.status}`);
  }

  if (runsRes.status === 200) {
    const payload = await runsRes.json();
    const runs = Array.isArray(payload?.workflow_runs) ? payload.workflow_runs : [];
    const active = runs.find((r) => ACTIVE_STATUSES.has(r?.status));
    if (active) {
      return { dispatched: false, reason: "already_running", runId: active.id };
    }
    const latestSuccess = runs.find((r) => r?.conclusion === "success" && r?.created_at);
    if (latestSuccess) {
      const createdMs = Date.parse(latestSuccess.created_at);
      if (Number.isFinite(createdMs)) {
        const ageMinutes = (nowMs - createdMs) / 60000;
        if (ageMinutes >= 0 && ageMinutes < minIntervalMinutes) {
          return { dispatched: false, reason: "recent_success", ageMinutes: Math.round(ageMinutes) };
        }
      }
    }
  } else {
    console.warn(`[cron-trigger] runs check returned HTTP ${runsRes.status}; proceeding to dispatch`);
  }

  const dispatchRes = await fetchImpl(`${base}/dispatches`, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify({ ref }),
  });

  if (dispatchRes.status === 204 || dispatchRes.ok) {
    return { dispatched: true, status: dispatchRes.status };
  }
  throw new Error(`GitHub dispatch failed: HTTP ${dispatchRes.status}`);
}

export default {
  async fetch() {
    return new Response("Not Found", { status: 404 });
  },
  async scheduled(_controller, env, ctx) {
    const task = (async () => {
      const res = await dispatchLiveRefresh(env);
      console.log(JSON.stringify({ event: "rpcvitals_cron_tick", ...res }));
      if (res.reason === "missing_token" || res.reason === "missing_config") {
        console.error(`[cron-trigger] skipped: ${res.reason}`);
      }
    })();
    if (ctx && typeof ctx.waitUntil === "function") {
      ctx.waitUntil(task);
    } else {
      await task;
    }
  },
};
