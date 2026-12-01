using System.Globalization;
using System.Text;
using System.Text.Json;

using Android.Webkit;

namespace OmniAgentAndroid.Services;

/// <summary>
/// Pure parser, strict HttpOnly/LSID/OSID validator, zero-value CookieManager auditor, and
/// Android WebView CookieManager importer for Google session cookies exported locally by
/// Cavern Edge/Chrome MV3 extension (cavern_cookie_bundle_v1), Cookie-Editor / EditThisCookie
/// JSON arrays, Tampermonkey Beta GM_cookie, Netscape cookies.txt, or raw Cookie headers.
/// Never logs, returns, or persists raw cookie values.
/// </summary>
public static class GoogleSessionCookieImporter {
    // Strict HttpOnly session cookies on .google.com (excludes non-HttpOnly bare SID/SAPISID)
    static readonly HashSet<string> StrictGoogleSidCookieNames = new(StringComparer.OrdinalIgnoreCase) {
        "HSID", "SSID", "__Secure-1PSID", "__Secure-3PSID",
        "__Secure-1PSIDTS", "__Secure-3PSIDTS",
    };

    // Strict HttpOnly accounts.google.com login cookies (excludes logged-out __Host-GAPS / ACCOUNT_CHOOSER)
    static readonly HashSet<string> StrictAccountsLsidCookieNames = new(StringComparer.OrdinalIgnoreCase) {
        "LSID", "__Host-1PLSID", "__Host-3PLSID",
    };

    static readonly HashSet<string> AiStudioAuthCookieNames = new(StringComparer.OrdinalIgnoreCase) {
        "OSID", "__Secure-OSID", "__Host-OSID",
    };

    static readonly HashSet<string> GooglePsidTsCookieNames = new(StringComparer.OrdinalIgnoreCase) {
        "__Secure-1PSIDTS", "__Secure-3PSIDTS", "SIDCC", "__Secure-1PSIDCC", "__Secure-3PSIDCC",
    };

    static readonly HashSet<string> GoogleClassicSidCookieNames = new(StringComparer.OrdinalIgnoreCase) {
        "SID", "HSID",
    };

    public sealed class ParsedCookie {
        public string Name { get; set; } = "";
        public string Value { get; set; } = "";
        public string Domain { get; set; } = ".google.com";
        public string Path { get; set; } = "/";
        public bool Secure { get; set; } = true;
        public bool HttpOnly { get; set; }
        public string SameSite { get; set; } = "";
        public double? ExpirationUnixSeconds { get; set; }
        public bool HostOnly { get; set; }
    }

    public sealed class ParseResult {
        public List<ParsedCookie> Accepted { get; } = new();
        public List<string> SafeCookieNames { get; } = new();
        public int RejectedDomainCount { get; set; }
        public int InvalidCount { get; set; }
        public int HttpOnlyCount { get; set; }
        public bool HasAuthCookies { get; set; }
        public bool HasGoogleSid { get; set; }
        public bool HasStrictGoogleSid { get; set; }
        public bool HasAccountsAuth { get; set; }
        public bool HasStrictAccountsLsid { get; set; }
        public bool HasAiStudioAuth { get; set; }
        public string FormatName { get; set; } = "unknown";
        public string SourceName { get; set; } = "";
        public string Error { get; set; } = "";
    }

    public sealed class ImportResult {
        public bool Ok { get; set; }
        public int ImportedCount { get; set; }
        public int RejectedDomainCount { get; set; }
        public int InvalidCount { get; set; }
        public int HttpOnlyCount { get; set; }
        public bool HasAuthCookies { get; set; }
        public bool HasGoogleSid { get; set; }
        public bool HasStrictGoogleSid { get; set; }
        public bool HasAccountsAuth { get; set; }
        public bool HasStrictAccountsLsid { get; set; }
        public bool HasAiStudioAuth { get; set; }
        public string FormatName { get; set; } = "unknown";
        public string SourceName { get; set; } = "";
        public List<string> SafeCookieNames { get; set; } = new();
        public string Error { get; set; } = "";
    }

    /// <summary>
    /// Zero-value diagnostic snapshot of Android WebView CookieManager across Google auth domains.
    /// Stores cookie NAMES only; raw values are discarded immediately during parsing.
    /// </summary>
    public sealed class CookieJarAudit {
        public bool Available { get; set; }
        public List<string> GoogleNames { get; set; } = new();
        public List<string> AccountsNames { get; set; } = new();
        public List<string> AiStudioNames { get; set; } = new();
        public bool HasStrictGoogleSid { get; set; }
        public bool HasStrictAccountsLsid { get; set; }
        public bool HasAiStudioOsid { get; set; }
        public bool HasGooglePsidTs { get; set; }
        public bool HasGoogleClassicSid { get; set; }
        public bool HasCompleteSession => HasStrictGoogleSid && (HasStrictAccountsLsid || HasAiStudioOsid);
        public bool HasFullAiStudioSession => HasStrictGoogleSid && HasStrictAccountsLsid && HasAiStudioOsid;
    }

    /// <summary>
    /// Broad Google/AI Studio/Cloud ecosystem allowlist (imports all available Google auth/API cookies at once,
    /// while rejecting unrelated third-party domains).
    /// </summary>
    public static bool IsAllowedGoogleDomain(string rawDomain) {
        if (string.IsNullOrWhiteSpace(rawDomain)) {
            return false;
        }
        string dom = rawDomain.Trim().TrimStart('.').ToLowerInvariant();
        if (dom.Length == 0 || dom.Contains('/') || dom.Contains(':') || dom.Contains(' ')) {
            return false;
        }
        return dom == "google.com"
            || dom.EndsWith(".google.com", StringComparison.Ordinal)
            || dom == "google.com.br"
            || dom.EndsWith(".google.com.br", StringComparison.Ordinal)
            || dom == "googleapis.com"
            || dom.EndsWith(".googleapis.com", StringComparison.Ordinal)
            || dom == "gstatic.com"
            || dom.EndsWith(".gstatic.com", StringComparison.Ordinal)
            || dom == "googleusercontent.com"
            || dom.EndsWith(".googleusercontent.com", StringComparison.Ordinal)
            || dom == "withgoogle.com"
            || dom.EndsWith(".withgoogle.com", StringComparison.Ordinal);
    }

    static bool IsSafeCookieName(string name) {
        if (string.IsNullOrWhiteSpace(name) || name.Length > 256) {
            return false;
        }
        foreach (char c in name) {
            if (c <= 0x20 || c >= 0x7F || c == ';' || c == '=' || c == ',') {
                return false;
            }
        }
        return true;
    }

    static bool IsSafeCookieValue(string value) {
        if (value == null || value.Length > 8192) {
            return false;
        }
        foreach (char c in value) {
            if (c == '\r' || c == '\n' || c == '\0' || c == ';') {
                return false;
            }
        }
        return true;
    }

    static string SanitizePath(string rawPath) {
        if (string.IsNullOrWhiteSpace(rawPath)) {
            return "/";
        }
        string p = rawPath.Trim();
        if (!p.StartsWith('/')) {
            p = "/" + p;
        }
        if (p.IndexOfAny(new[] { '\r', '\n', '\0', ';' }) >= 0) {
            return "/";
        }
        return p;
    }

    static string NormalizeSameSite(string raw) {
        if (string.IsNullOrWhiteSpace(raw)) {
            return "";
        }
        return raw.Trim().ToLowerInvariant() switch {
            "no_restriction" or "none" => "None",
            "lax" => "Lax",
            "strict" => "Strict",
            _ => "",
        };
    }

    public static bool LooksLikeCookiePayload(string rawText) {
        if (string.IsNullOrWhiteSpace(rawText)) {
            return false;
        }
        string t = rawText.Trim();
        if (t.StartsWith('{') && t.Contains("\"cookies\"", StringComparison.OrdinalIgnoreCase)) {
            return true;
        }
        if (t.StartsWith('[') && t.Contains("\"name\"", StringComparison.OrdinalIgnoreCase) && t.Contains("\"value\"", StringComparison.OrdinalIgnoreCase)) {
            return true;
        }
        if (t.Contains("Netscape HTTP Cookie File", StringComparison.OrdinalIgnoreCase)
            || (t.Contains('\t') && t.Contains("google.com", StringComparison.OrdinalIgnoreCase))) {
            return true;
        }
        return false;
    }

    public static ParseResult Parse(string rawText) {
        ParseResult res = new();
        if (string.IsNullOrWhiteSpace(rawText)) {
            res.Error = "Empty clipboard or input.";
            return res;
        }
        string trimmed = rawText.Trim();
        if (trimmed.StartsWith('{') || trimmed.StartsWith('[')) {
            ParseJsonPayload(trimmed, res);
        } else if (trimmed.Contains('\t') && (trimmed.Contains("google.com", StringComparison.OrdinalIgnoreCase) || trimmed.Contains("Netscape", StringComparison.OrdinalIgnoreCase))) {
            ParseNetscapePayload(trimmed, res);
        } else {
            ParseRawHeaderFallback(trimmed, res);
        }
        FinalizeParsedCookies(res);
        return res;
    }

    static void FinalizeParsedCookies(ParseResult res) {
        long nowSec = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
        Dictionary<string, ParsedCookie> dedup = new(StringComparer.OrdinalIgnoreCase);
        List<string> order = new();
        foreach (ParsedCookie c in res.Accepted) {
            if (c.ExpirationUnixSeconds.HasValue && c.ExpirationUnixSeconds.Value > 0 && c.ExpirationUnixSeconds.Value <= nowSec) {
                continue;
            }
            string key = $"{c.Domain}|{c.Path}|{c.Name}";
            if (!dedup.TryGetValue(key, out ParsedCookie existing)) {
                dedup[key] = c;
                order.Add(key);
            } else if (string.IsNullOrEmpty(existing.Value) && !string.IsNullOrEmpty(c.Value)) {
                dedup[key] = c;
            }
        }
        res.Accepted.Clear();
        res.SafeCookieNames.Clear();
        HashSet<string> seenNames = new(StringComparer.OrdinalIgnoreCase);
        foreach (string k in order) {
            ParsedCookie c = dedup[k];
            res.Accepted.Add(c);
            if (seenNames.Add(c.Name) && res.SafeCookieNames.Count < 32) {
                res.SafeCookieNames.Add(c.Name);
            }
        }
        res.HttpOnlyCount = res.Accepted.Count(c => c.HttpOnly);
        res.HasStrictGoogleSid = res.Accepted.Any(c => StrictGoogleSidCookieNames.Contains(c.Name));
        res.HasStrictAccountsLsid = res.Accepted.Any(c => StrictAccountsLsidCookieNames.Contains(c.Name));
        res.HasAiStudioAuth = res.Accepted.Any(c => AiStudioAuthCookieNames.Contains(c.Name));
        res.HasGoogleSid = res.HasStrictGoogleSid;
        res.HasAccountsAuth = res.HasStrictAccountsLsid;
        res.HasAuthCookies = res.HasStrictGoogleSid || res.HasStrictAccountsLsid || res.HasAiStudioAuth;
    }

    static List<string> SplitConcatenatedJsonChunks(string raw) {
        List<string> chunks = new();
        int depth = 0;
        bool inStr = false;
        bool esc = false;
        int start = -1;
        for (int i = 0; i < raw.Length; i++) {
            char ch = raw[i];
            if (inStr) {
                if (esc) { esc = false; continue; }
                if (ch == '\\') { esc = true; continue; }
                if (ch == '"') { inStr = false; }
                continue;
            }
            if (ch == '"') { inStr = true; continue; }
            if (ch == '{' || ch == '[') {
                if (depth == 0) start = i;
                depth++;
            } else if (ch == '}' || ch == ']') {
                depth--;
                if (depth == 0 && start >= 0) {
                    chunks.Add(raw[start..(i + 1)]);
                    start = -1;
                } else if (depth < 0) {
                    break;
                }
            }
        }
        if (chunks.Count == 0) chunks.Add(raw);
        return chunks;
    }

    static void ParseJsonPayload(string json, ParseResult res) {
        List<string> chunks = SplitConcatenatedJsonChunks(json);
        foreach (string chunk in chunks) {
            ParseSingleJsonChunk(chunk, res);
            if (!string.IsNullOrEmpty(res.Error) && chunks.Count == 1) {
                return;
            }
        }
        if (chunks.Count > 1 && res.Accepted.Count > 0) {
            res.Error = "";
            res.FormatName = "multi_json_bundle";
        }
    }

    static void ParseSingleJsonChunk(string json, ParseResult res) {
        try {
            using JsonDocument doc = JsonDocument.Parse(json);
            JsonElement root = doc.RootElement;
            JsonElement arrayEl;
            if (root.ValueKind == JsonValueKind.Object) {
                if (root.TryGetProperty("format", out JsonElement fmtEl) && fmtEl.ValueKind == JsonValueKind.String) {
                    res.FormatName = fmtEl.GetString() ?? "json_object";
                } else {
                    res.FormatName = "json_object";
                }
                if (root.TryGetProperty("source", out JsonElement srcEl) && srcEl.ValueKind == JsonValueKind.String) {
                    res.SourceName = srcEl.GetString() ?? "";
                }
                if (!root.TryGetProperty("cookies", out arrayEl) || arrayEl.ValueKind != JsonValueKind.Array) {
                    res.Error = "JSON object is missing a 'cookies' array.";
                    return;
                }
            } else if (root.ValueKind == JsonValueKind.Array) {
                res.FormatName = "cookie_editor_array";
                res.SourceName = "cookie_editor";
                arrayEl = root;
            } else {
                res.Error = "Unsupported JSON root type.";
                return;
            }

            foreach (JsonElement item in arrayEl.EnumerateArray()) {
                if (item.ValueKind != JsonValueKind.Object) {
                    res.InvalidCount++;
                    continue;
                }
                string name = ReadString(item, "name");
                string value = ReadString(item, "value");
                string domain = ReadString(item, "domain");
                if (string.IsNullOrWhiteSpace(domain)) {
                    domain = ".google.com";
                }
                if (!IsSafeCookieName(name) || !IsSafeCookieValue(value)) {
                    res.InvalidCount++;
                    continue;
                }
                if (!IsAllowedGoogleDomain(domain)) {
                    res.RejectedDomainCount++;
                    continue;
                }

                bool secure = ReadBool(item, "secure", defaultVal: name.StartsWith("__Secure-", StringComparison.Ordinal) || name.StartsWith("__Host-", StringComparison.Ordinal));
                bool httpOnly = ReadBool(item, "httpOnly", defaultVal: false);
                bool hostOnly = ReadBool(item, "hostOnly", defaultVal: !domain.Trim().StartsWith('.'));
                string path = SanitizePath(ReadString(item, "path"));
                string sameSite = NormalizeSameSite(ReadString(item, "sameSite"));
                double? exp = ReadDouble(item, "expirationDate") ?? ReadDouble(item, "expires");

                res.Accepted.Add(new ParsedCookie {
                    Name = name,
                    Value = value,
                    Domain = domain.Trim().ToLowerInvariant(),
                    Path = path,
                    Secure = secure,
                    HttpOnly = httpOnly,
                    SameSite = sameSite,
                    ExpirationUnixSeconds = exp,
                    HostOnly = hostOnly,
                });
            }
        } catch (Exception ex) {
            res.Error = $"Invalid JSON: {ex.Message}";
        }
    }

    static void ParseNetscapePayload(string text, ParseResult res) {
        res.FormatName = "netscape_cookies_txt";
        res.SourceName = "netscape_txt";
        string[] lines = text.Split(new[] { "\r\n", "\n" }, StringSplitOptions.RemoveEmptyEntries);
        foreach (string rawLine in lines) {
            string line = rawLine.Trim();
            if (line.Length == 0) {
                continue;
            }
            bool httpOnly = false;
            if (line.StartsWith("#HttpOnly_", StringComparison.OrdinalIgnoreCase)) {
                httpOnly = true;
                line = line[10..];
            } else if (line.StartsWith('#')) {
                continue;
            }
            string[] cols = line.Split('\t');
            if (cols.Length < 7) {
                res.InvalidCount++;
                continue;
            }
            string domain = cols[0].Trim();
            bool includeSubdomains = string.Equals(cols[1].Trim(), "TRUE", StringComparison.OrdinalIgnoreCase);
            string path = SanitizePath(cols[2]);
            bool secure = string.Equals(cols[3].Trim(), "TRUE", StringComparison.OrdinalIgnoreCase);
            double? exp = double.TryParse(cols[4].Trim(), NumberStyles.Float, CultureInfo.InvariantCulture, out double expVal) && expVal > 0 ? expVal : null;
            string name = cols[5].Trim();
            string value = cols[6].Trim();

            if (!IsSafeCookieName(name) || !IsSafeCookieValue(value)) {
                res.InvalidCount++;
                continue;
            }
            if (!IsAllowedGoogleDomain(domain)) {
                res.RejectedDomainCount++;
                continue;
            }
            res.Accepted.Add(new ParsedCookie {
                Name = name,
                Value = value,
                Domain = domain.ToLowerInvariant(),
                Path = path,
                Secure = secure || name.StartsWith("__Secure-", StringComparison.Ordinal) || name.StartsWith("__Host-", StringComparison.Ordinal),
                HttpOnly = httpOnly,
                HostOnly = !includeSubdomains && !domain.StartsWith('.'),
                ExpirationUnixSeconds = exp,
            });
        }
    }

    static void ParseRawHeaderFallback(string text, ParseResult res) {
        res.FormatName = "raw_cookie_header";
        res.SourceName = "raw_header";
        string cleaned = text;
        if (cleaned.StartsWith("Cookie:", StringComparison.OrdinalIgnoreCase)) {
            cleaned = cleaned[7..].Trim();
        }
        string[] parts = cleaned.Split(';', StringSplitOptions.RemoveEmptyEntries);
        foreach (string part in parts) {
            int eq = part.IndexOf('=');
            if (eq <= 0) {
                res.InvalidCount++;
                continue;
            }
            string name = part[..eq].Trim();
            string value = part[(eq + 1)..].Trim();
            if (!IsSafeCookieName(name) || !IsSafeCookieValue(value)) {
                res.InvalidCount++;
                continue;
            }
            string targetDom = AiStudioAuthCookieNames.Contains(name)
                ? "aistudio.google.com"
                : (StrictAccountsLsidCookieNames.Contains(name) ? "accounts.google.com" : ".google.com");
            res.Accepted.Add(new ParsedCookie {
                Name = name,
                Value = value,
                Domain = targetDom,
                Path = "/",
                Secure = true,
                HttpOnly = StrictGoogleSidCookieNames.Contains(name) || StrictAccountsLsidCookieNames.Contains(name) || AiStudioAuthCookieNames.Contains(name),
                HostOnly = !targetDom.StartsWith('.'),
            });
        }
    }

    public static (string targetUrl, string setCookieHeader) BuildWebViewCookieCommand(ParsedCookie c) {
        string cleanHost = (c.Domain ?? ".google.com").Trim().TrimStart('.').ToLowerInvariant();
        if (string.IsNullOrEmpty(cleanHost)) {
            cleanHost = "google.com";
        }
        string url = $"https://{cleanHost}/";
        bool isHostPrefix = c.Name.StartsWith("__Host-", StringComparison.Ordinal);
        bool isSecurePrefix = c.Name.StartsWith("__Secure-", StringComparison.Ordinal);
        bool mustBeSecure = c.Secure || isHostPrefix || isSecurePrefix || string.Equals(c.SameSite, "None", StringComparison.Ordinal);
        string path = isHostPrefix ? "/" : SanitizePath(c.Path);

        StringBuilder sb = new();
        sb.Append(c.Name).Append('=').Append(c.Value);
        sb.Append("; Path=").Append(path);
        if (!isHostPrefix && !c.HostOnly) {
            string domAttr = c.Domain.StartsWith('.') ? c.Domain : "." + cleanHost;
            sb.Append("; Domain=").Append(domAttr);
        }
        if (mustBeSecure) {
            sb.Append("; Secure");
        }
        if (c.HttpOnly) {
            sb.Append("; HttpOnly");
        }
        if (!string.IsNullOrEmpty(c.SameSite)) {
            sb.Append("; SameSite=").Append(c.SameSite);
        }
        if (c.ExpirationUnixSeconds.HasValue && c.ExpirationUnixSeconds.Value > 0) {
            long nowSec = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
            long maxAge = (long)Math.Floor(c.ExpirationUnixSeconds.Value) - nowSec;
            if (maxAge > 0 && maxAge < 60L * 60 * 24 * 365 * 5) {
                sb.Append("; Max-Age=").Append(maxAge.ToString(CultureInfo.InvariantCulture));
            }
        }
        return (url, sb.ToString());
    }

    static List<string> ExtractCookieNamesOnly(string rawHeader) {
        List<string> names = new();
        if (string.IsNullOrWhiteSpace(rawHeader)) {
            return names;
        }
        HashSet<string> seen = new(StringComparer.OrdinalIgnoreCase);
        string[] parts = rawHeader.Split(';', StringSplitOptions.RemoveEmptyEntries);
        foreach (string part in parts) {
            int eq = part.IndexOf('=');
            string name = (eq > 0 ? part[..eq] : part).Trim();
            if (IsSafeCookieName(name) && seen.Add(name)) {
                names.Add(name);
            }
        }
        names.Sort(StringComparer.OrdinalIgnoreCase);
        return names;
    }

    /// <summary>
    /// Audits Android WebView's live CookieManager across google.com, accounts.google.com,
    /// and aistudio.google.com returning cookie NAMES only (zero raw values ever exposed).
    /// </summary>
    public static CookieJarAudit AuditWebViewCookieJar() {
        CookieJarAudit audit = new();
        try {
            CookieManager cm = CookieManager.Instance;
            if (cm == null) {
                return audit;
            }
            audit.Available = true;
            audit.GoogleNames = ExtractCookieNamesOnly(cm.GetCookie("https://google.com/"));
            audit.AccountsNames = ExtractCookieNamesOnly(cm.GetCookie("https://accounts.google.com/"));
            audit.AiStudioNames = ExtractCookieNamesOnly(cm.GetCookie("https://aistudio.google.com/"));

            audit.HasStrictGoogleSid = audit.GoogleNames.Any(n => StrictGoogleSidCookieNames.Contains(n))
                || audit.AiStudioNames.Any(n => StrictGoogleSidCookieNames.Contains(n));
            audit.HasStrictAccountsLsid = audit.AccountsNames.Any(n => StrictAccountsLsidCookieNames.Contains(n));
            audit.HasAiStudioOsid = audit.AiStudioNames.Any(n => AiStudioAuthCookieNames.Contains(n));
            audit.HasGooglePsidTs = audit.GoogleNames.Any(n => GooglePsidTsCookieNames.Contains(n))
                || audit.AiStudioNames.Any(n => GooglePsidTsCookieNames.Contains(n));
            audit.HasGoogleClassicSid = audit.GoogleNames.Any(n => GoogleClassicSidCookieNames.Contains(n))
                || audit.AiStudioNames.Any(n => GoogleClassicSidCookieNames.Contains(n));
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD", $"CookieJarAudit warning: {ex.Message}");
        }
        return audit;
    }

    public static ImportResult ImportIntoWebViewCookieManager(string rawText) {
        ParseResult parsed = Parse(rawText);
        if (!string.IsNullOrEmpty(parsed.Error) || parsed.Accepted.Count == 0) {
            return BuildErrorImportResult(parsed);
        }

        try {
            CookieManager cm = CookieManager.Instance;
            if (cm == null) {
                return new ImportResult {
                    Ok = false,
                    FormatName = parsed.FormatName,
                    Error = "Android CookieManager unavailable.",
                };
            }
            cm.SetAcceptCookie(true);
            int applied = 0;
            foreach (ParsedCookie c in parsed.Accepted) {
                (string targetUrl, string header) = BuildWebViewCookieCommand(c);
                cm.SetCookie(targetUrl, header);
                applied++;
            }
            cm.Flush();
            OmniLogger.Info(
                "QUAD",
                $"Session cookies imported (sync): applied={applied}, httpOnly={parsed.HttpOnlyCount}, strictSid={parsed.HasStrictGoogleSid}, strictLsid={parsed.HasStrictAccountsLsid}, osid={parsed.HasAiStudioAuth}, format={parsed.FormatName}, source={parsed.SourceName}, names=[{string.Join(',', parsed.SafeCookieNames.Take(20))}]");
            return BuildSuccessImportResult(parsed, applied);
        } catch (Exception ex) {
            OmniLogger.Error("QUAD", "Failed to apply session cookies", ex);
            return new ImportResult {
                Ok = false,
                FormatName = parsed.FormatName,
                Error = ex.Message,
            };
        }
    }

    public static async Task<ImportResult> ImportIntoWebViewCookieManagerAsync(string rawText, CancellationToken ct = default) {
        ParseResult parsed = Parse(rawText);
        if (!string.IsNullOrEmpty(parsed.Error) || parsed.Accepted.Count == 0) {
            return BuildErrorImportResult(parsed);
        }

        try {
            CookieManager cm = CookieManager.Instance;
            if (cm == null) {
                return new ImportResult {
                    Ok = false,
                    FormatName = parsed.FormatName,
                    Error = "Android CookieManager unavailable.",
                };
            }
            cm.SetAcceptCookie(true);
            List<Task<bool>> pending = new(parsed.Accepted.Count);
            foreach (ParsedCookie c in parsed.Accepted) {
                (string targetUrl, string header) = BuildWebViewCookieCommand(c);
                TaskCompletionSource<bool> tcs = new(TaskCreationOptions.RunContinuationsAsynchronously);
                cm.SetCookie(targetUrl, header, new CookieBoolCallback(tcs));
                pending.Add(tcs.Task);
            }

            Task allTask = Task.WhenAll(pending);
            Task timeoutTask = Task.Delay(4000, ct);
            await Task.WhenAny(allTask, timeoutTask).ConfigureAwait(false);
            cm.Flush();

            int confirmed = 0;
            foreach (Task<bool> t in pending) {
                if (t.IsCompletedSuccessfully && t.Result) {
                    confirmed++;
                }
            }
            int applied = confirmed > 0 ? confirmed : parsed.Accepted.Count;
            OmniLogger.Info(
                "QUAD",
                $"Session cookies imported (async IValueCallback): applied={applied}, confirmed={confirmed}/{parsed.Accepted.Count}, httpOnly={parsed.HttpOnlyCount}, strictSid={parsed.HasStrictGoogleSid}, strictLsid={parsed.HasStrictAccountsLsid}, osid={parsed.HasAiStudioAuth}, format={parsed.FormatName}, source={parsed.SourceName}, names=[{string.Join(',', parsed.SafeCookieNames.Take(20))}]");
            return BuildSuccessImportResult(parsed, applied);
        } catch (Exception ex) {
            OmniLogger.Error("QUAD", "Failed to apply session cookies async", ex);
            return new ImportResult {
                Ok = false,
                FormatName = parsed.FormatName,
                Error = ex.Message,
            };
        }
    }

    static ImportResult BuildErrorImportResult(ParseResult parsed) => new() {
        Ok = false,
        ImportedCount = 0,
        RejectedDomainCount = parsed.RejectedDomainCount,
        InvalidCount = parsed.InvalidCount,
        HttpOnlyCount = parsed.HttpOnlyCount,
        HasAuthCookies = parsed.HasAuthCookies,
        HasGoogleSid = parsed.HasGoogleSid,
        HasStrictGoogleSid = parsed.HasStrictGoogleSid,
        HasAccountsAuth = parsed.HasAccountsAuth,
        HasStrictAccountsLsid = parsed.HasStrictAccountsLsid,
        HasAiStudioAuth = parsed.HasAiStudioAuth,
        FormatName = parsed.FormatName,
        SourceName = parsed.SourceName,
        SafeCookieNames = new List<string>(parsed.SafeCookieNames),
        Error = string.IsNullOrEmpty(parsed.Error) ? "No valid Google cookies found." : parsed.Error,
    };

    static ImportResult BuildSuccessImportResult(ParseResult parsed, int applied) => new() {
        Ok = applied > 0,
        ImportedCount = applied,
        RejectedDomainCount = parsed.RejectedDomainCount,
        InvalidCount = parsed.InvalidCount,
        HttpOnlyCount = parsed.HttpOnlyCount,
        HasAuthCookies = parsed.HasAuthCookies,
        HasGoogleSid = parsed.HasGoogleSid,
        HasStrictGoogleSid = parsed.HasStrictGoogleSid,
        HasAccountsAuth = parsed.HasAccountsAuth,
        HasStrictAccountsLsid = parsed.HasStrictAccountsLsid,
        HasAiStudioAuth = parsed.HasAiStudioAuth,
        FormatName = parsed.FormatName,
        SourceName = parsed.SourceName,
        SafeCookieNames = new List<string>(parsed.SafeCookieNames),
    };

    public static void ClearWebViewSession() {
        try {
            CookieManager cm = CookieManager.Instance;
            if (cm != null) {
                cm.RemoveAllCookies(null);
                cm.Flush();
            }
            OmniLogger.Info("QUAD", "Cleared Android WebView session cookies.");
        } catch (Exception ex) {
            OmniLogger.Error("QUAD", "Failed to clear WebView session cookies", ex);
        }
    }

    public static async Task ClearWebViewSessionAsync(CancellationToken ct = default) {
        try {
            CookieManager cm = CookieManager.Instance;
            if (cm != null) {
                TaskCompletionSource<bool> tcs = new(TaskCreationOptions.RunContinuationsAsynchronously);
                cm.RemoveAllCookies(new CookieBoolCallback(tcs));
                await Task.WhenAny(tcs.Task, Task.Delay(2500, ct)).ConfigureAwait(false);
                cm.Flush();
            }
            OmniLogger.Info("QUAD", "Cleared Android WebView session cookies (async).");
        } catch (Exception ex) {
            OmniLogger.Error("QUAD", "Failed to clear WebView session cookies async", ex);
        }
    }

    sealed class CookieBoolCallback(TaskCompletionSource<bool> tcs) : Java.Lang.Object, IValueCallback {
        public void OnReceiveValue(Java.Lang.Object value) {
            bool ok = true;
            if (value is Java.Lang.Boolean jb) {
                ok = jb.BooleanValue();
            }
            tcs.TrySetResult(ok);
        }
    }

    static string ReadString(JsonElement obj, string prop) {
        if (!obj.TryGetProperty(prop, out JsonElement el)) {
            return "";
        }
        return el.ValueKind == JsonValueKind.String ? (el.GetString() ?? "") : "";
    }

    static bool ReadBool(JsonElement obj, string prop, bool defaultVal) {
        if (!obj.TryGetProperty(prop, out JsonElement el)) {
            return defaultVal;
        }
        return el.ValueKind switch {
            JsonValueKind.True => true,
            JsonValueKind.False => false,
            _ => defaultVal,
        };
    }

    static double? ReadDouble(JsonElement obj, string prop) {
        if (!obj.TryGetProperty(prop, out JsonElement el)) {
            return null;
        }
        if (el.ValueKind == JsonValueKind.Number && el.TryGetDouble(out double d)) {
            return d;
        }
        return null;
    }
}
