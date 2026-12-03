using System.Text.Json;
using System.Text.RegularExpressions;

using Android.App;
using Android.Content;
using Android.Content.PM;
using Android.Graphics;
using Android.OS;
using Android.Provider;
using Android.Text;
using Android.Views;
using Android.Webkit;
using Android.Widget;


using CavernizeAndroid.Theme;
using CavernizeAndroid.Views;

using OmniAgentAndroid.Language;

using Path = System.IO.Path;

namespace OmniAgentAndroid.Services;

/// <summary>
/// Persistent native 2x2 Quad AI Studio workspace hosting 4 real top-level Android WebViews
/// directly inside <see cref="MainActivity"/>'s foreground window.
/// Returning to OmniAgent's main tabs keeps all 4 WebViews mounted with <see cref="ViewStates.Visible"/>
/// behind the opaque main shell so Chromium NEVER pauses JS timers, SSE streams, or Cloudflare syncing.
/// Tabs are ONLY destroyed when the user explicitly clicks the Close button (or the host Activity finishes),
/// and re-opening after close loads <see cref="DefaultQuadHomeUrl"/> immediately.
/// </summary>
public sealed partial class QuadWorkspaceController : IQuadActivityHost, IDisposable {
    public const string DefaultQuadHomeUrl = "https://aistudio.google.com/u/0/apps?source=user&tag=created-by-you";
    public static string GetDefaultHomeUrlForSlot(int index) =>
        $"https://aistudio.google.com/u/{Math.Clamp(index, 0, 3)}/apps?source=user&tag=created-by-you";

    public const int ReqStartupPermissions = 4201;
    public const int ReqWebViewPermission = 4202;
    public const int ReqFileChooser = 4203;

    const int MinZoomPercent = 15;
    const int MaxZoomPercent = 100;
    const int ZoomStepPercent = 5;

    sealed class TileSlot {
        public int Index;
        public string HomeUrl;
        public string LastUrl = "";
        public bool IsLoaded;
        public LinearLayout Container;
        public TextView StatusDot;
        public TextView TitleTv;
        public TextView ExpandBtn;
        public WebView WebView;
        public WebMessagePort HostPort;
    }

    readonly Activity activity;
    readonly OmniSettingsStore store;
    readonly Action onMinimizeRequested;
    readonly Action onCloseRequested;
    readonly TileSlot[] tiles = new TileSlot[4];
    readonly Handler uiHandler = new(Looper.MainLooper);

    QuadAiStudioBridgeService bridgeService;
    LinearLayout rootView;
    LinearLayout gridRoot;
    LinearLayout rowTop;
    LinearLayout rowBottom;
    LinearLayout authBanner;
    TextView authBannerText;
    Button authBannerImportBtn;
    Button pasteBtn;
    Button bridgeBtn;
    Button zoomBtn;
    Button uaBtn;

    int zoomPercent = 20;
    bool useDesktopUa = true;
    int expandedTileIndex = -1;
    int lastGridWidthPx;
    bool bannerDismissedManually;
    bool startupPermsRequested;
    bool isDisposed;
    bool isCurrentlyVisible = true;

    PermissionRequest pendingWebPermissionRequest;
    IValueCallback pendingFilePathCallback;
    Android.Net.Uri pendingCameraPhotoUri;
    Android.Net.Uri pendingCameraVideoUri;
    Dialog activeLoginDialog;
    WebView activeLoginWebView;

    static OmniStrings S => OmniStrings.Active;

    public View RootView => rootView;
    public int CurrentZoomPercent => zoomPercent;
    public bool CurrentUseDesktopUa => useDesktopUa;
    public int CurrentExpandedTileIndex => expandedTileIndex;
    public bool IsDisposed => isDisposed;
    public int LoadedSlotCount {
        get {
            int n = 0;
            for (int i = 0; i < tiles.Length; i++) {
                if (tiles[i]?.IsLoaded == true) {
                    n++;
                }
            }
            return n;
        }
    }
    public bool IsSlotLoaded(int index) => index >= 0 && index < tiles.Length && tiles[index]?.IsLoaded == true;

    public QuadWorkspaceController(
        Activity activity,
        OmniSettingsStore store,
        Action onMinimizeRequested,
        Action onCloseRequested,
        int initialSingleSlot = -1) {
        this.activity = activity ?? throw new ArgumentNullException(nameof(activity));
        this.store = store ?? throw new ArgumentNullException(nameof(store));
        this.onMinimizeRequested = onMinimizeRequested ?? (() => { });
        this.onCloseRequested = onCloseRequested ?? (() => { });

        zoomPercent = store.QuadZoomPercent;
        useDesktopUa = store.QuadUseDesktopUa;

        BuildUi();
        bridgeService = new QuadAiStudioBridgeService(store, this);
        ConfigureOpenMode(initialSingleSlot, closeOthers: false);
        ApplyKeepScreenOnFlag(enable: true);

        // Proactively request missing Mic/Camera/Media permissions once so AI Studio voice & uploads work immediately
        uiHandler.PostDelayed(() => {
            if (!isDisposed && isCurrentlyVisible && !startupPermsRequested) {
                startupPermsRequested = true;
                RequestMissingQuadPermissions(showAlreadyGrantedToast: false);
            }
        }, 650);

        OmniLogger.Info("QUAD", $"Created persistent 4-WebView Quad 2x2 workspace (accounts=/u/0../u/3, zoom={zoomPercent}%, desktopUA={useDesktopUa})");
    }

    void BuildUi() {
        rootView = new LinearLayout(activity) {
            Orientation = Orientation.Vertical,
            Clickable = true,
            Focusable = true,
        };
        rootView.SetBackgroundColor(Color.ParseColor("#080A10"));

        rootView.AddView(BuildTopToolbar(), new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        rootView.AddView(BuildAuthBlockedBanner(), new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        gridRoot = new LinearLayout(activity) {
            Orientation = Orientation.Vertical,
        };
        gridRoot.SetPadding(Dp(4), Dp(2), Dp(4), Dp(4));
        gridRoot.AddOnLayoutChangeListener(new GridLayoutListener(this));

        rowTop = new LinearLayout(activity) { Orientation = Orientation.Horizontal };
        rowBottom = new LinearLayout(activity) { Orientation = Orientation.Horizontal };

        for (int i = 0; i < 4; i++) {
            TileSlot slot = BuildTile(i);
            tiles[i] = slot;
            LinearLayout.LayoutParams tileLp = new(0, ViewGroup.LayoutParams.MatchParent, 1f);
            tileLp.SetMargins(Dp(2), Dp(2), Dp(2), Dp(2));
            if (i < 2) {
                rowTop.AddView(slot.Container, tileLp);
            } else {
                rowBottom.AddView(slot.Container, tileLp);
            }
        }

        gridRoot.AddView(rowTop, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, 0, 1f));
        gridRoot.AddView(rowBottom, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, 0, 1f));

        rootView.AddView(gridRoot, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, 0, 1f));
    }

    public void ApplyInsets(int left, int top, int right, int bottom) {
        if (isDisposed || rootView == null) {
            return;
        }
        rootView.SetPadding(left, top, right, bottom);
    }

    public void OnRevealed() {
        if (isDisposed) {
            return;
        }
        isCurrentlyVisible = true;
        ApplyKeepScreenOnFlag(enable: true);
        ResumeAllWebViews();
        uiHandler.PostDelayed(() => {
            if (!isDisposed && isCurrentlyVisible) {
                RefreshClipboardHintState();
                ApplyViewportToAllTiles();
            }
        }, 220);
    }

    public void OnMinimized() {
        if (isDisposed) {
            return;
        }
        isCurrentlyVisible = false;
        // Restore normal screen timeout on main Omni tabs, but NEVER pause/stop WebViews or bridge!
        ApplyKeepScreenOnFlag(enable: false);
        ResumeAllWebViews();
        OmniLogger.Info("QUAD", "Minimized Quad 2x2 to background (4 WebViews kept 100% active)");
    }

    public void OnActivityResume(bool currentlyVisible) {
        if (isDisposed) {
            return;
        }
        isCurrentlyVisible = currentlyVisible;
        ResumeAllWebViews();
        if (currentlyVisible) {
            ApplyKeepScreenOnFlag(enable: true);
            // Wait 260ms so Android 10+ window focus grants clipboard read permission when returning from Edge
            uiHandler.PostDelayed(() => {
                if (!isDisposed && isCurrentlyVisible) {
                    RefreshClipboardHintState();
                }
            }, 260);
        }
    }

    void ResumeAllWebViews() {
        for (int i = 0; i < tiles.Length; i++) {
            try {
                WebView wv = tiles[i]?.WebView;
                if (wv != null) {
                    wv.OnResume();
                    wv.ResumeTimers();
                }
            } catch {
                // Best effort
            }
        }
    }

    void ApplyKeepScreenOnFlag(bool enable) {
        try {
            if (enable && store.QuadKeepScreenOn) {
                activity.Window?.AddFlags(WindowManagerFlags.KeepScreenOn);
            } else {
                activity.Window?.ClearFlags(WindowManagerFlags.KeepScreenOn);
            }
        } catch {
            // Best effort
        }
    }

    View BuildTopToolbar() {
        HorizontalScrollView scroll = new(activity) {
            HorizontalScrollBarEnabled = false,
            FillViewport = true,
        };
        scroll.SetBackgroundColor(Color.ParseColor("#111521"));

        LinearLayout bar = new(activity) {
            Orientation = Orientation.Horizontal,
        };
        bar.SetGravity(GravityFlags.CenterVertical);
        bar.SetPadding(Dp(6), Dp(5), Dp(6), Dp(5));

        Button backBtn = MakeBarButton(S["QuadBackToOmniBtn"], primary: false);
        backBtn.Click += (_, _) => onMinimizeRequested();
        bar.AddView(backBtn, BarLp(5));

        Button closeBtn = MakeBarButton(S["QuadCloseTabsBtn"], primary: false);
        ApplyBarButtonStyle(closeBtn, Color.ParseColor("#2B161C"), Color.ParseColor("#991B1B"), Color.ParseColor("#FCA5A5"));
        closeBtn.Click += (_, _) => onCloseRequested();
        bar.AddView(closeBtn, BarLp(5));

        Button loginTopBtn = MakeBarButton(S["QuadLoginGoogleBtn"], primary: true);
        loginTopBtn.Click += (_, _) => ShowGoogleLoginModal();
        bar.AddView(loginTopBtn, BarLp(5));

        pasteBtn = MakeBarButton(S["QuadPasteSessionBtn"], primary: false);
        pasteBtn.Click += (_, _) => OnPasteSessionClicked();
        bar.AddView(pasteBtn, BarLp(5));

        bridgeBtn = MakeBarButton(string.Format(S["QuadBridgePillIdleFmt"], 0), primary: false);
        bridgeBtn.Click += (_, _) => ShowBridgeControlModal();
        bar.AddView(bridgeBtn, BarLp(5));

        Button dotAllBtn = MakeBarButton(S["QuadSendDotAllBtn"], primary: false);
        dotAllBtn.Click += (_, _) => SendPromptToAllTiles(".", "MANUAL_DOT");
        bar.AddView(dotAllBtn, BarLp(5));

        Button zoomOutBtn = MakeBarButton("−", primary: false);
        zoomOutBtn.Click += (_, _) => AdjustZoom(-ZoomStepPercent);
        bar.AddView(zoomOutBtn, BarLp(2));

        zoomBtn = MakeBarButton(string.Format(S["QuadZoomFmt"], zoomPercent), primary: false);
        zoomBtn.Click += (_, _) => ShowZoomControlModal();
        bar.AddView(zoomBtn, BarLp(2));

        Button zoomInBtn = MakeBarButton("+", primary: false);
        zoomInBtn.Click += (_, _) => AdjustZoom(ZoomStepPercent);
        bar.AddView(zoomInBtn, BarLp(5));

        uaBtn = MakeBarButton(useDesktopUa ? S["QuadUaDesktop"] : S["QuadUaMobile"], primary: false);
        uaBtn.Click += (_, _) => ToggleUserAgent();
        bar.AddView(uaBtn, BarLp(5));

        Button reloadAllBtn = MakeBarButton("↻ 4x", primary: false);
        reloadAllBtn.Click += (_, _) => ReloadAllTiles();
        bar.AddView(reloadAllBtn, BarLp(5));

        Button helpBtn = MakeBarButton("?", primary: false);
        helpBtn.Click += (_, _) => ShowSessionHelpModal();
        bar.AddView(helpBtn, BarLp(0));

        scroll.AddView(bar, new ViewGroup.LayoutParams(
            ViewGroup.LayoutParams.WrapContent, ViewGroup.LayoutParams.WrapContent));
        return scroll;
    }

    View BuildAuthBlockedBanner() {
        authBanner = new LinearLayout(activity) {
            Orientation = Orientation.Vertical,
            Visibility = ViewStates.Gone,
        };
        authBanner.SetBackgroundColor(Color.ParseColor("#171F33"));
        authBanner.SetPadding(Dp(10), Dp(7), Dp(10), Dp(7));

        authBannerText = new TextView(activity) {
            Text = S["QuadAuthBannerText"],
            TextSize = 11.5f,
        };
        authBannerText.SetTextColor(Color.ParseColor("#E7EEFF"));
        authBannerText.SetPadding(0, 0, 0, Dp(6));
        authBanner.AddView(authBannerText);

        LinearLayout row = new(activity) {
            Orientation = Orientation.Horizontal,
        };
        row.SetGravity(GravityFlags.CenterVertical);

        Button bannerLoginBtn = MakeBarButton(S["QuadLoginGoogleBtn"], primary: true);
        bannerLoginBtn.Click += (_, _) => ShowGoogleLoginModal();
        row.AddView(bannerLoginBtn, BarLp(6));

        authBannerImportBtn = MakeBarButton(S["QuadPasteSessionBtn"], primary: false);
        authBannerImportBtn.Click += (_, _) => OnPasteSessionClicked();
        row.AddView(authBannerImportBtn, BarLp(6));

        Button openEdgeBtn = MakeBarButton(S["QuadOpenEdgeBtn"], primary: false);
        openEdgeBtn.Click += (_, _) => OpenAiStudioInBrowser();
        row.AddView(openEdgeBtn, BarLp(6));

        Button howBtn = MakeBarButton(S["QuadHowBtn"], primary: false);
        howBtn.Click += (_, _) => ShowSessionHelpModal();
        row.AddView(howBtn, BarLp(6));

        TextView dismissBtn = MakeMiniIconBtn("✕");
        dismissBtn.Click += (_, _) => {
            bannerDismissedManually = true;
            authBanner.Visibility = ViewStates.Gone;
        };
        row.AddView(dismissBtn, BarLp(0));

        authBanner.AddView(row);
        return authBanner;
    }

    LinearLayout.LayoutParams BarLp(int rightMarginDp) => new(
        ViewGroup.LayoutParams.WrapContent, ViewGroup.LayoutParams.WrapContent) {
        RightMargin = Dp(rightMarginDp),
    };

    Button MakeBarButton(string text, bool primary) {
        Button btn = new(activity) {
            Text = text,
            TextSize = 11f,
            Typeface = Typeface.DefaultBold,
        };
        btn.SetAllCaps(false);
        ApplyBarButtonStyle(
            btn,
            primary ? OneUiTheme.Primary : Color.ParseColor("#1C2333"),
            primary ? OneUiTheme.PrimaryHigh : Color.ParseColor("#2E3852"),
            primary ? Color.White : Color.ParseColor("#E6ECF8"));
        btn.SetPadding(Dp(9), Dp(5), Dp(9), Dp(5));
        btn.SetMinimumHeight(Dp(30));
        btn.SetMinHeight(Dp(30));
        btn.SetMinimumWidth(Dp(30));
        btn.SetMinWidth(Dp(30));
        return btn;
    }

    void ApplyBarButtonStyle(Button btn, Color bg, Color stroke, Color textColor) {
        btn.Background = OneUiTheme.CreateRoundedDrawable(activity, bg, 13f, stroke, 1f);
        btn.SetTextColor(textColor);
    }

    TileSlot BuildTile(int index) {
        string homeUrl = GetDefaultHomeUrlForSlot(index);
        LinearLayout container = new(activity) {
            Orientation = Orientation.Vertical,
        };
        container.Background = OneUiTheme.CreateRoundedDrawable(
            activity, Color.ParseColor("#0D111A"), 10f, Color.ParseColor("#253048"), 1f);
        container.ClipToOutline = true;

        // Compact 26dp header per tile
        LinearLayout head = new(activity) {
            Orientation = Orientation.Horizontal,
        };
        head.SetGravity(GravityFlags.CenterVertical);
        head.SetBackgroundColor(Color.ParseColor("#141B2B"));
        head.SetPadding(Dp(6), Dp(2), Dp(4), Dp(2));

        TextView dot = new(activity) {
            Text = "●",
            TextSize = 9f,
        };
        dot.SetTextColor(OneUiTheme.FunctionalAmber);
        head.AddView(dot, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WrapContent, ViewGroup.LayoutParams.WrapContent) { RightMargin = Dp(4) });

        TextView title = new(activity) {
            Text = $"T{index + 1} /u/{index}",
            TextSize = 10.5f,
            Typeface = Typeface.DefaultBold,
        };
        title.SetTextColor(Color.ParseColor("#DCE6FF"));
        title.SetSingleLine(true);
        title.Ellipsize = TextUtils.TruncateAt.End;
        title.Click += (_, _) => OpenTileUrlDialog(index);
        head.AddView(title, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f));

        TextView newChatBtn = MakeMiniIconBtn("+");
        newChatBtn.Click += (_, _) => TriggerNewChatOnTile(index);
        head.AddView(newChatBtn);

        TextView sendDotBtn = MakeMiniIconBtn("•");
        sendDotBtn.Click += (_, _) => SendPromptToTile(index, ".");
        head.AddView(sendDotBtn);

        TextView reloadBtn = MakeMiniIconBtn("↻");
        reloadBtn.Click += (_, _) => ReloadSingleTile(index);
        head.AddView(reloadBtn);

        TextView homeBtn = MakeMiniIconBtn("⌂");
        homeBtn.Click += (_, _) => { if (tiles[index]?.WebView != null) { tiles[index].IsLoaded = true; tiles[index].WebView.LoadUrl(tiles[index].HomeUrl); } };
        head.AddView(homeBtn);

        TextView expandBtn = MakeMiniIconBtn("⤢");
        expandBtn.Click += (_, _) => ToggleExpandTile(index);
        head.AddView(expandBtn);

        container.AddView(head, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        WebView wv = new(activity);
        ConfigureWebView(wv, index);
        container.AddView(wv, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, 0, 1f));

        return new TileSlot {
            Index = index,
            HomeUrl = homeUrl,
            Container = container,
            StatusDot = dot,
            TitleTv = title,
            ExpandBtn = expandBtn,
            WebView = wv,
        };
    }

    TextView MakeMiniIconBtn(string glyph) {
        TextView tv = new(activity) {
            Text = glyph,
            TextSize = 13f,
            Gravity = GravityFlags.Center,
            Typeface = Typeface.DefaultBold,
        };
        tv.SetTextColor(Color.ParseColor("#B8C7E8"));
        tv.SetPadding(Dp(6), Dp(2), Dp(6), Dp(2));
        return tv;
    }

    void ConfigureWebView(WebView wv, int slotIndex) {
        wv.SetBackgroundColor(Color.ParseColor("#0A0D14"));
        WebSettings s = wv.Settings;
        s.JavaScriptEnabled = true;
        s.DomStorageEnabled = true;
        s.DatabaseEnabled = true;
        // Allow content:// URIs for Android photo/video/audio/document uploads while keeping raw file:// blocked
        s.AllowFileAccess = false;
        s.AllowContentAccess = true;
        s.MixedContentMode = MixedContentHandling.NeverAllow;
        s.LoadWithOverviewMode = true;
        s.UseWideViewPort = true;
        s.BuiltInZoomControls = true;
        s.DisplayZoomControls = false;
        s.SetSupportZoom(true);
        s.SetSupportMultipleWindows(false);
        s.MediaPlaybackRequiresUserGesture = false;
        ApplyUserAgent(s);

        CookieManager cm = CookieManager.Instance;
        cm?.SetAcceptCookie(true);
        cm?.SetAcceptThirdPartyCookies(wv, true);

        // CRITICAL: SetInitialScale(0) lets Chromium obey our injected desktop <meta name="viewport">
        // instead of clamping page scale to 1.0 against AI Studio's width=device-width tag!
        wv.SetInitialScale(0);
        wv.SetWebViewClient(new QuadWebViewClient(this, slotIndex));
        wv.SetWebChromeClient(new QuadWebChromeClient(this));
    }

    // ==================== SYNCHRONIZED VIEWPORT & ZOOM ENGINE ====================

    (int VirtualWidthPx, double FitScale) ComputeMetricsForTile(int slotIndex) {
        float density = activity.Resources?.DisplayMetrics?.Density ?? 3.0f;
        if (density <= 0.5f) {
            density = 3.0f;
        }
        double screenDp = (activity.Resources?.DisplayMetrics?.WidthPixels ?? 1200) / density;
        double gridDp = gridRoot != null && gridRoot.Width > 0 ? (gridRoot.Width / density) : screenDp;
        WebView wv = slotIndex >= 0 && slotIndex < tiles.Length ? tiles[slotIndex]?.WebView : null;
        double actualTileDp = wv != null && wv.Width > 0
            ? (wv.Width / density)
            : (expandedTileIndex == slotIndex ? gridDp : gridDp / 2.0);
        return QuadEmbeddedBridgeScript.ComputeViewportMetrics(gridDp, actualTileDp, zoomPercent);
    }

    void ApplyViewportToTile(int slotIndex) {
        if (isDisposed || slotIndex < 0 || slotIndex >= tiles.Length) {
            return;
        }
        WebView wv = tiles[slotIndex]?.WebView;
        if (wv == null) {
            return;
        }
        if (IsGoogleAuthFlowUrl(tiles[slotIndex]?.LastUrl) || IsGoogleAuthFlowUrl(wv.Url)) {
            return;
        }
        (int virtualW, double fitScale) = ComputeMetricsForTile(slotIndex);
        string js = QuadEmbeddedBridgeScript.BuildViewportUpdateJs(virtualW, fitScale);
        try {
            wv.EvaluateJavascript(js, null);
        } catch {
            // Best effort
        }
    }

    void ApplyViewportToAllTiles() {
        for (int i = 0; i < tiles.Length; i++) {
            ApplyViewportToTile(i);
        }
    }

    void AdjustZoom(int deltaPercent) => SetZoomPercent(zoomPercent + deltaPercent);

    void SetZoomPercent(int newPercent) {
        int clamped = Math.Clamp(newPercent, MinZoomPercent, MaxZoomPercent);
        zoomPercent = clamped;
        store.QuadZoomPercent = clamped;
        if (zoomBtn != null) {
            zoomBtn.Text = string.Format(S["QuadZoomFmt"], zoomPercent);
        }
        ApplyViewportToAllTiles();
        bridgeService?.NotifySettingsChanged();
    }

    void ShowZoomControlModal() {
        LinearLayout box = new(activity) { Orientation = Orientation.Vertical };
        box.SetPadding(Dp(16), Dp(8), Dp(16), Dp(4));

        TextView hintTv = new(activity) {
            Text = S["QuadZoomSheetHint"],
            TextSize = 12f,
        };
        hintTv.SetTextColor(Color.ParseColor("#B8C4DC"));
        hintTv.SetPadding(0, 0, 0, Dp(10));
        box.AddView(hintTv);

        (int curW, _) = ComputeMetricsForTile(0);
        TextView valueTv = new(activity) {
            Text = $"{zoomPercent}%  ·  {curW}px desktop",
            TextSize = 15f,
            Typeface = Typeface.DefaultBold,
            Gravity = GravityFlags.CenterHorizontal,
        };
        valueTv.SetTextColor(Color.White);
        valueTv.SetPadding(0, 0, 0, Dp(8));
        box.AddView(valueTv);

        SeekBar slider = new(activity) {
            Max = MaxZoomPercent - MinZoomPercent,
            Progress = zoomPercent - MinZoomPercent,
        };
        slider.ProgressChanged += (_, e) => {
            int pct = MinZoomPercent + e.Progress;
            SetZoomPercent(pct);
            (int vw, _) = ComputeMetricsForTile(0);
            valueTv.Text = $"{pct}%  ·  {vw}px desktop";
        };
        box.AddView(slider, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        LinearLayout presetRow1 = new(activity) { Orientation = Orientation.Horizontal };
        presetRow1.SetPadding(0, Dp(12), 0, Dp(4));
        LinearLayout presetRow2 = new(activity) { Orientation = Orientation.Horizontal };
        presetRow2.SetPadding(0, Dp(4), 0, 0);

        void AddPreset(LinearLayout row, string label, int targetPct, bool rightMargin) {
            Button b = MakeBarButton(label, primary: zoomPercent == targetPct);
            b.Click += (_, _) => {
                slider.Progress = Math.Clamp(targetPct - MinZoomPercent, 0, MaxZoomPercent - MinZoomPercent);
                SetZoomPercent(targetPct);
                (int vw, _) = ComputeMetricsForTile(0);
                valueTv.Text = $"{targetPct}%  ·  {vw}px desktop";
            };
            LinearLayout.LayoutParams lp = new(0, ViewGroup.LayoutParams.WrapContent, 1f);
            if (rightMargin) {
                lp.RightMargin = Dp(6);
            }
            row.AddView(b, lp);
        }

        AddPreset(presetRow1, S["QuadZoomPresetDesktop"], 18, rightMargin: true);
        AddPreset(presetRow1, S["QuadZoomPresetWide"], 25, rightMargin: false);
        AddPreset(presetRow2, S["QuadZoomPresetBalanced"], 35, rightMargin: true);
        AddPreset(presetRow2, S["QuadZoomPresetPhone"], 50, rightMargin: false);

        box.AddView(presetRow1);
        box.AddView(presetRow2);

        OneUiModalDialog.Show(
            activity,
            S["QuadZoomSheetTitle"],
            customContent: box,
            icon: OneUiIconType.Sparkles,
            iconBadgeColor: OneUiTheme.Primary,
            positiveText: S["OkBtn"]);
    }

    // ==================== UNIFIED NATIVE BRIDGE & WEBMESSAGEPORT ====================

    void InjectBridgeAndBindPort(WebView view, int slotIndex, string url, bool bindPort) {
        if (isDisposed || view == null || slotIndex < 0 || slotIndex >= tiles.Length) {
            return;
        }
        // CRITICAL: Never inject ANY JS or WebMessagePort on Google sign-in pages (accounts.google.com)
        if (IsGoogleAuthFlowUrl(url) || IsGoogleAuthFlowUrl(view.Url)) {
            return;
        }
        (int virtualW, double fitScale) = ComputeMetricsForTile(slotIndex);
        string js = QuadEmbeddedBridgeScript.BuildBootstrapJs(slotIndex, virtualW, fitScale, store.QuadMirrorEnabled);
        try {
            view.EvaluateJavascript(js, null);
        } catch {
            // Best effort
        }

        if (!bindPort || !IsTrustedGoogleBridgeUrl(url)) {
            return;
        }

        TileSlot slot = tiles[slotIndex];
        try {
            slot.HostPort?.Close();
        } catch {
            // Ignore stale port close
        }
        slot.HostPort = null;

        try {
            WebMessagePort[] ports = view.CreateWebMessageChannel();
            if (ports is { Length: >= 2 }) {
                slot.HostPort = ports[0];
                ports[0].SetWebMessageCallback(new QuadWebMessageCallback(this, slotIndex));
                view.PostWebMessage(
                    new WebMessage(QuadEmbeddedBridgeScript.PortInitMarker, [ports[1]]),
                    Android.Net.Uri.Parse("*"));
            }
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD", $"WebMessagePort bind warning (T{slotIndex + 1}): {ex.Message}");
        }
    }

    void OnTileWebMessageReceived(int slotIndex, string rawJson) {
        if (isDisposed || slotIndex < 0 || slotIndex >= tiles.Length) {
            return;
        }
        string curUrl = tiles[slotIndex]?.LastUrl ?? "";
        if (!string.IsNullOrEmpty(curUrl) && !IsTrustedGoogleBridgeUrl(curUrl)) {
            return;
        }
        bridgeService?.HandleJsMessage(slotIndex, rawJson);
    }

    void SendNativeCommandToTile(int slotIndex, object cmdObj, string fallbackJs) {
        if (isDisposed || slotIndex < 0 || slotIndex >= tiles.Length) {
            return;
        }
        TileSlot slot = tiles[slotIndex];
        if (slot?.WebView == null) {
            return;
        }
        try {
            if (slot.HostPort != null) {
                slot.HostPort.PostMessage(new WebMessage(JsonSerializer.Serialize(cmdObj)));
                return;
            }
        } catch {
            // Fall through to EvaluateJavascript
        }
        if (!string.IsNullOrEmpty(fallbackJs)) {
            try {
                slot.WebView.EvaluateJavascript(fallbackJs, null);
            } catch {
                // Best effort
            }
        }
    }

    void ShowBridgeControlModal() {
        QuadBridgeSnapshot snap = bridgeService?.GetSnapshot() ?? new QuadBridgeSnapshot();

        LinearLayout box = new(activity) { Orientation = Orientation.Vertical };
        box.SetPadding(Dp(16), Dp(6), Dp(16), Dp(4));

        TextView archTv = new(activity) {
            Text = S["QuadBridgeSheetArchNote"],
            TextSize = 11.5f,
        };
        archTv.SetTextColor(Color.ParseColor("#B8C4DC"));
        archTv.SetPadding(0, 0, 0, Dp(8));
        box.AddView(archTv);

        TextView statusTv = new(activity) {
            Text = string.Format(
                S["QuadBridgeStatusFmt"],
                snap.CloudStatus.ToUpperInvariant(),
                snap.LocalStatus.ToUpperInvariant(),
                snap.ConnectedTiles,
                snap.TotalSyncedTurns,
                snap.TotalSyncedThoughts,
                snap.TotalSyncUpdates),
            TextSize = 12f,
            Typeface = Typeface.DefaultBold,
        };
        statusTv.SetTextColor(Color.ParseColor("#E7EEFF"));
        statusTv.Background = OneUiTheme.CreateRoundedDrawable(
            activity, Color.ParseColor("#12192A"), 12f, Color.ParseColor("#2B3B5E"), 1f);
        statusTv.SetPadding(Dp(10), Dp(8), Dp(10), Dp(8));
        box.AddView(statusTv);

        Switch MakeSwitchRow(string label, bool initial, Action<bool> onChanged) {
            Switch sw = new(activity) {
                Text = label,
                Checked = initial,
                TextSize = 12.5f,
            };
            sw.SetTextColor(Color.ParseColor("#E6ECF8"));
            sw.SetPadding(0, Dp(10), 0, Dp(4));
            sw.CheckedChange += (_, e) => onChanged(e.IsChecked);
            return sw;
        }

        box.AddView(MakeSwitchRow(S["QuadBridgeMirrorToggle"], store.QuadMirrorEnabled, enabled => {
            store.QuadMirrorEnabled = enabled;
            for (int i = 0; i < tiles.Length; i++) {
                SendNativeCommandToTile(
                    i,
                    new { cmd = "set_mirror", enabled },
                    $"window.__omniSetMirrorEnabled&&window.__omniSetMirrorEnabled({(enabled ? "true" : "false")});");
            }
            bridgeService?.NotifySettingsChanged();
        }));

        box.AddView(MakeSwitchRow(S["QuadBridgeFailoverToggle"], store.QuadAutoFailoverEnabled, enabled => {
            store.QuadAutoFailoverEnabled = enabled;
            bridgeService?.NotifySettingsChanged();
        }));

        box.AddView(MakeSwitchRow(S["QuadBridgeKeepScreenToggle"], store.QuadKeepScreenOn, enabled => {
            store.QuadKeepScreenOn = enabled;
            ApplyKeepScreenOnFlag(enable: isCurrentlyVisible);
        }));

        LinearLayout actionRow = new(activity) { Orientation = Orientation.Horizontal };
        actionRow.SetPadding(0, Dp(10), 0, Dp(6));
        Button syncBtn = MakeBarButton(S["QuadBridgeForceSyncBtn"], primary: true);
        syncBtn.Click += (_, _) => {
            DispatchForceSyncAll();
            ShowToast(S["QuadSyncTriggeredToast"]);
        };
        actionRow.AddView(syncBtn, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f) { RightMargin = Dp(6) });

        Button xrayBtn = MakeBarButton(S["QuadBridgeXrayBtn"], primary: false);
        xrayBtn.Click += (_, _) => {
            DispatchRequestXrayAll();
            ShowToast(S["QuadXrayTriggeredToast"]);
        };
        actionRow.AddView(xrayBtn, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f));
        box.AddView(actionRow);

        // Live Android Permissions section
        TextView permHeader = new(activity) {
            Text = S["QuadPermsHeader"],
            TextSize = 12f,
            Typeface = Typeface.DefaultBold,
        };
        permHeader.SetTextColor(Color.ParseColor("#9FB4DF"));
        permHeader.SetPadding(0, Dp(8), 0, Dp(4));
        box.AddView(permHeader);

        TextView permStatusTv = new(activity) {
            Text = FormatPermissionsSummary(),
            TextSize = 11.5f,
        };
        permStatusTv.SetTextColor(Color.ParseColor("#DCE6FF"));
        permStatusTv.SetPadding(0, 0, 0, Dp(6));
        box.AddView(permStatusTv);

        Button permBtn = MakeBarButton(S["QuadPermsGrantBtn"], primary: false);
        permBtn.Click += (_, _) => RequestMissingQuadPermissions(showAlreadyGrantedToast: true);
        box.AddView(permBtn, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        Button loginModalBtn = MakeBarButton(S["QuadLoginGoogleBtn"], primary: true);
        loginModalBtn.Click += (_, _) => ShowGoogleLoginModal();
        box.AddView(loginModalBtn, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent) {
            TopMargin = Dp(8),
        });

        Button clearBtn = MakeBarButton(S["QuadClearSessionBtn"], primary: false);
        ApplyBarButtonStyle(clearBtn, Color.ParseColor("#2B161C"), Color.ParseColor("#991B1B"), Color.ParseColor("#FCA5A5"));
        clearBtn.Click += (_, _) => ConfirmClearSession();
        box.AddView(clearBtn, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent) {
            TopMargin = Dp(8),
        });

        OneUiModalDialog.Show(
            activity,
            S["QuadBridgeSheetTitle"],
            customContent: box,
            icon: OneUiIconType.Sparkles,
            iconBadgeColor: OneUiTheme.Primary,
            positiveText: S["OkBtn"]);
    }

    // ==================== PERMISSIONS & FILE/MEDIA CHOOSER ====================

    bool HasMicPermission() =>
        activity.CheckSelfPermission(Android.Manifest.Permission.RecordAudio) == Permission.Granted;

    bool HasCameraPermission() =>
        activity.CheckSelfPermission(Android.Manifest.Permission.Camera) == Permission.Granted;

    bool HasMediaPermission() {
        if (OperatingSystem.IsAndroidVersionAtLeast(33)) {
            return activity.CheckSelfPermission(Android.Manifest.Permission.ReadMediaImages) == Permission.Granted ||
                   activity.CheckSelfPermission(Android.Manifest.Permission.ReadMediaVideo) == Permission.Granted ||
                   activity.CheckSelfPermission(Android.Manifest.Permission.ReadMediaAudio) == Permission.Granted;
        }
        return activity.CheckSelfPermission(Android.Manifest.Permission.ReadExternalStorage) == Permission.Granted;
    }

    string FormatPermissionsSummary() => string.Format(
        S["QuadPermsStatusFmt"],
        HasMicPermission() ? "✓" : "✗",
        HasCameraPermission() ? "✓" : "✗",
        HasMediaPermission() ? "✓" : "✗");

    void RequestMissingQuadPermissions(bool showAlreadyGrantedToast) {
        List<string> missing = [];
        if (!HasMicPermission()) {
            missing.Add(Android.Manifest.Permission.RecordAudio);
        }
        if (!HasCameraPermission()) {
            missing.Add(Android.Manifest.Permission.Camera);
        }
        if (OperatingSystem.IsAndroidVersionAtLeast(33)) {
            if (activity.CheckSelfPermission(Android.Manifest.Permission.ReadMediaImages) != Permission.Granted) {
                missing.Add(Android.Manifest.Permission.ReadMediaImages);
            }
            if (activity.CheckSelfPermission(Android.Manifest.Permission.ReadMediaVideo) != Permission.Granted) {
                missing.Add(Android.Manifest.Permission.ReadMediaVideo);
            }
            if (activity.CheckSelfPermission(Android.Manifest.Permission.ReadMediaAudio) != Permission.Granted) {
                missing.Add(Android.Manifest.Permission.ReadMediaAudio);
            }
        } else if (activity.CheckSelfPermission(Android.Manifest.Permission.ReadExternalStorage) != Permission.Granted) {
            missing.Add(Android.Manifest.Permission.ReadExternalStorage);
        }

        if (missing.Count == 0) {
            if (showAlreadyGrantedToast) {
                ShowToast(S["QuadPermsAllGrantedToast"]);
            }
            return;
        }
        activity.RequestPermissions(missing.ToArray(), ReqStartupPermissions);
    }

    void HandleWebViewPermissionRequest(PermissionRequest request) {
        if (isDisposed || request == null) {
            return;
        }
        activity.RunOnUiThread(() => {
            if (isDisposed) {
                try { request.Deny(); } catch { }
                return;
            }
            if (!IsTrustedWebPermissionOrigin(request.Origin)) {
                try { request.Deny(); } catch { }
                return;
            }
            string[] requested = request.GetResources() ?? [];
            List<string> neededAndroidPerms = [];
            foreach (string res in requested) {
                if (res == PermissionRequest.ResourceAudioCapture && !HasMicPermission()) {
                    neededAndroidPerms.Add(Android.Manifest.Permission.RecordAudio);
                } else if (res == PermissionRequest.ResourceVideoCapture && !HasCameraPermission()) {
                    neededAndroidPerms.Add(Android.Manifest.Permission.Camera);
                }
            }
            if (neededAndroidPerms.Count == 0) {
                GrantApprovedWebResources(request);
                return;
            }
            try { pendingWebPermissionRequest?.Deny(); } catch { }
            pendingWebPermissionRequest = request;
            activity.RequestPermissions(neededAndroidPerms.Distinct().ToArray(), ReqWebViewPermission);
        });
    }

    void HandleWebViewPermissionCanceled(PermissionRequest request) {
        activity.RunOnUiThread(() => {
            if (ReferenceEquals(pendingWebPermissionRequest, request)) {
                pendingWebPermissionRequest = null;
            }
        });
    }

    void GrantApprovedWebResources(PermissionRequest request) {
        try {
            string[] requested = request.GetResources() ?? [];
            List<string> approved = [];
            foreach (string res in requested) {
                if (res == PermissionRequest.ResourceAudioCapture) {
                    if (HasMicPermission()) {
                        approved.Add(res);
                    }
                } else if (res == PermissionRequest.ResourceVideoCapture) {
                    if (HasCameraPermission()) {
                        approved.Add(res);
                    }
                } else if (res == PermissionRequest.ResourceProtectedMediaId || res == PermissionRequest.ResourceMidiSysex) {
                    approved.Add(res);
                }
            }
            if (approved.Count > 0) {
                request.Grant(approved.ToArray());
            } else {
                request.Deny();
            }
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD_PERM", $"WebView permission grant error: {ex.Message}");
        }
    }

    public bool OnRequestPermissionsResult(int requestCode, string[] permissions, Permission[] grantResults) {
        if (requestCode == ReqWebViewPermission) {
            if (pendingWebPermissionRequest != null) {
                PermissionRequest req = pendingWebPermissionRequest;
                pendingWebPermissionRequest = null;
                GrantApprovedWebResources(req);
            }
            return true;
        }
        if (requestCode == ReqStartupPermissions) {
            if (grantResults is { Length: > 0 } && grantResults.Any(g => g == Permission.Granted)) {
                ShowToast(S["QuadPermsGrantedToast"]);
            }
            return true;
        }
        return false;
    }

    bool HandleShowFileChooser(IValueCallback filePathCallback, WebChromeClient.FileChooserParams fileChooserParams) {
        try {
            pendingFilePathCallback?.OnReceiveValue(null);
        } catch {
            // Clear any previous dangling callback
        }
        pendingFilePathCallback = filePathCallback;
        pendingCameraPhotoUri = null;
        pendingCameraVideoUri = null;

        try {
            string[] rawAccept = fileChooserParams?.GetAcceptTypes() ?? [];
            List<string> mimeList = [];
            foreach (string entry in rawAccept) {
                if (string.IsNullOrWhiteSpace(entry)) {
                    continue;
                }
                foreach (string part in entry.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)) {
                    if (part.Contains('/')) {
                        mimeList.Add(part);
                    } else if (part.StartsWith('.')) {
                        string ext = part.TrimStart('.').ToLowerInvariant();
                        string mapped = MimeTypeMap.Singleton?.GetMimeTypeFromExtension(ext);
                        if (!string.IsNullOrWhiteSpace(mapped)) {
                            mimeList.Add(mapped);
                        }
                    }
                }
            }

            Intent contentIntent = new(Intent.ActionGetContent);
            contentIntent.AddCategory(Intent.CategoryOpenable);
            if (mimeList.Count == 1) {
                contentIntent.SetType(mimeList[0]);
            } else {
                contentIntent.SetType("*/*");
                if (mimeList.Count > 1) {
                    contentIntent.PutExtra(Intent.ExtraMimeTypes, mimeList.Distinct().ToArray());
                }
            }
            if (fileChooserParams?.Mode == ChromeFileChooserMode.OpenMultiple) {
                contentIntent.PutExtra(Intent.ExtraAllowMultiple, true);
            }

            bool wantsImage = mimeList.Count == 0 || mimeList.Any(m => m == "*/*" || m.StartsWith("image/", StringComparison.OrdinalIgnoreCase));
            bool wantsVideo = mimeList.Count == 0 || mimeList.Any(m => m == "*/*" || m.StartsWith("video/", StringComparison.OrdinalIgnoreCase));

            List<IParcelable> extraIntents = [];
            if (HasCameraPermission()) {
                if (wantsImage) {
                    string photoName = $"quad_img_{DateTimeOffset.UtcNow.ToUnixTimeMilliseconds()}.jpg";
                    string fullPhoto = Path.Combine(OmniApkFileProvider.GetCaptureDirectory(activity), photoName);
                    if (!File.Exists(fullPhoto)) {
                        File.WriteAllBytes(fullPhoto, []);
                    }
                    pendingCameraPhotoUri = OmniApkFileProvider.GetCaptureUri(activity, photoName);
                    Intent camIntent = new(MediaStore.ActionImageCapture);
                    camIntent.PutExtra(MediaStore.ExtraOutput, pendingCameraPhotoUri);
                    camIntent.AddFlags(ActivityFlags.GrantWriteUriPermission | ActivityFlags.GrantReadUriPermission);
                    extraIntents.Add(camIntent);
                }
                if (wantsVideo) {
                    string videoName = $"quad_vid_{DateTimeOffset.UtcNow.ToUnixTimeMilliseconds()}.mp4";
                    string fullVideo = Path.Combine(OmniApkFileProvider.GetCaptureDirectory(activity), videoName);
                    if (!File.Exists(fullVideo)) {
                        File.WriteAllBytes(fullVideo, []);
                    }
                    pendingCameraVideoUri = OmniApkFileProvider.GetCaptureUri(activity, videoName);
                    Intent vidIntent = new(MediaStore.ActionVideoCapture);
                    vidIntent.PutExtra(MediaStore.ExtraOutput, pendingCameraVideoUri);
                    vidIntent.AddFlags(ActivityFlags.GrantWriteUriPermission | ActivityFlags.GrantReadUriPermission);
                    extraIntents.Add(vidIntent);
                }
            }

            Intent chooser = Intent.CreateChooser(contentIntent, S["QuadChooserTitle"]);
            if (extraIntents.Count > 0) {
                chooser.PutExtra(Intent.ExtraInitialIntents, extraIntents.ToArray());
            }

#pragma warning disable CA1422
            activity.StartActivityForResult(chooser, ReqFileChooser);
#pragma warning restore CA1422
            return true;
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD_FILE", $"File chooser launch failed: {ex.Message}");
            try { pendingFilePathCallback?.OnReceiveValue(null); } catch { }
            pendingFilePathCallback = null;
            return false;
        }
    }

    public bool OnActivityResult(int requestCode, Result resultCode, Intent data) {
        if (requestCode != ReqFileChooser) {
            return false;
        }
        if (pendingFilePathCallback == null) {
            return true;
        }
        IValueCallback cb = pendingFilePathCallback;
        pendingFilePathCallback = null;

        try {
            List<Android.Net.Uri> results = [];
            if (resultCode == Result.Ok) {
                if (data?.ClipData != null && data.ClipData.ItemCount > 0) {
                    for (int i = 0; i < data.ClipData.ItemCount; i++) {
                        Android.Net.Uri u = data.ClipData.GetItemAt(i)?.Uri;
                        if (u != null) {
                            results.Add(u);
                        }
                    }
                } else if (data?.Data != null) {
                    results.Add(data.Data);
                } else if (HasNonEmptyCapture(pendingCameraPhotoUri)) {
                    results.Add(pendingCameraPhotoUri);
                } else if (HasNonEmptyCapture(pendingCameraVideoUri)) {
                    results.Add(pendingCameraVideoUri);
                }
            }
            cb.OnReceiveValue(results.Count > 0 ? Java.Lang.Object.FromArray(results.ToArray()) : null);
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD_FILE", $"File chooser result error: {ex.Message}");
            try { cb.OnReceiveValue(null); } catch { }
        } finally {
            pendingCameraPhotoUri = null;
            pendingCameraVideoUri = null;
        }
        return true;
    }

    bool HasNonEmptyCapture(Android.Net.Uri uri) {
        if (uri?.PathSegments == null || uri.PathSegments.Count != 2) {
            return false;
        }
        try {
            string full = Path.Combine(OmniApkFileProvider.GetCaptureDirectory(activity), Path.GetFileName(uri.PathSegments[1]));
            return File.Exists(full) && new FileInfo(full).Length > 0;
        } catch {
            return false;
        }
    }

    // ==================== IQuadActivityHost IMPLEMENTATION ====================

    public void OnBridgeSnapshotChanged(QuadBridgeSnapshot snapshot) {
        if (isDisposed || snapshot == null) {
            return;
        }
        activity.RunOnUiThread(() => {
            if (isDisposed || bridgeBtn == null) {
                return;
            }
            if (!snapshot.MirrorEnabled) {
                bridgeBtn.Text = S["QuadBridgePillPaused"];
                ApplyBarButtonStyle(bridgeBtn, Color.ParseColor("#241F29"), Color.ParseColor("#5A4A6A"), Color.ParseColor("#D1C4E9"));
                return;
            }
            if (!snapshot.HasPairSecret || snapshot.CloudStatus == "no_key") {
                bridgeBtn.Text = S["QuadBridgePillNoKey"];
                ApplyBarButtonStyle(bridgeBtn, Color.ParseColor("#332312"), Color.ParseColor("#B45309"), Color.ParseColor("#FDE68A"));
                return;
            }
            if (snapshot.CloudStatus == "ok" || snapshot.TotalSyncedTurns > 0 || snapshot.TotalSyncUpdates > 0) {
                bridgeBtn.Text = snapshot.TotalSyncUpdates > 0
                    ? string.Format(S["QuadBridgePillLiveFmt"], snapshot.TotalSyncedTurns, snapshot.TotalSyncUpdates)
                    : string.Format(S["QuadBridgePillOkFmt"], snapshot.TotalSyncedTurns);
                ApplyBarButtonStyle(bridgeBtn, Color.ParseColor("#0F2E2A"), Color.ParseColor("#14B8A6"), Color.ParseColor("#CCFBF1"));
                return;
            }
            bridgeBtn.Text = string.Format(S["QuadBridgePillIdleFmt"], snapshot.ConnectedTiles);
            ApplyBarButtonStyle(bridgeBtn, Color.ParseColor("#1C2333"), Color.ParseColor("#2E3852"), Color.ParseColor("#E6ECF8"));
        });
    }

    public void OnAuthExpiredDetected(int slotIndex, int httpStatus, string detail) {
        if (isDisposed) {
            return;
        }
        _ = Task.Run(() => {
            GoogleSessionCookieImporter.CookieJarAudit jar;
            try {
                jar = GoogleSessionCookieImporter.AuditWebViewCookieJar();
            } catch (Exception ex) {
                OmniLogger.Warn("QUAD", $"AuthExpired CookieJarAudit warning: {ex.Message}");
                jar = new GoogleSessionCookieImporter.CookieJarAudit();
            }
            if (isDisposed) {
                return;
            }
            activity.RunOnUiThread(() => {
                if (isDisposed || authBanner == null || authBannerText == null) {
                    return;
                }
                string osidMark = jar.HasAiStudioOsid ? "✓" : "✗";
                string tsMark = jar.HasGooglePsidTs ? "✓" : "✗";
                authBannerText.Text = string.Format(S["QuadAuthExpiredFmt"], slotIndex + 1, httpStatus, osidMark, tsMark);
                if (!bannerDismissedManually) {
                    authBanner.Visibility = ViewStates.Visible;
                    RefreshClipboardHintState();
                }
            });
        });
    }

    public void DispatchPromptToTile(int slotIndex, string promptText, string reason) {
        activity.RunOnUiThread(() => {
            if (isDisposed || slotIndex < 0 || slotIndex >= tiles.Length) {
                return;
            }
            SendPromptToTile(slotIndex, promptText);
            if (reason == "QUOTA_FAILOVER") {
                int prevSlot = (slotIndex + 3) % 4;
                ShowToast(string.Format(S["QuadFailoverToastFmt"], prevSlot + 1, slotIndex + 1), longDuration: true);
            }
        });
    }

    public void DispatchOpenUrlOnTile(int slotIndex, string url) {
        activity.RunOnUiThread(() => {
            if (isDisposed || slotIndex < 0 || slotIndex >= tiles.Length) {
                return;
            }
            if (tiles[slotIndex]?.WebView != null) {
                tiles[slotIndex].IsLoaded = true;
                tiles[slotIndex].WebView.LoadUrl(url);
            }
        });
    }

    public void DispatchSetZoomPercent(int newPercent) {
        activity.RunOnUiThread(() => {
            if (!isDisposed) {
                SetZoomPercent(newPercent);
            }
        });
    }

    public void DispatchSetDesktopMode(bool desktopMode, int? newZoomPercent, bool reload) {
        activity.RunOnUiThread(() => {
            if (!isDisposed) {
                SetDesktopMode(desktopMode, newZoomPercent, reload);
            }
        });
    }

    public void DispatchExpandTile(int slotIndex, bool closeOthers = false) {
        activity.RunOnUiThread(() => {
            if (!isDisposed) {
                ConfigureOpenMode(slotIndex, closeOthers);
            }
        });
    }

    public void DispatchReloadTile(int slotIndex) {
        activity.RunOnUiThread(() => {
            if (!isDisposed) {
                ReloadSingleTile(slotIndex);
            }
        });
    }

    public void DispatchRequestXrayAll() {
        activity.RunOnUiThread(() => {
            if (isDisposed) {
                return;
            }
            for (int i = 0; i < tiles.Length; i++) {
                SendNativeCommandToTile(i, new { cmd = "request_xray" }, "window.__omniRequestXray&&window.__omniRequestXray();");
            }
        });
    }

    public void DispatchForceSyncAll() {
        activity.RunOnUiThread(() => {
            if (isDisposed) {
                return;
            }
            for (int i = 0; i < tiles.Length; i++) {
                SendNativeCommandToTile(i, new { cmd = "force_sync" }, "window.__omniForceSync&&window.__omniForceSync(true);");
            }
        });
    }

    public void DispatchTileRpcCommand(int slotIndex, string requestId, string commandName, string argsJson, string fallbackJs) {
        activity.RunOnUiThread(() => {
            if (isDisposed || slotIndex < 0 || slotIndex >= tiles.Length) {
                return;
            }
            JsonElement parsedArgs = default;
            bool hasArgs = false;
            try {
                using JsonDocument doc = JsonDocument.Parse(string.IsNullOrWhiteSpace(argsJson) ? "{}" : argsJson);
                parsedArgs = doc.RootElement.Clone();
                hasArgs = true;
            } catch {
                hasArgs = false;
            }
            object cmdObj = hasArgs
                ? new { cmd = commandName, requestId, args = parsedArgs }
                : new { cmd = commandName, requestId };
            SendNativeCommandToTile(slotIndex, cmdObj, fallbackJs);
        });
    }

    public QuadTileInfo[] GetTileInfosSnapshot() {
        QuadTileInfo[] list = new QuadTileInfo[tiles.Length];
        for (int i = 0; i < tiles.Length; i++) {
            string url = tiles[i]?.LastUrl ?? "";
            list[i] = bridgeService != null
                ? bridgeService.BuildTileInfo(i, url)
                : new QuadTileInfo { Index = i, Url = url };
        }
        return list;
    }

    // ==================== SESSION AUTH, HELP & NAVIGATION ====================

    static bool IsAccountsLoginUrl(string url) =>
        !string.IsNullOrWhiteSpace(url) && url.Contains("accounts.google.", StringComparison.OrdinalIgnoreCase);

    static bool IsGoogleAuthFlowUrl(string url) {
        if (string.IsNullOrWhiteSpace(url)) {
            return false;
        }
        if (!Uri.TryCreate(url, UriKind.Absolute, out Uri uri)) {
            return url.Contains("accounts.google.", StringComparison.OrdinalIgnoreCase);
        }
        string host = (uri.Host ?? "").ToLowerInvariant();
        return host.StartsWith("accounts.google.", StringComparison.Ordinal)
            || host == "accounts.youtube.com"
            || host == "gds.google.com"
            || host == "signin.google.com";
    }

    static bool IsTrustedGoogleBridgeUrl(string url) {
        if (string.IsNullOrWhiteSpace(url)) {
            return false;
        }
        try {
            Uri uri = new(url);
            if (!string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)) {
                return false;
            }
            string host = uri.Host.ToLowerInvariant();
            return host == "aistudio.google.com" || host.EndsWith(".aistudio.google.com", StringComparison.Ordinal);
        } catch {
            return false;
        }
    }

    static bool IsTrustedWebPermissionOrigin(Android.Net.Uri origin) {
        if (origin == null || !string.Equals(origin.Scheme, "https", StringComparison.OrdinalIgnoreCase)) {
            return false;
        }
        string host = (origin.Host ?? "").ToLowerInvariant();
        return host == "aistudio.google.com" ||
               host == "google.com" ||
               host.EndsWith(".google.com", StringComparison.Ordinal) ||
               host.EndsWith(".googleusercontent.com", StringComparison.Ordinal) ||
               host.EndsWith(".gstatic.com", StringComparison.Ordinal) ||
               host.EndsWith(".run.app", StringComparison.Ordinal);
    }

    bool AnyTileOnLoginPage() {
        for (int i = 0; i < tiles.Length; i++) {
            string u = tiles[i]?.LastUrl ?? tiles[i]?.WebView?.Url ?? "";
            if (IsAccountsLoginUrl(u)) {
                return true;
            }
        }
        return false;
    }

    void RefreshAuthBannerVisibility() {
        if (isDisposed || authBanner == null) {
            return;
        }
        bool needsLogin = AnyTileOnLoginPage();
        if (!needsLogin) {
            bannerDismissedManually = false;
            authBanner.Visibility = ViewStates.Gone;
            return;
        }
        if (!bannerDismissedManually) {
            authBanner.Visibility = ViewStates.Visible;
        }
        RefreshClipboardHintState();
    }

    void RefreshClipboardHintState() {
        if (isDisposed) {
            return;
        }
        string clip = ReadClipboardText();
        bool hasCookiesReady = GoogleSessionCookieImporter.LooksLikeCookiePayload(clip);
        if (hasCookiesReady && AnyTileOnLoginPage()) {
            ApplyBarButtonStyle(authBannerImportBtn, Color.ParseColor("#0F766E"), Color.ParseColor("#2DD4BF"), Color.White);
            authBannerImportBtn.Text = S["QuadImportClipboardReadyBtn"];
            ApplyBarButtonStyle(pasteBtn, Color.ParseColor("#0F766E"), Color.ParseColor("#2DD4BF"), Color.White);
            pasteBtn.Text = S["QuadImportClipboardReadyBtn"];
            bannerDismissedManually = false;
            authBanner.Visibility = ViewStates.Visible;
        } else {
            ApplyBarButtonStyle(authBannerImportBtn, OneUiTheme.Primary, OneUiTheme.PrimaryHigh, Color.White);
            authBannerImportBtn.Text = S["QuadPasteSessionBtn"];
            ApplyBarButtonStyle(pasteBtn, OneUiTheme.Primary, OneUiTheme.PrimaryHigh, Color.White);
            pasteBtn.Text = S["QuadPasteSessionBtn"];
        }
    }

    void OpenAiStudioInBrowser() => OpenUrlInEdgeOrBrowser(DefaultQuadHomeUrl);

    void ShowSessionHelpModal() {
        LinearLayout box = new(activity) { Orientation = Orientation.Vertical };
        box.SetPadding(Dp(16), Dp(8), Dp(16), Dp(4));

        TextView guideTv = new(activity) {
            Text = S["QuadHelpBody"],
            TextSize = 12.5f,
        };
        guideTv.SetTextColor(Color.ParseColor("#DCE6FF"));
        guideTv.SetLineSpacing(Dp(2), 1.15f);
        box.AddView(guideTv);

        Button clearBtn = MakeBarButton(S["QuadClearSessionBtn"], primary: false);
        ApplyBarButtonStyle(clearBtn, Color.ParseColor("#2B161C"), Color.ParseColor("#991B1B"), Color.ParseColor("#FCA5A5"));
        clearBtn.Click += (_, _) => ConfirmClearSession();
        box.AddView(clearBtn, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent) {
            TopMargin = Dp(12),
        });

        Button loginHelpBtn = MakeBarButton(S["QuadLoginGoogleBtn"], primary: true);
        loginHelpBtn.Click += (_, _) => ShowGoogleLoginModal();
        box.AddView(loginHelpBtn, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent) {
            TopMargin = Dp(10),
        });

        OneUiModalDialog.Show(
            activity,
            S["QuadHelpTitle"],
            customContent: box,
            icon: OneUiIconType.HelpQuestion,
            iconBadgeColor: OneUiTheme.Primary,
            positiveText: S["QuadOpenEdgeBtn"],
            onPositive: () => OpenAiStudioInBrowser(),
            negativeText: S["QuadPasteSessionBtn"],
            onNegative: () => OnPasteSessionClicked());
    }

    void ConfirmClearSession() {
        OneUiModalDialog.Show(
            activity,
            S["QuadClearConfirmTitle"],
            message: S["QuadClearConfirmMsg"],
            icon: OneUiIconType.Lock,
            iconBadgeColor: OneUiTheme.FunctionalRed,
            positiveText: S["QuadClearSessionBtn"],
            onPositive: () => _ = ClearWebViewSessionAndReloadAsync(),
            negativeText: S["CancelBtn"]);
    }

    void OnPasteSessionClicked() {
        string clip = ReadClipboardText();
        if (GoogleSessionCookieImporter.LooksLikeCookiePayload(clip)) {
            _ = ApplyCookieImportAndReloadAsync(clip, fromClipboard: true);
            return;
        }
        ShowManualPasteDialog(clip);
    }

    void ShowManualPasteDialog(string initialText) {
        LinearLayout box = new(activity) { Orientation = Orientation.Vertical };
        box.SetPadding(Dp(16), Dp(10), Dp(16), Dp(4));

        TextView hintTv = new(activity) {
            Text = S["QuadPasteDialogHint"],
            TextSize = 12.5f,
        };
        hintTv.SetTextColor(Color.ParseColor("#B8C4DC"));
        hintTv.SetPadding(0, 0, 0, Dp(10));
        box.AddView(hintTv);

        EditText input = new(activity) {
            Hint = "[{\"name\":\"__Secure-1PSID\",...}] or {\"format\":\"cavern_cookie_bundle_v1\",...}",
            Text = string.IsNullOrWhiteSpace(initialText) ? "" : initialText,
            InputType = InputTypes.ClassText | InputTypes.TextFlagMultiLine | InputTypes.TextFlagNoSuggestions,
            TextSize = 11.5f,
            Typeface = Typeface.Monospace,
        };
        input.SetMinLines(4);
        input.SetMaxLines(8);
        input.SetTextColor(Color.White);
        input.SetHintTextColor(Color.ParseColor("#6E7B96"));
        input.Background = OneUiTheme.CreateRoundedDrawable(
            activity, Color.ParseColor("#121725"), 12f, Color.ParseColor("#2E3B58"), 1f);
        input.SetPadding(Dp(10), Dp(8), Dp(10), Dp(8));
        box.AddView(input);

        OneUiModalDialog.Show(
            activity,
            S["QuadPasteDialogTitle"],
            customContent: box,
            icon: OneUiIconType.Sparkles,
            iconBadgeColor: OneUiTheme.Primary,
            positiveText: S["QuadPasteImportBtn"],
            onPositive: () => _ = ApplyCookieImportAndReloadAsync(input.Text ?? "", fromClipboard: false),
            negativeText: S["CancelBtn"]);
    }

    async Task ClearWebViewSessionAndReloadAsync() {
        await GoogleSessionCookieImporter.ClearWebViewSessionAsync();
        if (isDisposed) {
            return;
        }
        activity.RunOnUiThread(() => {
            if (isDisposed) {
                return;
            }
            ShowToast(S["QuadSessionClearedToast"]);
            LoadHomeAllTiles();
        });
    }

    async Task ApplyCookieImportAndReloadAsync(string rawPayload, bool fromClipboard) {
        if (string.IsNullOrWhiteSpace(rawPayload)) {
            ShowToast(S["QuadSessionEmptyToast"]);
            return;
        }
        GoogleSessionCookieImporter.ImportResult res =
            await GoogleSessionCookieImporter.ImportIntoWebViewCookieManagerAsync(rawPayload);
        if (isDisposed) {
            return;
        }
        activity.RunOnUiThread(() => {
            if (isDisposed) {
                return;
            }
            if (!res.Ok) {
                ShowToast(string.Format(S["QuadSessionInvalidFmt"], res.Error));
                return;
            }
            if (fromClipboard) {
                ClearClipboardBestEffort();
            }
            GoogleSessionCookieImporter.CookieJarAudit jar = GoogleSessionCookieImporter.AuditWebViewCookieJar();
            RefreshClipboardHintState();

            if (!jar.HasCompleteSession) {
                // Honest diagnostic: never claim success when HttpOnly/HSID/LSID/OSID are missing!
                bannerDismissedManually = false;
                if (authBanner != null) {
                    authBanner.Visibility = ViewStates.Visible;
                }
                ShowIncompleteCookiesDiagnosticDialog(res, jar);
                return;
            }

            if (!jar.HasStrictAccountsLsid) {
                ShowToast(string.Format(S["QuadSessionMissingAccountsWarnFmt"], res.ImportedCount), longDuration: true);
            } else {
                string msg = string.Format(S["QuadSessionImportedFmt"], res.ImportedCount);
                if (fromClipboard) {
                    msg += " · " + S["QuadClipboardClearedNote"];
                }
                ShowToast(msg);
            }
            bannerDismissedManually = false;
            if (authBanner != null) {
                authBanner.Visibility = ViewStates.Gone;
            }
            LoadHomeAllTiles();
        });
    }

    string ReadClipboardText() {
        try {
            Android.Content.ClipboardManager cm = (Android.Content.ClipboardManager)activity.GetSystemService(Context.ClipboardService);
            if (cm?.HasPrimaryClip != true || cm.PrimaryClip == null || cm.PrimaryClip.ItemCount <= 0) {
                return "";
            }
            return cm.PrimaryClip.GetItemAt(0)?.CoerceToText(activity)?.ToString() ?? "";
        } catch {
            return "";
        }
    }

    void ClearClipboardBestEffort() {
        try {
            Android.Content.ClipboardManager cm = (Android.Content.ClipboardManager)activity.GetSystemService(Context.ClipboardService);
            if (cm == null) {
                return;
            }
            if (OperatingSystem.IsAndroidVersionAtLeast(28)) {
                cm.ClearPrimaryClip();
            } else {
                cm.PrimaryClip = ClipData.NewPlainText("", "");
            }
        } catch {
            // Best effort
        }
    }

    void TriggerNewChatOnTile(int index) {
        if (isDisposed || index < 0 || index >= tiles.Length || bridgeService == null) {
            return;
        }
        _ = Task.Run(async () => {
            (bool ok, string status, string detail) = await bridgeService.TriggerNewChatFromUiAsync(index).ConfigureAwait(false);
            activity.RunOnUiThread(() => {
                if (isDisposed) {
                    return;
                }
                if (ok) {
                    ShowToast(string.Format(S["QuadNewChatOkToastFmt"], index + 1));
                } else if (status is "busy" or "busy_timeout") {
                    ShowToast(string.Format(S["QuadNewChatBusyToastFmt"], index + 1), longDuration: true);
                } else {
                    ShowToast(string.Format(S["QuadNewChatFailToastFmt"], index + 1, detail), longDuration: true);
                }
            });
        });
    }

    void SendPromptToTile(int index, string promptText) {
        if (index < 0 || index >= tiles.Length || tiles[index]?.WebView == null) {
            return;
        }
        string js = QuadEmbeddedBridgeScript.BuildSendPromptJs(promptText);
        SendNativeCommandToTile(index, new { cmd = "send_prompt", prompt = promptText }, js);
    }

    void SendPromptToAllTiles(string promptText, string reason) {
        for (int i = 0; i < tiles.Length; i++) {
            if (tiles[i]?.IsLoaded == true) {
                SendPromptToTile(i, promptText);
            }
        }
        if (promptText == "." && reason == "MANUAL_DOT") {
            ShowToast(S["QuadDotSentToast"]);
        }
    }

    public void ConfigureOpenMode(int singleSlot, bool closeOthers) {
        if (isDisposed) {
            return;
        }
        if (singleSlot is >= 0 and < 4) {
            if (closeOthers) {
                for (int i = 0; i < tiles.Length; i++) {
                    if (i != singleSlot && tiles[i]?.IsLoaded == true) {
                        UnloadSlot(i);
                    }
                }
            }
            EnsureSlotLoaded(singleSlot);
            SetExpandedTile(singleSlot);
        } else {
            EnsureAllTilesLoaded();
            SetExpandedTile(-1);
        }
    }

    void EnsureSlotLoaded(int index) {
        if (index < 0 || index >= tiles.Length) {
            return;
        }
        TileSlot slot = tiles[index];
        if (slot?.WebView == null || slot.IsLoaded) {
            return;
        }
        slot.IsLoaded = true;
        slot.LastUrl = slot.HomeUrl;
        slot.WebView.LoadUrl(slot.HomeUrl);
    }

    void EnsureAllTilesLoaded() {
        for (int i = 0; i < tiles.Length; i++) {
            EnsureSlotLoaded(i);
        }
    }

    void UnloadSlot(int index) {
        if (index < 0 || index >= tiles.Length) {
            return;
        }
        TileSlot slot = tiles[index];
        if (slot?.WebView == null) {
            return;
        }
        slot.IsLoaded = false;
        slot.LastUrl = "";
        try {
            slot.HostPort?.Close();
        } catch {
            // Best effort
        }
        slot.HostPort = null;
        bridgeService?.MarkTileDisconnected(index);
        slot.WebView.StopLoading();
        slot.WebView.LoadUrl("about:blank");
        slot.StatusDot.SetTextColor(OneUiTheme.FunctionalAmber);
        slot.TitleTv.Text = $"T{index + 1} /u/{index}";
    }

    void LoadHomeAllTiles() {
        bool anyLoaded = LoadedSlotCount > 0;
        for (int i = 0; i < tiles.Length; i++) {
            WebView wv = tiles[i]?.WebView;
            if (wv == null || (anyLoaded && !tiles[i].IsLoaded)) {
                continue;
            }
            tiles[i].IsLoaded = true;
            tiles[i].LastUrl = tiles[i].HomeUrl;
            wv.LoadUrl(tiles[i].HomeUrl);
        }
    }

    void ReloadSingleTile(int index) {
        if (index < 0 || index >= tiles.Length) {
            return;
        }
        TileSlot s = tiles[index];
        if (s?.WebView == null) {
            return;
        }
        s.IsLoaded = true;
        if (string.IsNullOrWhiteSpace(s.WebView.Url) || s.WebView.Url == "about:blank" || IsAccountsLoginUrl(s.WebView.Url)) {
            s.WebView.LoadUrl(s.HomeUrl);
        } else {
            s.WebView.Reload();
        }
    }

    void ReloadAllTiles() {
        for (int i = 0; i < tiles.Length; i++) {
            if (tiles[i]?.IsLoaded == true) {
                ReloadSingleTile(i);
            }
        }
    }

    void ToggleUserAgent() => SetDesktopMode(!useDesktopUa, newZoomPercent: null, reload: true);

    void SetDesktopMode(bool desktopMode, int? newZoomPercent, bool reload) {
        bool uaChanged = useDesktopUa != desktopMode;
        useDesktopUa = desktopMode;
        store.QuadUseDesktopUa = useDesktopUa;
        if (uaBtn != null) {
            uaBtn.Text = useDesktopUa ? S["QuadUaDesktop"] : S["QuadUaMobile"];
        }
        if (newZoomPercent.HasValue) {
            SetZoomPercent(newZoomPercent.Value);
        }
        if (uaChanged || reload) {
            for (int i = 0; i < tiles.Length; i++) {
                WebView wv = tiles[i]?.WebView;
                if (wv == null) {
                    continue;
                }
                ApplyUserAgent(wv.Settings);
                if (reload && tiles[i].IsLoaded) {
                    wv.Reload();
                }
            }
        }
        bridgeService?.NotifySettingsChanged();
    }

    void ToggleExpandTile(int index) => SetExpandedTile(expandedTileIndex == index ? -1 : index);

    void SetExpandedTile(int targetIndex) {
        expandedTileIndex = targetIndex is >= 0 and < 4 ? targetIndex : -1;
        if (expandedTileIndex < 0) {
            EnsureAllTilesLoaded();
            rowTop.Visibility = ViewStates.Visible;
            rowBottom.Visibility = ViewStates.Visible;
            for (int i = 0; i < 4; i++) {
                tiles[i].Container.Visibility = ViewStates.Visible;
                tiles[i].ExpandBtn.Text = "⤢";
            }
        } else {
            EnsureSlotLoaded(expandedTileIndex);
            bool inTop = expandedTileIndex < 2;
            rowTop.Visibility = inTop ? ViewStates.Visible : ViewStates.Gone;
            rowBottom.Visibility = inTop ? ViewStates.Gone : ViewStates.Visible;
            for (int i = 0; i < 4; i++) {
                tiles[i].Container.Visibility = i == expandedTileIndex ? ViewStates.Visible : ViewStates.Gone;
                tiles[i].ExpandBtn.Text = i == expandedTileIndex ? "⊞" : "⤢";
            }
        }
        // Re-apply synchronized desktop scale cleanly after layout settles (zero reload!)
        uiHandler.PostDelayed(ApplyViewportToAllTiles, 120);
        bridgeService?.NotifySettingsChanged();
    }

    void OpenTileUrlDialog(int index) {
        TileSlot slot = tiles[index];
        LinearLayout box = new(activity) { Orientation = Orientation.Vertical };
        box.SetPadding(Dp(14), Dp(6), Dp(14), Dp(4));

        EditText input = new(activity) {
            Text = string.IsNullOrWhiteSpace(slot.WebView.Url) ? slot.HomeUrl : slot.WebView.Url,
            InputType = InputTypes.ClassText | InputTypes.TextVariationUri,
            TextSize = 12.5f,
        };
        input.SetSingleLine(true);
        input.SetTextColor(Color.White);
        input.Background = OneUiTheme.CreateRoundedDrawable(
            activity, Color.ParseColor("#121725"), 12f, Color.ParseColor("#2E3B58"), 1f);
        input.SetPadding(Dp(10), Dp(8), Dp(10), Dp(8));
        box.AddView(input);

        TextView acctLabel = new(activity) {
            Text = S["QuadAccountSwitchHint"],
            TextSize = 11.5f,
        };
        acctLabel.SetTextColor(Color.ParseColor("#9FB4DF"));
        acctLabel.SetPadding(0, Dp(10), 0, Dp(6));
        box.AddView(acctLabel);

        LinearLayout acctRow = new(activity) { Orientation = Orientation.Horizontal };
        for (int u = 0; u < 4; u++) {
            int acctIdx = u;
            Button acctBtn = MakeBarButton($"/u/{acctIdx}", primary: acctIdx == index);
            acctBtn.Click += (_, _) => {
                input.Text = $"https://aistudio.google.com/u/{acctIdx}/apps?source=user&tag=created-by-you";
            };
            LinearLayout.LayoutParams lp = new(0, ViewGroup.LayoutParams.WrapContent, 1f);
            if (u < 3) {
                lp.RightMargin = Dp(5);
            }
            acctRow.AddView(acctBtn, lp);
        }
        box.AddView(acctRow);

        OneUiModalDialog.Show(
            activity,
            $"T{index + 1} URL",
            customContent: box,
            icon: OneUiIconType.Info,
            iconBadgeColor: OneUiTheme.Primary,
            positiveText: S["OkBtn"],
            onPositive: () => {
                string u = (input.Text ?? "").Trim();
                if (u.StartsWith("https://", StringComparison.OrdinalIgnoreCase) || u.StartsWith("http://", StringComparison.OrdinalIgnoreCase)) {
                    slot.IsLoaded = true;
                    slot.WebView.LoadUrl(u);
                } else {
                    ShowToast(S["QuadInvalidUrlToast"]);
                }
            },
            negativeText: $"⌂ /u/{index}",
            onNegative: () => { slot.IsLoaded = true; slot.WebView.LoadUrl(slot.HomeUrl); });
    }

    void UpdateTileState(int index, Color dotColor, string url) {
        if (isDisposed || index < 0 || index >= tiles.Length) {
            return;
        }
        activity.RunOnUiThread(() => {
            if (isDisposed) {
                return;
            }
            TileSlot slot = tiles[index];
            slot.StatusDot.SetTextColor(dotColor);
            if (!string.IsNullOrWhiteSpace(url)) {
                slot.LastUrl = url;
                Match m = Regex.Match(url, @"/u/(\d+)");
                string acct = m.Success ? $"/u/{m.Groups[1].Value}" : $"/u/{index}";
                string host = "";
                try {
                    host = new Uri(url).Host;
                } catch {
                    // Ignore malformed URI
                }
                string shortHost = host.Contains("accounts.google", StringComparison.OrdinalIgnoreCase)
                    ? "login"
                    : (host.Contains("aistudio", StringComparison.OrdinalIgnoreCase) ? "AI Studio" : host);
                slot.TitleTv.Text = $"T{index + 1} {acct} · {shortHost}";
                if (host.Contains("accounts.google", StringComparison.OrdinalIgnoreCase)) {
                    slot.StatusDot.SetTextColor(OneUiTheme.FunctionalAmber);
                }
            }
            RefreshAuthBannerVisibility();
        });
    }

    int Dp(float v) => OneUiTheme.Dp(activity, v);

    void ShowToast(string msg, bool longDuration = false) => activity.RunOnUiThread(() => {
        if (!isDisposed) {
            Toast.MakeText(activity, msg, longDuration ? ToastLength.Long : ToastLength.Short)?.Show();
        }
    });

    public void Dispose() {
        if (isDisposed) {
            return;
        }
        isDisposed = true;
        isCurrentlyVisible = false;
        ApplyKeepScreenOnFlag(enable: false);
        uiHandler.RemoveCallbacksAndMessages(null);
        try { pendingWebPermissionRequest?.Deny(); } catch { }
        pendingWebPermissionRequest = null;
        try { pendingFilePathCallback?.OnReceiveValue(null); } catch { }
        pendingFilePathCallback = null;

        CloseActiveLoginModal(reloadQuadTiles: false);
        try { bridgeService?.Dispose(); } catch { }
        bridgeService = null;

        for (int i = 0; i < tiles.Length; i++) {
            try {
                tiles[i]?.HostPort?.Close();
                if (tiles[i] != null) {
                    tiles[i].HostPort = null;
                }
                WebView wv = tiles[i]?.WebView;
                if (wv != null) {
                    wv.StopLoading();
                    (wv.Parent as ViewGroup)?.RemoveView(wv);
                    wv.Destroy();
                    tiles[i].WebView = null;
                }
            } catch {
                // Best effort teardown
            }
        }
        OmniLogger.Info("QUAD", "Closed and destroyed persistent Quad 2x2 workspace (4 WebViews disposed)");
    }

    sealed class QuadWebViewClient(QuadWorkspaceController owner, int slotIndex) : WebViewClient {
        public override bool ShouldOverrideUrlLoading(WebView view, IWebResourceRequest request) {
            string scheme = request?.Url?.Scheme ?? "";
            if (string.Equals(scheme, "https", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(scheme, "http", StringComparison.OrdinalIgnoreCase)) {
                return false;
            }
            return true;
        }

        public override void OnPageStarted(WebView view, string url, Bitmap favicon) {
            base.OnPageStarted(view, url, favicon);
            owner.bridgeService?.MarkTileDisconnected(slotIndex);
            if (string.Equals(url, "about:blank", StringComparison.OrdinalIgnoreCase)) {
                return;
            }
            owner.UpdateTileState(slotIndex, OneUiTheme.FunctionalAmber, url);
            // Zero JS injection on Google sign-in pages (accounts.google.com)
            if (!IsGoogleAuthFlowUrl(url)) {
                owner.InjectBridgeAndBindPort(view, slotIndex, url, bindPort: false);
            }
        }

        public override void OnPageFinished(WebView view, string url) {
            base.OnPageFinished(view, url);
            if (string.Equals(url, "about:blank", StringComparison.OrdinalIgnoreCase)) {
                return;
            }
            owner.UpdateTileState(slotIndex, OneUiTheme.FunctionalGreen, url);
            if (!IsGoogleAuthFlowUrl(url)) {
                owner.InjectBridgeAndBindPort(view, slotIndex, url, bindPort: true);
                owner.uiHandler.PostDelayed(() => owner.ApplyViewportToTile(slotIndex), 350);
            }
        }

        public override void OnReceivedError(WebView view, IWebResourceRequest request, WebResourceError error) {
            base.OnReceivedError(view, request, error);
            if (request?.IsForMainFrame == true) {
                owner.UpdateTileState(slotIndex, OneUiTheme.FunctionalRed, request.Url?.ToString() ?? "");
            }
        }
    }

    sealed class QuadWebChromeClient(QuadWorkspaceController owner) : WebChromeClient {
        public override void OnPermissionRequest(PermissionRequest request) =>
            owner.HandleWebViewPermissionRequest(request);

        public override void OnPermissionRequestCanceled(PermissionRequest request) =>
            owner.HandleWebViewPermissionCanceled(request);

        public override bool OnShowFileChooser(WebView webView, IValueCallback filePathCallback, FileChooserParams fileChooserParams) =>
            owner.HandleShowFileChooser(filePathCallback, fileChooserParams);
    }

    sealed class QuadWebMessageCallback(QuadWorkspaceController owner, int slotIndex) : WebMessagePort.WebMessageCallback {
        public override void OnMessage(WebMessagePort port, WebMessage message) {
            string data = message?.Data;
            if (!string.IsNullOrWhiteSpace(data)) {
                owner.OnTileWebMessageReceived(slotIndex, data);
            }
        }
    }

    sealed class GridLayoutListener(QuadWorkspaceController owner) : Java.Lang.Object, View.IOnLayoutChangeListener {
        public void OnLayoutChange(View v, int left, int top, int right, int bottom, int oldLeft, int oldTop, int oldRight, int oldBottom) {
            int newW = right - left;
            if (newW > 0 && Math.Abs(newW - owner.lastGridWidthPx) > 12) {
                owner.lastGridWidthPx = newW;
                owner.uiHandler.PostDelayed(owner.ApplyViewportToAllTiles, 80);
            }
        }
    }
}
