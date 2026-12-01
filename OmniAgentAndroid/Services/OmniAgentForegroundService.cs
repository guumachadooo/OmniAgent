using System.Net.Http.Headers;
using System.Net.Sockets;
using System.Text.Json;

using Android.App;
using Android.Content;
using Android.OS;

using Path = System.IO.Path;

namespace OmniAgentAndroid.Services;

/// <summary>
/// Standalone background Foreground Service (<c>dataSync</c>) &amp; bindable local bridge
/// running independently of Cavernize. Connects to Cloudflare Hub on channel <c>android</c>
/// using zero-trust E2E encryption, with Android 14–17 <c>ForegroundServiceStartNotAllowedException</c>
/// and 6-hour <c>dataSync</c> timeout protection via <see cref="OmniWatchdogJobService"/> (<c>UserInitiated</c>)
/// and same-signature <see cref="OmniAgentBinder"/> (<c>BIND_AUTO_CREATE</c>).
/// </summary>
[Service(
    Exported = true,
    Permission = CavernizeIpcBridgeClient.BridgePermission,
    ForegroundServiceType = Android.Content.PM.ForegroundService.TypeRemoteMessaging | Android.Content.PM.ForegroundService.TypeDataSync)]
public sealed class OmniAgentForegroundService : Service {
    public const string TermuxRunCommandPermission = "com.termux.permission.RUN_COMMAND";
    public const string ActionBindBridge = "hu.sbence.cavern.omniagent.BIND_BRIDGE";
    internal const int NotifId = 9188;
    const string ChannelId = "omni_agent_foreground";
    const string ActionStop = "hu.sbence.cavern.omniagent.ACTION_STOP";

    const string DefaultAgentVersion = "2.3.26";

    static string ResolveAgentVersion(Context context) {
        try {
            if (context?.PackageManager != null && !string.IsNullOrEmpty(context.PackageName)) {
                Android.Content.PM.PackageInfo info = OperatingSystem.IsAndroidVersionAtLeast(33)
                    ? context.PackageManager.GetPackageInfo(context.PackageName, Android.Content.PM.PackageManager.PackageInfoFlags.Of(0L))
#pragma warning disable CA1422
                    : context.PackageManager.GetPackageInfo(context.PackageName, 0);
#pragma warning restore CA1422
                if (!string.IsNullOrWhiteSpace(info?.VersionName)) {
                    return info.VersionName;
                }
            }
        } catch {
            // Fallback to compile-time default
        }
        return DefaultAgentVersion;
    }

    public sealed class OmniAgentBinder : Binder {
        public OmniAgentForegroundService Service { get; }
        public OmniAgentBinder(OmniAgentForegroundService service) => Service = service;
        public bool IsBridgeRunning => isRunning;
    }

    static readonly HashSet<string> CriticalCommands = new(StringComparer.OrdinalIgnoreCase) {
        "github_push_bundle",
        "cf_deploy_worker",
        "install_apk_url",
        "termux_run"
    };

    static readonly string[] Capabilities = [
        "ping",
        "status",
        "device_info",
        "github_push_bundle",
        "cf_status",
        "cf_deploy_worker",
        "cavernize_cmd",
        "cavernize_watchdog",
        "install_apk_url",
        "launch_termux_daemon",
        "termux_run",
        "open_cavernize",
        "get_logs",
        "get_diagnostics"
    ];

    static readonly HttpClient http = BuildClient();
    static volatile bool isRunning;
    static volatile int commandsHandled;
    static int activeLoopFlag;
    static volatile bool forceImmediateHeartbeat;
    static volatile bool forceImmediateTermuxCheck;
    static volatile bool termuxLoopbackAlive;
    static volatile int termuxAutoResurrectCount;
    static string lastExitReason = "startup";
    public static bool IsRunning => isRunning;
    public static int CommandsHandled => commandsHandled;
    public static bool TermuxLoopbackAlive => termuxLoopbackAlive;
    public static int TermuxAutoResurrectCount => termuxAutoResurrectCount;
    public static event Action StateChanged;

    /// <summary>Requests an immediate loopback health probe &amp; Termux auto-revive check on the active service loop.</summary>
    public static void TriggerImmediateTermuxCheck(Context context = null) {
        forceImmediateTermuxCheck = true;
        if (context != null && !isRunning) {
            EnsureAlwaysOn(context);
        }
    }

    readonly IBinder binder;
    CancellationTokenSource cts;
    Android.Net.ConnectivityManager.NetworkCallback networkCallback;

    public OmniAgentForegroundService() {
        binder = new OmniAgentBinder(this);
    }

    static HttpClient BuildClient() {
        HttpClient c = new() { Timeout = TimeSpan.FromSeconds(30) };
        c.DefaultRequestHeaders.UserAgent.Add(new ProductInfoHeaderValue("OmniAgentAndroid", "2.1"));
        c.DefaultRequestHeaders.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
        return c;
    }

    public static bool IsBatteryUnrestricted(Context context) {
        if (context == null || !OperatingSystem.IsAndroidVersionAtLeast(23)) {
            return true;
        }
        try {
            PowerManager pm = (PowerManager)context.GetSystemService(PowerService);
            return pm == null || pm.IsIgnoringBatteryOptimizations(context.PackageName);
        } catch {
            return false;
        }
    }

    /// <summary>
    /// Starts OmniAgent's Always-On background bridge and schedules the persisted watchdog job
    /// whenever Relay URL + Pair Key are configured (zero manual Start clicks required).
    /// </summary>
    public static bool EnsureAlwaysOn(Context context) => EnsureAlwaysOn(context, fromBackground: false);

    public static bool EnsureAlwaysOn(Context context, bool fromBackground) {
        if (context == null) {
            return false;
        }
        Context appCtx = context.ApplicationContext ?? context;
        OmniSettingsStore store = new(appCtx);
        bool relayReady = store.HasPairSecret && OmniSettingsStore.TryNormalizeRelayUrl(store.RelayUrl, out _);
        if (!store.ServiceEnabled || (!relayReady && !store.AutoKeepTermuxAlive)) {
            return false;
        }
        OmniWatchdogJobService.Schedule(appCtx);
        if (fromBackground) {
            if (IsBatteryUnrestricted(appCtx) && !isRunning) {
                Start(appCtx);
            } else {
                OmniWatchdogJobService.ScheduleUserInitiated(appCtx);
            }
        } else if (!isRunning) {
            Start(appCtx);
        } else if (store.AutoKeepTermuxAlive) {
            forceImmediateTermuxCheck = true;
        }
        return true;
    }

    public static void Start(Context context) {
        if (context == null) {
            return;
        }
        Context appCtx = context.ApplicationContext ?? context;
        Intent intent = new(appCtx, typeof(OmniAgentForegroundService));
        try {
            if (OperatingSystem.IsAndroidVersionAtLeast(26)) {
                appCtx.StartForegroundService(intent);
            } else {
                appCtx.StartService(intent);
            }
        } catch (Exception ex) {
            string kind = OperatingSystem.IsAndroidVersionAtLeast(31) && ex is ForegroundServiceStartNotAllowedException
                ? "ForegroundServiceStartNotAllowedException"
                : ex.GetType().Name;
            OmniSettingsStore.AppendActivity("WAKE", $"StartForegroundService deferred ({kind}) -> UserInitiated job: {ex.Message}");
            OmniWatchdogJobService.Schedule(appCtx);
            OmniWatchdogJobService.ScheduleUserInitiated(appCtx);
        }
    }

    public static void Stop(Context context) {
        if (context == null) {
            return;
        }
        Context appCtx = context.ApplicationContext ?? context;
        try {
            appCtx.StopService(new Intent(appCtx, typeof(OmniAgentForegroundService)));
        } catch {
            // Ignore
        }
    }

    public override IBinder OnBind(Intent intent) {
        OmniLogger.Initialize(this);
        try {
            OmniSettingsStore store = new(this);
            if (store.ServiceEnabled && store.HasPairSecret && OmniSettingsStore.TryNormalizeRelayUrl(store.RelayUrl, out _)) {
                StartPollLoopIfNeeded(isForegroundService: false);
            }
        } catch {
            // Best effort
        }
        return binder;
    }

    public override void OnTaskRemoved(Intent rootIntent) {
        base.OnTaskRemoved(rootIntent);
        try {
            OmniSettingsStore store = new(this);
            if (store.ServiceEnabled && store.HasPairSecret && OmniSettingsStore.TryNormalizeRelayUrl(store.RelayUrl, out _)) {
                OmniWatchdogJobService.Schedule(this);
                OmniWatchdogJobService.ScheduleUserInitiated(this);
            }
        } catch {
            // Best effort
        }
    }

    public override StartCommandResult OnStartCommand(Intent intent, StartCommandFlags flags, int startId) {
        if (string.Equals(intent?.Action, ActionStop, StringComparison.Ordinal)) {
            OmniSettingsStore store = new(this);
            store.ServiceEnabled = false;
            OmniWatchdogJobService.Cancel(this);
            StopForegroundCompat(true);
            StopSelf();
            return StartCommandResult.NotSticky;
        }

        OmniLogger.Initialize(this);
        EnsureNotificationChannel(this);
        try {
            StartForegroundCompat(NotifId, BuildServiceNotification(this, isJobMode: false));
        } catch (Exception ex) {
            string kind = OperatingSystem.IsAndroidVersionAtLeast(31) && ex is ForegroundServiceStartNotAllowedException
                ? "ForegroundServiceStartNotAllowedException"
                : ex.GetType().Name;
            OmniSettingsStore.AppendActivity("WAKE", $"OnStartCommand StartForeground blocked ({kind}); routing to UserInitiated job: {ex.Message}");
            OmniWatchdogJobService.Schedule(this);
            OmniWatchdogJobService.ScheduleUserInitiated(this);
            try {
                StopSelf(startId);
            } catch {
                StopSelf();
            }
            return StartCommandResult.NotSticky;
        }

        RegisterNetworkRecoveryCallback();
        StartPollLoopIfNeeded(isForegroundService: true);
        return StartCommandResult.Sticky;
    }

    void StartPollLoopIfNeeded(bool isForegroundService) {
        if (cts == null || cts.IsCancellationRequested) {
            cts?.Dispose();
            cts = new CancellationTokenSource();
            CancellationToken token = cts.Token;
            OmniSettingsStore.AppendActivity("AGENT", $"Bridge v{ResolveAgentVersion(this)} started (fgs={isForegroundService}, channel=android).");
            _ = Task.Run(async () => {
                try {
                    await RunBridgeLoopAsync(this, token).ConfigureAwait(false);
                } finally {
                    if (isForegroundService) {
                        StopForegroundCompat(true);
                        try {
                            StopSelf();
                        } catch {
                            // Ignore
                        }
                    }
                }
            });
        }
    }

    [System.Runtime.Versioning.SupportedOSPlatform("android34.0")]
    public override void OnTimeout(int startId) {
        if (OperatingSystem.IsAndroidVersionAtLeast(34)) {
            base.OnTimeout(startId);
        }
        HandleTimeout(startId);
    }

    [System.Runtime.Versioning.SupportedOSPlatform("android35.0")]
    public override void OnTimeout(int startId, Android.Content.PM.ForegroundService fgsType) {
        if (OperatingSystem.IsAndroidVersionAtLeast(35)) {
            base.OnTimeout(startId, fgsType);
        }
        HandleTimeout(startId);
    }

    void HandleTimeout(int startId) {
        lastExitReason = $"fgs_timeout_{startId}";
        OmniSettingsStore.AppendActivity("AGENT", $"Foreground timeout reached (startId={startId}); stopping FGS cleanly & handing off to JobScheduler.");
        try {
            cts?.Cancel();
        } catch {
            // Ignore
        }
        isRunning = false;
        NotifyState();
        StopForegroundCompat(true);
        try {
            StopSelf(startId);
        } catch {
            StopSelf();
        }
        OmniWatchdogJobService.Schedule(this);
        OmniWatchdogJobService.ScheduleUserInitiated(this);
    }

    public override void OnDestroy() {
        isRunning = false;
        UnregisterNetworkRecoveryCallback();
        try {
            cts?.Cancel();
            cts?.Dispose();
        } catch {
            // Ignore
        }
        cts = null;
        NotifyState();
        OmniSettingsStore.AppendActivity("AGENT", "Foreground service stopped.");
        base.OnDestroy();
    }

    static async Task<int> ProbeRecommendedHeartbeatSecAsync(string baseUrl, CancellationToken ct) {
        try {
            using HttpResponseMessage resp = await http.GetAsync($"{baseUrl}/health", ct).ConfigureAwait(false);
            if (resp.IsSuccessStatusCode) {
                string body = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
                using JsonDocument doc = JsonDocument.Parse(body);
                JsonElement root = doc.RootElement;
                if (root.TryGetProperty("recommendedHeartbeatSec", out JsonElement hbEl) && hbEl.TryGetInt32(out int rec) && rec >= 30 && rec <= 600) {
                    return rec;
                }
                if (root.TryGetProperty("supportsDurableObjects", out JsonElement doEl) && doEl.ValueKind == JsonValueKind.True) {
                    return 60;
                }
            }
        } catch {
            // Fall back to economical KV interval
        }
        return 180;
    }

    internal static async Task RunBridgeLoopAsync(Context context, CancellationToken ct, TimeSpan? maxDuration = null) {
        if (context == null) {
            return;
        }
        if (Interlocked.CompareExchange(ref activeLoopFlag, 1, 0) != 0) {
            return;
        }
        Context appCtx = context.ApplicationContext ?? context;
        System.Diagnostics.Stopwatch runSw = System.Diagnostics.Stopwatch.StartNew();
        isRunning = true;
        NotifyState();

        DateTime lastHb = DateTime.MinValue;
        DateTime lastHealthProbe = DateTime.MinValue;
        DateTime lastTermuxCheck = DateTime.MinValue;
        DateTime lastTermuxRevive = DateTime.MinValue;
        int consecutiveTermuxFails = 0;
        bool initialTermuxSettled = false;
        int heartbeatSec = 180;
        int idleTicks = 0;
        try {
            while (!ct.IsCancellationRequested) {
                if (maxDuration.HasValue && runSw.Elapsed >= maxDuration.Value) {
                    break;
                }
                OmniSettingsStore store = new(appCtx);
                if (!store.ServiceEnabled) {
                    break;
                }

                // Always-On Termux Boot + Background Watchdog (runs even before Wi-Fi/Relay is ready)
                if (store.AutoKeepTermuxAlive) {
                    if (!initialTermuxSettled && runSw.Elapsed.TotalSeconds < 3.0) {
                        await Task.Delay(3_000, ct).ConfigureAwait(false);
                    }
                    bool due = !initialTermuxSettled ||
                        forceImmediateTermuxCheck ||
                        (DateTime.UtcNow - lastTermuxCheck).TotalSeconds >= 55;
                    if (due) {
                        bool isBootStart = !initialTermuxSettled;
                        initialTermuxSettled = true;
                        forceImmediateTermuxCheck = false;
                        lastTermuxCheck = DateTime.UtcNow;
                        (lastTermuxRevive, consecutiveTermuxFails) = await EnsureTermuxAliveIfNeededAsync(
                            appCtx, store, isBootStart, lastTermuxRevive, consecutiveTermuxFails, ct).ConfigureAwait(false);
                    }
                }

                string pairHex = store.LoadPairSecretHex();
                if (string.IsNullOrEmpty(pairHex) || !OmniSettingsStore.TryNormalizeRelayUrl(store.RelayUrl, out string baseUrl)) {
                    await Task.Delay(12_000, ct).ConfigureAwait(false);
                    continue;
                }

                string devHash = OmniCrypto.ComputeDeviceHash(pairHex);
                string agentKey = OmniCrypto.ComputeAgentKey(pairHex);

                if ((DateTime.UtcNow - lastHealthProbe).TotalMinutes >= 30) {
                    heartbeatSec = await ProbeRecommendedHeartbeatSecAsync(baseUrl, ct).ConfigureAwait(false);
                    lastHealthProbe = DateTime.UtcNow;
                }

                bool hbDue = forceImmediateHeartbeat || (DateTime.UtcNow - lastHb).TotalSeconds >= heartbeatSec;
                if (hbDue) {
                    try {
                        bool hbOk = await SendHeartbeatAsync(appCtx, baseUrl, devHash, agentKey, store, ct).ConfigureAwait(false);
                        if (hbOk) {
                            lastHb = DateTime.UtcNow;
                            forceImmediateHeartbeat = false;
                        } else {
                            lastHb = DateTime.UtcNow.AddSeconds(-(heartbeatSec - 10));
                        }
                    } catch (Exception hbEx) when (hbEx is not System.OperationCanceledException) {
                        OmniLogger.Warn("BRIDGE", $"Heartbeat failed: {hbEx.Message}");
                        lastHb = DateTime.UtcNow.AddSeconds(-(heartbeatSec - 10));
                    }
                }

                try {
                    using HttpRequestMessage pollReq = CreateAgentReq(HttpMethod.Get, $"{baseUrl}/v1/agent/poll", devHash, agentKey);
                    using HttpResponseMessage pollResp = await http.SendAsync(pollReq, ct).ConfigureAwait(false);
                    if (pollResp.IsSuccessStatusCode) {
                        string raw = await pollResp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
                        using JsonDocument doc = JsonDocument.Parse(raw);
                        if (doc.RootElement.TryGetProperty("hasCommand", out JsonElement hasEl) &&
                            hasEl.GetBoolean() &&
                            doc.RootElement.TryGetProperty("command", out JsonElement cmdWrap)) {
                            idleTicks = 0;
                            string reqId = cmdWrap.TryGetProperty("requestId", out JsonElement idEl) ? (idEl.GetString() ?? "") : "";
                            JsonElement envEl = cmdWrap.GetProperty("envelope");
                            object resultObj = await HandleEncryptedCommandAsync(appCtx, baseUrl, devHash, agentKey, pairHex, store, reqId, envEl, ct).ConfigureAwait(false);
                            object resEnv = OmniCrypto.EncryptEnvelope(pairHex, $"res:{reqId}", resultObj);
                            using HttpRequestMessage postRes = CreateAgentReq(HttpMethod.Post, $"{baseUrl}/v1/agent/result", devHash, agentKey);
                            postRes.Content = new StringContent(
                                JsonSerializer.Serialize(new { requestId = reqId, envelope = resEnv }),
                                System.Text.Encoding.UTF8,
                                "application/json");
                            using HttpResponseMessage _ = await http.SendAsync(postRes, ct).ConfigureAwait(false);
                            Interlocked.Increment(ref commandsHandled);
                            NotifyState();
                            continue;
                        }
                        idleTicks = Math.Min(idleTicks + 1, 15);
                    }

                    // Poll Zero-Secret Ephemeral P-256 Smart Knock inbox when enabled
                    if (store.SmartKnockEnabled) {
                        using HttpRequestMessage kReq = new(HttpMethod.Get, $"{baseUrl}/v1/knock/poll");
                        kReq.Headers.Add("X-Device-Hash", devHash);
                        using HttpResponseMessage kResp = await http.SendAsync(kReq, ct).ConfigureAwait(false);
                        if (kResp.IsSuccessStatusCode) {
                            string kRaw = await kResp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
                            using JsonDocument kDoc = JsonDocument.Parse(kRaw);
                            if (kDoc.RootElement.TryGetProperty("hasKnock", out JsonElement hkEl) &&
                                hkEl.GetBoolean() &&
                                kDoc.RootElement.TryGetProperty("knock", out JsonElement knockEl)) {
                                idleTicks = 0;
                                await HandleSmartKnockAsync(appCtx, baseUrl, devHash, pairHex, knockEl, ct).ConfigureAwait(false);
                                continue;
                            }
                        }
                    }
                } catch (System.OperationCanceledException) {
                    break;
                } catch (Exception pollEx) {
                    OmniLogger.Warn("BRIDGE", $"PollLoop tick error: {pollEx.Message}");
                    idleTicks = Math.Min(idleTicks + 1, 15);
                }

                await Task.Delay(idleTicks >= 4 ? 7_000 : 2_500, ct).ConfigureAwait(false);
            }
        } catch (System.OperationCanceledException) {
            // Normal cancel
        } finally {
            isRunning = false;
            Interlocked.Exchange(ref activeLoopFlag, 0);
            NotifyState();
        }
    }

    static async Task<bool> SendHeartbeatAsync(Context context, string baseUrl, string devHash, string agentKey, OmniSettingsStore store, CancellationToken ct) {
        bool battUnrestricted = IsBatteryUnrestricted(context);
        using HttpRequestMessage req = CreateAgentReq(HttpMethod.Post, $"{baseUrl}/v1/agent/heartbeat", devHash, agentKey);
        object payload = new {
            agentVersion = ResolveAgentVersion(context),
            hostEnv = "android-companion",
            device = $"{Build.Manufacturer} {Build.Model}".Trim(),
            securityMode = store.SecurityMode,
            repoPath = store.GitHubRepo,
            fgsMode = OperatingSystem.IsAndroidVersionAtLeast(34) ? "remoteMessaging" : "dataSync",
            batteryUnrestricted = battUnrestricted,
            androidSdk = (int)Build.VERSION.SdkInt,
            lastExitReason = lastExitReason,
            tools = new {
                githubDirectPush = store.HasGitHubPat,
                cloudflareDeployReady = store.HasCloudflareToken,
                overlayPermissionGranted = OmniKnockApprovalActivity.CanDrawInstantOverlay(context),
                batteryUnrestricted = battUnrestricted,
                apkInstaller = true,
                termuxInstalled = IsPackageInstalled(context, "com.termux"),
                termuxPermissionGranted = HasTermuxPermission(context),
                autoKeepTermuxAlive = store.AutoKeepTermuxAlive,
                termuxLoopbackAlive = termuxLoopbackAlive,
                termuxAutoResurrectCount = termuxAutoResurrectCount,
                cavernizeInstalled = IsPackageInstalled(context, "hu.sbence.cavern.cavernize"),
                cavernizeSignatureMatch = CavernizeIpcBridgeClient.IsSignatureVerified(context)
            },
            capabilities = Capabilities
        };
        req.Content = new StringContent(JsonSerializer.Serialize(payload), System.Text.Encoding.UTF8, "application/json");
        using HttpResponseMessage resp = await http.SendAsync(req, ct).ConfigureAwait(false);
        if (!resp.IsSuccessStatusCode) {
            OmniLogger.Warn("BRIDGE", $"Heartbeat HTTP {(int)resp.StatusCode}");
            return false;
        }
        return true;
    }

    sealed class BridgeNetworkCallback : Android.Net.ConnectivityManager.NetworkCallback {
        public override void OnAvailable(Android.Net.Network network) {
            base.OnAvailable(network);
            forceImmediateHeartbeat = true;
        }
    }

    void RegisterNetworkRecoveryCallback() {
        if (!OperatingSystem.IsAndroidVersionAtLeast(24) || networkCallback != null) {
            return;
        }
        try {
            if (GetSystemService(ConnectivityService) is Android.Net.ConnectivityManager cm) {
                networkCallback = new BridgeNetworkCallback();
                cm.RegisterDefaultNetworkCallback(networkCallback);
            }
        } catch {
            networkCallback = null;
        }
    }

    void UnregisterNetworkRecoveryCallback() {
        if (networkCallback == null) {
            return;
        }
        try {
            if (GetSystemService(ConnectivityService) is Android.Net.ConnectivityManager cm) {
                cm.UnregisterNetworkCallback(networkCallback);
            }
        } catch {
            // Ignore
        } finally {
            networkCallback = null;
        }
    }

    static async Task HandleSmartKnockAsync(Context context, string baseUrl, string devHash, string pairHex, JsonElement knockEl, CancellationToken ct) {
        string knockReqId = knockEl.TryGetProperty("knockReqId", out JsonElement idEl) ? (idEl.GetString() ?? "") : "";
        string clientPub = knockEl.TryGetProperty("clientPubKey", out JsonElement pkEl) ? (pkEl.GetString() ?? "") : "";
        string requester = knockEl.TryGetProperty("requester", out JsonElement rqEl) ? (rqEl.GetString() ?? "AI Studio") : "AI Studio";
        string reason = knockEl.TryGetProperty("reason", out JsonElement rEl) ? (rEl.GetString() ?? "Zero-paste auto-connect") : "Zero-paste auto-connect";
        if (string.IsNullOrEmpty(knockReqId) || string.IsNullOrEmpty(clientPub)) {
            return;
        }
        string knockId = OmniCrypto.ComputeKnockChannelId(pairHex);
        string sas = OmniCrypto.ComputeKnockSasCode(knockId, knockReqId, clientPub);
        OmniSettingsStore.AppendActivity("KNOCK", $"Incoming Smart Knock (SAS={sas}) from {requester}...");

        (bool approved, bool bioOk, string hwSig) = await OmniKnockApprovalActivity.RequestApprovalAsync(context, knockReqId, sas, requester, reason, clientPub, ct).ConfigureAwait(false);
        if (!approved || !bioOk) {
            using HttpRequestMessage denyReq = new(HttpMethod.Post, $"{baseUrl}/v1/knock/deny");
            denyReq.Headers.Add("X-Device-Hash", devHash);
            denyReq.Content = new StringContent(
                JsonSerializer.Serialize(new { knockReqId, reason = "Denied by OmniAgent user", cooldownSeconds = 900 }),
                System.Text.Encoding.UTF8,
                "application/json");
            using HttpResponseMessage _ = await http.SendAsync(denyReq, ct).ConfigureAwait(false);
            OmniSettingsStore.AppendActivity("KNOCK", $"Denied Smart Knock (SAS={sas}, 15m cooldown).");
            return;
        }

        object grantPayload = new {
            mode = "workspace",
            relayUrl = baseUrl,
            pairSecret = pairHex,
            knockId,
            biometricVerified = true,
            hardwareAttestationSig = hwSig,
            device = $"{Build.Manufacturer} {Build.Model}".Trim(),
            approvedAtUtc = DateTime.UtcNow.ToString("O")
        };
        (string serverPubB64, object encGrant) = OmniCrypto.CreateEcdhP256GrantEnvelope(clientPub, knockReqId, grantPayload);
        using HttpRequestMessage appReq = new(HttpMethod.Post, $"{baseUrl}/v1/knock/approve");
        appReq.Headers.Add("X-Device-Hash", devHash);
        appReq.Content = new StringContent(
            JsonSerializer.Serialize(new { knockReqId, serverPubKey = serverPubB64, encryptedGrant = encGrant, scope = "workspace" }),
            System.Text.Encoding.UTF8,
            "application/json");
        using HttpResponseMessage resp = await http.SendAsync(appReq, ct).ConfigureAwait(false);
        OmniSettingsStore.AppendActivity("KNOCK", resp.IsSuccessStatusCode
            ? $"Approved Smart Knock (SAS={sas}) -> E2E P-256 workspace connected!"
            : $"Smart Knock approve failed (HTTP {(int)resp.StatusCode}).");
    }

    static async Task<object> HandleEncryptedCommandAsync(
        Context context,
        string baseUrl,
        string devHash,
        string agentKey,
        string pairHex,
        OmniSettingsStore store,
        string reqId,
        JsonElement envelope,
        CancellationToken ct) {
        string cmd = "";
        try {
            using JsonDocument cmdDoc = OmniCrypto.DecryptEnvelope(pairHex, $"cmd:{reqId}", envelope);
            JsonElement root = cmdDoc.RootElement;
            cmd = root.TryGetProperty("cmd", out JsonElement cEl) ? (cEl.GetString() ?? "").Trim().ToLowerInvariant() : "";
            JsonElement argsEl = root.TryGetProperty("args", out JsonElement aEl) && aEl.ValueKind == JsonValueKind.Object ? aEl : default;

            OmniSettingsStore.AppendActivity("CMD", $"{cmd} (#{reqId[..Math.Min(8, reqId.Length)]})");

            if (string.Equals(store.SecurityMode, "biometric", StringComparison.OrdinalIgnoreCase) && CriticalCommands.Contains(cmd)) {
                bool approved = await OmniBiometricGateActivity.RequestApprovalAsync(
                    context,
                    reqId,
                    Language.OmniStrings.Active["GatePromptTitle"],
                    $"CMD: {cmd}",
                    string.Format(Language.OmniStrings.Active["GatePromptDescFmt"], cmd),
                    ct).ConfigureAwait(false);
                if (!approved) {
                    OmniSettingsStore.AppendActivity("DENY", $"User denied {cmd} via biometric prompt.");
                    return new { ok = false, cmd, error = "Denied by user via BiometricPrompt." };
                }
            }

            switch (cmd) {
                case "ping":
                case "status":
                case "device_info":
                    return new {
                        ok = true,
                        cmd,
                        agentVersion = ResolveAgentVersion(context),
                        channel = "android",
                        securityMode = store.SecurityMode,
                        device = $"{Build.Manufacturer} {Build.Model}".Trim(),
                        android = $"{Build.VERSION.Release} (SDK {(int)Build.VERSION.SdkInt})",
                        githubDirectPushReady = store.HasGitHubPat,
                        githubRepo = store.GitHubRepo,
                        cloudflareDeployReady = store.HasCloudflareToken,
                        cloudflareWorkerName = store.ResolveEffectiveWorkerName(),
                        overlayPermissionGranted = OmniKnockApprovalActivity.CanDrawInstantOverlay(context),
                        batteryUnrestricted = IsBatteryUnrestricted(context),
                        termuxInstalled = IsPackageInstalled(context, "com.termux"),
                        termuxPermissionGranted = HasTermuxPermission(context),
                        cavernizeInstalled = IsPackageInstalled(context, "hu.sbence.cavern.cavernize"),
                        cavernizeSignatureMatch = CavernizeIpcBridgeClient.IsSignatureVerified(context),
                        commandsHandled,
                        utc = DateTime.UtcNow.ToString("O")
                    };

                case "cf_status": {
                    (bool healthOk, int workerVer, long healthMs, string healthDetail) = await TestRelayHealthAsync(baseUrl, ct).ConfigureAwait(false);
                    return new {
                        ok = true,
                        cmd,
                        cloudflareDeployReady = store.HasCloudflareToken,
                        accountId = store.CloudflareAccountId,
                        workerName = store.ResolveEffectiveWorkerName(),
                        relayUrl = baseUrl,
                        relayHealthy = healthOk,
                        workerVersion = workerVer,
                        healthLatencyMs = healthMs,
                        healthDetail
                    };
                }

                case "cf_deploy_worker": {
                    if (!store.HasCloudflareToken) {
                        return new { ok = false, cmd, error = "Cloudflare API Token not configured in OmniAgent yet. Open OmniAgent -> Deploy CF to paste it once." };
                    }
                    string workerScript = GetStr(argsEl, "script");
                    string blobId = GetStr(argsEl, "blobId");
                    if (string.IsNullOrWhiteSpace(workerScript) && !string.IsNullOrWhiteSpace(blobId)) {
                        using JsonDocument blobDoc = await DownloadEncryptedBlobAsync(baseUrl, devHash, agentKey, pairHex, blobId, ct).ConfigureAwait(false);
                        if (blobDoc.RootElement.ValueKind == JsonValueKind.Object &&
                            blobDoc.RootElement.TryGetProperty("script", out JsonElement sEl) &&
                            sEl.ValueKind == JsonValueKind.String) {
                            workerScript = sEl.GetString() ?? "";
                        }
                    }
                    if (string.IsNullOrWhiteSpace(workerScript)) {
                        return new { ok = false, cmd, error = "Worker script payload (script or blobId) is required." };
                    }
                    string targetWorkerName = GetStr(argsEl, "workerName");
                    if (string.IsNullOrWhiteSpace(targetWorkerName)) {
                        targetWorkerName = store.ResolveEffectiveWorkerName();
                    }
                    string targetAccountId = GetStr(argsEl, "accountId");
                    if (string.IsNullOrWhiteSpace(targetAccountId)) {
                        targetAccountId = store.CloudflareAccountId;
                    }
                    (bool depOk, string depMode, string resolvedAcc, string depDetail) = await CloudflareDeployService.DeployWorkerAsync(
                        store.LoadCloudflareToken(),
                        targetAccountId,
                        targetWorkerName,
                        workerScript,
                        enableDurableObject: true,
                        mainModule: "worker.js",
                        ct: ct).ConfigureAwait(false);
                    if (depOk && !string.IsNullOrWhiteSpace(resolvedAcc) && string.IsNullOrWhiteSpace(store.CloudflareAccountId)) {
                        store.CloudflareAccountId = resolvedAcc;
                    }
                    OmniSettingsStore.AppendActivity(depOk ? "CF" : "ERR", $"cf_deploy_worker ({targetWorkerName}, {depMode}): {depDetail}");
                    (bool healthOk, int workerVer, long healthMs, string healthDetail) = await TestRelayHealthAsync(baseUrl, ct).ConfigureAwait(false);
                    return new {
                        ok = depOk,
                        cmd,
                        workerName = targetWorkerName,
                        accountId = resolvedAcc,
                        deployMode = depMode,
                        message = depDetail,
                        healthOk,
                        workerVersion = workerVer,
                        healthLatencyMs = healthMs,
                        healthDetail
                    };
                }

                case "cavernize_cmd": {
                    string subCmd = GetStr(argsEl, "cmd");
                    if (string.IsNullOrWhiteSpace(subCmd)) {
                        return new { ok = false, cmd, error = "args.cmd is required for cavernize_cmd." };
                    }
                    string subArgsJson = "{}";
                    if (argsEl.ValueKind == JsonValueKind.Object && argsEl.TryGetProperty("args", out JsonElement subArgsEl)) {
                        subArgsJson = subArgsEl.GetRawText();
                    }
                    int maxTier = argsEl.ValueKind == JsonValueKind.Object && argsEl.TryGetProperty("tier", out JsonElement tEl) && tEl.TryGetInt32(out int parsedTier)
                        ? Math.Clamp(parsedTier, 0, 2)
                        : 2;
                    int timeoutSec = argsEl.ValueKind == JsonValueKind.Object && argsEl.TryGetProperty("timeoutSec", out JsonElement toEl) && toEl.TryGetInt32(out int parsedTo)
                        ? Math.Clamp(parsedTo, 5, 120)
                        : 45;
                    (bool ipcOk, string ipcBody, long ipcElapsedMs) = await CavernizeIpcBridgeClient.SendCommandAsync(
                        context, subCmd, subArgsJson, maxTier, timeoutSec, ct).ConfigureAwait(false);
                    CavernizeIpcBridgeClient.NoteExternalIpcOutcome(ipcOk, ipcBody);
                    OmniSettingsStore.AppendActivity(ipcOk ? "IPC" : "ERR", $"cavernize_cmd '{subCmd}' ({ipcElapsedMs}ms, ok={ipcOk})");
                    return new {
                        ok = ipcOk,
                        cmd,
                        subCmd,
                        elapsedMs = ipcElapsedMs,
                        body = ipcBody
                    };
                }

                case "cavernize_watchdog": {
                    int timeoutSec = argsEl.ValueKind == JsonValueKind.Object && argsEl.TryGetProperty("timeoutSec", out JsonElement toEl) && toEl.TryGetInt32(out int parsedTo)
                        ? Math.Clamp(parsedTo, 2, 15)
                        : 6;
                    bool resetBaseline = argsEl.ValueKind == JsonValueKind.Object &&
                        argsEl.TryGetProperty("resetBaseline", out JsonElement rbEl) &&
                        rbEl.ValueKind == JsonValueKind.True;
                    object wd = await CavernizeIpcBridgeClient.ProbeCavernizeWatchdogAsync(
                        context, timeoutSec, resetBaseline, ct).ConfigureAwait(false);
                    return wd;
                }

                case "github_push_bundle": {
                    string blobId = GetStr(argsEl, "blobId");
                    string msg = GetStr(argsEl, "message");
                    string branch = GetStr(argsEl, "branch");
                    if (string.IsNullOrEmpty(branch)) {
                        branch = store.GitHubBranch;
                    }
                    string repo = GetStr(argsEl, "repo");
                    if (string.IsNullOrEmpty(repo) || !repo.Contains('/')) {
                        repo = store.GitHubRepo;
                    }
                    if (string.IsNullOrEmpty(blobId)) {
                        return new { ok = false, cmd, error = "blobId is required." };
                    }
                    using JsonDocument bundleDoc = await DownloadEncryptedBlobAsync(baseUrl, devHash, agentKey, pairHex, blobId, ct).ConfigureAwait(false);
                    (bool ok, string sha, string detail) = await GitHubGitPushService.PushDeltaBundleAsync(
                        store.LoadGitHubPat(), repo, branch, msg, bundleDoc.RootElement, ct).ConfigureAwait(false);
                    OmniSettingsStore.AppendActivity(ok ? "PUSH" : "ERR", detail);
                    return new { ok, cmd, head = sha, message = detail };
                }

                case "install_apk_url": {
                    string url = GetStr(argsEl, "url");
                    if (string.IsNullOrWhiteSpace(url) || !url.StartsWith("https://", StringComparison.OrdinalIgnoreCase)) {
                        return new { ok = false, cmd, error = "Valid https:// APK URL is required." };
                    }
                    byte[] apkBytes = await http.GetByteArrayAsync(url, ct).ConfigureAwait(false);
                    if (apkBytes.Length < 1024 || apkBytes[0] != 0x50 || apkBytes[1] != 0x4B) {
                        return new { ok = false, cmd, error = "Downloaded file is not a valid APK archive." };
                    }
                    string fileName = $"omni_install_{DateTime.UtcNow:yyyyMMdd_HHmmss}.apk";
                    string path = Path.Combine(OmniApkFileProvider.GetApkDirectory(context), fileName);
                    await File.WriteAllBytesAsync(path, apkBytes, ct).ConfigureAwait(false);
                    Android.Net.Uri contentUri = OmniApkFileProvider.GetApkUri(context, fileName);
                    Intent installIntent = new(Intent.ActionView);
                    installIntent.SetDataAndType(contentUri, "application/vnd.android.package-archive");
                    installIntent.AddFlags(ActivityFlags.GrantReadUriPermission | ActivityFlags.NewTask);
                    context.StartActivity(installIntent);
                    OmniSettingsStore.AppendActivity("APK", $"Launched installer ({apkBytes.Length / 1024} KB).");
                    return new { ok = true, cmd, bytes = apkBytes.Length, file = fileName };
                }

                case "get_logs": {
                    int maxLines = argsEl.ValueKind == JsonValueKind.Object &&
                        argsEl.TryGetProperty("lines", out JsonElement lEl) &&
                        lEl.TryGetInt32(out int parsedLines)
                        ? Math.Clamp(parsedLines, 20, 1200)
                        : 300;
                    return new {
                        ok = true,
                        cmd,
                        logSizeBytes = OmniLogger.GetLogSizeBytes(),
                        sessionId = OmniLogger.SessionId,
                        counts = new {
                            info = OmniLogger.SessionInfoCount,
                            warn = OmniLogger.SessionWarnCount,
                            error = OmniLogger.SessionErrorCount,
                            fatal = OmniLogger.SessionFatalCount
                        },
                        tail = OmniLogger.ReadRecentLines(maxLines)
                    };
                }

                case "get_diagnostics":
                    return new {
                        ok = true,
                        cmd,
                        summaryJson = OmniLogger.BuildDiagnosticSummaryJson(context, store)
                    };

                case "launch_termux_daemon": {
                    string scriptPath = GetStr(argsEl, "script");
                    if (string.IsNullOrEmpty(scriptPath)) {
                        scriptPath = store.TermuxStartScript;
                    }
                    (bool ok, bool needsPermission, bool needsExternalApps, string detail) = LaunchTermuxSmartDaemon(context, scriptPath);
                    OmniSettingsStore.AppendActivity(ok ? "TERMUX" : "ERR", detail);
                    return new {
                        ok,
                        cmd,
                        needsPermission,
                        needsExternalApps,
                        termuxInstalled = IsPackageInstalled(context, "com.termux"),
                        permissionGranted = HasTermuxPermission(context),
                        message = detail
                    };
                }

                case "termux_run": {
                    string execPath = GetStr(argsEl, "path");
                    if (string.IsNullOrEmpty(execPath)) {
                        execPath = "/data/data/com.termux/files/usr/bin/bash";
                    }
                    string command = GetStr(argsEl, "command");
                    (bool ok, string detail) = LaunchTermuxCommand(context, execPath, string.IsNullOrEmpty(command) ? [] : ["-lc", command]);
                    OmniSettingsStore.AppendActivity("TERMUX", detail);
                    return new { ok, cmd, message = detail };
                }

                case "quad_status":
                case "quad_cookie_audit":
                case "quad_send_prompt":
                case "quad_open_url":
                case "quad_set_zoom":
                case "quad_set_desktop":
                case "quad_expand_tile":
                case "quad_reload":
                case "quad_xray":
                case "quad_inspect_dom":
                case "quad_new_chat":
                case "quad_set_mode":
                case "quad_set_model":
                    return await QuadAiStudioBridgeService.ExecuteRemoteCommandAsync(cmd, argsEl).ConfigureAwait(false);

                case "open_cavernize": {
                    Intent launch = context.PackageManager?.GetLaunchIntentForPackage("hu.sbence.cavern.cavernize");
                    if (launch == null) {
                        return new { ok = false, cmd, error = "Cavernize Android is not installed." };
                    }
                    launch.AddFlags(ActivityFlags.NewTask);
                    context.StartActivity(launch);
                    OmniSettingsStore.AppendActivity("APP", "Brought Cavernize Android to foreground.");
                    return new { ok = true, cmd, message = "Opened Cavernize Android." };
                }

                default:
                    return new { ok = false, cmd, error = $"Unknown Android companion command '{cmd}'." };
            }
        } catch (Exception ex) {
            OmniSettingsStore.AppendActivity("ERR", $"{cmd}: {ex.Message}");
            return new { ok = false, cmd, error = $"{ex.GetType().Name}: {ex.Message}" };
        }
    }

    static async Task<JsonDocument> DownloadEncryptedBlobAsync(
        string baseUrl,
        string devHash,
        string agentKey,
        string pairHex,
        string blobId,
        CancellationToken ct) {
        using HttpRequestMessage metaReq = CreateAgentReq(HttpMethod.Get, $"{baseUrl}/v1/blob/meta?blobId={Uri.EscapeDataString(blobId)}", devHash, agentKey);
        using HttpResponseMessage metaResp = await http.SendAsync(metaReq, ct).ConfigureAwait(false);
        string metaRaw = await metaResp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
        using JsonDocument metaDoc = JsonDocument.Parse(metaRaw);
        int totalChunks = metaDoc.RootElement.GetProperty("meta").GetProperty("totalChunks").GetInt32();

        System.Text.StringBuilder sb = new();
        for (int i = 0; i < totalChunks; i++) {
            using HttpRequestMessage chReq = CreateAgentReq(HttpMethod.Get, $"{baseUrl}/v1/blob/chunk?blobId={Uri.EscapeDataString(blobId)}&index={i}", devHash, agentKey);
            using HttpResponseMessage chResp = await http.SendAsync(chReq, ct).ConfigureAwait(false);
            string chRaw = await chResp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            using JsonDocument chDoc = JsonDocument.Parse(chRaw);
            sb.Append(chDoc.RootElement.GetProperty("data").GetString() ?? "");
        }

        try {
            using HttpRequestMessage delReq = CreateAgentReq(HttpMethod.Delete, $"{baseUrl}/v1/blob/delete?blobId={Uri.EscapeDataString(blobId)}", devHash, agentKey);
            using HttpResponseMessage _ = await http.SendAsync(delReq, ct).ConfigureAwait(false);
        } catch {
            // Best effort cleanup
        }

        using JsonDocument envDoc = JsonDocument.Parse(sb.ToString());
        return OmniCrypto.DecryptEnvelope(pairHex, $"blob:{blobId}", envDoc.RootElement);
    }

    public static bool HasTermuxPermission(Context context) {
        if (context == null) {
            return false;
        }
        return context.CheckSelfPermission(TermuxRunCommandPermission) == Android.Content.PM.Permission.Granted;
    }

    public static (bool ok, bool needsPermission, bool needsExternalApps, string message) LaunchTermuxSmartDaemon(
        Context context,
        string customScriptPath = null) {
        if (context == null) {
            return (false, false, false, "Missing Android context.");
        }
        if (!IsPackageInstalled(context, "com.termux")) {
            return (false, false, false, "Termux (com.termux) is not installed on this device.");
        }
        if (!HasTermuxPermission(context)) {
            return (false, true, false, "Termux RUN_COMMAND permission not granted yet. Tap Wake Termux to allow.");
        }

        string safeCustom = string.IsNullOrWhiteSpace(customScriptPath)
            ? "/data/data/com.termux/files/home/.omni_agent/start.sh"
            : customScriptPath.Trim().Replace("'", "");

        // Hybrid auto-detect launcher:
        // 1) Ensures Termux usr/bin is in PATH (Termux RUN_COMMAND often has minimal PATH);
        // 2) Runs native Termux start.sh via setsid -f if present;
        // 3) Otherwise detaches proot-distro on the OUTSIDE via setsid -f while running the daemon
        //    in foreground inside Debian PRoot (preventing PRoot from exiting and killing child processes!).
        // Avoid spawning a duplicate PRoot daemon if loopback 127.0.0.1:47921 is already accepting connections.
        string smartCmd = $$"""
            export PATH=/data/data/com.termux/files/usr/bin:$PATH
            command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true
            mkdir -p "$HOME/.omni_agent" 2>/dev/null || true
            rm -f "$HOME/.omni_agent/stop.flag" 2>/dev/null || true
            if (exec 3<>/dev/tcp/127.0.0.1/47921) 2>/dev/null; then exec 3>&-; exit 0; fi
            if [ -f "$HOME/.omni_agent/watchdog.pid" ] && kill -0 "$(cat "$HOME/.omni_agent/watchdog.pid")" 2>/dev/null; then exit 0; fi
            cat > "$HOME/.omni_agent/omni_watchdog.sh" << 'OMNI_WD_EOF'
            #!/data/data/com.termux/files/usr/bin/bash
            export PATH=/data/data/com.termux/files/usr/bin:$PATH
            command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true
            echo $$ > "$HOME/.omni_agent/watchdog.pid"
            trap 'rm -f "$HOME/.omni_agent/watchdog.pid"' EXIT
            while [ ! -f "$HOME/.omni_agent/stop.flag" ]; do
              if (exec 3<>/dev/tcp/127.0.0.1/47921) 2>/dev/null; then exec 3>&-; sleep 15; continue; fi
              if [ -x '{{safeCustom}}' ]; then
                bash '{{safeCustom}}' || true
              elif command -v proot-distro >/dev/null 2>&1; then
                /data/data/com.termux/files/usr/bin/proot-distro login debian --shared-tmp -- bash -lc 'rm -f /root/.omni_agent/stop.flag 2>/dev/null || true; if [ -x /root/.omni_agent/start.sh ]; then exec bash /root/.omni_agent/start.sh; elif [ -f /root/.omni_agent/config.json ]; then exec python3 -B /root/.gemini/antigravity/scratch/Cavern/.agents/agent/omni_agent_daemon.py --config /root/.omni_agent/config.json; fi' || true
              else
                break
              fi
              [ -f "$HOME/.omni_agent/stop.flag" ] && break
              sleep 4
            done
            OMNI_WD_EOF
            chmod +x "$HOME/.omni_agent/omni_watchdog.sh"
            setsid -f bash "$HOME/.omni_agent/omni_watchdog.sh" >"$HOME/.omni_agent_debian.log" 2>&1 < /dev/null
            """;

        (bool ok, string msg) = LaunchTermuxCommand(context, "/data/data/com.termux/files/usr/bin/bash", ["-lc", smartCmd]);
        OmniLogger.Info("TERMUX", $"LaunchTermuxSmartDaemon ok={ok} msg={msg}");
        if (ok) {
            return (true, false, false, "Smart wake sent to Termux / Debian PRoot daemon.");
        }
        bool permErr = msg.Contains("RUN_COMMAND", StringComparison.OrdinalIgnoreCase) &&
            msg.Contains("permission", StringComparison.OrdinalIgnoreCase);
        bool extErr = msg.Contains("allow-external-apps", StringComparison.OrdinalIgnoreCase) ||
            msg.Contains("not allowed", StringComparison.OrdinalIgnoreCase);
        return (false, permErr, !permErr && extErr, msg);
    }

    static async Task<bool> ProbeTermuxLoopbackAsync(CancellationToken ct) {
        try {
            using TcpClient tcp = new();
            using CancellationTokenSource timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeoutCts.CancelAfter(1200);
            await tcp.ConnectAsync("127.0.0.1", 47921, timeoutCts.Token).ConfigureAwait(false);
            return tcp.Connected;
        } catch {
            return false;
        }
    }

    static async Task<(DateTime lastReviveUtc, int consecutiveFails)> EnsureTermuxAliveIfNeededAsync(
        Context appCtx,
        OmniSettingsStore store,
        bool isStartup,
        DateTime lastReviveUtc,
        int consecutiveFails,
        CancellationToken ct) {
        if (!IsPackageInstalled(appCtx, "com.termux") || !HasTermuxPermission(appCtx)) {
            termuxLoopbackAlive = false;
            return (lastReviveUtc, consecutiveFails);
        }
        bool alive = await ProbeTermuxLoopbackAsync(ct).ConfigureAwait(false);
        bool stateChanged = termuxLoopbackAlive != alive;
        termuxLoopbackAlive = alive;
        if (alive) {
            if (stateChanged) {
                NotifyState();
            }
            return (lastReviveUtc, 0);
        }
        int cooldownSec = consecutiveFails switch {
            0 => 55,
            1 => 120,
            2 => 240,
            _ => 300,
        };
        if (lastReviveUtc != DateTime.MinValue && (DateTime.UtcNow - lastReviveUtc).TotalSeconds < cooldownSec) {
            if (stateChanged) {
                NotifyState();
            }
            return (lastReviveUtc, consecutiveFails);
        }
        (bool ok, _, _, string msg) = LaunchTermuxSmartDaemon(appCtx, store.TermuxStartScript);
        DateTime now = DateTime.UtcNow;
        if (ok) {
            Interlocked.Increment(ref termuxAutoResurrectCount);
            OmniSettingsStore.AppendActivity(
                "TERMUX",
                isStartup
                    ? "Auto-starting Termux/Debian daemon on boot/startup."
                    : $"Termux loopback offline — auto-reviving daemon (#{termuxAutoResurrectCount}).");
            NotifyState();
            return (now, consecutiveFails + 1);
        }
        OmniLogger.Warn("TERMUX", $"Auto-revive failed (attempt {consecutiveFails + 1}): {msg}");
        if (consecutiveFails == 0) {
            OmniSettingsStore.AppendActivity("TERMUX", $"Auto-revive blocked: {msg}");
        }
        NotifyState();
        return (now, consecutiveFails + 1);
    }

    public static (bool ok, string message) LaunchTermuxCommand(Context context, string executablePath, string[] arguments) {
        try {
            Intent intent = new("com.termux.RUN_COMMAND");
            intent.SetClassName("com.termux", "com.termux.app.RunCommandService");
            intent.PutExtra("com.termux.RUN_COMMAND_PATH", executablePath);
            if (arguments is { Length: > 0 }) {
                intent.PutExtra("com.termux.RUN_COMMAND_ARGUMENTS", arguments);
            }
            intent.PutExtra("com.termux.RUN_COMMAND_BACKGROUND", true);
            if (OperatingSystem.IsAndroidVersionAtLeast(26)) {
                try {
                    context.StartForegroundService(intent);
                } catch (Exception fgsEx) {
                    if (OperatingSystem.IsAndroidVersionAtLeast(31) && fgsEx is ForegroundServiceStartNotAllowedException) {
                        return (false, $"Termux background start blocked (ForegroundServiceStartNotAllowedException): {fgsEx.Message}");
                    }
                    throw;
                }
            } else {
                context.StartService(intent);
            }
            return (true, $"Dispatched Termux RUN_COMMAND -> {executablePath}");
        } catch (Java.Lang.SecurityException secEx) {
            return (false, $"Termux permission or allow-external-apps blocked: {secEx.Message}");
        } catch (Exception ex) {
            return (false, $"Termux RUN_COMMAND failed (check allow-external-apps=true in ~/.termux/termux.properties): {ex.Message}");
        }
    }

    public static async Task<(bool ok, int version, long elapsedMs, string detail)> TestRelayHealthAsync(string rawUrl, CancellationToken ct = default) {
        if (!OmniSettingsStore.TryNormalizeRelayUrl(rawUrl, out string baseUrl)) {
            return (false, 0, 0, "Invalid https:// Worker URL.");
        }
        System.Diagnostics.Stopwatch sw = System.Diagnostics.Stopwatch.StartNew();
        try {
            using HttpResponseMessage resp = await http.GetAsync($"{baseUrl}/health", ct).ConfigureAwait(false);
            sw.Stop();
            string body = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            if (!resp.IsSuccessStatusCode) {
                return (false, 0, sw.ElapsedMilliseconds, $"HTTP {(int)resp.StatusCode}");
            }
            using JsonDocument doc = JsonDocument.Parse(body);
            JsonElement root = doc.RootElement;
            int version = root.TryGetProperty("version", out JsonElement vEl) && vEl.ValueKind == JsonValueKind.Number
                ? vEl.GetInt32()
                : 0;
            bool omni = root.TryGetProperty("supportsOmniAgent", out JsonElement oEl) && oEl.ValueKind == JsonValueKind.True;
            bool hasDo = root.TryGetProperty("supportsDurableObjects", out JsonElement doEl) && doEl.ValueKind == JsonValueKind.True;
            string modeTag = hasDo ? "DO-SQLite" : "KV";
            return (omni && version >= 4, version, sw.ElapsedMilliseconds, omni
                ? $"Worker v{version} ({modeTag}) ready ({sw.ElapsedMilliseconds} ms)"
                : $"Worker v{version} (needs v6)");
        } catch (Exception ex) {
            sw.Stop();
            return (false, 0, sw.ElapsedMilliseconds, ex.Message);
        }
    }

    public static bool IsPackageInstalled(Context context, string pkg) {
        try {
            if (context?.PackageManager == null) {
                return false;
            }
            if (OperatingSystem.IsAndroidVersionAtLeast(33)) {
                return context.PackageManager.GetPackageInfo(pkg, Android.Content.PM.PackageManager.PackageInfoFlags.Of(0L)) != null;
            }
#pragma warning disable CS0618, CA1422
            return context.PackageManager.GetPackageInfo(pkg, 0) != null;
#pragma warning restore CS0618, CA1422
        } catch {
            return false;
        }
    }

    static HttpRequestMessage CreateAgentReq(HttpMethod method, string url, string devHash, string agentKey) {
        HttpRequestMessage req = new(method, url);
        req.Headers.Add("X-Device-Hash", devHash);
        req.Headers.Add("X-Agent-Key", agentKey);
        req.Headers.Add("X-Agent-Channel", "android");
        return req;
    }

    static string GetStr(JsonElement el, string name) =>
        el.ValueKind == JsonValueKind.Object && el.TryGetProperty(name, out JsonElement p) && p.ValueKind == JsonValueKind.String
            ? (p.GetString() ?? "")
            : "";

    internal static void EnsureNotificationChannel(Context context) {
        if (context == null || !OperatingSystem.IsAndroidVersionAtLeast(26)) {
            return;
        }
        NotificationManager nm = (NotificationManager)context.GetSystemService(NotificationService);
        if (nm == null) {
            return;
        }
        NotificationChannel ch = new(ChannelId, "OmniAgent Bridge", NotificationImportance.Min) {
            Description = "Zero-trust background bridge for AI Studio Full-Agent commands"
        };
        ch.SetShowBadge(false);
        nm.CreateNotificationChannel(ch);
    }

    internal static Notification BuildServiceNotification(Context context, bool isJobMode = false) {
        PendingIntentFlags piFlags = OperatingSystem.IsAndroidVersionAtLeast(23)
            ? PendingIntentFlags.UpdateCurrent | PendingIntentFlags.Immutable
            : PendingIntentFlags.UpdateCurrent;
        Intent openIntent = new(context, typeof(MainActivity));
        openIntent.AddFlags(ActivityFlags.NewTask | ActivityFlags.SingleTop);
        PendingIntent openPi = PendingIntent.GetActivity(context, NotifId, openIntent, piFlags);

        Intent stopIntent = new(context, typeof(OmniAgentForegroundService));
        stopIntent.SetAction(ActionStop);
        PendingIntent stopPi = PendingIntent.GetService(context, NotifId + 1, stopIntent, piFlags);

        Notification.Builder b = new(context, ChannelId);
        b.SetSmallIcon(Resource.Drawable.omni_icon)
            .SetContentTitle(isJobMode ? "OmniAgent · Scheduled Bridge" : "OmniAgent · Always-On")
            .SetContentText($"Channel: android • {commandsHandled} cmd(s) handled")
            .SetOngoing(!isJobMode)
            .SetContentIntent(openPi);
        if (OperatingSystem.IsAndroidVersionAtLeast(23)) {
            Notification.Action act = new Notification.Action.Builder(
                Android.Graphics.Drawables.Icon.CreateWithResource(context, Resource.Drawable.omni_icon),
                "Stop",
                stopPi).Build();
            b.AddAction(act);
        }
        return b.Build();
    }

    void StartForegroundCompat(int id, Notification n) {
        if (OperatingSystem.IsAndroidVersionAtLeast(34)) {
            StartForeground(id, n, Android.Content.PM.ForegroundService.TypeRemoteMessaging);
        } else if (OperatingSystem.IsAndroidVersionAtLeast(29)) {
            StartForeground(id, n, Android.Content.PM.ForegroundService.TypeDataSync);
        } else {
            StartForeground(id, n);
        }
    }

    void StopForegroundCompat(bool remove) {
        try {
            if (OperatingSystem.IsAndroidVersionAtLeast(24)) {
                StopForeground(remove ? StopForegroundFlags.Remove : StopForegroundFlags.Detach);
            } else {
#pragma warning disable CS0618, CA1422
                StopForeground(remove);
#pragma warning restore CS0618, CA1422
            }
        } catch {
            // Ignore
        }
    }

    static void NotifyState() {
        try {
            StateChanged?.Invoke();
        } catch {
            // Ignore
        }
    }
}
