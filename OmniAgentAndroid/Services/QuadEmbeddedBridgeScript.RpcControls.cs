namespace OmniAgentAndroid.Services;

public static partial class QuadEmbeddedBridgeScript {
    /// <summary>
    /// Read-only DOM inspector, busy-guarded New Chat automation, dynamic Max/Plan/Default mode switcher,
    /// and Settings model picker injected into <see cref="CoreSensorJs"/>.
    /// </summary>
    internal const string RpcControlsJs = """
  // ==================== 6B. CHAT CONTROLS DOM INSPECTOR & BUSY-GUARDED NEW CHAT ====================
  var MAX_INSPECT_JSON_BYTES = 16000;

  function isElementVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    try {
      if (el.hidden) return false;
      if (typeof window.getComputedStyle === "function") {
        var cs = window.getComputedStyle(el);
        if (cs) {
          if (cs.display === "none" || cs.visibility === "hidden") return false;
          var op = parseFloat(cs.opacity);
          if (!isNaN(op) && op <= 0.01) return false;
        }
      }
      if (typeof el.getBoundingClientRect === "function") {
        var r = el.getBoundingClientRect();
        if (r && (r.width <= 0 || r.height <= 0)) {
          var disp = "";
          try { disp = (typeof window.getComputedStyle === "function" && window.getComputedStyle(el) && window.getComputedStyle(el).display) || ""; } catch (_e2) {}
          if (disp === "contents" && el.firstElementChild && typeof el.firstElementChild.getBoundingClientRect === "function") {
            var cr = el.firstElementChild.getBoundingClientRect();
            if (!cr || cr.width <= 0 || cr.height <= 0) return false;
          } else {
            return false;
          }
        }
      }
    } catch (_e) {}
    return true;
  }

  function queryAllDeep(root, selector) {
    var results = [];
    var seen = [];
    function walk(node, depth) {
      if (!node || depth > 5) return;
      try {
        if (typeof node.querySelectorAll === "function") {
          var found = node.querySelectorAll(selector);
          for (var i = 0; i < found.length; i++) {
            if (seen.indexOf(found[i]) === -1) {
              seen.push(found[i]);
              results.push(found[i]);
            }
          }
          var all = node.querySelectorAll("*");
          for (var j = 0; j < all.length && j < 400; j++) {
            if (all[j] && all[j].shadowRoot) {
              walk(all[j].shadowRoot, depth + 1);
            }
          }
        }
      } catch (_e) {}
    }
    walk(root || document, 0);
    return results;
  }

  function triggerAngularClick(el) {
    if (!el) return;
    var target = el;
    try {
      if (String(el.tagName || "").toLowerCase() === "mat-select" && typeof el.querySelector === "function") {
        var trig = el.querySelector(".mat-mdc-select-trigger, .mat-select-trigger");
        if (trig) target = trig;
      }
    } catch (_e) {}
    try { if (typeof target.focus === "function") target.focus(); } catch (_e) {}
    try {
      if (typeof PointerEvent === "function") {
        target.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, cancelable: true, isPrimary: true, button: 0 }));
      }
    } catch (_e) {}
    try {
      if (typeof MouseEvent === "function") {
        target.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, button: 0 }));
        target.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, button: 0 }));
      }
    } catch (_e) {}
    try { target.click(); } catch (_e) {}
    if (target !== el) {
      try { el.click(); } catch (_e) {}
    }
  }

  function isButtonDisabled(el) {
    if (!el || el.nodeType !== 1) return true;
    try {
      if (el.disabled === true) return true;
      var ad = String(el.getAttribute && el.getAttribute("aria-disabled") || "").toLowerCase();
      if (ad === "true") return true;
      if (typeof el.hasAttribute === "function" && el.hasAttribute("disabled")) return true;
      var cls = String(el.className || "").toLowerCase();
      if (cls.indexOf("mat-mdc-button-disabled") !== -1 || cls.indexOf("mat-button-disabled") !== -1 || /(?:^|\s)disabled(?:\s|$)/.test(cls)) {
        return true;
      }
      if (typeof window.getComputedStyle === "function") {
        var cs = window.getComputedStyle(el);
        if (cs && cs.pointerEvents === "none") return true;
      }
    } catch (_e) {}
    return false;
  }

  function extractIconName(el) {
    try {
      if (!el || typeof el.querySelector !== "function") return "";
      var ic = el.querySelector("mat-icon, .material-symbols-outlined, .material-symbols-rounded, .material-icons, .google-symbols");
      if (ic) return String(ic.textContent || "").trim().toLowerCase().slice(0, 40);
    } catch (_e) {}
    return "";
  }

  function describeControl(el) {
    var rect = { x: 0, y: 0, w: 0, h: 0 };
    try {
      if (typeof el.getBoundingClientRect === "function") {
        var r = el.getBoundingClientRect();
        rect = {
          x: Math.round(r.left || 0),
          y: Math.round(r.top || 0),
          w: Math.round(r.width || 0),
          h: Math.round(r.height || 0)
        };
      }
    } catch (_e) {}
    var aria = "";
    var title = "";
    var testId = "";
    var role = "";
    try {
      aria = redactSecrets(String(el.getAttribute && el.getAttribute("aria-label") || "")).trim().slice(0, 80);
      title = redactSecrets(String(
        (el.getAttribute && (el.getAttribute("title") || el.getAttribute("mattooltip") || el.getAttribute("data-tooltip"))) || ""
      )).trim().slice(0, 80);
      testId = String(
        (el.getAttribute && (el.getAttribute("data-testid") || el.getAttribute("data-test-id"))) || ""
      ).trim().slice(0, 60);
      role = String((el.getAttribute && el.getAttribute("role")) || "").trim().slice(0, 32);
    } catch (_e) {}
    var rawText = "";
    try { rawText = String(el.innerText || el.textContent || ""); } catch (_e) {}
    var text = redactSecrets(rawText.replace(/\s+/g, " ").trim()).slice(0, 80);
    return {
      tag: String(el.tagName || "").toLowerCase(),
      ariaLabel: aria,
      title: title,
      dataTestId: testId,
      role: role,
      icon: extractIconName(el),
      text: text,
      cls: String(el.className || "").slice(0, 72),
      disabled: isButtonDisabled(el),
      visible: isElementVisible(el),
      rect: rect
    };
  }

  function findPromptInputEl() {
    try {
      return document.querySelector('textarea[aria-label],textarea,div[contenteditable="true"][role="textbox"],div[contenteditable="true"]');
    } catch (_e) {
      return null;
    }
  }

  function isInsideOverlay(el) {
    try {
      var cur = el;
      while (cur && cur.nodeType === 1) {
        var role = String((cur.getAttribute && cur.getAttribute("role")) || "").toLowerCase();
        var cls = String(cur.className || "").toLowerCase();
        if (role === "menu" || role === "listbox" || role === "dialog" ||
            cls.indexOf("cdk-overlay") !== -1 || cls.indexOf("mat-mdc-menu") !== -1 || cls.indexOf("mat-menu-panel") !== -1) {
          return true;
        }
        cur = cur.parentElement;
      }
    } catch (_e) {}
    return false;
  }

  function isInsidePromptComposer(el) {
    if (!el || el.nodeType !== 1) return false;
    var info = describeControl(el);
    var combined = (info.ariaLabel + " " + info.title + " " + info.dataTestId + " " + info.text).toLowerCase();
    if (/(attach|upload|insert\s+file|add\s+file|add\s+media|add\s+image|google\s+drive|anexar|carregar|arquivo|m[ií]dia)/.test(combined)) {
      return true;
    }
    var cur = el;
    for (var depth = 0; depth < 7 && cur && cur.nodeType === 1; depth++) {
      var cls = String(cur.className || "").toLowerCase();
      var tag = String(cur.tagName || "").toLowerCase();
      if (tag === "form" || cls.indexOf("prompt-input") !== -1 || cls.indexOf("composer") !== -1 ||
          cls.indexOf("chat-input") !== -1 || cls.indexOf("input-wrapper") !== -1 || cls.indexOf("prompt-box") !== -1 ||
          tag.indexOf("prompt-input") !== -1 || tag.indexOf("composer") !== -1) {
        return true;
      }
      cur = cur.parentElement;
    }
    var inputEl = findPromptInputEl();
    if (inputEl) {
      try {
        var anc = el.parentElement;
        for (var d = 0; d < 6 && anc && anc.nodeType === 1; d++) {
          if (typeof anc.contains === "function" && anc.contains(inputEl)) {
            if (typeof anc.getBoundingClientRect === "function") {
              var ar = anc.getBoundingClientRect();
              if (ar && ar.height > 0 && ar.height <= 300) return true;
            } else {
              return true;
            }
          }
          anc = anc.parentElement;
        }
        if (typeof el.getBoundingClientRect === "function" && typeof inputEl.getBoundingClientRect === "function") {
          var er = el.getBoundingClientRect();
          var ir = inputEl.getBoundingClientRect();
          if (ir && ir.height > 0 && er && er.top >= ir.top - 28 && er.top <= ir.bottom + 140) {
            return true;
          }
        }
      } catch (_e) {}
    }
    return false;
  }

  function findGeminiHeaderRect() {
    try {
      var vw = window.innerWidth || 1000;
      var vh = window.innerHeight || 900;
      var nodes = document.querySelectorAll("h1, h2, h3, span, div, header");
      for (var i = 0; i < nodes.length && i < 400; i++) {
        var n = nodes[i];
        if (!isElementVisible(n) || isInsideOverlay(n)) continue;
        var txt = String(n.textContent || "").replace(/\s+/g, " ").trim();
        if (txt !== "Gemini" && txt !== "Assistant" && txt !== "Chat") continue;
        if (typeof n.getBoundingClientRect === "function") {
          var r = n.getBoundingClientRect();
          if (r && r.width > 0 && r.height > 0 && r.height <= 64 && r.left < vw * 0.55 && r.top >= 16 && r.top <= vh * 0.40) {
            return r;
          }
        }
      }
    } catch (_e) {}
    return null;
  }

  function detectChatBusyState(plusBtnEl) {
    var signals = [];
    try {
      var btns = document.querySelectorAll("button, [role='button']");
      for (var i = 0; i < btns.length; i++) {
        var b = btns[i];
        if (!isElementVisible(b) || isInsideOverlay(b)) continue;
        var info = describeControl(b);
        if (info.disabled) continue;
        var label = (info.ariaLabel + " " + info.title + " " + info.text).trim();
        var isStopLabel = /\b(stop(\s+(generating|response|run|generation))?|cancel(\s+(run|generation|response))?|abort|parar(\s+gera[cç][aã]o)?|interromper)\b/i.test(label);
        var isStopIcon = /^(stop|stop_circle|cancel_presentation|square)$/.test(info.icon);
        var inComp = isInsidePromptComposer(b);
        var isBuildSendStopSvg = false;
        if (inComp && !info.disabled && !info.icon && !info.text && String(b.className || "").toLowerCase().indexOf("send-button") !== -1) {
          var inp = findPromptInputEl();
          var inpTxt = inp ? String((inp.value !== undefined ? inp.value : inp.textContent) || "").trim() : "";
          if (!inpTxt) isBuildSendStopSvg = true;
        }
        if (isStopLabel || (isStopIcon && inComp) || isBuildSendStopSvg) {
          signals.push("stop_button:" + (isBuildSendStopSvg ? "send_stop_svg" : (info.ariaLabel || info.icon || info.text).slice(0, 40)));
          break;
        }
      }
      if (signals.length === 0) {
        var vwRun = window.innerWidth || 1000;
        var runRe = /^(?:running\s+for\s+\d+|executando\s+h[aá]\s+\d+|thinking\.{2,3}|pensando\.{2,3})/i;
        var runNodes = document.querySelectorAll("[class*='status' i], [class*='running' i], [class*='timer' i], [class*='duration' i], span, div");
        for (var rIdx = 0; rIdx < runNodes.length && rIdx < 500; rIdx++) {
          var rn = runNodes[rIdx];
          if (!isElementVisible(rn) || isInsideOverlay(rn) || isInsideProseOrCode(rn)) continue;
          if (rn.children && rn.children.length > 2) continue;
          var rTxt = String(rn.innerText || rn.textContent || "").replace(/\s+/g, " ").trim();
          if (rTxt.length < 8 || rTxt.length > 64) continue;
          if (!runRe.test(rTxt)) continue;
          if (typeof rn.getBoundingClientRect === "function") {
            var rRect = rn.getBoundingClientRect();
            if (vwRun >= 600 && rRect && rRect.left > vwRun * 0.65) continue;
          }
          signals.push("running_timer:" + rTxt.slice(0, 40));
          break;
        }
      }
      var busyNodes = document.querySelectorAll("[aria-busy='true'], mat-progress-bar, mat-spinner, [role='progressbar'], [class*='streaming' i], [class*='generating' i]");
      for (var j = 0; j < busyNodes.length; j++) {
        var bn = busyNodes[j];
        if (!isElementVisible(bn) || isInsideOverlay(bn)) continue;
        var vw = window.innerWidth || 1000;
        var inRightPreview = false;
        if (typeof bn.getBoundingClientRect === "function") {
          var br = bn.getBoundingClientRect();
          if (vw >= 600 && br && br.left > vw * 0.65) inRightPreview = true;
        }
        if (!inRightPreview) {
          signals.push("progress:" + String(bn.tagName || "").toLowerCase());
          break;
        }
      }
      if (plusBtnEl && isButtonDisabled(plusBtnEl)) {
        signals.push("plus_button_disabled");
      }
    } catch (_e) {}
    return {
      isBusy: signals.length > 0,
      reason: signals.length > 0 ? signals[0] : "",
      signals: signals
    };
  }

  function isInsideChatTurnNode(el) {
    var cur = el;
    for (var d = 0; d < 8 && cur && cur.nodeType === 1; d++) {
      var tag = String(cur.tagName || "").toLowerCase();
      var cls = String(cur.className || "").toLowerCase();
      if (tag === "ms-chat-turn" || (cur.getAttribute && (cur.getAttribute("data-turn-role") || cur.getAttribute("data-message-author-role"))) ||
          cls.indexOf("chat-turn") !== -1 || cls.indexOf("message-turn") !== -1 || cls.indexOf("turn-card") !== -1) {
        return true;
      }
      cur = cur.parentElement;
    }
    return false;
  }

  function findChatHeaderPlusButton() {
    var vw = window.innerWidth || 1000;
    var vh = window.innerHeight || 900;
    var geminiRect = findGeminiHeaderRect();
    var btns = queryAllDeep(document, "button, [role='button'], a[href], [tabindex='0']");
    var best = null;
    var bestScore = -999;
    var candidates = [];
    var excludeAppBarRe = /\b(share|publish|remix|preview|visibility|settings|configura[cç][oõ]es|publicar|compartilhar|back|voltar|close|fechar|sign\s*in|account|profile|menu|more\s*options|code|fullscreen|refresh|reload|sync|device|bug|feedback|copy|download|edit|draw|suggestions|lightbulb|thumb_up|thumb_down|details|thought|thinking|skip\s+to\s+main)\b/i;
    var excludeClsRe = /(model-name|toggle-btn|details-toggle-button|header-trigger|edit-tool-button|github-sync-button|suggestions-trigger|close-suggestions-button|mode-selector-button|send-button|suggestion-card|\bchip\b)/i;
    var newChatLabelRe = /(new\s*chat|novo\s*chat|nova\s*conversa|chat\s*history|hist[oó]rico\s+de\s+chat|chat\s*sessions|switch\s*chat|threads|conversations|start\s*(a\s*)?new\s*chat|reset\s*chat|clear\s*chat|reiniciar\s*chat|limpar\s*chat)/i;

    for (var i = 0; i < btns.length; i++) {
      var b = btns[i];
      if (!isElementVisible(b) || isInsideOverlay(b)) continue;
      if (isInsidePromptComposer(b) || isInsideChatTurnNode(b)) continue;
      var info = describeControl(b);
      if (excludeClsRe.test(info.cls)) continue;
      if (info.rect && info.rect.y > Math.min(280, vh * 0.42)) continue;
      if (/^design:/i.test(info.ariaLabel)) continue;
      var label = (info.ariaLabel + " " + info.title + " " + info.dataTestId + " " + info.text + " " + info.icon).trim();
      var hasNewChatLabel = newChatLabelRe.test(label);
      if (excludeAppBarRe.test(label) && !hasNewChatLabel) continue;

      var hasPlusGlyph = (
        info.icon === "add" || info.icon === "add_comment" || info.icon === "chat_add_on" ||
        info.icon === "edit_square" || info.icon === "maps_ugc" || info.icon === "playlist_add" ||
        info.icon === "note_add" || info.icon === "add_circle" || info.icon === "add_circle_outline" ||
        info.icon === "add_box" || info.icon === "history" || info.icon === "forum" ||
        info.icon === "restart_alt" || info.icon === "delete_sweep" || info.icon === "chat_bubble" ||
        info.text === "+" || info.text === "\uFF0B" || info.text === "add"
      );
      if (!hasPlusGlyph && !info.text && b.querySelector && b.querySelector("svg") && info.rect.w > 0 && info.rect.w <= 56 && info.rect.h <= 56) {
        if (/(add|plus|new|chat|novo|history|reset|clear)/i.test(label)) hasPlusGlyph = true;
      }
      if (!hasPlusGlyph && !hasNewChatLabel) continue;

      var score = 0;
      if (hasNewChatLabel) score += 110;
      if (hasPlusGlyph) score += 55;

      if (geminiRect) {
        var dy = Math.abs(info.rect.y - geminiRect.top);
        if (dy <= 48 && info.rect.x >= geminiRect.left && info.rect.x <= vw * 0.65) {
          score += 45;
          if (!info.text && b.querySelector && b.querySelector("svg")) score += 25;
        }
      } else if (info.rect.y >= 24 && info.rect.y <= Math.min(280, vh * 0.35) && info.rect.x <= vw * 0.65) {
        score += 25;
      }

      if (vw >= 600 && info.rect.x > vw * 0.65) score -= 120;

      if (score >= 40) {
        candidates.push({ score: score, info: info });
      }
      if (score > bestScore) {
        bestScore = score;
        best = { el: b, info: info, score: score };
      }
    }
    candidates.sort(function (a, b) { return b.score - a.score; });
    if (!best || bestScore < 45) {
      return { el: null, info: null, score: 0, candidates: candidates.slice(0, 8) };
    }
    return { el: best.el, info: best.info, score: best.score, candidates: candidates.slice(0, 8) };
  }

  function collectOpenOverlayMenuItems() {
    var out = [];
    var seen = [];
    try {
      var containers = document.querySelectorAll(".cdk-overlay-pane, [role='menu'], [role='listbox'], .mat-mdc-menu-panel, .mat-menu-panel, [role='dialog']");
      for (var c = 0; c < containers.length; c++) {
        var cont = containers[c];
        if (!isElementVisible(cont)) continue;
        var items = cont.querySelectorAll("button, [role='menuitem'], [role='option'], a[href], li, [tabindex='0']");
        for (var i = 0; i < items.length && out.length < 40; i++) {
          var it = items[i];
          if (!isElementVisible(it)) continue;
          if (seen.indexOf(it) !== -1) continue;
          seen.push(it);
          var info = describeControl(it);
          if (!info.text && !info.ariaLabel && !info.icon) continue;
          out.push({ el: it, info: info });
        }
      }
    } catch (_e) {}
    return out;
  }

  function findNewChatMenuItem(items) {
    var strongRe = /^(?:\+?\s*)?(?:new\s+chat|start\s+(?:a\s+)?new\s+chat|create\s+(?:a\s+)?new\s+chat|novo\s+chat|iniciar\s+(?:um\s+)?novo\s+chat|nova\s+conversa|criar\s+novo\s+chat)$/i;
    var looseRe = /(?:new\s+chat|novo\s+chat|nova\s+conversa|start\s+new\s+chat|create\s+new\s+chat)/i;
    var bestLoose = null;
    var bestIcon = null;
    for (var i = 0; i < items.length; i++) {
      var item = items[i];
      var info = item.info;
      var txt = (info.text || "").replace(/^add\s+/i, "").trim();
      var aria = (info.ariaLabel || "").trim();
      var title = (info.title || "").trim();
      if (strongRe.test(txt) || strongRe.test(aria) || strongRe.test(title)) {
        return item;
      }
      if (!bestLoose && (looseRe.test(txt) || looseRe.test(aria) || looseRe.test(title))) {
        bestLoose = item;
      }
      if (!bestIcon && (info.icon === "add" || info.icon === "add_comment" || info.icon === "chat_add_on" || info.icon === "edit_square") && txt.length <= 28) {
        bestIcon = item;
      }
    }
    return bestLoose || bestIcon;
  }

  function sendEscapeKey() {
    try {
      var ev = new KeyboardEvent("keydown", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true, cancelable: true });
      if (document.activeElement) document.activeElement.dispatchEvent(ev);
      document.dispatchEvent(ev);
    } catch (_e) {}
  }

  function countDomTurns() {
    try {
      var classic = document.querySelectorAll("ms-chat-turn, [data-turn-role], [class*='chat-turn' i]").length;
      if (classic > 0) return classic;
      return document.querySelectorAll("button.model-name").length;
    } catch (_e) {
      return 0;
    }
  }

  function isInsideProseOrCode(el) {
    var cur = el;
    for (var d = 0; d < 8 && cur && cur.nodeType === 1; d++) {
      var tag = String(cur.tagName || "").toLowerCase();
      var cls = String(cur.className || "").toLowerCase();
      if (tag === "pre" || tag === "code" || tag === "textarea" || tag === "input" || tag === "ms-code-block" ||
          cls.indexOf("code-block") !== -1 || cls.indexOf("terminal") !== -1 || cls.indexOf("command") !== -1 ||
          cls.indexOf("tool-call") !== -1 || cls.indexOf("tool-output") !== -1 || cls.indexOf("markdown") !== -1 ||
          cls.indexOf("thought") !== -1 || cls.indexOf("thinking") !== -1 || cls.indexOf("action-history") !== -1) {
        return true;
      }
      cur = cur.parentElement;
    }
    return false;
  }

  function isInsideRawCodeInput(el) {
    var cur = el;
    for (var d = 0; d < 6 && cur && cur.nodeType === 1; d++) {
      var tag = String(cur.tagName || "").toLowerCase();
      if (tag === "pre" || tag === "code" || tag === "textarea" || tag === "input") return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function collectVisibleErrors() {
    var out = [];
    var seen = {};
    var errRe = /(permission\s+denied|permiss[aã]o\s+negada|canceled|cancelled|error|failed|denied|quota|limit|forbidden|unauthorized|erro|falhou|negada|cancelad)/i;
    var strictErrRe = /^(?:erro?r?\s*:|permission\s+denied|permiss[aã]o\s+negada|you['\u2019]?ve\s+reached|voc[eê]\s+atingiu|the\s+task\s+was\s+canceled|a\s+tarefa\s+foi\s+cancelada|something\s+went\s+wrong|an\s+internal\s+error|failed\s+to\s+generate|rate\s+limit\s+exceeded|quota\s+exceeded|resource_exhausted)/i;
    function scanNodes(nodes, mode) {
      for (var i = 0; i < nodes.length && out.length < 8; i++) {
        var n = nodes[i];
        if (!isElementVisible(n)) continue;
        if (mode === "strong") {
          if (isInsideRawCodeInput(n)) continue;
        } else {
          if (isInsideProseOrCode(n)) continue;
        }
        if (mode === "leaf" && n.children && n.children.length > 2) continue;
        var txt = redactSecrets(String(n.innerText || n.textContent || "").replace(/\s+/g, " ").trim());
        var maxLen = mode === "leaf" ? 180 : 260;
        if (txt.length < 6 || txt.length > maxLen) continue;
        if (mode === "leaf" ? !strictErrRe.test(txt) : !errRe.test(txt)) continue;
        if (!seen[txt]) {
          seen[txt] = true;
          out.push(txt);
        }
      }
    }
    try {
      var strongSels = "[role='alert'], mat-snack-bar-container, .mat-mdc-snack-bar-container, .error-banner, [class*='error-card' i], [class*='error-message' i], [class*='error-banner' i]";
      var secondarySels = "[class*='error' i], [class*='canceled' i], [class*='banner' i]";
      scanNodes(document.querySelectorAll(strongSels), "strong");
      if (out.length < 8) {
        scanNodes(document.querySelectorAll(secondarySels), "secondary");
      }
      if (out.length === 0) {
        scanNodes(document.querySelectorAll("p, span, div"), "leaf");
      }
    } catch (_e) {}
    return out;
  }

  function collectChatHeaderSnapshot() {
    var out = [];
    var seen = [];
    try {
      var spark = document.querySelector(".gemini-spark-icon, .header-icon");
      var headerRoot = spark;
      for (var up = 0; up < 3 && headerRoot && headerRoot.parentElement; up++) {
        headerRoot = headerRoot.parentElement;
        var cls = String(headerRoot.className || "").toLowerCase();
        if (cls.indexOf("header") !== -1) break;
      }
      if (headerRoot && typeof headerRoot.querySelectorAll === "function") {
        var kids = headerRoot.querySelectorAll("button, a, [role='button'], [tabindex], svg, span, mat-icon");
        for (var i = 0; i < kids.length && out.length < 10; i++) {
          var el = kids[i];
          if (seen.indexOf(el) !== -1) continue;
          seen.push(el);
          var info = describeControl(el);
          if (!info.text && !info.ariaLabel && !info.title && !info.icon && info.tag !== "svg" && info.tag !== "button") continue;
          out.push(info);
        }
      }
      var hiddenBtns = document.querySelectorAll("button, [role='button'], a[href]");
      var chatHintRe = /(new\s*chat|novo\s*chat|history|hist[oó]rico|thread|session|reset|clear|add_comment|chat_add|edit_square|maps_ugc)/i;
      for (var j = 0; j < hiddenBtns.length && out.length < 14; j++) {
        var hb = hiddenBtns[j];
        if (seen.indexOf(hb) !== -1 || isElementVisible(hb)) continue;
        var hi = describeControl(hb);
        var hLbl = (hi.ariaLabel + " " + hi.title + " " + hi.dataTestId + " " + hi.text + " " + hi.icon).trim();
        if (!chatHintRe.test(hLbl)) continue;
        seen.push(hb);
        out.push(hi);
      }
    } catch (_e) {}
    return out;
  }

  function collectTopLeftControls() {
    var out = [];
    try {
      var els = queryAllDeep(document, "button, a[href], [role='button'], [tabindex='0'], mat-icon, .material-symbols-outlined, .google-symbols");
      for (var i = 0; i < els.length && out.length < 24; i++) {
        var el = els[i];
        if (!isElementVisible(el) || isInsideOverlay(el)) continue;
        var info = describeControl(el);
        var maxX = Math.max(580, Math.round((window.innerWidth || 1000) * 0.62));
        if (info.rect.y >= 0 && info.rect.y <= 170 && info.rect.x >= 0 && info.rect.x <= maxX) {
          out.push(info);
        }
      }
    } catch (_e) {}
    return out;
  }

  function collectCategorizedControls(mode) {
    var headerButtons = [];
    var composerButtons = [];
    var allButtons = [];
    try {
      var btns = document.querySelectorAll("button, [role='button']");
      var vh = window.innerHeight || 900;
      for (var i = 0; i < btns.length; i++) {
        var b = btns[i];
        if (!isElementVisible(b) || isInsideOverlay(b)) continue;
        var info = describeControl(b);
        if (isInsidePromptComposer(b)) {
          if (composerButtons.length < 12) composerButtons.push(info);
        } else {
          if (headerButtons.length < 24 && (mode === "all_buttons" || info.rect.y <= Math.max(320, vh * 0.45))) {
            headerButtons.push(info);
          }
        }
        if (mode === "all_buttons" && allButtons.length < 40) {
          allButtons.push(info);
        }
      }
    } catch (_e) {}
    return { headerButtons: headerButtons, composerButtons: composerButtons, allButtons: allButtons };
  }

  function inspectDomInPage(opts, onDone) {
    opts = opts || {};
    var mode = String(opts.mode || "chat_controls");
    var peekPlusMenu = Boolean(opts.peekPlusMenu);
    var href = String(window.location.href || "");
    var plusFound = findChatHeaderPlusButton();
    var modeFound = findComposerModeButton();
    var settingsFound = findSettingsButton();
    var busy = detectChatBusyState(plusFound.el);
    var controls = collectCategorizedControls(mode);
    var openMenu = collectOpenOverlayMenuItems().map(function (x) { return x.info; });
    var result = {
      ok: true,
      urlPath: sanitizeUrlPath(href),
      convId: extractConvIdFromUrl(href),
      title: redactSecrets(document.title || "").slice(0, 100),
      turnCount: countDomTurns(),
      isBusy: busy.isBusy,
      busyReason: busy.reason,
      busySignals: busy.signals,
      plusButton: plusFound.info,
      plusScore: plusFound.score,
      plusCandidates: plusFound.candidates.slice(0, 5),
      modeButton: modeFound.info,
      currentMode: modeFound.currentMode,
      settingsButton: settingsFound.info,
      headerButtons: controls.headerButtons,
      composerButtons: controls.composerButtons,
      openMenuItems: openMenu,
      visibleErrors: collectVisibleErrors(),
      recentHttpErrors: (state.httpErrors || []).slice(-6),
      viewport: { innerWidth: window.innerWidth || 0, innerHeight: window.innerHeight || 0 }
    };
    if (mode === "all_buttons" || !plusFound.el) {
      result.chatHeaderSnapshot = collectChatHeaderSnapshot();
    }
    if (mode === "all_buttons") {
      result.allButtons = controls.allButtons;
      result.topLeftControls = collectTopLeftControls();
    }

    function finish(res) {
      try {
        if (JSON.stringify(res).length > MAX_INSPECT_JSON_BYTES) {
          res.headerButtons = (res.headerButtons || []).slice(0, 10);
          res.composerButtons = (res.composerButtons || []).slice(0, 6);
          delete res.allButtons;
        }
      } catch (_e) {}
      if (typeof onDone === "function") onDone(res);
      return res;
    }

    if (!peekPlusMenu) return finish(result);
    if (busy.isBusy) {
      result.peekSkipped = "busy";
      return finish(result);
    }
    if (!plusFound.el) {
      result.peekSkipped = "plus_button_not_found";
      return finish(result);
    }
    try { plusFound.el.click(); } catch (_e) {
      result.peekSkipped = "click_failed";
      return finish(result);
    }
    var started = Date.now();
    function pollPeek() {
      var items = collectOpenOverlayMenuItems();
      if (items.length > 0 || (Date.now() - started) >= 1000) {
        result.peekedMenuItems = items.map(function (x) { return x.info; });
        var matched = findNewChatMenuItem(items);
        result.matchedNewChatItem = matched ? matched.info : null;
        sendEscapeKey();
        return finish(result);
      }
      setTimeout(pollPeek, 150);
    }
    setTimeout(pollPeek, 200);
    return result;
  }

  function startNewChatInPage(opts, onDone) {
    opts = opts || {};
    var waitIdleMs = Math.max(0, Math.min(15000, Number(opts.waitIdleMs) || 0));
    var listOnly = Boolean(opts.listOnly);
    var startTs = Date.now();

    function emitDone(res) {
      if (typeof onDone === "function") onDone(res);
    }

    function attemptWhenIdle() {
      var href = String(window.location.href || "");
      var plusFound = findChatHeaderPlusButton();
      var busy = detectChatBusyState(plusFound.el);
      if (busy.isBusy) {
        if ((Date.now() - startTs) < waitIdleMs) {
          setTimeout(attemptWhenIdle, 400);
          return;
        }
        emitDone({
          ok: false,
          status: waitIdleMs > 0 ? "busy_timeout" : "busy",
          isBusy: true,
          busyReason: busy.reason,
          busySignals: busy.signals,
          canRetry: true,
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }
      if (!plusFound.el) {
        var controls = collectCategorizedControls("chat_controls");
        emitDone({
          ok: false,
          status: "plus_button_not_found",
          isBusy: false,
          headerButtons: controls.headerButtons.slice(0, 12),
          chatHeaderSnapshot: collectChatHeaderSnapshot(),
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }

      var beforeTurns = countDomTurns();
      var beforeUrl = href;
      try {
        triggerAngularClick(plusFound.el);
      } catch (e) {
        emitDone({
          ok: false,
          status: "click_error",
          error: String(e && e.message || e),
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }

      var clickTs = Date.now();
      function pollAfterPlusClick() {
        var items = collectOpenOverlayMenuItems();
        var curHref = String(window.location.href || "");
        var curTurns = countDomTurns();

        if (items.length > 0) {
          var itemInfos = items.map(function (x) { return x.info; });
          if (listOnly) {
            sendEscapeKey();
            emitDone({
              ok: true,
              status: "listed",
              mode: "menu",
              menuItems: itemInfos,
              urlPath: sanitizeUrlPath(curHref),
              convId: extractConvIdFromUrl(curHref)
            });
            return;
          }
          var target = findNewChatMenuItem(items);
          if (!target) {
            sendEscapeKey();
            emitDone({
              ok: false,
              status: "menu_item_not_found",
              mode: "menu",
              menuItems: itemInfos,
              urlPath: sanitizeUrlPath(curHref),
              convId: extractConvIdFromUrl(curHref)
            });
            return;
          }
          if (isButtonDisabled(target.el)) {
            sendEscapeKey();
            emitDone({
              ok: false,
              status: "busy",
              isBusy: true,
              busyReason: "menu_new_chat_disabled",
              canRetry: true,
              menuItems: itemInfos,
              urlPath: sanitizeUrlPath(curHref),
              convId: extractConvIdFromUrl(curHref)
            });
            return;
          }
          try {
            triggerAngularClick(target.el);
          } catch (e2) {
            sendEscapeKey();
            emitDone({
              ok: false,
              status: "menu_click_error",
              error: String(e2 && e2.message || e2),
              urlPath: sanitizeUrlPath(curHref),
              convId: extractConvIdFromUrl(curHref)
            });
            return;
          }
          setTimeout(function () {
            var afterHref = String(window.location.href || "");
            var afterTurns = countDomTurns();
            state.lastFingerprint = "";
            state.vaultDirty = true;
            emitDone({
              ok: true,
              status: "created",
              mode: "menu",
              clickedItem: target.info,
              menuItemCount: itemInfos.length,
              beforeTurns: beforeTurns,
              afterTurns: afterTurns,
              urlPath: sanitizeUrlPath(afterHref),
              convId: extractConvIdFromUrl(afterHref)
            });
          }, 500);
          return;
        }

        if (curHref !== beforeUrl || (beforeTurns > 0 && curTurns === 0)) {
          state.lastFingerprint = "";
          state.vaultDirty = true;
          emitDone({
            ok: true,
            status: "created",
            mode: "direct_click",
            beforeTurns: beforeTurns,
            afterTurns: curTurns,
            urlPath: sanitizeUrlPath(curHref),
            convId: extractConvIdFromUrl(curHref)
          });
          return;
        }

        if ((Date.now() - clickTs) >= 1500) {
          emitDone({
            ok: false,
            status: "no_effect",
            plusButton: plusFound.info,
            beforeTurns: beforeTurns,
            afterTurns: curTurns,
            urlPath: sanitizeUrlPath(curHref),
            convId: extractConvIdFromUrl(curHref)
          });
          return;
        }
        setTimeout(pollAfterPlusClick, 150);
      }

      setTimeout(pollAfterPlusClick, 220);
    }

    attemptWhenIdle();
  }


  // ==================== 6C. MODEL & MODE (MAX/PLAN/DEFAULT) DYNAMIC SELECTORS ====================
  function normalizeModeToken(raw) {
    var s = String(raw || "").toLowerCase().replace(/[^a-z0-9\u00c0-\u017f\s]/g, " ").replace(/\s+/g, " ").trim();
    if (/\b(max|m[aá]ximo|ultra|deep)\b/.test(s)) return "max";
    if (/\b(plan|planejar|plano|planning)\b/.test(s)) return "plan";
    if (/\b(default|padr[aã]o|standard|normal|auto|balanced)\b/.test(s)) return "default";
    if (/\b(fast|r[aá]pido|quick)\b/.test(s)) return "fast";
    return s;
  }

  function findComposerModeButton() {
    var btns = [];
    try { btns = document.querySelectorAll("button, [role='button'], [role='combobox'], mat-select"); } catch (_e) { btns = []; }
    var best = null;
    var bestScore = -999;
    var modeWordRe = /\b(max|plan|default|padr[aã]o|planejar|standard|auto|fast|thinking|mode|modo)\b/i;
    var excludeComposerRe = /\b(send|run|submit|enviar|executar|stop|cancel|parar|mic|microphone|voice|voz|attach|upload|add\s+file|anexar|record)\b/i;

    for (var i = 0; i < btns.length; i++) {
      var b = btns[i];
      if (!isElementVisible(b) || isInsideOverlay(b)) continue;
      if (!isInsidePromptComposer(b)) continue;
      var info = describeControl(b);
      var label = (info.ariaLabel + " " + info.title + " " + info.dataTestId + " " + info.text).trim();
      if (excludeComposerRe.test(label) && !modeWordRe.test(info.text)) continue;

      var score = 0;
      var hasPopup = String((b.getAttribute && b.getAttribute("aria-haspopup")) || "").toLowerCase();
      if (hasPopup === "menu" || hasPopup === "listbox" || info.role === "combobox" || info.tag === "mat-select") score += 45;
      if (/^(max|plan|default|padr[aã]o|planejar|standard|auto|fast)(\s|$)/i.test(info.text)) score += 90;
      else if (modeWordRe.test(label)) score += 55;
      if (info.icon === "keyboard_arrow_down" || info.icon === "expand_more" || info.icon === "arrow_drop_down" ||
          (b.querySelector && b.querySelector("svg") && info.text.length >= 2 && info.text.length <= 20)) {
        score += 25;
      }
      if (info.icon === "add" || info.text === "+" || info.icon === "mic" || info.icon === "arrow_upward") score -= 120;

      if (score > bestScore) {
        bestScore = score;
        best = { el: b, info: info, score: score, currentMode: info.text || info.ariaLabel };
      }
    }
    if (!best || bestScore < 50) {
      return { el: null, info: null, score: 0, currentMode: "" };
    }
    return best;
  }

  function findSettingsButton() {
    var vw = window.innerWidth || 1000;
    var btns = [];
    try { btns = document.querySelectorAll("button, [role='button']"); } catch (_e) { btns = []; }
    var best = null;
    var bestScore = -999;
    var excludeRe = /\b(share|publish|remix|preview|back|voltar|github|bug|report|debug|fullscreen|refresh|reload|new\s*chat)\b/i;

    for (var i = 0; i < btns.length; i++) {
      var b = btns[i];
      if (!isElementVisible(b) || isInsideOverlay(b) || isInsidePromptComposer(b)) continue;
      var info = describeControl(b);
      var label = (info.ariaLabel + " " + info.title + " " + info.dataTestId + " " + info.text).trim();
      var score = 0;

      if (excludeRe.test(label) && !/(settings|configura)/i.test(label)) score -= 200;
      if (/\b(settings|configura[cç][oõ]es|app\s*settings|model\s*settings|preferences)\b/i.test(label)) score += 120;
      if (info.icon === "settings" || info.icon === "tune") score += 95;
      if (info.rect.y >= 0 && info.rect.y <= 140) score += 25;
      if (vw >= 500 && info.rect.x >= vw * 0.65) score += 15;

      if (score > bestScore) {
        bestScore = score;
        best = { el: b, info: info, score: score };
      }
    }
    if (!best || bestScore < 70) {
      return { el: null, info: null, score: 0 };
    }
    return best;
  }

  function findSettingsContainer() {
    try {
      var panels = document.querySelectorAll("[role='dialog'], .cdk-overlay-pane, [class*='settings-panel' i], [class*='settings-dialog' i], [class*='settings-drawer' i], mat-dialog-container");
      for (var i = panels.length - 1; i >= 0; i--) {
        if (isElementVisible(panels[i])) return panels[i];
      }
    } catch (_e) {}
    return null;
  }

  function closeSettingsOverlay() {
    try {
      var directClose = document.querySelectorAll('button[aria-label="Close panel"], button[title="Close panel"], button[aria-label="Fechar painel"]');
      for (var d = 0; d < directClose.length; d++) {
        if (isElementVisible(directClose[d])) {
          directClose[d].click();
          return;
        }
      }
      var panel = findSettingsContainer();
      if (panel) {
        var btns = panel.querySelectorAll("button, [role='button']");
        for (var i = 0; i < btns.length; i++) {
          var b = btns[i];
          if (!isElementVisible(b)) continue;
          var info = describeControl(b);
          var lbl = (info.ariaLabel + " " + info.title + " " + info.text).trim();
          if (/\b(close|done|save|apply|fechar|concluir|salvar)\b/i.test(lbl) || info.icon === "close") {
            b.click();
            return;
          }
        }
      }
    } catch (_e) {}
    sendEscapeKey();
  }

  function findModelSelectorInPanel(panel) {
    if (!panel) return { kind: "none", el: null, info: null, inlineOptions: [] };
    try {
      var controls = panel.querySelectorAll("mat-select, select, [role='combobox'], button[aria-haspopup], [role='button'][aria-haspopup], button");
      var best = null;
      var bestScore = -999;
      for (var i = 0; i < controls.length; i++) {
        var c = controls[i];
        if (!isElementVisible(c)) continue;
        var info = describeControl(c);
        var label = (info.ariaLabel + " " + info.title + " " + info.dataTestId + " " + info.text).trim();
        var parentText = "";
        try {
          if (c.parentElement) parentText = String(c.parentElement.textContent || "").slice(0, 120);
        } catch (_e) {}
        var score = 0;
        if (info.tag === "mat-select" || info.tag === "select" || info.role === "combobox") score += 45;
        if (String((c.getAttribute && c.getAttribute("aria-haspopup")) || "")) score += 30;
        if (/\b(model|modelo)\b/i.test(label)) score += 90;
        else if (/\b(model|modelo)\b/i.test(parentText)) score += 50;
        if (/\bgemini\b/i.test(info.text) || /\bgemini\b/i.test(info.ariaLabel)) score += 75;
        if (/\b(close|done|cancel|save|fechar|salvar|reset|delete|key|api)\b/i.test(label) && !/\b(model|gemini)\b/i.test(label)) {
          score -= 150;
        }
        if (score > bestScore) {
          bestScore = score;
          best = { kind: info.tag === "select" ? "native_select" : "dropdown", el: c, info: info, score: score };
        }
      }
      if (best && bestScore >= 60) {
        return best;
      }
      // Fallback: check inline radio/option/button list of Gemini models directly inside Settings
      var inlineItems = [];
      var candidates = panel.querySelectorAll("[role='radio'], [role='option'], button, [role='menuitem']");
      for (var j = 0; j < candidates.length && inlineItems.length < 24; j++) {
        var it = candidates[j];
        if (!isElementVisible(it)) continue;
        var itInfo = describeControl(it);
        if (/\bgemini\b/i.test(itInfo.text + " " + itInfo.ariaLabel)) {
          inlineItems.push({ el: it, info: itInfo });
        }
      }
      if (inlineItems.length > 0) {
        return { kind: "inline_list", el: panel, info: null, inlineOptions: inlineItems };
      }
    } catch (_e) {}
    return { kind: "none", el: null, info: null, inlineOptions: [] };
  }

  function collectModelDropdownOptions(panel) {
    var out = [];
    var seen = [];
    function addOpt(o) {
      if (!o || !isElementVisible(o) || seen.indexOf(o) !== -1) return;
      if (panel && typeof panel.contains === "function" && panel.contains(o)) return;
      seen.push(o);
      var info = describeControl(o);
      if (!info.text && !info.ariaLabel) return;
      out.push({ el: o, info: info });
    }
    try {
      var directOpts = document.querySelectorAll(".cdk-overlay-container mat-option, .cdk-overlay-pane mat-option, .mat-mdc-option, [role='listbox'] [role='option']");
      for (var d = 0; d < directOpts.length && out.length < 40; d++) {
        addOpt(directOpts[d]);
      }
      if (out.length > 0) return out;
      var containers = document.querySelectorAll(".cdk-overlay-pane [role='listbox'], .cdk-overlay-pane [role='menu'], .mat-mdc-select-panel, .mat-select-panel, [role='listbox'], [role='menu']");
      for (var c = 0; c < containers.length; c++) {
        var cont = containers[c];
        if (!isElementVisible(cont)) continue;
        if (panel && cont === panel) continue;
        var opts = cont.querySelectorAll("mat-option, [role='option'], [role='menuitem'], button, li");
        for (var i = 0; i < opts.length && out.length < 40; i++) {
          addOpt(opts[i]);
        }
      }
    } catch (_e) {}
    return out;
  }

  function collectModeOptions() {
    var out = [];
    var seen = [];
    try {
      var stops = document.querySelectorAll("button.mode-stop, [class*='mode-stop' i], [class*='mode-option' i]");
      for (var s = 0; s < stops.length && out.length < 16; s++) {
        var el = stops[s];
        if (!isElementVisible(el) || seen.indexOf(el) !== -1) continue;
        seen.push(el);
        var info = describeControl(el);
        if (!info.text && !info.ariaLabel) continue;
        out.push({ el: el, info: info });
      }
      if (out.length > 0) return out;
    } catch (_e) {}
    var allOverlay = collectOpenOverlayMenuItems();
    var settingsNoiseRe = /^(chat|share|publish|versions|github|integrations|secrets|close|close panel|scroll right|custom instructions)$/i;
    for (var i = 0; i < allOverlay.length; i++) {
      var item = allOverlay[i];
      var lbl = String(item.info.text || item.info.ariaLabel || "").trim();
      if (settingsNoiseRe.test(lbl) || item.info.tag === "mat-select") continue;
      out.push(item);
    }
    return out;
  }

  function matchModeOption(items, requestedMode) {
    var reqNorm = normalizeModeToken(requestedMode);
    var reqRaw = String(requestedMode || "").trim().toLowerCase();
    var best = null;
    var bestScore = -1;
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      var txt = String(it.info.text || "").trim().toLowerCase();
      var aria = String(it.info.ariaLabel || "").trim().toLowerCase();
      var combined = (txt + " " + aria).trim();
      var norm = normalizeModeToken(combined);
      var score = -1;
      if (txt === reqRaw || aria === reqRaw) score = 200;
      else if (reqNorm && norm === reqNorm) score = 160;
      else if (reqRaw && (txt.indexOf(reqRaw) === 0 || aria.indexOf(reqRaw) === 0)) score = 130;
      else if (reqRaw && combined.indexOf(reqRaw) !== -1) score = 90;
      if (score > bestScore) {
        bestScore = score;
        best = it;
      }
    }
    return bestScore >= 90 ? best : null;
  }

  function matchModelOption(items, requestedModel) {
    var req = String(requestedModel || "").trim().toLowerCase();
    if (!req) return null;
    var reqTokens = req.replace(/[^a-z0-9.]+/g, " ").trim().split(/\s+/).filter(Boolean);
    var best = null;
    var bestScore = -1;
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      if (it.info.disabled) continue;
      var combined = (String(it.info.text || "") + " " + String(it.info.ariaLabel || "") + " " + String(it.info.title || "")).toLowerCase().trim();
      var compact = combined.replace(/[^a-z0-9.]+/g, " ").trim();
      var score = -1;
      if (combined === req || compact === reqTokens.join(" ")) {
        score = 300;
      } else if (reqTokens.length > 0) {
        var matchedAll = true;
        var matchedCount = 0;
        for (var t = 0; t < reqTokens.length; t++) {
          if (compact.indexOf(reqTokens[t]) !== -1) matchedCount++;
          else matchedAll = false;
        }
        if (matchedAll) {
          score = 180 + Math.round((reqTokens.length / Math.max(1, compact.split(/\s+/).length)) * 60);
        } else if (matchedCount > 0 && combined.indexOf(req) !== -1) {
          score = 110;
        }
      }
      if (score > bestScore) {
        bestScore = score;
        best = it;
      }
    }
    return bestScore >= 110 ? best : null;
  }

  function setModeInPage(opts, onDone) {
    opts = opts || {};
    var requestedMode = String(opts.mode || "").trim();
    var fallbackMode = String(opts.fallbackMode || "").trim();
    var listOnly = Boolean(opts.listOnly);
    var waitIdleMs = Math.max(0, Math.min(15000, Number(opts.waitIdleMs) || 0));
    var startTs = Date.now();

    function emitDone(res) {
      if (typeof onDone === "function") onDone(res);
    }

    function attemptWhenIdle() {
      var href = String(window.location.href || "");
      var plusFound = findChatHeaderPlusButton();
      var busy = detectChatBusyState(plusFound.el);
      if (busy.isBusy) {
        if ((Date.now() - startTs) < waitIdleMs) {
          setTimeout(attemptWhenIdle, 400);
          return;
        }
        emitDone({
          ok: false,
          status: waitIdleMs > 0 ? "busy_timeout" : "busy",
          isBusy: true,
          busyReason: busy.reason,
          busySignals: busy.signals,
          canRetry: true,
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }

      var modeBtn = findComposerModeButton();
      if (!modeBtn.el) {
        var controls = collectCategorizedControls("chat_controls");
        emitDone({
          ok: false,
          status: "mode_selector_not_available",
          requestedMode: requestedMode,
          currentMode: "",
          availableModes: [],
          composerButtons: controls.composerButtons,
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }

      var prevMode = modeBtn.currentMode;
      if (!listOnly && requestedMode && normalizeModeToken(prevMode) === normalizeModeToken(requestedMode)) {
        emitDone({
          ok: true,
          status: "already_selected",
          requestedMode: requestedMode,
          previousMode: prevMode,
          currentMode: prevMode,
          modeButton: modeBtn.info,
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }

      if (isButtonDisabled(modeBtn.el)) {
        emitDone({
          ok: false,
          status: "mode_selector_disabled",
          requestedMode: requestedMode,
          currentMode: prevMode,
          modeButton: modeBtn.info,
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }

      try { triggerAngularClick(modeBtn.el); } catch (e) {
        emitDone({ ok: false, status: "click_error", error: String(e && e.message || e) });
        return;
      }

      var openTs = Date.now();
      var retriedModeClick = false;
      function pollModeMenu() {
        var items = collectModeOptions();
        if (items.length === 0) {
          if (!retriedModeClick && (Date.now() - openTs) >= 360) {
            retriedModeClick = true;
            try { triggerAngularClick(modeBtn.el); } catch (_e) {}
          }
          if ((Date.now() - openTs) >= 1400) {
            emitDone({
              ok: false,
              status: "mode_menu_not_opened",
              requestedMode: requestedMode,
              currentMode: prevMode,
              modeButton: modeBtn.info,
              urlPath: sanitizeUrlPath(href),
              convId: extractConvIdFromUrl(href)
            });
            return;
          }
          setTimeout(pollModeMenu, 140);
          return;
        }

        var itemInfos = items.map(function (x) { return x.info; });
        if (listOnly) {
          sendEscapeKey();
          emitDone({
            ok: true,
            status: "listed",
            currentMode: prevMode,
            availableModes: itemInfos,
            urlPath: sanitizeUrlPath(href),
            convId: extractConvIdFromUrl(href)
          });
          return;
        }

        var target = matchModeOption(items, requestedMode);
        var usedFallback = false;
        if (!target && fallbackMode) {
          target = matchModeOption(items, fallbackMode);
          if (target) usedFallback = true;
        }
        if (!target) {
          sendEscapeKey();
          emitDone({
            ok: false,
            status: "mode_not_available",
            requestedMode: requestedMode,
            currentMode: prevMode,
            availableModes: itemInfos,
            urlPath: sanitizeUrlPath(href),
            convId: extractConvIdFromUrl(href)
          });
          return;
        }
        if (isButtonDisabled(target.el)) {
          sendEscapeKey();
          emitDone({
            ok: false,
            status: "mode_option_disabled",
            requestedMode: requestedMode,
            currentMode: prevMode,
            availableModes: itemInfos,
            urlPath: sanitizeUrlPath(href),
            convId: extractConvIdFromUrl(href)
          });
          return;
        }
        try { target.el.click(); } catch (e2) {
          sendEscapeKey();
          emitDone({ ok: false, status: "option_click_error", error: String(e2 && e2.message || e2) });
          return;
        }
        setTimeout(function () {
          var updated = findComposerModeButton();
          emitDone({
            ok: true,
            status: usedFallback ? "fallback_selected" : "selected",
            requestedMode: requestedMode,
            previousMode: prevMode,
            currentMode: updated.currentMode || target.info.text || target.info.ariaLabel,
            clickedItem: target.info,
            availableModes: itemInfos,
            urlPath: sanitizeUrlPath(window.location.href || ""),
            convId: extractConvIdFromUrl(window.location.href || "")
          });
        }, 300);
      }

      setTimeout(pollModeMenu, 180);
    }

    attemptWhenIdle();
  }

  function setModelInPage(opts, onDone) {
    opts = opts || {};
    var requestedModel = String(opts.model || "").trim();
    var listOnly = Boolean(opts.listOnly);
    var waitIdleMs = Math.max(0, Math.min(15000, Number(opts.waitIdleMs) || 0));
    var startTs = Date.now();

    function emitDone(res) {
      if (typeof onDone === "function") onDone(res);
    }

    function attemptWhenIdle() {
      var href = String(window.location.href || "");
      var plusFound = findChatHeaderPlusButton();
      var busy = detectChatBusyState(plusFound.el);
      if (busy.isBusy) {
        if ((Date.now() - startTs) < waitIdleMs) {
          setTimeout(attemptWhenIdle, 400);
          return;
        }
        emitDone({
          ok: false,
          status: waitIdleMs > 0 ? "busy_timeout" : "busy",
          isBusy: true,
          busyReason: busy.reason,
          busySignals: busy.signals,
          canRetry: true,
          urlPath: sanitizeUrlPath(href),
          convId: extractConvIdFromUrl(href)
        });
        return;
      }

      var openedByUs = false;
      var existingPanel = findSettingsContainer();
      if (!existingPanel) {
        var settingsBtn = findSettingsButton();
        if (!settingsBtn.el) {
          var controls = collectCategorizedControls("chat_controls");
          emitDone({
            ok: false,
            status: "settings_button_not_found",
            requestedModel: requestedModel,
            headerButtons: controls.headerButtons.slice(0, 14),
            urlPath: sanitizeUrlPath(href),
            convId: extractConvIdFromUrl(href)
          });
          return;
        }
        try {
          settingsBtn.el.click();
          openedByUs = true;
        } catch (e) {
          emitDone({ ok: false, status: "settings_click_error", error: String(e && e.message || e) });
          return;
        }
      }

      var panelTs = Date.now();
      function finishAndMaybeClose(res) {
        if (openedByUs) closeSettingsOverlay();
        setTimeout(function () {
          var afterMode = findComposerModeButton();
          res.modeSelectorPresent = Boolean(afterMode.el);
          res.currentMode = afterMode.currentMode || "";
          emitDone(res);
        }, openedByUs ? 260 : 80);
      }

      function pollSettingsPanel() {
        var panel = findSettingsContainer();
        if (!panel) {
          if ((Date.now() - panelTs) >= 1500) {
            emitDone({
              ok: false,
              status: "settings_panel_not_opened",
              requestedModel: requestedModel,
              urlPath: sanitizeUrlPath(href),
              convId: extractConvIdFromUrl(href)
            });
            return;
          }
          setTimeout(pollSettingsPanel, 150);
          return;
        }

        var selector = findModelSelectorInPanel(panel);
        if (selector.kind === "none") {
          if ((Date.now() - panelTs) >= 1500) {
            var panelBtns = [];
            try {
              var pbs = panel.querySelectorAll("button, mat-select, select, [role='combobox'], [role='radio']");
              for (var k = 0; k < pbs.length && panelBtns.length < 16; k++) {
                if (isElementVisible(pbs[k])) panelBtns.push(describeControl(pbs[k]));
              }
            } catch (_e) {}
            finishAndMaybeClose({
              ok: false,
              status: "model_selector_not_found",
              requestedModel: requestedModel,
              panelControls: panelBtns,
              urlPath: sanitizeUrlPath(href),
              convId: extractConvIdFromUrl(href)
            });
            return;
          }
          setTimeout(pollSettingsPanel, 150);
          return;
        }

        if (selector.kind === "native_select") {
          var sel = selector.el;
          var nativeOpts = [];
          var currentModel = "";
          for (var i = 0; i < sel.options.length; i++) {
            var opt = sel.options[i];
            var oInfo = { text: String(opt.text || "").trim(), value: String(opt.value || ""), disabled: Boolean(opt.disabled) };
            if (opt.selected) currentModel = oInfo.text;
            nativeOpts.push({ el: opt, info: oInfo, index: i });
          }
          var optInfos = nativeOpts.map(function (x) { return x.info; });
          if (listOnly) {
            finishAndMaybeClose({ ok: true, status: "listed", currentModel: currentModel, availableModels: optInfos });
            return;
          }
          var matchedNative = matchModelOption(nativeOpts, requestedModel);
          if (!matchedNative) {
            finishAndMaybeClose({ ok: false, status: "model_not_found", requestedModel: requestedModel, currentModel: currentModel, availableModels: optInfos });
            return;
          }
          sel.selectedIndex = matchedNative.index;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
          finishAndMaybeClose({
            ok: true,
            status: "selected",
            requestedModel: requestedModel,
            previousModel: currentModel,
            selectedModel: matchedNative.info.text,
            availableModels: optInfos
          });
          return;
        }

        if (selector.kind === "inline_list") {
          var inlineOpts = selector.inlineOptions;
          var inlineInfos = inlineOpts.map(function (x) { return x.info; });
          if (listOnly) {
            finishAndMaybeClose({ ok: true, status: "listed", currentModel: "", availableModels: inlineInfos });
            return;
          }
          var matchedInline = matchModelOption(inlineOpts, requestedModel);
          if (!matchedInline) {
            finishAndMaybeClose({ ok: false, status: "model_not_found", requestedModel: requestedModel, availableModels: inlineInfos });
            return;
          }
          try { matchedInline.el.click(); } catch (e3) {
            finishAndMaybeClose({ ok: false, status: "model_click_error", error: String(e3 && e3.message || e3) });
            return;
          }
          setTimeout(function () {
            finishAndMaybeClose({
              ok: true,
              status: "selected",
              requestedModel: requestedModel,
              selectedModel: matchedInline.info.text || matchedInline.info.ariaLabel,
              availableModels: inlineInfos
            });
          }, 250);
          return;
        }

        // Dropdown (mat-select / combobox / button)
        var prevModel = (selector.info && (selector.info.text || selector.info.ariaLabel)) || "";
        try { triggerAngularClick(selector.el); } catch (e4) {
          finishAndMaybeClose({ ok: false, status: "dropdown_click_error", error: String(e4 && e4.message || e4) });
          return;
        }
        var dropTs = Date.now();
        var triedKeyOpen = false;
        function pollModelOptions() {
          var optsList = collectModelDropdownOptions(panel);
          if (optsList.length === 0) {
            if (!triedKeyOpen && (Date.now() - dropTs) >= 350) {
              triedKeyOpen = true;
              try {
                if (typeof selector.el.focus === "function") selector.el.focus();
                selector.el.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", code: "ArrowDown", keyCode: 40, bubbles: true, cancelable: true }));
                selector.el.dispatchEvent(new KeyboardEvent("keydown", { key: " ", code: "Space", keyCode: 32, bubbles: true, cancelable: true }));
              } catch (_e) {}
            }
            if ((Date.now() - dropTs) >= 1500) {
              finishAndMaybeClose({
                ok: false,
                status: "model_options_not_opened",
                requestedModel: requestedModel,
                currentModel: prevModel,
                selectorControl: selector.info
              });
              return;
            }
            setTimeout(pollModelOptions, 140);
            return;
          }
          var optInfos = optsList.map(function (x) { return x.info; });
          if (listOnly) {
            sendEscapeKey();
            setTimeout(function () {
              finishAndMaybeClose({ ok: true, status: "listed", currentModel: prevModel, availableModels: optInfos });
            }, 140);
            return;
          }
          var matchedOpt = matchModelOption(optsList, requestedModel);
          if (!matchedOpt) {
            sendEscapeKey();
            setTimeout(function () {
              finishAndMaybeClose({ ok: false, status: "model_not_found", requestedModel: requestedModel, currentModel: prevModel, availableModels: optInfos });
            }, 140);
            return;
          }
          try { matchedOpt.el.click(); } catch (e5) {
            sendEscapeKey();
            finishAndMaybeClose({ ok: false, status: "model_option_click_error", error: String(e5 && e5.message || e5) });
            return;
          }
          setTimeout(function () {
            finishAndMaybeClose({
              ok: true,
              status: "selected",
              requestedModel: requestedModel,
              previousModel: prevModel,
              selectedModel: matchedOpt.info.text || matchedOpt.info.ariaLabel,
              availableModels: optInfos
            });
          }, 300);
        }
        setTimeout(pollModelOptions, 180);
      }

      setTimeout(pollSettingsPanel, 220);
    }

    attemptWhenIdle();
  }

  function handleTileRpc(requestId, cmdName, args) {
    var rid = String(requestId || "");
    function reply(res) {
      emitToNative({
        type: "rpc_result",
        requestId: rid,
        cmd: cmdName,
        slotIndex: state.slotIndex,
        result: res,
        tsMs: Date.now()
      });
    }
    try {
      if (cmdName === "inspect_dom") {
        inspectDomInPage(args || {}, reply);
      } else if (cmdName === "new_chat") {
        startNewChatInPage(args || {}, reply);
      } else if (cmdName === "set_mode") {
        setModeInPage(args || {}, reply);
      } else if (cmdName === "set_model") {
        setModelInPage(args || {}, reply);
      } else {
        reply({ ok: false, status: "unknown_rpc", cmd: cmdName });
      }
    } catch (e) {
      reply({ ok: false, status: "rpc_exception", error: String(e && e.message || e) });
    }
  }

  window.__omniHandleRpc = handleTileRpc;
  window.__omniInspectDom = inspectDomInPage;
  window.__omniStartNewChat = startNewChatInPage;
  window.__omniSetMode = setModeInPage;
  window.__omniSetModel = setModelInPage;
""";
}
