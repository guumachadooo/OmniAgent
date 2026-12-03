/* global chrome */
(function () {
  "use strict";

  const ALLOWED_DOMAIN_SUFFIXES = [
    "google.com",
    "google.com.br",
    "googleapis.com",
    "gstatic.com",
    "googleusercontent.com",
    "withgoogle.com",
  ];

  const statusBox = document.getElementById("statusBox");
  const btnCopy = document.getElementById("btnCopySession");
  const btnOpenQuad = document.getElementById("btnOpenQuad");

  function setStatus(text, kind) {
    if (!statusBox) return;
    statusBox.textContent = String(text || "");
    statusBox.className = kind ? `status ${kind}` : "status";
  }

  function isAllowedGoogleCookieDomain(rawDomain) {
    const d = String(rawDomain || "").trim().toLowerCase().replace(/^\.+/, "");
    if (!d) return false;
    return ALLOWED_DOMAIN_SUFFIXES.some((sfx) => d === sfx || d.endsWith(`.${sfx}`));
  }

  function mapSameSite(raw) {
    const s = String(raw || "").toLowerCase();
    if (s === "no_restriction" || s === "none") return "None";
    if (s === "strict") return "Strict";
    if (s === "lax") return "Lax";
    return "";
  }

  async function copyTextSafe(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (_err) {
        // Fallback below for mobile Edge popup focus restrictions
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "readonly");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  }

  function getAllCookiesForQuery(query) {
    return new Promise((resolve) => {
      try {
        chrome.cookies.getAll(query, (list) => {
          if (chrome.runtime && chrome.runtime.lastError) {
            resolve([]);
            return;
          }
          resolve(Array.isArray(list) ? list : []);
        });
      } catch (_err) {
        resolve([]);
      }
    });
  }

  function getAllCookieStoreIds() {
    return new Promise((resolve) => {
      try {
        if (!chrome.cookies || typeof chrome.cookies.getAllCookieStores !== "function") {
          resolve([]);
          return;
        }
        chrome.cookies.getAllCookieStores((stores) => {
          if (chrome.runtime && chrome.runtime.lastError || !Array.isArray(stores)) {
            resolve([]);
            return;
          }
          resolve(stores.map((s) => s && s.id).filter(Boolean));
        });
      } catch (_err) {
        resolve([]);
      }
    });
  }

  async function handleCopySession() {
    if (!btnCopy) return;
    btnCopy.disabled = true;
    setStatus("Copiando TODOS os cookies Google/AI Studio disponiveis (todos os stores + HttpOnly)...", "");
    try {
      // Single-shot dump of ALL available cookies across every cookie store (no cherry-picking)
      const storeIds = await getAllCookieStoreIds();
      const queries = [{}];
      for (const storeId of storeIds) {
        queries.push({ storeId });
      }
      const lists = await Promise.all(queries.map((q) => getAllCookiesForQuery(q)));
      const merged = lists.flat();
      const nowSec = Math.floor(Date.now() / 1000);
      const dedup = new Map();
      for (const c of merged) {
        if (!c || !c.name || !isAllowedGoogleCookieDomain(c.domain)) continue;
        const exp = typeof c.expirationDate === "number" ? Math.floor(c.expirationDate) : null;
        if (exp !== null && exp > 0 && exp <= nowSec) continue;
        const key = `${c.domain}|${c.path || "/"}|${c.name}`;
        const existing = dedup.get(key);
        if (!existing || (!existing.value && c.value)) {
          dedup.set(key, {
            name: String(c.name),
            value: String(c.value || ""),
            domain: String(c.domain || ""),
            path: String(c.path || "/"),
            secure: Boolean(c.secure),
            httpOnly: Boolean(c.httpOnly),
            hostOnly: Boolean(c.hostOnly),
            sameSite: mapSameSite(c.sameSite),
            expirationDate: exp,
          });
        }
      }
      const cookies = Array.from(dedup.values());
      if (cookies.length === 0) {
        setStatus("Nenhum cookie do Google encontrado. Abra aistudio.google.com neste perfil primeiro.", "err");
        return;
      }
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
      const bundle = {
        format: "cavern_cookie_bundle_v1",
        copyMode: "all_available",
        exportedAtUtc: new Date().toISOString(),
        source: "cavern-edge-unframe-ext/1.0.4",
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
      const copied = await copyTextSafe(JSON.stringify(bundle));
      if (!copied) {
        setStatus("Nao foi possivel acessar a area de transferencia neste popup.", "err");
        return;
      }
      let authNote = `todos os cookies copiados (${httpOnlyCount} HttpOnly, HSID+LSID${hasAiStudioAuth ? "+OSID" : ""}${hasGooglePsidTs ? "+TS" : ""} OK)`;
      if (!hasAuth || httpOnlyCount === 0) {
        authNote = "aviso: faltaram cookies HttpOnly (faca login no AI Studio antes)";
      } else if (!hasStrictAccountsLsid) {
        authNote = `aviso: ${httpOnlyCount} HttpOnly copiados, mas faltou LSID de accounts.google.com`;
      } else if (!hasAiStudioAuth) {
        authNote = `aviso: ${httpOnlyCount} HttpOnly + LSID OK, mas faltou OSID de aistudio.google.com (abra uma aba do AI Studio antes)`;
      }
      setStatus(`Copiado! ${cookies.length} cookies (${authNote}). Abra o OmniAgent -> Quad 2x2 -> Colar Sessao.`, hasStrictAccountsLsid && hasAiStudioAuth && httpOnlyCount > 0 ? "ok" : "");
    } catch (err) {
      setStatus(`Erro: ${err && err.message ? err.message : String(err)}`, "err");
    } finally {
      btnCopy.disabled = false;
    }
  }

  function handleOpenQuad() {
    const targetUrl = "https://aistudio.google.com/apps?cavern_quad_host=1&cavern_direct=1";
    try {
      chrome.tabs.create({ url: targetUrl, active: true });
    } catch (_err) {
      window.open(targetUrl, "_blank");
    }
  }

  if (btnCopy) btnCopy.addEventListener("click", handleCopySession);
  if (btnOpenQuad) btnOpenQuad.addEventListener("click", handleOpenQuad);
})();
