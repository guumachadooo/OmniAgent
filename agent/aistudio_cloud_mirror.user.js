// ==UserScript==
// @name         Cavernize AI Studio Cloud Mirror (E2E Zero-Token)
// @namespace    https://github.com/guumachadooo/Cavern
// @version      1.2.1
// @description  Zero-token E2E encrypted AI Studio chat & Thinking mirror to Cloudflare DO + 1-click sanitized Spike S2 X-Ray
// @author       Cavernize Ecosystem
// @match        https://aistudio.google.com/*
// @match        https://*.run.app/*
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @connect      workers.dev
// ==/UserScript==

/* global globalThis, Buffer, CompressionStream, DecompressionStream, module, unsafeWindow, GM_xmlhttpRequest, GM_getValue, GM_setValue, GM_registerMenuCommand */

(function () {
  "use strict";

  const SCRIPT_VERSION = "1.2.1";
  const DEFAULT_RELAY_URL = "https://cavernize-diag-relay.gustavomponciano2.workers.dev";
  const DEBOUNCE_MS = 2000;
  const MAX_XRAY_JSON_BYTES = 7800; // Strict <8 KB Spike S2 budget
  const MAX_NET_SAMPLES = 16;
  const MAX_NET_BODY_BYTES = 262144; // 256 KB cap per passive clone read
  const STORAGE_KEY_CFG = "cavern_tm_mirror_cfg_v1";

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
    for (let i = 0; i < out.length; i++) {
      out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
    }
    return out;
  }

  function bytesToHex(bytes) {
    let out = "";
    for (let i = 0; i < bytes.length; i++) {
      out += bytes[i].toString(16).padStart(2, "0");
    }
    return out;
  }

  function bytesToBase64(bytes) {
    if (typeof Buffer !== "undefined") {
      return Buffer.from(bytes).toString("base64");
    }
    let bin = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(bin);
  }

  function base64ToBytes(b64) {
    if (typeof Buffer !== "undefined") {
      return new Uint8Array(Buffer.from(String(b64 || ""), "base64"));
    }
    const bin = atob(String(b64 || ""));
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      out[i] = bin.charCodeAt(i);
    }
    return out;
  }

  function concatBytes(...arrays) {
    let total = 0;
    for (const a of arrays) total += a.length;
    const out = new Uint8Array(total);
    let offset = 0;
    for (const a of arrays) {
      out.set(a, offset);
      offset += a.length;
    }
    return out;
  }

  async function sha256Bytes(data) {
    const c = getSubtle();
    const buf = await c.subtle.digest("SHA-256", data);
    return new Uint8Array(buf);
  }

  async function sha256Hex(textOrBytes) {
    const bytes = typeof textOrBytes === "string" ? encoder.encode(textOrBytes) : textOrBytes;
    return bytesToHex(await sha256Bytes(bytes));
  }

  async function hmacSha256Bytes(keyBytes, msgBytes) {
    const c = getSubtle();
    const cryptoKey = await c.subtle.importKey(
      "raw",
      keyBytes,
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"]
    );
    const sig = await c.subtle.sign("HMAC", cryptoKey, msgBytes);
    return new Uint8Array(sig);
  }

  async function computeDeviceHash(pairSecretHex) {
    const norm = normalizePairSecretHex(pairSecretHex);
    return await sha256Hex(`wake-channel-v2:${norm}`);
  }

  async function computeAgentKey(pairSecretHex) {
    const norm = normalizePairSecretHex(pairSecretHex);
    return await sha256Hex(`agent-access-v4:${norm}`);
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
        /\/(?:app\/)?prompts\/([A-Za-z0-9_-]{3,64})/,
        /\/apps\/drive\/([A-Za-z0-9_-]{3,64})/,
        /\/apps\/bundled\/([A-Za-z0-9_-]{3,64})/,
        /\/chat\/([A-Za-z0-9_-]{3,64})/,
        /\/build\/([A-Za-z0-9_-]{3,64})/,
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
      "ms-text-chunk",
      "ms-cmark-node",
      "ms-autosize-textarea",
      "mat-expansion-panel",
      "[data-turn-role]",
      "[data-message-author-role]",
      "[role='log']",
      "[role='article']",
      "[role='listitem']",
      "[class*='turn']",
      "[class*='thought']",
      "[class*='think']",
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

  function buildXrayReport(urlStr, netSamples, domNodes) {
    const base = {
      schemaVersion: 1,
      scriptVersion: SCRIPT_VERSION,
      capturedAtUtc: new Date().toISOString(),
      urlPath: sanitizeUrlPath(urlStr),
      convId: extractConvIdFromUrl(urlStr),
      netSampleCount: netSamples.length,
      thinkingObservedInNet: netSamples.some((s) => Boolean(s.hasThoughts)),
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

  // ==================== DOM CHAT + THINKING EXTRACTOR (FALLBACK + MERGE) ====================

  function extractDomTurns(doc) {
    if (!doc || typeof doc.querySelectorAll !== "function") return [];
    const turnSelectors = [
      "ms-chat-turn",
      "[data-turn-role]",
      "[data-message-author-role]",
      "article[data-turn-id]",
      "[class*='chat-turn']",
      "[class*='turn-container']",
    ];
    let elements = [];
    for (const sel of turnSelectors) {
      try {
        const found = Array.from(doc.querySelectorAll(sel));
        if (found.length > 0) {
          elements = found;
          break;
        }
      } catch (_err) {
        continue;
      }
    }
    const turns = [];
    for (let idx = 0; idx < elements.length; idx++) {
      const el = elements[idx];
      const roleAttr = (
        el.getAttribute("data-turn-role") ||
        el.getAttribute("data-message-author-role") ||
        el.getAttribute("data-author") ||
        ""
      ).toLowerCase();
      const cls = String(el.className || "").toLowerCase();
      let role = "model";
      if (roleAttr.includes("user") || cls.includes("user") || el.querySelector("[data-turn-role='user']")) {
        role = "user";
      } else if (roleAttr.includes("model") || roleAttr.includes("assistant") || cls.includes("model")) {
        role = "model";
      } else if (idx % 2 === 0 && !el.querySelector("ms-thought-chunk, [class*='thought'], [class*='think']")) {
        role = "user";
      }

      const thoughtEls = Array.from(
        el.querySelectorAll("ms-thought-chunk, [class*='thought'], [class*='thinking'], mat-expansion-panel, details")
      );
      const thinkingParts = [];
      for (const te of thoughtEls) {
        const t = String(te.innerText || te.textContent || "").trim();
        if (t && !thinkingParts.includes(t)) {
          thinkingParts.push(t);
        }
      }
      let fullText = String(el.innerText || el.textContent || "").trim();
      for (const tp of thinkingParts) {
        if (tp.length > 8 && fullText.includes(tp)) {
          fullText = fullText.replace(tp, "").trim();
        }
      }
      const thinking = thinkingParts.join("\n\n").trim();
      if (!fullText && !thinking) continue;

      const rawId = el.getAttribute("data-turn-id") || el.id || `dom_turn_${idx}`;
      const eventId = String(rawId).replace(/[^A-Za-z0-9_-]/g, "_").slice(0, 48) || `dom_turn_${idx}`;
      turns.push({
        eventId,
        index: idx,
        role,
        kind: thinking && !fullText ? "thinking" : "turn",
        text: fullText.slice(0, 32000),
        thinking: thinking.slice(0, 32000),
        source: "dom",
      });
    }
    return turns;
  }

  // Export pure core for Node.js unit & Python-interop tests
  const TEST_EXPORTS = {
    SCRIPT_VERSION,
    normalizePairSecretHex,
    computeDeviceHash,
    computeAgentKey,
    encryptEnvelopeV4,
    decryptEnvelopeV4,
    redactSecrets,
    scrubTextToken,
    scrubValueForXray,
    sanitizeUrlPath,
    extractConvIdFromUrl,
    parseNetworkPayload,
    buildDomSkeleton,
    buildXrayReport,
    extractDomTurns,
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

  // ==================== BROWSER RUNTIME STATE & CONFIG ====================

  const state = {
    relayUrl: DEFAULT_RELAY_URL,
    pairSecret: "",
    paused: false,
    status: "unconfigured", // unconfigured | syncing | synced | error | paused
    lastError: "",
    lastSyncUtc: "",
    syncedTurns: 0,
    syncedThoughts: 0,
    xrayUploadedUtc: "",
    xrayAutoSent: false,
    sentHashes: new Map(), // `${convId}:${eventId}` -> sha256
    netSamples: [],
    netTurnsBuffer: [],
    syncTimer: null,
    syncingNow: false,
    uiPanelOpen: false,
    uiConfigOpen: false,
  };

  function readStoredJson() {
    try {
      if (typeof GM_getValue === "function") {
        const raw = GM_getValue(STORAGE_KEY_CFG, "");
        if (raw) return typeof raw === "string" ? JSON.parse(raw) : raw;
      }
    } catch (_err) {
      // fallback to localStorage
    }
    try {
      if (typeof localStorage !== "undefined") {
        const raw = localStorage.getItem(STORAGE_KEY_CFG);
        if (raw) return JSON.parse(raw);
      }
    } catch (_err) {
      // ignore
    }
    return null;
  }

  function writeStoredJson(obj) {
    const serialized = JSON.stringify(obj);
    try {
      if (typeof GM_setValue === "function") {
        GM_setValue(STORAGE_KEY_CFG, serialized);
      }
    } catch (_err) {
      // ignore
    }
    try {
      if (typeof localStorage !== "undefined") {
        localStorage.setItem(STORAGE_KEY_CFG, serialized);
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
      writeStoredJson({ relayUrl: relay, pairSecret: secretHex, paused: false });
      if (window.history && typeof window.history.replaceState === "function") {
        const cleanUrl = window.location.pathname + window.location.search;
        window.history.replaceState(null, "", cleanUrl);
      }
      return true;
    } catch (_err) {
      return false;
    }
  }

  function loadConfig() {
    const parsed = readStoredJson();
    if (parsed && typeof parsed === "object") {
      state.relayUrl = String(parsed.relayUrl || DEFAULT_RELAY_URL).trim().replace(/\/+$/, "");
      state.pairSecret = String(parsed.pairSecret || "").trim();
      state.paused = Boolean(parsed.paused);
    }
    if (!state.relayUrl) state.relayUrl = DEFAULT_RELAY_URL;
    tryAutoPairFromUrlHash();
    if (state.relayUrl && state.pairSecret) {
      state.status = state.paused ? "paused" : "synced";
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
    writeStoredJson({ relayUrl: cleanUrl, pairSecret: cleanSecret, paused: state.paused });
    updateUi();
  }

  function gmPostOrGet(method, url, headers, bodyObj) {
    return new Promise((resolve, reject) => {
      if (typeof GM_xmlhttpRequest !== "function") {
        reject(new Error("GM_xmlhttpRequest not granted."));
        return;
      }
      GM_xmlhttpRequest({
        method,
        url,
        headers: {
          ...headers,
          ...(bodyObj !== undefined ? { "Content-Type": "application/json; charset=utf-8" } : {}),
        },
        data: bodyObj !== undefined ? JSON.stringify(bodyObj) : undefined,
        timeout: 20000,
        onload(resp) {
          let parsed = null;
          try {
            parsed = resp.responseText ? JSON.parse(resp.responseText) : {};
          } catch (_err) {
            parsed = { ok: false, error: resp.responseText || `HTTP ${resp.status}` };
          }
          resolve({ status: resp.status, json: parsed });
        },
        onerror() {
          reject(new Error("Network error contacting Cloudflare relay."));
        },
        ontimeout() {
          reject(new Error("Timeout contacting Cloudflare relay."));
        },
      });
    });
  }

  async function buildAuthHeaders() {
    return {
      Accept: "application/json",
      "X-Device-Hash": await computeDeviceHash(state.pairSecret),
      "X-Agent-Key": await computeAgentKey(state.pairSecret),
      "X-Agent-Channel": "browser",
    };
  }

  // ==================== PASSIVE NETWORK INTERCEPTION (DOCUMENT-START) ====================

  function isInterestingNetworkUrl(urlStr) {
    const u = String(urlStr || "").toLowerCase();
    if (!u || u.includes("workers.dev")) return false;
    return (
      u.includes("aistudio.google.com") ||
      u.includes("alkalimakersuite") ||
      u.includes("generativelanguage.googleapis.com") ||
      u.includes("clients6.google.com")
    );
  }

  function recordPassiveNetworkSample(method, urlStr, status, contentType, rawText) {
    try {
      const parsed = parseNetworkPayload(rawText);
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
      if (parsed.texts.length > 0 || parsed.thoughts.length > 0) {
        const mergedText = parsed.texts.join("").trim();
        const mergedThinking = parsed.thoughts.join("").trim();
        if (mergedText.length >= 2 || mergedThinking.length >= 2) {
          state.netTurnsBuffer.push({
            tsMs: Date.now(),
            role: "model",
            kind: mergedThinking && !mergedText ? "thinking" : "turn",
            text: mergedText.slice(0, 32000),
            thinking: mergedThinking.slice(0, 32000),
            tools: parsed.tools.slice(0, 12),
            source: "network",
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

    // 1. Passive fetch wrapper (uses response.clone() so host stream is untouched)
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
                cloned
                  .text()
                  .then((txt) => {
                    if (txt && txt.length > 0) {
                      recordPassiveNetworkSample(method, urlStr, resp.status, ct, txt);
                    }
                  })
                  .catch(() => {});
              } catch (_err) {
                // ignore
              }
            })
            .catch(() => {});
        }
        return promise;
      };
    }

    // 2. Passive XHR wrapper
    const XHR = pageWin.XMLHttpRequest;
    if (XHR && XHR.prototype && !XHR.prototype.__cavernXhrHooked) {
      XHR.prototype.__cavernXhrHooked = true;
      const origOpen = XHR.prototype.open;
      const origSend = XHR.prototype.send;
      XHR.prototype.open = function (method, url) {
        this.__cavernMeta = { method: String(method || "GET"), url: String(url || "") };
        return origOpen.apply(this, arguments);
      };
      XHR.prototype.send = function () {
        const meta = this.__cavernMeta;
        if (meta && isInterestingNetworkUrl(meta.url)) {
          this.addEventListener("load", () => {
            try {
              if (this.responseType === "" || this.responseType === "text") {
                const ct = this.getResponseHeader("content-type") || "";
                const txt = String(this.responseText || "");
                if (txt) {
                  recordPassiveNetworkSample(meta.method, meta.url, this.status, ct, txt);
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

  // ==================== SYNC & X-RAY UPLOAD ====================

  async function uploadXrayNow() {
    if (!state.relayUrl || !state.pairSecret) {
      state.lastError = "Configure Relay URL & Pair Secret first.";
      state.status = "unconfigured";
      updateUi();
      return { ok: false, error: state.lastError };
    }
    state.status = "syncing";
    updateUi();
    try {
      const domNodes = buildDomSkeleton(document.body || document.documentElement, 80);
      const report = buildXrayReport(window.location.href, state.netSamples, domNodes);
      const envelope = await encryptEnvelopeV4(state.pairSecret, "transcript:xray", report);
      const headers = await buildAuthHeaders();
      const res = await gmPostOrGet("POST", `${state.relayUrl}/v1/transcript/xray`, headers, {
        source: `tampermonkey/${SCRIPT_VERSION}`,
        schemaVersion: 1,
        envelope,
      });
      if (res.status >= 400 || !res.json || !res.json.ok) {
        throw new Error((res.json && res.json.error) || `HTTP ${res.status}`);
      }
      state.xrayUploadedUtc = res.json.updatedAtUtc || new Date().toISOString();
      state.xrayAutoSent = true;
      state.lastError = "";
      state.status = state.paused ? "paused" : "synced";
      updateUi();
      return { ok: true, bytes: res.json.bytes, report };
    } catch (err) {
      state.lastError = String(err && err.message ? err.message : err);
      state.status = "error";
      updateUi();
      return { ok: false, error: state.lastError };
    }
  }

  async function syncNow(forceAll = false) {
    if (state.paused || state.syncingNow) return;
    if (!state.relayUrl || !state.pairSecret) {
      state.status = "unconfigured";
      updateUi();
      return;
    }
    state.syncingNow = true;
    state.status = "syncing";
    updateUi();

    try {
      const convId = extractConvIdFromUrl(window.location.href);
      const domTurns = extractDomTurns(document);
      const combined = [...domTurns];

      // Attach any network-captured model turns/thoughts not yet matched in DOM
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
          source: "network",
        });
      }

      const eventsToSend = [];
      let thoughtDelta = 0;
      for (const turn of combined) {
        const cleanText = redactSecrets(turn.text || "", state.pairSecret);
        const cleanThinking = redactSecrets(turn.thinking || "", state.pairSecret);
        const payload = {
          v: 1,
          convId,
          eventId: turn.eventId,
          index: turn.index,
          role: turn.role,
          kind: turn.kind,
          source: turn.source,
          text: cleanText,
          thinking: cleanThinking,
          tools: Array.isArray(turn.tools) ? turn.tools : [],
          tsMs: Date.now(),
        };
        const cHash = await sha256Hex(`${turn.role}|${turn.kind}|${cleanText}|${cleanThinking}`);
        const cacheKey = `${convId}:${turn.eventId}`;
        if (!forceAll && state.sentHashes.get(cacheKey) === cHash) {
          continue;
        }
        const env = await encryptEnvelopeV4(state.pairSecret, `tr:${convId}:${turn.eventId}`, payload);
        eventsToSend.push({
          eventId: turn.eventId,
          kind: turn.kind,
          contentHash: cHash,
          tsMs: payload.tsMs,
          replace: true,
          envelope: env,
          _cacheKey: cacheKey,
          _hasThinking: Boolean(cleanThinking),
        });
        if (cleanThinking) thoughtDelta += 1;
      }

      if (eventsToSend.length > 0) {
        const cleanTitle = redactSecrets(document.title || "AI Studio Chat", state.pairSecret).slice(0, 120);
        const metaPayload = {
          title: cleanTitle,
          urlPath: sanitizeUrlPath(window.location.href),
          capturedBy: `tampermonkey/${SCRIPT_VERSION}`,
          updatedAtUtc: new Date().toISOString(),
        };
        const metaEnvelope = await encryptEnvelopeV4(state.pairSecret, `tr:${convId}:meta`, metaPayload);
        const headers = await buildAuthHeaders();
        // Send in batches of <= 25 to stay well under Worker body limits
        for (let i = 0; i < eventsToSend.length; i += 25) {
          const batch = eventsToSend.slice(i, i + 25);
          const wireEvents = batch.map(({ _cacheKey, _hasThinking, ...rest }) => rest);
          const res = await gmPostOrGet("POST", `${state.relayUrl}/v1/transcript/append`, headers, {
            convId,
            metaEnvelope: i === 0 ? metaEnvelope : undefined,
            events: wireEvents,
          });
          if (res.status >= 400 || !res.json || !res.json.ok) {
            throw new Error((res.json && res.json.error) || `HTTP ${res.status}`);
          }
          for (const item of batch) {
            state.sentHashes.set(item._cacheKey, item.contentHash);
          }
        }
        state.syncedTurns += eventsToSend.length;
        state.syncedThoughts += thoughtDelta;
        state.lastSyncUtc = new Date().toISOString();
      }

      // Automatically send 1 sanitized Spike S2 X-Ray once per page session after SPA settles
      if (!state.xrayAutoSent && (state.netSamples.length > 0 || domTurns.length > 0)) {
        await uploadXrayNow();
      }

      state.lastError = "";
      state.status = state.paused ? "paused" : "synced";
    } catch (err) {
      state.lastError = String(err && err.message ? err.message : err);
      state.status = "error";
    } finally {
      state.syncingNow = false;
      updateUi();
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

  // ==================== SHADOW DOM FLOATING STATUS DOT + MINI PANEL ====================

  let uiRefs = null;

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

  function promptQuickPairFallback() {
    try {
      const current = state.pairSecret ? `${state.pairSecret.slice(0, 6)}...${state.pairSecret.slice(-6)}` : "nao configurado";
      const val = window.prompt(
        `Cavernize AI Studio Mirror v${SCRIPT_VERSION}\nStatus: ${state.status} (secret: ${current})\n\nCole seu CAVERN_BRIDGE_PAIR_SECRET (64 hex) ou deixe em branco para rodar X-Ray + Sync agora:`,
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

  function mountUi() {
    const rootTarget = document.body || document.documentElement;
    if (!rootTarget) return;
    if (uiRefs && uiRefs.host && uiRefs.host.isConnected) return;
    uiRefs = null;

    // 100% CSP-immune light-DOM construction (zero innerHTML, zero <style>, zero inline style attributes!)
    const host = makeEl("div", {
      position: "fixed",
      right: "10px",
      top: "56px",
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
    const dotLed = makeEl("span", {
      width: "9px",
      height: "9px",
      "border-radius": "999px",
      background: "#f59e0b",
      display: "inline-block",
    });
    const dotTxt = makeEl("span", { color: "#f8fafc", "font-size": "11.5px" }, "Cavern");
    dot.appendChild(dotLed);
    dot.appendChild(dotTxt);

    const panel = makeEl("div", {
      display: "none",
      width: "290px",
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
    hdr.appendChild(makeEl("span", null, "Cavernize E2E Mirror"));
    hdr.appendChild(makeEl("span", { "font-size": "10.5px", color: "#94a3b8" }, `v${SCRIPT_VERSION}`));
    panel.appendChild(hdr);

    const meta = makeEl(
      "div",
      {
        color: "#cbd5e1",
        "font-size": "11px",
        "margin-bottom": "8px",
        "white-space": "pre-line",
        "word-break": "break-word",
      },
      "Status: unconfigured"
    );
    const err = makeEl(
      "div",
      {
        color: "#fca5a5",
        "font-size": "11px",
        "margin-bottom": "8px",
        display: "none",
        "word-break": "break-word",
      },
      ""
    );
    panel.appendChild(meta);
    panel.appendChild(err);

    const btnStyle = {
      flex: "1",
      "min-width": "80px",
      background: "#334155",
      color: "#f8fafc",
      border: "1px solid #64748b",
      "border-radius": "8px",
      padding: "7px 9px",
      "font-size": "11.5px",
      cursor: "pointer",
      "font-weight": "600",
    };
    const priBtnStyle = { ...btnStyle, background: "#2563eb", border: "1px solid #60a5fa" };

    const row1 = makeEl("div", { display: "flex", gap: "6px", "margin-bottom": "6px" });
    const btnXray = makeEl("button", priBtnStyle, "Run X-Ray (S2)");
    btnXray.type = "button";
    const btnSync = makeEl("button", btnStyle, "Sync Now");
    btnSync.type = "button";
    row1.appendChild(btnXray);
    row1.appendChild(btnSync);
    panel.appendChild(row1);

    const row2 = makeEl("div", { display: "flex", gap: "6px", "margin-bottom": "6px" });
    const btnPause = makeEl("button", btnStyle, "Pause");
    btnPause.type = "button";
    const btnCfg = makeEl("button", btnStyle, "Configure");
    btnCfg.type = "button";
    row2.appendChild(btnPause);
    row2.appendChild(btnCfg);
    panel.appendChild(row2);

    const cfg = makeEl("div", {
      display: "none",
      "margin-top": "8px",
      "padding-top": "8px",
      "border-top": "1px solid #334155",
    });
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

    cfg.appendChild(makeEl("label", lblStyle, "Relay URL:"));
    const inUrl = makeEl("input", inStyle);
    inUrl.type = "text";
    inUrl.value = state.relayUrl || DEFAULT_RELAY_URL;
    cfg.appendChild(inUrl);

    const inJson = makeEl("textarea", { ...inStyle, display: "none" });
    cfg.appendChild(inJson);

    const btnSave = makeEl("button", { ...priBtnStyle, width: "100%" }, "Save & Test X-Ray");
    btnSave.type = "button";
    cfg.appendChild(btnSave);
    panel.appendChild(cfg);

    host.appendChild(dot);
    host.appendChild(panel);
    rootTarget.appendChild(host);

    uiRefs = {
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
      btnPause,
      btnCfg,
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
      updateUi();
    });
    uiRefs.btnXray.addEventListener("click", () => {
      uploadXrayNow();
    });
    uiRefs.btnSync.addEventListener("click", () => {
      syncNow(true);
    });
    uiRefs.btnPause.addEventListener("click", () => {
      state.paused = !state.paused;
      if (state.relayUrl && state.pairSecret) {
        try {
          saveConfig(state.relayUrl, state.pairSecret, state.paused);
        } catch (_err) {
          // ignore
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
    uiRefs.btnSave.addEventListener("click", async () => {
      try {
        const u = uiRefs.inUrl.value.trim() || DEFAULT_RELAY_URL;
        let s = uiRefs.inSecret.value.trim();
        if (!s && state.pairSecret) s = state.pairSecret;
        saveConfig(u, s, false);
        uiRefs.inSecret.value = "";
        state.uiConfigOpen = false;
        updateUi();
        await uploadXrayNow();
        await syncNow(true);
      } catch (err) {
        state.lastError = String(err && err.message ? err.message : err);
        state.status = "error";
        updateUi();
      }
    });

    updateUi();
  }

  function updateUi() {
    if (!uiRefs) return;
    uiRefs.dotLed.style.setProperty("background", statusColor(state.status), "important");
    uiRefs.dotTxt.textContent =
      state.status === "unconfigured"
        ? "Cavern (Setup)"
        : state.status === "synced"
        ? `Cavern (${state.syncedTurns})`
        : `Cavern (${state.status})`;
    uiRefs.panel.style.setProperty("display", state.uiPanelOpen ? "block" : "none", "important");
    uiRefs.cfg.style.setProperty("display", state.uiConfigOpen ? "block" : "none", "important");
    uiRefs.btnPause.textContent = state.paused ? "Resume" : "Pause";
    const convId = extractConvIdFromUrl(window.location.href);
    const xrayLabel = state.xrayUploadedUtc ? "X-Ray OK" : "X-Ray pending";
    uiRefs.meta.textContent =
      `Status: ${state.status} · ${xrayLabel}\n` +
      `Conv: ${convId}\n` +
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
  installPassiveNetworkHooks();
  window.addEventListener("hashchange", () => {
    if (tryAutoPairFromUrlHash()) {
      updateUi();
      uploadXrayNow();
      syncNow(true);
    }
  });

  if (typeof GM_registerMenuCommand === "function") {
    GM_registerMenuCommand("Cavernize Mirror: Open Panel / Configure", () => {
      mountUi();
      state.uiPanelOpen = true;
      state.uiConfigOpen = true;
      updateUi();
      // Native browser prompt fallback so Edge Mobile users can configure even if page overlays cover DOM
      promptQuickPairFallback();
    });
    GM_registerMenuCommand("Cavernize Mirror: Run Sanitized X-Ray (Spike S2)", () => {
      mountUi();
      if (!state.pairSecret) {
        promptQuickPairFallback();
        return;
      }
      uploadXrayNow();
    });
    GM_registerMenuCommand("Cavernize Mirror: Force Sync Now", () => {
      mountUi();
      if (!state.pairSecret) {
        promptQuickPairFallback();
        return;
      }
      syncNow(true);
    });
  }

  function startDomObserver() {
    mountUi();
    const target = document.body || document.documentElement;
    if (!target) return;
    const obs = new MutationObserver(() => {
      if (!uiRefs || !uiRefs.host || !uiRefs.host.isConnected) {
        mountUi();
      }
      scheduleSync();
    });
    obs.observe(target, { childList: true, subtree: true, characterData: true });
    // Continuous 1.5s watchdog ensures button stays mounted across Angular root replacements
    setInterval(() => {
      if (!uiRefs || !uiRefs.host || !uiRefs.host.isConnected) {
        mountUi();
      }
    }, 1500);
    setTimeout(() => {
      mountUi();
      if (state.relayUrl && state.pairSecret && !state.paused) {
        uploadXrayNow();
        syncNow(false);
      }
    }, 2000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startDomObserver, { once: true });
  } else {
    startDomObserver();
  }
})();
