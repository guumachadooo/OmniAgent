using System.Collections.Concurrent;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;

namespace OmniAgentAndroid.Services;

public sealed class QuadTileInfo {
    public int Index { get; init; }
    public string Url { get; init; } = "";
    public string ConvId { get; init; } = "";
    public string Title { get; init; } = "";
    public bool Connected { get; init; }
    public bool QuotaExhausted { get; init; }
    public int SyncedTurns { get; init; }
    public int SyncedThoughts { get; init; }
    public int SyncUpdates { get; init; }
    public string LastSyncUtc { get; init; } = "";
}

public sealed class QuadBridgeSnapshot {
    public bool MirrorEnabled { get; init; }
    public bool AutoFailoverEnabled { get; init; }
    public bool HasPairSecret { get; init; }
    public string CloudStatus { get; init; } = "idle";
    public string LocalStatus { get; init; } = "idle";
    public int TotalSyncedTurns { get; init; }
    public int TotalSyncedThoughts { get; init; }
    public int TotalSyncUpdates { get; init; }
    public int ConnectedTiles { get; init; }
    public int ZoomPercent { get; init; }
    public bool UseDesktopUa { get; init; }
    public int ExpandedTileIndex { get; init; } = -1;
    public string LastError { get; init; } = "";
    public string LastSyncUtc { get; init; } = "";
}

public interface IQuadActivityHost {
    void OnBridgeSnapshotChanged(QuadBridgeSnapshot snapshot);
    void OnAuthExpiredDetected(int slotIndex, int httpStatus, string detail);
    void DispatchPromptToTile(int slotIndex, string promptText, string reason);
    void DispatchOpenUrlOnTile(int slotIndex, string url);
    void DispatchSetZoomPercent(int zoomPercent);
    void DispatchSetDesktopMode(bool desktopMode, int? zoomPercent, bool reload);
    void DispatchExpandTile(int slotIndex, bool closeOthers = false);
    void DispatchReloadTile(int slotIndex);
    void DispatchRequestXrayAll();
    void DispatchForceSyncAll();
    void DispatchTileRpcCommand(int slotIndex, string requestId, string commandName, string argsJson, string fallbackJs);
    QuadTileInfo[] GetTileInfosSnapshot();
    int CurrentZoomPercent { get; }
    bool CurrentUseDesktopUa { get; }
    int CurrentExpandedTileIndex { get; }
}

/// <summary>
/// Single unified native C# coordinator &amp; Cloudflare communicator shared by all 4 WebViews
/// in <see cref="QuadAiStudioActivity"/>.
/// Receives redacted DOM/stream events over Android <c>WebMessagePort</c> (zero secrets in JS),
/// encrypts using <see cref="OmniCrypto"/> (v4 E2E), dual-writes directly to Cloudflare DO
/// (<c>/v1/transcript/{append,xray}</c>) and optional local Termux (<c>127.0.0.1:47921</c>),
/// handles automatic quota failover ("." to next tile), and exposes remote agent control hooks
/// for <see cref="OmniAgentForegroundService"/>.
/// </summary>
public sealed class QuadAiStudioBridgeService : IDisposable {
    static readonly string SourceTag = $"omniagent-quad/{ResolveRuntimeVersion()}";

    static string ResolveRuntimeVersion() {
        try {
            Android.Content.Context ctx = Android.App.Application.Context;
            if (ctx?.PackageManager != null && !string.IsNullOrEmpty(ctx.PackageName)) {
                Android.Content.PM.PackageInfo? info = OperatingSystem.IsAndroidVersionAtLeast(33)
                    ? ctx.PackageManager.GetPackageInfo(ctx.PackageName, Android.Content.PM.PackageManager.PackageInfoFlags.Of(0L))
#pragma warning disable CA1422
                    : ctx.PackageManager.GetPackageInfo(ctx.PackageName, 0);
#pragma warning restore CA1422
                if (!string.IsNullOrWhiteSpace(info?.VersionName)) {
                    return info.VersionName;
                }
            }
        } catch {
            // Fallback to compile-time version
        }
        return "2.3.34";
    }

    static readonly object activeLock = new();
    static QuadAiStudioBridgeService activeInstance;

    static readonly HttpClient cloudHttp = new() { Timeout = TimeSpan.FromSeconds(16) };
    static readonly HttpClient localHttp = new() { Timeout = TimeSpan.FromSeconds(3) };

    readonly OmniSettingsStore store;
    readonly IQuadActivityHost host;
    readonly CancellationTokenSource cts = new();
    readonly ConcurrentDictionary<string, string> sentHashes = new(StringComparer.Ordinal);
    readonly ConcurrentDictionary<string, int> sentThinkingLens = new(StringComparer.Ordinal);
    readonly ConcurrentDictionary<string, int> sentTextLens = new(StringComparer.Ordinal);
    readonly ConcurrentDictionary<string, string> thoughtVault = new(StringComparer.Ordinal);
    readonly SlotTelemetry[] slotState = [new(0), new(1), new(2), new(3)];
    readonly SemaphoreSlim[] slotSyncGates = [new(1, 1), new(1, 1), new(1, 1), new(1, 1)];
    readonly ConcurrentDictionary<string, TaskCompletionSource<JsonElement>> pendingRpc = new(StringComparer.Ordinal);

    string cloudStatus = "idle";
    string localStatus = "idle";
    string lastError = "";
    string lastSyncUtc = "";
    int totalSyncedTurns;
    int totalSyncedThoughts;
    int totalSyncUpdates;
    long lastHandledPokeTs;
    bool disposed;

    sealed class SlotTelemetry(int index) {
        public int Index { get; } = index;
        public string ConvId = "";
        public string Title = "";
        public string UrlPath = "";
        public bool Connected;
        public bool QuotaExhausted;
        public int SyncedTurns;
        public int SyncedThoughts;
        public int SyncUpdates;
        public string LastSyncUtc = "";
    }

    public QuadAiStudioBridgeService(OmniSettingsStore store, IQuadActivityHost host) {
        this.store = store;
        this.host = host;
        lock (activeLock) {
            activeInstance = this;
        }
        _ = Task.Run(() => RunMeshSignalLoopAsync(cts.Token));
        NotifyHostSnapshot();
    }

    public void MarkTileDisconnected(int slotIndex) {
        if (slotIndex < 0 || slotIndex >= slotState.Length) {
            return;
        }
        slotState[slotIndex].Connected = false;
        NotifyHostSnapshot();
    }

    public void NotifySettingsChanged() => NotifyHostSnapshot();

    public QuadTileInfo BuildTileInfo(int slotIndex, string currentUrl) {
        if (slotIndex < 0 || slotIndex >= slotState.Length) {
            return new QuadTileInfo { Index = slotIndex, Url = currentUrl ?? "" };
        }
        SlotTelemetry s = slotState[slotIndex];
        return new QuadTileInfo {
            Index = slotIndex,
            Url = currentUrl ?? "",
            ConvId = s.ConvId,
            Title = s.Title,
            Connected = s.Connected,
            QuotaExhausted = s.QuotaExhausted,
            SyncedTurns = s.SyncedTurns,
            SyncedThoughts = s.SyncedThoughts,
            SyncUpdates = s.SyncUpdates,
            LastSyncUtc = s.LastSyncUtc,
        };
    }

    public QuadBridgeSnapshot GetSnapshot() {
        int connected = 0;
        for (int i = 0; i < slotState.Length; i++) {
            if (slotState[i].Connected) {
                connected++;
            }
        }
        return new QuadBridgeSnapshot {
            MirrorEnabled = store.QuadMirrorEnabled,
            AutoFailoverEnabled = store.QuadAutoFailoverEnabled,
            HasPairSecret = store.HasPairSecret,
            CloudStatus = cloudStatus,
            LocalStatus = localStatus,
            TotalSyncedTurns = totalSyncedTurns,
            TotalSyncedThoughts = totalSyncedThoughts,
            TotalSyncUpdates = totalSyncUpdates,
            ConnectedTiles = connected,
            ZoomPercent = host.CurrentZoomPercent,
            UseDesktopUa = host.CurrentUseDesktopUa,
            ExpandedTileIndex = host.CurrentExpandedTileIndex,
            LastError = lastError,
            LastSyncUtc = lastSyncUtc,
        };
    }

    public void HandleJsMessage(int slotIndex, string rawJson) {
        if (disposed || slotIndex < 0 || slotIndex >= slotState.Length || string.IsNullOrWhiteSpace(rawJson)) {
            return;
        }
        _ = Task.Run(() => ProcessJsMessageAsync(slotIndex, rawJson, cts.Token));
    }

    async Task ProcessJsMessageAsync(int slotIndex, string rawJson, CancellationToken ct) {
        try {
            using JsonDocument doc = JsonDocument.Parse(rawJson);
            JsonElement root = doc.RootElement;
            string msgType = GetStr(root, "type");
            SlotTelemetry slot = slotState[slotIndex];
            slot.Connected = true;

            if (msgType == "hello") {
                slot.ConvId = GetStr(root, "convId");
                slot.UrlPath = GetStr(root, "urlPath");
                NotifyHostSnapshot();
                return;
            }

            if (msgType == "quota_exhausted") {
                string convId = GetStr(root, "convId");
                slot.ConvId = convId;
                slot.QuotaExhausted = true;
                OmniSettingsStore.AppendActivity("QUAD", $"Tile T{slotIndex + 1} hit AI Studio quota ({convId}).");
                NotifyHostSnapshot();
                if (store.QuadAutoFailoverEnabled) {
                    int nextSlot = (slotIndex + 1) % 4;
                    OmniSettingsStore.AppendActivity("QUAD", $"Auto-failover: sending \".\" to Tile T{nextSlot + 1}.");
                    host.DispatchPromptToTile(nextSlot, ".", "QUOTA_FAILOVER");
                }
                return;
            }

            if (msgType == "auth_expired") {
                int stCode = root.TryGetProperty("status", out JsonElement stEl) && stEl.ValueKind == JsonValueKind.Number ? stEl.GetInt32() : 401;
                string snippet = GetStr(root, "snippet");
                OmniSettingsStore.AppendActivity("QUAD_AUTH", $"Tile T{slotIndex + 1} HTTP {stCode} auth expired: {snippet}");
                host.OnAuthExpiredDetected(slotIndex, stCode, snippet);
                return;
            }

            if (msgType == "rpc_result") {
                string reqId = GetStr(root, "requestId");
                if (!string.IsNullOrEmpty(reqId) && pendingRpc.TryRemove(reqId, out TaskCompletionSource<JsonElement> tcs)) {
                    if (root.TryGetProperty("result", out JsonElement resEl)) {
                        tcs.TrySetResult(resEl.Clone());
                    } else {
                        tcs.TrySetResult(root.Clone());
                    }
                }
                return;
            }

            if (!store.QuadMirrorEnabled) {
                return;
            }

            if (msgType == "xray_report") {
                if (root.TryGetProperty("report", out JsonElement reportEl)) {
                    await UploadXrayAsync(reportEl.Clone(), ct).ConfigureAwait(false);
                }
                return;
            }

            if (msgType == "sync_turns") {
                SemaphoreSlim gate = slotSyncGates[slotIndex];
                if (!await gate.WaitAsync(TimeSpan.FromSeconds(18), ct).ConfigureAwait(false)) {
                    OmniLogger.Warn("QUAD_BRIDGE", $"Skipped overlapping sync_turns on T{slotIndex + 1} (gate busy >18s).");
                    return;
                }
                try {
                    await UploadTurnsAsync(slotIndex, root, ct).ConfigureAwait(false);
                } finally {
                    gate.Release();
                }
            }
        } catch (Exception ex) {
            lastError = ex.Message;
            OmniLogger.Warn("QUAD_BRIDGE", $"Bridge message error (T{slotIndex + 1}): {ex.Message}");
            NotifyHostSnapshot();
        }
    }

    async Task UploadXrayAsync(JsonElement reportEl, CancellationToken ct) {
        string pairHex = store.LoadPairSecretHex();
        string relayUrl = (store.RelayUrl ?? "").Trim().TrimEnd('/');
        if (string.IsNullOrEmpty(pairHex)) {
            cloudStatus = "no_key";
            NotifyHostSnapshot();
            return;
        }
        object envelope = OmniCrypto.EncryptEnvelope(pairHex, "transcript:xray", reportEl);
        string devHash = OmniCrypto.ComputeDeviceHash(pairHex);
        string agentKey = OmniCrypto.ComputeAgentKey(pairHex);
        string localKey = OmniCrypto.ComputeLocalFsKey(pairHex);

        Task<bool> cloudTask = !string.IsNullOrEmpty(relayUrl)
            ? PostJsonAsync(
                cloudHttp,
                $"{relayUrl}/v1/transcript/xray",
                new Dictionary<string, string> { ["X-Device-Hash"] = devHash, ["X-Agent-Key"] = agentKey },
                new { source = SourceTag, schemaVersion = 2, envelope },
                ct)
            : Task.FromResult(false);

        Task<bool> localTask = PostJsonAsync(
            localHttp,
            $"http://127.0.0.1:{store.LocalFsPort}/local/transcript/xray",
            new Dictionary<string, string> { ["X-Omni-Local-Key"] = localKey },
            new { source = SourceTag, schemaVersion = 2, report = reportEl, envelope },
            ct);

        bool[] res = await Task.WhenAll(cloudTask, localTask).ConfigureAwait(false);
        cloudStatus = res[0] ? "ok" : (string.IsNullOrEmpty(relayUrl) ? "idle" : "error");
        localStatus = res[1] ? "ok" : "offline";
        if (res[0] || res[1]) {
            lastError = "";
            lastSyncUtc = DateTime.UtcNow.ToString("O");
        }
        NotifyHostSnapshot();
    }

    async Task UploadTurnsAsync(int slotIndex, JsonElement root, CancellationToken ct) {
        string pairHex = store.LoadPairSecretHex();
        string relayUrl = (store.RelayUrl ?? "").Trim().TrimEnd('/');
        if (string.IsNullOrEmpty(pairHex)) {
            cloudStatus = "no_key";
            NotifyHostSnapshot();
            return;
        }

        string convId = GetStr(root, "convId");
        if (string.IsNullOrWhiteSpace(convId)) {
            return;
        }
        string title = ScrubActivePairSecret(GetStr(root, "title"), pairHex);
        string urlPath = GetStr(root, "urlPath");
        string accountSlot = GetStr(root, "accountSlot");
        if (string.IsNullOrWhiteSpace(accountSlot)) {
            accountSlot = $"u{slotIndex}";
        }

        SlotTelemetry slot = slotState[slotIndex];
        if (!string.IsNullOrEmpty(slot.ConvId) && !string.Equals(slot.ConvId, convId, StringComparison.Ordinal)) {
            slot.QuotaExhausted = false;
        }
        slot.ConvId = convId;
        slot.Title = title;
        slot.UrlPath = urlPath;

        if (!root.TryGetProperty("turns", out JsonElement turnsEl) || turnsEl.ValueKind != JsonValueKind.Array) {
            return;
        }

        object timelineObj = root.TryGetProperty("timeline", out JsonElement tlEl) && tlEl.ValueKind == JsonValueKind.Array
            ? tlEl.Clone()
            : Array.Empty<object>();

        List<object> cloudEvents = [];
        List<object> localEvents = [];
        List<(string CacheKey, string Hash, int ThinkingLen, int TextLen, bool IsNewTurn, bool IsNewThought)> pendingMarks = [];
        int newTurnsCount = 0;
        int newThoughtsCount = 0;
        bool anyCleanModelProgress = false;

        foreach (JsonElement turn in turnsEl.EnumerateArray()) {
            string eventId = GetStr(turn, "eventId");
            if (string.IsNullOrWhiteSpace(eventId)) {
                continue;
            }
            string role = GetStr(turn, "role");
            string kind = GetStr(turn, "kind");
            string source = GetStr(turn, "source");
            int idx = turn.TryGetProperty("index", out JsonElement idxEl) && idxEl.TryGetInt32(out int iv) ? iv : 0;
            bool quotaInt = turn.TryGetProperty("quotaInterrupted", out JsonElement qEl) && qEl.ValueKind == JsonValueKind.True;
            string cleanText = ScrubActivePairSecret(GetStr(turn, "text"), pairHex);
            string incomingThinking = ScrubActivePairSecret(GetStr(turn, "thinking"), pairHex);

            string cacheKey = $"{convId}:{eventId}";
            string prevVault = thoughtVault.TryGetValue(cacheKey, out string existingT) ? existingT : "";
            string effectiveThinking = incomingThinking.Length >= prevVault.Length ? incomingThinking : prevVault;
            if (!string.IsNullOrEmpty(effectiveThinking)) {
                thoughtVault[cacheKey] = effectiveThinking;
            }

            int prevSentThinkingLen = sentThinkingLens.TryGetValue(cacheKey, out int ptl) ? ptl : 0;
            int prevSentTextLen = sentTextLens.TryGetValue(cacheKey, out int pxl) ? pxl : 0;
            if (prevSentThinkingLen > 0 && effectiveThinking.Length < prevSentThinkingLen && !quotaInt && cleanText.Length <= prevSentTextLen) {
                continue;
            }

            List<string> tools = [];
            if (turn.TryGetProperty("tools", out JsonElement toolsEl) && toolsEl.ValueKind == JsonValueKind.Array) {
                foreach (JsonElement te in toolsEl.EnumerateArray()) {
                    string ts = te.GetString() ?? "";
                    if (!string.IsNullOrWhiteSpace(ts)) {
                        tools.Add(ScrubActivePairSecret(ts, pairHex));
                    }
                }
            }

            string contentHash = OmniCrypto.Sha256Hex(
                $"{role}|{kind}|{cleanText}|{effectiveThinking}|{(quotaInt ? 1 : 0)}|{string.Join(",", tools)}");
            if (sentHashes.TryGetValue(cacheKey, out string prevHash) && prevHash == contentHash) {
                continue;
            }

            long tsMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
            object payload = new {
                v = 2,
                convId,
                eventId,
                index = idx,
                role,
                kind,
                source,
                text = cleanText,
                thinking = effectiveThinking,
                tools,
                quotaInterrupted = quotaInt,
                timeline = timelineObj,
                accountSlot,
                tsMs,
            };
            object env = OmniCrypto.EncryptEnvelope(pairHex, $"tr:{convId}:{eventId}", payload);

            cloudEvents.Add(new {
                eventId,
                kind,
                contentHash,
                tsMs,
                thinkingChars = effectiveThinking.Length,
                textChars = cleanText.Length,
                replace = true,
                envelope = env,
            });
            localEvents.Add(new {
                eventId,
                kind,
                contentHash,
                tsMs,
                thinkingChars = effectiveThinking.Length,
                textChars = cleanText.Length,
                replace = true,
                envelope = env,
                payload,
            });
            bool isNewTurn = !sentHashes.ContainsKey(cacheKey);
            bool isNewThought = !string.IsNullOrEmpty(effectiveThinking) && prevSentThinkingLen == 0;
            if (!quotaInt && string.Equals(role, "model", StringComparison.OrdinalIgnoreCase) && cleanText.Length > prevSentTextLen) {
                anyCleanModelProgress = true;
            }
            pendingMarks.Add((cacheKey, contentHash, effectiveThinking.Length, cleanText.Length, isNewTurn, isNewThought));
            if (isNewTurn) {
                newTurnsCount++;
            }
            if (isNewThought) {
                newThoughtsCount++;
            }
        }

        if (cloudEvents.Count == 0) {
            return;
        }

        object metaPayload = new {
            title = string.IsNullOrWhiteSpace(title) ? "AI Studio Chat" : title,
            urlPath,
            capturedBy = SourceTag,
            accountSlot,
            updatedAtUtc = DateTime.UtcNow.ToString("O"),
        };
        object metaEnvelope = OmniCrypto.EncryptEnvelope(pairHex, $"tr:{convId}:meta", metaPayload);

        string devHash = OmniCrypto.ComputeDeviceHash(pairHex);
        string agentKey = OmniCrypto.ComputeAgentKey(pairHex);
        string localKey = OmniCrypto.ComputeLocalFsKey(pairHex);

        bool anyOk = false;
        for (int i = 0; i < cloudEvents.Count; i += 25) {
            List<object> cloudBatch = cloudEvents.GetRange(i, Math.Min(25, cloudEvents.Count - i));
            List<object> localBatch = localEvents.GetRange(i, Math.Min(25, localEvents.Count - i));

            Task<bool> cloudTask = !string.IsNullOrEmpty(relayUrl)
                ? PostJsonAsync(
                    cloudHttp,
                    $"{relayUrl}/v1/transcript/append",
                    new Dictionary<string, string> { ["X-Device-Hash"] = devHash, ["X-Agent-Key"] = agentKey },
                    new {
                        convId,
                        metaEnvelope = i == 0 ? metaEnvelope : null,
                        events = cloudBatch,
                    },
                    ct)
                : Task.FromResult(false);

            Task<bool> localTask = PostJsonAsync(
                localHttp,
                $"http://127.0.0.1:{store.LocalFsPort}/local/transcript/append",
                new Dictionary<string, string> { ["X-Omni-Local-Key"] = localKey },
                new {
                    convId,
                    meta = i == 0 ? metaPayload : null,
                    metaEnvelope = i == 0 ? metaEnvelope : null,
                    timeline = i == 0 ? timelineObj : null,
                    events = localBatch,
                },
                ct);

            bool[] res = await Task.WhenAll(cloudTask, localTask).ConfigureAwait(false);
            cloudStatus = res[0] ? "ok" : (string.IsNullOrEmpty(relayUrl) ? "idle" : "error");
            localStatus = res[1] ? "ok" : "offline";
            if (res[0] || res[1]) {
                anyOk = true;
            }
        }

        if (anyOk) {
            foreach ((string cacheKey, string hash, int tLen, int xLen, bool _, bool _) in pendingMarks) {
                sentHashes[cacheKey] = hash;
                if (!sentThinkingLens.TryGetValue(cacheKey, out int curLen) || tLen > curLen) {
                    sentThinkingLens[cacheKey] = tLen;
                }
                if (!sentTextLens.TryGetValue(cacheKey, out int curTxtLen) || xLen > curTxtLen) {
                    sentTextLens[cacheKey] = xLen;
                }
            }
            if (newTurnsCount > 0) {
                Interlocked.Add(ref totalSyncedTurns, newTurnsCount);
                slot.SyncedTurns += newTurnsCount;
            }
            if (newThoughtsCount > 0) {
                Interlocked.Add(ref totalSyncedThoughts, newThoughtsCount);
                slot.SyncedThoughts += newThoughtsCount;
            }
            Interlocked.Add(ref totalSyncUpdates, pendingMarks.Count);
            slot.SyncUpdates += pendingMarks.Count;
            if (anyCleanModelProgress && slot.QuotaExhausted) {
                slot.QuotaExhausted = false;
            }
            string nowUtc = DateTime.UtcNow.ToString("O");
            slot.LastSyncUtc = nowUtc;
            lastSyncUtc = nowUtc;
            lastError = "";
        } else {
            lastError = "Cloud & local transcript upload failed.";
        }
        NotifyHostSnapshot();
    }

    async Task RunMeshSignalLoopAsync(CancellationToken ct) {
        // Single unified poller for all 4 tiles (checks local Termux mesh poke queue when Termux is online).
        while (!ct.IsCancellationRequested) {
            try {
                await Task.Delay(TimeSpan.FromSeconds(8), ct).ConfigureAwait(false);
                if (!store.QuadMirrorEnabled) {
                    continue;
                }
                string pairHex = store.LoadPairSecretHex();
                if (string.IsNullOrEmpty(pairHex)) {
                    continue;
                }
                string localKey = OmniCrypto.ComputeLocalFsKey(pairHex);
                string url = $"http://127.0.0.1:{store.LocalFsPort}/local/mesh/signals?slot=all&afterTs={lastHandledPokeTs}";
                using HttpRequestMessage req = new(HttpMethod.Get, url);
                req.Headers.Add("X-Omni-Local-Key", localKey);
                using HttpResponseMessage resp = await localHttp.SendAsync(req, ct).ConfigureAwait(false);
                if (!resp.IsSuccessStatusCode) {
                    continue;
                }
                localStatus = "ok";
                string raw = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
                using JsonDocument doc = JsonDocument.Parse(raw);
                if (!doc.RootElement.TryGetProperty("signals", out JsonElement sigs) || sigs.ValueKind != JsonValueKind.Array) {
                    continue;
                }
                foreach (JsonElement sig in sigs.EnumerateArray()) {
                    long tsMs = sig.TryGetProperty("tsMs", out JsonElement tsEl) && tsEl.TryGetInt64(out long v) ? v : 0;
                    if (tsMs <= lastHandledPokeTs) {
                        continue;
                    }
                    lastHandledPokeTs = tsMs;
                    string target = GetStr(sig, "targetSlot");
                    string prompt = GetStr(sig, "prompt");
                    if (string.IsNullOrEmpty(prompt)) {
                        prompt = ".";
                    }
                    string reason = GetStr(sig, "reason");
                    if (target == "all" || target == "*") {
                        for (int i = 0; i < 4; i++) {
                            host.DispatchPromptToTile(i, prompt, reason);
                        }
                    } else if (target.Length == 2 && (target[0] == 'u' || target[0] == 'U') && int.TryParse(target[1..], out int slotIdx) && slotIdx is >= 0 and < 4) {
                        host.DispatchPromptToTile(slotIdx, prompt, reason);
                    }
                }
            } catch (OperationCanceledException) {
                break;
            } catch {
                // Termux asleep or offline — Cloudflare direct path remains unaffected
            }
        }
    }

    /// <summary>
    /// Remote native control hook called by <see cref="OmniAgentForegroundService"/> when an agent
    /// sends <c>quad_*</c> commands through Cloudflare Relay.
    /// </summary>
    public async Task<(bool Ok, JsonElement Result, string Error)> ExecuteTileRpcAsync(
        int slotIndex,
        string commandName,
        object argsObj,
        int timeoutMs = 10000) {
        if (disposed) {
            return (false, default, "Quad bridge disposed.");
        }
        if (slotIndex is < 0 or >= 4) {
            return (false, default, "Invalid slot (0..3).");
        }
        string reqId = $"rpc_{DateTimeOffset.UtcNow.ToUnixTimeMilliseconds()}_{Guid.NewGuid():N}"[..28];
        string argsJson = argsObj != null ? JsonSerializer.Serialize(argsObj) : "{}";
        TaskCompletionSource<JsonElement> tcs = new(TaskCreationOptions.RunContinuationsAsynchronously);
        pendingRpc[reqId] = tcs;
        try {
            string fallbackJs = QuadEmbeddedBridgeScript.BuildRpcCommandJs(reqId, commandName, argsJson);
            host.DispatchTileRpcCommand(slotIndex, reqId, commandName, argsJson, fallbackJs);
            using CancellationTokenSource timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(cts.Token);
            timeoutCts.CancelAfter(Math.Clamp(timeoutMs, 1500, 30000));
            using (timeoutCts.Token.Register(() => tcs.TrySetCanceled())) {
                JsonElement res = await tcs.Task.ConfigureAwait(false);
                return (true, res, "");
            }
        } catch (OperationCanceledException) {
            return (false, default, $"Timed out waiting for T{slotIndex + 1} '{commandName}' response ({timeoutMs}ms).");
        } catch (Exception ex) {
            return (false, default, ex.Message);
        } finally {
            pendingRpc.TryRemove(reqId, out _);
        }
    }

    public async Task<(bool Ok, string Status, string Detail)> TriggerNewChatFromUiAsync(int slotIndex) {
        (bool rpcOk, JsonElement res, string err) = await ExecuteTileRpcAsync(
            slotIndex,
            "new_chat",
            new { waitIdleMs = 0, listOnly = false },
            timeoutMs: 12000).ConfigureAwait(false);
        if (!rpcOk) {
            return (false, "rpc_timeout", err);
        }
        bool ok = res.ValueKind == JsonValueKind.Object && res.TryGetProperty("ok", out JsonElement okEl) && okEl.ValueKind == JsonValueKind.True;
        string status = GetStr(res, "status");
        string busyReason = GetStr(res, "busyReason");
        if (ok) {
            OmniSettingsStore.AppendActivity("QUAD", $"Tile T{slotIndex + 1} started new chat ({status}).");
        } else {
            OmniSettingsStore.AppendActivity("QUAD", $"Tile T{slotIndex + 1} new chat skipped ({status}: {busyReason}).");
        }
        return (ok, status, !string.IsNullOrEmpty(busyReason) ? busyReason : status);
    }

    public static async Task<object> ExecuteRemoteCommandAsync(string cmd, JsonElement payload) {
        if (cmd == "quad_cookie_audit") {
            GoogleSessionCookieImporter.CookieJarAudit jar = GoogleSessionCookieImporter.AuditWebViewCookieJar();
            return new {
                ok = true,
                cmd,
                available = jar.Available,
                hasStrictGoogleSid = jar.HasStrictGoogleSid,
                hasStrictAccountsLsid = jar.HasStrictAccountsLsid,
                hasAiStudioOsid = jar.HasAiStudioOsid,
                hasGooglePsidTs = jar.HasGooglePsidTs,
                hasGoogleClassicSid = jar.HasGoogleClassicSid,
                hasCompleteSession = jar.HasCompleteSession,
                hasFullAiStudioSession = jar.HasFullAiStudioSession,
                googleCount = jar.GoogleNames.Count,
                accountsCount = jar.AccountsNames.Count,
                aiStudioCount = jar.AiStudioNames.Count,
                googleNames = jar.GoogleNames,
                accountsNames = jar.AccountsNames,
                aiStudioNames = jar.AiStudioNames,
            };
        }
        QuadAiStudioBridgeService inst;
        lock (activeLock) {
            inst = activeInstance;
        }
        if (inst == null || inst.disposed) {
            return new {
                ok = false,
                cmd,
                quadOpen = false,
                error = "Quad 2x2 AI Studio activity is not currently open in foreground.",
            };
        }

        switch (cmd) {
            case "quad_status": {
                GoogleSessionCookieImporter.CookieJarAudit jar = GoogleSessionCookieImporter.AuditWebViewCookieJar();
                return new {
                    ok = true,
                    cmd,
                    quadOpen = true,
                    bridge = inst.GetSnapshot(),
                    tiles = inst.host.GetTileInfosSnapshot(),
                    cookieJar = new {
                        available = jar.Available,
                        hasStrictGoogleSid = jar.HasStrictGoogleSid,
                        hasStrictAccountsLsid = jar.HasStrictAccountsLsid,
                        hasAiStudioOsid = jar.HasAiStudioOsid,
                        hasGooglePsidTs = jar.HasGooglePsidTs,
                        hasGoogleClassicSid = jar.HasGoogleClassicSid,
                        hasCompleteSession = jar.HasCompleteSession,
                        hasFullAiStudioSession = jar.HasFullAiStudioSession,
                        googleCount = jar.GoogleNames.Count,
                        accountsCount = jar.AccountsNames.Count,
                        aiStudioCount = jar.AiStudioNames.Count,
                    },
                };
            }

            case "quad_send_prompt": {
                int slot = GetInt(payload, "slot", -1);
                string prompt = GetStr(payload, "prompt");
                if (string.IsNullOrEmpty(prompt)) {
                    prompt = ".";
                }
                if (slot is >= 0 and < 4) {
                    inst.host.DispatchPromptToTile(slot, prompt, "REMOTE_AGENT");
                } else {
                    for (int i = 0; i < 4; i++) {
                        inst.host.DispatchPromptToTile(i, prompt, "REMOTE_AGENT");
                    }
                }
                return new { ok = true, cmd, slot, prompt };
            }

            case "quad_open_url": {
                int slot = GetInt(payload, "slot", 0);
                string url = GetStr(payload, "url");
                if (slot is < 0 or >= 4 || (!url.StartsWith("https://", StringComparison.OrdinalIgnoreCase) && !url.StartsWith("http://", StringComparison.OrdinalIgnoreCase))) {
                    return new { ok = false, cmd, error = "Invalid slot (0..3) or URL." };
                }
                inst.host.DispatchOpenUrlOnTile(slot, url);
                return new { ok = true, cmd, slot, url };
            }

            case "quad_set_zoom": {
                int pct = Math.Clamp(GetInt(payload, "zoom", 20), 15, 100);
                inst.host.DispatchSetZoomPercent(pct);
                return new { ok = true, cmd, zoom = pct };
            }

            case "quad_set_desktop": {
                bool desktop = GetBool(payload, "desktop", true);
                int? zoom = null;
                if (payload.ValueKind == JsonValueKind.Object && payload.TryGetProperty("zoom", out JsonElement zEl) && zEl.ValueKind == JsonValueKind.Number && zEl.TryGetInt32(out int zVal)) {
                    zoom = Math.Clamp(zVal, 15, 100);
                }
                bool uaChanged = inst.host.CurrentUseDesktopUa != desktop;
                bool reload = GetBool(payload, "reload", uaChanged);
                inst.host.DispatchSetDesktopMode(desktop, zoom, reload);
                OmniSettingsStore.AppendActivity("QUAD", $"Remote quad_set_desktop: desktop={desktop}, zoom={(zoom?.ToString() ?? "unchanged")}, reload={reload}");
                return new {
                    ok = true,
                    cmd,
                    desktop,
                    uaChanged,
                    reload,
                    zoom = zoom ?? inst.host.CurrentZoomPercent,
                };
            }

            case "quad_expand_tile": {
                int slot = GetInt(payload, "slot", -1);
                bool closeOthers = GetBool(payload, "closeOthers", false);
                if (slot < -1 || slot >= 4) {
                    return new { ok = false, cmd, error = "Invalid slot (-1 for 2x2 grid, or 0..3 for 1x expand)." };
                }
                inst.host.DispatchExpandTile(slot, closeOthers);
                OmniSettingsStore.AppendActivity("QUAD", slot < 0 ? "Remote quad_expand_tile: 2x2 grid" : $"Remote quad_expand_tile: 1x T{slot + 1}");
                return new { ok = true, cmd, slot, expanded = slot >= 0 };
            }

            case "quad_reload": {
                int slot = GetInt(payload, "slot", -1);
                if (slot is >= 0 and < 4) {
                    inst.host.DispatchReloadTile(slot);
                } else {
                    for (int i = 0; i < 4; i++) {
                        inst.host.DispatchReloadTile(i);
                    }
                }
                return new { ok = true, cmd, slot };
            }

            case "quad_xray":
                inst.host.DispatchRequestXrayAll();
                return new { ok = true, cmd, message = "Triggered X-Ray on all 4 tiles." };

            case "quad_inspect_dom": {
                int slot = GetInt(payload, "slot", 0);
                if (slot is < 0 or >= 4) {
                    return new { ok = false, cmd, error = "Invalid slot (0..3)." };
                }
                string mode = GetStr(payload, "mode");
                if (string.IsNullOrEmpty(mode)) {
                    mode = "chat_controls";
                }
                bool peekPlusMenu = GetBool(payload, "peekPlusMenu", false);
                int timeoutMs = Math.Clamp(GetInt(payload, "timeoutMs", 8000), 2000, 15000);
                (bool rpcOk, JsonElement res, string err) = await inst.ExecuteTileRpcAsync(
                    slot,
                    "inspect_dom",
                    new { mode, peekPlusMenu },
                    timeoutMs).ConfigureAwait(false);
                if (!rpcOk) {
                    return new { ok = false, cmd, slot, error = err };
                }
                return new { ok = true, cmd, slot, result = res };
            }

            case "quad_new_chat": {
                int slot = GetInt(payload, "slot", 0);
                if (slot is < 0 or >= 4) {
                    return new { ok = false, cmd, error = "Invalid slot (0..3)." };
                }
                int waitIdleMs = Math.Clamp(GetInt(payload, "waitIdleMs", 0), 0, 15000);
                bool listOnly = GetBool(payload, "listOnly", false);
                int timeoutMs = Math.Clamp(GetInt(payload, "timeoutMs", 12000 + waitIdleMs), 3000, 28000);
                (bool rpcOk, JsonElement res, string err) = await inst.ExecuteTileRpcAsync(
                    slot,
                    "new_chat",
                    new { waitIdleMs, listOnly },
                    timeoutMs).ConfigureAwait(false);
                if (!rpcOk) {
                    return new { ok = false, cmd, slot, error = err };
                }
                bool resOk = res.ValueKind == JsonValueKind.Object &&
                    res.TryGetProperty("ok", out JsonElement okEl) &&
                    okEl.ValueKind == JsonValueKind.True;
                string status = GetStr(res, "status");
                OmniSettingsStore.AppendActivity("QUAD", $"Remote quad_new_chat on T{slot + 1}: ok={resOk} status={status}");
                return new { ok = resOk, cmd, slot, result = res };
            }

            case "quad_set_mode": {
                int slot = GetInt(payload, "slot", 0);
                if (slot is < 0 or >= 4) {
                    return new { ok = false, cmd, error = "Invalid slot (0..3)." };
                }
                string mode = GetStr(payload, "mode");
                string fallbackMode = GetStr(payload, "fallbackMode");
                bool listOnly = GetBool(payload, "listOnly", false);
                if (!listOnly && string.IsNullOrWhiteSpace(mode)) {
                    return new { ok = false, cmd, slot, error = "Missing 'mode' (e.g. 'max', 'plan', 'default') or set listOnly=true." };
                }
                int waitIdleMs = Math.Clamp(GetInt(payload, "waitIdleMs", 0), 0, 15000);
                int timeoutMs = Math.Clamp(GetInt(payload, "timeoutMs", 10000 + waitIdleMs), 3000, 26000);
                (bool rpcOk, JsonElement res, string err) = await inst.ExecuteTileRpcAsync(
                    slot,
                    "set_mode",
                    new { mode, fallbackMode, listOnly, waitIdleMs },
                    timeoutMs).ConfigureAwait(false);
                if (!rpcOk) {
                    return new { ok = false, cmd, slot, error = err };
                }
                bool resOk = res.ValueKind == JsonValueKind.Object &&
                    res.TryGetProperty("ok", out JsonElement okEl) &&
                    okEl.ValueKind == JsonValueKind.True;
                string status = GetStr(res, "status");
                OmniSettingsStore.AppendActivity("QUAD", $"Remote quad_set_mode on T{slot + 1} ({mode}): ok={resOk} status={status}");
                return new { ok = resOk, cmd, slot, result = res };
            }

            case "quad_set_model": {
                int slot = GetInt(payload, "slot", 0);
                if (slot is < 0 or >= 4) {
                    return new { ok = false, cmd, error = "Invalid slot (0..3)." };
                }
                string model = GetStr(payload, "model");
                bool listOnly = GetBool(payload, "listOnly", false);
                if (!listOnly && string.IsNullOrWhiteSpace(model)) {
                    return new { ok = false, cmd, slot, error = "Missing 'model' (e.g. 'gemini 4 neon', 'flash', 'pro') or set listOnly=true." };
                }
                int waitIdleMs = Math.Clamp(GetInt(payload, "waitIdleMs", 0), 0, 15000);
                int timeoutMs = Math.Clamp(GetInt(payload, "timeoutMs", 12000 + waitIdleMs), 3000, 28000);
                (bool rpcOk, JsonElement res, string err) = await inst.ExecuteTileRpcAsync(
                    slot,
                    "set_model",
                    new { model, listOnly, waitIdleMs },
                    timeoutMs).ConfigureAwait(false);
                if (!rpcOk) {
                    return new { ok = false, cmd, slot, error = err };
                }
                bool resOk = res.ValueKind == JsonValueKind.Object &&
                    res.TryGetProperty("ok", out JsonElement okEl) &&
                    okEl.ValueKind == JsonValueKind.True;
                string status = GetStr(res, "status");
                OmniSettingsStore.AppendActivity("QUAD", $"Remote quad_set_model on T{slot + 1} ({model}): ok={resOk} status={status}");
                return new { ok = resOk, cmd, slot, result = res };
            }

            default:
                return new { ok = false, cmd, error = $"Unknown Quad command '{cmd}'." };
        }
    }

    static async Task<bool> PostJsonAsync(
        HttpClient client,
        string url,
        Dictionary<string, string> headers,
        object body,
        CancellationToken ct) {
        try {
            using CancellationTokenSource reqCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
            reqCts.CancelAfter(TimeSpan.FromSeconds(16));
            using HttpRequestMessage req = new(HttpMethod.Post, url);
            foreach (KeyValuePair<string, string> kv in headers) {
                if (!string.IsNullOrEmpty(kv.Value)) {
                    req.Headers.TryAddWithoutValidation(kv.Key, kv.Value);
                }
            }
            string json = JsonSerializer.Serialize(body);
            req.Content = new StringContent(json, Encoding.UTF8, "application/json");
            req.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
            using HttpResponseMessage resp = await client.SendAsync(req, reqCts.Token).ConfigureAwait(false);
            return resp.IsSuccessStatusCode;
        } catch {
            return false;
        }
    }

    static string ScrubActivePairSecret(string text, string pairHex) {
        if (string.IsNullOrEmpty(text) || string.IsNullOrEmpty(pairHex) || pairHex.Length < 32) {
            return text ?? "";
        }
        if (text.IndexOf(pairHex, StringComparison.OrdinalIgnoreCase) >= 0) {
            return text.Replace(pairHex, "[REDACTED_PAIR]", StringComparison.OrdinalIgnoreCase);
        }
        return text;
    }

    static string GetStr(JsonElement el, string name) =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(name, out JsonElement prop) && prop.ValueKind == JsonValueKind.String
            ? (prop.GetString() ?? "")
            : "";

    static int GetInt(JsonElement el, string name, int fallback) =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(name, out JsonElement prop) && prop.TryGetInt32(out int v)
            ? v
            : fallback;

    static bool GetBool(JsonElement el, string name, bool fallback) {
        if (el.ValueKind == JsonValueKind.Object && el.TryGetProperty(name, out JsonElement prop)) {
            if (prop.ValueKind == JsonValueKind.True) return true;
            if (prop.ValueKind == JsonValueKind.False) return false;
        }
        return fallback;
    }

    void NotifyHostSnapshot() {
        if (!disposed) {
            host.OnBridgeSnapshotChanged(GetSnapshot());
        }
    }

    public void Dispose() {
        if (disposed) {
            return;
        }
        disposed = true;
        lock (activeLock) {
            if (ReferenceEquals(activeInstance, this)) {
                activeInstance = null;
            }
        }
        foreach (KeyValuePair<string, TaskCompletionSource<JsonElement>> kv in pendingRpc) {
            kv.Value.TrySetCanceled();
        }
        pendingRpc.Clear();
        try { cts.Cancel(); } catch { }
        try { cts.Dispose(); } catch { }
    }
}
