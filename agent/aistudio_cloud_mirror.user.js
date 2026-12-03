// ==UserScript==
// @name         Cavernize AI Studio Cloud Mirror (E2E Zero-Token)
// @namespace    https://github.com/guumachadooo/Cavern
// @version      1.4.7
// @description  Zero-token E2E AI Studio chat & Timeline/Thinking recorder (Local Termux + Cloudflare DO) + Anti-Resuming Keep-Alive + Direct AI Studio 2x2 Quad-View + 1-Tap Copy-All OmniAgent Session Export
// @author       Cavernize Ecosystem
// @match        https://aistudio.google.com/*
// @match        https://www.google.com/*
// @match        https://www.google.com.br/*
// @match        https://www.bing.com/*
// @match        https://*.bing.com/*
// @match        https://*.msn.com/*
// @match        https://ntp.msn.com/*
// @match        https://*/*
// @match        http://*/*
// @exclude      *://*.run.app/*
// @updateURL    https://raw.githubusercontent.com/guumachadooo/Cavern/master/.agents/agent/aistudio_cloud_mirror.user.js
// @downloadURL  https://raw.githubusercontent.com/guumachadooo/Cavern/master/.agents/agent/aistudio_cloud_mirror.user.js
// @run-at       document-start
// @grant        unsafeWindow
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @grant        GM_openInTab
// @grant        GM_cookie
// @connect      workers.dev
// @connect      127.0.0.1
// @connect      localhost
// @connect      raw.githubusercontent.com
// ==/UserScript==

/* global globalThis, Buffer, CompressionStream, DecompressionStream, module, unsafeWindow, GM_xmlhttpRequest, GM_getValue, GM_setValue, GM_registerMenuCommand, GM_openInTab, GM_cookie */

(function () {
  "use strict";

  const SCRIPT_VERSION = "1.4.7";
  const DEFAULT_RELAY_URL = "https://cavernize-diag-relay.gustavomponciano2.workers.dev";
  const DEFAULT_LOCAL_TERMUX_URL = "http://127.0.0.1:47921";
  const GITHUB_RAW_USERSCRIPT_URL =
    "https://raw.githubusercontent.com/guumachadooo/Cavern/master/.agents/agent/aistudio_cloud_mirror.user.js";
  // Non-secret double-hashed public knockId from .agents/bridge_profile.json (catches pasting wrong 64-hex keys!)
  const EXPECTED_PUBLIC_KNOCK_ID = "b10baa8d4d41d4a3086c283be66e96c7e7e1006e004ddaf637dc31b301d0009c";
  const DEBOUNCE_MS = 2000;
  const LIVE_HARVEST_THROTTLE_MS = 150; // Capture streaming thoughts/tools within 150ms before DOM collapse
  const LIVE_FLUSH_MAX_WAIT_MS = 3500; // Continuously back up active thoughts to Local+Cloud every 3.5s
  const MAX_XRAY_JSON_BYTES = 7800; // Strict <8 KB Spike S2 budget
  const MAX_NET_SAMPLES = 16;
  const MAX_NET_BODY_BYTES = 262144; // 256 KB cap per passive clone read
  const MAX_THINKING_CHARS = 120000;
  const STORAGE_KEY_CFG = "cavern_tm_mirror_cfg_v1";
  const STORAGE_KEY_THOUGHTS = "cavern_tm_thoughts_v1";
  const STORAGE_KEY_TIMELINE = "cavern_tm_timeline_v1";
  const STORAGE_KEY_QUAD_BUS = "cavern_tm_quad_bus_v1";
  const STORAGE_KEY_QUAD_SESSION = "cavern_tm_quad_session_v1";
  const DEFAULT_AI_STUDIO_QUERY = "Google AI Studio";

  const encoder = new TextEncoder();
  const decoder = new TextDecoder();

  // ==================== PURE CRYPTO: BIT-FOR-BIT PARITY WITH omni_protocol.py v4 ====================

  function getSubtle() {
    const c = (typeof globalThis !== "undefined" && globalThis.crypto) || (typeof window !== "undefined" && window.crypto);
    if (!c || !c.subtle) {
      throw new Error("WebCrypto subtle API unavailable.");
    }
    return c;
  }

  function normalizePairSecretHex(rawSecret) {
    let s = String(rawSecret || "").trim();
    s = s.replace(/^(?:CAVPAIR|OMNIPAIR|PAIR)[-_:]?/i, "");
    s = s.replace(/[\s\-_]/g, "").toLowerCase();
    if (s.length !== 64 || !/^[0-9a-f]{64}$/.test(s)) {
      throw new Error("Pairing secret must be 64 hexadecimal characters (256-bit key).");
    }
    return s;
  }

  function hexToBytes(hex) {
    const out = new Uint8Array(hex.length / 2);
    for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
    return out;
  }

  function bytesToHex(bytes) {
    let out = "";
    for (let i = 0; i < bytes.length; i++) out += bytes[i].toString(16).padStart(2, "0");
    return out;
  }

  function bytesToBase64(bytes) {
    if (typeof Buffer !== "undefined") return Buffer.from(bytes).toString("base64");
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(bin);
  }

  function base64ToBytes(b64) {
    if (typeof Buffer !== "undefined") return new Uint8Array(Buffer.from(String(b64 || ""), "base64"));
    const bin = atob(String(b64 || ""));
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function concatBytes(...arrays) {
    let total = 0;
    for (const a of arrays) total += a.length;
    const out = new Uint8Array(total);
    let offset = 0;
    for (const a of arrays) { out.set(a, offset); offset += a.length; }
    return out;
  }

  async function sha256Bytes(data) {
    return new Uint8Array(await getSubtle().subtle.digest("SHA-256", data));
  }

  async function sha256Hex(textOrBytes) {
    const bytes = typeof textOrBytes === "string" ? encoder.encode(textOrBytes) : textOrBytes;
    return bytesToHex(await sha256Bytes(bytes));
  }

  async function hmacSha256Bytes(keyBytes, msgBytes) {
    const c = getSubtle();
    const cryptoKey = await c.subtle.importKey("raw", keyBytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    return new Uint8Array(await c.subtle.sign("HMAC", cryptoKey, msgBytes));
  }

  async function computeDeviceHash(pairSecretHex) {
    return await sha256Hex(`wake-channel-v2:${normalizePairSecretHex(pairSecretHex)}`);
  }

  async function computePublicKnockId(pairSecretHex) {
    const devHash = await computeDeviceHash(pairSecretHex);
    return await sha256Hex(`knock-channel-v5:${devHash}`);
  }

  async function verifyPairSecretMatchesPublicProfile(pairSecretHex, expectedKnockId = EXPECTED_PUBLIC_KNOCK_ID) {
    const clean = normalizePairSecretHex(pairSecretHex);
    if (!expectedKnockId) return { ok: true, knockId: "" };
    const actualKnockId = await computePublicKnockId(clean);
    if (actualKnockId !== expectedKnockId.toLowerCase()) {
      const preview = `${clean.slice(0, 4)}...${clean.slice(-4)}`;
      throw new Error(
        `Chave 64-hex incorreta (${preview} != CAVERN_BRIDGE_PAIR_SECRET; knockId ${actualKnockId.slice(0, 8)} != ${expectedKnockId.slice(0, 8)}). Cole o CAVERN_BRIDGE_PAIR_SECRET (0e40...8cac) do OmniAgent.`
      );
    }
    return { ok: true, knockId: actualKnockId };
  }

  async function computeAgentKey(pairSecretHex) {
    return await sha256Hex(`agent-access-v4:${normalizePairSecretHex(pairSecretHex)}`);
  }

  async function computeLocalFsKey(pairSecretHex) {
    const keyBytes = hexToBytes(normalizePairSecretHex(pairSecretHex));
    const sig = await hmacSha256Bytes(keyBytes, encoder.encode("omni-local-fs-v1"));
    return bytesToHex(sig);
  }

  async function ctrKeystream(encKey, nonce, length) {
    const out = new Uint8Array(length);
    const blockInput = new Uint8Array(encKey.length + nonce.length + 4);
    blockInput.set(encKey, 0);
    blockInput.set(nonce, encKey.length);
    const view = new DataView(blockInput.buffer);
    let offset = 0;
    let counter = 0;
    while (offset < length) {
      view.setUint32(encKey.length + nonce.length, counter >>> 0, false);
      const digest = await sha256Bytes(blockInput);
      const take = Math.min(digest.length, length - offset);
      out.set(digest.subarray(0, take), offset);
      offset += take;
      counter += 1;
    }
    return out;
  }

  async function maybeGzipCompress(rawBytes) {
    if (rawBytes.length < 256 || typeof CompressionStream === "undefined") {
      return { bytes: rawBytes, gz: false };
    }
    try {
      const cs = new CompressionStream("gzip");
      const writer = cs.writable.getWriter();
      writer.write(rawBytes);
      writer.close();
      const resp = new Response(cs.readable);
      const compressed = new Uint8Array(await resp.arrayBuffer());
      if (compressed.length > 0 && compressed.length < rawBytes.length) {
        return { bytes: compressed, gz: true };
      }
    } catch (_err) {
      // Fallback to uncompressed v4 envelope (100% supported by omni_protocol.py)
    }
    return { bytes: rawBytes, gz: false };
  }

  async function maybeGzipDecompress(gzBytes) {
    if (typeof DecompressionStream === "undefined") {
      throw new Error("DecompressionStream unavailable for gz envelope.");
    }
    const ds = new DecompressionStream("gzip");
    const writer = ds.writable.getWriter();
    writer.write(gzBytes);
    writer.close();
    const resp = new Response(ds.readable);
    return new Uint8Array(await resp.arrayBuffer());
  }

  async function encryptEnvelopeV4(pairSecretHex, contextId, payloadObj, opts = {}) {
    const key = hexToBytes(normalizePairSecretHex(pairSecretHex));
    const c = getSubtle();
    const iv = opts.nonce instanceof Uint8Array ? opts.nonce : c.getRandomValues(new Uint8Array(16));
    if (iv.length !== 16) {
      throw new Error("Nonce must be 16 bytes.");
    }
    const encKey = await hmacSha256Bytes(key, concatBytes(encoder.encode("omni-enc-v4:"), iv));
    const macKey = await hmacSha256Bytes(key, concatBytes(encoder.encode("omni-mac-v4:"), iv));
    const rawPlain = encoder.encode(JSON.stringify(payloadObj));
    const { bytes: plain, gz: useGz } =
      opts.forceGz === false ? { bytes: rawPlain, gz: false } : await maybeGzipCompress(rawPlain);
    const ks = await ctrKeystream(encKey, iv, plain.length);
    const ct = new Uint8Array(plain.length);
    for (let i = 0; i < plain.length; i++) {
      ct[i] = plain[i] ^ ks[i];
    }
    const gzFlag = useGz ? "1" : "0";
    const macInput = concatBytes(
      encoder.encode(`omni-v4|${String(contextId)}|${gzFlag}|`),
      iv,
      ct
    );
    const tag = await hmacSha256Bytes(macKey, macInput);
    return {
      v: 4,
      gz: useGz,
      nonce: bytesToBase64(iv),
      ct: bytesToBase64(ct),
      tag: bytesToBase64(tag),
    };
  }

  async function decryptEnvelopeV4(pairSecretHex, contextId, envelope) {
    if (!envelope || typeof envelope !== "object" || Number(envelope.v) !== 4) {
      throw new Error("Unsupported envelope version (expected v4).");
    }
    const key = hexToBytes(normalizePairSecretHex(pairSecretHex));
    const iv = base64ToBytes(envelope.nonce);
    const ct = base64ToBytes(envelope.ct);
    const tag = base64ToBytes(envelope.tag);
    const useGz = Boolean(envelope.gz);
    const gzFlag = useGz ? "1" : "0";
    const macKey = await hmacSha256Bytes(key, concatBytes(encoder.encode("omni-mac-v4:"), iv));
    const macInput = concatBytes(
      encoder.encode(`omni-v4|${String(contextId)}|${gzFlag}|`),
      iv,
      ct
    );
    const expectedTag = await hmacSha256Bytes(macKey, macInput);
    if (tag.length !== expectedTag.length) {
      throw new Error("Envelope HMAC verification failed.");
    }
    let diff = 0;
    for (let i = 0; i < tag.length; i++) diff |= tag[i] ^ expectedTag[i];
    if (diff !== 0) {
      throw new Error("Envelope HMAC verification failed.");
    }
    const encKey = await hmacSha256Bytes(key, concatBytes(encoder.encode("omni-enc-v4:"), iv));
    const ks = await ctrKeystream(encKey, iv, ct.length);
    const plain = new Uint8Array(ct.length);
    for (let i = 0; i < ct.length; i++) {
      plain[i] = ct[i] ^ ks[i];
    }
    const outBytes = useGz ? await maybeGzipDecompress(plain) : plain;
    return JSON.parse(decoder.decode(outBytes));
  }

  // ==================== CLIENT-SIDE SECRET REDACTION & X-RAY SCRUBBING ====================

  const SECRET_PATTERNS = [
    { re: /\bAIza[0-9A-Za-z\-_]{25,}\b/g, keepGroups: false },
    { re: /\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b/g, keepGroups: false },
    { re: /\bgithub_pat_[A-Za-z0-9_]{20,}\b/g, keepGroups: false },
    { re: /\bsk-[A-Za-z0-9\-_]{20,}\b/g, keepGroups: false },
    { re: /\b(?:CAVPAIR|OMNIPAIR|PAIR)[-_:]?[0-9a-fA-F\-_\s]{32,}\b/gi, keepGroups: false },
    { re: /\bBearer\s+[A-Za-z0-9._\-+/=]{16,}\b/gi, keepGroups: false },
    { re: /\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{8,}\b/g, keepGroups: false },
    {
      re: /((?:CLOUDFLARE_API_TOKEN|GITHUB_TOKEN|CAVERN_BRIDGE_PAIR_SECRET|CAVERNIZE_ADMIN_KEY|GEMINI_API_KEY|X-Vault-Token|X-Agent-Key|X-Admin-Key|Authorization)\s*[:=]\s*[\x22\x27]?)[A-Za-z0-9._\-+/=]{10,}([\x22\x27]?)/gi,
      keepGroups: true,
    },
  ];

  function redactSecrets(text, activePairSecretHex = "") {
    let s = String(text || "");
    if (!s) return "";
    for (const rule of SECRET_PATTERNS) {
      s = rule.keepGroups
        ? s.replace(rule.re, (_match, p1, p2) => `${p1}[REDACTED]${p2 || ""}`)
        : s.replace(rule.re, "[REDACTED]");
    }
    if (activePairSecretHex && activePairSecretHex.length >= 32) {
      const cleanHex = activePairSecretHex.toLowerCase();
      if (s.toLowerCase().includes(cleanHex)) {
        s = s.replace(new RegExp(cleanHex, "gi"), "[REDACTED_PAIR]");
      }
    }
    return s;
  }

  function scrubTextToken(val) {
    const s = String(val == null ? "" : val);
    return `<TEXT:${s.length}>`;
  }

  function scrubValueForXray(val, depth = 0) {
    if (val === null || val === undefined) return val;
    if (typeof val === "string") return scrubTextToken(val);
    if (typeof val === "number") return Number.isFinite(val) ? (Math.abs(val) <= 10000 ? val : "<NUM>") : "<NUM>";
    if (typeof val === "boolean") return val;
    if (depth >= 5) return Array.isArray(val) ? `[<ARR:${val.length}>]` : "{<OBJ>}";
    if (Array.isArray(val)) {
      const sample = val.slice(0, 4).map((item) => scrubValueForXray(item, depth + 1));
      if (val.length > 4) sample.push(`<+${val.length - 4} more>`);
      return sample;
    }
    if (typeof val === "object") {
      const out = {};
      const keys = Object.keys(val).slice(0, 18);
      for (const k of keys) {
        out[k.slice(0, 48)] = scrubValueForXray(val[k], depth + 1);
      }
      if (Object.keys(val).length > 18) {
        out.__moreKeys = Object.keys(val).length - 18;
      }
      return out;
    }
    return `<${typeof val}>`;
  }

  function sanitizeUrlPath(rawUrl) {
    try {
      const u = new URL(String(rawUrl || ""), "https://aistudio.google.com");
      const cleanPath = u.pathname
        .replace(/\/[A-Za-z0-9_-]{24,}/g, "/<ID>")
        .replace(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+/g, "<EMAIL>");
      return `${u.host}${cleanPath}`.slice(0, 140);
    } catch (_err) {
      return "<URL>";
    }
  }

  function extractConvIdFromUrl(rawUrl) {
    try {
      const u = new URL(String(rawUrl || ""), "https://aistudio.google.com");
      const patterns = [
        /\/(?:u\/\d+\/)?(?:app\/)?prompts\/(?!new_chat(?:\/|$))([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?apps\/drive\/([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?apps\/bundled\/([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?apps\/(?!drive(?:\/|$)|bundled(?:\/|$))([A-Za-z0-9_-]{6,64})/,
        /\/(?:u\/\d+\/)?chat\/([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?build\/([A-Za-z0-9_-]{3,64})/,
      ];
      for (const re of patterns) {
        const m = u.pathname.match(re);
        if (m && m[1]) {
          return `ais_${m[1].replace(/[^A-Za-z0-9_-]/g, "").slice(0, 56)}`;
        }
      }
      const slug = u.pathname.replace(/[^A-Za-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "home";
      return `ais_path_${slug}`;
    } catch (_err) {
      return "ais_unknown";
    }
  }

  function isGalleryOrIndexPage(rawUrl) {
    try {
      const u = new URL(String(rawUrl || ""), "https://aistudio.google.com");
      const p = u.pathname.replace(/\/+$/, "") || "/";
      return /^(?:\/u\/\d+)?(?:\/|\/apps|\/prompts|\/app|\/library|\/gallery|\/apikey)?$/i.test(p);
    } catch (_err) {
      return false;
    }
  }

  // ==================== NETWORK SHAPE & THINKING EXTRACTOR ====================

  function tryParseJsonLoose(rawText) {
    let t = String(rawText || "").trim();
    if (!t) return null;
    if (t.startsWith(")]}'")) {
      const nl = t.indexOf("\n");
      t = nl >= 0 ? t.slice(nl + 1).trim() : t.slice(4).trim();
    }
    try {
      return JSON.parse(t);
    } catch (_err) {
      return null;
    }
  }

  function extractThinkingAndTextFromJson(obj, out = { texts: [], thoughts: [], tools: [] }, depth = 0) {
    if (!obj || depth > 10) return out;
    if (Array.isArray(obj)) {
      for (let i = 0; i < Math.min(obj.length, 64); i++) {
        extractThinkingAndTextFromJson(obj[i], out, depth + 1);
      }
      return out;
    }
    if (typeof obj !== "object") return out;

    // Gemini / MakerSuite standard part shape: { text: "...", thought: true }
    if (typeof obj.text === "string" && obj.text.trim()) {
      const isThought =
        obj.thought === true ||
        obj.isThought === true ||
        obj.is_thought === true ||
        String(obj.role || "").toLowerCase().includes("thought") ||
        String(obj.type || "").toLowerCase().includes("thought");
      if (isThought) {
        out.thoughts.push(obj.text);
      } else {
        out.texts.push(obj.text);
      }
    }
    if (typeof obj.thought === "string" && obj.thought.trim()) {
      out.thoughts.push(obj.thought);
    }
    if (typeof obj.thinking === "string" && obj.thinking.trim()) {
      out.thoughts.push(obj.thinking);
    }
    if (obj.functionCall && typeof obj.functionCall === "object") {
      out.tools.push(String(obj.functionCall.name || "tool"));
    }
    for (const k of Object.keys(obj)) {
      if (k === "text" || k === "thought" || k === "thinking") continue;
      const v = obj[k];
      if (v && typeof v === "object") {
        extractThinkingAndTextFromJson(v, out, depth + 1);
      }
    }
    return out;
  }

  function parseNetworkPayload(rawText) {
    const text = String(rawText || "").slice(0, MAX_NET_BODY_BYTES);
    const out = { texts: [], thoughts: [], tools: [], scrubbedShape: null, isSse: false };
    if (!text.trim()) return out;

    // 1. Direct JSON or XSSI-prefixed Google RPC JSON
    const direct = tryParseJsonLoose(text);
    if (direct !== null) {
      extractThinkingAndTextFromJson(direct, out);
      out.scrubbedShape = scrubValueForXray(direct, 0);
      return out;
    }

    // 2. SSE (`data: {...}`) or line-delimited JSON chunks
    const lines = text.split(/\r?\n/);
    const shapes = [];
    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) continue;
      let candidate = line;
      if (line.startsWith("data:")) {
        out.isSse = true;
        candidate = line.slice(5).trim();
      }
      if (!candidate || candidate === "[DONE]") continue;
      const parsed = tryParseJsonLoose(candidate);
      if (parsed !== null) {
        extractThinkingAndTextFromJson(parsed, out);
        if (shapes.length < 3) {
          shapes.push(scrubValueForXray(parsed, 0));
        }
      }
    }
    if (shapes.length > 0) {
      out.scrubbedShape = shapes.length === 1 ? shapes[0] : shapes;
    } else {
      out.scrubbedShape = scrubTextToken(text);
    }
    return out;
  }

  function buildDomSkeleton(rootEl, maxNodes = 90) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return [];
    const interestingSelectors = [
      "ms-chat-turn",
      "ms-prompt-chunk",
      "ms-thought-chunk",
      "ms-thinking-chunk",
      "ms-reasoning-chunk",
      "ms-text-chunk",
      "ms-cmark-node",
      "ms-autosize-textarea",
      "mat-expansion-panel",
      "[data-turn-role]",
      "[data-message-author-role]",
      "[data-testid*='thought']",
      "[data-testid*='think']",
      "[aria-expanded]",
      "[role='log']",
      "[role='article']",
      "[role='listitem']",
      "[class*='turn']",
      "[class*='thought']",
      "[class*='think']",
      "[class*='reason']",
      "[class*='message']",
      "[class*='chat']",
      "details",
      "main",
    ];
    const seen = new Set();
    const nodes = [];
    for (const sel of interestingSelectors) {
      let found = [];
      try {
        found = Array.from(rootEl.querySelectorAll(sel));
      } catch (_err) {
        continue;
      }
      for (const el of found) {
        if (nodes.length >= maxNodes) break;
        if (seen.has(el)) continue;
        if (isInsideMirrorHost(el)) continue;
        seen.add(el);
        const tag = String(el.tagName || "").toLowerCase();
        const cls = typeof el.className === "string"
          ? el.className.trim().split(/\s+/).filter(Boolean).slice(0, 4).join(".")
          : "";
        const attrs = {};
        if (el.attributes) {
          for (let i = 0; i < el.attributes.length; i++) {
            const a = el.attributes[i];
            if (!a) continue;
            const n = a.name.toLowerCase();
            if (n === "role" || n.startsWith("data-") || n === "aria-expanded" || n === "aria-label") {
              attrs[n] = n === "aria-label" ? scrubTextToken(a.value) : String(a.value || "").slice(0, 32);
            }
          }
        }
        const txt = String(el.innerText || el.textContent || "").trim();
        nodes.push({
          tag,
          cls: cls.slice(0, 72),
          attrs: Object.keys(attrs).length ? attrs : undefined,
          textLen: txt.length,
          childCount: el.children ? el.children.length : 0,
        });
      }
      if (nodes.length >= maxNodes) break;
    }
    return nodes;
  }

  function buildXrayReport(urlStr, netSamples, domNodes, extra = null) {
    const base = {
      schemaVersion: 2,
      scriptVersion: SCRIPT_VERSION,
      capturedAtUtc: new Date().toISOString(),
      urlPath: sanitizeUrlPath(urlStr),
      convId: extractConvIdFromUrl(urlStr),
      netSampleCount: netSamples.length,
      thinkingObservedInNet: netSamples.some((s) => Boolean(s.hasThoughts)),
      liveThoughtsCapturedTurns: extra && Number.isFinite(extra.liveTurns) ? extra.liveTurns : 0,
      liveThoughtsCapturedChars: extra && Number.isFinite(extra.liveChars) ? extra.liveChars : 0,
      netSamples: netSamples.slice(-10),
      domNodeCount: domNodes.length,
      domSkeleton: domNodes.slice(0, 60),
    };
    let jsonStr = JSON.stringify(base);
    while (jsonStr.length > MAX_XRAY_JSON_BYTES && base.domSkeleton.length > 10) {
      base.domSkeleton.pop();
      jsonStr = JSON.stringify(base);
    }
    while (jsonStr.length > MAX_XRAY_JSON_BYTES && base.netSamples.length > 2) {
      base.netSamples.shift();
      jsonStr = JSON.stringify(base);
    }
    return base;
  }

  // ==================== COLLAPSE-IMMUNE LIVE THOUGHT VAULT & DOM EXTRACTOR ====================

  const THOUGHT_SELECTORS = [
    "ms-thought-chunk",
    "ms-thinking-chunk",
    "ms-reasoning-chunk",
    "[data-testid*='thought']",
    "[data-testid*='think']",
    "[data-testid*='reason']",
    "[aria-label*='Thought' i]",
    "[aria-label*='Thinking' i]",
    "[aria-label*='Pensamento' i]",
    "[class*='thought']",
    "[class*='thinking']",
    "[class*='reasoning']",
    "mat-expansion-panel",
    "details",
  ];
  const THOUGHT_SELECTOR_JOINED = THOUGHT_SELECTORS.join(", ");

  const COLLAPSED_THOUGHT_LINE_RE =
    /^(?:thought(?:\s+for)?\s+\d+(?:\.\d+)?\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes)?|pensou(?:\s+por)?\s+\d+(?:\.\d+)?\s*(?:s|seg|segs|segundo|segundos|m|min|minuto|minutos)?|razon[oó](?:\s+durante)?\s+\d+(?:\.\d+)?\s*(?:s|seg|segundos)?|thinking(?:\s+process)?\.{0,3}|pensando\.{0,3}|thoughts?|pensamentos?|processo\s+de\s+pensamento|racioc[ií]nio|show\s+thinking|hide\s+thinking|show\s+thoughts|hide\s+thoughts|mostrar\s+pensamentos?|ocultar\s+pensamentos?|expand\s+to\s+view\s+model\s+thoughts?|chevron_right|expand_more|expand_less|keyboard_arrow_down|keyboard_arrow_up)$/i;

  function isInsideMirrorHost(el) {
    let cur = el;
    let guard = 0;
    while (cur && guard < 24) {
      if (cur.id === "cavern-tm-mirror-host") return true;
      cur = cur.parentNode || cur.parentElement || null;
      guard++;
    }
    return false;
  }

  function isCollapsedThoughtPlaceholder(rawText) {
    const t = String(rawText || "").replace(/\r\n/g, "\n").trim();
    if (!t) return true;
    const lines = t
      .split("\n")
      .map((l) => l.trim())
      .filter(Boolean);
    if (lines.length === 0) return true;
    if (lines.every((l) => COLLAPSED_THOUGHT_LINE_RE.test(l))) {
      return true;
    }
    // Single short line like "Thought for 14 seconds" or "Pensou por 28 segundos (mostrar)"
    if (
      lines.length === 1 &&
      t.length <= 96 &&
      /^(?:thought\s+for\s+\d|pensou\s+por\s+\d|razon[oó]\s+durante\s+\d|expand\s+to\s+view\s+model\s+thoughts|show\s+thinking|mostrar\s+pensamentos|thinking\.{0,3}$|pensando\.{0,3}$)/i.test(
        t
      )
    ) {
      return true;
    }
    return false;
  }

  function normalizeThoughtText(rawText) {
    const raw = String(rawText || "").replace(/\r\n/g, "\n").trim();
    if (!raw) return "";
    const lines = raw.split("\n");
    // Strip UI chrome lines (toggle buttons, "Pensou por X segundos", Material icon names)
    const cleaned = [];
    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) {
        if (cleaned.length > 0 && cleaned[cleaned.length - 1] !== "") {
          cleaned.push("");
        }
        continue;
      }
      if (COLLAPSED_THOUGHT_LINE_RE.test(trimmed)) {
        continue;
      }
      cleaned.push(trimmed);
    }
    while (cleaned.length > 0 && cleaned[cleaned.length - 1] === "") {
      cleaned.pop();
    }
    const out = cleaned.join("\n").replace(/\n{3,}/g, "\n\n").trim();
    if (!out || isCollapsedThoughtPlaceholder(out)) return "";
    return out;
  }

  function commonPrefixLength(a, b) {
    const max = Math.min(a.length, b.length);
    let i = 0;
    while (i < max && a.charCodeAt(i) === b.charCodeAt(i)) i++;
    return i;
  }

  function mergeCapturedThinking(existingRaw, incomingRaw) {
    const existing = normalizeThoughtText(existingRaw);
    const incoming = normalizeThoughtText(incomingRaw);
    if (!incoming) return existing.slice(0, MAX_THINKING_CHARS);
    if (!existing) return incoming.slice(0, MAX_THINKING_CHARS);
    if (incoming === existing || existing.includes(incoming)) {
      return existing.slice(0, MAX_THINKING_CHARS);
    }
    if (incoming.includes(existing)) {
      return incoming.slice(0, MAX_THINKING_CHARS);
    }

    // Check if incoming is a live streaming extension/refinement of the last captured segment
    const sep = "\n\n";
    const segments = existing.split(sep).filter(Boolean);
    const lastSeg = segments[segments.length - 1] || "";
    const sharedPrefix = commonPrefixLength(lastSeg, incoming);
    const minLen = Math.min(lastSeg.length, incoming.length);
    if (sharedPrefix >= 24 || (minLen >= 10 && sharedPrefix >= Math.floor(minLen * 0.6))) {
      if (incoming.length >= lastSeg.length) {
        segments[segments.length - 1] = incoming;
        return segments.join(sep).slice(0, MAX_THINKING_CHARS);
      }
      return existing.slice(0, MAX_THINKING_CHARS);
    }

    // Check line/paragraph deduplication when AI Studio Build transitions between live thinking steps
    const stripMd = (s) => s.replace(/[*_\x60~#]+/g, "").replace(/\s+/g, " ").trim().toLowerCase();
    const existingPlain = stripMd(existing);
    const existingNormSet = new Set(segments.map((s) => stripMd(s)));
    const incomingParas = incoming
      .split(/\n{2,}/)
      .map((p) => p.trim())
      .filter((p) => {
        if (!p) return false;
        const pPlain = stripMd(p);
        if (!pPlain || existingNormSet.has(pPlain)) return false;
        if (pPlain.length >= 24 && existingPlain.includes(pPlain)) return false;
        return !existing.includes(p);
      });
    if (incomingParas.length === 0) {
      return existing.slice(0, MAX_THINKING_CHARS);
    }
    return `${existing}${sep}${incomingParas.join(sep)}`.slice(0, MAX_THINKING_CHARS);
  }

  function extractThoughtElementsFromRoot(rootEl) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return [];
    let rawEls = [];
    try {
      rawEls = Array.from(rootEl.querySelectorAll(THOUGHT_SELECTOR_JOINED));
    } catch (_err) {
      // Fallback per-selector if older browser rejects case-insensitive attr modifier
      const seen = new Set();
      for (const sel of THOUGHT_SELECTORS) {
        try {
          for (const el of rootEl.querySelectorAll(sel)) {
            if (!seen.has(el)) {
              seen.add(el);
              rawEls.push(el);
            }
          }
        } catch (_e2) {
          // ignore
        }
      }
    }
    return rawEls.filter((el) => el && !isInsideMirrorHost(el));
  }

  function elementMatchesThought(el) {
    if (!el || el.nodeType !== 1 || isInsideMirrorHost(el)) return false;
    const tag = String(el.tagName || "").toLowerCase();
    if (tag.includes("thought") || tag.includes("think") || tag.includes("reason") || tag === "mat-expansion-panel" || tag === "details") {
      return true;
    }
    const cls = typeof el.className === "string" ? el.className.toLowerCase() : "";
    if (cls.includes("thought") || cls.includes("think") || cls.includes("reason")) return true;
    const tid = String((el.getAttribute && (el.getAttribute("data-testid") || el.getAttribute("aria-label"))) || "").toLowerCase();
    return tid.includes("thought") || tid.includes("think") || tid.includes("pensamento") || tid.includes("reason");
  }

  function extractThoughtTextFromElements(thoughtEls) {
    let merged = "";
    const rawParts = [];
    for (const te of thoughtEls) {
      const raw = String(te.innerText || te.textContent || "").trim();
      if (!raw) continue;
      rawParts.push(raw);
      merged = mergeCapturedThinking(merged, raw);
    }
    return { merged, rawParts };
  }

  const QUOTA_EXHAUSTED_RE =
    /(?:você atingiu o limite diário|atingiu o limite de uso|reached your daily limit|quota exceeded|resource_exhausted|rate limit exceeded|faça upgrade para continuar o fluxo)/i;

  const BUILD_MODEL_SPLIT_RE =
    /\n(?=(?:check_circle\n)?(?:Gemini \d(?:\.\d)?[^\n]*\n|Model\n|Thoughts\n|Thought for \d|Pensou por \d|Thinking\n|Pensando\n|Action history\n|summarize_auto\n))/i;

  function detectQuotaExhaustion(text) {
    const s = String(text || "");
    if (!s) return { quotaInterrupted: false, matchedText: "" };
    const m = s.match(QUOTA_EXHAUSTED_RE);
    return {
      quotaInterrupted: Boolean(m),
      matchedText: m ? String(m[0]).trim() : "",
    };
  }

  function splitMergedBuildTurnText(rawText) {
    const cleaned = String(rawText || "").replace(/\r\n/g, "\n").trim();
    if (!cleaned) {
      return { isMerged: false, userText: "", modelText: "", quotaInterrupted: false };
    }
    const q = detectQuotaExhaustion(cleaned);
    const m = cleaned.match(BUILD_MODEL_SPLIT_RE);
    if (!m || typeof m.index !== "number" || m.index <= 0) {
      return {
        isMerged: false,
        userText: "",
        modelText: cleaned,
        quotaInterrupted: q.quotaInterrupted,
      };
    }
    const userPart = cleaned.slice(0, m.index).trim();
    const modelPart = cleaned.slice(m.index).trim();
    if (!userPart || !modelPart) {
      return {
        isMerged: false,
        userText: "",
        modelText: cleaned,
        quotaInterrupted: q.quotaInterrupted,
      };
    }
    return {
      isMerged: true,
      userText: userPart,
      modelText: modelPart,
      quotaInterrupted: q.quotaInterrupted,
    };
  }

  function getTimelineMaxSeq(timelineArr) {
    if (!Array.isArray(timelineArr) || timelineArr.length === 0) return 0;
    const last = timelineArr[timelineArr.length - 1];
    return last && Number.isFinite(Number(last.seq)) ? Number(last.seq) : timelineArr.length;
  }

  function appendTimelineEvent(timelineArr, kind, label, detail = "", tsMs = Date.now()) {
    if (!Array.isArray(timelineArr)) return false;
    const cleanKind = String(kind || "EVENT").trim().toUpperCase().slice(0, 24);
    const cleanLabel = String(label || "").replace(/\s+/g, " ").trim().slice(0, 180);
    const cleanDetail = String(detail || "").trim().slice(0, 600);
    if (!cleanLabel && !cleanDetail) return false;
    // Deduplicate against recent identical kind+label+detail entry so we only record genuine state transitions
    for (let i = timelineArr.length - 1; i >= Math.max(0, timelineArr.length - 16); i--) {
      const prev = timelineArr[i];
      if (prev && prev.kind === cleanKind && prev.label === cleanLabel && prev.detail === cleanDetail) {
        return false;
      }
    }
    const nextSeq = getTimelineMaxSeq(timelineArr) + 1;
    timelineArr.push({
      seq: nextSeq,
      tsMs: Number(tsMs) || Date.now(),
      kind: cleanKind,
      label: cleanLabel,
      detail: cleanDetail,
    });
    if (timelineArr.length > 240) {
      timelineArr.splice(0, timelineArr.length - 240);
    }
    return true;
  }

  function extractToolTransitionsFromRoot(rootEl, timelineArr = null) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return [];
    const toolSelectors = [
      "[class*='tool-call']",
      "[class*='action-item']",
      "[class*='step-item']",
      "[class*='command-card']",
      "[class*='tool-chip']",
      "ms-tool-call",
      "[data-testid*='tool']",
      "[data-testid*='action']",
    ];
    const seenTools = [];
    const seenSet = new Set();
    for (const sel of toolSelectors) {
      let nodes = [];
      try {
        nodes = Array.from(rootEl.querySelectorAll(sel));
      } catch (_err) {
        continue;
      }
      for (const node of nodes) {
        if (!node || isInsideMirrorHost(node)) continue;
        const txt = String(node.innerText || node.textContent || "").replace(/\s+/g, " ").trim();
        if (!txt || txt.length < 3 || txt.length > 500) continue;
        const cls = String(node.className || "").toLowerCase();
        const isRunning =
          /\b(?:running|executing|rodando|executando|in progress|loading)\b/i.test(txt) ||
          cls.includes("running") ||
          cls.includes("loading") ||
          cls.includes("pending") ||
          Boolean(node.querySelector && node.querySelector("mat-spinner, [class*='spinner'], [role='progressbar']"));
        const statusKind = isRunning ? "TOOL_RUN" : "TOOL_DONE";
        const shortLabel = txt.slice(0, 160);
        const key = `${statusKind}:${shortLabel}`;
        if (!seenSet.has(key)) {
          seenSet.add(key);
          seenTools.push(shortLabel);
          if (timelineArr) {
            appendTimelineEvent(timelineArr, statusKind, shortLabel);
          }
        }
      }
    }
    return seenTools.slice(0, 24);
  }

  function extractDomTurns(doc, thoughtVaultForConv = null, timelineVaultForConv = null) {
    if (!doc || typeof doc.querySelectorAll !== "function") return [];
    const turnSelectors = [
      "ms-chat-turn",
      "[data-turn-role]",
      "[data-message-author-role]",
      "article[data-turn-id]",
      "[class*='chat-turn']",
      "[class*='turn-container']",
      "[class*='chat-message']",
      "[class*='message-container']",
    ];
    let elements = [];
    for (const sel of turnSelectors) {
      try {
        const found = Array.from(doc.querySelectorAll(sel)).filter((el) => !isInsideMirrorHost(el));
        if (found.length > 0) {
          elements = found;
          break;
        }
      } catch (_err) {
        continue;
      }
    }
    const matchedThoughtEls = new Set();
    const turns = [];
    for (let idx = 0; idx < elements.length; idx++) {
      const el = elements[idx];
      const roleAttr = (
        (el.getAttribute && el.getAttribute("data-turn-role")) ||
        (el.getAttribute && el.getAttribute("data-message-author-role")) ||
        (el.getAttribute && el.getAttribute("data-author")) ||
        ""
      ).toLowerCase();
      const cls = String(el.className || "").toLowerCase();
      let role = "model";
      if (roleAttr.includes("user") || cls.includes("user") || (el.querySelector && el.querySelector("[data-turn-role='user']"))) {
        role = "user";
      } else if (roleAttr.includes("model") || roleAttr.includes("assistant") || cls.includes("model")) {
        role = "model";
      } else if (idx % 2 === 0 && (!el.querySelector || !el.querySelector("ms-thought-chunk, [class*='thought'], [class*='think']"))) {
        role = "user";
      }

      const thoughtEls = extractThoughtElementsFromRoot(el);
      for (const te of thoughtEls) matchedThoughtEls.add(te);
      const { merged: domThinking, rawParts } = extractThoughtTextFromElements(thoughtEls);
      const turnTools = extractToolTransitionsFromRoot(el, timelineVaultForConv);

      let fullText = String(el.innerText || el.textContent || "").trim();
      for (const tp of rawParts) {
        if (tp.length > 4 && fullText.includes(tp)) {
          fullText = fullText.replace(tp, "").trim();
        }
      }

      const rawId = (el.getAttribute && el.getAttribute("data-turn-id")) || el.id || `dom_turn_${idx}`;
      const baseEventId = String(rawId).replace(/[^A-Za-z0-9_-]/g, "_").slice(0, 44) || `dom_turn_${idx}`;

      const splitInfo = splitMergedBuildTurnText(fullText);
      if (splitInfo.isMerged) {
        const userEventId = `${baseEventId}_u`;
        const modelEventId = `${baseEventId}_m`;
        if (timelineVaultForConv) {
          appendTimelineEvent(timelineVaultForConv, "USER_PROMPT", splitInfo.userText.slice(0, 160));
        }
        turns.push({
          eventId: userEventId,
          index: turns.length,
          role: "user",
          kind: "turn",
          text: splitInfo.userText.slice(0, 32000),
          thinking: "",
          tools: [],
          quotaInterrupted: false,
          source: "dom_split",
        });

        let finalThinking = domThinking;
        if (thoughtVaultForConv && typeof thoughtVaultForConv === "object") {
          const legacyThinking = thoughtVaultForConv[baseEventId] || "";
          finalThinking = mergeCapturedThinking(
            mergeCapturedThinking(legacyThinking, thoughtVaultForConv[modelEventId] || ""),
            domThinking
          );
          if (finalThinking) {
            thoughtVaultForConv[modelEventId] = finalThinking;
            thoughtVaultForConv[baseEventId] = finalThinking;
          }
        }
        if (timelineVaultForConv) {
          if (finalThinking) {
            appendTimelineEvent(
              timelineVaultForConv,
              "THOUGHT_SNAPSHOT",
              `thought_len=${finalThinking.length}`,
              finalThinking.slice(-360)
            );
          }
          if (splitInfo.quotaInterrupted) {
            appendTimelineEvent(timelineVaultForConv, "QUOTA_EXHAUSTED", "AI Studio daily quota limit reached mid-turn", splitInfo.modelText.slice(0, 240));
          } else if (splitInfo.modelText) {
            appendTimelineEvent(timelineVaultForConv, "MODEL_REPLY", splitInfo.modelText.slice(0, 160));
          }
        }
        turns.push({
          eventId: modelEventId,
          index: turns.length,
          role: "model",
          kind: finalThinking && !splitInfo.modelText ? "thinking" : "turn",
          text: splitInfo.modelText.slice(0, 32000),
          thinking: finalThinking.slice(0, MAX_THINKING_CHARS),
          tools: turnTools,
          quotaInterrupted: splitInfo.quotaInterrupted,
           timeline: Array.isArray(timelineVaultForConv) ? timelineVaultForConv.slice(-60) : [],
          source: "dom_split",
        });
        continue;
      }

      let finalThinking = domThinking;
      if (thoughtVaultForConv && typeof thoughtVaultForConv === "object") {
        finalThinking = mergeCapturedThinking(thoughtVaultForConv[baseEventId] || "", domThinking);
        if (finalThinking) {
          thoughtVaultForConv[baseEventId] = finalThinking;
        }
      }

      // If a block has thoughts or quota error banner, it is a model turn (or contains model state)
      const qInfo = detectQuotaExhaustion(fullText);
      if (finalThinking && role === "user" && qInfo.quotaInterrupted) {
        role = "model";
      }

      if (!fullText && !finalThinking) continue;

      if (timelineVaultForConv) {
        if (role === "user" && fullText) {
          appendTimelineEvent(timelineVaultForConv, "USER_PROMPT", fullText.slice(0, 160));
        }
        if (finalThinking) {
          appendTimelineEvent(
            timelineVaultForConv,
            "THOUGHT_SNAPSHOT",
            `thought_len=${finalThinking.length}`,
            finalThinking.slice(-360)
          );
        }
        if (qInfo.quotaInterrupted) {
          appendTimelineEvent(timelineVaultForConv, "QUOTA_EXHAUSTED", qInfo.matchedText || "Quota exhausted", fullText.slice(0, 240));
        } else if (role === "model" && fullText) {
          appendTimelineEvent(timelineVaultForConv, "MODEL_REPLY", fullText.slice(0, 160));
        }
      }

      turns.push({
        eventId: baseEventId,
        index: turns.length,
        role,
        kind: finalThinking && !fullText ? "thinking" : "turn",
        text: fullText.slice(0, 32000),
        thinking: finalThinking.slice(0, MAX_THINKING_CHARS),
        tools: turnTools,
        quotaInterrupted: qInfo.quotaInterrupted,
        timeline: role === "model" && Array.isArray(timelineVaultForConv) ? timelineVaultForConv.slice(-60) : [],
        source: "dom",
      });
    }

    // Also harvest document-level tool transitions & quota banners outside turn wrappers
    const rootNode = doc.body || doc.documentElement || doc;
    const docTools = extractToolTransitionsFromRoot(rootNode, timelineVaultForConv);
    const bodyText = String((rootNode && (rootNode.innerText || rootNode.textContent)) || "");
    const docQuota = detectQuotaExhaustion(bodyText);
    if (docQuota.quotaInterrupted && timelineVaultForConv) {
      appendTimelineEvent(timelineVaultForConv, "QUOTA_EXHAUSTED", docQuota.matchedText || "Quota limit banner in page");
    }

    // Standalone live thought fallback (captures AI Studio Build streaming thought cards outside matched turn wrappers)
    const allDocThoughtEls = extractThoughtElementsFromRoot(rootNode);
    const orphanThoughtEls = allDocThoughtEls.filter((te) => !matchedThoughtEls.has(te));
    if (orphanThoughtEls.length > 0) {
      const { merged: orphanThinking } = extractThoughtTextFromElements(orphanThoughtEls);
      if (orphanThinking) {
        if (timelineVaultForConv) {
          appendTimelineEvent(
            timelineVaultForConv,
            "THOUGHT_STREAM",
            `live_thought_len=${orphanThinking.length}`,
            orphanThinking.slice(-360)
          );
        }
        let targetTurn = null;
        for (let i = turns.length - 1; i >= 0; i--) {
          if (turns[i].role === "model") {
            targetTurn = turns[i];
            break;
          }
        }
        if (targetTurn) {
          const prevVault = (thoughtVaultForConv && thoughtVaultForConv[targetTurn.eventId]) || targetTurn.thinking;
          const combinedThinking = mergeCapturedThinking(prevVault, orphanThinking);
          targetTurn.thinking = combinedThinking;
          if (docTools.length > 0 && (!targetTurn.tools || targetTurn.tools.length === 0)) {
            targetTurn.tools = docTools;
          }
          if (docQuota.quotaInterrupted) {
            targetTurn.quotaInterrupted = true;
          }
          if (thoughtVaultForConv) thoughtVaultForConv[targetTurn.eventId] = combinedThinking;
        } else {
          const liveId = "live_stream_thinking";
          const prevVault = (thoughtVaultForConv && thoughtVaultForConv[liveId]) || "";
          const combinedThinking = mergeCapturedThinking(prevVault, orphanThinking);
          if (thoughtVaultForConv && combinedThinking) thoughtVaultForConv[liveId] = combinedThinking;
          if (combinedThinking) {
            turns.push({
              eventId: liveId,
              index: turns.length,
              role: "model",
              kind: "thinking",
              text: "",
              thinking: combinedThinking.slice(0, MAX_THINKING_CHARS),
              tools: docTools,
              quotaInterrupted: docQuota.quotaInterrupted,
              timeline: Array.isArray(timelineVaultForConv) ? timelineVaultForConv.slice(-60) : [],
              source: "dom_live",
            });
          }
        }
      }
    }

    if (docQuota.quotaInterrupted && turns.length > 0) {
      turns[turns.length - 1].quotaInterrupted = true;
    }

    return turns;
  }

  function harvestThinkingFromNodes(nodes, targetEventId, thoughtVaultForConv, timelineVaultForConv = null) {
    if (!nodes || !thoughtVaultForConv) return 0;
    let addedChars = 0;
    const key = String(targetEventId || "live_stream_thinking");
    const list = Array.isArray(nodes) ? nodes : Array.from(nodes);
    for (const node of list) {
      if (!node || node.nodeType !== 1 || isInsideMirrorHost(node)) continue;
      if (timelineVaultForConv) {
        extractToolTransitionsFromRoot(node, timelineVaultForConv);
      }
      let candidateText = "";
      if (elementMatchesThought(node)) {
        candidateText = String(node.innerText || node.textContent || "").trim();
      } else if (typeof node.querySelectorAll === "function") {
        const inner = extractThoughtElementsFromRoot(node);
        if (inner.length > 0) {
          candidateText = extractThoughtTextFromElements(inner).merged;
        }
      }
      if (!candidateText) continue;
      const before = thoughtVaultForConv[key] || "";
      const after = mergeCapturedThinking(before, candidateText);
      if (after.length > before.length) {
        thoughtVaultForConv[key] = after;
        addedChars += after.length - before.length;
        if (timelineVaultForConv) {
          appendTimelineEvent(timelineVaultForConv, "THOUGHT_DELTA", `+${after.length - before.length} chars (total ${after.length})`, after.slice(-280));
        }
      }
    }
    return addedChars;
  }

  function autoSendPromptToAiStudio(promptText = ".", rootDoc = null) {
    const doc = rootDoc || (typeof document !== "undefined" ? document : null);
    if (!doc || typeof doc.querySelectorAll !== "function") {
      return { ok: false, error: "document_unavailable" };
    }
    const textToSend = String(promptText || ".");
    const inputSelectors = [
      "textarea[aria-label*='prompt' i]",
      "textarea[aria-label*='type' i]",
      "textarea[aria-label*='digite' i]",
      "textarea[aria-label*='message' i]",
      "textarea[placeholder*='prompt' i]",
      "textarea[placeholder*='ask' i]",
      "textarea[placeholder*='digite' i]",
      "ms-prompt-input-wrapper textarea",
      "ms-autosize-textarea textarea",
      "textarea",
      "[contenteditable='true'][role='textbox']",
    ];
    let inputEl = null;
    for (const sel of inputSelectors) {
      try {
        const found = Array.from(doc.querySelectorAll(sel)).filter((el) => !isInsideMirrorHost(el) && !el.disabled);
        if (found.length > 0) {
          inputEl = found[found.length - 1];
          break;
        }
      } catch (_err) {
        continue;
      }
    }
    if (!inputEl) {
      return { ok: false, error: "prompt_input_not_found" };
    }

    try {
      if (typeof inputEl.focus === "function") inputEl.focus();
      const tag = String(inputEl.tagName || "").toLowerCase();
      if (tag === "textarea" || tag === "input") {
        // Use native prototype value setter so Angular/React signal bindings detect the change
        const proto =
          (typeof HTMLTextAreaElement !== "undefined" && HTMLTextAreaElement.prototype) ||
          Object.getPrototypeOf(inputEl);
        const desc = proto ? Object.getOwnPropertyDescriptor(proto, "value") : null;
        if (desc && typeof desc.set === "function") {
          desc.set.call(inputEl, textToSend);
        } else {
          inputEl.value = textToSend;
        }
      } else {
        inputEl.textContent = textToSend;
      }
      if (typeof Event === "function") {
        inputEl.dispatchEvent(new Event("input", { bubbles: true, cancelable: true }));
        inputEl.dispatchEvent(new Event("change", { bubbles: true, cancelable: true }));
      }
    } catch (setErr) {
      return { ok: false, error: String(setErr && setErr.message ? setErr.message : setErr) };
    }

    // Locate the Run / Send / Submit button in AI Studio Build or Chat
    const btnSelectors = [
      "button[aria-label*='Run' i]",
      "button[aria-label*='Send' i]",
      "button[aria-label*='Submit' i]",
      "button[aria-label*='Enviar' i]",
      "button[aria-label*='Executar' i]",
      "ms-run-button button",
      "button.run-button",
      "button[type='submit']",
    ];
    let sendBtn = null;
    for (const sel of btnSelectors) {
      try {
        const btns = Array.from(doc.querySelectorAll(sel)).filter((b) => !isInsideMirrorHost(b) && !b.disabled);
        if (btns.length > 0) {
          sendBtn = btns[btns.length - 1];
          break;
        }
      } catch (_err) {
        continue;
      }
    }

    if (sendBtn && typeof sendBtn.click === "function") {
      sendBtn.click();
      return { ok: true, method: "button_click", prompt: textToSend };
    }

    // Fallback: dispatch Enter & Ctrl+Enter keydown on the prompt input
    if (typeof KeyboardEvent === "function") {
      inputEl.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, ctrlKey: true, bubbles: true })
      );
      inputEl.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true })
      );
      return { ok: true, method: "keyboard_enter", prompt: textToSend };
    }
    return { ok: true, method: "input_only", prompt: textToSend };
  }

  // ==================== PURE QUAD-VIEW, HOST ROUTING & VISIBILITY SHIELD HELPERS ====================

  function classifyHostContext(rawUrl, windowName = "") {
    try {
      const u = new URL(String(rawUrl || "https://aistudio.google.com/"));
      const hostname = String(u.hostname || "").toLowerCase();
      const search = String(u.search || "");
      const tileMatch = search.match(/[?&]cavern_quad_tile=([1-4])\b/);
      const nameMatch = String(windowName || "").match(/^cavern_quad_tile_([1-4])$/);
      const quadTileNum = tileMatch ? parseInt(tileMatch[1], 10) : nameMatch ? parseInt(nameMatch[1], 10) : 0;
      const isQuadHostPage = /[?&]cavern_quad_host=1\b/.test(search);
      const isDirectQuadMode = /[?&]cavern_direct=1\b/.test(search);
      const quadSourceUrl = u.searchParams.get("cavern_src") || "";
      const srcSlotRaw = parseInt(u.searchParams.get("cavern_src_slot") || "0", 10);
      const quadSourceSlotIdx = Number.isFinite(srcSlotRaw) && srcSlotRaw >= 0 && srcSlotRaw <= 9 ? srcSlotRaw : 0;
      return {
        hostname,
        isPreviewRunApp: /\.run\.app$/i.test(hostname),
        isAiStudioHost: hostname === "aistudio.google.com",
        isGoogleHost: /^(?:www\.)?google\.com(?:\.br)?$/i.test(hostname),
        isEdgeBingHost: /(?:^|\.)(?:bing\.com|msn\.com)$/i.test(hostname),
        isQuadHostPage,
        isDirectQuadMode,
        isQuadChildTile: quadTileNum >= 1 && quadTileNum <= 4,
        quadTileNum,
        quadSourceUrl,
        quadSourceSlotIdx,
      };
    } catch (_err) {
      return {
        hostname: "",
        isPreviewRunApp: false,
        isAiStudioHost: false,
        isGoogleHost: false,
        isEdgeBingHost: false,
        isQuadHostPage: false,
        isDirectQuadMode: false,
        isQuadChildTile: false,
        quadTileNum: 0,
        quadSourceUrl: "",
        quadSourceSlotIdx: 0,
      };
    }
  }

  function isFrameBlockedOrigin(rawUrl) {
    try {
      const u = new URL(String(rawUrl || ""));
      const h = String(u.hostname || "").toLowerCase();
      return h === "aistudio.google.com" || h === "accounts.google.com" || h === "myaccount.google.com";
    } catch (_err) {
      return false;
    }
  }

  function buildGoogleSearchTileUrl(slotIndex, query = "") {
    // ?igu=1 tells Google Search to omit X-Frame-Options: SAMEORIGIN so all 4 tiles load cleanly inside the 2x2 grid.
    // Use /search?igu=1 when a query is supplied so Google executes the search immediately (instead of showing an empty /webhp box).
    const idx = Number.isFinite(Number(slotIndex)) ? Math.max(0, Math.min(9, Number(slotIndex))) : 0;
    const cleanQ = String(query || "").trim();
    if (cleanQ) {
      return `https://www.google.com/search?igu=1&hl=pt-BR&authuser=${idx}&q=${encodeURIComponent(cleanQ)}&cavern_quad_tile=${idx + 1}`;
    }
    return `https://www.google.com/webhp?igu=1&hl=pt-BR&authuser=${idx}&cavern_quad_tile=${idx + 1}`;
  }

  function isHttpUrl(raw) {
    const lc = String(raw || "").trim().toLowerCase();
    return lc.startsWith("http://") || lc.startsWith("https://");
  }

  function hasUnframeExtensionMarker(doc) {
    try {
      const root = doc && doc.documentElement;
      return Boolean(root && root.getAttribute && root.getAttribute("data-cavern-unframe-ext"));
    } catch (_err) {
      return false;
    }
  }

  function buildDirectAiStudioTileUrl(slotIndex, overrideUrl = "") {
    const idx = Number.isFinite(Number(slotIndex)) ? Math.max(0, Math.min(9, Number(slotIndex))) : 0;
    const tileNum = Math.min(4, idx + 1);
    const cleanOverride = String(overrideUrl || "").trim();
    if (cleanOverride && isHttpUrl(cleanOverride)) {
      try {
        const u = new URL(cleanOverride);
        if (String(u.hostname || "").toLowerCase() === "aistudio.google.com") {
          u.searchParams.delete("cavern_quad_host");
          u.searchParams.delete("cavern_direct");
          u.searchParams.delete("cavern_src");
          u.searchParams.delete("cavern_src_slot");
          u.searchParams.set("cavern_quad_tile", String(tileNum));
          return u.toString();
        }
      } catch (_err) {
        // fallback below
      }
    }
    return `https://aistudio.google.com/u/${idx}/apps?cavern_quad_tile=${tileNum}`;
  }

  function buildQuadHostUrl(sourceUrl = "", sourceSlotIdx = 0, directAiStudio = false) {
    // When Cavern Unframe MV3 extension is active (or directAiStudio=true), host directly on aistudio.google.com
    // so all 4 AI Studio tiles (/u/0..3/apps) are 100% same-origin first-party with full cookies & DOM access!
    const slot = Number.isFinite(Number(sourceSlotIdx)) ? Math.max(0, Math.min(9, Number(sourceSlotIdx))) : 0;
    const cleanSrc = String(sourceUrl || "").trim();
    if (directAiStudio) {
      const au = new URL("https://aistudio.google.com/apps");
      au.searchParams.set("cavern_quad_host", "1");
      au.searchParams.set("cavern_direct", "1");
      au.searchParams.set("cavern_src_slot", String(slot));
      if (isHttpUrl(cleanSrc) && !/[?&]cavern_quad_host=1\b/.test(cleanSrc)) {
        au.searchParams.set("cavern_src", cleanSrc.slice(0, 1200));
      }
      return au.toString();
    }
    // Without the Unframe extension, host on www.google.com/webhp?igu=1 so Google Search tiles work first-party.
    const u = new URL("https://www.google.com/webhp");
    u.searchParams.set("igu", "1");
    u.searchParams.set("hl", "pt-BR");
    u.searchParams.set("cavern_quad_host", "1");
    u.searchParams.set("cavern_src_slot", String(slot));
    if (isHttpUrl(cleanSrc) && !/[?&]cavern_quad_host=1\b/.test(cleanSrc)) {
      u.searchParams.set("cavern_src", cleanSrc.slice(0, 1200));
    }
    return u.toString();
  }

  function rewriteUrlForQuadTile(rawHref, tileNum, baseUrl = "https://www.google.com/", allowDirectBlocked = false) {
    const cleanHref = String(rawHref || "").trim();
    if (!cleanHref || cleanHref.startsWith("#") || /^(?:javascript|mailto|tel|data|blob):/i.test(cleanHref)) {
      return cleanHref;
    }
    try {
      let u = new URL(cleanHref, baseUrl);
      const host = String(u.hostname || "").toLowerCase();
      // Unwrap Google /url?q=... redirect links so clicks navigate cleanly inside the tile
      if (/^(?:www\.)?google\.com(?:\.br)?$/i.test(host) && u.pathname === "/url") {
        const target = u.searchParams.get("q") || u.searchParams.get("url") || "";
        if (isHttpUrl(target)) {
          u = new URL(target);
        }
      }
      const finalHost = String(u.hostname || "").toLowerCase();
      if (/^(?:www\.)?google\.com(?:\.br)?$/i.test(finalHost)) {
        u.searchParams.delete("cavern_quad_host");
        u.searchParams.delete("cavern_direct");
        u.searchParams.delete("cavern_src");
        u.searchParams.delete("cavern_src_slot");
        if (!u.searchParams.has("igu")) {
          u.searchParams.set("igu", "1");
        }
      }
      if (
        tileNum >= 1 &&
        tileNum <= 4 &&
        (allowDirectBlocked || !isFrameBlockedOrigin(u.toString())) &&
        /^https?:$/i.test(u.protocol)
      ) {
        u.searchParams.set("cavern_quad_tile", String(tileNum));
      }
      return u.toString();
    } catch (_err) {
      return cleanHref;
    }
  }

  function resolveQuadTileInitialUrl(slotIndex, sourceUrl = "", sourceSlotIdx = 0, directAiStudio = false) {
    const idx = Number.isFinite(Number(slotIndex)) ? Math.max(0, Math.min(3, Number(slotIndex))) : 0;
    const cleanSrc = String(sourceUrl || "").trim();
    if (directAiStudio) {
      const override = idx === 0 && cleanSrc.includes("aistudio.google.com") ? cleanSrc : "";
      return {
        url: buildDirectAiStudioTileUrl(idx, override),
        fromSource: Boolean(override),
        xfoFallback: false,
        directAiStudio: true,
        sourceUrl: override || "",
      };
    }
    if (idx === 0 && isHttpUrl(cleanSrc) && !/[?&]cavern_quad_host=1\b/.test(cleanSrc)) {
      if (isFrameBlockedOrigin(cleanSrc)) {
        // AI Studio / Accounts send X-Frame-Options: DENY; open instant Google Search for Google AI Studio on the same account!
        return {
          url: buildGoogleSearchTileUrl(sourceSlotIdx, DEFAULT_AI_STUDIO_QUERY),
          fromSource: false,
          xfoFallback: true,
          directAiStudio: false,
          sourceUrl: cleanSrc,
        };
      }
      const rewritten = rewriteUrlForQuadTile(cleanSrc, 1, cleanSrc, false);
      return {
        url: rewritten,
        fromSource: true,
        xfoFallback: false,
        directAiStudio: false,
        sourceUrl: cleanSrc,
      };
    }
    return {
      url: buildGoogleSearchTileUrl(idx),
      fromSource: false,
      xfoFallback: false,
      directAiStudio: false,
      sourceUrl: "",
    };
  }

  function createVisibilityShieldDescriptor(isEnabledFn, origHiddenGetter, origStateGetter) {
    return {
      getHidden() {
        if (typeof isEnabledFn === "function" && isEnabledFn()) return false;
        return typeof origHiddenGetter === "function" ? Boolean(origHiddenGetter()) : false;
      },
      getVisibilityState() {
        if (typeof isEnabledFn === "function" && isEnabledFn()) return "visible";
        return typeof origStateGetter === "function" ? String(origStateGetter() || "visible") : "visible";
      },
      shouldBlockEvent(eventType, isWindowTarget = false) {
        if (!(typeof isEnabledFn === "function" && isEnabledFn())) return false;
        const t = String(eventType || "").toLowerCase();
        if (
          t === "visibilitychange" ||
          t === "webkitvisibilitychange" ||
          t === "freeze" ||
          t === "resume" ||
          t === "pagehide"
        ) {
          return true;
        }
        return Boolean(isWindowTarget && t === "blur");
      },
    };
  }

  function isAllowedGoogleCookieDomainForBundle(rawDomain) {
    const d = String(rawDomain || "").trim().toLowerCase().replace(/^\.+/, "");
    if (!d) return false;
    return (
      d === "google.com" ||
      d.endsWith(".google.com") ||
      d === "google.com.br" ||
      d.endsWith(".google.com.br") ||
      d === "googleapis.com" ||
      d.endsWith(".googleapis.com") ||
      d === "gstatic.com" ||
      d.endsWith(".gstatic.com") ||
      d === "googleusercontent.com" ||
      d.endsWith(".googleusercontent.com") ||
      d === "withgoogle.com" ||
      d.endsWith(".withgoogle.com")
    );
  }

  function mapCookieSameSiteForBundle(raw) {
    const s = String(raw || "").toLowerCase();
    if (s === "no_restriction" || s === "none") return "None";
    if (s === "strict") return "Strict";
    if (s === "lax") return "Lax";
    return "";
  }

  function computeTurnsFingerprint(convId, turns, vaultStats) {
    const tSeq = Number((vaultStats && (vaultStats.timelineSeq ?? vaultStats.timelineFrames)) || 0);
    const liveChars = Number((vaultStats && vaultStats.liveChars) || 0);
    const list = Array.isArray(turns) ? turns : [];
    let acc = `${convId}|${list.length}|${liveChars}|${tSeq}`;
    for (let i = Math.max(0, list.length - 4); i < list.length; i++) {
      const t = list[i];
      const txt = String((t && t.text) || "");
      const thk = String((t && t.thinking) || "");
      const txtTail = txt.slice(-48).replace(/\s+/g, " ");
      const thkTail = thk.slice(-48).replace(/\s+/g, " ");
      acc += `|${t.eventId}:${t.role}:${txt.length}:${thk.length}:${t.quotaInterrupted ? 1 : 0}:${(t.tools || []).length}:${txtTail}:${thkTail}`;
    }
    return acc;
  }

  function shouldSkipTurnCollapse(prevSentThinkingLen, effectiveThinkingLen, prevSentTextLen, cleanTextLen, quotaInterrupted) {
    if (quotaInterrupted) return false;
    if (prevSentThinkingLen > 0 && effectiveThinkingLen < prevSentThinkingLen) {
      // Never drop a turn whose answer text just appeared or grew!
      if (cleanTextLen > prevSentTextLen) return false;
      return true;
    }
    return false;
  }

  function isSyncLockStale(syncingNow, syncStartedAtMs, nowMs = Date.now(), maxAgeMs = 25000) {
    if (!syncingNow) return false;
    if (!syncStartedAtMs || !Number.isFinite(syncStartedAtMs)) return true;
    return nowMs - syncStartedAtMs >= maxAgeMs;
  }

  function createGuardedRequestPromise(executor, timeoutMs = 15000, hardPadMs = 4000) {
    return new Promise((resolve, reject) => {
      let settled = false;
      let handle = null;
      const effectiveHardMs = Math.max(50, Number(timeoutMs) + Number(hardPadMs));
      const hardTimer = setTimeout(() => {
        if (settled) return;
        settled = true;
        try {
          if (handle && typeof handle.abort === "function") handle.abort();
        } catch (_err) {
          // ignore abort errors
        }
        reject(new Error(`Hard timeout after ${effectiveHardMs}ms`));
      }, effectiveHardMs);

      const finish = (fn, val) => {
        if (settled) return;
        settled = true;
        clearTimeout(hardTimer);
        fn(val);
      };

      try {
        handle = executor(
          (val) => finish(resolve, val),
          (err) => finish(reject, err instanceof Error ? err : new Error(String(err)))
        );
      } catch (err) {
        finish(reject, err instanceof Error ? err : new Error(String(err)));
      }
    });
  }

  function buildOmniAgentCookieBundle(rawCookies, sourceLabel = `tampermonkey/${SCRIPT_VERSION}`, nowSec = Math.floor(Date.now() / 1000)) {
    const list = Array.isArray(rawCookies) ? rawCookies : [];
    const dedup = new Map();
    for (const c of list) {
      if (!c || !c.name || !isAllowedGoogleCookieDomainForBundle(c.domain)) continue;
      const exp = typeof c.expirationDate === "number" ? Math.floor(c.expirationDate) : null;
      if (exp !== null && exp > 0 && exp <= nowSec) continue;
      const dom = String(c.domain || "").trim();
      const path = String(c.path || "/");
      const key = `${dom}|${path}|${c.name}`;
      const existing = dedup.get(key);
      if (!existing || (!existing.value && c.value)) {
        dedup.set(key, {
          name: String(c.name),
          value: String(c.value || ""),
          domain: dom,
          path,
          secure: Boolean(c.secure),
          httpOnly: Boolean(c.httpOnly),
          hostOnly: typeof c.hostOnly === "boolean" ? c.hostOnly : !dom.startsWith("."),
          sameSite: mapCookieSameSiteForBundle(c.sameSite),
          expirationDate: exp,
        });
      }
    }
    const cookies = Array.from(dedup.values());
    const httpOnlyCount = cookies.filter((c) => Boolean(c.httpOnly)).length;
    const hasStrictGoogleSid = cookies.some((c) =>
      /^(?:HSID|SSID|__Secure-1PSID|__Secure-3PSID|__Secure-1PSIDTS|__Secure-3PSIDTS)$/i.test(c.name)
    );
    const hasGooglePsidTs = cookies.some((c) =>
      /^(?:__Secure-1PSIDTS|__Secure-3PSIDTS|SIDCC|__Secure-1PSIDCC|__Secure-3PSIDCC)$/i.test(c.name)
    );
    const hasStrictAccountsLsid = cookies.some((c) => /^(?:LSID|__Host-1PLSID|__Host-3PLSID)$/i.test(c.name));
    const hasGoogleSid = hasStrictGoogleSid;
    const hasAccountsAuth = hasStrictAccountsLsid;
    const hasAiStudioAuth = cookies.some((c) => /^(?:OSID|__Secure-OSID|__Host-OSID)$/i.test(c.name));
    const hasAuth = hasStrictGoogleSid || hasStrictAccountsLsid || hasAiStudioAuth;
    return {
      format: "cavern_cookie_bundle_v1",
      copyMode: "all_available",
      exportedAtUtc: new Date().toISOString(),
      source: String(sourceLabel || `tampermonkey/${SCRIPT_VERSION}`),
      cookieCount: cookies.length,
      httpOnlyCount,
      hasAuth,
      hasGoogleSid,
      hasStrictGoogleSid,
      hasGooglePsidTs,
      hasAccountsAuth,
      hasStrictAccountsLsid,
      hasAiStudioAuth,
      cookies,
    };
  }

  // Export pure core for Node.js unit & Python-interop tests
  const TEST_EXPORTS = {
    SCRIPT_VERSION,
    normalizePairSecretHex,
    computeDeviceHash,
    computePublicKnockId,
    verifyPairSecretMatchesPublicProfile,
    computeAgentKey,
    computeLocalFsKey,
    encryptEnvelopeV4,
    decryptEnvelopeV4,
    redactSecrets,
    scrubTextToken,
    scrubValueForXray,
    sanitizeUrlPath,
    extractConvIdFromUrl,
    isGalleryOrIndexPage,
    parseNetworkPayload,
    buildDomSkeleton,
    buildXrayReport,
    isCollapsedThoughtPlaceholder,
    normalizeThoughtText,
    mergeCapturedThinking,
    detectQuotaExhaustion,
    splitMergedBuildTurnText,
    getTimelineMaxSeq,
    appendTimelineEvent,
    extractToolTransitionsFromRoot,
    extractDomTurns,
    harvestThinkingFromNodes,
    autoSendPromptToAiStudio,
    classifyHostContext,
    isFrameBlockedOrigin,
    hasUnframeExtensionMarker,
    buildDirectAiStudioTileUrl,
    buildGoogleSearchTileUrl,
    buildQuadHostUrl,
    rewriteUrlForQuadTile,
    resolveQuadTileInitialUrl,
    createVisibilityShieldDescriptor,
    computeTurnsFingerprint,
    shouldSkipTurnCollapse,
    isSyncLockStale,
    createGuardedRequestPromise,
    buildOmniAgentCookieBundle,
  };
  if (typeof globalThis !== "undefined") {
    globalThis.__CAVERN_TM_EXPORTS__ = TEST_EXPORTS;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = TEST_EXPORTS;
  }

  // Stop here when running headless in Node.js unit tests
  if (typeof window === "undefined" || typeof document === "undefined") {
    return;
  }

  const hostCtx = classifyHostContext(window.location ? window.location.href : "", window.name || "");
  const isQuadChildTile = hostCtx.isQuadChildTile;
  const isQuadHostPage = hostCtx.isQuadHostPage;
  const isAiStudioHost = hostCtx.isAiStudioHost;
  const isGoogleHost = hostCtx.isGoogleHost;
  const isEdgeBingHost = hostCtx.isEdgeBingHost;

  // Never run inside preview *.run.app apps or unrelated third-party ad/embed iframes
  try {
    if (hostCtx.isPreviewRunApp) return;
    if (window.self !== window.top && !isQuadChildTile) {
      return;
    }
  } catch (_err) {
    return;
  }

  // ==================== BROWSER RUNTIME STATE & CONFIG ====================

  const state = {
    relayUrl: DEFAULT_RELAY_URL,
    localTermuxUrl: DEFAULT_LOCAL_TERMUX_URL,
    pairSecret: "",
    paused: false,
    autoPokeEnabled: true,
    keepAliveEnabled: true,
    keepAliveAudioArmed: false,
    keepAliveWebLockActive: false,
    keepAliveWakeLockActive: false,
    directAiStudioQuadEnabled: false,
    quadViewOpen: false,
    quadSourceUrl: hostCtx.quadSourceUrl || "",
    quadSourceSlotIdx: hostCtx.quadSourceSlotIdx || 0,
    quadSlots: ["/u/0/", "/u/1/", "/u/2/", "/u/3/"],
    status: "unconfigured", // unconfigured | syncing | synced | error | paused
    localTierStatus: "unknown", // ok | offline | unknown
    cloudTierStatus: "unknown", // ok | error | unknown
    availableUpdateVersion: "",
    availableUpdateSource: "",
    lastError: "",
    lastSyncUtc: "",
    syncedTurns: 0,
    syncedThoughts: 0,
    xrayUploadedUtc: "",
    xrayAutoSent: false,
    sentHashes: new Map(), // `${convId}:${eventId}` -> sha256
    sentThinkingLens: new Map(), // `${convId}:${eventId}` -> thinkingChars sent
    sentTextLens: new Map(), // `${convId}:${eventId}` -> textChars sent
    thoughtVault: {}, // { [convId]: { [eventId]: mergedThinkingText } }
    timelineVault: {}, // { [convId]: [ { seq, tsMs, kind, label, detail } ] }
    hydratedConvs: new Set(),
    lastActiveModelEventId: "live_stream_thinking",
    lastDomFingerprint: "",
    quotaAlertFlushedForConv: new Set(),
    lastHandledPokeTs: 0,
    liveCapturingUntilMs: 0,
    vaultDirty: false,
    vaultPersistTimer: null,
    harvestTimer: null,
    lastHarvestMs: 0,
    liveFlushTimer: null,
    netSamples: [],
    netTurnsBuffer: [],
    syncTimer: null,
    syncingNow: false,
    syncStartedAtMs: 0,
    pendingSyncRetry: false,
    syncFailureCount: 0,
    nextRetryAfterMs: 0,
    lastUrl: "",
    observedBody: null,
    domObserver: null,
    lastSyncMessage: "",
    uiPanelOpen: false,
    uiConfigOpen: false,
  };

  function getCurrentAccountSlot() {
    const p = String((window.location && window.location.pathname) || "");
    const m = p.match(/\/u\/(\d+)\b/);
    if (m) return `u${m[1]}`;
    const s = String((window.location && window.location.search) || "");
    const qm = s.match(/[?&]authuser=(\d+)\b/);
    return qm ? `u${qm[1]}` : "u0";
  }

  function getCurrentAccountSlotIdx() {
    const idx = parseInt(getCurrentAccountSlot().replace("u", ""), 10);
    return Number.isFinite(idx) && idx >= 0 && idx <= 9 ? idx : 0;
  }

  function buildSlotAccountUrl(slotIndex) {
    return buildGoogleSearchTileUrl(slotIndex);
  }

  function buildAiStudioAccountTabUrl(slotIndex) {
    const curPath = isAiStudioHost
      ? String((window.location && window.location.pathname) || "/")
      : `/u/${slotIndex}/apps`;
    let targetPath = curPath;
    if (/\/u\/\d+\b/.test(curPath)) {
      targetPath = curPath.replace(/\/u\/\d+\b/, `/u/${slotIndex}`);
    } else {
      targetPath = `/u/${slotIndex}${curPath.startsWith("/") ? curPath : `/${curPath}`}`;
    }
    return `https://aistudio.google.com${targetPath}`;
  }

  // ==================== 4-LAYER ANTI-RESUMING BACKGROUND KEEP-ALIVE (AI STUDIO) ====================

  let keepAliveAudioCtx = null;
  let keepAliveLockResolver = null;
  let keepAliveWakeLockSentinel = null;

  function installVisibilityKeepAliveShield() {
    const pageWin = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;
    const pageDoc = pageWin.document || document;
    if (!pageDoc || pageWin.__cavernKeepAliveShieldInstalled) return;
    pageWin.__cavernKeepAliveShieldInstalled = true;

    const docProto = (pageWin.Document && pageWin.Document.prototype) || Object.getPrototypeOf(pageDoc);
    const origHiddenDesc = docProto ? Object.getOwnPropertyDescriptor(docProto, "hidden") : null;
    const origStateDesc = docProto ? Object.getOwnPropertyDescriptor(docProto, "visibilityState") : null;
    const shield = createVisibilityShieldDescriptor(
      () => Boolean(state.keepAliveEnabled),
      origHiddenDesc && origHiddenDesc.get ? () => origHiddenDesc.get.call(pageDoc) : null,
      origStateDesc && origStateDesc.get ? () => origStateDesc.get.call(pageDoc) : null
    );

    const patchProp = (target, prop, getter) => {
      if (!target) return;
      try {
        Object.defineProperty(target, prop, {
          configurable: true,
          enumerable: true,
          get: getter,
        });
      } catch (_err) {
        // non-configurable on some engines; capture-phase listener below still blocks events
      }
    };

    patchProp(docProto, "hidden", () => shield.getHidden());
    patchProp(docProto, "webkitHidden", () => shield.getHidden());
    patchProp(docProto, "visibilityState", () => shield.getVisibilityState());
    patchProp(docProto, "webkitVisibilityState", () => shield.getVisibilityState());
    patchProp(pageDoc, "hidden", () => shield.getHidden());
    patchProp(pageDoc, "visibilityState", () => shield.getVisibilityState());

    const origDocAdd = pageDoc.addEventListener.bind(pageDoc);
    const origWinAdd = pageWin.addEventListener.bind(pageWin);

    const swallowDocEvent = (ev) => {
      if (shield.shouldBlockEvent(ev && ev.type, false)) {
        ev.stopImmediatePropagation();
      }
    };
    const swallowWinEvent = (ev) => {
      if (shield.shouldBlockEvent(ev && ev.type, true)) {
        ev.stopImmediatePropagation();
      }
    };
    for (const evName of ["visibilitychange", "webkitvisibilitychange", "freeze", "resume", "pagehide"]) {
      origDocAdd(evName, swallowDocEvent, true);
      origWinAdd(evName, swallowWinEvent, true);
    }
    origWinAdd("blur", swallowWinEvent, true);

    pageDoc.addEventListener = function (type, listener, options) {
      if (shield.shouldBlockEvent(type, false)) {
        return undefined;
      }
      return origDocAdd(type, listener, options);
    };
    pageWin.addEventListener = function (type, listener, options) {
      if (shield.shouldBlockEvent(type, true)) {
        return undefined;
      }
      return origWinAdd(type, listener, options);
    };
  }

  function armWebLockKeepAlive() {
    if (!state.keepAliveEnabled || state.keepAliveWebLockActive) return;
    try {
      const nav = (typeof unsafeWindow !== "undefined" ? unsafeWindow.navigator : navigator) || navigator;
      if (!nav || !nav.locks || typeof nav.locks.request !== "function") return;
      state.keepAliveWebLockActive = true;
      nav.locks
        .request("cavern_aistudio_keepalive_v1", () => new Promise((resolve) => {
          keepAliveLockResolver = resolve;
        }))
        .catch(() => {
          state.keepAliveWebLockActive = false;
        });
    } catch (_err) {
      state.keepAliveWebLockActive = false;
    }
  }

  function releaseWebLockKeepAlive() {
    if (typeof keepAliveLockResolver === "function") {
      const fn = keepAliveLockResolver;
      keepAliveLockResolver = null;
      try {
        fn();
      } catch (_err) {
        // ignore
      }
    }
    state.keepAliveWebLockActive = false;
  }

  function armSilentAudioKeepAlive() {
    if (!state.keepAliveEnabled) return;
    try {
      const pageWin = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;
      const AudioCtor = pageWin.AudioContext || pageWin.webkitAudioContext || window.AudioContext || window.webkitAudioContext;
      if (!AudioCtor) return;
      if (!keepAliveAudioCtx) {
        const ctx = new AudioCtor();
        const gain = ctx.createGain();
        // -120 dB ultra-silent signal: 100% inaudible, CSP-safe (no media-src data: URL), prevents Chromium background throttling/freeze!
        gain.gain.value = 0.000001;
        let srcNode = null;
        if (typeof ctx.createConstantSource === "function") {
          srcNode = ctx.createConstantSource();
          srcNode.offset.value = 1;
        } else {
          srcNode = ctx.createOscillator();
          srcNode.frequency.value = 1;
        }
        srcNode.connect(gain);
        gain.connect(ctx.destination);
        srcNode.start();
        keepAliveAudioCtx = ctx;
      }
      if (keepAliveAudioCtx.state === "suspended" && typeof keepAliveAudioCtx.resume === "function") {
        keepAliveAudioCtx.resume().then(() => {
          state.keepAliveAudioArmed = keepAliveAudioCtx && keepAliveAudioCtx.state === "running";
          updateUi();
        }).catch(() => {});
      } else {
        state.keepAliveAudioArmed = keepAliveAudioCtx.state === "running";
      }
    } catch (_err) {
      // ignore autoplay restriction until user gesture
    }
  }

  function stopSilentAudioKeepAlive() {
    if (keepAliveAudioCtx) {
      try {
        keepAliveAudioCtx.close();
      } catch (_err) {
        // ignore
      }
      keepAliveAudioCtx = null;
    }
    state.keepAliveAudioArmed = false;
  }

  function armScreenWakeLock() {
    if (!state.keepAliveEnabled) return;
    try {
      const nav = (typeof unsafeWindow !== "undefined" ? unsafeWindow.navigator : navigator) || navigator;
      if (!nav || !nav.wakeLock || typeof nav.wakeLock.request !== "function") return;
      if (keepAliveWakeLockSentinel) return;
      nav.wakeLock
        .request("screen")
        .then((sentinel) => {
          keepAliveWakeLockSentinel = sentinel;
          state.keepAliveWakeLockActive = true;
          sentinel.addEventListener("release", () => {
            keepAliveWakeLockSentinel = null;
            state.keepAliveWakeLockActive = false;
          });
        })
        .catch(() => {
          state.keepAliveWakeLockActive = false;
        });
    } catch (_err) {
      // ignore
    }
  }

  function installBackgroundKeepAliveEngine() {
    if (!isAiStudioHost) return;
    installVisibilityKeepAliveShield();
    if (state.keepAliveEnabled) {
      armWebLockKeepAlive();
      armScreenWakeLock();
    }
    const armOnGesture = () => {
      if (!state.keepAliveEnabled) return;
      armWebLockKeepAlive();
      armSilentAudioKeepAlive();
      armScreenWakeLock();
    };
    window.addEventListener("pointerdown", armOnGesture, { capture: true, passive: true });
    window.addEventListener("touchstart", armOnGesture, { capture: true, passive: true });
    window.addEventListener("keydown", armOnGesture, { capture: true, passive: true });
    window.addEventListener("click", armOnGesture, { capture: true, passive: true });
    // Gentle 25s heartbeat keeps JS timer queue & local Termux channel warm in background
    setInterval(() => {
      if (!state.keepAliveEnabled) return;
      if (keepAliveAudioCtx && keepAliveAudioCtx.state === "suspended") {
        keepAliveAudioCtx.resume().catch(() => {});
      }
      if (!state.keepAliveWebLockActive) {
        armWebLockKeepAlive();
      }
      if (state.localTermuxUrl && state.pairSecret) {
        buildLocalTermuxAuthHeaders()
          .then((h) => gmPostOrGet("GET", `${state.localTermuxUrl}/local/userscript/meta`, h, undefined, 2000))
          .catch(() => {});
      }
    }, 25000);
  }

  // ==================== QUAD CHILD TILE LINK/FORM CONTAINMENT ====================

  function installQuadTileContainment(tileNum) {
    if (!isQuadChildTile) return;
    const pageWin = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;

    const ensureBaseSelf = () => {
      try {
        const head = document.head || document.documentElement;
        if (!head) return;
        let baseEl = document.querySelector("base");
        if (!baseEl) {
          baseEl = document.createElement("base");
          head.insertBefore(baseEl, head.firstChild);
        }
        baseEl.setAttribute("target", "_self");
      } catch (_err) {
        // ignore
      }
    };

    const sanitizeTargetsInRoot = (root) => {
      if (!root || typeof root.querySelectorAll !== "function") return;
      try {
        const links = root.querySelectorAll("a[target], form[target]");
        for (const el of links) {
          const t = String(el.getAttribute("target") || "").toLowerCase();
          if (t && t !== "_self") {
            el.setAttribute("target", "_self");
          }
        }
      } catch (_err) {
        // ignore
      }
    };

    // Intercept window.open inside tile so popups stay inside this exact tile instead of replacing the full screen!
    try {
      pageWin.open = function (url) {
        if (url) {
          const next = rewriteUrlForQuadTile(String(url), tileNum, window.location.href);
          if (next) {
            window.location.assign(next);
          }
        }
        return pageWin;
      };
    } catch (_err) {
      // ignore
    }

    // Capture-phase click interceptor keeps embeddable links inside this tile AND prevents X-Frame-Options white screens
    // by opening blocked origins (e.g. aistudio.google.com) in a real Edge tab when the Unframe extension is NOT active.
    document.addEventListener(
      "click",
      (ev) => {
        try {
          let cur = ev.target;
          while (cur && cur !== document && String(cur.tagName || "").toUpperCase() !== "A") {
            cur = cur.parentNode || cur.parentElement;
          }
          if (!cur || String(cur.tagName || "").toUpperCase() !== "A") return;
          if (isInsideMirrorHost(cur)) return;
          const rawHref = cur.getAttribute("href") || "";
          if (!rawHref || rawHref.startsWith("#") || /^javascript:/i.test(rawHref)) return;
          const directOk = isDirectAiStudioQuadActive();
          const rewritten = rewriteUrlForQuadTile(rawHref, tileNum, window.location.href, directOk);
          if (!directOk && isFrameBlockedOrigin(rewritten || cur.href)) {
            ev.preventDefault();
            ev.stopPropagation();
            openUrlInNewTab(rewritten || cur.href);
            return;
          }
          cur.setAttribute("target", "_self");
          if (rewritten && rewritten !== cur.href) {
            cur.setAttribute("href", rewritten);
          }
        } catch (_err) {
          // ignore
        }
      },
      true
    );

    // Capture-phase form submit interceptor preserves igu=1 & cavern_quad_tile=N on Google Search submits
    document.addEventListener(
      "submit",
      (ev) => {
        try {
          const form = ev.target;
          if (!form || String(form.tagName || "").toUpperCase() !== "FORM") return;
          form.setAttribute("target", "_self");
          const action = String(form.getAttribute("action") || window.location.pathname || "");
          if (isGoogleHost || /google\.com/i.test(action)) {
            const ensureHidden = (name, val) => {
              let inp = form.querySelector(`input[name="${name}"]`);
              if (!inp) {
                inp = document.createElement("input");
                inp.type = "hidden";
                inp.name = name;
                form.appendChild(inp);
              }
              inp.value = String(val);
            };
            ensureHidden("igu", "1");
            ensureHidden("cavern_quad_tile", tileNum);
          }
        } catch (_err) {
          // ignore
        }
      },
      true
    );

    const bootContainment = () => {
      ensureBaseSelf();
      sanitizeTargetsInRoot(document);
      const target = document.body || document.documentElement;
      if (target) {
        const obs = new MutationObserver(() => {
          ensureBaseSelf();
          sanitizeTargetsInRoot(document);
        });
        obs.observe(target, { childList: true, subtree: true });
      }
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", bootContainment, { once: true });
    } else {
      bootContainment();
    }
  }

  function readStoredJson(storageKey = STORAGE_KEY_CFG) {
    try {
      if (typeof GM_getValue === "function") {
        const raw = GM_getValue(storageKey, "");
        if (raw) return typeof raw === "string" ? JSON.parse(raw) : raw;
      }
    } catch (_err) {
      // fallback to localStorage
    }
    try {
      if (typeof localStorage !== "undefined") {
        const raw = localStorage.getItem(storageKey);
        if (raw) return JSON.parse(raw);
      }
    } catch (_err) {
      // ignore
    }
    return null;
  }

  function writeStoredJson(obj, storageKey = STORAGE_KEY_CFG) {
    const serialized = JSON.stringify(obj);
    try {
      if (typeof GM_setValue === "function") {
        GM_setValue(storageKey, serialized);
      }
    } catch (_err) {
      // ignore
    }
    try {
      if (typeof localStorage !== "undefined") {
        localStorage.setItem(storageKey, serialized);
      }
    } catch (_err) {
      // ignore
    }
  }

  function tryAutoPairFromUrlHash() {
    try {
      const h = String((window.location && window.location.hash) || "");
      const m = h.match(/(?:^|[#&?])cavern_pair=([0-9a-fA-F]{64})(?:&|$)/);
      if (!m) return false;
      const secretHex = normalizePairSecretHex(m[1]);
      const urlMatch = h.match(/(?:^|[#&?])cavern_relay=(https%3A%2F%2F[^&]+|https:\/\/[^&]+)/i);
      const relay = urlMatch ? decodeURIComponent(urlMatch[1]).replace(/\/+$/, "") : state.relayUrl || DEFAULT_RELAY_URL;
      state.relayUrl = relay;
      state.pairSecret = secretHex;
      state.paused = false;
      state.status = "synced";
      writeStoredJson({
        relayUrl: relay,
        localTermuxUrl: state.localTermuxUrl,
        pairSecret: secretHex,
        paused: false,
        autoPokeEnabled: state.autoPokeEnabled,
      });
      if (window.history && typeof window.history.replaceState === "function") {
        const cleanUrl = window.location.pathname + window.location.search;
        window.history.replaceState(null, "", cleanUrl);
      }
      return true;
    } catch (_err) {
      return false;
    }
  }

  function isDirectAiStudioQuadActive() {
    return Boolean(
      hasUnframeExtensionMarker(document) ||
        hostCtx.isDirectQuadMode ||
        state.directAiStudioQuadEnabled
    );
  }

  function persistConfigSnapshot() {
    writeStoredJson({
      relayUrl: state.relayUrl || DEFAULT_RELAY_URL,
      localTermuxUrl: state.localTermuxUrl || DEFAULT_LOCAL_TERMUX_URL,
      pairSecret: state.pairSecret || "",
      paused: Boolean(state.paused),
      autoPokeEnabled: Boolean(state.autoPokeEnabled),
      keepAliveEnabled: Boolean(state.keepAliveEnabled),
      directAiStudioQuadEnabled: Boolean(state.directAiStudioQuadEnabled),
    });
  }

  function loadConfig() {
    const parsed = readStoredJson(STORAGE_KEY_CFG);
    if (parsed && typeof parsed === "object") {
      state.relayUrl = String(parsed.relayUrl || DEFAULT_RELAY_URL).trim().replace(/\/+$/, "");
      state.localTermuxUrl = String(parsed.localTermuxUrl || DEFAULT_LOCAL_TERMUX_URL).trim().replace(/\/+$/, "");
      state.pairSecret = String(parsed.pairSecret || "").trim();
      state.paused = Boolean(parsed.paused);
      if (parsed.autoPokeEnabled !== undefined) {
        state.autoPokeEnabled = Boolean(parsed.autoPokeEnabled);
      }
      if (parsed.keepAliveEnabled !== undefined) {
        state.keepAliveEnabled = Boolean(parsed.keepAliveEnabled);
      }
      if (parsed.directAiStudioQuadEnabled !== undefined) {
        state.directAiStudioQuadEnabled = Boolean(parsed.directAiStudioQuadEnabled);
      }
    }
    if (!state.relayUrl) state.relayUrl = DEFAULT_RELAY_URL;
    if (!state.localTermuxUrl) state.localTermuxUrl = DEFAULT_LOCAL_TERMUX_URL;
    tryAutoPairFromUrlHash();
    if (state.relayUrl && state.pairSecret) {
      state.status = state.paused ? "paused" : "synced";
      if (isAiStudioHost) {
        verifyPairSecretMatchesPublicProfile(state.pairSecret).catch((err) => {
          state.lastError = String(err && err.message ? err.message : err);
          state.status = "error";
          state.uiPanelOpen = true;
          state.uiConfigOpen = true;
          updateUi();
        });
      }
    } else {
      state.status = "unconfigured";
    }
  }

  function saveConfig(relayUrl, pairSecret, paused = state.paused) {
    const cleanUrl = String(relayUrl || DEFAULT_RELAY_URL).trim().replace(/\/+$/, "");
    const cleanSecret = normalizePairSecretHex(pairSecret);
    if (!/^https:\/\/[a-z0-9.-]+/i.test(cleanUrl)) {
      throw new Error("Relay URL must start with https://");
    }
    state.relayUrl = cleanUrl;
    state.pairSecret = cleanSecret;
    state.paused = Boolean(paused);
    state.lastError = "";
    state.status = state.paused ? "paused" : "synced";
    persistConfigSnapshot();
    updateUi();
  }

  function gmPostOrGet(method, url, headers, bodyObj, timeoutMs = 15000) {
    if (typeof GM_xmlhttpRequest !== "function") {
      return Promise.reject(new Error("GM_xmlhttpRequest not granted."));
    }
    return createGuardedRequestPromise((resolve, reject) => {
      return GM_xmlhttpRequest({
        method,
        url,
        headers: {
          ...headers,
          ...(bodyObj !== undefined ? { "Content-Type": "application/json; charset=utf-8" } : {}),
        },
        data: bodyObj !== undefined ? JSON.stringify(bodyObj) : undefined,
        timeout: timeoutMs,
        onload(resp) {
          let parsed = null;
          try {
            parsed = resp.responseText ? JSON.parse(resp.responseText) : {};
          } catch (_err) {
            parsed = { ok: false, error: resp.responseText || `HTTP ${resp.status}` };
          }
          resolve({ status: resp.status, json: parsed, rawText: resp.responseText || "" });
        },
        onerror() {
          reject(new Error(`Network error contacting ${url}`));
        },
        ontimeout() {
          reject(new Error(`Timeout contacting ${url}`));
        },
        onabort() {
          reject(new Error(`Aborted contacting ${url}`));
        },
      });
    }, timeoutMs, 4000);
  }

  async function buildCloudAuthHeaders() {
    await verifyPairSecretMatchesPublicProfile(state.pairSecret);
    return {
      Accept: "application/json",
      "X-Device-Hash": await computeDeviceHash(state.pairSecret),
      "X-Agent-Key": await computeAgentKey(state.pairSecret),
      "X-Agent-Channel": "browser",
    };
  }

  async function buildLocalTermuxAuthHeaders() {
    await verifyPairSecretMatchesPublicProfile(state.pairSecret);
    return {
      Accept: "application/json",
      "X-Omni-Local-Key": await computeLocalFsKey(state.pairSecret),
      "X-Agent-Channel": "browser-local",
    };
  }

  // ==================== LOCAL, TIMELINE & CLOUD THOUGHT VAULT PERSISTENCE ====================

  function getConvThoughtVault(convId) {
    if (!state.thoughtVault[convId] || typeof state.thoughtVault[convId] !== "object") {
      state.thoughtVault[convId] = {};
    }
    return state.thoughtVault[convId];
  }

  function getConvTimelineVault(convId) {
    if (!Array.isArray(state.timelineVault[convId])) {
      state.timelineVault[convId] = [];
    }
    return state.timelineVault[convId];
  }

  function getConvVaultStats(convId) {
    const v = state.thoughtVault[convId];
    const tl = state.timelineVault[convId];
    let liveTurns = 0;
    let liveChars = 0;
    if (v && typeof v === "object") {
      for (const val of Object.values(v)) {
        if (typeof val === "string" && val.length > 0) {
          liveTurns++;
          liveChars += val.length;
        }
      }
    }
    return {
      liveTurns,
      liveChars,
      timelineFrames: Array.isArray(tl) ? tl.length : 0,
      timelineSeq: getTimelineMaxSeq(tl),
    };
  }

  function loadThoughtVaultFromStorage() {
    const parsedThoughts = readStoredJson(STORAGE_KEY_THOUGHTS);
    if (parsedThoughts && typeof parsedThoughts === "object") {
      state.thoughtVault = parsedThoughts;
    }
    const parsedTimeline = readStoredJson(STORAGE_KEY_TIMELINE);
    if (parsedTimeline && typeof parsedTimeline === "object") {
      state.timelineVault = parsedTimeline;
    }
  }

  function schedulePersistThoughtVault() {
    if (state.vaultPersistTimer) return;
    state.vaultPersistTimer = setTimeout(() => {
      state.vaultPersistTimer = null;
      try {
        const activeConvId = extractConvIdFromUrl(window.location.href);
        const evictOldest = (obj, maxBytes, maxConvs) => {
          const keys = Object.keys(obj);
          while (keys.length > maxConvs) {
            const idx = keys.findIndex((k) => k !== activeConvId);
            const dropKey = idx >= 0 ? keys.splice(idx, 1)[0] : keys.shift();
            if (dropKey) delete obj[dropKey];
          }
          let serialized = JSON.stringify(obj);
          while (serialized.length > maxBytes) {
            const remKeys = Object.keys(obj).filter((k) => k !== activeConvId);
            if (remKeys.length > 0) {
              delete obj[remKeys[0]];
              serialized = JSON.stringify(obj);
              continue;
            }
            // Trim active conv if it alone exceeds budget
            const active = obj[activeConvId];
            if (Array.isArray(active) && active.length > 40) {
              obj[activeConvId] = active.slice(-Math.floor(active.length / 2));
              serialized = JSON.stringify(obj);
              continue;
            }
            if (active && typeof active === "object") {
              const turnKeys = Object.keys(active);
              if (turnKeys.length > 2) {
                delete active[turnKeys[0]];
                serialized = JSON.stringify(obj);
                continue;
              }
            }
            break;
          }
          return serialized.length <= maxBytes;
        };

        if (evictOldest(state.thoughtVault, 240000, 8)) {
          writeStoredJson(state.thoughtVault, STORAGE_KEY_THOUGHTS);
        }
        if (evictOldest(state.timelineVault, 240000, 8)) {
          writeStoredJson(state.timelineVault, STORAGE_KEY_TIMELINE);
        }
      } catch (_err) {
        // ignore quota errors
      }
    }, 800);
  }

  async function hydrateThoughtVaultFromTiers(convId, force = false) {
    if (!state.pairSecret || !convId) return;
    if (!force && state.hydratedConvs.has(convId)) return;
    state.hydratedConvs.add(convId);

    const vault = getConvThoughtVault(convId);
    const tlVault = getConvTimelineVault(convId);
    let hydratedAny = false;

    // 1. Hydrate from Local Termux (127.0.0.1:47921) and Cloudflare DO in parallel
    const tasks = [];
    if (state.localTermuxUrl) {
      tasks.push(
        (async () => {
          const lHeaders = await buildLocalTermuxAuthHeaders();
          const lRes = await gmPostOrGet(
            "GET",
            `${state.localTermuxUrl}/local/transcript/pull?convId=${encodeURIComponent(convId)}&afterSeq=0&limit=200`,
            lHeaders,
            undefined,
            3500
          );
          if (lRes.status === 200 && lRes.json && lRes.json.ok && Array.isArray(lRes.json.events)) {
            state.localTierStatus = "ok";
            for (const ev of lRes.json.events) {
              if (!ev || !ev.eventId) continue;
              const dec = ev.payload && typeof ev.payload === "object" ? ev.payload : null;
              if (dec && typeof dec.thinking === "string" && dec.thinking.trim()) {
                const merged = mergeCapturedThinking(vault[ev.eventId] || "", dec.thinking);
                if (merged && merged !== vault[ev.eventId]) {
                  vault[ev.eventId] = merged;
                  hydratedAny = true;
                }
              }
              if (dec && Array.isArray(dec.timeline)) {
                for (const item of dec.timeline) {
                  if (item && item.kind) {
                    appendTimelineEvent(tlVault, item.kind, item.label || "", item.detail || "", item.tsMs);
                  }
                }
              }
            }
          }
        })()
      );
    }

    if (state.relayUrl) {
      tasks.push(
        (async () => {
          const headers = await buildCloudAuthHeaders();
          const res = await gmPostOrGet(
            "GET",
            `${state.relayUrl}/v1/transcript/pull?convId=${encodeURIComponent(convId)}&afterSeq=0&limit=200`,
            headers,
            undefined,
            10000
          );
          if (res.status === 200 && res.json && res.json.ok && Array.isArray(res.json.events)) {
            state.cloudTierStatus = "ok";
            for (const ev of res.json.events) {
              if (!ev || !ev.eventId || !ev.envelope) continue;
              try {
                const dec = await decryptEnvelopeV4(state.pairSecret, `tr:${convId}:${ev.eventId}`, ev.envelope);
                if (dec && typeof dec.thinking === "string" && dec.thinking.trim()) {
                  const merged = mergeCapturedThinking(vault[ev.eventId] || "", dec.thinking);
                  if (merged && merged !== vault[ev.eventId]) {
                    vault[ev.eventId] = merged;
                    hydratedAny = true;
                  }
                  const sentLenKey = `${convId}:${ev.eventId}`;
                  const prevLen = state.sentThinkingLens.get(sentLenKey) || 0;
                  if (merged.length > prevLen) {
                    state.sentThinkingLens.set(sentLenKey, merged.length);
                  }
                }
              } catch (_decErr) {
                // skip unreadable event
              }
            }
          }
        })()
      );
    }

    await Promise.allSettled(tasks);
    if (hydratedAny) {
      schedulePersistThoughtVault();
      updateUi();
    }
  }

  function markLiveThoughtsCaptured() {
    state.liveCapturingUntilMs = Date.now() + 4500;
    state.vaultDirty = true;
    schedulePersistThoughtVault();
    scheduleLiveFlush();
    updateUi();
  }

  function harvestLiveDomThoughtsNow() {
    if (state.paused) return 0;
    state.lastHarvestMs = Date.now();
    try {
      const convId = extractConvIdFromUrl(window.location.href);
      const vault = getConvThoughtVault(convId);
      const tlVault = getConvTimelineVault(convId);
      const beforeStats = getConvVaultStats(convId);
      const turns = extractDomTurns(document, vault, tlVault);
      for (let i = turns.length - 1; i >= 0; i--) {
        if (turns[i].role === "model") {
          state.lastActiveModelEventId = turns[i].eventId;
          break;
        }
      }
      const afterStats = getConvVaultStats(convId);
      const fp = computeTurnsFingerprint(convId, turns, afterStats);
      const changed = fp !== state.lastDomFingerprint;
      if (changed) {
        state.lastDomFingerprint = fp;
      }

      // If quota exhaustion happened mid-turn, flush immediately to Local Termux + Cloud DO once
      const hasQuotaInterrupt = turns.some((t) => t.quotaInterrupted);
      if (hasQuotaInterrupt && !state.quotaAlertFlushedForConv.has(convId)) {
        state.quotaAlertFlushedForConv.add(convId);
        markLiveThoughtsCaptured();
        syncNow(true);
        broadcastQuotaFailoverSignal(convId);
        return Math.max(1, afterStats.liveChars - beforeStats.liveChars);
      }

      if (afterStats.liveChars > beforeStats.liveChars || afterStats.timelineSeq > beforeStats.timelineSeq) {
        markLiveThoughtsCaptured();
        return Math.max(1, afterStats.liveChars - beforeStats.liveChars);
      }
      if (changed) {
        state.vaultDirty = true;
        scheduleSync();
      }
    } catch (_err) {
      // Never break host page
    }
    return 0;
  }

  function scheduleLiveHarvest() {
    if (state.paused) return;
    const elapsed = Date.now() - state.lastHarvestMs;
    if (elapsed >= LIVE_HARVEST_THROTTLE_MS) {
      harvestLiveDomThoughtsNow();
      return;
    }
    if (state.harvestTimer) return;
    state.harvestTimer = setTimeout(() => {
      state.harvestTimer = null;
      harvestLiveDomThoughtsNow();
    }, Math.max(20, LIVE_HARVEST_THROTTLE_MS - elapsed));
  }

  function scheduleLiveFlush() {
    if (state.paused || state.liveFlushTimer) return;
    state.liveFlushTimer = setTimeout(() => {
      state.liveFlushTimer = null;
      if (state.vaultDirty && !state.paused && state.pairSecret) {
        syncNow(false);
      }
    }, LIVE_FLUSH_MAX_WAIT_MS);
  }

  // ==================== PASSIVE NETWORK INTERCEPTION (DOCUMENT-START, STREAMING) ====================

  function isInterestingNetworkUrl(urlStr) {
    const u = String(urlStr || "").toLowerCase();
    if (!u || u.includes("workers.dev") || u.includes("127.0.0.1:47921")) return false;
    return (
      u.includes("aistudio.google.com") ||
      u.includes("alkalimakersuite") ||
      u.includes("generativelanguage.googleapis.com") ||
      u.includes("clients6.google.com")
    );
  }

  function recordPassiveNetworkSample(method, urlStr, status, contentType, rawText, isChunk = false) {
    try {
      const parsed = parseNetworkPayload(rawText);
      if (!isChunk || parsed.thoughts.length > 0 || parsed.texts.length > 0) {
        const sample = {
          method: String(method || "GET").slice(0, 8),
          urlPath: sanitizeUrlPath(urlStr),
          status: Number(status) || 0,
          contentType: String(contentType || "").split(";")[0].slice(0, 48),
          isSse: parsed.isSse,
          textParts: parsed.texts.length,
          thoughtParts: parsed.thoughts.length,
          hasThoughts: parsed.thoughts.length > 0,
          tools: parsed.tools.slice(0, 6),
          shape: parsed.scrubbedShape,
        };
        state.netSamples.push(sample);
        if (state.netSamples.length > MAX_NET_SAMPLES) {
          state.netSamples.shift();
        }
      }
      if (parsed.texts.length > 0 || parsed.thoughts.length > 0 || parsed.tools.length > 0) {
        const convId = extractConvIdFromUrl(window.location.href);
        const tlVault = getConvTimelineVault(convId);
        for (const toolName of parsed.tools) {
          appendTimelineEvent(tlVault, isChunk ? "TOOL_RUN" : "TOOL_DONE", `net:${toolName}`);
        }
        const mergedText = parsed.texts.join("").trim();
        const mergedThinking = parsed.thoughts.join("").trim();
        if (mergedThinking.length >= 2) {
          const vault = getConvThoughtVault(convId);
          const key = state.lastActiveModelEventId || "live_stream_thinking";
          const prev = vault[key] || "";
          const next = mergeCapturedThinking(prev, mergedThinking);
          if (next.length > prev.length) {
            vault[key] = next;
            appendTimelineEvent(tlVault, "THOUGHT_NET", `net_thought_len=${next.length}`, next.slice(-280));
            markLiveThoughtsCaptured();
          }
        }
        if (mergedText.length >= 2 || mergedThinking.length >= 2) {
          state.netTurnsBuffer.push({
            tsMs: Date.now(),
            role: "model",
            kind: mergedThinking && !mergedText ? "thinking" : "turn",
            text: mergedText.slice(0, 32000),
            thinking: mergedThinking.slice(0, MAX_THINKING_CHARS),
            tools: parsed.tools.slice(0, 12),
            source: isChunk ? "network_stream" : "network",
          });
          if (state.netTurnsBuffer.length > 20) state.netTurnsBuffer.shift();
          scheduleSync();
        }
      }
    } catch (_err) {
      // Never interfere with host page
    }
  }

  function installPassiveNetworkHooks() {
    const pageWin = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;

    if (typeof pageWin.fetch === "function" && !pageWin.__cavernFetchHooked) {
      const origFetch = pageWin.fetch.bind(pageWin);
      pageWin.__cavernFetchHooked = true;
      pageWin.fetch = function (input, init) {
        const urlStr = typeof input === "string" ? input : (input && input.url) || "";
        const method = (init && init.method) || (input && input.method) || "GET";
        const promise = origFetch(input, init);
        if (isInterestingNetworkUrl(urlStr)) {
          promise
            .then((resp) => {
              try {
                if (!resp || !resp.ok || typeof resp.clone !== "function") return;
                const ct = String(resp.headers && resp.headers.get ? resp.headers.get("content-type") || "" : "");
                if (!/(json|text|event-stream|protobuf|octet|javascript)/i.test(ct) && ct !== "") return;
                const cloned = resp.clone();
                if (cloned.body && typeof cloned.body.getReader === "function") {
                  const reader = cloned.body.getReader();
                  const streamDec = new TextDecoder();
                  let fullBuf = "";
                  let totalReadBytes = 0;
                  const MAX_STREAM_READ_BYTES = MAX_NET_BODY_BYTES * 2;
                  const pump = () => {
                    reader
                      .read()
                      .then(({ done, value }) => {
                        if (value && value.byteLength > 0) {
                          totalReadBytes += value.byteLength;
                          const chunkTxt = streamDec.decode(value, { stream: !done });
                          if (fullBuf.length < MAX_NET_BODY_BYTES) {
                            fullBuf += chunkTxt;
                          }
                          if (chunkTxt.trim()) {
                            recordPassiveNetworkSample(method, urlStr, resp.status, ct, chunkTxt, true);
                          }
                        }
                        if (done || totalReadBytes >= MAX_STREAM_READ_BYTES) {
                          if (!done) {
                            try {
                              reader.cancel().catch(() => {});
                            } catch (_cancelErr) {
                              // ignore
                            }
                          }
                          if (fullBuf.trim()) {
                            recordPassiveNetworkSample(method, urlStr, resp.status, ct, fullBuf, false);
                          }
                          return;
                        }
                        pump();
                      })
                      .catch(() => {});
                  };
                  pump();
                } else {
                  cloned
                    .text()
                    .then((txt) => {
                      if (txt && txt.length > 0) {
                        recordPassiveNetworkSample(method, urlStr, resp.status, ct, txt, false);
                      }
                    })
                    .catch(() => {});
                }
              } catch (_err) {
                // ignore
              }
            })
            .catch(() => {});
        }
        return promise;
      };
    }

    const XHR = pageWin.XMLHttpRequest;
    if (XHR && XHR.prototype && !XHR.prototype.__cavernXhrHooked) {
      XHR.prototype.__cavernXhrHooked = true;
      const origOpen = XHR.prototype.open;
      const origSend = XHR.prototype.send;
      XHR.prototype.open = function (method, url) {
        this.__cavernMeta = { method: String(method || "GET"), url: String(url || ""), lastLen: 0 };
        return origOpen.apply(this, arguments);
      };
      XHR.prototype.send = function () {
        const meta = this.__cavernMeta;
        if (meta && isInterestingNetworkUrl(meta.url)) {
          this.addEventListener("progress", () => {
            try {
              if (this.responseType === "" || this.responseType === "text") {
                const txt = String(this.responseText || "");
                if (txt.length > meta.lastLen) {
                  const delta = txt.slice(meta.lastLen);
                  meta.lastLen = txt.length;
                  const ct = this.getResponseHeader("content-type") || "";
                  if (delta.trim()) {
                    recordPassiveNetworkSample(meta.method, meta.url, this.status || 200, ct, delta, true);
                  }
                }
              }
            } catch (_err) {
              // ignore
            }
          });
          this.addEventListener("load", () => {
            try {
              if (this.responseType === "" || this.responseType === "text") {
                const ct = this.getResponseHeader("content-type") || "";
                const txt = String(this.responseText || "");
                if (txt) {
                  recordPassiveNetworkSample(meta.method, meta.url, this.status, ct, txt, false);
                }
              }
            } catch (_err) {
              // ignore
            }
          });
        }
        return origSend.apply(this, arguments);
      };
    }
  }

  // ==================== SIMULTANEOUS DUAL-WRITE (LOCAL TERMUX 127.0.0.1 + CLOUDFLARE DO) ====================

  function tryAutoSavePendingSecretInput() {
    if (!uiRefs || !uiRefs.inSecret) return;
    const rawSecret = String(uiRefs.inSecret.value || "").trim();
    if (!rawSecret) return;
    const rawUrl = String((uiRefs.inUrl && uiRefs.inUrl.value) || state.relayUrl || DEFAULT_RELAY_URL).trim();
    saveConfig(rawUrl, rawSecret, false);
    uiRefs.inSecret.value = "";
    state.uiConfigOpen = false;
  }

  async function uploadXrayNow() {
    try {
      tryAutoSavePendingSecretInput();
    } catch (cfgErr) {
      state.lastError = String(cfgErr && cfgErr.message ? cfgErr.message : cfgErr);
      state.status = "error";
      updateUi();
      return { ok: false, error: state.lastError };
    }
    if (!state.pairSecret) {
      state.lastError = "Configure Pair Secret first.";
      state.status = "unconfigured";
      updateUi();
      return { ok: false, error: state.lastError };
    }
    state.status = "syncing";
    updateUi();
    try {
      harvestLiveDomThoughtsNow();
      const convId = extractConvIdFromUrl(window.location.href);
      const vaultStats = getConvVaultStats(convId);
      const domNodes = buildDomSkeleton(document.body || document.documentElement, 80);
      const report = buildXrayReport(window.location.href, state.netSamples, domNodes, vaultStats);
      const envelope = await encryptEnvelopeV4(state.pairSecret, "transcript:xray", report);

      const tasks = [];
      // 1. Local Termux 127.0.0.1 simultaneous write
      if (state.localTermuxUrl) {
        tasks.push(
          (async () => {
            const lHeaders = await buildLocalTermuxAuthHeaders();
            const lRes = await gmPostOrGet(
              "POST",
              `${state.localTermuxUrl}/local/transcript/xray`,
              lHeaders,
              {
                source: `tampermonkey/${SCRIPT_VERSION}`,
                schemaVersion: 2,
                report,
                envelope,
              },
              3500
            );
            if (lRes.status >= 400 || !lRes.json || !lRes.json.ok) {
              throw new Error((lRes.json && lRes.json.error) || `Local HTTP ${lRes.status}`);
            }
            state.localTierStatus = "ok";
            return lRes.json;
          })()
        );
      }
      // 2. Cloudflare DO simultaneous write
      if (state.relayUrl) {
        tasks.push(
          (async () => {
            const cHeaders = await buildCloudAuthHeaders();
            const cRes = await gmPostOrGet(
              "POST",
              `${state.relayUrl}/v1/transcript/xray`,
              cHeaders,
              {
                source: `tampermonkey/${SCRIPT_VERSION}`,
                schemaVersion: 2,
                envelope,
              },
              15000
            );
            if (cRes.status >= 400 || !cRes.json || !cRes.json.ok) {
              throw new Error((cRes.json && cRes.json.error) || `Cloud HTTP ${cRes.status}`);
            }
            state.cloudTierStatus = "ok";
            return cRes.json;
          })()
        );
      }

      const settled = await Promise.allSettled(tasks);
      const okResults = settled.filter((r) => r.status === "fulfilled").map((r) => r.value);
      if (settled[0] && settled[0].status === "rejected") state.localTierStatus = "offline";
      if (settled[1] && settled[1].status === "rejected") state.cloudTierStatus = "error";
      if (okResults.length === 0) {
        const firstErr = settled.find((r) => r.status === "rejected");
        throw new Error(String((firstErr && firstErr.reason && firstErr.reason.message) || "Both Local & Cloud tiers failed"));
      }
      state.xrayUploadedUtc = (okResults[0] && okResults[0].updatedAtUtc) || new Date().toISOString();
      state.xrayAutoSent = true;
      state.lastError = "";
      state.status = state.paused ? "paused" : "synced";
      updateUi();
      return { ok: true, report };
    } catch (err) {
      state.lastError = String(err && err.message ? err.message : err);
      state.status = "error";
      updateUi();
      return { ok: false, error: state.lastError };
    }
  }

  async function syncNow(forceAll = false, retryAfterHydrate = true) {
    if (state.paused) return;
    if (state.syncingNow) {
      if (isSyncLockStale(state.syncingNow, state.syncStartedAtMs, Date.now(), 25000)) {
        state.syncingNow = false;
        state.syncStartedAtMs = 0;
        state.lastError = "Sync auto-recovered after stale lock (>25s)";
      } else {
        state.pendingSyncRetry = true;
        return;
      }
    }
    try {
      tryAutoSavePendingSecretInput();
    } catch (cfgErr) {
      state.lastError = String(cfgErr && cfgErr.message ? cfgErr.message : cfgErr);
      state.status = "error";
      updateUi();
      return;
    }
    if (!state.pairSecret) {
      state.status = "unconfigured";
      updateUi();
      return;
    }
    if (!forceAll && isGalleryOrIndexPage(window.location.href)) {
      state.status = state.paused ? "paused" : "synced";
      updateUi();
      return;
    }
    state.syncingNow = true;
    state.syncStartedAtMs = Date.now();
    state.pendingSyncRetry = false;
    state.status = "syncing";
    updateUi();

    try {
      const convId = extractConvIdFromUrl(window.location.href);
      await hydrateThoughtVaultFromTiers(convId, false);
      const vault = getConvThoughtVault(convId);
      const tlVault = getConvTimelineVault(convId);
      const domTurns = extractDomTurns(document, vault, tlVault);
      for (let i = domTurns.length - 1; i >= 0; i--) {
        if (domTurns[i].role === "model") {
          state.lastActiveModelEventId = domTurns[i].eventId;
          break;
        }
      }
      const combined = [...domTurns];

      while (state.netTurnsBuffer.length > 0) {
        const nt = state.netTurnsBuffer.shift();
        const nid = `net_${nt.tsMs.toString(36)}`;
        combined.push({
          eventId: nid,
          index: combined.length,
          role: nt.role,
          kind: nt.kind,
          text: nt.text,
          thinking: nt.thinking,
          tools: nt.tools || [],
          quotaInterrupted: false,
          timeline: tlVault.slice(-60),
          source: nt.source || "network",
        });
      }

      const eventsToSend = [];
      let thoughtDelta = 0;
      for (const turn of combined) {
        const mergedThinking = mergeCapturedThinking(vault[turn.eventId] || "", turn.thinking || "");
        if (mergedThinking) {
          vault[turn.eventId] = mergedThinking;
        }
        const cleanText = redactSecrets(turn.text || "", state.pairSecret);
        const cleanThinking = redactSecrets(mergedThinking || "", state.pairSecret);
        const cacheKey = `${convId}:${turn.eventId}`;
        const prevSentThinkingLen = state.sentThinkingLens.get(cacheKey) || 0;
        const prevSentTextLen = state.sentTextLens.get(cacheKey) || 0;
        // Client-side collapse guard: preserve richer vault thinking and NEVER drop a turn whose answer text grew!
        const effectiveThinking =
          prevSentThinkingLen > cleanThinking.length && vault[turn.eventId]
            ? redactSecrets(vault[turn.eventId], state.pairSecret)
            : cleanThinking;
        if (
          shouldSkipTurnCollapse(
            prevSentThinkingLen,
            effectiveThinking.length,
            prevSentTextLen,
            cleanText.length,
            Boolean(turn.quotaInterrupted)
          )
        ) {
          continue;
        }
        const turnTimeline = Array.isArray(turn.timeline) ? turn.timeline.slice(-60) : [];
        const payload = {
          v: 2,
          convId,
          eventId: turn.eventId,
          index: turn.index,
          role: turn.role,
          kind: turn.kind,
          source: turn.source,
          text: cleanText,
          thinking: effectiveThinking,
          tools: Array.isArray(turn.tools) ? turn.tools : [],
          quotaInterrupted: Boolean(turn.quotaInterrupted),
          timeline: turnTimeline,
          accountSlot: getCurrentAccountSlot(),
          tsMs: Date.now(),
        };
        const cHash = await sha256Hex(
          `${turn.role}|${turn.kind}|${cleanText}|${effectiveThinking}|${payload.quotaInterrupted ? 1 : 0}|${payload.tools.join(",")}`
        );
        if (!forceAll && state.sentHashes.get(cacheKey) === cHash) {
          continue;
        }
        const env = await encryptEnvelopeV4(state.pairSecret, `tr:${convId}:${turn.eventId}`, payload);
        eventsToSend.push({
          eventId: turn.eventId,
          kind: turn.kind,
          contentHash: cHash,
          tsMs: payload.tsMs,
          thinkingChars: effectiveThinking.length,
          textChars: cleanText.length,
          replace: true,
          envelope: env,
          _localPayload: payload,
          _cacheKey: cacheKey,
          _hasThinking: Boolean(effectiveThinking),
        });
        if (effectiveThinking) thoughtDelta += 1;
      }

      let totalSkippedDowngrades = 0;
      if (eventsToSend.length > 0) {
        const cleanTitle = redactSecrets(document.title || "AI Studio Chat", state.pairSecret).slice(0, 120);
        const metaPayload = {
          title: cleanTitle,
          urlPath: sanitizeUrlPath(window.location.href),
          capturedBy: `tampermonkey/${SCRIPT_VERSION}`,
          accountSlot: getCurrentAccountSlot(),
          updatedAtUtc: new Date().toISOString(),
        };
        const metaEnvelope = await encryptEnvelopeV4(state.pairSecret, `tr:${convId}:meta`, metaPayload);

        for (let i = 0; i < eventsToSend.length; i += 25) {
          const batch = eventsToSend.slice(i, i + 25);
          const cloudWireEvents = batch.map(({ _localPayload, _cacheKey, _hasThinking, ...rest }) => rest);
          const localWireEvents = batch.map(({ _localPayload, _cacheKey, _hasThinking, ...rest }) => ({
            ...rest,
            payload: _localPayload,
          }));

          // SIMULTANEOUS DUAL-WRITE: Local Termux (127.0.0.1:47921 -> Antigravity SQLite + local_transcripts) AND Cloudflare DO
          const writePromises = [];
          if (state.localTermuxUrl) {
            writePromises.push(
              (async () => {
                const lHeaders = await buildLocalTermuxAuthHeaders();
                const lRes = await gmPostOrGet(
                  "POST",
                  `${state.localTermuxUrl}/local/transcript/append`,
                  lHeaders,
                  {
                    convId,
                    meta: i === 0 ? metaPayload : undefined,
                    metaEnvelope: i === 0 ? metaEnvelope : undefined,
                    timeline: i === 0 ? tlVault.slice(-120) : undefined,
                    events: localWireEvents,
                  },
                  4000
                );
                if (lRes.status >= 400 || !lRes.json || !lRes.json.ok) {
                  throw new Error((lRes.json && lRes.json.error) || `Local HTTP ${lRes.status}`);
                }
                state.localTierStatus = "ok";
                return { tier: "local", json: lRes.json };
              })()
            );
          }

          if (state.relayUrl) {
            writePromises.push(
              (async () => {
                const cHeaders = await buildCloudAuthHeaders();
                const cRes = await gmPostOrGet(
                  "POST",
                  `${state.relayUrl}/v1/transcript/append`,
                  cHeaders,
                  {
                    convId,
                    metaEnvelope: i === 0 ? metaEnvelope : undefined,
                    events: cloudWireEvents,
                  },
                  15000
                );
                if (cRes.status >= 400 || !cRes.json || !cRes.json.ok) {
                  throw new Error((cRes.json && cRes.json.error) || `Cloud HTTP ${cRes.status}`);
                }
                state.cloudTierStatus = "ok";
                return { tier: "cloud", json: cRes.json };
              })()
            );
          }

          const settled = await Promise.allSettled(writePromises);
          let anyTierSucceeded = false;
          for (const outcome of settled) {
            if (outcome.status === "fulfilled" && outcome.value) {
              anyTierSucceeded = true;
              totalSkippedDowngrades += Number(outcome.value.json && outcome.value.json.skippedDowngrades) || 0;
            }
          }
          if (settled[0] && settled[0].status === "rejected") state.localTierStatus = "offline";
          if (settled[1] && settled[1].status === "rejected") state.cloudTierStatus = "error";

          if (!anyTierSucceeded) {
            const firstRejection = settled.find((r) => r.status === "rejected");
            throw new Error(
              String((firstRejection && firstRejection.reason && firstRejection.reason.message) || "Both Local & Cloud sync failed")
            );
          }

          for (const item of batch) {
            state.sentHashes.set(item._cacheKey, item.contentHash);
            const prevLen = state.sentThinkingLens.get(item._cacheKey) || 0;
            if (item.thinkingChars > prevLen) {
              state.sentThinkingLens.set(item._cacheKey, item.thinkingChars);
            }
            const prevTextLen = state.sentTextLens.get(item._cacheKey) || 0;
            if (item.textChars > prevTextLen) {
              state.sentTextLens.set(item._cacheKey, item.textChars);
            }
          }
        }
        state.syncedTurns += eventsToSend.length;
        state.syncedThoughts += thoughtDelta;
        state.lastSyncUtc = new Date().toISOString();
      }
      state.vaultDirty = false;
      state.syncFailureCount = 0;
      state.nextRetryAfterMs = 0;
      schedulePersistThoughtVault();

      // Anti-Sync-Loop Guard: only hydrate once if downgrade occurred, and record sentHashes so it never loops infinitely
      if (totalSkippedDowngrades > 0 && retryAfterHydrate) {
        state.syncingNow = false;
        state.syncStartedAtMs = 0;
        await hydrateThoughtVaultFromTiers(convId, true);
        return;
      }

      if (!state.xrayAutoSent && (state.netSamples.length > 0 || domTurns.length > 0)) {
        await uploadXrayNow();
      }

      state.lastError = "";
      state.status = state.paused ? "paused" : "synced";
    } catch (err) {
      state.lastError = String(err && err.message ? err.message : err);
      state.status = "error";
      state.vaultDirty = true;
      state.syncFailureCount = Math.min(10, (state.syncFailureCount || 0) + 1);
      const backoffMs = Math.min(30000, 3000 * Math.pow(2, Math.min(state.syncFailureCount - 1, 3)));
      state.nextRetryAfterMs = Date.now() + backoffMs;
    } finally {
      state.syncingNow = false;
      state.syncStartedAtMs = 0;
      const shouldRetrySoon = state.pendingSyncRetry && !state.paused;
      state.pendingSyncRetry = false;
      updateUi();
      if (shouldRetrySoon) {
        scheduleSync();
      }
    }
  }

  function scheduleSync() {
    if (state.paused) return;
    if (state.syncTimer) clearTimeout(state.syncTimer);
    state.syncTimer = setTimeout(() => {
      state.syncTimer = null;
      syncNow(false);
    }, DEBOUNCE_MS);
  }

  // ==================== 2x2 QUAD-VIEWPORT MESH BUS, AUTO-POKE "." & AUTO-UPDATER ====================

  async function sendPokeSignal(targetSlot, reason, promptText = ".", convId = "") {
    const sig = {
      id: `poke_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
      tsMs: Date.now(),
      fromSlot: getCurrentAccountSlot(),
      targetSlot: String(targetSlot || "all"),
      reason: String(reason || "AUTO_POKE_DOT"),
      prompt: String(promptText || "."),
      convId: convId || extractConvIdFromUrl(window.location.href),
    };
    // 1. Write to instant browser GM_setValue / localStorage Quad Bus
    const bus = readStoredJson(STORAGE_KEY_QUAD_BUS) || { signals: [] };
    const list = Array.isArray(bus.signals) ? bus.signals : [];
    list.push(sig);
    while (list.length > 24) list.shift();
    writeStoredJson({ signals: list, updatedAtMs: Date.now() }, STORAGE_KEY_QUAD_BUS);

    // 2. Also mirror to Local Termux 127.0.0.1:47921/local/mesh/poke
    if (state.localTermuxUrl && state.pairSecret) {
      try {
        const lHeaders = await buildLocalTermuxAuthHeaders();
        await gmPostOrGet("POST", `${state.localTermuxUrl}/local/mesh/poke`, lHeaders, sig, 2500);
      } catch (_err) {
        // non-fatal
      }
    }
    return sig;
  }

  function broadcastQuotaFailoverSignal(convId) {
    const curSlot = getCurrentAccountSlot();
    const curIdx = parseInt(curSlot.replace("u", ""), 10) || 0;
    const nextSlot = `u${(curIdx + 1) % 4}`;
    sendPokeSignal(nextSlot, "QUOTA_FAILOVER", ".", convId);
  }

  async function pollQuadAndMeshSignals() {
    if (state.paused || !state.autoPokeEnabled) return;
    const mySlot = getCurrentAccountSlot();
    let newestSignal = null;

    // 1. Check in-browser GM_getValue Quad Bus
    const bus = readStoredJson(STORAGE_KEY_QUAD_BUS);
    if (bus && Array.isArray(bus.signals)) {
      for (const s of bus.signals) {
        if (!s || !s.tsMs || s.tsMs <= state.lastHandledPokeTs) continue;
        if (s.fromSlot === mySlot && s.targetSlot !== mySlot) continue;
        if (s.targetSlot === mySlot || s.targetSlot === "all" || s.targetSlot === "*") {
          newestSignal = s;
        }
      }
    }

    // 2. Check Local Termux 127.0.0.1:47921/local/mesh/signals
    if (!newestSignal && state.localTermuxUrl && state.pairSecret) {
      try {
        const lHeaders = await buildLocalTermuxAuthHeaders();
        const res = await gmPostOrGet(
          "GET",
          `${state.localTermuxUrl}/local/mesh/signals?slot=${encodeURIComponent(mySlot)}&afterTs=${state.lastHandledPokeTs}`,
          lHeaders,
          undefined,
          2000
        );
        if (res.status === 200 && res.json && res.json.ok && Array.isArray(res.json.signals) && res.json.signals.length > 0) {
          state.localTierStatus = "ok";
          newestSignal = res.json.signals[res.json.signals.length - 1];
        }
      } catch (_err) {
        // offline
      }
    }

    if (newestSignal && newestSignal.tsMs > state.lastHandledPokeTs) {
      state.lastHandledPokeTs = newestSignal.tsMs;
      const convId = extractConvIdFromUrl(window.location.href);
      const tlVault = getConvTimelineVault(convId);
      appendTimelineEvent(tlVault, "AUTO_POKE_RX", `${newestSignal.reason} from ${newestSignal.fromSlot}`, newestSignal.prompt || ".");
      autoSendPromptToAiStudio(newestSignal.prompt || ".", document);
      updateUi();
    }
  }

  async function checkUserscriptUpdateAvailable() {
    // Checks Local Termux /local/userscript/meta first (<10ms), then GitHub raw header
    if (state.localTermuxUrl && state.pairSecret) {
      try {
        const lHeaders = await buildLocalTermuxAuthHeaders();
        const res = await gmPostOrGet("GET", `${state.localTermuxUrl}/local/userscript/meta`, lHeaders, undefined, 2500);
        if (res.status === 200 && res.json && res.json.ok && res.json.version) {
          state.localTierStatus = "ok";
          if (res.json.version !== SCRIPT_VERSION) {
            state.availableUpdateVersion = res.json.version;
            state.availableUpdateSource = `${state.localTermuxUrl}/local/userscript/aistudio_cloud_mirror.user.js`;
            updateUi();
            return;
          }
        }
      } catch (_err) {
        // fallback to GitHub raw
      }
    }
    try {
      const gRes = await gmPostOrGet("GET", `${GITHUB_RAW_USERSCRIPT_URL}?t=${Date.now()}`, {}, undefined, 6000);
      if (gRes.status === 200 && gRes.rawText) {
        const m = gRes.rawText.match(/@version\s+([0-9]+\.[0-9]+\.[0-9]+)/);
        if (m && m[1] && m[1] !== SCRIPT_VERSION) {
          state.availableUpdateVersion = m[1];
          state.availableUpdateSource = GITHUB_RAW_USERSCRIPT_URL;
          updateUi();
        }
      }
    } catch (_err) {
      // ignore
    }
  }

  // ==================== SHADOW-IMMUNE FLOATING UI + 2x2 SCALED QUAD-VIEWPORT GRID ====================

  let uiRefs = null;
  let quadRefs = null;

  function statusColor(st) {
    if (st === "synced") return "#10b981";
    if (st === "syncing") return "#f59e0b";
    if (st === "error") return "#ef4444";
    if (st === "paused") return "#6366f1";
    return "#f59e0b";
  }

  function applyStyles(el, stylesObj) {
    for (const [k, v] of Object.entries(stylesObj)) {
      el.style.setProperty(k, String(v), "important");
    }
    return el;
  }

  function makeEl(tag, stylesObj, text) {
    const el = document.createElement(tag);
    if (stylesObj) applyStyles(el, stylesObj);
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function openUrlInNewTab(targetUrl) {
    const clean = String(targetUrl || "").trim();
    if (!clean) return;
    try {
      if (typeof GM_openInTab === "function") {
        GM_openInTab(clean, { active: true, insert: true, setParent: true });
        return;
      }
    } catch (_err) {
      // fallback to window.open
    }
    try {
      const w = window.open(clean, "_blank");
      if (w) return;
    } catch (_err) {
      // fallback to location
    }
    window.location.assign(clean);
  }

  function openQuadInNewWindow() {
    const srcHref = String((window.location && window.location.href) || "").trim();
    const slotIdx = getCurrentAccountSlotIdx();
    const directMode = isDirectAiStudioQuadActive();
    const sessionPayload = {
      sourceUrl: srcHref,
      sourceTitle: String(document.title || "").slice(0, 120),
      sourceSlotIdx: slotIdx,
      directAiStudio: directMode,
      tsMs: Date.now(),
    };
    writeStoredJson(sessionPayload, STORAGE_KEY_QUAD_SESSION);
    const quadHostUrl = buildQuadHostUrl(srcHref, slotIdx, directMode);
    openUrlInNewTab(quadHostUrl);
  }

  function resolveEffectiveQuadSource() {
    let sourceUrl = String(state.quadSourceUrl || "").trim();
    let sourceSlotIdx = Number.isFinite(state.quadSourceSlotIdx) ? state.quadSourceSlotIdx : getCurrentAccountSlotIdx();
    if (!sourceUrl) {
      const saved = readStoredJson(STORAGE_KEY_QUAD_SESSION);
      if (saved && typeof saved === "object" && saved.sourceUrl) {
        const ageMs = Date.now() - Number(saved.tsMs || 0);
        if (ageMs >= 0 && ageMs < 300000) {
          sourceUrl = String(saved.sourceUrl || "").trim();
          if (Number.isFinite(Number(saved.sourceSlotIdx))) {
            sourceSlotIdx = Number(saved.sourceSlotIdx);
          }
        }
      }
    }
    if (!sourceUrl && !isQuadHostPage && window.location && window.location.href) {
      sourceUrl = String(window.location.href);
    }
    return { sourceUrl, sourceSlotIdx };
  }

  function toggleQuadView(forceOpen = null) {
    if (isQuadChildTile) return;
    const nextOpen = forceOpen === null ? !state.quadViewOpen : Boolean(forceOpen);
    if (nextOpen === state.quadViewOpen && (!nextOpen || (quadRefs && quadRefs.overlay && quadRefs.overlay.isConnected))) {
      return;
    }
    state.quadViewOpen = nextOpen;
    if (!state.quadViewOpen) {
      if (quadRefs && quadRefs.overlay && quadRefs.overlay.parentNode) {
        quadRefs.overlay.parentNode.removeChild(quadRefs.overlay);
      }
      quadRefs = null;
      updateUi();
      return;
    }

    const rootTarget = document.body || document.documentElement;
    if (!rootTarget) return;

    const { sourceUrl, sourceSlotIdx } = resolveEffectiveQuadSource();
    const sourceIsBlocked = isFrameBlockedOrigin(sourceUrl);
    const extDetected = hasUnframeExtensionMarker(document);
    let directModeActive = isDirectAiStudioQuadActive();

    const overlay = makeEl("div", {
      position: "fixed",
      inset: "0",
      width: "100vw",
      height: "100vh",
      background: "#020617",
      "z-index": "2147483640",
      display: "flex",
      "flex-direction": "column",
      "font-family": "system-ui, -apple-system, sans-serif",
    });
    overlay.id = "cavern-tm-quad-overlay";

    const topBar = makeEl("div", {
      "min-height": "36px",
      background: "#0f172a",
      "border-bottom": "1px solid #334155",
      display: "flex",
      "flex-wrap": "wrap",
      "align-items": "center",
      "justify-content": "space-between",
      gap: "6px",
      padding: "4px 10px",
      color: "#f8fafc",
      "font-size": "11px",
      "font-weight": "700",
    });
    const hostModeBadge = directModeActive
      ? "AI Studio Direto · 4 Contas"
      : isGoogleHost
      ? "1st-Party Google · Sem Ext"
      : "Overlay";
    topBar.appendChild(makeEl("span", null, `Cavern Quad 2x2 (${hostModeBadge})`));

    const topActions = makeEl("div", { display: "flex", "flex-wrap": "wrap", gap: "5px", "align-items": "center" });

    const topBtnBase = {
      color: "#f8fafc",
      "border-radius": "6px",
      padding: "3px 8px",
      "font-size": "10.5px",
      cursor: "pointer",
      "font-weight": "700",
    };

    const btnDirectToggle = makeEl(
      "button",
      {
        ...topBtnBase,
        background: directModeActive ? "#059669" : "#b45309",
        border: directModeActive ? "1px solid #34d399" : "1px solid #fbbf24",
      },
      extDetected
        ? "Ext Unframe: ON"
        : directModeActive
        ? "Direto AI Studio: ON"
        : "Direto AI Studio: OFF"
    );
    btnDirectToggle.type = "button";
    btnDirectToggle.title = "Ative se instalou a extensao Cavern Unframe (.crx) no Edge para abrir aistudio.google.com/u/0..3 direto nos 4 quadros";

    if (!extDetected) {
      const btnInstallCrx = makeEl(
        "button",
        {
          ...topBtnBase,
          background: "#334155",
          border: "1px solid #94a3b8",
        },
        "Baixar .crx (Edge)"
      );
      btnInstallCrx.type = "button";
      btnInstallCrx.title = "Baixa cavern-aistudio-unframe.crx do Termux local (127.0.0.1:47921)";
      btnInstallCrx.addEventListener("click", () => {
        openUrlInNewTab(`${state.localTermuxUrl || DEFAULT_LOCAL_TERMUX_URL}/local/edge-ext/cavern-aistudio-unframe.crx`);
      });
      topActions.appendChild(btnInstallCrx);
    }

    const btnSearchAiAll = makeEl(
      "button",
      {
        ...topBtnBase,
        background: "#7c3aed",
        border: "1px solid #a78bfa",
      },
      directModeActive ? "⚡ AI Studio /u/0..3 (4x)" : "⚡ Buscar AI Studio (4x)"
    );
    btnSearchAiAll.type = "button";

    const btnPokeAll = makeEl(
      "button",
      {
        ...topBtnBase,
        background: "#2563eb",
        border: "1px solid #60a5fa",
      },
      'Enviar "." nas 4'
    );
    btnPokeAll.type = "button";
    btnPokeAll.addEventListener("click", () => {
      if (isAiStudioHost) {
        autoSendPromptToAiStudio(".", document);
      }
      sendPokeSignal("all", "MANUAL_QUAD_POKE_ALL", ".");
      if (quadRefs && Array.isArray(quadRefs.iframes)) {
        for (const ifr of quadRefs.iframes) {
          try {
            if (ifr && ifr.contentDocument) {
              autoSendPromptToAiStudio(".", ifr.contentDocument);
            }
          } catch (_err) {
            // cross-frame fallback handled by STORAGE_KEY_QUAD_BUS poll
          }
        }
      }
    });

    if (sourceUrl && sourceIsBlocked && !directModeActive) {
      const btnReturnSource = makeEl(
        "button",
        {
          ...topBtnBase,
          background: "#059669",
          border: "1px solid #34d399",
        },
        "↩ Voltar Aba Origem"
      );
      btnReturnSource.type = "button";
      btnReturnSource.title = sourceUrl;
      btnReturnSource.addEventListener("click", () => openUrlInNewTab(sourceUrl));
      topActions.appendChild(btnReturnSource);
    }

    const btnCloseQuad = makeEl(
      "button",
      {
        ...topBtnBase,
        background: "#dc2626",
        border: "1px solid #f87171",
      },
      "Sair 2x2"
    );
    btnCloseQuad.type = "button";
    btnCloseQuad.addEventListener("click", () => toggleQuadView(false));

    topActions.appendChild(btnDirectToggle);
    topActions.appendChild(btnSearchAiAll);
    topActions.appendChild(btnPokeAll);
    topActions.appendChild(btnCloseQuad);
    topBar.appendChild(topActions);
    overlay.appendChild(topBar);

    const grid = makeEl("div", {
      flex: "1",
      display: "grid",
      "grid-template-columns": "1fr 1fr",
      "grid-template-rows": "1fr 1fr",
      gap: "3px",
      background: "#1e293b",
      overflow: "hidden",
    });

    const iframes = [];
    const tileContainers = [];
    const tileUrlInputs = [];

    for (let slotIdx = 0; slotIdx < 4; slotIdx++) {
      const tileNum = slotIdx + 1;
      const slotName = `u${slotIdx}`;
      const tile = makeEl("div", {
        position: "relative",
        width: "100%",
        height: "100%",
        overflow: "hidden",
        background: "#090d16",
      });

      const tileBar = makeEl("div", {
        position: "absolute",
        top: "4px",
        left: "6px",
        "max-width": "calc(100% - 12px)",
        "z-index": "10",
        display: "flex",
        "flex-wrap": "wrap",
        gap: "3px",
        "align-items": "center",
        background: "rgba(15, 23, 42, 0.90)",
        border: "1px solid #475569",
        "border-radius": "6px",
        padding: "2px 5px",
        color: "#e2e8f0",
        "font-size": "9.5px",
      });
      tileBar.appendChild(makeEl("span", { "font-weight": "700", color: "#38bdf8" }, `T${tileNum}`));

      const urlInput = makeEl("input", {
        width: "84px",
        background: "#020617",
        color: "#f8fafc",
        border: "1px solid #334155",
        "border-radius": "4px",
        padding: "1px 4px",
        "font-size": "9.5px",
      });
      urlInput.type = "text";
      urlInput.placeholder = "Buscar ou URL...";

      const initTile = resolveQuadTileInitialUrl(slotIdx, sourceUrl, sourceSlotIdx, directModeActive);
      if (initTile.directAiStudio) {
        urlInput.value = initTile.url;
      } else if (initTile.xfoFallback) {
        urlInput.value = DEFAULT_AI_STUDIO_QUERY;
      } else if (initTile.fromSource) {
        urlInput.value = initTile.sourceUrl;
      } else {
        urlInput.value = "";
      }
      tileUrlInputs.push(urlInput);

      // Scaled 50% full-viewport iframe (same-origin AI Studio w/ Unframe ext, or Google Search fallback)
      const ifr = makeEl("iframe", {
        width: "200%",
        height: "200%",
        border: "0",
        transform: "scale(0.5)",
        "transform-origin": "0 0",
        background: "#ffffff",
      });
      ifr.name = `cavern_quad_tile_${tileNum}`;
      ifr.src = initTile.url;
      iframes.push(ifr);

      const loadTileUrl = (targetUrl) => {
        if (!targetUrl) return;
        ifr.src = targetUrl;
      };

      const navigateTileInput = () => {
        const raw = urlInput.value.trim();
        if (!raw) {
          loadTileUrl(directModeActive ? buildDirectAiStudioTileUrl(slotIdx) : buildGoogleSearchTileUrl(slotIdx));
          return;
        }
        const lowerRaw = raw.toLowerCase();
        if (lowerRaw.startsWith("http://") || lowerRaw.startsWith("https://")) {
          const rewritten = rewriteUrlForQuadTile(raw, tileNum, window.location.href, directModeActive);
          if (!directModeActive && isFrameBlockedOrigin(rewritten || raw)) {
            openUrlInNewTab(rewritten || raw);
            return;
          }
          loadTileUrl(rewritten || raw);
          return;
        }
        loadTileUrl(buildGoogleSearchTileUrl(slotIdx, raw));
      };

      urlInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          navigateTileInput();
        }
      });

      const miniBtn = {
        color: "#f8fafc",
        border: "0",
        "border-radius": "4px",
        padding: "2px 5px",
        "font-size": "9.5px",
        cursor: "pointer",
        "font-weight": "700",
      };

      const btnGo = makeEl("button", { ...miniBtn, background: "#334155", "font-weight": "600" }, "Ir");
      btnGo.type = "button";
      btnGo.addEventListener("click", navigateTileInput);

      const btnAiSearch = makeEl("button", { ...miniBtn, background: "#7c3aed" }, "⚡ AI");
      btnAiSearch.type = "button";
      btnAiSearch.title = `Abrir AI Studio (Conta /u/${slotIdx}) na Tela ${tileNum}`;
      btnAiSearch.addEventListener("click", () => {
        if (directModeActive) {
          const directUrl = buildDirectAiStudioTileUrl(slotIdx);
          urlInput.value = directUrl;
          loadTileUrl(directUrl);
        } else {
          urlInput.value = DEFAULT_AI_STUDIO_QUERY;
          loadTileUrl(buildGoogleSearchTileUrl(slotIdx, DEFAULT_AI_STUDIO_QUERY));
        }
      });

      const btnGoogle = makeEl("button", { ...miniBtn, background: "#2563eb" }, "G");
      btnGoogle.type = "button";
      btnGoogle.title = `Abrir Google (Conta ${slotIdx}) na Tela ${tileNum}`;
      btnGoogle.addEventListener("click", () => {
        urlInput.value = "";
        loadTileUrl(buildGoogleSearchTileUrl(slotIdx));
      });

      const btnDot = makeEl("button", { ...miniBtn, background: "#059669" }, '"."');
      btnDot.type = "button";
      btnDot.title = 'Enviar "." para a Conta ' + slotName;
      btnDot.addEventListener("click", () => {
        sendPokeSignal(slotName, "MANUAL_TILE_POKE", ".");
        try {
          if (ifr.contentDocument) {
            autoSendPromptToAiStudio(".", ifr.contentDocument);
          }
        } catch (_err) {
          // handled by Quad Bus poll inside tile
        }
      });

      let zoomed = false;
      const btnZoom = makeEl("button", { ...miniBtn, background: "#475569", "font-weight": "600" }, "1x");
      btnZoom.type = "button";
      btnZoom.addEventListener("click", () => {
        zoomed = !zoomed;
        for (let j = 0; j < tileContainers.length; j++) {
          if (zoomed) {
            tileContainers[j].style.setProperty("display", j === slotIdx ? "block" : "none", "important");
          } else {
            tileContainers[j].style.setProperty("display", "block", "important");
          }
        }
        grid.style.setProperty("grid-template-columns", zoomed ? "1fr" : "1fr 1fr", "important");
        grid.style.setProperty("grid-template-rows", zoomed ? "1fr" : "1fr 1fr", "important");
        ifr.style.setProperty("width", zoomed ? "100%" : "200%", "important");
        ifr.style.setProperty("height", zoomed ? "100%" : "200%", "important");
        ifr.style.setProperty("transform", zoomed ? "scale(1)" : "scale(0.5)", "important");
        btnZoom.textContent = zoomed ? "2x2" : "1x";
      });

      const btnPopOut = makeEl("button", { ...miniBtn, background: "#0f766e" }, "↗");
      btnPopOut.type = "button";
      btnPopOut.title = `Abrir Tela ${tileNum} em nova aba real do Edge`;
      btnPopOut.addEventListener("click", () => {
        let target = ifr.src;
        try {
          if (ifr.contentWindow && ifr.contentWindow.location && ifr.contentWindow.location.href) {
            target = ifr.contentWindow.location.href;
          }
        } catch (_err) {
          // cross-origin: use last known ifr.src or AI Studio tab URL
        }
        if (urlInput.value.trim() === DEFAULT_AI_STUDIO_QUERY && (!target || target.includes("google.com/search"))) {
          openUrlInNewTab(buildAiStudioAccountTabUrl(slotIdx));
          return;
        }
        openUrlInNewTab(target || buildAiStudioAccountTabUrl(slotIdx));
      });

      tileBar.appendChild(urlInput);
      tileBar.appendChild(btnGo);
      tileBar.appendChild(btnAiSearch);
      tileBar.appendChild(btnGoogle);
      tileBar.appendChild(btnDot);
      tileBar.appendChild(btnZoom);
      tileBar.appendChild(btnPopOut);
      tile.appendChild(tileBar);
      tile.appendChild(ifr);
      grid.appendChild(tile);
      tileContainers.push(tile);
    }

    btnDirectToggle.addEventListener("click", () => {
      directModeActive = !directModeActive;
      state.directAiStudioQuadEnabled = directModeActive;
      persistConfigSnapshot();
      btnDirectToggle.textContent = directModeActive ? "Direto AI Studio: ON" : "Direto AI Studio: OFF";
      btnDirectToggle.style.setProperty("background", directModeActive ? "#059669" : "#b45309", "important");
      btnSearchAiAll.textContent = directModeActive ? "⚡ AI Studio /u/0..3 (4x)" : "⚡ Buscar AI Studio (4x)";
      for (let i = 0; i < iframes.length; i++) {
        const nextUrl = directModeActive
          ? buildDirectAiStudioTileUrl(i)
          : buildGoogleSearchTileUrl(i, DEFAULT_AI_STUDIO_QUERY);
        if (tileUrlInputs[i]) tileUrlInputs[i].value = directModeActive ? nextUrl : DEFAULT_AI_STUDIO_QUERY;
        iframes[i].src = nextUrl;
      }
    });

    btnSearchAiAll.addEventListener("click", () => {
      for (let i = 0; i < iframes.length; i++) {
        const nextUrl = directModeActive
          ? buildDirectAiStudioTileUrl(i)
          : buildGoogleSearchTileUrl(i, DEFAULT_AI_STUDIO_QUERY);
        if (tileUrlInputs[i]) tileUrlInputs[i].value = directModeActive ? nextUrl : DEFAULT_AI_STUDIO_QUERY;
        iframes[i].src = nextUrl;
      }
    });

    overlay.appendChild(grid);
    rootTarget.appendChild(overlay);
    quadRefs = { overlay, grid, iframes, tileContainers, tileUrlInputs };
    updateUi();
  }

  function promptQuickPairFallback() {
    try {
      const current = state.pairSecret ? `${state.pairSecret.slice(0, 6)}...${state.pairSecret.slice(-6)}` : "nao configurado";
      const val = window.prompt(
        `Cavernize AI Studio Mirror v${SCRIPT_VERSION}\nStatus: ${state.status} (secret: ${current})\n\nCole seu CAVERN_BRIDGE_PAIR_SECRET (64 hex) ou deixe em branco para rodar X-Ray + Sync Simultaneous (Local+Cloud) agora:`,
        ""
      );
      if (val === null) return;
      const trimmed = String(val || "").trim();
      if (trimmed) {
        saveConfig(state.relayUrl || DEFAULT_RELAY_URL, trimmed, false);
      }
      if (state.pairSecret) {
        uploadXrayNow();
        syncNow(true);
      }
    } catch (_err) {
      // ignore
    }
  }

  function mountLightweightLauncherUi() {
    const rootTarget = document.body || document.documentElement;
    if (!rootTarget) return;
    if (uiRefs && uiRefs.host && uiRefs.host.isConnected) return;
    uiRefs = null;

    const host = makeEl("div", {
      position: "fixed",
      right: "10px",
      bottom: "14px",
      "z-index": "2147483647",
      display: "flex",
      "flex-direction": "column-reverse",
      "align-items": "flex-end",
      gap: "8px",
      "font-family": "system-ui, -apple-system, sans-serif",
      "pointer-events": "auto",
    });
    host.id = "cavern-tm-mirror-host";

    const dot = makeEl("button", {
      display: "inline-flex",
      "align-items": "center",
      gap: "6px",
      height: "30px",
      padding: "0 11px",
      "border-radius": "999px",
      background: "rgba(15, 23, 42, 0.92)",
      color: "#f8fafc",
      border: "1.5px solid #38bdf8",
      cursor: "pointer",
      "box-shadow": "0 4px 14px rgba(0,0,0,0.55)",
      "font-size": "11px",
      "font-weight": "700",
      "line-height": "1",
    });
    dot.type = "button";
    const dotLed = makeEl("span", { width: "8px", height: "8px", "border-radius": "999px", background: "#10b981", display: "inline-block" });
    const dotTxt = makeEl("span", { color: "#f8fafc", "font-size": "11px" }, "Cavern 2x2");
    dot.appendChild(dotLed);
    dot.appendChild(dotTxt);

    const panel = makeEl("div", {
      display: "none",
      width: "260px",
      "max-width": "calc(100vw - 24px)",
      background: "#0f172a",
      color: "#e2e8f0",
      border: "1.5px solid #475569",
      "border-radius": "14px",
      padding: "11px",
      "box-shadow": "0 14px 36px rgba(0,0,0,0.75)",
      "font-size": "11.5px",
      "line-height": "1.35",
    });

    const hdr = makeEl("div", {
      display: "flex",
      "justify-content": "space-between",
      "align-items": "center",
      "margin-bottom": "6px",
      "font-weight": "700",
      color: "#f8fafc",
    });
    hdr.appendChild(makeEl("span", null, "Cavern Quad Launcher"));
    hdr.appendChild(makeEl("span", { "font-size": "10px", color: "#94a3b8" }, `v${SCRIPT_VERSION}`));
    panel.appendChild(hdr);

    const hostLabel = isGoogleHost
      ? "Google (1st-Party)"
      : isEdgeBingHost
      ? "Edge / Bing / MSN"
      : String((window.location && window.location.hostname) || "Web");
    const meta = makeEl(
      "div",
      { color: "#cbd5e1", "font-size": "10.5px", "margin-bottom": "8px", "white-space": "pre-line" },
      `Origem: ${hostLabel}\nTela 1 abre esta pagina + 4 contas Edge salvas.`
    );
    panel.appendChild(meta);

    const btnBase = {
      width: "100%",
      background: "#334155",
      color: "#f8fafc",
      border: "1px solid #64748b",
      "border-radius": "8px",
      padding: "7px 8px",
      "font-size": "11px",
      cursor: "pointer",
      "font-weight": "700",
      "margin-bottom": "6px",
    };

    const btnQuadNewWin = makeEl(
      "button",
      { ...btnBase, background: "#059669", border: "1px solid #34d399" },
      "Quad 2x2 (Nova Janela · 4 Contas)"
    );
    btnQuadNewWin.type = "button";
    panel.appendChild(btnQuadNewWin);

    let btnQuadHere = null;
    if (isGoogleHost) {
      btnQuadHere = makeEl(
        "button",
        { ...btnBase, background: "#2563eb", border: "1px solid #60a5fa" },
        "Abrir Quad 2x2 Aqui"
      );
      btnQuadHere.type = "button";
      panel.appendChild(btnQuadHere);
    }

    const btnOpenAiStudio = makeEl(
      "button",
      { ...btnBase, background: "#7c3aed", border: "1px solid #a78bfa", "margin-bottom": "0" },
      "⚡ Abrir Google AI Studio"
    );
    btnOpenAiStudio.type = "button";
    panel.appendChild(btnOpenAiStudio);

    const btnUpdate = makeEl(
      "button",
      {
        ...btnBase,
        "margin-top": "6px",
        "margin-bottom": "0",
        display: "none",
        background: "#d97706",
        border: "1px solid #fbbf24",
      },
      "Atualizar Userscript"
    );
    btnUpdate.type = "button";
    panel.appendChild(btnUpdate);

    host.appendChild(dot);
    host.appendChild(panel);
    rootTarget.appendChild(host);

    uiRefs = {
      mode: "launcher",
      host,
      dot,
      dotLed,
      dotTxt,
      panel,
      meta,
      btnQuadNewWin,
      btnQuadHere,
      btnOpenAiStudio,
      btnUpdate,
    };

    dot.addEventListener("click", () => {
      state.uiPanelOpen = !state.uiPanelOpen;
      if (state.uiPanelOpen) {
        checkUserscriptUpdateAvailable();
      }
      updateUi();
    });
    btnQuadNewWin.addEventListener("click", () => {
      state.uiPanelOpen = false;
      updateUi();
      openQuadInNewWindow();
    });
    if (btnQuadHere) {
      btnQuadHere.addEventListener("click", () => {
        state.uiPanelOpen = false;
        toggleQuadView();
      });
    }
    btnOpenAiStudio.addEventListener("click", () => {
      openUrlInNewTab("https://aistudio.google.com/apps");
    });
    btnUpdate.addEventListener("click", () => {
      const targetUrl = state.availableUpdateSource || GITHUB_RAW_USERSCRIPT_URL;
      window.location.href = targetUrl;
    });

    updateUi();
  }

  function mountUi() {
    if (isQuadChildTile && !isAiStudioHost) {
      return;
    }
    if (!isAiStudioHost) {
      mountLightweightLauncherUi();
      return;
    }
    const rootTarget = document.body || document.documentElement;
    if (!rootTarget) return;
    if (uiRefs && uiRefs.host && uiRefs.host.isConnected) return;
    uiRefs = null;

    const host = makeEl("div", {
      position: "fixed",
      right: "10px",
      top: isQuadChildTile ? "36px" : "56px",
      "z-index": "2147483647",
      display: "flex",
      "flex-direction": "column",
      "align-items": "flex-end",
      gap: "8px",
      "font-family": "system-ui, -apple-system, sans-serif",
      "pointer-events": "auto",
    });
    host.id = "cavern-tm-mirror-host";

    const dot = makeEl("button", {
      display: "inline-flex",
      "align-items": "center",
      gap: "6px",
      height: "30px",
      padding: "0 11px",
      "border-radius": "999px",
      background: "#0f172a",
      color: "#f8fafc",
      border: "1.5px solid #475569",
      cursor: "pointer",
      "box-shadow": "0 4px 14px rgba(0,0,0,0.65)",
      "font-size": "11.5px",
      "font-weight": "700",
      "line-height": "1",
    });
    dot.type = "button";
    const dotLed = makeEl("span", { width: "9px", height: "9px", "border-radius": "999px", background: "#f59e0b", display: "inline-block" });
    const dotTxt = makeEl("span", { color: "#f8fafc", "font-size": "11.5px" }, "Cavern");
    dot.appendChild(dotLed);
    dot.appendChild(dotTxt);

    const panel = makeEl("div", {
      display: "none",
      width: "305px",
      "max-width": "calc(100vw - 24px)",
      background: "#0f172a",
      color: "#e2e8f0",
      border: "1.5px solid #475569",
      "border-radius": "14px",
      padding: "12px",
      "box-shadow": "0 14px 36px rgba(0,0,0,0.75)",
      "font-size": "12px",
      "line-height": "1.4",
    });

    const hdr = makeEl("div", {
      display: "flex",
      "justify-content": "space-between",
      "align-items": "center",
      "margin-bottom": "6px",
      "font-weight": "700",
      "font-size": "12.5px",
      color: "#f8fafc",
    });
    hdr.appendChild(makeEl("span", null, "Cavernize Dual Mirror + Mesh"));
    hdr.appendChild(makeEl("span", { "font-size": "10.5px", color: "#94a3b8" }, `v${SCRIPT_VERSION} · ${getCurrentAccountSlot()}`));
    panel.appendChild(hdr);

    const meta = makeEl(
      "div",
      { color: "#cbd5e1", "font-size": "11px", "margin-bottom": "8px", "white-space": "pre-line", "word-break": "break-word" },
      "Status: unconfigured"
    );
    const err = makeEl(
      "div",
      { color: "#fca5a5", "font-size": "11px", "margin-bottom": "8px", display: "none", "word-break": "break-word" },
      ""
    );
    panel.appendChild(meta);
    panel.appendChild(err);

    const btnStyle = {
      flex: "1",
      "min-width": "72px",
      background: "#334155",
      color: "#f8fafc",
      border: "1px solid #64748b",
      "border-radius": "8px",
      padding: "7px 8px",
      "font-size": "11px",
      cursor: "pointer",
      "font-weight": "600",
    };
    const priBtnStyle = { ...btnStyle, background: "#2563eb", border: "1px solid #60a5fa" };
    const accentBtnStyle = { ...btnStyle, background: "#059669", border: "1px solid #34d399" };

    const row1 = makeEl("div", { display: "flex", gap: "6px", "margin-bottom": "6px" });
    const btnXray = makeEl("button", priBtnStyle, "X-Ray (S2)");
    btnXray.type = "button";
    const btnSync = makeEl("button", btnStyle, "Sync Local+Cloud");
    btnSync.type = "button";
    row1.appendChild(btnXray);
    row1.appendChild(btnSync);
    panel.appendChild(row1);

    const rowQuad = makeEl("div", { display: "flex", gap: "6px", "margin-bottom": "6px" });
    const btnQuad = makeEl("button", accentBtnStyle, "Quad 2x2 (Nova Janela)");
    btnQuad.type = "button";
    const btnSendDot = makeEl("button", btnStyle, 'Enviar "." Agora');
    btnSendDot.type = "button";
    rowQuad.appendChild(btnQuad);
    rowQuad.appendChild(btnSendDot);
    panel.appendChild(rowQuad);

    const rowKeep = makeEl("div", { display: "flex", gap: "6px", "margin-bottom": "6px" });
    const btnKeepAlive = makeEl("button", { ...btnStyle, background: "#0f766e", border: "1px solid #2dd4bf" }, "Keep-Alive: ON");
    btnKeepAlive.type = "button";
    const btnAutoPoke = makeEl("button", btnStyle, 'Auto ".": ON');
    btnAutoPoke.type = "button";
    rowKeep.appendChild(btnKeepAlive);
    rowKeep.appendChild(btnAutoPoke);
    panel.appendChild(rowKeep);

    const row2 = makeEl("div", { display: "flex", gap: "6px", "margin-bottom": "6px" });
    const btnPause = makeEl("button", btnStyle, "Pause");
    btnPause.type = "button";
    const btnCfg = makeEl("button", btnStyle, "Config");
    btnCfg.type = "button";
    row2.appendChild(btnPause);
    row2.appendChild(btnCfg);
    panel.appendChild(row2);

    const btnCopySession = makeEl(
      "button",
      {
        ...btnStyle,
        width: "100%",
        "margin-bottom": "6px",
        background: "#1d4ed8",
        border: "1px solid #60a5fa",
      },
      "Copiar Sessão p/ OmniAgent"
    );
    btnCopySession.type = "button";
    panel.appendChild(btnCopySession);

    const btnUpdate = makeEl(
      "button",
      {
        ...accentBtnStyle,
        width: "100%",
        "margin-bottom": "6px",
        display: "none",
        background: "#d97706",
        border: "1px solid #fbbf24",
      },
      "Atualizar Userscript"
    );
    btnUpdate.type = "button";
    panel.appendChild(btnUpdate);

    const cfg = makeEl("div", { display: "none", "margin-top": "8px", "padding-top": "8px", "border-top": "1px solid #334155" });
    const lblStyle = { display: "block", color: "#94a3b8", "font-size": "10.5px", "margin-bottom": "3px" };
    const inStyle = {
      width: "100%",
      "box-sizing": "border-box",
      background: "#020617",
      color: "#f8fafc",
      border: "1px solid #475569",
      "border-radius": "7px",
      padding: "7px 8px",
      "font-size": "11.5px",
      "margin-bottom": "6px",
      "font-family": "ui-monospace, monospace",
    };

    cfg.appendChild(makeEl("label", lblStyle, "Pair Secret (64 hex CAVERN_BRIDGE_PAIR_SECRET):"));
    const inSecret = makeEl("input", inStyle);
    inSecret.type = "password";
    inSecret.placeholder = "Cole aqui seu CAVERN_BRIDGE_PAIR_SECRET";
    cfg.appendChild(inSecret);

    cfg.appendChild(makeEl("label", lblStyle, "Cloudflare Relay URL:"));
    const inUrl = makeEl("input", inStyle);
    inUrl.type = "text";
    inUrl.value = state.relayUrl || DEFAULT_RELAY_URL;
    cfg.appendChild(inUrl);

    const inJson = makeEl("textarea", { ...inStyle, display: "none" });
    cfg.appendChild(inJson);

    const btnSave = makeEl("button", { ...priBtnStyle, width: "100%" }, "Save & Test Local+Cloud");
    btnSave.type = "button";
    cfg.appendChild(btnSave);
    panel.appendChild(cfg);

    host.appendChild(dot);
    host.appendChild(panel);
    rootTarget.appendChild(host);

    uiRefs = {
      mode: "aistudio",
      host,
      dot,
      dotLed,
      dotTxt,
      panel,
      meta,
      err,
      cfg,
      btnXray,
      btnSync,
      btnQuad,
      btnSendDot,
      btnKeepAlive,
      btnAutoPoke,
      btnPause,
      btnCfg,
      btnCopySession,
      btnUpdate,
      btnSave,
      inJson,
      inUrl,
      inSecret,
    };

    uiRefs.dot.addEventListener("click", () => {
      state.uiPanelOpen = !state.uiPanelOpen;
      if (state.uiPanelOpen && state.status === "unconfigured") {
        state.uiConfigOpen = true;
        uiRefs.inUrl.value = state.relayUrl || DEFAULT_RELAY_URL;
      }
      if (state.uiPanelOpen) {
        checkUserscriptUpdateAvailable();
      }
      updateUi();
    });
    uiRefs.btnXray.addEventListener("click", () => {
      uploadXrayNow();
    });
    uiRefs.btnSync.addEventListener("click", () => {
      syncNow(true);
    });
    uiRefs.btnQuad.addEventListener("click", () => {
      state.uiPanelOpen = false;
      updateUi();
      openQuadInNewWindow();
    });
    uiRefs.btnSendDot.addEventListener("click", () => {
      autoSendPromptToAiStudio(".", document);
    });
    uiRefs.btnKeepAlive.addEventListener("click", () => {
      state.keepAliveEnabled = !state.keepAliveEnabled;
      if (state.keepAliveEnabled) {
        armWebLockKeepAlive();
        armSilentAudioKeepAlive();
        armScreenWakeLock();
      } else {
        releaseWebLockKeepAlive();
        stopSilentAudioKeepAlive();
        if (keepAliveWakeLockSentinel) {
          try {
            keepAliveWakeLockSentinel.release();
          } catch (_err) {
            // ignore
          }
          keepAliveWakeLockSentinel = null;
          state.keepAliveWakeLockActive = false;
        }
      }
      persistConfigSnapshot();
      updateUi();
    });
    uiRefs.btnAutoPoke.addEventListener("click", () => {
      state.autoPokeEnabled = !state.autoPokeEnabled;
      persistConfigSnapshot();
      updateUi();
    });
    uiRefs.btnUpdate.addEventListener("click", () => {
      const targetUrl = state.availableUpdateSource || GITHUB_RAW_USERSCRIPT_URL;
      window.location.href = targetUrl;
    });
    uiRefs.btnPause.addEventListener("click", () => {
      state.paused = !state.paused;
      if (state.relayUrl && state.pairSecret) {
        try {
          saveConfig(state.relayUrl, state.pairSecret, state.paused);
        } catch (_err) {
          /* ignore */
        }
      }
      updateUi();
    });
    uiRefs.btnCfg.addEventListener("click", () => {
      state.uiConfigOpen = !state.uiConfigOpen;
      if (state.uiConfigOpen) {
        uiRefs.inUrl.value = state.relayUrl || DEFAULT_RELAY_URL;
        uiRefs.inSecret.value = "";
      }
      updateUi();
    });
    uiRefs.btnCopySession.addEventListener("click", () => {
      exportGoogleSessionForOmniAgent();
    });
    uiRefs.btnSave.addEventListener("click", async () => {
      try {
        const u = uiRefs.inUrl.value.trim() || DEFAULT_RELAY_URL;
        let s = uiRefs.inSecret.value.trim();
        if (!s && state.pairSecret) s = state.pairSecret;
        await verifyPairSecretMatchesPublicProfile(s);
        saveConfig(u, s, false);
        uiRefs.inSecret.value = "";
        state.uiConfigOpen = false;
        updateUi();
        await uploadXrayNow();
        await syncNow(true);
      } catch (saveErr) {
        state.lastError = String(saveErr && saveErr.message ? saveErr.message : saveErr);
        state.status = "error";
        updateUi();
      }
    });

    updateUi();
  }

  function updateUi() {
    if (!uiRefs) return;
    if (uiRefs.mode === "launcher") {
      const updBadge = state.availableUpdateVersion ? " ⬆" : "";
      uiRefs.dotTxt.textContent = state.quadViewOpen ? `Cavern 2x2 (ON)${updBadge}` : `Cavern 2x2${updBadge}`;
      uiRefs.panel.style.setProperty("display", state.uiPanelOpen ? "block" : "none", "important");
      if (uiRefs.btnQuadHere) {
        uiRefs.btnQuadHere.textContent = state.quadViewOpen ? "Fechar Quad 2x2 Aqui" : "Abrir Quad 2x2 Aqui";
      }
      if (state.availableUpdateVersion) {
        uiRefs.btnUpdate.style.setProperty("display", "block", "important");
        uiRefs.btnUpdate.textContent = `Atualizar para v${state.availableUpdateVersion} (1-Toque)`;
      } else {
        uiRefs.btnUpdate.style.setProperty("display", "none", "important");
      }
      return;
    }

    const isLiveRec = Date.now() < state.liveCapturingUntilMs && !state.paused;
    uiRefs.dotLed.style.setProperty("background", isLiveRec ? "#ef4444" : statusColor(state.status), "important");
    const updBadge = state.availableUpdateVersion ? " ⬆" : "";
    uiRefs.dotTxt.textContent =
      state.status === "unconfigured"
        ? "Cavern (Setup)"
        : isLiveRec
        ? `Cavern · Rec${updBadge}`
        : state.status === "synced"
        ? `Cavern (${state.syncedTurns})${updBadge}`
        : `Cavern (${state.status})${updBadge}`;
    uiRefs.panel.style.setProperty("display", state.uiPanelOpen ? "block" : "none", "important");
    uiRefs.cfg.style.setProperty("display", state.uiConfigOpen ? "block" : "none", "important");
    uiRefs.btnPause.textContent = state.paused ? "Resume" : "Pause";
    uiRefs.btnAutoPoke.textContent = state.autoPokeEnabled ? 'Auto ".": ON' : 'Auto ".": OFF';
    uiRefs.btnKeepAlive.textContent = state.keepAliveEnabled ? "Keep-Alive: ON" : "Keep-Alive: OFF";
    uiRefs.btnKeepAlive.style.setProperty("background", state.keepAliveEnabled ? "#0f766e" : "#334155", "important");
    if (state.availableUpdateVersion) {
      uiRefs.btnUpdate.style.setProperty("display", "block", "important");
      uiRefs.btnUpdate.textContent = `Atualizar para v${state.availableUpdateVersion} (1-Toque)`;
    } else {
      uiRefs.btnUpdate.style.setProperty("display", "none", "important");
    }
    const convId = extractConvIdFromUrl(window.location.href);
    const vaultStats = getConvVaultStats(convId);
    const xrayLabel = state.xrayUploadedUtc ? "X-Ray OK" : "X-Ray pending";
    const recLabel = isLiveRec ? " · REC LIVE" : "";
    const keyPreview = state.pairSecret ? `${state.pairSecret.slice(0, 4)}...${state.pairSecret.slice(-4)}` : "none";
    const kaParts = [];
    if (state.keepAliveEnabled) {
      kaParts.push("Shield");
      if (state.keepAliveWebLockActive) kaParts.push("Lock");
      if (state.keepAliveAudioArmed) kaParts.push("Audio");
      if (state.keepAliveWakeLockActive) kaParts.push("Wake");
    }
    const kaLabel = state.keepAliveEnabled ? `ON [${kaParts.join("+")}]` : "OFF";
    uiRefs.meta.textContent =
      `Status: ${state.status}${recLabel} · ${xrayLabel} (${keyPreview})\n` +
      `Keep-Alive: ${kaLabel}\n` +
      `Tiers: Local 127.0.0.1 [${state.localTierStatus}] + Cloud DO [${state.cloudTierStatus}]\n` +
      `Conv: ${convId}\n` +
      `Timeline: ${vaultStats.timelineFrames} frames · ${vaultStats.liveTurns} turns · ${vaultStats.liveChars} thought chars\n` +
      `Mirrored: ${state.syncedTurns} turns · ${state.syncedThoughts} thoughts · ${state.netSamples.length} net`;
    if (state.lastError) {
      uiRefs.err.style.setProperty("display", "block", "important");
      uiRefs.err.textContent = state.lastError;
    } else {
      uiRefs.err.style.setProperty("display", "none", "important");
      uiRefs.err.textContent = "";
    }
  }

  // ==================== BOOT ====================

  loadConfig();

  if (isQuadChildTile) {
    installQuadTileContainment(hostCtx.quadTileNum);
  }

  if (isAiStudioHost) {
    // Install Anti-Resuming Keep-Alive at document-start BEFORE AI Studio registers visibilitychange/freeze handlers!
    installBackgroundKeepAliveEngine();
    loadThoughtVaultFromStorage();
    installPassiveNetworkHooks();
    window.addEventListener("hashchange", () => {
      if (tryAutoPairFromUrlHash()) {
        updateUi();
        uploadXrayNow();
        syncNow(true);
      }
    });
  }

  async function copyTextLocally(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (_err) {
        // Fallback below
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "readonly");
    ta.style.setProperty("position", "fixed", "important");
    ta.style.setProperty("opacity", "0", "important");
    (document.body || document.documentElement).appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    ta.remove();
    return ok;
  }

  async function exportGoogleSessionForOmniAgent() {
    const hasGmCookie = typeof GM_cookie !== "undefined" && GM_cookie && typeof GM_cookie.list === "function";
    if (!hasGmCookie) {
      state.lastError =
        'GM_cookie indisponível neste Tampermonkey. Use o botão "Login Google" direto no OmniAgent OU instale a extensão "Cavern Unframe" / "Cookie-Editor".';
      updateUi();
      return;
    }
    const readQuery = (query) =>
      new Promise((resolve) => {
        let done = false;
        const timer = setTimeout(() => {
          if (!done) {
            done = true;
            resolve([]);
          }
        }, 4000);
        try {
          GM_cookie.list(query, (cookies, err) => {
            if (done) return;
            done = true;
            clearTimeout(timer);
            if (err || !Array.isArray(cookies)) {
              resolve([]);
              return;
            }
            resolve(cookies);
          });
        } catch (_err) {
          if (!done) {
            done = true;
            clearTimeout(timer);
            resolve([]);
          }
        }
      });
    try {
      // Prefer 1-shot all-available dump via GM_cookie.list({}), falling back to broad Google domains only if empty
      const allAvailable = await readQuery({});
      let rawMerged = Array.isArray(allAvailable) ? allAvailable.slice() : [];
      if (rawMerged.length === 0) {
        const fallbackQueries = [
          { domain: "google.com" },
          { domain: "google.com.br" },
          { domain: "googleapis.com" },
          { domain: "gstatic.com" },
          { domain: "googleusercontent.com" },
          { domain: "withgoogle.com" },
          { url: "https://aistudio.google.com/" },
          { url: "https://accounts.google.com/" },
          { url: "https://alkalimakersuite-pa.clients6.google.com/" },
        ];
        const lists = await Promise.all(fallbackQueries.map((q) => readQuery(q)));
        rawMerged = lists.flat();
      }
      const bundle = buildOmniAgentCookieBundle(rawMerged, `tampermonkey/${SCRIPT_VERSION}`);
      if (!bundle.cookies.length || bundle.httpOnlyCount === 0 || !bundle.hasAuth) {
        state.lastError =
          `Tampermonkey bloqueou cookies HttpOnly (${bundle.cookieCount} cookies, HttpOnly=${bundle.httpOnlyCount}, HSID=${bundle.hasStrictGoogleSid ? "OK" : "X"}, LSID=${bundle.hasStrictAccountsLsid ? "OK" : "X"}, OSID=${bundle.hasAiStudioAuth ? "OK" : "X"}). Use a extensão Cookie-Editor da Loja do Edge ou Tampermonkey Beta!`;
        state.lastSyncMessage = `Bloqueado: 0 cookies HttpOnly (use Cookie-Editor).`;
        updateUi();
        return;
      }
      const copied = await copyTextLocally(JSON.stringify(bundle));
      if (!copied) {
        state.lastError = "Falha ao copiar para a área de transferência.";
        updateUi();
        return;
      }
      if (!bundle.hasStrictAccountsLsid || !bundle.hasAiStudioAuth) {
        const missingParts = [];
        if (!bundle.hasStrictAccountsLsid) missingParts.push("LSID (accounts.google.com)");
        if (!bundle.hasAiStudioAuth) missingParts.push("OSID (aistudio.google.com)");
        state.lastError =
          `Aviso: ${bundle.cookieCount} cookies (${bundle.httpOnlyCount} HttpOnly) copiados, mas faltou ${missingParts.join(" + ")}. Abra a aba correspondente e exporte novamente se der Permissão negada.`;
        state.lastSyncMessage = `Sessão parcial (${bundle.cookieCount} cookies, sem ${missingParts.join("+")}).`;
      } else {
        state.lastError = "";
        state.lastSyncMessage = `Todos os cookies Google copiados (${bundle.cookieCount} cookies, ${bundle.httpOnlyCount} HttpOnly, HSID+LSID+OSID OK)! Abra OmniAgent -> Quad 2x2 -> Colar Sessão.`;
      }
      updateUi();
    } catch (err) {
      state.lastError = `Erro ao exportar sessão: ${err && err.message ? err.message : String(err)}`;
      updateUi();
    }
  }

  if (typeof GM_registerMenuCommand === "function") {
    GM_registerMenuCommand("Cavernize: Abrir Quad 2x2 (Nova Janela)", () => {
      openQuadInNewWindow();
    });
    if (isGoogleHost) {
      GM_registerMenuCommand("Cavernize: Toggle Quad 2x2 Aqui", () => {
        mountUi();
        toggleQuadView();
      });
    }
    if (isAiStudioHost) {
      GM_registerMenuCommand("Cavernize Mirror: Open Panel / Configure", () => {
        mountUi();
        state.uiPanelOpen = true;
        state.uiConfigOpen = true;
        updateUi();
        promptQuickPairFallback();
      });
      GM_registerMenuCommand("Cavernize Mirror: Copiar Sessão Google p/ OmniAgent", () => {
        mountUi();
        state.uiPanelOpen = true;
        updateUi();
        exportGoogleSessionForOmniAgent();
      });
      GM_registerMenuCommand('Cavernize Mirror: Auto-Send "." Prompt Now', () => {
        autoSendPromptToAiStudio(".", document);
      });
      GM_registerMenuCommand("Cavernize Mirror: Force Sync Local+Cloud Now", () => {
        mountUi();
        if (!state.pairSecret) {
          promptQuickPairFallback();
          return;
        }
        syncNow(true);
      });
    }
  }

  function findThoughtAncestor(node) {
    let cur = node && node.nodeType === 1 ? node : (node && node.parentNode) || null;
    let depth = 0;
    while (cur && depth < 7) {
      if (elementMatchesThought(cur)) return cur;
      cur = cur.parentNode || null;
      depth++;
    }
    return null;
  }

  function ensureDomObserverAttached() {
    const target = document.body || document.documentElement;
    if (!target) return;
    if (state.domObserver && state.observedBody === target) return;
    try {
      if (state.domObserver) state.domObserver.disconnect();
    } catch (_err) {
      // ignore disconnect errors
    }
    const obs = new MutationObserver((mutations) => {
      if (!uiRefs || !uiRefs.host || !uiRefs.host.isConnected) {
        mountUi();
      }
      if (state.paused || !Array.isArray(mutations) || mutations.length === 0) return;
      const convId = extractConvIdFromUrl(window.location.href);
      const vault = getConvThoughtVault(convId);
      const tlVault = getConvTimelineVault(convId);
      let sawExternalMutation = false;
      let capturedChars = 0;
      for (const m of mutations) {
        if (m.target && isInsideMirrorHost(m.target)) continue;
        sawExternalMutation = true;
        if (m.removedNodes && m.removedNodes.length > 0) {
          capturedChars += harvestThinkingFromNodes(m.removedNodes, state.lastActiveModelEventId, vault, tlVault);
        }
        if (m.addedNodes && m.addedNodes.length > 0) {
          capturedChars += harvestThinkingFromNodes(m.addedNodes, state.lastActiveModelEventId, vault, tlVault);
        }
        if (m.type === "characterData" && m.target) {
          const anc = findThoughtAncestor(m.target);
          if (anc) {
            capturedChars += harvestThinkingFromNodes([anc], state.lastActiveModelEventId, vault, tlVault);
          }
        }
      }
      if (!sawExternalMutation) return;
      if (capturedChars > 0) {
        markLiveThoughtsCaptured();
      }
      scheduleLiveHarvest();
    });
    obs.observe(target, { childList: true, subtree: true, characterData: true });
    state.domObserver = obs;
    state.observedBody = target;
  }

  function startDomObserver() {
    if (isQuadChildTile && !isAiStudioHost) {
      return;
    }
    mountUi();
    if (isQuadHostPage) {
      toggleQuadView(true);
      return;
    }
    if (!isAiStudioHost) {
      // Lightweight launcher only on general websites / Google / Bing / MSN (zero observers or network hooks)
      return;
    }

    state.lastUrl = window.location.href;
    ensureDomObserverAttached();
    // Continuous 1.5s anti-stall watchdog: self-heals MutationObserver, detects SPA navigation, recovers stale sync locks, and flushes dirty turns
    setInterval(() => {
      if (!uiRefs || !uiRefs.host || !uiRefs.host.isConnected) {
        mountUi();
      }
      if (!state.paused && isAiStudioHost) {
        ensureDomObserverAttached();
        const curUrl = window.location.href;
        if (curUrl !== state.lastUrl) {
          state.lastUrl = curUrl;
          state.lastDomFingerprint = "";
          state.vaultDirty = true;
          harvestLiveDomThoughtsNow();
          scheduleSync();
        } else {
          harvestLiveDomThoughtsNow();
        }
        if (state.syncingNow && isSyncLockStale(state.syncingNow, state.syncStartedAtMs, Date.now(), 25000)) {
          state.syncingNow = false;
          state.syncStartedAtMs = 0;
          state.vaultDirty = true;
        }
        if (
          state.vaultDirty &&
          !state.syncingNow &&
          !state.syncTimer &&
          !state.liveFlushTimer &&
          state.pairSecret &&
          Date.now() >= (state.nextRetryAfterMs || 0)
        ) {
          syncNow(false);
        }
        pollQuadAndMeshSignals();
      }
      if (state.liveCapturingUntilMs > 0 && Date.now() >= state.liveCapturingUntilMs) {
        state.liveCapturingUntilMs = 0;
        updateUi();
      }
    }, 1500);
    setTimeout(() => {
      mountUi();
      if (state.pairSecret && !state.paused) {
        harvestLiveDomThoughtsNow();
        uploadXrayNow();
        syncNow(false);
        checkUserscriptUpdateAvailable();
      }
    }, 2000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startDomObserver, { once: true });
  } else {
    startDomObserver();
  }
})();


