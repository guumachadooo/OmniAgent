using System.Globalization;
using System.Text.Json;

namespace OmniAgentAndroid.Services;

/// <summary>
/// Zero-secret, CSP-immune JavaScript sensor and viewport controller injected natively into
/// all 4 <see cref="QuadAiStudioActivity"/> WebViews.
/// Replaces the standalone browser extension/userscript inside OmniAgent:
/// 1) Forces true unzoomed desktop/wide CSS viewport scaling with live zero-reload zoom snapping.
/// 2) Shields all 4 tiles against visibility/background throttling (Keep-Alive).
/// 3) Captures streaming Thinking, chat turns, tool transitions, X-Ray skeletons, and quota exhaustion
///    and streams them directly to C# RAM over native <c>WebMessagePort</c> (zero secrets in JS, zero localhost).
/// </summary>
public static partial class QuadEmbeddedBridgeScript {
    public const string PortInitMarker = "__OMNI_PORT_INIT__";

    /// <summary>
    /// Computes the virtual CSS viewport width and exact visual scale for a Quad tile so the page renders
    /// like a full desktop/wide screen shrunk proportionally to fit the quadrant.
    /// Expanding 2x2 -> 1x preserves the same desktop virtual width while doubling readability cleanly.
    /// </summary>
    public static (int VirtualWidthPx, double FitScale) ComputeViewportMetrics(
        double gridWidthDp,
        double actualTileWidthDp,
        int zoomPercent) {
        int clampedZoom = Math.Clamp(zoomPercent, 15, 100);
        double safeGrid = gridWidthDp > 120.0 ? gridWidthDp : 400.0;
        double quadTileDp = Math.Max(140.0, safeGrid / 2.0);
        double actualDp = actualTileWidthDp > 100.0 ? actualTileWidthDp : quadTileDp;
        double minVirtualW = Math.Min(360.0, quadTileDp);
        int virtualW = (int)Math.Clamp(
            Math.Round(quadTileDp / (clampedZoom / 100.0)),
            minVirtualW,
            1440.0);
        double fitScale = Math.Clamp(actualDp / virtualW, 0.12, 3.0);
        return (virtualW, Math.Round(fitScale, 4));
    }

    public static string BuildViewportUpdateJs(int virtualWidthPx, double fitScale) {
        int w = Math.Clamp(virtualWidthPx, 180, 2400);
        string s = Math.Clamp(fitScale, 0.10, 3.0).ToString("0.####", CultureInfo.InvariantCulture);
        return $"(function(){{if(window.__omniApplyViewport){{return window.__omniApplyViewport({w},{s},true);}}" +
               $"var head=document.head||document.documentElement;if(!head)return 'no-head';" +
               $"var m=document.querySelector('meta[name=\"viewport\"]');" +
               $"if(!m){{m=document.createElement('meta');m.setAttribute('name','viewport');head.appendChild(m);}}" +
               $"m.setAttribute('content','width={w}, initial-scale={s}, minimum-scale={s}, maximum-scale={s}, user-scalable=yes');" +
               $"setTimeout(function(){{try{{m.setAttribute('content','width={w}, initial-scale={s}, minimum-scale=0.1, maximum-scale=5.0, user-scalable=yes');}}catch(_e){{}}}},90);" +
               $"return 'applied-direct';}})();";
    }

    public static string BuildSendPromptJs(string promptText) {
        string encoded = JsonSerializer.Serialize(string.IsNullOrEmpty(promptText) ? "." : promptText);
        return $"(function(){{if(window.__omniSendPrompt){{return window.__omniSendPrompt({encoded});}}" +
               $"try{{var t={encoded};var el=document.querySelector('textarea[aria-label],textarea,div[contenteditable=\"true\"][role=\"textbox\"],div[contenteditable=\"true\"]');" +
               $"if(!el)return 'no-input';el.focus();" +
               $"if(el.tagName==='TEXTAREA'||el.tagName==='INPUT'){{" +
               $"var d=Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype,'value')||Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value');" +
               $"if(d&&d.set){{d.set.call(el,t);}}else{{el.value=t;}}el.dispatchEvent(new Event('input',{{bubbles:true}}));" +
               $"}}else{{el.textContent=t;el.dispatchEvent(new InputEvent('input',{{bubbles:true,data:t}}));}}" +
               $"setTimeout(function(){{var btn=document.querySelector('button[aria-label*=\"Run\"],button[aria-label*=\"Send\"],button[aria-label*=\"Enviar\"],button[type=\"submit\"]');" +
               $"if(btn&&!btn.disabled){{btn.click();}}else{{el.dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',code:'Enter',ctrlKey:true,bubbles:true}}));}}}},120);" +
               $"return 'sent';}}catch(e){{return 'err';}}}})();";
    }

    public static string BuildRpcCommandJs(string requestId, string commandName, string argsJson) {
        string reqEnc = JsonSerializer.Serialize(requestId ?? "");
        string cmdEnc = JsonSerializer.Serialize(commandName ?? "");
        string safeArgs = string.IsNullOrWhiteSpace(argsJson) ? "{}" : argsJson;
        return $"(function(){{if(typeof window.__omniHandleRpc==='function'){{window.__omniHandleRpc({reqEnc},{cmdEnc},{safeArgs});return 'dispatched';}}return 'bridge_not_ready';}})();";
    }

    public static string BuildBootstrapJs(int slotIndex, int virtualWidthPx, double fitScale, bool mirrorEnabled) {
        int slot = Math.Clamp(slotIndex, 0, 3);
        int w = Math.Clamp(virtualWidthPx, 180, 2400);
        string s = Math.Clamp(fitScale, 0.10, 3.0).ToString("0.####", CultureInfo.InvariantCulture);
        string mir = mirrorEnabled ? "true" : "false";
        return CoreSensorJs
            .Replace("__OMNI_RPC_CONTROLS__", RpcControlsJs)
            .Replace("__SLOT_INDEX__", slot.ToString(CultureInfo.InvariantCulture))
            .Replace("__INIT_WIDTH__", w.ToString(CultureInfo.InvariantCulture))
            .Replace("__INIT_SCALE__", s)
            .Replace("__INIT_MIRROR__", mir);
    }

    // Pure zero-secret JS sensor shared across all 4 OmniAgent WebViews.
    // Communicates exclusively over the Android WebMessagePort transferred via __OMNI_PORT_INIT__.
    internal const string CoreSensorJs = """
(function () {
  "use strict";
  var SLOT_INDEX = __SLOT_INDEX__;
  var INIT_WIDTH = __INIT_WIDTH__;
  var INIT_SCALE = __INIT_SCALE__;
  var INIT_MIRROR = __INIT_MIRROR__;

  if (window.__omniBridgeInstalled) {
    try {
      if (typeof window.__omniApplyViewport === "function") {
        window.__omniApplyViewport(INIT_WIDTH, INIT_SCALE, true);
      }
      if (typeof window.__omniSetMirrorEnabled === "function") {
        window.__omniSetMirrorEnabled(INIT_MIRROR);
      }
    } catch (_e) {}
    return "updated";
  }
  window.__omniBridgeInstalled = true;

  var LIVE_HARVEST_MS = 150;
  var DEBOUNCE_MS = 1200;
  var LIVE_FLUSH_MAX_MS = 2200;
  var MAX_NET_SAMPLES = 16;
  var MAX_NET_BODY_BYTES = 262144;
  var MAX_THINKING_CHARS = 120000;
  var MAX_XRAY_JSON_BYTES = 7800;

  var state = {
    slotIndex: SLOT_INDEX,
    mirrorEnabled: Boolean(INIT_MIRROR),
    vpWidth: INIT_WIDTH,
    vpScale: INIT_SCALE,
    vpUpdating: false,
    vpRelaxTimer: null,
    nativePort: null,
    outbox: [],
    netSamples: [],
    httpErrors: [],
    lastAuthExpiredMs: 0,
    netTurnsBuffer: [],
    thoughtVault: {},
    timelineVault: {},
    lastActiveModelEventId: "",
    lastUrl: "",
    lastFingerprint: "",
    harvestTimer: null,
    harvestPending: false,
    syncTimer: null,
    liveFlushTimer: null,
    xrayAutoSent: false,
    quotaNotifiedForConv: {},
    lastQuotaTextLen: 0
  };

  // ==================== 1. VIEWPORT LOCK & LIVE ZERO-RELOAD ZOOM ====================
  function buildViewportContent(w, s, locked) {
    if (locked) {
      return "width=" + w + ", initial-scale=" + s + ", minimum-scale=" + s + ", maximum-scale=" + s + ", user-scalable=yes";
    }
    return "width=" + w + ", initial-scale=" + s + ", minimum-scale=0.1, maximum-scale=5.0, user-scalable=yes";
  }

  function applyViewport(widthPx, fitScale, snapScale) {
    var w = Math.max(180, Math.min(2400, Math.round(Number(widthPx) || state.vpWidth || 800)));
    var s = Math.max(0.10, Math.min(3.0, Number(fitScale) || state.vpScale || 0.25));
    state.vpWidth = w;
    state.vpScale = s;
    try {
      var head = document.head || document.documentElement;
      if (!head) return "no-head";
      state.vpUpdating = true;
      var metas = document.querySelectorAll('meta[name="viewport"]');
      var primary = null;
      for (var i = 0; i < metas.length; i++) {
        if (i === 0) primary = metas[i];
        else if (metas[i].parentNode) metas[i].parentNode.removeChild(metas[i]);
      }
      if (!primary) {
        primary = document.createElement("meta");
        primary.setAttribute("name", "viewport");
        head.appendChild(primary);
      } else if (snapScale && primary.parentNode) {
        // Re-append triggers Blink Document::UpdateViewportDescription cleanly without page reload
        primary.parentNode.removeChild(primary);
        head.appendChild(primary);
      }
      primary.setAttribute("content", buildViewportContent(w, s, Boolean(snapScale)));
      if (state.vpRelaxTimer) clearTimeout(state.vpRelaxTimer);
      if (snapScale) {
        state.vpRelaxTimer = setTimeout(function () {
          state.vpRelaxTimer = null;
          try {
            state.vpUpdating = true;
            var cur = document.querySelector('meta[name="viewport"]');
            if (cur) cur.setAttribute("content", buildViewportContent(state.vpWidth, state.vpScale, false));
          } catch (_e) {
          } finally {
            state.vpUpdating = false;
          }
        }, 90);
      }
      state.vpUpdating = false;
      return "vp:" + w + "@" + s;
    } catch (_err) {
      state.vpUpdating = false;
      return "vp-err";
    }
  }
  window.__omniApplyViewport = applyViewport;

  function installViewportWatcher() {
    applyViewport(state.vpWidth, state.vpScale, true);
    try {
      var headTarget = document.head || document.documentElement;
      if (!headTarget || typeof MutationObserver === "undefined") return;
      var vpObs = new MutationObserver(function () {
        if (state.vpUpdating) return;
        var m = document.querySelector('meta[name="viewport"]');
        if (!m) {
          applyViewport(state.vpWidth, state.vpScale, false);
          return;
        }
        var c = String(m.getAttribute("content") || "");
        if (c.indexOf("width=" + state.vpWidth) === -1) {
          applyViewport(state.vpWidth, state.vpScale, true);
        }
      });
      vpObs.observe(headTarget, { childList: true, subtree: true, attributes: true, attributeFilter: ["content"] });
    } catch (_e) {}
  }

  // ==================== 2. ANTI-PAUSE VISIBILITY & FOCUS KEEP-ALIVE SHIELD ====================
  function installVisibilityShield() {
    try {
      Object.defineProperty(document, "hidden", { configurable: true, get: function () { return false; } });
      Object.defineProperty(document, "webkitHidden", { configurable: true, get: function () { return false; } });
      Object.defineProperty(document, "visibilityState", { configurable: true, get: function () { return "visible"; } });
      if (typeof document.hasFocus === "function") {
        document.hasFocus = function () { return true; };
      }
    } catch (_e) {}
    var blockedEvents = ["visibilitychange", "webkitvisibilitychange", "freeze", "pagehide"];
    for (var i = 0; i < blockedEvents.length; i++) {
      (function (evName) {
        try {
          window.addEventListener(evName, function (ev) {
            ev.stopImmediatePropagation();
          }, true);
          document.addEventListener(evName, function (ev) {
            ev.stopImmediatePropagation();
          }, true);
        } catch (_e) {}
      })(blockedEvents[i]);
    }
  }

  // ==================== 3. SECRET REDACTION, URL & THINKING PARSERS ====================
  var SECRET_PATTERNS = [
    { re: /\bAIza[0-9A-Za-z\-_]{25,}\b/g, keep: false },
    { re: /\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b/g, keep: false },
    { re: /\bgithub_pat_[A-Za-z0-9_]{20,}\b/g, keep: false },
    { re: /\bsk-[A-Za-z0-9\-_]{20,}\b/g, keep: false },
    { re: /\b(?:CAVPAIR|OMNIPAIR|PAIR)[-_:]?[0-9a-fA-F\-_\s]{32,}\b/gi, keep: false },
    { re: /\bBearer\s+[A-Za-z0-9._\-+/=]{16,}\b/gi, keep: false },
    { re: /\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{8,}\b/g, keep: false },
    {
      re: /((?:CLOUDFLARE_API_TOKEN|GITHUB_TOKEN|CAVERN_BRIDGE_PAIR_SECRET|CAVERNIZE_ADMIN_KEY|GEMINI_API_KEY|X-Vault-Token|X-Agent-Key|X-Admin-Key|Authorization)\s*[:=]\s*[\x22\x27]?)[A-Za-z0-9._\-+/=]{10,}([\x22\x27]?)/gi,
      keep: true
    }
  ];

  function redactSecrets(text) {
    var s = String(text || "");
    if (!s) return "";
    for (var i = 0; i < SECRET_PATTERNS.length; i++) {
      var rule = SECRET_PATTERNS[i];
      s = rule.keep
        ? s.replace(rule.re, function (_m, p1, p2) { return p1 + "[REDACTED]" + (p2 || ""); })
        : s.replace(rule.re, "[REDACTED]");
    }
    return s;
  }

  function sanitizeUrlPath(rawUrl) {
    try {
      var u = new URL(String(rawUrl || ""), "https://aistudio.google.com");
      var cleanPath = u.pathname
        .replace(/\/[A-Za-z0-9_-]{24,}/g, "/<ID>")
        .replace(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+/g, "<EMAIL>");
      return (u.host + cleanPath).slice(0, 140);
    } catch (_e) {
      return "<URL>";
    }
  }

  function extractConvIdFromUrl(rawUrl) {
    try {
      var u = new URL(String(rawUrl || ""), "https://aistudio.google.com");
      var patterns = [
        /\/(?:u\/\d+\/)?(?:app\/)?prompts\/(?!new_chat(?:\/|$))([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?apps\/drive\/([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?apps\/bundled\/([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?apps\/(?!drive(?:\/|$)|bundled(?:\/|$))([A-Za-z0-9_-]{6,64})/,
        /\/(?:u\/\d+\/)?chat\/([A-Za-z0-9_-]{3,64})/,
        /\/(?:u\/\d+\/)?build\/([A-Za-z0-9_-]{3,64})/
      ];
      for (var i = 0; i < patterns.length; i++) {
        var m = u.pathname.match(patterns[i]);
        if (m && m[1]) {
          return "ais_" + m[1].replace(/[^A-Za-z0-9_-]/g, "").slice(0, 56);
        }
      }
      var slug = u.pathname.replace(/[^A-Za-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "home";
      return "ais_path_" + slug;
    } catch (_e) {
      return "ais_unknown";
    }
  }

  function isGalleryOrIndexPage(rawUrl) {
    try {
      var u = new URL(String(rawUrl || ""), "https://aistudio.google.com");
      var p = u.pathname.replace(/\/+$/, "") || "/";
      return /^(?:\/u\/\d+)?(?:\/|\/apps|\/prompts|\/app|\/library|\/gallery|\/apikey)?$/i.test(p);
    } catch (_e) {
      return false;
    }
  }

  function getAccountSlotLabel() {
    try {
      var m = String(window.location.href || "").match(/\/u\/(\d+)/);
      if (m && m[1]) return "u" + m[1];
    } catch (_e) {}
    return "u" + state.slotIndex;
  }

  function isCollapsedThoughtPlaceholder(rawText) {
    var t = String(rawText || "").replace(/\s+/g, " ").trim();
    if (!t || t.length < 4) return true;
    var cleaned = t
      .replace(/\b(?:chevron_right|expand_more|expand_less|keyboard_arrow_down|keyboard_arrow_up|auto_awesome|psychology|lightbulb|sparkle|sparkles)\b/gi, "")
      .replace(/\s+/g, " ")
      .trim();
    if (!cleaned || cleaned.length < 4) return true;
    if (/^(?:thought|thoughts|thinking|thinking process|show thinking|hide thinking|expand to view model thoughts|model thoughts|pensou|pensamento|pensando|racioc[ií]nio|processo de pensamento|mostrar pensamento|ocultar pensamento)(?:\s+(?:for|por)\s+[\d.,]+\s*(?:s|sec|secs|second|seconds|segundo|segundos|m|min|mins|minute|minutes|minuto|minutos))?[.:\s…]*$/i.test(cleaned)) {
      return true;
    }
    return false;
  }

  function normalizeThoughtText(rawText) {
    var s = String(rawText || "").replace(/\r\n/g, "\n").trim();
    if (!s) return "";
    var lines = s.split("\n").map(function (l) { return l.trim(); }).filter(Boolean);
    var kept = [];
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      if (/^(?:chevron_right|expand_more|expand_less|keyboard_arrow_down|keyboard_arrow_up|auto_awesome|psychology|lightbulb)$/i.test(line)) {
        continue;
      }
      if (i <= 1 && isCollapsedThoughtPlaceholder(line)) {
        continue;
      }
      kept.push(line);
    }
    var joined = kept.join("\n").trim();
    if (!joined || isCollapsedThoughtPlaceholder(joined)) return "";
    return joined;
  }

  function mergeCapturedThinking(existingRaw, incomingRaw) {
    var existing = normalizeThoughtText(existingRaw);
    var incoming = normalizeThoughtText(incomingRaw);
    if (!incoming) return existing;
    if (!existing) return incoming.slice(0, MAX_THINKING_CHARS);
    if (existing === incoming) return existing;
    if (incoming.indexOf(existing) !== -1) return incoming.slice(0, MAX_THINKING_CHARS);
    if (existing.indexOf(incoming) !== -1) return existing;
    var normKey = function (str) {
      return String(str || "")
        .replace(/[`*_~#>]+/g, "")
        .replace(/\s+/g, " ")
        .trim()
        .toLowerCase();
    };
    var existingParas = existing.split(/\n{2,}/).map(function (p) { return p.trim(); }).filter(Boolean);
    var incomingParas = incoming.split(/\n{2,}/).map(function (p) { return p.trim(); }).filter(Boolean);
    var seen = {};
    for (var i = 0; i < existingParas.length; i++) seen[normKey(existingParas[i])] = true;
    var appended = existingParas.slice();
    for (var j = 0; j < incomingParas.length; j++) {
      var k = normKey(incomingParas[j]);
      if (k && !seen[k]) {
        seen[k] = true;
        appended.push(incomingParas[j]);
      }
    }
    return appended.join("\n\n").slice(0, MAX_THINKING_CHARS);
  }

  var QUOTA_EXHAUSTED_RE = /(?:daily\s+(?:quota|limit|rate\s+limit)\s+(?:reached|exceeded)|you['\u2019]?ve\s+reached\s+(?:your|the)\s+(?:daily\s+)?(?:limit|quota)|quota\s+exceeded|rate\s+limit\s+exceeded|resource_exhausted|limite\s+di[aá]rio\s+(?:atingido|excedido)|cota\s+(?:di[aá]ria\s+)?(?:atingida|excedida)|atingiu\s+o\s+limite|try\s+again\s+tomorrow|tente\s+novamente\s+amanh[aã])/i;
  var STRONG_QUOTA_BANNER_RE = /(?:you['\u2019]?ve\s+reached\s+(?:your|the)\s+(?:daily\s+)?(?:limit|quota)|voc[eê]\s+atingiu\s+o\s+limite\s+di[aá]rio|fa[cç]a\s+upgrade\s+para\s+continuar|upgrade\s+to\s+continue|daily\s+(?:quota|limit)\s+(?:reached|exceeded)|try\s+again\s+tomorrow|tente\s+novamente\s+amanh[aã])/i;
  var PERMISSION_DENIED_RE = /(?:permission\s+denied|permiss[aã]o\s+negada|unauthorized_client|caller\s+does\s+not\s+have\s+permission)/i;

  function isQuotaExcludedProse(el) {
    var cur = el;
    for (var d = 0; d < 8 && cur && cur.nodeType === 1; d++) {
      var tag = String(cur.tagName || "").toLowerCase();
      var cls = String(cur.className || "").toLowerCase();
      if (tag === "pre" || tag === "code" || tag === "textarea" || tag === "input" || tag === "ms-code-block" ||
          cls.indexOf("code-block") !== -1 || cls.indexOf("markdown") !== -1 ||
          cls.indexOf("thought") !== -1 || cls.indexOf("thinking") !== -1 ||
          cls.indexOf("terminal") !== -1 || cls.indexOf("command") !== -1) {
        return true;
      }
      cur = cur.parentElement;
    }
    return false;
  }

  function collectQuotaBannerText(rootEl) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return "";
    var parts = [];
    try {
      var nodes = rootEl.querySelectorAll("[role='alert'], mat-snack-bar-container, .mat-mdc-snack-bar-container, [class*='error' i], [class*='banner' i], [class*='quota' i], [class*='upgrade' i], [class*='canceled' i], [role='dialog']");
      for (var i = 0; i < nodes.length && parts.length < 12; i++) {
        var n = nodes[i];
        if (!n || isQuotaExcludedProse(n)) continue;
        var txt = String(n.innerText || n.textContent || "").replace(/\s+/g, " ").trim();
        if (txt.length >= 6 && txt.length <= 420) parts.push(txt);
      }
    } catch (_e) {}
    return parts.join("\n");
  }

  function detectQuotaExhaustion(text) {
    var s = String(text || "").trim();
    if (!s) return false;
    if (PERMISSION_DENIED_RE.test(s) && !STRONG_QUOTA_BANNER_RE.test(s)) return false;
    return QUOTA_EXHAUSTED_RE.test(s);
  }

  var BUILD_MODEL_SPLIT_RE = /(?:\n|\s{2,})(?:(?:Gemini\s+[0-9][^\n]{0,40}(?:\s|\n)+(?:Running\s+for|Ran\s+for|Canceled|Cancelled|Executando|Conclu[ií]do|Cancelado|Thought\s+for|Pensou\s+por|summarize_auto))|(?:Running\s+for|Ran\s+for)\s+[\d.,]+\s*(?:s|sec|secs|m|min|mins|h)\b|(?:Executando\s+h[aá]|Conclu[ií]do\s+em)\s+[\d.,]+|(?:Thought|Pensou)\s+(?:for|por)\s+[\d.,]+\s*(?:s|sec|secs|second|seconds|segundo|segundos|m|min|mins|minute|minutes|minuto|minutos)|Thinking\s+Process|Processo\s+de\s+pensamento|Model\b|Checkpoint\b|Ran\s+command\b|Edited\s+file\b|Created\s+file\b|Read\s+file\b|Analyzed\s+)/i;

  var MODEL_HEADER_ONLY_RE = /^(?:(?:Gemini\s+[0-9][^\n]{0,40}|Model|Assistant|spark|lightbulb|summarize_auto|Action\s+history|chevron_right|Hide\s+details|Show\s+details|Thought\s+for[^\n]{0,30}|Pensou\s+por[^\n]{0,30}|Running\s+for[^\n]{0,30}|Ran\s+for[^\n]{0,30}|Canceled|Cancelled)[\s\n]*)+$/i;

  function splitMergedBuildTurnText(rawText) {
    var clean = String(rawText || "").replace(/\r\n/g, "\n").trim();
    if (!clean) return null;
    var match = clean.match(BUILD_MODEL_SPLIT_RE);
    if (!match || typeof match.index !== "number" || match.index < 2) return null;
    var userPart = clean.slice(0, match.index).trim();
    var modelPart = clean.slice(match.index).trim();
    if (userPart.length < 2 || modelPart.length < 4) return null;
    if (MODEL_HEADER_ONLY_RE.test(userPart)) return null;
    return { userText: userPart, modelText: modelPart };
  }

  function getTimelineMaxSeq(tlArr) {
    if (!Array.isArray(tlArr) || tlArr.length === 0) return 0;
    var last = tlArr[tlArr.length - 1];
    return last && typeof last.seq === "number" && isFinite(last.seq) ? last.seq : tlArr.length;
  }

  function appendTimelineEvent(tlArr, kind, label, detail) {
    if (!Array.isArray(tlArr)) return;
    var cleanLabel = String(label || "").replace(/\s+/g, " ").trim().slice(0, 140);
    var cleanDetail = String(detail || "").replace(/\s+/g, " ").trim().slice(0, 260);
    if (!cleanLabel && !cleanDetail) return;
    var last = tlArr.length > 0 ? tlArr[tlArr.length - 1] : null;
    if (last && last.kind === kind && last.label === cleanLabel && last.detail === cleanDetail) return;
    var nextSeq = getTimelineMaxSeq(tlArr) + 1;
    tlArr.push({
      seq: nextSeq,
      tsMs: Date.now(),
      kind: String(kind || "EVENT").slice(0, 24),
      label: cleanLabel,
      detail: cleanDetail
    });
    if (tlArr.length > 160) tlArr.splice(0, tlArr.length - 160);
    state.vaultDirty = true;
  }

  function getConvThoughtVault(convId) {
    if (!state.thoughtVault[convId]) state.thoughtVault[convId] = {};
    return state.thoughtVault[convId];
  }

  function getConvTimelineVault(convId) {
    if (!state.timelineVault[convId]) state.timelineVault[convId] = [];
    return state.timelineVault[convId];
  }

  // ==================== 4. DOM THOUGHT & TURN HARVESTER ====================
  var THOUGHT_SELECTORS = [
    "ms-thought-chunk",
    "[class*='thought-content' i]",
    "[class*='thought-body' i]",
    "[class*='thinking-content' i]",
    "[class*='thought' i]",
    "[class*='thinking' i]",
    "[class*='reasoning' i]",
    "[class*='action-history' i]",
    "[data-testid*='thought' i]",
    "[aria-label*='thought' i]",
    "[aria-label*='thinking' i]",
    "mat-expansion-panel"
  ];

  function extractThoughtElements(rootEl) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return [];
    var out = [];
    var seen = [];
    for (var i = 0; i < THOUGHT_SELECTORS.length; i++) {
      var list;
      try { list = rootEl.querySelectorAll(THOUGHT_SELECTORS[i]); } catch (_e) { continue; }
      for (var j = 0; j < list.length; j++) {
        var el = list[j];
        if (THOUGHT_SELECTORS[i] === "mat-expansion-panel") {
          var txt = String(el.textContent || "").slice(0, 160);
          if (!/(?:thought|thinking|pensou|pensamento|racioc)/i.test(txt)) continue;
        }
        if (seen.indexOf(el) === -1) {
          seen.push(el);
          out.push(el);
        }
      }
    }
    return out;
  }

  function extractThoughtText(elements) {
    var acc = "";
    for (var i = 0; i < elements.length; i++) {
      var el = elements[i];
      var raw = String((el && (el.innerText || el.textContent)) || "");
      acc = mergeCapturedThinking(acc, raw);
    }
    return acc;
  }

  function extractToolsFromRoot(rootEl, tlArr) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return [];
    var found = [];
    var seen = {};
    var toolNodes;
    try {
      toolNodes = rootEl.querySelectorAll("[class*='tool' i], [class*='function-call' i], [class*='command' i], [data-testid*='tool' i]");
    } catch (_e) {
      return [];
    }
    for (var i = 0; i < toolNodes.length && found.length < 24; i++) {
      var txt = String(toolNodes[i].innerText || toolNodes[i].textContent || "").replace(/\s+/g, " ").trim();
      if (txt.length < 3 || txt.length > 220) continue;
      if (!seen[txt]) {
        seen[txt] = true;
        found.push(txt);
        if (tlArr) appendTimelineEvent(tlArr, "TOOL_STEP", txt.slice(0, 120), "");
      }
    }
    return found;
  }

  function extractDomTurns(doc, thoughtVault, tlVault) {
    if (!doc || !doc.querySelectorAll) return [];
    var candidateSelectors = [
      "ms-chat-turn",
      "[data-turn-role]",
      "[data-message-author-role]",
      "article[class*='turn' i]",
      "div[class*='chat-turn' i]",
      "div[class*='message-turn' i]"
    ];
    var nodes = [];
    for (var i = 0; i < candidateSelectors.length; i++) {
      var found;
      try { found = doc.querySelectorAll(candidateSelectors[i]); } catch (_e) { continue; }
      if (found && found.length > 0) {
        nodes = Array.prototype.slice.call(found);
        break;
      }
    }
    if (nodes.length === 0) {
      // AI Studio Build fallback: locate turn cards anchored by button.model-name
      try {
        var modelBtns = doc.querySelectorAll("button.model-name");
        if (modelBtns && modelBtns.length > 0) {
          var seenCards = [];
          for (var mb = 0; mb < modelBtns.length; mb++) {
            var cur = modelBtns[mb];
            var card = cur.parentElement;
            for (var depth = 0; depth < 6 && cur && cur.parentElement; depth++) {
              if (depth > 0 && /(?:turn-card|chat-turn|message-turn|turn-container)/i.test(String(cur.className || ""))) {
                card = cur;
                break;
              }
              var parent = cur.parentElement;
              var pTag = String(parent.tagName || "").toUpperCase();
              if (parent === doc.body || parent === doc.documentElement || pTag === "BODY" || pTag === "HTML" || pTag === "MAIN") {
                card = cur;
                break;
              }
              if (parent.querySelector && parent.querySelector("textarea, [contenteditable='true']")) {
                card = cur;
                break;
              }
              var subModels = parent.querySelectorAll ? parent.querySelectorAll("button.model-name").length : 0;
              if (subModels > 1) {
                card = cur;
                break;
              }
              card = cur;
              cur = parent;
            }
            var lp = card ? card.parentElement : null;
            var lpTag = lp ? String(lp.tagName || "").toUpperCase() : "";
            var lpSafe = !!(lp && lp !== doc.body && lp !== doc.documentElement && lpTag !== "BODY" && lpTag !== "HTML" && !(lp.querySelector && lp.querySelector("textarea, [contenteditable='true']")));
            if (lpSafe && lp.children && lp.children.length >= modelBtns.length && modelBtns.length > 1) {
              for (var ch = 0; ch < lp.children.length; ch++) {
                var child = lp.children[ch];
                if (seenCards.indexOf(child) === -1) {
                  seenCards.push(child);
                }
              }
              break;
            }
            if (card && seenCards.indexOf(card) === -1) seenCards.push(card);
          }
          nodes = seenCards;
        }
      } catch (_e) {}
    }
    var turns = [];
    for (var idx = 0; idx < nodes.length; idx++) {
      var el = nodes[idx];
      var attrRole = String(
        el.getAttribute("data-turn-role") ||
        el.getAttribute("data-message-author-role") ||
        el.getAttribute("role") ||
        el.className ||
        ""
      ).toLowerCase();
      var role = "model";
      if (attrRole.indexOf("user") !== -1 || attrRole.indexOf("human") !== -1 || el.querySelector("[class*='user-prompt' i], [data-turn-role='user']")) {
        role = "user";
      }
      var thoughtEls = extractThoughtElements(el);
      var domThinking = extractThoughtText(thoughtEls);
      var tools = extractToolsFromRoot(el, tlVault);
      var rawText = String(el.innerText || el.textContent || "").trim();
      if (!rawText && !domThinking) continue;

      var baseId = String(el.getAttribute("id") || el.getAttribute("data-turn-id") || ("dom_" + idx));
      var turnBannerText = collectQuotaBannerText(el);
      var quotaHit = detectQuotaExhaustion(turnBannerText) || STRONG_QUOTA_BANNER_RE.test(rawText.slice(-500));

      // AI Studio Build often merges User + Model into one card; split cleanly
      var split = splitMergedBuildTurnText(rawText);
      if (split) {
        var uId = baseId + "_u";
        var mId = baseId + "_m";
        turns.push({
          eventId: uId,
          index: turns.length,
          role: "user",
          kind: "user",
          source: "dom_split",
          text: redactSecrets(split.userText),
          thinking: "",
          tools: [],
          quotaInterrupted: false
        });
        var mergedM = mergeCapturedThinking(thoughtVault[mId] || "", domThinking);
        if (mergedM) thoughtVault[mId] = mergedM;
        turns.push({
          eventId: mId,
          index: turns.length,
          role: "model",
          kind: "model",
          source: mergedM ? "live_stream_thinking+dom" : "dom_split",
          text: redactSecrets(split.modelText),
          thinking: redactSecrets(mergedM),
          tools: tools,
          quotaInterrupted: quotaHit
        });
        continue;
      }

      var mergedT = mergeCapturedThinking(thoughtVault[baseId] || "", domThinking);
      if (mergedT) thoughtVault[baseId] = mergedT;
      turns.push({
        eventId: baseId,
        index: turns.length,
        role: role,
        kind: role,
        source: mergedT ? "live_stream_thinking+dom" : "dom",
        text: redactSecrets(rawText),
        thinking: redactSecrets(mergedT),
        tools: tools,
        quotaInterrupted: quotaHit
      });
    }
    return turns;
  }

  function harvestLiveDomThoughtsNow(force) {
    if (!state.mirrorEnabled && !force) return;
    try {
      var convId = extractConvIdFromUrl(window.location.href);
      var vault = getConvThoughtVault(convId);
      var tlVault = getConvTimelineVault(convId);
      var thoughtEls = extractThoughtElements(document.body || document.documentElement);
      var extracted = extractThoughtText(thoughtEls);
      if (extracted) {
        var targetId = state.lastActiveModelEventId || "dom_live_model";
        var prev = vault[targetId] || "";
        var merged = mergeCapturedThinking(prev, extracted);
        if (merged && merged.length > prev.length) {
          vault[targetId] = merged;
          appendTimelineEvent(tlVault, "THOUGHT_STREAM", "Thought +" + (merged.length - prev.length) + "c", merged.slice(-140));
          scheduleLiveFlush();
        }
      }
      // Immediate quota exhaustion watch (scoped strictly to UI alert/banner/dialog nodes, never chat prose)
      var quotaBanner = collectQuotaBannerText(document);
      if (quotaBanner && quotaBanner.length !== state.lastQuotaTextLen && detectQuotaExhaustion(quotaBanner)) {
        state.lastQuotaTextLen = quotaBanner.length;
        if (!state.quotaNotifiedForConv[convId]) {
          state.quotaNotifiedForConv[convId] = Date.now();
          appendTimelineEvent(tlVault, "QUOTA_EXHAUSTED", "AI Studio quota limit detected", quotaBanner.slice(-180));
          emitToNative({
            type: "quota_exhausted",
            slotIndex: state.slotIndex,
            accountSlot: getAccountSlotLabel(),
            convId: convId,
            urlPath: sanitizeUrlPath(window.location.href),
            tsMs: Date.now()
          });
          syncNow(true);
        }
      }
    } catch (_e) {}
  }

  // ==================== 5. PASSIVE NETWORK STREAM TAP & X-RAY ====================
  function scrubValueForXray(val, depth) {
    depth = depth || 0;
    if (val === null || val === undefined) return val;
    if (typeof val === "string") return "<TEXT:" + val.length + ">";
    if (typeof val === "number") return isFinite(val) && Math.abs(val) <= 10000 ? val : "<NUM>";
    if (typeof val === "boolean") return val;
    if (depth >= 4) return Array.isArray(val) ? "[<ARR:" + val.length + ">]" : "{<OBJ>}";
    if (Array.isArray(val)) {
      var sample = val.slice(0, 4).map(function (x) { return scrubValueForXray(x, depth + 1); });
      if (val.length > 4) sample.push("<+" + (val.length - 4) + ">");
      return sample;
    }
    if (typeof val === "object") {
      var out = {};
      var keys = Object.keys(val).slice(0, 16);
      for (var i = 0; i < keys.length; i++) {
        out[keys[i].slice(0, 48)] = scrubValueForXray(val[keys[i]], depth + 1);
      }
      return out;
    }
    return "<" + typeof val + ">";
  }

  function extractThinkingFromJson(obj, out, depth) {
    depth = depth || 0;
    if (!obj || depth > 9) return out;
    if (Array.isArray(obj)) {
      for (var i = 0; i < obj.length; i++) extractThinkingFromJson(obj[i], out, depth + 1);
      return out;
    }
    if (typeof obj === "object") {
      if (obj.thought === true && typeof obj.text === "string" && obj.text.trim()) {
        out.thoughts.push(obj.text);
      } else if (typeof obj.text === "string" && obj.text.trim().length > 20 && obj.role !== "user") {
        out.texts.push(obj.text);
      }
      var keys = Object.keys(obj);
      for (var k = 0; k < keys.length; k++) {
        var key = keys[k];
        var v = obj[key];
        if (v && typeof v === "object") extractThinkingFromJson(v, out, depth + 1);
      }
    }
    return out;
  }

  function isInterestingUrl(urlStr) {
    var u = String(urlStr || "").toLowerCase().split("?")[0];
    if (u.indexOf("google-analytics.com") !== -1 || u.indexOf("analytics.google.com") !== -1) return false;
    return u.indexOf("alkalimakersuite") !== -1 ||
           u.indexOf("clients6.google.com") !== -1 ||
           u.indexOf("googleapis.com") !== -1 ||
           u.indexOf("generativelanguage") !== -1 ||
           u.indexOf("generatecontent") !== -1 ||
           u.indexOf("batchexecute") !== -1 ||
           u.indexOf("aistudio.google.com") !== -1;
  }

  function recordHttpError(method, urlStr, status, rawText) {
    try {
      var snippet = redactSecrets(String(rawText || "").replace(/\s+/g, " ").trim()).slice(0, 180);
      var stCode = Number(status) || 0;
      var cleanPath = sanitizeUrlPath(urlStr);
      var nowMs = Date.now();
      state.httpErrors.push({
        method: String(method || "GET").toUpperCase(),
        path: cleanPath,
        status: stCode,
        snippet: snippet,
        tsMs: nowMs
      });
      if (state.httpErrors.length > 12) state.httpErrors.shift();
      var isAuthErr = (stCode === 401 || /unauthorized_client|permission\s+denied|permiss[aã]o\s+negada/i.test(snippet)) &&
        /(?:GenerateAccessToken|MakerSuiteService|alkalimakersuite|clients6\.google\.com)/i.test(cleanPath);
      if (isAuthErr && (nowMs - (state.lastAuthExpiredMs || 0) >= 30000)) {
        state.lastAuthExpiredMs = nowMs;
        emitToNative({
          type: "auth_expired",
          slotIndex: state.slotIndex,
          accountSlot: getAccountSlotLabel(),
          status: stCode,
          path: cleanPath,
          snippet: snippet,
          tsMs: nowMs
        });
      }
    } catch (_e) {}
  }

  function recordNetworkSample(method, urlStr, status, rawText) {
    if (!state.mirrorEnabled || !isInterestingUrl(urlStr)) return;
    var clipped = String(rawText || "").slice(0, MAX_NET_BODY_BYTES);
    var parsed = null;
    try {
      var t = clipped.trim();
      if (t.indexOf(")]}'") === 0) {
        var nl = t.indexOf("\n");
        t = nl >= 0 ? t.slice(nl + 1).trim() : t.slice(4).trim();
      }
      if (t.charAt(0) === "{" || t.charAt(0) === "[") parsed = JSON.parse(t);
    } catch (_e) {}

    if (parsed) {
      var extracted = extractThinkingFromJson(parsed, { texts: [], thoughts: [] }, 0);
      if (extracted.thoughts.length > 0) {
        var convId = extractConvIdFromUrl(window.location.href);
        var vault = getConvThoughtVault(convId);
        var targetId = state.lastActiveModelEventId || "dom_live_model";
        vault[targetId] = mergeCapturedThinking(vault[targetId] || "", extracted.thoughts.join("\n\n"));
        scheduleLiveFlush();
      }
      state.netSamples.push({
        method: method,
        path: sanitizeUrlPath(urlStr),
        status: status,
        shape: scrubValueForXray(parsed, 0)
      });
      if (state.netSamples.length > MAX_NET_SAMPLES) state.netSamples.shift();
    }
  }

  function installPassiveNetworkHooks() {
    try {
      if (typeof window.fetch === "function" && !window.__omniFetchHooked) {
        window.__omniFetchHooked = true;
        var origFetch = window.fetch;
        window.fetch = function (input, init) {
          var urlStr = typeof input === "string" ? input : (input && input.url) || "";
          var method = (init && init.method) || (input && input.method) || "GET";
          return origFetch.apply(this, arguments).then(function (resp) {
            try {
              if (resp && isInterestingUrl(urlStr)) {
                if (!resp.ok) {
                  var errClone = resp.clone();
                  errClone.text().then(function (errTxt) {
                    recordHttpError(method, urlStr, resp.status, errTxt);
                  }).catch(function () {
                    recordHttpError(method, urlStr, resp.status, "");
                  });
                } else if (state.mirrorEnabled) {
                  var clone = resp.clone();
                  clone.text().then(function (txt) {
                    recordNetworkSample(method, urlStr, resp.status, txt);
                  }).catch(function () {});
                }
              }
            } catch (_e) {}
            return resp;
          });
        };
      }
      if (typeof window.XMLHttpRequest === "function" && !window.__omniXhrHooked) {
        window.__omniXhrHooked = true;
        var origOpen = window.XMLHttpRequest.prototype.open;
        var origSend = window.XMLHttpRequest.prototype.send;
        window.XMLHttpRequest.prototype.open = function (method, url) {
          try {
            this.__omniMethod = String(method || "GET");
            this.__omniUrl = String(url || "");
          } catch (_e) {}
          return origOpen.apply(this, arguments);
        };
        window.XMLHttpRequest.prototype.send = function () {
          try {
            if (!this.__omniErrBound) {
              this.__omniErrBound = true;
              this.addEventListener("loadend", function () {
                try {
                  var u = this.__omniUrl || this.responseURL || "";
                  if (this.status >= 400 && isInterestingUrl(u)) {
                    var bodyTxt = "";
                    try {
                      if (!this.responseType || this.responseType === "text") {
                        bodyTxt = String(this.responseText || "");
                      }
                    } catch (_e2) {}
                    recordHttpError(this.__omniMethod || "XHR", u, this.status, bodyTxt);
                  }
                } catch (_e3) {}
              });
            }
          } catch (_e) {}
          return origSend.apply(this, arguments);
        };
      }
    } catch (_e) {}
  }

  function buildXrayReport() {
    var convId = extractConvIdFromUrl(window.location.href);
    var vault = getConvThoughtVault(convId);
    var thoughtKeys = Object.keys(vault);
    var totalThoughtChars = 0;
    for (var i = 0; i < thoughtKeys.length; i++) totalThoughtChars += (vault[thoughtKeys[i]] || "").length;
    var domNodes = [];
    try {
      var els = document.querySelectorAll("ms-chat-turn, ms-thought-chunk, textarea, [data-turn-role], [class*='thought' i]");
      for (var j = 0; j < els.length && domNodes.length < 48; j++) {
        domNodes.push({
          tag: els[j].tagName.toLowerCase(),
          cls: String(els[j].className || "").slice(0, 60),
          len: String(els[j].textContent || "").length
        });
      }
    } catch (_e) {}
    var report = {
      schemaVersion: 2,
      capturedBy: "omniagent-quad/2.3.36",
      slotIndex: state.slotIndex,
      accountSlot: getAccountSlotLabel(),
      urlPath: sanitizeUrlPath(window.location.href),
      convId: convId,
      viewport: {
        targetWidth: state.vpWidth,
        targetScale: state.vpScale,
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
        dpr: window.devicePixelRatio || 1
      },
      thoughtVaultKeys: thoughtKeys.length,
      thoughtVaultChars: totalThoughtChars,
      netSampleCount: state.netSamples.length,
      netSamples: state.netSamples.slice(-8),
      domNodes: domNodes,
      capturedAtUtc: new Date().toISOString()
    };
    var json = JSON.stringify(report);
    if (json.length > MAX_XRAY_JSON_BYTES) {
      report.netSamples = report.netSamples.slice(-3);
      report.domNodes = report.domNodes.slice(0, 20);
    }
    return report;
  }

  // ==================== 6. NATIVE WEBMESSAGEPORT IPC ====================
  function emitToNative(obj) {
    try {
      var raw = JSON.stringify(obj);
      if (state.nativePort) {
        state.nativePort.postMessage(raw);
      } else {
        state.outbox.push(raw);
        if (state.outbox.length > 32) state.outbox.shift();
      }
    } catch (_e) {}
  }

  function flushOutbox() {
    if (!state.nativePort) return;
    while (state.outbox.length > 0) {
      var raw = state.outbox.shift();
      try { state.nativePort.postMessage(raw); } catch (_e) { break; }
    }
  }

  function sendPromptInPage(promptText) {
    try {
      var t = String(promptText || ".");
      var el = document.querySelector('textarea[aria-label],textarea,div[contenteditable="true"][role="textbox"],div[contenteditable="true"]');
      if (!el) return "no-input";
      el.focus();
      if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
        var d = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value") ||
                Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
        if (d && d.set) d.set.call(el, t);
        else el.value = t;
        el.dispatchEvent(new Event("input", { bubbles: true }));
      } else {
        el.textContent = t;
        el.dispatchEvent(new InputEvent("input", { bubbles: true, data: t }));
      }
      setTimeout(function () {
        var btn = document.querySelector('button[aria-label*="Run"],button[aria-label*="Send"],button[aria-label*="Enviar"],button[type="submit"]');
        if (btn && !btn.disabled) btn.click();
        else el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", ctrlKey: true, bubbles: true }));
      }, 120);
      return "sent";
    } catch (_e) {
      return "err";
    }
  }
  window.__omniSendPrompt = sendPromptInPage;

__OMNI_RPC_CONTROLS__


  function syncNow(forceAll) {
    if (!state.mirrorEnabled && !forceAll) return;
    try {
      var href = String(window.location.href || "");
      if (!forceAll && isGalleryOrIndexPage(href)) return;
      var convId = extractConvIdFromUrl(href);
      var vault = getConvThoughtVault(convId);
      var tlVault = getConvTimelineVault(convId);
      var turns = extractDomTurns(document, vault, tlVault);
      for (var i = turns.length - 1; i >= 0; i--) {
        if (turns[i].role === "model") {
          state.lastActiveModelEventId = turns[i].eventId;
          break;
        }
      }
      var tlSeq = getTimelineMaxSeq(tlVault);
      var tailStart = Math.max(0, turns.length - 4);
      var fpParts = [convId, String(turns.length), String(tlSeq)];
      for (var k = tailStart; k < turns.length; k++) {
        var tk = turns[k];
        var txtStr = String((tk && tk.text) || "");
        var thkStr = String((tk && tk.thinking) || "");
        fpParts.push(
          tk.eventId + ":" + txtStr.length + ":" + thkStr.length + ":" + (tk.quotaInterrupted ? 1 : 0) +
          ":" + txtStr.slice(-48).replace(/\s+/g, " ") + ":" + thkStr.slice(-48).replace(/\s+/g, " ")
        );
      }
      var fp = fpParts.join("|");
      if (!forceAll && fp === state.lastFingerprint) {
        state.vaultDirty = false;
        return;
      }
      state.lastFingerprint = fp;
      state.vaultDirty = false;
      state.lastSyncAtMs = Date.now();

      if (turns.length > 0) {
        emitToNative({
          type: "sync_turns",
          slotIndex: state.slotIndex,
          accountSlot: getAccountSlotLabel(),
          convId: convId,
          title: redactSecrets(document.title || "AI Studio Chat").slice(0, 120),
          urlPath: sanitizeUrlPath(href),
          turns: turns,
          timeline: tlVault.slice(-80),
          tsMs: Date.now()
        });
      }
      if (!state.xrayAutoSent && (turns.length > 0 || state.netSamples.length > 0)) {
        state.xrayAutoSent = true;
        emitToNative({
          type: "xray_report",
          slotIndex: state.slotIndex,
          accountSlot: getAccountSlotLabel(),
          report: buildXrayReport(),
          tsMs: Date.now()
        });
      }
    } catch (_e) {}
  }

  window.__omniForceSync = function (forceAll) {
    harvestLiveDomThoughtsNow(Boolean(forceAll));
    syncNow(Boolean(forceAll));
    return "ok";
  };

  window.__omniRequestXray = function () {
    harvestLiveDomThoughtsNow(true);
    emitToNative({
      type: "xray_report",
      slotIndex: state.slotIndex,
      accountSlot: getAccountSlotLabel(),
      report: buildXrayReport(),
      tsMs: Date.now()
    });
    return "ok";
  };

  window.__omniSetMirrorEnabled = function (enabled) {
    state.mirrorEnabled = Boolean(enabled);
    return state.mirrorEnabled ? "on" : "off";
  };

  function scheduleLiveHarvest() {
    if (!state.mirrorEnabled) return;
    if (state.harvestTimer) {
      state.harvestPending = true;
      return;
    }
    harvestLiveDomThoughtsNow();
    state.harvestTimer = setTimeout(function () {
      state.harvestTimer = null;
      if (state.harvestPending) {
        state.harvestPending = false;
        harvestLiveDomThoughtsNow();
      }
    }, LIVE_HARVEST_MS);
  }

  function scheduleLiveFlush() {
    if (!state.mirrorEnabled || state.liveFlushTimer) return;
    state.liveFlushTimer = setTimeout(function () {
      state.liveFlushTimer = null;
      syncNow(false);
    }, LIVE_FLUSH_MAX_MS);
  }

  function scheduleDebouncedSync() {
    if (!state.mirrorEnabled) return;
    if (state.syncTimer) clearTimeout(state.syncTimer);
    state.syncTimer = setTimeout(function () {
      state.syncTimer = null;
      syncNow(false);
    }, DEBOUNCE_MS);
  }

  window.addEventListener("message", function (ev) {
    try {
      if (ev && ev.data === "__OMNI_PORT_INIT__" && ev.ports && ev.ports[0]) {
        state.nativePort = ev.ports[0];
        state.nativePort.onmessage = function (msgEv) {
          try {
            var cmd = JSON.parse(String(msgEv.data || "{}"));
            if (cmd.cmd === "force_sync") window.__omniForceSync(true);
            else if (cmd.cmd === "request_xray") window.__omniRequestXray();
            else if (cmd.cmd === "send_prompt") sendPromptInPage(cmd.prompt || ".");
            else if (cmd.cmd === "set_viewport") applyViewport(cmd.width, cmd.scale, true);
            else if (cmd.cmd === "set_mirror") window.__omniSetMirrorEnabled(cmd.enabled);
            else if (cmd.cmd === "inspect_dom") handleTileRpc(cmd.requestId, "inspect_dom", cmd.args || {});
            else if (cmd.cmd === "new_chat") handleTileRpc(cmd.requestId, "new_chat", cmd.args || {});
            else if (cmd.cmd === "set_mode") handleTileRpc(cmd.requestId, "set_mode", cmd.args || {});
            else if (cmd.cmd === "set_model") handleTileRpc(cmd.requestId, "set_model", cmd.args || {});
          } catch (_e) {}
        };
        emitToNative({
          type: "hello",
          slotIndex: state.slotIndex,
          accountSlot: getAccountSlotLabel(),
          urlPath: sanitizeUrlPath(window.location.href),
          convId: extractConvIdFromUrl(window.location.href),
          tsMs: Date.now()
        });
        flushOutbox();
      }
    } catch (_e) {}
  });

  function ensureDomObserverAttached() {
    if (typeof MutationObserver === "undefined") return;
    var root = document.body || document.documentElement;
    if (!root) return;
    if (state.domObserver && state.observedBody === root) return;
    try {
      if (state.domObserver) state.domObserver.disconnect();
    } catch (_e) {}
    try {
      var obs = new MutationObserver(function (mutations) {
        if (!state.mirrorEnabled) return;
        // Preserve thought nodes right before AI Studio collapses/removes them
        var convId = extractConvIdFromUrl(window.location.href);
        var vault = getConvThoughtVault(convId);
        var targetId = state.lastActiveModelEventId || "dom_live_model";
        for (var i = 0; i < mutations.length; i++) {
          var removed = mutations[i].removedNodes;
          if (removed && removed.length > 0) {
            for (var j = 0; j < removed.length; j++) {
              var rn = removed[j];
              if (rn && rn.nodeType === 1) {
                var cls = String(rn.className || "").toLowerCase();
                var tag = String(rn.tagName || "").toLowerCase();
                if (tag.indexOf("thought") !== -1 || cls.indexOf("thought") !== -1 || cls.indexOf("thinking") !== -1) {
                  var txt = String(rn.innerText || rn.textContent || "");
                  var merged = mergeCapturedThinking(vault[targetId] || "", txt);
                  if (merged) {
                    vault[targetId] = merged;
                    state.vaultDirty = true;
                  }
                }
              }
            }
          }
        }
        state.vaultDirty = true;
        scheduleLiveHarvest();
        scheduleLiveFlush();
        scheduleDebouncedSync();
      });
      obs.observe(root, { childList: true, subtree: true, characterData: true });
      state.domObserver = obs;
      state.observedBody = root;
    } catch (_e) {}
  }

  function startDomObserver() {
    if (typeof MutationObserver === "undefined") return;
    var root = document.body || document.documentElement;
    if (!root) {
      setTimeout(startDomObserver, 400);
      return;
    }
    ensureDomObserverAttached();

    // Anti-stall 1.5s watchdog: self-heals MutationObserver, detects SPA navigation, harvests live thoughts & flushes dirty turns
    setInterval(function () {
      ensureDomObserverAttached();
      var cur = String(window.location.href || "");
      if (cur !== state.lastUrl) {
        state.lastUrl = cur;
        state.lastFingerprint = "";
        state.xrayAutoSent = false;
        state.vaultDirty = true;
        applyViewport(state.vpWidth, state.vpScale, true);
        if (state.mirrorEnabled) {
          harvestLiveDomThoughtsNow();
          scheduleDebouncedSync();
        }
        return;
      }
      if (state.mirrorEnabled) {
        harvestLiveDomThoughtsNow();
        if (state.nativePort && state.outbox && state.outbox.length > 0) {
          flushOutbox();
        }
        var sinceLastSync = Date.now() - (state.lastSyncAtMs || 0);
        if (state.vaultDirty && sinceLastSync >= 2000) {
          syncNow(false);
        }
      }
    }, 1500);
  }

  installVisibilityShield();
  installViewportWatcher();
  installPassiveNetworkHooks();
  startDomObserver();
  return "bootstrapped";
})();
""";
}
