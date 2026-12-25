// Offline unit tests for deploy/cron-worker/worker.mjs: node --test tests/cron_worker.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { dispatchLiveRefresh, isPlaceholderOwner } from "../deploy/cron-worker/worker.mjs";

const TEST_TOKEN = ["rv", "test", "pat"].join("_");
const NOW_MS = Date.UTC(2026, 11, 20, 6, 17, 0);

function baseEnv(overrides = {}) {
  return {
    GH_DISPATCH_TOKEN: TEST_TOKEN,
    GH_OWNER: "example-org",
    GH_REPO: "rpcvitals",
    GH_WORKFLOW_FILE: "live-refresh.yml",
    GH_REF: "main",
    MIN_INTERVAL_MINUTES: "90",
    ...overrides,
  };
}

test("missing GH_DISPATCH_TOKEN fails closed with zero fetch calls", async () => {
  let calls = 0;
  const res = await dispatchLiveRefresh(baseEnv({ GH_DISPATCH_TOKEN: "" }), {
    fetchImpl: async () => {
      calls += 1;
      return new Response("", { status: 204 });
    },
    nowMs: NOW_MS,
  });
  assert.deepEqual(res, { dispatched: false, reason: "missing_token" });
  assert.equal(calls, 0);
});

test("placeholder or missing GH_OWNER fails closed with zero fetch calls", async () => {
  assert.equal(isPlaceholderOwner("CHANGE_ME"), true);
  assert.equal(isPlaceholderOwner(""), true);
  assert.equal(isPlaceholderOwner("example-org"), false);

  for (const owner of ["CHANGE_ME", ""]) {
    let calls = 0;
    const res = await dispatchLiveRefresh(baseEnv({ GH_OWNER: owner }), {
      fetchImpl: async () => {
        calls += 1;
        return new Response("", { status: 204 });
      },
      nowMs: NOW_MS,
    });
    assert.deepEqual(res, { dispatched: false, reason: "missing_config" });
    assert.equal(calls, 0);
  }
});

test("skips dispatch when a workflow run is already in_progress", async () => {
  const seen = [];
  const res = await dispatchLiveRefresh(baseEnv(), {
    fetchImpl: async (url, init) => {
      seen.push({ url, method: init.method });
      return new Response(
        JSON.stringify({ workflow_runs: [{ id: 9001, status: "in_progress", conclusion: null }] }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    },
    nowMs: NOW_MS,
  });
  assert.deepEqual(res, { dispatched: false, reason: "already_running", runId: 9001 });
  assert.equal(seen.length, 1);
  assert.equal(seen[0].method, "GET");
});

test("skips dispatch when latest successful run is within MIN_INTERVAL_MINUTES", async () => {
  const thirtyMinsAgo = new Date(NOW_MS - 30 * 60 * 1000).toISOString();
  const seen = [];
  const res = await dispatchLiveRefresh(baseEnv(), {
    fetchImpl: async (url, init) => {
      seen.push({ url, method: init.method });
      return new Response(
        JSON.stringify({
          workflow_runs: [{ id: 9002, status: "completed", conclusion: "success", created_at: thirtyMinsAgo }],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    },
    nowMs: NOW_MS,
  });
  assert.deepEqual(res, { dispatched: false, reason: "recent_success", ageMinutes: 30 });
  assert.equal(seen.length, 1);
});

test("dispatches workflow when latest successful run is older than MIN_INTERVAL_MINUTES", async () => {
  const oldRun = new Date(NOW_MS - 125 * 60 * 1000).toISOString();
  const seen = [];
  const res = await dispatchLiveRefresh(baseEnv(), {
    fetchImpl: async (url, init) => {
      seen.push({ url, method: init.method, headers: init.headers, body: init.body });
      if (init.method === "GET") {
        return new Response(
          JSON.stringify({
            workflow_runs: [{ id: 9003, status: "completed", conclusion: "success", created_at: oldRun }],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      return new Response(null, { status: 204 });
    },
    nowMs: NOW_MS,
  });

  assert.deepEqual(res, { dispatched: true, status: 204 });
  assert.equal(seen.length, 2);
  assert.equal(
    seen[1].url,
    "https://api.github.com/repos/example-org/rpcvitals/actions/workflows/live-refresh.yml/dispatches",
  );
  assert.equal(seen[1].method, "POST");
  assert.equal(seen[1].body, JSON.stringify({ ref: "main" }));
  assert.equal(seen[1].headers.Accept, "application/vnd.github+json");
  assert.equal(seen[1].headers["X-GitHub-Api-Version"], "2022-11-28");
  assert.equal(seen[1].headers.Authorization, `Bearer ${TEST_TOKEN}`);
});

test("throws on GitHub 403 without leaking token in error message", async () => {
  const oldRun = new Date(NOW_MS - 180 * 60 * 1000).toISOString();
  await assert.rejects(
    async () => {
      await dispatchLiveRefresh(baseEnv(), {
        fetchImpl: async (_url, init) => {
          if (init.method === "GET") {
            return new Response(
              JSON.stringify({
                workflow_runs: [{ id: 9004, status: "completed", conclusion: "success", created_at: oldRun }],
              }),
              { status: 200, headers: { "content-type": "application/json" } },
            );
          }
          return new Response("forbidden", { status: 403 });
        },
        nowMs: NOW_MS,
      });
    },
    (err) => {
      assert.match(err.message, /403/);
      assert.equal(err.message.includes(TEST_TOKEN), false);
      return true;
    },
  );
});

test("default worker fetch handler returns 404 for any HTTP request", async () => {
  const res = await worker.fetch(new Request("https://rpcvitals.com/"));
  assert.equal(res.status, 404);
});
