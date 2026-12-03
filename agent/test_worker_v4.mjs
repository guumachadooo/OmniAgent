import test from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const workerPath = fs.existsSync(path.resolve(__dirname, "../worker/cloudflare_live_relay_worker.js"))
  ? path.resolve(__dirname, "../worker/cloudflare_live_relay_worker.js")
  : path.resolve(__dirname, "../docs/cloudflare_live_relay_worker.js");
const workerMod = await import(pathToFileURL(workerPath).href);
const worker = workerMod.default;
const { HubCoordinator } = workerMod;

function makeMockKv() {
  const store = new Map();
  let puts = 0;
  return {
    get putCount() {
      return puts;
    },
    async get(key) {
      return store.has(key) ? store.get(key) : null;
    },
    async put(key, val) {
      puts++;
      store.set(key, String(val));
    },
    async delete(key) {
      store.delete(key);
    },
  };
}

function makeMockDoNamespace(doEnv = {}) {
  const instances = new Map();
  return {
    idFromName(name) {
      return `do-id:${name}`;
    },
    get(id) {
      if (!instances.has(id)) {
        const backing = new Map();
        let lockChain = Promise.resolve();
        const state = {
          backing,
          async blockConcurrencyWhile(fn) {
            const prev = lockChain;
            let release = () => {};
            const gate = new Promise((r) => {
              release = r;
            });
            lockChain = prev.then(() => gate);
            await prev;
            try {
              return await fn();
            } finally {
              release();
            }
          },
          storage: {
            async get(k) {
              return backing.has(k) ? backing.get(k) : undefined;
            },
            async put(k, v) {
              backing.set(k, v);
            },
            async delete(k) {
              backing.delete(k);
            },
          },
        };
        instances.set(id, new HubCoordinator(state, doEnv));
      }
      return instances.get(id);
    },
  };
}

function sha256(text) {
  return crypto.createHash("sha256").update(text).digest("hex");
}

const PAIR_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
const DEV_HASH = sha256(`wake-channel-v2:${PAIR_SECRET}`);
const KNOCK_ID = sha256(`knock-channel-v5:${DEV_HASH}`);
const AGENT_KEY = sha256(`agent-access-v4:${PAIR_SECRET}`);
const TEL_KEY = sha256(`telemetry-access-v3:${PAIR_SECRET}`);
const SAMPLE_PUB_B64 = Buffer.concat([Buffer.from([0x04]), Buffer.alloc(64, 0x42)]).toString("base64");

async function req(env, method, path, headers = {}, body = null) {
  const init = { method, headers: { ...headers } };
  if (body !== null) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const r = await worker.fetch(new Request(`https://relay.example.workers.dev${path}`, init), env);
  return { status: r.status, headers: r.headers, json: await r.json() };
}

test("Worker v6 health reports Hybrid Durable Objects & KV fallback modes accurately", async () => {
  const envKvOnly = { RELAY_KV: makeMockKv() };
  const rKv = await req(envKvOnly, "GET", "/health");
  assert.equal(rKv.status, 200);
  assert.equal(rKv.json.version, 6);
  assert.equal(rKv.json.supportsDurableObjects, false);
  assert.equal(rKv.json.storageMode, "kv_fallback");
  assert.equal(rKv.json.recommendedHeartbeatSec, 180);
  assert.equal(rKv.json.supportsSmartKnock, true);
  assert.equal(rKv.json.supportsOmniAgent, true);
  assert.equal(rKv.json.supportsChunkedBlobs, true);
  assert.equal(rKv.json.supportsSwarmBus, true);
  assert.equal(rKv.json.supportsHotExec, true);
  assert.equal(rKv.json.supportsTelemetry, true);

  const envDo = { RELAY_KV: makeMockKv(), HUB_DO: makeMockDoNamespace() };
  const rDo = await req(envDo, "GET", "/health");
  assert.equal(rDo.status, 200);
  assert.equal(rDo.json.version, 6);
  assert.equal(rDo.json.supportsDurableObjects, true);
  assert.equal(rDo.json.storageMode, "durable_object_sqlite");
  assert.equal(rDo.json.recommendedHeartbeatSec, 60);
});

test("Worker v6 Durable Object handles real-time agent/knock/session with ZERO KV writes while keeping telemetry in KV", async () => {
  const kv = makeMockKv();
  const env = { RELAY_KV: kv, HUB_DO: makeMockDoNamespace() };
  const hAndroid = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY, "X-Agent-Channel": "android" };
  const hPublic = { "X-Knock-Id": KNOCK_ID };
  const hOwner = { "X-Device-Hash": DEV_HASH };

  // Heartbeat + cmd + poll + result all hit HubCoordinator DO -> 0 KV writes!
  assert.equal((await req(env, "POST", "/v1/agent/heartbeat", hAndroid, { hostEnv: "android-companion" })).status, 200);
  assert.equal((await req(env, "POST", "/v1/agent/cmd", hAndroid, { requestId: "do1", envelope: { v: 4, ct: "hi" } })).status, 200);
  const poll = await req(env, "GET", "/v1/agent/poll", hAndroid);
  assert.equal(poll.json.hasCommand, true);
  assert.equal(poll.json.command.requestId, "do1");
  assert.equal((await req(env, "POST", "/v1/agent/result", hAndroid, { requestId: "do1", envelope: { v: 4, ct: "bye" } })).status, 200);
  const res = await req(env, "GET", "/v1/agent/result?requestId=do1", hAndroid);
  assert.equal(res.json.ready, true);
  assert.equal(res.json.result.envelope.ct, "bye");

  // Smart Knock also uses DO -> still 0 KV writes!
  assert.equal((await req(env, "POST", "/v1/knock/request", hPublic, { knockReqId: "do_k1", clientPubKey: SAMPLE_PUB_B64 })).status, 200);
  const kp = await req(env, "GET", "/v1/knock/poll", hOwner);
  assert.equal(kp.json.hasKnock, true);
  assert.equal(kv.putCount, 0);

  // Telemetry still writes to RELAY_KV
  const hTel = { "X-Device-Hash": DEV_HASH, "X-Telemetry-Key": TEL_KEY };
  assert.equal((await req(env, "POST", "/v1/telemetry/upload", hTel, { kind: "summary", content: "{\"ok\":true}" })).status, 200);
  assert.ok(kv.putCount > 0);
});

test("Worker v4 /v1/agent/* multi-channel heartbeat, FIFO queue, and result flow", async () => {
  const env = { RELAY_KV: makeMockKv() };
  const hTermux = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY, "X-Agent-Channel": "termux" };
  const hAndroid = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY, "X-Agent-Channel": "android" };

  assert.equal((await req(env, "POST", "/v1/agent/heartbeat", hTermux, { hostEnv: "debian-proot", securityMode: "smart" })).status, 200);
  assert.equal((await req(env, "POST", "/v1/agent/heartbeat", hAndroid, { hostEnv: "android-companion", securityMode: "smart" })).status, 200);

  const stAll = await req(env, "GET", "/v1/agent/status?all=1", hTermux);
  assert.equal(stAll.json.channels.termux.online, true);
  assert.equal(stAll.json.channels.android.online, true);

  // Queue two commands on termux and verify strict FIFO isolation from android
  assert.equal((await req(env, "POST", "/v1/agent/cmd", hTermux, { requestId: "r1", envelope: { v: 4, ct: "a" } })).status, 200);
  assert.equal((await req(env, "POST", "/v1/agent/cmd", hTermux, { requestId: "r2", envelope: { v: 4, ct: "b" } })).status, 200);

  const pAndroid = await req(env, "GET", "/v1/agent/poll", hAndroid);
  assert.equal(pAndroid.json.hasCommand, false);

  const p1 = await req(env, "GET", "/v1/agent/poll", hTermux);
  assert.equal(p1.json.hasCommand, true);
  assert.equal(p1.json.command.requestId, "r1");
  assert.equal(p1.json.remaining, 1);

  const p2 = await req(env, "GET", "/v1/agent/poll", hTermux);
  assert.equal(p2.json.command.requestId, "r2");

  assert.equal((await req(env, "POST", "/v1/agent/result", hTermux, { requestId: "r1", envelope: { v: 4, ct: "ok" } })).status, 200);
  const res1 = await req(env, "GET", "/v1/agent/result?requestId=r1", hTermux);
  assert.equal(res1.json.ready, true);
  assert.equal(res1.json.result.envelope.ct, "ok");
});

test("Worker v4 /v1/blob/* chunked upload, commit, download, and delete", async () => {
  const env = { RELAY_KV: makeMockKv() };
  const h = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY };

  assert.equal((await req(env, "POST", "/v1/blob/chunk", h, { blobId: "b1", index: 0, data: "PART0_" })).status, 200);
  assert.equal((await req(env, "POST", "/v1/blob/chunk", h, { blobId: "b1", index: 1, data: "PART1" })).status, 200);
  assert.equal((await req(env, "POST", "/v1/blob/commit", h, { blobId: "b1", totalChunks: 2, sha256: "abc", bytes: 11 })).status, 200);

  const meta = await req(env, "GET", "/v1/blob/meta?blobId=b1", h);
  assert.equal(meta.json.meta.totalChunks, 2);
  const c0 = await req(env, "GET", "/v1/blob/chunk?blobId=b1&index=0", h);
  const c1 = await req(env, "GET", "/v1/blob/chunk?blobId=b1&index=1", h);
  assert.equal(c0.json.data + c1.json.data, "PART0_PART1");

  const del = await req(env, "DELETE", "/v1/blob/delete?blobId=b1", h);
  assert.equal(del.json.deletedChunks, 2);
  assert.equal((await req(env, "GET", "/v1/blob/meta?blobId=b1", h)).status, 404);
});

test("Worker v4 /v1/swarm/* enqueue, claim, complete, and clear lifecycle", async () => {
  const env = { RELAY_KV: makeMockKv() };
  const h = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY };

  const enq = await req(env, "POST", "/v1/swarm/enqueue", h, {
    taskId: "t_audit",
    role: "debian-worker",
    title: "Run acoustic check",
    instructions: "Run check_android_cs.py",
  });
  assert.equal(enq.status, 200);
  assert.equal(enq.json.task.status, "pending");

  const clm = await req(env, "POST", "/v1/swarm/claim", h, { workerId: "antigravity-debian", role: "debian-worker" });
  assert.equal(clm.json.claimed, true);
  assert.equal(clm.json.task.taskId, "t_audit");

  const cmp = await req(env, "POST", "/v1/swarm/complete", h, {
    taskId: "t_audit",
    workerId: "antigravity-debian",
    ok: true,
    summary: "All 7 layers PASS (0 errors, 0 warnings)",
  });
  assert.equal(cmp.json.status, "done");

  const full = await req(env, "GET", "/v1/swarm/task?taskId=t_audit", h);
  assert.equal(full.json.task.result.summary, "All 7 layers PASS (0 errors, 0 warnings)");

  const clr = await req(env, "DELETE", "/v1/swarm/clear?doneOnly=1", h);
  assert.equal(clr.json.cleared, 1);
});

test("Worker v4 preserves 100% backwards-compatibility with v3 telemetry & session endpoints", async () => {
  const env = { RELAY_KV: makeMockKv() };
  const hTel = { "X-Device-Hash": DEV_HASH, "X-Telemetry-Key": TEL_KEY };
  assert.equal((await req(env, "POST", "/v1/telemetry/upload", hTel, { kind: "summary", content: "{\"ok\":true}" })).status, 200);
  const tel = await req(env, "GET", "/v1/telemetry/latest?kind=summary", hTel);
  assert.equal(tel.json.content, "{\"ok\":true}");

  const hSess = { "X-Session-Token": "CAV-AAAA-BBBB-CCCC-DDDD-EEEE-FFFF" };
  assert.equal((await req(env, "POST", "/v1/session/open", hSess, { ttlSeconds: 600, maxTier: 2 })).status, 200);
  assert.equal((await req(env, "POST", "/v1/session/cmd", hSess, { cmd: "hot_probe_status", args: {} })).status, 200);
  const poll = await req(env, "GET", "/v1/session/poll", hSess);
  assert.equal(poll.json.command.cmd, "hot_probe_status");
});

test("Worker v5 /v1/knock/* zero-secret ECDH lifecycle, owner X-Device-Hash auth, 409 lock & deny cooldown", async () => {
  const env = { RELAY_KV: makeMockKv() };
  const hPublic = { "X-Knock-Id": KNOCK_ID };
  const hOwner = { "X-Device-Hash": DEV_HASH };

  // 1. Public AI knocks with double-hashed knockId & ephemeral P-256 public key
  const k1 = await req(env, "POST", "/v1/knock/request", hPublic, {
    knockReqId: "k_req_1",
    clientPubKey: SAMPLE_PUB_B64,
    requestedScope: "workspace",
    requestedTier: 2,
    reason: "Connect to S25U",
  });
  assert.equal(k1.status, 200);
  assert.equal(k1.json.knockReqId, "k_req_1");

  // 2. Single-slot lock rejects concurrent knock with 409
  const dup = await req(env, "POST", "/v1/knock/request", hPublic, {
    knockReqId: "k_req_dup",
    clientPubKey: SAMPLE_PUB_B64,
  });
  assert.equal(dup.status, 409);

  // 3. Public caller CANNOT poll or approve (missing X-Device-Hash -> 401)
  assert.equal((await req(env, "GET", "/v1/knock/poll", hPublic)).status, 401);
  assert.equal((await req(env, "POST", "/v1/knock/approve", hPublic, { knockReqId: "k_req_1", serverPubKey: SAMPLE_PUB_B64, encryptedGrant: { v: 4 } })).status, 401);

  // 4. Owner phone polls with X-Device-Hash (Worker derives knockId server-side)
  const p = await req(env, "GET", "/v1/knock/poll", hOwner);
  assert.equal(p.status, 200);
  assert.equal(p.json.hasKnock, true);
  assert.equal(p.json.knock.knockReqId, "k_req_1");

  // 5. Owner approves with E2E encrypted grant
  const app = await req(env, "POST", "/v1/knock/approve", hOwner, {
    knockReqId: "k_req_1",
    serverPubKey: SAMPLE_PUB_B64,
    encryptedGrant: { v: 4, ct: "enc_payload" },
    scope: "workspace",
  });
  assert.equal(app.status, 200);

  // 6. AI receives approved grant once (then auto-deleted from KV -> 404)
  const st1 = await req(env, "GET", "/v1/knock/status?knockReqId=k_req_1", hPublic);
  assert.equal(st1.status, 200);
  assert.equal(st1.json.status, "approved");
  assert.equal(st1.json.encryptedGrant.ct, "enc_payload");
  assert.equal((await req(env, "GET", "/v1/knock/status?knockReqId=k_req_1", hPublic)).status, 404);

  // 7. Deny activates automatic lockout cooldown (429 on subsequent knock)
  const k2 = await req(env, "POST", "/v1/knock/request", hPublic, {
    knockReqId: "k_req_2",
    clientPubKey: SAMPLE_PUB_B64,
  });
  assert.equal(k2.status, 200);
  await req(env, "GET", "/v1/knock/poll", hOwner);
  const den = await req(env, "POST", "/v1/knock/deny", hOwner, { knockReqId: "k_req_2", reason: "Not me", cooldownSeconds: 900 });
  assert.equal(den.status, 200);
  const blocked = await req(env, "POST", "/v1/knock/request", hPublic, {
    knockReqId: "k_req_3",
    clientPubKey: SAMPLE_PUB_B64,
  });
  assert.equal(blocked.status, 429);
});

test("Worker v5 /v1/knock/request enforces 3-per-15-min rate limit", async () => {
  const env = { RELAY_KV: makeMockKv() };
  const hPublic = { "X-Knock-Id": KNOCK_ID };
  const hOwner = { "X-Device-Hash": DEV_HASH };

  for (let i = 1; i <= 3; i++) {
    const r = await req(env, "POST", "/v1/knock/request", hPublic, {
      knockReqId: `rate_${i}`,
      clientPubKey: SAMPLE_PUB_B64,
    });
    assert.equal(r.status, 200);
    await req(env, "GET", "/v1/knock/poll", hOwner);
  }
  const r4 = await req(env, "POST", "/v1/knock/request", hPublic, {
    knockReqId: "rate_4",
    clientPubKey: SAMPLE_PUB_B64,
  });
  assert.equal(r4.status, 429);
});

test("Worker v6.1 preserves 7-day presence history with ageSeconds, standbyReachable & FGS diagnostics when stale", async () => {
  const kv = makeMockKv();
  const env = { RELAY_KV: kv };
  const hAndroid = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY, "X-Agent-Channel": "android" };

  const health = await req(env, "GET", "/health");
  assert.equal(health.json.supportsPresenceHistory, true);
  assert.equal(health.json.presenceOnlineTtlSec, 420);
  assert.equal(health.json.cmdTtlSec, 900);

  // Send heartbeat with FGS/battery diagnostics
  const hb = await req(env, "POST", "/v1/agent/heartbeat", hAndroid, {
    hostEnv: "android-companion",
    device: "Samsung SM-S938B",
    fgsMode: "remoteMessaging",
    batteryUnrestricted: true,
    androidSdk: 35,
    lastExitReason: "clean",
  });
  assert.equal(hb.status, 200);
  assert.equal(hb.json.historyTtlSeconds, 7 * 24 * 3600);

  // Fresh heartbeat -> online: true, standbyReachable: true
  const fresh = await req(env, "GET", "/v1/agent/status?all=1", hAndroid);
  assert.equal(fresh.json.channels.android.online, true);
  assert.equal(fresh.json.channels.android.standbyReachable, true);
  assert.equal(fresh.json.channels.android.fgsMode, "remoteMessaging");
  assert.equal(fresh.json.channels.android.batteryUnrestricted, true);
  assert.equal(fresh.json.channels.android.androidSdk, 35);

  // Simulate heartbeat aged 12 minutes (> 420s online, <= 1800s standbyReachable)
  const bucket = sha256(`${DEV_HASH}:${AGENT_KEY}`);
  const key = `ag:${bucket}:android:presence`;
  const rec = JSON.parse(await kv.get(key));
  rec.lastSeenUtc = new Date(Date.now() - 720 * 1000).toISOString();
  await kv.put(key, JSON.stringify(rec));

  const stale = await req(env, "GET", "/v1/agent/status?all=1", hAndroid);
  assert.equal(stale.json.channels.android.online, false);
  assert.equal(stale.json.channels.android.standbyReachable, true);
  assert.ok(stale.json.channels.android.ageSeconds >= 715);
  assert.equal(stale.json.channels.android.fgsMode, "remoteMessaging");

  // Simulate heartbeat aged 2 hours (> 1800s) -> still keeps lastSeenUtc & device diagnostics
  rec.lastSeenUtc = new Date(Date.now() - 7200 * 1000).toISOString();
  await kv.put(key, JSON.stringify(rec));
  const old = await req(env, "GET", "/v1/agent/status?channel=android", hAndroid);
  assert.equal(old.json.online, false);
  assert.equal(old.json.standbyReachable, false);
  assert.ok(old.json.ageSeconds >= 7195);
  assert.equal(old.json.presence.device, "Samsung SM-S938B");
});

test("Worker v6.2 /v1/vault/* enforces fail-closed 503, E2E ciphertext storage in DO (0 KV writes), no wildcard CORS & 429 lockout", async () => {
  const cfToken = "cf_test_token_1234567890abcdef";
  const authHash = sha256(`cavern-vault-auth-v1:${cfToken}`);

  // 1. Fail-closed 503 when VAULT_AUTH_HASH secret is missing
  const unconfiguredEnv = { RELAY_KV: makeMockKv(), HUB_DO: makeMockDoNamespace({}) };
  const hUnconf = await req(unconfiguredEnv, "GET", "/health");
  assert.equal(hUnconf.json.supportsVault, true);
  assert.equal(hUnconf.json.vaultConfigured, false);
  const st503 = await req(unconfiguredEnv, "GET", "/v1/vault/status", { "X-Vault-Token": cfToken });
  assert.equal(st503.status, 503);

  // 2. Configured DO vault lifecycle (0 KV writes)
  const kv = makeMockKv();
  const doEnv = { VAULT_AUTH_HASH: authHash };
  const env = { RELAY_KV: kv, HUB_DO: makeMockDoNamespace(doEnv), VAULT_AUTH_HASH: authHash };
  const hConf = await req(env, "GET", "/health");
  assert.equal(hConf.json.vaultConfigured, true);

  const authHeaders = { "X-Vault-Token": cfToken };
  const st0 = await req(env, "GET", "/v1/vault/status", authHeaders);
  assert.equal(st0.status, 200);
  assert.equal(st0.json.hasVault, false);
  assert.equal(st0.headers.get("Cache-Control"), "no-store");
  assert.equal(st0.headers.get("X-Content-Type-Options"), "nosniff");
  assert.equal(st0.headers.get("Access-Control-Allow-Origin"), null);

  // Reject invalid envelope
  const badEnv = await req(env, "POST", "/v1/vault/put", authHeaders, { envelope: { v: 1 } });
  assert.equal(badEnv.status, 400);

  // Store valid v4 E2E ciphertext
  const putRes = await req(env, "POST", "/v1/vault/put", authHeaders, {
    keyNames: ["GITHUB_TOKEN", "CAVERN_BRIDGE_PAIR_SECRET", "bad-key-ignored"],
    envelope: { v: 4, gz: true, nonce: "AAAA", ct: "BBBB", tag: "CCCC" },
  });
  assert.equal(putRes.status, 200);
  assert.deepEqual(putRes.json.keyNames, ["GITHUB_TOKEN", "CAVERN_BRIDGE_PAIR_SECRET"]);
  assert.equal(kv.putCount, 0);

  // Read back ciphertext via Authorization: Bearer
  const getRes = await req(env, "GET", "/v1/vault/get", { Authorization: `Bearer ${cfToken}` });
  assert.equal(getRes.status, 200);
  assert.equal(getRes.json.envelope.ct, "BBBB");
  assert.deepEqual(getRes.json.keyNames, ["GITHUB_TOKEN", "CAVERN_BRIDGE_PAIR_SECRET"]);

  // Delete vault -> subsequent GET returns 404
  assert.equal((await req(env, "DELETE", "/v1/vault/delete", authHeaders)).status, 200);
  assert.equal((await req(env, "GET", "/v1/vault/get", authHeaders)).status, 404);

  // 3. Anti-brute-force rate limit: 5 wrong tokens -> 401, 6th -> 429
  for (let i = 0; i < 5; i++) {
    const fail = await req(env, "GET", "/v1/vault/get", { "X-Vault-Token": `wrong_token_attempt_${i}_0000` });
    assert.equal(fail.status, 401);
  }
  const locked = await req(env, "GET", "/v1/vault/get", authHeaders);
  assert.equal(locked.status, 429);
});

test("Worker v6.3 /v1/transcript/* enforces auth, strict v4 E2E (0 plaintext), DO storage (0 KV writes), dedup, replace & X-Ray", async () => {
  const kv = makeMockKv();
  const env = { RELAY_KV: kv, HUB_DO: makeMockDoNamespace() };
  const h = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY };

  const health = await req(env, "GET", "/health");
  assert.equal(health.json.supportsTranscripts, true);

  // Unauthenticated blocked
  assert.equal((await req(env, "GET", "/v1/transcript/list")).status, 401);
  assert.equal((await req(env, "GET", "/v1/transcript/xray", h)).status, 404);

  // Reject non-v4 / plaintext envelope on X-Ray & append
  const badXray = await req(env, "POST", "/v1/transcript/xray", h, { envelope: { v: 1, text: "plain" } });
  assert.equal(badXray.status, 400);
  const badEv = await req(env, "POST", "/v1/transcript/append", h, {
    convId: "ais_demo1",
    events: [{ eventId: "e1", envelope: { v: 4, nonce: "short", ct: "", tag: "bad" } }],
  });
  assert.equal(badEv.status, 400);

  const validEnv = (ctVal) => ({
    v: 4,
    gz: false,
    nonce: "AAAAAAAAAAAAAAAAAAAAAA==",
    ct: ctVal,
    tag: "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
  });

  // Upload & fetch encrypted X-Ray
  const xPut = await req(env, "POST", "/v1/transcript/xray", h, {
    source: "tampermonkey/1.0.0",
    envelope: validEnv("XRAY_CT_1"),
  });
  assert.equal(xPut.status, 200);
  assert.equal(xPut.headers.get("Cache-Control"), "no-store");
  const xGet = await req(env, "GET", "/v1/transcript/xray", h);
  assert.equal(xGet.status, 200);
  assert.equal(xGet.json.xray.envelope.ct, "XRAY_CT_1");

  // Append events with dedup, streaming replace, and thinkingChars collapse-downgrade protection
  const a1 = await req(env, "POST", "/v1/transcript/append", h, {
    convId: "ais_demo1",
    metaEnvelope: validEnv("META_CT_1"),
    events: [
      { eventId: "turn_0", kind: "turn", contentHash: "aaaa", tsMs: 1700000001000, thinkingChars: 0, textChars: 12, envelope: validEnv("TURN0_V1") },
      { eventId: "turn_1", kind: "thinking", contentHash: "bbbb", tsMs: 1700000002000, thinkingChars: 420, textChars: 0, envelope: validEnv("TURN1_V1") },
    ],
  });
  assert.equal(a1.status, 200);
  assert.equal(a1.json.accepted, 2);
  assert.equal(a1.json.lastSeq, 2);

  // Collapsed DOM reload attempting to overwrite thinkingChars=420 with thinkingChars=0 MUST be rejected!
  const aDowngrade = await req(env, "POST", "/v1/transcript/append", h, {
    convId: "ais_demo1",
    events: [
      { eventId: "turn_1", kind: "turn", contentHash: "dddd", thinkingChars: 0, textChars: 55, replace: true, envelope: validEnv("TURN1_COLLAPSED_BAD") },
    ],
  });
  assert.equal(aDowngrade.status, 200);
  assert.equal(aDowngrade.json.skippedDowngrades, 1);
  assert.equal(aDowngrade.json.updated, 0);
  assert.equal(aDowngrade.json.lastSeq, 2);

  // Duplicate hash skipped; richer thinkingChars (>=420) with replace=true increments seq
  const a2 = await req(env, "POST", "/v1/transcript/append", h, {
    convId: "ais_demo1",
    events: [
      { eventId: "turn_0", kind: "turn", contentHash: "aaaa", thinkingChars: 0, textChars: 12, replace: true, envelope: validEnv("TURN0_V1") },
      { eventId: "turn_1", kind: "turn", contentHash: "cccc", thinkingChars: 512, textChars: 55, replace: true, envelope: validEnv("TURN1_V2") },
    ],
  });
  assert.equal(a2.status, 200);
  assert.equal(a2.json.skippedDuplicates, 1);
  assert.equal(a2.json.skippedDowngrades, 0);
  assert.equal(a2.json.updated, 1);
  assert.equal(a2.json.lastSeq, 3);

  // List & incremental pull
  const ls = await req(env, "GET", "/v1/transcript/list", h);
  assert.equal(ls.json.conversations.length, 1);
  assert.equal(ls.json.conversations[0].convId, "ais_demo1");
  const pullDelta = await req(env, "GET", "/v1/transcript/pull?convId=ais_demo1&afterSeq=2", h);
  assert.equal(pullDelta.status, 200);
  assert.equal(pullDelta.json.events.length, 1);
  assert.equal(pullDelta.json.events[0].envelope.ct, "TURN1_V2");

  // Delete & verify 0 KV writes throughout
  assert.equal((await req(env, "DELETE", "/v1/transcript/delete?convId=ais_demo1", h)).status, 200);
  assert.equal((await req(env, "GET", "/v1/transcript/pull?convId=ais_demo1", h)).status, 404);
  assert.equal(kv.putCount, 0);
});

test("Tampermonkey aistudio_cloud_mirror.user.js v4 WebCrypto, secret redaction, Spike S2 X-Ray scrubber & SSE thinking parser", async () => {
  const vm = await import("node:vm");
  const tmPath = path.resolve(__dirname, "aistudio_cloud_mirror.user.js");
  const src = fs.readFileSync(tmPath, "utf-8");
  const sandbox = {
    globalThis: {},
    crypto: globalThis.crypto,
    TextEncoder,
    TextDecoder,
    URL,
    Buffer,
    CompressionStream: globalThis.CompressionStream,
    DecompressionStream: globalThis.DecompressionStream,
    Response: globalThis.Response,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(src, sandbox);
  const tm = sandbox.__CAVERN_TM_EXPORTS__;
  assert.ok(tm, "Expected __CAVERN_TM_EXPORTS__");

  // 1. Key derivation matches Worker / omni_protocol.py & public knockId verifier rejects wrong 64-hex keys
  assert.equal(await tm.computeDeviceHash(PAIR_SECRET), DEV_HASH);
  assert.equal(await tm.computeAgentKey(PAIR_SECRET), AGENT_KEY);
  const testKnockId = await tm.computePublicKnockId(PAIR_SECRET);
  const okVerify = await tm.verifyPairSecretMatchesPublicProfile(PAIR_SECRET, testKnockId);
  assert.equal(okVerify.ok, true);
  await assert.rejects(
    () => tm.verifyPairSecretMatchesPublicProfile("f".repeat(64), testKnockId),
    /Chave 64-hex incorreta/
  );

  // 2. v4 Encrypt-then-MAC roundtrip + tamper rejection
  const payload = { role: "model", text: "Hello Cavern!", thinking: "Internal CoT" };
  const envV4 = await tm.encryptEnvelopeV4(PAIR_SECRET, "tr:ais_demo:t1", payload);
  assert.equal(envV4.v, 4);
  const dec = await tm.decryptEnvelopeV4(PAIR_SECRET, "tr:ais_demo:t1", envV4);
  assert.deepEqual(JSON.parse(JSON.stringify(dec)), payload);
  await assert.rejects(() => tm.decryptEnvelopeV4(PAIR_SECRET, "tr:wrong_ctx", envV4), /HMAC/);

  // 3. Aggressive client-side secret redaction
  const fakeGoogleKey = ["AIza", "SyAbcdefghijklmnopqrstuvwxyz1234567"].join("");
  const fakeGhPat = ["ghp", "_1234567890abcdefghij1234567890"].join("");
  const fakeJwt = ["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "abcdefghijk"].join(".");
  const dirty = `${fakeGoogleKey} ${fakeGhPat} Bearer ${fakeJwt} CLOUDFLARE_API_TOKEN=cf_secret_9876543210 ${PAIR_SECRET}`;
  const clean = tm.redactSecrets(dirty, PAIR_SECRET);
  assert.ok(!clean.includes(fakeGoogleKey.slice(0, 8)));
  assert.ok(!clean.includes(fakeGhPat.slice(0, 9)));
  assert.ok(!clean.includes("eyJhbGci"));
  assert.ok(!clean.includes("cf_secret_9876543210"));
  assert.ok(!clean.includes(PAIR_SECRET));

  // 4. Spike S2 X-Ray scrubber replaces all strings with <TEXT:N> and stays < 8 KB
  const sseRaw = 'data: {"candidates":[{"content":{"parts":[{"text":"Secret thought chain","thought":true},{"text":"Visible answer"}]}}]}\n';
  const parsed = tm.parseNetworkPayload(sseRaw);
  assert.equal(parsed.isSse, true);
  assert.deepEqual(Array.from(parsed.thoughts), ["Secret thought chain"]);
  assert.deepEqual(Array.from(parsed.texts), ["Visible answer"]);
  const xray = tm.buildXrayReport(
    "https://aistudio.google.com/app/prompts/1AbCdEfGhIj?key=secret_query",
    [{ method: "POST", urlPath: "aistudio.google.com/api", hasThoughts: true, shape: parsed.scrubbedShape }],
    Array.from({ length: 120 }, (_, i) => ({ tag: "ms-chat-turn", cls: `turn-${i}`, textLen: 42, childCount: 2 }))
  );
  const xrayJson = JSON.stringify(xray);
  assert.ok(xrayJson.length <= 8000, `X-Ray exceeded 8KB: ${xrayJson.length}`);
  assert.ok(!xrayJson.includes("Secret thought chain"));
  assert.ok(!xrayJson.includes("Visible answer"));
  assert.ok(!xrayJson.includes("secret_query"));
  assert.equal(xray.thinkingObservedInNet, true);
  assert.equal(tm.extractConvIdFromUrl("https://aistudio.google.com/app/prompts/1AbCdEfGhIj"), "ais_1AbCdEfGhIj");
  assert.equal(
    tm.extractConvIdFromUrl("https://aistudio.google.com/u/3/apps/69b4acf7-d901-4be8-b1ca-5cb7f47"),
    "ais_69b4acf7-d901-4be8-b1ca-5cb7f47"
  );
  assert.equal(tm.isGalleryOrIndexPage("https://aistudio.google.com/u/2/apps"), true);
  assert.equal(tm.isGalleryOrIndexPage("https://aistudio.google.com/apps"), true);
  assert.equal(tm.isGalleryOrIndexPage("https://aistudio.google.com/u/3/apps/69b4acf7-d901-4be8-b1ca-5cb7f47"), false);
  assert.ok(src.includes("// @grant        unsafeWindow"), "Userscript must grant unsafeWindow to hook page fetch/XHR");
  assert.ok(!src.includes("https://*.run.app/*"), "Userscript must not match nested preview *.run.app iframes");
  assert.ok(!src.includes(".innerHTML"), "Userscript must never assign .innerHTML (Google TrustedTypes CSP blocks it)");
  assert.ok(!src.includes('createElement("style")'), "Userscript must never inject <style> tags (Google style-src CSP blocks nonceless style tags)");
  assert.ok(!src.includes(".cssText"), "Userscript must use style.setProperty instead of .cssText");

  // 5. Collapse-immune Live Thought Vault (streaming -> multi-step -> DOM collapse to "Pensou por 18 segundos")
  assert.equal(tm.isCollapsedThoughtPlaceholder("Thought for 28 seconds"), true);
  assert.equal(tm.isCollapsedThoughtPlaceholder("Pensou por 14 segundos"), true);
  assert.equal(tm.isCollapsedThoughtPlaceholder("Expand to view model thoughts\nchevron_right"), true);
  assert.equal(tm.isCollapsedThoughtPlaceholder("Investigating X-Ray upload route in Worker."), false);

  let merged = tm.mergeCapturedThinking("", "Prioritizing Initial Steps\nChecking Worker DO keys...");
  merged = tm.mergeCapturedThinking(merged, "Prioritizing Initial Steps\nChecking Worker DO keys and validating HMAC.");
  assert.ok(merged.includes("validating HMAC."));
  // Step 2 replaces visible thought text in AI Studio Build -> BOTH steps must be preserved!
  merged = tm.mergeCapturedThinking(merged, "Investigating Collapse Bug\nNeed 150ms live DOM harvester.");
  assert.ok(merged.includes("validating HMAC."));
  assert.ok(merged.includes("Need 150ms live DOM harvester."));
  // Turn ends & DOM collapses to Portuguese/English summary -> MUST NOT overwrite or shrink!
  const afterCollapsePt = tm.mergeCapturedThinking(merged, "Pensou por 28 segundos");
  const afterCollapseEn = tm.mergeCapturedThinking(afterCollapsePt, "Thought for 28 seconds");
  const afterCollapseEmpty = tm.mergeCapturedThinking(afterCollapseEn, "");
  assert.equal(afterCollapseEmpty, merged);

  // 6. Full DOM lifecycle simulation: live stream -> collapse -> removedNodes capture
  const vault = {};
  const makeFakeTurnDoc = (thoughtText, replyText) => {
    const thoughtEl = {
      nodeType: 1,
      tagName: "MS-THOUGHT-CHUNK",
      className: "thought-panel",
      innerText: thoughtText,
      textContent: thoughtText,
      getAttribute: () => "",
      querySelectorAll: () => [],
    };
    const turnEl = {
      nodeType: 1,
      tagName: "MS-CHAT-TURN",
      id: "turn_live_1",
      className: "model-turn",
      innerText: `${thoughtText}\n${replyText}`.trim(),
      textContent: `${thoughtText}\n${replyText}`.trim(),
      getAttribute: (k) => (k === "data-turn-role" ? "model" : k === "data-turn-id" ? "turn_live_1" : ""),
      querySelector: (s) => (s.includes("thought") ? thoughtEl : null),
      querySelectorAll: (s) => (s.includes("thought") ? [thoughtEl] : []),
    };
    return {
      querySelectorAll: (s) => (s === "ms-chat-turn" ? [turnEl] : s.includes("thought") ? [thoughtEl] : []),
      body: { querySelectorAll: (s) => (s.includes("thought") ? [thoughtEl] : []) },
    };
  };

  // Frame 1: AI Studio actively thinking
  const t1 = tm.extractDomTurns(makeFakeTurnDoc("Thought for 5 seconds\nAnalyzing why thoughts disappear on collapse.", ""), vault);
  assert.equal(t1.length, 1);
  assert.equal(t1[0].thinking, "Analyzing why thoughts disappear on collapse.");

  // Frame 2: AI Studio finishes & collapses thoughts to "Pensou por 14 segundos" while showing reply
  const t2 = tm.extractDomTurns(makeFakeTurnDoc("Pensou por 14 segundos", "Pronto! Agora grava ao vivo."), vault);
  assert.equal(t2.length, 1);
  assert.equal(t2[0].text, "Pronto! Agora grava ao vivo.");
  assert.equal(t2[0].thinking, "Analyzing why thoughts disappear on collapse.");

  // Frame 3: Angular unmounts a detached ephemeral thought node -> harvestThinkingFromNodes saves it!
  const detachedNode = {
    nodeType: 1,
    tagName: "MS-THOUGHT-CHUNK",
    className: "live-thought",
    innerText: "Final sanity check before unmount.",
    textContent: "Final sanity check before unmount.",
    getAttribute: () => "",
    querySelectorAll: () => [],
  };
  const added = tm.harvestThinkingFromNodes([detachedNode], "turn_live_1", vault);
  assert.ok(added > 0);
  assert.ok(vault.turn_live_1.includes("Final sanity check before unmount."));
});

test("W64 QAS Q3: /v1/mesh/* enforces 0 duplicate claims, 0 overlapping leases across 10 concurrent requests, 240s TTL reaper, E2E subagent overlay, and 0 plaintext bytes", async () => {
  const kv = makeMockKv();
  const doNs = makeMockDoNamespace();
  const env = { RELAY_KV: kv, HUB_DO: doNs };
  const hAgent = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY };

  const makeBox = (seed, secretMarker = "") => ({
    v: 4,
    gz: false,
    nonce: sha256(`nonce:${seed}`).slice(0, 32),
    ct: Buffer.from(`e2e_ciphertext_payload_${seed}`).toString("base64"),
    tag: sha256(`tag:${seed}`),
    ...(secretMarker ? { leakedPlaintextField: secretMarker } : {}),
  });

  // 0. Plaintext rejection gate (Kill K3)
  const badInit = await req(env, "POST", "/v1/mesh/plan-init", hAgent, {
    waveId: "W64_TEST",
    baseSha256: "a".repeat(40),
    slices: [{ sliceId: "W64.1", writes: ["Foo.cs"], envelope: { v: 3, plaintext: "FORBIDDEN_PLAINTEXT" } }],
  });
  assert.equal(badInit.status, 400);

  // 1. Initialize wave with 3 slices:
  //    - S1 writes Foo.cs (no deps)
  //    - S2 also writes Foo.cs (overlaps S1! Cannot be claimed while S1 is claimed)
  //    - S3 writes Bar.cs (disjoint! Can be claimed concurrently with S1)
  const baseSha = "deadbeef".repeat(5);
  const t0 = 1_700_000_000_000;
  const initRes = await req(env, "POST", "/v1/mesh/plan-init", hAgent, {
    waveId: "W64_CONCURRENT",
    baseSha256: baseSha,
    slices: [
      { sliceId: "S1", role: "worker", deps: [], writes: ["Cavern/Foo.cs"], reads: [], envelope: makeBox("s1", "STRIP_ME_1") },
      { sliceId: "S2", role: "worker", deps: [], writes: ["Cavern/Foo.cs"], reads: [], envelope: makeBox("s2", "STRIP_ME_2") },
      { sliceId: "S3", role: "worker", deps: [], writes: ["Cavern/Bar.cs"], reads: [], envelope: makeBox("s3", "STRIP_ME_3") },
    ],
  });
  assert.equal(initRes.status, 200);
  assert.equal(initRes.json.sliceCount, 3);

  // 2. Fire 10 concurrent /v1/mesh/claim requests!
  //    Expected: exactly 2 claims succeed (S1 on Foo.cs and S3 on Bar.cs); S2 is blocked by Foo.cs lease overlap (409).
  const claimPromises = Array.from({ length: 10 }, (_, idx) =>
    req(env, "POST", "/v1/mesh/claim", hAgent, {
      workerId: `account_${idx}`,
      role: "worker",
      nowMs: t0,
      leaseTtlSec: 240,
    })
  );
  const claimResults = await Promise.all(claimPromises);
  const winners = claimResults.filter((r) => r.status === 200 && r.json.claimed === true);
  const conflicts = claimResults.filter((r) => r.status === 409 && r.json.reason === "lease_conflict");
  assert.equal(winners.length, 2, `Expected exactly 2 disjoint slices claimed, got ${winners.length}`);
  assert.equal(conflicts.length, 8, `Expected remaining 8 concurrent claims to hit 409 lease_conflict, got ${conflicts.length}`);

  const claimedSliceIds = winners.map((w) => w.json.slice.sliceId).sort();
  assert.deepEqual(claimedSliceIds, ["S1", "S3"]);

  // Verify explicit claim on S2 also returns 409 lease_conflict naming S1
  const explicitOverlap = await req(env, "POST", "/v1/mesh/claim", hAgent, {
    workerId: "account_overlap",
    sliceId: "S2",
    nowMs: t0 + 1000,
  });
  assert.equal(explicitOverlap.status, 409);
  assert.equal(explicitOverlap.json.reason, "lease_conflict");
  assert.equal(explicitOverlap.json.conflictSliceId, "S1");

  // 3. Test 240s lease TTL reaper: advance clock by 241s without heartbeat on S3 -> S3 is reaped and re-claimed!
  //    First renew S1 heartbeat at t0 + 120s so S1 stays active while S3 expires at t0 + 240s.
  const s1Winner = winners.find((w) => w.json.slice.sliceId === "S1").json.slice;
  const hbS1 = await req(env, "POST", "/v1/mesh/heartbeat", hAgent, {
    sliceId: "S1",
    leaseToken: s1Winner.leaseToken,
    nowMs: t0 + 120_000,
    leaseTtlSec: 240,
  });
  assert.equal(hbS1.status, 200);

  const reapClaim = await req(env, "POST", "/v1/mesh/claim", hAgent, {
    workerId: "account_reaper",
    role: "worker",
    nowMs: t0 + 245_000,
  });
  assert.equal(reapClaim.status, 200);
  assert.equal(reapClaim.json.claimed, true);
  assert.equal(reapClaim.json.slice.sliceId, "S3");
  assert.equal(reapClaim.json.slice.reapCount, 1);

  // 4. Stale baseSha256 rejection (409) when staging S1, then valid stage releases Foo.cs lease so S2 can be claimed!
  const staleStage = await req(env, "POST", "/v1/mesh/stage", hAgent, {
    sliceId: "S1",
    workerId: s1Winner.claimedBy,
    leaseToken: s1Winner.leaseToken,
    baseSha256: "bad00000".repeat(5),
    verdictLines: 4,
    envelope: makeBox("s1_result"),
  });
  assert.equal(staleStage.status, 409);
  assert.equal(staleStage.json.reason, "base_sha_mismatch");

  const validStageS1 = await req(env, "POST", "/v1/mesh/stage", hAgent, {
    sliceId: "S1",
    workerId: s1Winner.claimedBy,
    leaseToken: s1Winner.leaseToken,
    baseSha256: baseSha,
    verdictLines: 5,
    envelope: makeBox("s1_result", "STRIP_STAGE_PLAINTEXT"),
  });
  assert.equal(validStageS1.status, 200);
  assert.equal(validStageS1.json.status, "staged");

  // Now Foo.cs lease is released -> S2 can be claimed!
  const claimS2 = await req(env, "POST", "/v1/mesh/claim", hAgent, {
    workerId: "account_b",
    nowMs: t0 + 246_000,
  });
  assert.equal(claimS2.status, 200);
  assert.equal(claimS2.json.claimed, true);
  assert.equal(claimS2.json.slice.sliceId, "S2");

  // 5. Mode 1 On-Demand Cold-Context Subagent spawn -> claim -> complete w/ E2E overlayBlobId & <=20L verdict
  const spawnRes = await req(env, "POST", "/v1/mesh/subagent-spawn", hAgent, {
    jobId: "sub_destroyer_1",
    role: "destroyer",
    baseSha256: baseSha,
    writes: [],
    reads: ["Cavern/Foo.cs"],
    overlayBlobId: "blob_overlay_123",
    envelope: makeBox("sub_prompt_overlay", "SECRET_PROMPT_TEXT"),
  });
  assert.equal(spawnRes.status, 200);
  assert.equal(spawnRes.json.jobId, "sub_destroyer_1");

  const claimSub = await req(env, "POST", "/v1/mesh/claim", hAgent, {
    workerId: "account_secondary",
    kind: "subagent",
    role: "destroyer",
    nowMs: t0 + 247_000,
  });
  assert.equal(claimSub.status, 200);
  assert.equal(claimSub.json.claimed, true);
  assert.equal(claimSub.json.slice.sliceId, "sub_destroyer_1");
  assert.equal(claimSub.json.slice.overlayBlobId, "blob_overlay_123");

  const completeSub = await req(env, "POST", "/v1/mesh/complete", hAgent, {
    jobId: "sub_destroyer_1",
    workerId: "account_secondary",
    leaseToken: claimSub.json.slice.leaseToken,
    baseSha256: baseSha,
    verdictLines: 12,
    envelope: makeBox("sub_verdict_12L", "SECRET_VERDICT_TEXT"),
  });
  assert.equal(completeSub.status, 200);
  assert.equal(completeSub.json.status, "staged");

  // 6. Verify 0 KV writes and 0 plaintext leaked into Durable Object SQLite storage
  assert.equal(kv.putCount, 0);
  const doInstance = doNs.get(doNs.idFromName("hub-primary"));
  const serializedDoStorage = JSON.stringify([...doInstance.state.backing.entries()]);
  assert.ok(!serializedDoStorage.includes("STRIP_ME_"));
  assert.ok(!serializedDoStorage.includes("STRIP_STAGE_PLAINTEXT"));
  assert.ok(!serializedDoStorage.includes("SECRET_PROMPT_TEXT"));
  assert.ok(!serializedDoStorage.includes("SECRET_VERDICT_TEXT"));
});

test("W64 /v1/flight-recorder/save and /latest store E2E hook_state lane with 0 KV writes", async () => {
  const kv = makeMockKv();
  const env = { RELAY_KV: kv, HUB_DO: makeMockDoNamespace() };
  const hAgent = { "X-Device-Hash": DEV_HASH, "X-Agent-Key": AGENT_KEY };

  const box = {
    v: 4,
    gz: false,
    nonce: "1234567890abcdef12345678",
    ct: Buffer.from("encrypted_hook_state").toString("base64"),
    tag: sha256("hook_tag"),
  };
  const saveRes = await req(env, "POST", "/v1/flight-recorder/save", hAgent, {
    lane: "hook_state",
    sessionId: "dfp_hook_state",
    seq: 7,
    envelope: box,
  });
  assert.equal(saveRes.status, 200);
  assert.equal(saveRes.json.seq, 7);

  const latestRes = await req(env, "GET", "/v1/flight-recorder/latest?lane=hook_state", hAgent);
  assert.equal(latestRes.status, 200);
  assert.equal(latestRes.json.ok, true);
  assert.equal(latestRes.json.seq, 7);
  assert.equal(latestRes.json.envelope.ct, box.ct);
  assert.equal(kv.putCount, 0);
});

test("W65.3 Tampermonkey v1.4.0 computeLocalFsKey HMAC parity, merged Build turn splitting, quota-interrupt timeline & autoSendPromptToAiStudio", async () => {
  const vm = await import("node:vm");
  const src = fs.readFileSync(path.resolve(__dirname, "aistudio_cloud_mirror.user.js"), "utf8");
  const sandbox = {
    globalThis: {},
    crypto: globalThis.crypto,
    TextEncoder,
    TextDecoder,
    URL,
    Buffer,
    Event: class MockEvent {
      constructor(type, opts) {
        this.type = type;
        this.bubbles = Boolean(opts && opts.bubbles);
      }
    },
    CompressionStream: globalThis.CompressionStream,
    DecompressionStream: globalThis.DecompressionStream,
    Response: globalThis.Response,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(src, sandbox);
  const tmExports = sandbox.__CAVERN_TM_EXPORTS__;
  assert.equal(tmExports.SCRIPT_VERSION, "1.4.7");
  assert.ok(src.includes("// @grant        GM_cookie"));
  assert.ok(src.includes("// @updateURL    https://raw.githubusercontent.com/guumachadooo/Cavern/master/.agents/agent/aistudio_cloud_mirror.user.js"));
  assert.ok(src.includes("// @connect      127.0.0.1"));
  assert.ok(src.includes("https://www.google.com/webhp?igu=1"));

  // 1. Verify computeLocalFsKey bit-exact HMAC-SHA256 parity with Python omni_agent_daemon.derive_local_fs_key
  const jsLocalKey = await tmExports.computeLocalFsKey(PAIR_SECRET);
  const expectedPyHmac = crypto
    .createHmac("sha256", Buffer.from(PAIR_SECRET, "hex"))
    .update("omni-local-fs-v1", "utf8")
    .digest("hex");
  assert.equal(jsLocalKey, expectedPyHmac);

  // 2. Verify splitMergedBuildTurnText splits AI Studio Build merged user+model quota-interrupted container cleanly
  const realSeq19MergedText = [
    "Próximo passo",
    "check_circle",
    "Thought for 1 second",
    "chevron_right",
    "Edited .agents/agent/aistudio_cloud_mirror.user.js",
    "check_circle",
    "Running command",
    "terminal",
    "Gemini 4 Argon",
    "Canceled",
    "summarize_auto",
    "Action history",
    "chevron_right",
    "Faça upgrade para continuar o fluxo",
    "Você atingiu o limite diário para este modelo. Para continuar criando, adicione uma chave de API paga.",
  ].join("\n");

  const splitRes = tmExports.splitMergedBuildTurnText(realSeq19MergedText);
  assert.equal(splitRes.isMerged, true);
  assert.equal(splitRes.quotaInterrupted, true);
  assert.equal(splitRes.userText, "Próximo passo");
  assert.ok(splitRes.modelText.includes("Thought for 1 second"));
  assert.ok(splitRes.modelText.includes("Gemini 4 Argon"));
  assert.ok(splitRes.modelText.includes("Você atingiu o limite diário"));

  // 3. Verify extractDomTurns splits merged Build block into user + model turns, records TOOL_RUN -> TOOL_DONE transitions & preserves 9600+ char thoughts
  const vault = { dom_turn_0: "Full streaming reasoning before quota collapse: step 1, step 2, step 3." };
  const timeline = [];

  const makeMockToolNode = (txt, isRunning) => ({
    nodeType: 1,
    tagName: "DIV",
    className: isRunning ? "tool-call running" : "tool-call done",
    innerText: txt,
    textContent: txt,
    getAttribute: () => "",
    querySelector: () => null,
    querySelectorAll: () => [],
  });

  const toolRunningNode = makeMockToolNode("Running command: python3 -B .agents/scripts/flight_recorder.py resume", true);
  const mergedTurnNode = {
    nodeType: 1,
    tagName: "DIV",
    id: "dom_turn_0",
    className: "chat-message-container",
    innerText: realSeq19MergedText,
    textContent: realSeq19MergedText,
    getAttribute: (attr) => (attr === "data-turn-id" ? "dom_turn_0" : ""),
    querySelector: () => null,
    querySelectorAll: (sel) => {
      if (sel.includes("tool-call")) return [toolRunningNode];
      return [];
    },
  };

  const mockDoc = {
    body: {
      nodeType: 1,
      innerText: realSeq19MergedText,
      querySelectorAll: (sel) => {
        if (sel.includes("tool-call")) return [toolRunningNode];
        return [];
      },
    },
    querySelectorAll: (sel) => {
      if (sel === "[class*='chat-message']") return [mergedTurnNode];
      return [];
    },
  };

  const turnsFrame1 = tmExports.extractDomTurns(mockDoc, vault, timeline);
  assert.equal(turnsFrame1.length, 2);
  assert.equal(turnsFrame1[0].eventId, "dom_turn_0_u");
  assert.equal(turnsFrame1[0].role, "user");
  assert.ok(turnsFrame1[0].text.startsWith("Próximo passo"));

  assert.equal(turnsFrame1[1].eventId, "dom_turn_0_m");
  assert.equal(turnsFrame1[1].role, "model");
  assert.equal(turnsFrame1[1].quotaInterrupted, true);
  assert.ok(turnsFrame1[1].thinking.includes("Full streaming reasoning before quota collapse"));
  assert.ok(timeline.some((e) => e.kind === "TOOL_RUN" && e.label.includes("Running command")));
  assert.ok(timeline.some((e) => e.kind === "QUOTA_EXHAUSTED"));

  // Frame 2: tool finishes ("TOOL_RUN" -> "TOOL_DONE"); verify timeline appends TOOL_DONE while preserving TOOL_RUN history
  toolRunningNode.className = "tool-call done";
  toolRunningNode.innerText = "Command completed: python3 -B .agents/scripts/flight_recorder.py resume";
  toolRunningNode.textContent = toolRunningNode.innerText;
  tmExports.extractDomTurns(mockDoc, vault, timeline);
  assert.ok(timeline.some((e) => e.kind === "TOOL_RUN"));
  assert.ok(timeline.some((e) => e.kind === "TOOL_DONE" && e.label.includes("Command completed")));

  // 4. Verify autoSendPromptToAiStudio(".") populates textarea and clicks Run/Send button
  let clickedSend = false;
  let dispatchedInput = false;
  const mockTextarea = {
    nodeType: 1,
    tagName: "TEXTAREA",
    disabled: false,
    value: "",
    focus: () => {},
    dispatchEvent: (ev) => {
      if (ev && ev.type === "input") dispatchedInput = true;
      return true;
    },
  };
  const mockSendButton = {
    nodeType: 1,
    tagName: "BUTTON",
    disabled: false,
    click: () => {
      clickedSend = true;
    },
  };
  const mockPromptDoc = {
    querySelectorAll: (sel) => {
      if (sel.includes("textarea")) return [mockTextarea];
      if (sel.includes("button[aria-label*='Run' i]")) return [mockSendButton];
      return [];
    },
  };
  const sendRes = tmExports.autoSendPromptToAiStudio(".", mockPromptDoc);
  assert.equal(sendRes.ok, true);
  assert.equal(sendRes.method, "button_click");
  assert.equal(mockTextarea.value, ".");
  assert.equal(dispatchedInput, true);
  assert.equal(clickedSend, true);
});

test("W65.5 Tampermonkey v1.4.2 host classifier, first-party Quad 2x2 host URL, Tile 1 source/XFO fallback, tile link containment & visibility keep-alive shield", async () => {
  const vm = await import("node:vm");
  const src = fs.readFileSync(path.resolve(__dirname, "aistudio_cloud_mirror.user.js"), "utf8");
  const sandbox = {
    globalThis: {},
    crypto: globalThis.crypto,
    TextEncoder,
    TextDecoder,
    URL,
    Buffer,
    CompressionStream: globalThis.CompressionStream,
    DecompressionStream: globalThis.DecompressionStream,
    Response: globalThis.Response,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(src, sandbox);
  const tm = sandbox.__CAVERN_TM_EXPORTS__;

  // 1. Metadata & CSP invariants preserved
  assert.equal(tm.SCRIPT_VERSION, "1.4.7");
  assert.ok(src.includes("// @match        https://www.bing.com/*"));
  assert.ok(src.includes("// @match        https://ntp.msn.com/*"));
  assert.ok(src.includes("// @grant        GM_openInTab"));
  assert.ok(src.includes("// @exclude      *://*.run.app/*"));

  // 2. Host classification across AI Studio, Google, Edge/Bing/MSN, Quad Host, Quad Child Tile, and *.run.app
  const aiCtx = tm.classifyHostContext("https://aistudio.google.com/u/2/apps/temp/1");
  assert.equal(aiCtx.isAiStudioHost, true);
  assert.equal(aiCtx.isGoogleHost, false);
  assert.equal(aiCtx.isQuadHostPage, false);
  assert.equal(aiCtx.isPreviewRunApp, false);

  const bingCtx = tm.classifyHostContext("https://www.bing.com/search?q=cavern");
  assert.equal(bingCtx.isEdgeBingHost, true);
  assert.equal(bingCtx.isAiStudioHost, false);

  const msnCtx = tm.classifyHostContext("https://ntp.msn.com/edge/ntp");
  assert.equal(msnCtx.isEdgeBingHost, true);

  const runAppCtx = tm.classifyHostContext("https://preview-abc123.run.app/");
  assert.equal(runAppCtx.isPreviewRunApp, true);

  const quadHostUrl = tm.buildQuadHostUrl("https://www.bing.com/?cc=br", 1);
  assert.ok(quadHostUrl.startsWith("https://www.google.com/webhp?igu=1&hl=pt-BR&cavern_quad_host=1"));
  const hostParsed = tm.classifyHostContext(quadHostUrl);
  assert.equal(hostParsed.isGoogleHost, true);
  assert.equal(hostParsed.isQuadHostPage, true);
  assert.equal(hostParsed.quadSourceUrl, "https://www.bing.com/?cc=br");
  assert.equal(hostParsed.quadSourceSlotIdx, 1);

  const tileCtx = tm.classifyHostContext("https://www.google.com/search?igu=1&hl=pt-BR&authuser=2&cavern_quad_tile=3&q=Google+AI+Studio");
  assert.equal(tileCtx.isQuadChildTile, true);
  assert.equal(tileCtx.quadTileNum, 3);

  // 3. Search vs home URL generation (uses /search?igu=1 when query is provided so 1-tap AI Studio button executes immediately!)
  const homeUrl = tm.buildGoogleSearchTileUrl(0);
  assert.ok(homeUrl.includes("https://www.google.com/webhp?igu=1"));
  assert.ok(homeUrl.includes("authuser=0"));
  assert.ok(homeUrl.includes("cavern_quad_tile=1"));

  const searchUrl = tm.buildGoogleSearchTileUrl(2, "Google AI Studio");
  assert.ok(searchUrl.includes("https://www.google.com/search?igu=1"));
  assert.ok(searchUrl.includes("authuser=2"));
  assert.ok(searchUrl.includes("cavern_quad_tile=3"));
  assert.ok(searchUrl.includes("q=Google%20AI%20Studio"));

  // 4. Tile 1 loads originating embeddable page directly (e.g. Bing), or auto-searches "Google AI Studio" if source is X-Frame-Options blocked (AI Studio)
  const t1Bing = tm.resolveQuadTileInitialUrl(0, "https://www.bing.com/?cc=br", 0);
  assert.equal(t1Bing.fromSource, true);
  assert.equal(t1Bing.xfoFallback, false);
  assert.ok(t1Bing.url.startsWith("https://www.bing.com/"));
  assert.ok(t1Bing.url.includes("cavern_quad_tile=1"));

  const t1AiStudio = tm.resolveQuadTileInitialUrl(0, "https://aistudio.google.com/apps/temp/1", 2);
  assert.equal(t1AiStudio.fromSource, false);
  assert.equal(t1AiStudio.xfoFallback, true);
  assert.ok(t1AiStudio.url.includes("https://www.google.com/search?igu=1"));
  assert.ok(t1AiStudio.url.includes("authuser=2"));
  assert.ok(t1AiStudio.url.includes("q=Google%20AI%20Studio"));

  const t2 = tm.resolveQuadTileInitialUrl(1, "https://aistudio.google.com/apps/temp/1", 2);
  assert.equal(t2.fromSource, false);
  assert.ok(t2.url.includes("authuser=1"));
  assert.ok(t2.url.includes("cavern_quad_tile=2"));

  // 5. Link containment rewrites relative/Google redirect URLs to preserve igu=1 & cavern_quad_tile=N
  const unwrapped = tm.rewriteUrlForQuadTile("/url?q=https%3A%2F%2Fexample.com%2Fdocs&sa=U", 4, "https://www.google.com/search?igu=1");
  assert.ok(unwrapped.startsWith("https://example.com/docs"));
  assert.ok(unwrapped.includes("cavern_quad_tile=4"));

  const googleSearchFollow = tm.rewriteUrlForQuadTile("/search?q=cavern+dsp", 2, "https://www.google.com/webhp?igu=1");
  assert.ok(googleSearchFollow.startsWith("https://www.google.com/search?"));
  assert.ok(googleSearchFollow.includes("igu=1"));
  assert.ok(googleSearchFollow.includes("cavern_quad_tile=2"));

  // 6. Anti-Resuming visibility shield forces hidden=false, visibilityState="visible", blocks background events when enabled, and delegates when disabled
  let keepAliveOn = true;
  const shield = tm.createVisibilityShieldDescriptor(
    () => keepAliveOn,
    () => true,
    () => "hidden"
  );
  assert.equal(shield.getHidden(), false);
  assert.equal(shield.getVisibilityState(), "visible");
  assert.equal(shield.shouldBlockEvent("visibilitychange", false), true);
  assert.equal(shield.shouldBlockEvent("freeze", false), true);
  assert.equal(shield.shouldBlockEvent("pagehide", true), true);
  assert.equal(shield.shouldBlockEvent("blur", true), true);
  assert.equal(shield.shouldBlockEvent("blur", false), false);
  assert.equal(shield.shouldBlockEvent("click", false), false);

  keepAliveOn = false;
  assert.equal(shield.getHidden(), true);
  assert.equal(shield.getVisibilityState(), "hidden");
  assert.equal(shield.shouldBlockEvent("visibilitychange", false), false);
  assert.equal(shield.shouldBlockEvent("blur", true), false);
});

test("W65.6 Tampermonkey v1.4.3 direct AI Studio Quad mode + Edge MV3 unframe & cookie exporter extension invariants", async () => {
  const vm = await import("node:vm");
  const src = fs.readFileSync(path.resolve(__dirname, "aistudio_cloud_mirror.user.js"), "utf8");
  const sandbox = {
    globalThis: {},
    crypto: globalThis.crypto,
    TextEncoder,
    TextDecoder,
    URL,
    Buffer,
    CompressionStream: globalThis.CompressionStream,
    DecompressionStream: globalThis.DecompressionStream,
    Response: globalThis.Response,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(src, sandbox);
  const tm = sandbox.__CAVERN_TM_EXPORTS__;

  // 1. Extension detection marker
  assert.equal(tm.hasUnframeExtensionMarker(null), false);
  assert.equal(
    tm.hasUnframeExtensionMarker({
      documentElement: { getAttribute: (k) => (k === "data-cavern-unframe-ext" ? "1.0.0" : "") },
    }),
    true
  );

  // 2. Direct AI Studio Quad host URL & tile resolution
  const directHostUrl = tm.buildQuadHostUrl("https://aistudio.google.com/u/1/apps/temp/9", 1, true);
  assert.ok(directHostUrl.startsWith("https://aistudio.google.com/apps?cavern_quad_host=1"));
  assert.ok(directHostUrl.includes("cavern_direct=1"));
  const directHostCtx = tm.classifyHostContext(directHostUrl);
  assert.equal(directHostCtx.isAiStudioHost, true);
  assert.equal(directHostCtx.isQuadHostPage, true);
  assert.equal(directHostCtx.isDirectQuadMode, true);
  assert.equal(directHostCtx.quadSourceSlotIdx, 1);

  const directT1 = tm.resolveQuadTileInitialUrl(0, "https://aistudio.google.com/u/1/apps/temp/9", 1, true);
  assert.equal(directT1.directAiStudio, true);
  assert.equal(directT1.fromSource, true);
  assert.equal(directT1.xfoFallback, false);
  assert.ok(directT1.url.startsWith("https://aistudio.google.com/u/1/apps/temp/9"));
  assert.ok(directT1.url.includes("cavern_quad_tile=1"));

  const directT3 = tm.resolveQuadTileInitialUrl(2, "https://aistudio.google.com/u/1/apps/temp/9", 1, true);
  assert.equal(directT3.directAiStudio, true);
  assert.ok(directT3.url.startsWith("https://aistudio.google.com/u/2/apps"));
  assert.ok(directT3.url.includes("cavern_quad_tile=3"));

  // 3. Blocked-origin rewrite preserves direct navigation when allowDirectBlocked=true
  const aiRewrite = tm.rewriteUrlForQuadTile("https://aistudio.google.com/u/0/apps", 1, "https://aistudio.google.com/apps", true);
  assert.ok(aiRewrite.startsWith("https://aistudio.google.com/u/0/apps"));
  assert.ok(aiRewrite.includes("cavern_quad_tile=1"));

  // 4. Verify all 5 Edge/Chrome MV3 extension files & strict least-privilege scope
  const extDir = path.resolve(__dirname, "edge_unframe_ext");
  const manifest = JSON.parse(fs.readFileSync(path.join(extDir, "manifest.json"), "utf8"));
  assert.equal(manifest.manifest_version, 3);
  assert.ok(manifest.permissions.includes("declarativeNetRequest"));
  assert.ok(manifest.permissions.includes("cookies"));
  assert.ok(manifest.host_permissions.includes("https://aistudio.google.com/*"));
  assert.ok(!manifest.host_permissions.includes("<all_urls>"), "Extension must never request <all_urls>");

  const rules = JSON.parse(fs.readFileSync(path.join(extDir, "rules.json"), "utf8"));
  assert.ok(Array.isArray(rules) && rules.length >= 1);
  for (const r of rules) {
    assert.deepEqual(r.condition.resourceTypes, ["sub_frame"], "Unframe rule must apply strictly to sub_frame");
    assert.ok(Array.isArray(r.condition.requestDomains) && r.condition.requestDomains.length > 0);
    assert.ok(Array.isArray(r.condition.initiatorDomains) && r.condition.initiatorDomains.length > 0);
    for (const d of r.condition.requestDomains) {
      assert.ok(d.endsWith("google.com"), `Unexpected requestDomain: ${d}`);
    }
  }

  const contentJs = fs.readFileSync(path.join(extDir, "content.js"), "utf8");
  assert.ok(contentJs.includes("data-cavern-unframe-ext"));
  const popupHtml = fs.readFileSync(path.join(extDir, "popup.html"), "utf8");
  assert.ok(popupHtml.includes("popup.js"));
  const popupJs = fs.readFileSync(path.join(extDir, "popup.js"), "utf8");
  assert.ok(popupJs.includes("cavern_cookie_bundle_v1"));
  assert.ok(popupJs.includes("chrome.cookies.getAll"));
  assert.ok(popupJs.includes("hostOnly"));
  assert.ok(!popupJs.includes("fetch("), "Cookie exporter must never transmit cookies over the network");

  // 5. Verify buildOmniAgentCookieBundle enforces strict Google allowlist, dedup, hostOnly & auth detection
  const bundle = tm.buildOmniAgentCookieBundle([
    { name: "__Secure-1PSID", value: "abc", domain: ".google.com", path: "/", secure: true, httpOnly: true, sameSite: "no_restriction" },
    { name: "__Secure-1PSID", value: "dup", domain: ".google.com", path: "/", secure: true, httpOnly: true },
    { name: "OSID", value: "xyz", domain: "aistudio.google.com", path: "/", secure: true, httpOnly: true, hostOnly: true },
    { name: "EVIL", value: "nope", domain: ".evil.example.com", path: "/", secure: true, httpOnly: true },
  ]);
  assert.equal(bundle.format, "cavern_cookie_bundle_v1");
  assert.equal(bundle.cookieCount, 2);
  assert.equal(bundle.hasAuth, true);
  assert.equal(bundle.cookies[0].sameSite, "None");
  assert.equal(bundle.cookies[0].hostOnly, false);
  assert.equal(bundle.cookies[1].hostOnly, true);
  assert.ok(bundle.cookies.every((c) => c.name !== "EVIL"));

  const noAuthBundle = tm.buildOmniAgentCookieBundle([
    { name: "PREF", value: "tz=UTC", domain: ".google.com", path: "/" },
  ]);
  assert.equal(noAuthBundle.hasAuth, false);
});

test("W65.10 BP_QUAD_AUTH_COOKIE_AND_ANTISTALL Q1: userscript v1.4.5 hard timeout recovery, monotonic timelineSeq >240, collapse guard with new reply text, cookie bundle hasAccountsAuth & Edge ext v1.0.2", async () => {
  const vm = await import("node:vm");
  const src = fs.readFileSync(path.resolve(__dirname, "aistudio_cloud_mirror.user.js"), "utf8");
  const sandbox = {
    globalThis: {},
    crypto: globalThis.crypto,
    TextEncoder,
    TextDecoder,
    URL,
    Buffer,
    setTimeout,
    clearTimeout,
    CompressionStream: globalThis.CompressionStream,
    DecompressionStream: globalThis.DecompressionStream,
    Response: globalThis.Response,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(src, sandbox);
  const tm = sandbox.__CAVERN_TM_EXPORTS__;

  // 1. Hard-timeout wrapper recovers dropped GM_xmlhttpRequest callback & aborts handle
  let aborted = false;
  await assert.rejects(
    () =>
      tm.createGuardedRequestPromise(
        (_resolve, _reject) => ({
          abort: () => {
            aborted = true;
          },
        }),
        40,
        20
      ),
    /Hard timeout after 60ms/
  );
  assert.equal(aborted, true);

  // Normal callback resolves cleanly before timeout
  const okVal = await tm.createGuardedRequestPromise((resolve) => {
    setTimeout(() => resolve({ status: 200, ok: true }), 10);
    return { abort: () => {} };
  }, 500, 100);
  assert.equal(okVal.status, 200);

  // 2. Stale sync lock recovery detects stuck lock >= 25s
  assert.equal(tm.isSyncLockStale(false, 1000, 999999, 25000), false);
  assert.equal(tm.isSyncLockStale(true, 10000, 20000, 25000), false);
  assert.equal(tm.isSyncLockStale(true, 10000, 35000, 25000), true);
  assert.equal(tm.isSyncLockStale(true, 0, 35000, 25000), true);

  // 3. Monotonic timelineSeq increments cleanly past 240 truncated frames
  const timeline = [];
  for (let i = 1; i <= 265; i++) {
    tm.appendTimelineEvent(timeline, "TOOL_DONE", `Step ${i}`, `Detail ${i}`, 1700000000000 + i);
  }
  assert.ok(timeline.length <= 240, "Timeline must stay bounded at <= 240 frames");
  const lastSeq = timeline[timeline.length - 1].seq;
  assert.equal(lastSeq, 265, "timelineSeq must increment monotonically past 240");

  // 4. Fingerprint reacts to tail text mutations & timelineSeq advances even when length is unchanged
  const fpA = tm.computeTurnsFingerprint("conv1", [{ eventId: "m1", role: "model", text: "alpha beta", thinking: "plan 1" }], {
    liveChars: 6,
    timelineSeq: 265,
  });
  const fpB = tm.computeTurnsFingerprint("conv1", [{ eventId: "m1", role: "model", text: "alpha gama", thinking: "plan 1" }], {
    liveChars: 6,
    timelineSeq: 265,
  });
  const fpC = tm.computeTurnsFingerprint("conv1", [{ eventId: "m1", role: "model", text: "alpha beta", thinking: "plan 1" }], {
    liveChars: 6,
    timelineSeq: 266,
  });
  assert.notEqual(fpA, fpB);
  assert.notEqual(fpA, fpC);

  // 5. Collapse guard drops pure collapsed overwrite without new text, but NEVER drops when reply text grew or quotaInterrupted
  assert.equal(tm.shouldSkipTurnCollapse(1200, 0, 50, 50, false), true);
  assert.equal(tm.shouldSkipTurnCollapse(1200, 0, 50, 420, false), false);
  assert.equal(tm.shouldSkipTurnCollapse(1200, 0, 50, 50, true), false);
  assert.equal(tm.shouldSkipTurnCollapse(1200, 1200, 50, 50, false), false);

  // 6. Cookie bundle filters expired cookies, prefers non-empty values & enforces STRICT HttpOnly/HSID/LSID/OSID checks
  const nowSec = 1800000000;
  // Regression test for W65.11: non-HttpOnly SID + ACCOUNT_CHOOSER + __Host-GAPS MUST NOT falsely claim hasAccountsAuth/hasGoogleSid
  const nonHttpOnlyBundle = tm.buildOmniAgentCookieBundle(
    [
      { name: "SID", value: "non_httponly_sid", domain: ".google.com", path: "/", secure: false, httpOnly: false },
      { name: "SAPISID", value: "non_httponly_sapisid", domain: ".google.com", path: "/", secure: true, httpOnly: false },
      { name: "ACCOUNT_CHOOSER", value: "chooser", domain: "accounts.google.com", path: "/", secure: true, httpOnly: false, hostOnly: true },
      { name: "__Host-GAPS", value: "gaps", domain: "accounts.google.com", path: "/", secure: true, httpOnly: false, hostOnly: true },
    ],
    "tampermonkey/1.4.6",
    nowSec
  );
  assert.equal(nonHttpOnlyBundle.cookieCount, 4);
  assert.equal(nonHttpOnlyBundle.httpOnlyCount, 0);
  assert.equal(nonHttpOnlyBundle.hasStrictGoogleSid, false);
  assert.equal(nonHttpOnlyBundle.hasStrictAccountsLsid, false);
  assert.equal(nonHttpOnlyBundle.hasAccountsAuth, false);
  assert.equal(nonHttpOnlyBundle.hasGoogleSid, false);
  assert.equal(nonHttpOnlyBundle.hasAiStudioAuth, false);
  assert.equal(nonHttpOnlyBundle.hasAuth, false);

  const partialBundle = tm.buildOmniAgentCookieBundle(
    [
      { name: "__Secure-1PSID", value: "", domain: ".google.com", path: "/", secure: true, httpOnly: true, expirationDate: nowSec + 3600 },
      { name: "__Secure-1PSID", value: "live_sid", domain: ".google.com", path: "/", secure: true, httpOnly: true, expirationDate: nowSec + 3600 },
      { name: "OSID", value: "live_osid", domain: "aistudio.google.com", path: "/", secure: true, httpOnly: true, hostOnly: true },
      { name: "EXPIRED_SID", value: "old", domain: ".google.com", path: "/", secure: true, expirationDate: nowSec - 10 },
    ],
    "tampermonkey/1.4.6",
    nowSec
  );
  assert.equal(partialBundle.cookieCount, 2);
  assert.equal(partialBundle.httpOnlyCount, 2);
  assert.equal(partialBundle.hasGoogleSid, true);
  assert.equal(partialBundle.hasStrictGoogleSid, true);
  assert.equal(partialBundle.hasAiStudioAuth, true);
  assert.equal(partialBundle.hasAccountsAuth, false);
  assert.equal(partialBundle.hasStrictAccountsLsid, false);
  assert.equal(partialBundle.hasAuth, true);
  assert.equal(partialBundle.cookies.find((c) => c.name === "__Secure-1PSID").value, "live_sid");

  const fullBundle = tm.buildOmniAgentCookieBundle(
    [
      { name: "__Secure-1PSID", value: "live_sid", domain: ".google.com", path: "/", secure: true, httpOnly: true },
      { name: "__Host-1PLSID", value: "live_lsid", domain: "accounts.google.com", path: "/", secure: true, httpOnly: true, hostOnly: true },
      { name: "OSID", value: "live_osid", domain: "aistudio.google.com", path: "/", secure: true, httpOnly: true, hostOnly: true },
    ],
    "tampermonkey/1.4.6",
    nowSec
  );
  assert.equal(fullBundle.httpOnlyCount, 3);
  assert.equal(fullBundle.hasAccountsAuth, true);
  assert.equal(fullBundle.hasStrictAccountsLsid, true);
  assert.equal(fullBundle.hasGoogleSid, true);
  assert.equal(fullBundle.hasStrictGoogleSid, true);
  assert.equal(fullBundle.hasAiStudioAuth, true);

  // 7. Edge MV3 extension upgraded to 1.0.4 with 1-shot copy-all across all cookieStores & full Google/AI Studio/Cloud domains
  const extDir = path.resolve(__dirname, "edge_unframe_ext");
  const manifest = JSON.parse(fs.readFileSync(path.join(extDir, "manifest.json"), "utf8"));
  assert.equal(manifest.version, "1.0.4");
  assert.ok(manifest.host_permissions.includes("https://accounts.google.com/*"));
  assert.ok(manifest.host_permissions.includes("https://*.googleapis.com/*"));
  const popupJs = fs.readFileSync(path.join(extDir, "popup.js"), "utf8");
  assert.ok(popupJs.includes("hasStrictAccountsLsid"));
  assert.ok(popupJs.includes("hasStrictGoogleSid"));
  assert.ok(popupJs.includes("hasGooglePsidTs"));
  assert.ok(popupJs.includes("getAllCookieStoreIds"));
  assert.ok(popupJs.includes("all_available"));
  assert.ok(popupJs.includes("httpOnlyCount"));
  assert.ok(popupJs.includes("cavern-edge-unframe-ext/1.0.4"));

  // 8. W65.15 copy-all Google ecosystem bundle accepts googleapis/gstatic/googleusercontent/withgoogle & reports hasGooglePsidTs
  const ecoBundle = tm.buildOmniAgentCookieBundle(
    [
      { name: "__Secure-1PSID", value: "s1", domain: ".google.com", path: "/", secure: true, httpOnly: true },
      { name: "__Secure-1PSIDTS", value: "ts1", domain: ".google.com", path: "/", secure: true, httpOnly: true },
      { name: "OSID", value: "os1", domain: "aistudio.google.com", path: "/", secure: true, httpOnly: true, hostOnly: true },
      { name: "API_TOK", value: "g1", domain: ".googleapis.com", path: "/", secure: true, httpOnly: true },
      { name: "STATIC_C", value: "gs1", domain: ".gstatic.com", path: "/", secure: true },
      { name: "EVIL_C", value: "no", domain: ".evil.example.com", path: "/", secure: true },
    ],
    "tampermonkey/1.4.7",
    nowSec
  );
  assert.equal(ecoBundle.copyMode, "all_available");
  assert.equal(ecoBundle.cookieCount, 5);
  assert.equal(ecoBundle.hasGooglePsidTs, true);
  assert.ok(ecoBundle.cookies.some((c) => c.domain === ".googleapis.com"));
  assert.ok(ecoBundle.cookies.every((c) => c.name !== "EVIL_C"));
});

test("W65.12 QuadEmbeddedBridgeScript busy-guard, top + new_chat menu, dynamic Max/Plan/Default set_mode & Settings set_model", async () => {
  const vm = await import("node:vm");
  const candidates = [
    "/tmp/cavern-federation/omniagent/OmniAgentAndroid/Services/QuadEmbeddedBridgeScript.cs",
    path.resolve(__dirname, "../../../OmniAgent/OmniAgentAndroid/Services/QuadEmbeddedBridgeScript.cs"),
  ];
  const csPath = candidates.find((p) => fs.existsSync(p));
  if (!csPath) return; // Skip cleanly if federated OmniAgent repo not hydrated in isolated CI

  const cs = fs.readFileSync(csPath, "utf8");
  const rpcPath = path.join(path.dirname(csPath), "QuadEmbeddedBridgeScript.RpcControls.cs");
  const rpcCs = fs.readFileSync(rpcPath, "utf8");
  const m = cs.match(/internal const string CoreSensorJs = """\n([\s\S]*?)\n""";/);
  const rm = rpcCs.match(/internal const string RpcControlsJs = """\n([\s\S]*?)\n""";/);
  assert.ok(m, "CoreSensorJs raw string literal must exist");
  assert.ok(rm, "RpcControlsJs raw string literal must exist");
  const coreJs = m[1]
    .replace("__OMNI_RPC_CONTROLS__", rm[1])
    .replace(/__SLOT_INDEX__/g, "0")
    .replace(/__INIT_WIDTH__/g, "1000")
    .replace(/__INIT_SCALE__/g, "0.5")
    .replace(/__INIT_MIRROR__/g, "false");

  // Lightweight tree-aware DOM harness modeling AI Studio Build layout from user screenshot
  function makeEl(tag, opts = {}) {
    const el = {
      nodeType: 1,
      tagName: tag.toUpperCase(),
      className: opts.className || "",
      textContent: opts.text || "",
      innerText: opts.text || "",
      disabled: Boolean(opts.disabled),
      hidden: Boolean(opts.hidden),
      attrs: { ...(opts.attrs || {}) },
      rect: opts.rect || { left: 10, top: 10, width: 32, height: 32, right: 42, bottom: 42 },
      parentElement: null,
      children: [],
      clicks: 0,
      onClick: opts.onClick || null,
      getAttribute(k) {
        return this.attrs[k] !== undefined ? String(this.attrs[k]) : null;
      },
      hasAttribute(k) {
        return Object.prototype.hasOwnProperty.call(this.attrs, k);
      },
      getBoundingClientRect() {
        const r = this.rect;
        return { left: r.left, top: r.top, width: r.width, height: r.height, right: r.left + r.width, bottom: r.top + r.height };
      },
      appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) this.children.splice(idx, 1);
        child.parentElement = null;
      },
      contains(target) {
        let cur = target;
        while (cur) {
          if (cur === this) return true;
          cur = cur.parentElement;
        }
        return false;
      },
      click() {
        this.clicks++;
        if (typeof this.onClick === "function") this.onClick(this);
      },
      dispatchEvent() {
        return true;
      },
      matchesSingle(sel) {
        const s = sel.trim();
        if (!s) return false;
        const descParts = s.split(/\s+(?![^\[]*\])/);
        if (descParts.length > 1) {
          const parts = descParts;
          if (!this.matchesSingle(parts[parts.length - 1])) return false;
          let anc = this.parentElement;
          for (let i = parts.length - 2; i >= 0; i--) {
            let ok = false;
            while (anc) {
              if (anc.matchesSingle(parts[i])) {
                ok = true;
                anc = anc.parentElement;
                break;
              }
              anc = anc.parentElement;
            }
            if (!ok) return false;
          }
          return true;
        }
        const tagM = s.match(/^([a-z0-9_-]+)/i);
        if (tagM && this.tagName.toLowerCase() !== tagM[1].toLowerCase()) return false;
        const clsMatches = [...s.matchAll(/\.([a-z0-9_-]+)/gi)];
        for (const cm of clsMatches) {
          const classes = String(this.className || "").split(/\s+/);
          if (!classes.includes(cm[1])) return false;
        }
        const attrMatches = [...s.matchAll(/\[([^\]=*]+)(?:(\*?=)['"]?([^'"\]]+)['"]?(?:\s+i)?)?\]/gi)];
        for (const am of attrMatches) {
          const k = am[1];
          const op = am[2];
          const v = am[3];
          const actual = k === "class" ? this.className : this.getAttribute(k);
          if (actual === null || actual === undefined) return false;
          if (op === "=") {
            if (String(actual).toLowerCase() !== String(v).toLowerCase()) return false;
          } else if (op === "*=") {
            if (!String(actual).toLowerCase().includes(String(v).toLowerCase())) return false;
          }
        }
        return true;
      },
      querySelectorAll(selectorStr) {
        const sels = selectorStr.split(",").map((x) => x.trim()).filter(Boolean);
        const out = [];
        const walk = (node) => {
          for (const ch of node.children) {
            if (sels.some((sel) => ch.matchesSingle(sel))) out.push(ch);
            walk(ch);
          }
        };
        walk(this);
        return out;
      },
      querySelector(selectorStr) {
        return this.querySelectorAll(selectorStr)[0] || null;
      },
    };
    return el;
  }

  function createHarness({
    busy = false,
    plusDisabled = false,
    modes = ["Default", "Plan", "Max"],
    hasModePill = true,
    initialMode = "Max",
    models = ["Gemini 4 Neon", "Gemini 2.5 Pro", "Gemini 2.5 Flash"],
    initialModel = "Gemini 4 Neon",
  } = {}) {
    const body = makeEl("body", { rect: { left: 0, top: 0, width: 1000, height: 900 } });
    let activeOverlay = null;
    let currentModel = initialModel;
    let currentMode = initialMode;
    let escapeCount = 0;

    function clearOverlay() {
      if (activeOverlay && activeOverlay.parentElement === body) {
        body.removeChild(activeOverlay);
      }
      activeOverlay = null;
    }

    // Top app bar: Remix, Share, Publish, Settings gear
    const topBar = makeEl("header", { rect: { left: 0, top: 0, width: 1000, height: 52 } });
    const shareBtn = makeEl("button", { text: "Share", rect: { left: 600, top: 10, width: 64, height: 32 } });
    const settingsBtn = makeEl("button", {
      attrs: { "aria-label": "Settings" },
      rect: { left: 930, top: 10, width: 36, height: 36 },
      onClick() {
        clearOverlay();
        const dlg = makeEl("div", {
          className: "cdk-overlay-pane settings-dialog",
          attrs: { role: "dialog" },
          rect: { left: 240, top: 80, width: 520, height: 420 },
        });
        const closeBtn = makeEl("button", {
          attrs: { "aria-label": "Close" },
          text: "Close",
          rect: { left: 710, top: 92, width: 36, height: 36 },
          onClick() {
            clearOverlay();
          },
        });
        const modelRow = makeEl("div", { text: "Model", rect: { left: 260, top: 140, width: 460, height: 60 } });
        const modelSelect = makeEl("mat-select", {
          attrs: { "aria-label": "Model", role: "combobox", "aria-haspopup": "listbox" },
          text: currentModel,
          rect: { left: 260, top: 160, width: 420, height: 40 },
          onClick() {
            const listPane = makeEl("div", {
              className: "cdk-overlay-pane",
              rect: { left: 260, top: 204, width: 420, height: 180 },
            });
            const listbox = makeEl("div", { attrs: { role: "listbox" }, rect: { left: 260, top: 204, width: 420, height: 180 } });
            models.forEach((mName, idx) => {
              const opt = makeEl("mat-option", {
                attrs: { role: "option" },
                text: mName,
                rect: { left: 264, top: 208 + idx * 40, width: 410, height: 36 },
                onClick() {
                  currentModel = mName;
                  modelSelect.textContent = mName;
                  modelSelect.innerText = mName;
                  if (listPane.parentElement === body) body.removeChild(listPane);
                },
              });
              listbox.appendChild(opt);
            });
            listPane.appendChild(listbox);
            body.appendChild(listPane);
          },
        });
        modelRow.appendChild(modelSelect);
        dlg.appendChild(closeBtn);
        dlg.appendChild(modelRow);
        activeOverlay = dlg;
        body.appendChild(dlg);
      },
    });
    const gearIcon = makeEl("mat-icon", { text: "settings", rect: { left: 936, top: 16, width: 24, height: 24 } });
    settingsBtn.appendChild(gearIcon);
    topBar.appendChild(shareBtn);
    topBar.appendChild(settingsBtn);
    body.appendChild(topBar);

    // Chat header: "Gemini" + top-right "+" button
    const chatHeader = makeEl("div", { className: "chat-header", rect: { left: 10, top: 80, width: 520, height: 40 } });
    const geminiLabel = makeEl("span", { text: "Gemini", rect: { left: 32, top: 88, width: 70, height: 24 } });
    const topPlusBtn = makeEl("button", {
      disabled: plusDisabled,
      attrs: { "aria-label": "Chat history and new chat" },
      rect: { left: 492, top: 84, width: 32, height: 32 },
      onClick() {
        clearOverlay();
        const pane = makeEl("div", {
          className: "cdk-overlay-pane mat-mdc-menu-panel",
          attrs: { role: "menu" },
          rect: { left: 320, top: 120, width: 220, height: 180 },
        });
        const newChatItem = makeEl("button", {
          attrs: { role: "menuitem" },
          text: "New chat",
          rect: { left: 328, top: 128, width: 204, height: 36 },
          onClick() {
            turnsWrap.children = [];
            clearOverlay();
          },
        });
        newChatItem.appendChild(makeEl("mat-icon", { text: "add", rect: { left: 332, top: 134, width: 20, height: 20 } }));
        const prevChatItem = makeEl("button", {
          attrs: { role: "menuitem" },
          text: "Previous Cavern chat",
          rect: { left: 328, top: 170, width: 204, height: 36 },
        });
        pane.appendChild(newChatItem);
        pane.appendChild(prevChatItem);
        activeOverlay = pane;
        body.appendChild(pane);
      },
    });
    topPlusBtn.appendChild(makeEl("mat-icon", { text: "add", rect: { left: 498, top: 90, width: 20, height: 20 } }));
    chatHeader.appendChild(geminiLabel);
    chatHeader.appendChild(topPlusBtn);
    body.appendChild(chatHeader);

    // Existing chat turns
    const turnsWrap = makeEl("div", { className: "turns-wrap", rect: { left: 10, top: 130, width: 520, height: 550 } });
    turnsWrap.appendChild(makeEl("ms-chat-turn", { text: "Turn 1", rect: { left: 16, top: 140, width: 500, height: 80 } }));
    turnsWrap.appendChild(makeEl("ms-chat-turn", { text: "Turn 2", rect: { left: 16, top: 240, width: 500, height: 80 } }));
    body.appendChild(turnsWrap);

    // Bottom prompt composer with attachment (+) trap, mode pill, and optional Stop button
    const composer = makeEl("div", { className: "prompt-input-composer", rect: { left: 10, top: 720, width: 520, height: 150 } });
    const textarea = makeEl("textarea", {
      attrs: { "aria-label": "Make changes, add new features, ask for anything" },
      rect: { left: 20, top: 730, width: 500, height: 70 },
    });
    const attachPlusBtn = makeEl("button", {
      attrs: { "aria-label": "Add files" },
      text: "+",
      rect: { left: 24, top: 820, width: 34, height: 34 },
    });
    attachPlusBtn.appendChild(makeEl("mat-icon", { text: "add", rect: { left: 30, top: 826, width: 20, height: 20 } }));
    composer.appendChild(textarea);
    composer.appendChild(attachPlusBtn);

    let modeBtn = null;
    if (hasModePill) {
      modeBtn = makeEl("button", {
        attrs: { "aria-haspopup": "menu", "aria-label": "Agent mode" },
        text: currentMode,
        rect: { left: 280, top: 820, width: 84, height: 34 },
        onClick() {
          clearOverlay();
          const pane = makeEl("div", {
            className: "cdk-overlay-pane mat-mdc-menu-panel",
            attrs: { role: "menu" },
            rect: { left: 260, top: 690, width: 180, height: 120 },
          });
          modes.forEach((md, idx) => {
            const mi = makeEl("button", {
              attrs: { role: "menuitem" },
              text: md,
              rect: { left: 268, top: 696 + idx * 34, width: 164, height: 32 },
              onClick() {
                currentMode = md;
                modeBtn.textContent = md;
                modeBtn.innerText = md;
                clearOverlay();
              },
            });
            pane.appendChild(mi);
          });
          activeOverlay = pane;
          body.appendChild(pane);
        },
      });
      modeBtn.appendChild(makeEl("mat-icon", { text: "keyboard_arrow_down", rect: { left: 342, top: 826, width: 18, height: 18 } }));
      composer.appendChild(modeBtn);
    }

    if (busy) {
      const stopBtn = makeEl("button", {
        attrs: { "aria-label": "Stop generating" },
        rect: { left: 476, top: 820, width: 34, height: 34 },
      });
      stopBtn.appendChild(makeEl("mat-icon", { text: "stop", rect: { left: 482, top: 826, width: 20, height: 20 } }));
      composer.appendChild(stopBtn);
    }
    body.appendChild(composer);

    const doc = {
      title: "Cavern - AI Studio",
      body,
      documentElement: body,
      activeElement: body,
      head: makeEl("head"),
      querySelectorAll: (s) => body.querySelectorAll(s),
      querySelector: (s) => body.querySelector(s),
      createElement: (t) => makeEl(t),
      addEventListener: () => {},
      dispatchEvent(ev) {
        if (ev && ev.key === "Escape") {
          escapeCount++;
          clearOverlay();
        }
        return true;
      },
    };

    const sandbox = {
      window: null,
      document: doc,
      location: { href: "https://aistudio.google.com/u/0/apps/9755de78-ec74-4a4f-83fd-a255c229afe3" },
      navigator: { userAgent: "Mozilla/5.0" },
      innerWidth: 1000,
      innerHeight: 900,
      devicePixelRatio: 2,
      getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto" }),
      KeyboardEvent: class MockKeyboardEvent {
        constructor(type, o) {
          this.type = type;
          this.key = o && o.key;
        }
      },
      Event: class MockEvent {
        constructor(type) {
          this.type = type;
        }
      },
      setTimeout: (fn, ms) => globalThis.setTimeout(fn, Math.min(ms || 0, 15)),
      clearTimeout: globalThis.clearTimeout,
      setInterval: () => 0,
      clearInterval: () => {},
      Date,
      Math,
      JSON,
      Object,
      Array,
      String,
      Number,
      Boolean,
      RegExp,
      console,
    };
    sandbox.window = sandbox;
    const sentMsgs = [];
    let msgListener = null;
    sandbox.window.addEventListener = (type, fn) => { if (type === "message") msgListener = fn; };
    vm.runInNewContext(coreJs, sandbox);
    if (msgListener) {
      msgListener({ data: "__OMNI_PORT_INIT__", ports: [{ postMessage: (r) => sentMsgs.push(JSON.parse(r)), onmessage: null }] });
    }
    return {
      win: sandbox, body, turnsWrap, makeEl, sentMsgs, chatHeader, composer,
      topPlusBtn, attachPlusBtn, settingsBtn,
      getMode: () => currentMode, getModel: () => currentModel,
      getTurns: () => turnsWrap.children.length, getEscapes: () => escapeCount, hasOverlay: () => Boolean(activeOverlay),
    };
  }

  // 1. Busy-guard refuses new_chat, set_mode & set_model with ZERO clicks when Stop button visible
  {
    const h = createHarness({ busy: true });
    const insp = await new Promise((r) => h.win.__omniInspectDom({}, r));
    assert.equal(insp.isBusy, true);
    assert.ok(insp.busyReason.startsWith("stop_button:"));
    const nc = await new Promise((r) => h.win.__omniStartNewChat({}, r));
    assert.equal(nc.ok, false);
    assert.equal(nc.status, "busy");
    const sm = await new Promise((r) => h.win.__omniSetMode({ mode: "plan" }, r));
    assert.equal(sm.ok, false);
    assert.equal(sm.status, "busy");
    const smod = await new Promise((r) => h.win.__omniSetModel({ model: "flash" }, r));
    assert.equal(smod.ok, false);
    assert.equal(smod.status, "busy");
    assert.equal(h.topPlusBtn.clicks, 0);
    assert.equal(h.attachPlusBtn.clicks, 0);
    assert.equal(h.settingsBtn.clicks, 0);
  }

  // 2. Idle new_chat: ignores bottom composer (+) trap, clicks top header + -> menu "New chat", clears turns
  {
    const h = createHarness({ busy: false });
    const listed = await new Promise((r) => h.win.__omniStartNewChat({ listOnly: true }, r));
    assert.equal(listed.ok, true);
    assert.equal(listed.status, "listed");
    assert.equal(listed.menuItems.length, 2);
    assert.equal(h.getTurns(), 2);
    assert.equal(h.attachPlusBtn.clicks, 0);

    const created = await new Promise((r) => h.win.__omniStartNewChat({}, r));
    assert.equal(created.ok, true);
    assert.equal(created.status, "created");
    assert.equal(created.mode, "menu");
    assert.equal(created.beforeTurns, 2);
    assert.equal(created.afterTurns, 0);
    assert.equal(h.attachPlusBtn.clicks, 0);
  }

  // 3. Dynamic Max/Plan/Default mode selection + missing option handling + fallbackMode + absent pill
  {
    const h = createHarness({ modes: ["Default", "Plan", "Max"], initialMode: "Max" });
    const res = await new Promise((r) => h.win.__omniSetMode({ mode: "plan" }, r));
    assert.equal(res.ok, true);
    assert.equal(res.status, "selected");
    assert.equal(h.getMode(), "Plan");

    // Model that only has Default + Max (no Plan): returns mode_not_available & closes overlay
    const h2 = createHarness({ modes: ["Default", "Max"], initialMode: "Max" });
    const miss = await new Promise((r) => h2.win.__omniSetMode({ mode: "plan" }, r));
    assert.equal(miss.ok, false);
    assert.equal(miss.status, "mode_not_available");
    assert.equal(miss.availableModes.length, 2);
    assert.equal(h2.hasOverlay(), false);

    // Same model with explicit fallbackMode: "default"
    const fb = await new Promise((r) => h2.win.__omniSetMode({ mode: "plan", fallbackMode: "default" }, r));
    assert.equal(fb.ok, true);
    assert.equal(fb.status, "fallback_selected");
    assert.equal(h2.getMode(), "Default");

    // Model without any mode selector pill
    const h3 = createHarness({ hasModePill: false });
    const noPill = await new Promise((r) => h3.win.__omniSetMode({ mode: "max" }, r));
    assert.equal(noPill.ok, false);
    assert.equal(noPill.status, "mode_selector_not_available");
  }

  // 4. Settings gear model selector: listOnly, fuzzy select ("flash"), unknown model cleanup
  {
    const h = createHarness({ initialModel: "Gemini 4 Neon" });
    const listRes = await new Promise((r) => h.win.__omniSetModel({ listOnly: true }, r));
    assert.ok(listRes.ok && listRes.status === "listed" && listRes.availableModels.length === 3 && !h.hasOverlay());
    const selRes = await new Promise((r) => h.win.__omniSetModel({ model: "2.5 flash" }, r));
    assert.ok(selRes.ok && selRes.status === "selected" && selRes.selectedModel === "Gemini 2.5 Flash" && h.getModel() === "Gemini 2.5 Flash" && selRes.modeSelectorPresent && !h.hasOverlay());
    const badRes = await new Promise((r) => h.win.__omniSetModel({ model: "nonexistent-99" }, r));
    assert.ok(!badRes.ok && badRes.status === "model_not_found" && !h.hasOverlay());
  }

  // 5. W2: Build DOM button.model-name turns, mode-stop isolation, visibleErrors & topLeftControls
  {
    const h = createHarness({ modes: ["DEFAULT", "PLAN", "MAX"], initialMode: "MAX" });
    h.turnsWrap.children = [];
    h.turnsWrap.appendChild(h.makeEl("button", { className: "model-name", text: "Gemini 4 Neon", rect: { left: 20, top: 200, width: 120, height: 22 } }));
    h.turnsWrap.appendChild(h.makeEl("div", { className: "error-banner", text: "Permission denied. Please check your account permissions and project settings.", rect: { left: 20, top: 240, width: 420, height: 50 } }));
    const insp = await new Promise((r) => h.win.__omniInspectDom({ mode: "all_buttons" }, r));
    assert.equal(insp.turnCount, 1);
    assert.ok(Array.isArray(insp.visibleErrors) && insp.visibleErrors.some((e) => /Permission denied/i.test(e)));
    assert.ok(Array.isArray(insp.topLeftControls) && insp.topLeftControls.length > 0);
    // Polluted settings overlay + clean button.mode-stop list: only mode-stop items returned
    const poll = h.makeEl("div", { className: "cdk-overlay-pane", rect: { left: 600, top: 50, width: 300, height: 400 } });
    poll.appendChild(h.makeEl("button", { text: "Download app", rect: { left: 620, top: 80, width: 140, height: 32 } }));
    h.body.appendChild(poll);
    const msWrap = h.makeEl("div", { className: "mode-picker", rect: { left: 260, top: 680, width: 180, height: 110 } });
    for (const m of ["DEFAULT", "PLAN", "MAX"]) msWrap.appendChild(h.makeEl("button", { className: "mode-stop", text: m, rect: { left: 265, top: 690, width: 60, height: 28 } }));
    h.body.appendChild(msWrap);
    const listed = await new Promise((r) => h.win.__omniSetMode({ listOnly: true }, r));
    assert.equal(listed.ok, true);
    assert.deepEqual(Array.from(listed.availableModes, (m) => m.text), ["DEFAULT", "PLAN", "MAX"]);
  }

  // 6. W65.14 (v2.3.34): interactive-only plusButton, Running-for/Stop-SVG busy, prose-excluded errors/quota, Build split & BridgeService unique turns
  {
    const bridgeCs = fs.readFileSync(path.join(path.dirname(csPath), "QuadAiStudioBridgeService.cs"), "utf8");
    assert.ok(!bridgeCs.includes("omniagent-quad/2.3.32") && bridgeCs.includes("ResolveRuntimeVersion()") && bridgeCs.includes("bool isNewTurn = !sentHashes.ContainsKey(cacheKey)") && bridgeCs.includes("public int SyncUpdates") && bridgeCs.includes("slot.QuotaExhausted = false;"));

    const h = createHarness({ busy: false });
    h.win.__omniSetMirrorEnabled(true);
    h.chatHeader.removeChild(h.topPlusBtn);
    h.chatHeader.appendChild(h.makeEl("span", { className: "header-icon gemini-spark-icon material-symbols-outlined", text: "spark", rect: { left: 8, top: 81, width: 16, height: 16 } }));
    const prevBtn = h.makeEl("button", { className: "toggle-btn active", attrs: { "aria-label": "Preview", role: "radio" }, text: "visibility Preview", rect: { left: 368, top: 73, width: 95, height: 32 } });
    const visSpan = h.makeEl("span", { className: "material-symbols-outlined", text: "visibility", rect: { left: 375, top: 80, width: 18, height: 18 } });
    prevBtn.appendChild(visSpan);
    h.body.appendChild(prevBtn);
    const insp0 = await new Promise((r) => h.win.__omniInspectDom({ mode: "all_buttons" }, r));
    assert.ok(insp0.plusButton === null && Array.isArray(insp0.chatHeaderSnapshot) && insp0.chatHeaderSnapshot.length > 0);
    const nc0 = await new Promise((r) => h.win.__omniStartNewChat({}, r));
    assert.ok(nc0.ok === false && nc0.status === "plus_button_not_found" && prevBtn.clicks + visSpan.clicks === 0);

    // Active Build Running-for timer -> isBusy=true; prose/code excluded from visibleErrors & quota; merged turn splits cleanly
    h.turnsWrap.children = [];
    const card = h.makeEl("div", { className: "turn-card", text: "Olha ai\nGemini 4 Neon\nRunning for 3m 39s\nquota exceeded prose", rect: { left: 16, top: 140, width: 320, height: 140 } });
    card.appendChild(h.makeEl("button", { className: "model-name", text: "Gemini 4 Neon", rect: { left: 16, top: 145, width: 84, height: 16 } }));
    card.appendChild(h.makeEl("span", { className: "run-timer", text: "Running for 3m 39s", rect: { left: 16, top: 165, width: 120, height: 18 } }));
    const pre = h.makeEl("pre", { className: "terminal-output", rect: { left: 16, top: 190, width: 300, height: 30 } });
    pre.appendChild(h.makeEl("code", { text: "omni_agent.py: error: unrecognized arguments", rect: { left: 16, top: 190, width: 300, height: 30 } }));
    card.appendChild(pre);
    h.turnsWrap.appendChild(card);
    const inspBusy = await new Promise((r) => h.win.__omniInspectDom({}, r));
    assert.equal(inspBusy.isBusy, true);
    assert.deepEqual(Array.from(inspBusy.visibleErrors), []);
    h.win.__omniForceSync(true);
    assert.equal(h.sentMsgs.some((m) => m.type === "quota_exhausted"), false);
    const syncEvt = h.sentMsgs.find((m) => m.type === "sync_turns");
    assert.ok(syncEvt && syncEvt.turns.length === 2 && syncEvt.turns[0].role === "user" && syncEvt.turns[0].text === "Olha ai" && syncEvt.turns[1].role === "model");

    // Permission denied banner -> visibleErrors yes, quota_exhausted NO; genuine quota banner -> quota_exhausted YES
    h.body.appendChild(h.makeEl("div", { className: "error-banner", text: "Erro: Permissão negada. Verifique sua conta.", rect: { left: 16, top: 320, width: 300, height: 36 } }));
    const inspPerm = await new Promise((r) => h.win.__omniInspectDom({}, r));
    assert.ok(inspPerm.visibleErrors.some((e) => /Permissão negada/i.test(e)));
    h.win.__omniForceSync(true);
    assert.equal(h.sentMsgs.some((m) => m.type === "quota_exhausted"), false);
    h.body.appendChild(h.makeEl("div", { className: "error-banner", attrs: { role: "alert" }, text: "Você atingiu o limite diário para este modelo.", rect: { left: 16, top: 360, width: 300, height: 36 } }));
    h.win.__omniForceSync(true);
    assert.equal(h.sentMsgs.some((m) => m.type === "quota_exhausted"), true);

    // Stop-SVG send-button (empty textarea, enabled send-button without arrow icon) -> isBusy=true
    const hStop = createHarness({ busy: false });
    hStop.composer.appendChild(hStop.makeEl("button", { className: "send-button ms-button-primary", attrs: { "aria-label": "Send" }, text: "", disabled: false, rect: { left: 306, top: 820, width: 32, height: 32 } }));
    const inspStop = await new Promise((r) => hStop.win.__omniInspectDom({}, r));
    assert.ok(inspStop.isBusy === true && inspStop.busyReason === "stop_button:send_stop_svg");

    // 7. W65.15 (v2.3.35): no phantom "Gemini 4 Neon" user split, reject bottom suggestion-card chip, live SyncUpdates pill, copy-all importer
    const importerCs = fs.readFileSync("/tmp/cavern-federation/omniagent/OmniAgentAndroid/Services/GoogleSessionCookieImporter.cs", "utf8");
    const ctrlCs = fs.readFileSync("/tmp/cavern-federation/omniagent/OmniAgentAndroid/Services/QuadWorkspaceController.cs", "utf8");
    assert.ok(importerCs.includes("googleapis.com") && importerCs.includes("SplitConcatenatedJsonChunks") && importerCs.includes("HasGooglePsidTs") && importerCs.includes("HasFullAiStudioSession"));
    assert.ok(ctrlCs.includes("QuadBridgePillLiveFmt") && ctrlCs.includes("TotalSyncUpdates") && ctrlCs.includes("OnAuthExpiredDetected"));

    const hW4 = createHarness({ busy: false });
    hW4.chatHeader.removeChild(hW4.topPlusBtn);
    // Bottom suggestion chip "Add chat error handling" MUST NEVER match plusButton
    hW4.body.appendChild(hW4.makeEl("button", {
      className: "suggestion-card chip ms-button-borderless",
      attrs: { "aria-label": "Design: Add chat error handling" },
      text: "Add chat error handling",
      rect: { left: 327, top: 1033, width: 153, height: 27 },
    }));
    const inspChip = await new Promise((r) => hW4.win.__omniInspectDom({}, r));
    assert.equal(inspChip.plusButton, null);

    // Model-only Build card starting with "Gemini 4 Neon\nRan for 6m 15s" MUST NOT split into phantom user: "Gemini 4 Neon"
    hW4.turnsWrap.children = [];
    const modelOnlyCard = hW4.makeEl("div", {
      className: "turn-card",
      text: "Gemini 4 Neon\nRan for 6m 15s\nAction history\nTodos os pontos corrigidos.",
      rect: { left: 16, top: 140, width: 320, height: 120 },
    });
    modelOnlyCard.appendChild(hW4.makeEl("button", { className: "model-name", text: "Gemini 4 Neon", rect: { left: 16, top: 145, width: 84, height: 16 } }));
    hW4.turnsWrap.appendChild(modelOnlyCard);
    hW4.win.__omniForceSync(true);
    const syncW4 = hW4.sentMsgs.find((m) => m.type === "sync_turns");
    assert.ok(syncW4 && syncW4.turns.length === 1 && syncW4.turns[0].role === "model" && !syncW4.turns.some((t) => t.role === "user" && t.text === "Gemini 4 Neon"));
  }
});
