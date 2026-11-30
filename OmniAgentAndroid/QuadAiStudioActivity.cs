using System.Text.RegularExpressions;

using Android.App;
using Android.Content;
using Android.Content.PM;
using Android.Graphics;
using Android.OS;
using Android.Text;
using Android.Views;
using Android.Webkit;
using Android.Widget;

using CavernizeAndroid.Theme;
using CavernizeAndroid.Views;

using OmniAgentAndroid.Language;
using OmniAgentAndroid.Services;

namespace OmniAgentAndroid;

/// <summary>
/// Native 2x2 Quad AI Studio workspace hosting 4 real top-level Android WebViews
/// (/u/0..3/apps). Because each pane is a top-level browser viewport (zero iframes),
/// Google's X-Frame-Options: DENY header never blocks AI Studio.
/// Supports 1-tap session cookie transfer from the Cavern Edge/Chrome MV3 extension.
/// </summary>
[Activity(
    Label = "Quad 2x2 AI Studio",
    Exported = false,
    Theme = "@style/OmniAgentTheme",
    ConfigurationChanges = ConfigChanges.Orientation | ConfigChanges.ScreenSize | ConfigChanges.KeyboardHidden | ConfigChanges.UiMode,
    HardwareAccelerated = true)]
public sealed class QuadAiStudioActivity : Activity {
    static readonly int[] ZoomPresets = new[] { 55, 70, 85, 100 };
    const string DesktopUserAgent = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36";

    // Lightweight JS helper to type "." and trigger AI Studio's Run/Send button inside a pane.
    const string SendDotJs = @"(function(){try{
      var el=document.querySelector('textarea[aria-label],textarea,div[contenteditable=""true""][role=""textbox""],div[contenteditable=""true""]');
      if(!el)return 'no-input';
      el.focus();
      if(el.tagName==='TEXTAREA'||el.tagName==='INPUT'){
        var setter=Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype,'value')||Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value');
        if(setter&&setter.set){setter.set.call(el,'.');}else{el.value='.';}
        el.dispatchEvent(new Event('input',{bubbles:true}));
      }else{
        el.textContent='.';
        el.dispatchEvent(new InputEvent('input',{bubbles:true,data:'.'}));
      }
      setTimeout(function(){
        var btn=document.querySelector('button[aria-label*=""Run""],button[aria-label*=""Send""],button[aria-label*=""Enviar""],button[type=""submit""]');
        if(btn&&!btn.disabled){btn.click();}
        else{el.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',code:'Enter',ctrlKey:true,bubbles:true}));}
      },120);
      return 'sent';
    }catch(e){return 'err';}})();";

    sealed class TileSlot {
        public int Index;
        public string HomeUrl;
        public LinearLayout Container;
        public TextView StatusDot;
        public TextView TitleTv;
        public TextView ExpandBtn;
        public WebView WebView;
    }

    OmniSettingsStore store;
    OmniStrings S => OmniStrings.Active;
    readonly TileSlot[] tiles = new TileSlot[4];
    LinearLayout rowTop;
    LinearLayout rowBottom;
    Button zoomBtn;
    Button uaBtn;
    int zoomPresetIndex;
    bool useDesktopUa = true;
    int expandedTileIndex = -1;
    bool isDestroyed;

    protected override void OnCreate(Bundle savedInstanceState) {
        base.OnCreate(savedInstanceState);
        store = new OmniSettingsStore(this);
        OneUiTheme.Initialize(this);
        OmniStrings.Refresh(store.UiLanguage);

        if (OperatingSystem.IsAndroidVersionAtLeast(30)) {
            Window?.SetDecorFitsSystemWindows(false);
        }

        LinearLayout root = new(this) {
            Orientation = Orientation.Vertical,
        };
        root.SetBackgroundColor(Color.ParseColor("#080A10"));

        // Safe-area inset padding for Android 15 edge-to-edge
        root.SetOnApplyWindowInsetsListener(new InsetsListener(this, root));

        root.AddView(BuildTopToolbar(), new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        LinearLayout grid = new(this) {
            Orientation = Orientation.Vertical,
        };
        grid.SetPadding(Dp(4), Dp(2), Dp(4), Dp(4));

        rowTop = new LinearLayout(this) { Orientation = Orientation.Horizontal };
        rowBottom = new LinearLayout(this) { Orientation = Orientation.Horizontal };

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

        grid.AddView(rowTop, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, 0, 1f));
        grid.AddView(rowBottom, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, 0, 1f));

        root.AddView(grid, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MatchParent, 0, 1f));
        SetContentView(root);

        for (int i = 0; i < 4; i++) {
            tiles[i].WebView.LoadUrl(tiles[i].HomeUrl);
        }
        OmniLogger.Info("QUAD", "Opened native 4-WebView Quad 2x2 AI Studio");
    }

    View BuildTopToolbar() {
        HorizontalScrollView scroll = new(this) {
            HorizontalScrollBarEnabled = false,
            FillViewport = true,
        };
        scroll.SetBackgroundColor(Color.ParseColor("#111521"));

        LinearLayout bar = new(this) {
            Orientation = Orientation.Horizontal,
        };
        bar.SetGravity(GravityFlags.CenterVertical);
        bar.SetPadding(Dp(6), Dp(6), Dp(6), Dp(6));

        Button backBtn = MakeBarButton("←", primary: false);
        backBtn.Click += (_, _) => Finish();
        bar.AddView(backBtn, BarLp(6));

        Button pasteBtn = MakeBarButton(S["QuadPasteSessionBtn"], primary: true);
        pasteBtn.Click += (_, _) => OnPasteSessionClicked();
        bar.AddView(pasteBtn, BarLp(6));

        Button dotAllBtn = MakeBarButton(S["QuadSendDotAllBtn"], primary: false);
        dotAllBtn.Click += (_, _) => SendDotToAllTiles();
        bar.AddView(dotAllBtn, BarLp(6));

        zoomBtn = MakeBarButton(string.Format(S["QuadZoomFmt"], ZoomPresets[zoomPresetIndex]), primary: false);
        zoomBtn.Click += (_, _) => CycleZoom();
        bar.AddView(zoomBtn, BarLp(6));

        uaBtn = MakeBarButton(S["QuadUaDesktop"], primary: false);
        uaBtn.Click += (_, _) => ToggleUserAgent();
        bar.AddView(uaBtn, BarLp(6));

        Button reloadAllBtn = MakeBarButton("↻ 4x", primary: false);
        reloadAllBtn.Click += (_, _) => ReloadAllTiles();
        bar.AddView(reloadAllBtn, BarLp(0));

        scroll.AddView(bar, new ViewGroup.LayoutParams(
            ViewGroup.LayoutParams.WrapContent, ViewGroup.LayoutParams.WrapContent));
        return scroll;
    }

    LinearLayout.LayoutParams BarLp(int rightMarginDp) => new(
        ViewGroup.LayoutParams.WrapContent, ViewGroup.LayoutParams.WrapContent) {
        RightMargin = Dp(rightMarginDp),
    };

    Button MakeBarButton(string text, bool primary) {
        Button btn = new(this) {
            Text = text,
            TextSize = 11.5f,
            Typeface = Typeface.DefaultBold,
        };
        btn.SetAllCaps(false);
        Color bg = primary ? OneUiTheme.Primary : Color.ParseColor("#1C2333");
        Color stroke = primary ? OneUiTheme.PrimaryHigh : Color.ParseColor("#2E3852");
        btn.Background = OneUiTheme.CreateRoundedDrawable(this, bg, 14f, stroke, 1f);
        btn.SetTextColor(primary ? Color.White : Color.ParseColor("#E6ECF8"));
        btn.SetPadding(Dp(10), Dp(6), Dp(10), Dp(6));
        btn.SetMinimumHeight(Dp(32));
        btn.SetMinHeight(Dp(32));
        btn.SetMinimumWidth(Dp(34));
        btn.SetMinWidth(Dp(34));
        return btn;
    }

    TileSlot BuildTile(int index) {
        string homeUrl = $"https://aistudio.google.com/u/{index}/apps";
        LinearLayout container = new(this) {
            Orientation = Orientation.Vertical,
        };
        container.Background = OneUiTheme.CreateRoundedDrawable(
            this, Color.ParseColor("#0D111A"), 10f, Color.ParseColor("#253048"), 1f);
        container.ClipToOutline = true;

        // Compact 26dp header per tile
        LinearLayout head = new(this) {
            Orientation = Orientation.Horizontal,
        };
        head.SetGravity(GravityFlags.CenterVertical);
        head.SetBackgroundColor(Color.ParseColor("#141B2B"));
        head.SetPadding(Dp(6), Dp(2), Dp(4), Dp(2));

        TextView dot = new(this) {
            Text = "●",
            TextSize = 9f,
        };
        dot.SetTextColor(OneUiTheme.FunctionalAmber);
        head.AddView(dot, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WrapContent, ViewGroup.LayoutParams.WrapContent) { RightMargin = Dp(4) });

        TextView title = new(this) {
            Text = $"T{index + 1} /u/{index}",
            TextSize = 11f,
            Typeface = Typeface.DefaultBold,
        };
        title.SetTextColor(Color.ParseColor("#DCE6FF"));
        title.SetSingleLine(true);
        title.Ellipsize = TextUtils.TruncateAt.End;
        title.Click += (_, _) => OpenTileUrlDialog(index);
        head.AddView(title, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f));

        TextView sendDotBtn = MakeMiniIconBtn("•");
        sendDotBtn.Click += (_, _) => SendDotToTile(index);
        head.AddView(sendDotBtn);

        TextView reloadBtn = MakeMiniIconBtn("↻");
        reloadBtn.Click += (_, _) => tiles[index]?.WebView?.Reload();
        head.AddView(reloadBtn);

        TextView homeBtn = MakeMiniIconBtn("⌂");
        homeBtn.Click += (_, _) => tiles[index]?.WebView?.LoadUrl(tiles[index].HomeUrl);
        head.AddView(homeBtn);

        TextView expandBtn = MakeMiniIconBtn("⤢");
        expandBtn.Click += (_, _) => ToggleExpandTile(index);
        head.AddView(expandBtn);

        container.AddView(head, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, Dp(28)));

        WebView wv = new(this);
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
        TextView tv = new(this) {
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
        s.AllowFileAccess = false;
        s.AllowContentAccess = false;
        s.MixedContentMode = MixedContentHandling.NeverAllow;
        s.LoadWithOverviewMode = true;
        s.UseWideViewPort = true;
        s.BuiltInZoomControls = true;
        s.DisplayZoomControls = false;
        s.SetSupportMultipleWindows(false);
        s.MediaPlaybackRequiresUserGesture = false;
        ApplyUserAgent(s);

        CookieManager cm = CookieManager.Instance;
        cm?.SetAcceptCookie(true);
        cm?.SetAcceptThirdPartyCookies(wv, true);

        wv.SetInitialScale(ZoomPresets[zoomPresetIndex]);
        wv.SetWebViewClient(new QuadWebViewClient(this, slotIndex));
        wv.SetWebChromeClient(new WebChromeClient());
    }

    void ApplyUserAgent(WebSettings s) {
        if (useDesktopUa) {
            s.UserAgentString = DesktopUserAgent;
            return;
        }
        string raw = WebSettings.GetDefaultUserAgent(this) ?? "";
        // Strip Android WebView '; wv)' marker and 'Version/X.Y ' so Google Sign-In never throws 403 disallowed_useragent.
        string clean = raw.Replace("; wv)", ")");
        clean = Regex.Replace(clean, @"Version/\d+(\.\d+)*\s*", "");
        s.UserAgentString = clean;
    }

    void OnPasteSessionClicked() {
        string clip = ReadClipboardText();
        if (GoogleSessionCookieImporter.LooksLikeCookiePayload(clip)) {
            ApplyCookieImportAndReload(clip, fromClipboard: true);
            return;
        }
        ShowManualPasteDialog(clip);
    }

    void ShowManualPasteDialog(string initialText) {
        LinearLayout box = new(this) { Orientation = Orientation.Vertical };
        box.SetPadding(Dp(16), Dp(10), Dp(16), Dp(4));

        TextView hintTv = new(this) {
            Text = S["QuadPasteDialogHint"],
            TextSize = 12.5f,
        };
        hintTv.SetTextColor(Color.ParseColor("#B8C4DC"));
        hintTv.SetPadding(0, 0, 0, Dp(10));
        box.AddView(hintTv);

        EditText input = new(this) {
            Hint = "{\"format\":\"cavern_cookie_bundle_v1\",\"cookies\":[...]}",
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
            this, Color.ParseColor("#121725"), 12f, Color.ParseColor("#2E3B58"), 1f);
        input.SetPadding(Dp(10), Dp(8), Dp(10), Dp(8));
        box.AddView(input);

        OneUiModalDialog.Show(
            this,
            S["QuadPasteDialogTitle"],
            customContent: box,
            icon: OneUiIconType.Sparkles,
            iconBadgeColor: OneUiTheme.Primary,
            positiveText: S["QuadPasteImportBtn"],
            onPositive: () => ApplyCookieImportAndReload(input.Text ?? "", fromClipboard: false),
            negativeText: S["CancelBtn"]);
    }

    void ApplyCookieImportAndReload(string rawPayload, bool fromClipboard) {
        if (string.IsNullOrWhiteSpace(rawPayload)) {
            ShowToast(S["QuadSessionEmptyToast"]);
            return;
        }
        GoogleSessionCookieImporter.ImportResult res = GoogleSessionCookieImporter.ImportIntoWebViewCookieManager(rawPayload);
        if (!res.Ok) {
            ShowToast(string.Format(S["QuadSessionInvalidFmt"], res.Error));
            return;
        }
        if (fromClipboard) {
            ClearClipboardBestEffort();
        }
        string msg = string.Format(S["QuadSessionImportedFmt"], res.ImportedCount);
        if (fromClipboard) {
            msg += " · " + S["QuadClipboardClearedNote"];
        }
        ShowToast(msg);
        ReloadAllTiles();
    }

    string ReadClipboardText() {
        try {
            Android.Content.ClipboardManager cm = (Android.Content.ClipboardManager)GetSystemService(ClipboardService);
            if (cm?.HasPrimaryClip != true || cm.PrimaryClip == null || cm.PrimaryClip.ItemCount <= 0) {
                return "";
            }
            return cm.PrimaryClip.GetItemAt(0)?.CoerceToText(this)?.ToString() ?? "";
        } catch {
            return "";
        }
    }

    void ClearClipboardBestEffort() {
        try {
            Android.Content.ClipboardManager cm = (Android.Content.ClipboardManager)GetSystemService(ClipboardService);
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

    void SendDotToTile(int index) {
        if (index < 0 || index >= tiles.Length || tiles[index]?.WebView == null) {
            return;
        }
        tiles[index].WebView.EvaluateJavascript(SendDotJs, null);
    }

    void SendDotToAllTiles() {
        for (int i = 0; i < tiles.Length; i++) {
            SendDotToTile(i);
        }
        ShowToast(S["QuadDotSentToast"]);
    }

    void ReloadAllTiles() {
        for (int i = 0; i < tiles.Length; i++) {
            WebView wv = tiles[i]?.WebView;
            if (wv == null) {
                continue;
            }
            if (string.IsNullOrWhiteSpace(wv.Url) || wv.Url == "about:blank") {
                wv.LoadUrl(tiles[i].HomeUrl);
            } else {
                wv.Reload();
            }
        }
    }

    void CycleZoom() {
        zoomPresetIndex = (zoomPresetIndex + 1) % ZoomPresets.Length;
        int pct = ZoomPresets[zoomPresetIndex];
        zoomBtn.Text = string.Format(S["QuadZoomFmt"], pct);
        for (int i = 0; i < tiles.Length; i++) {
            tiles[i]?.WebView?.SetInitialScale(pct);
            tiles[i]?.WebView?.Reload();
        }
    }

    void ToggleUserAgent() {
        useDesktopUa = !useDesktopUa;
        uaBtn.Text = useDesktopUa ? S["QuadUaDesktop"] : S["QuadUaMobile"];
        for (int i = 0; i < tiles.Length; i++) {
            WebView wv = tiles[i]?.WebView;
            if (wv == null) {
                continue;
            }
            ApplyUserAgent(wv.Settings);
            wv.Reload();
        }
    }

    void ToggleExpandTile(int index) {
        expandedTileIndex = expandedTileIndex == index ? -1 : index;
        if (expandedTileIndex < 0) {
            rowTop.Visibility = ViewStates.Visible;
            rowBottom.Visibility = ViewStates.Visible;
            for (int i = 0; i < 4; i++) {
                tiles[i].Container.Visibility = ViewStates.Visible;
                tiles[i].ExpandBtn.Text = "⤢";
            }
            return;
        }
        bool inTop = expandedTileIndex < 2;
        rowTop.Visibility = inTop ? ViewStates.Visible : ViewStates.Gone;
        rowBottom.Visibility = inTop ? ViewStates.Gone : ViewStates.Visible;
        for (int i = 0; i < 4; i++) {
            tiles[i].Container.Visibility = i == expandedTileIndex ? ViewStates.Visible : ViewStates.Gone;
            tiles[i].ExpandBtn.Text = i == expandedTileIndex ? "⊞" : "⤢";
        }
    }

    void OpenTileUrlDialog(int index) {
        TileSlot slot = tiles[index];
        EditText input = new(this) {
            Text = string.IsNullOrWhiteSpace(slot.WebView.Url) ? slot.HomeUrl : slot.WebView.Url,
            InputType = InputTypes.ClassText | InputTypes.TextVariationUri,
            TextSize = 12.5f,
        };
        input.SetSingleLine(true);
        input.SetTextColor(Color.White);
        input.Background = OneUiTheme.CreateRoundedDrawable(
            this, Color.ParseColor("#121725"), 12f, Color.ParseColor("#2E3B58"), 1f);
        input.SetPadding(Dp(10), Dp(8), Dp(10), Dp(8));
        OneUiModalDialog.Show(
            this,
            $"T{index + 1} URL",
            customContent: input,
            icon: OneUiIconType.Info,
            iconBadgeColor: OneUiTheme.Primary,
            positiveText: S["OkBtn"],
            onPositive: () => {
                string u = (input.Text ?? "").Trim();
                if (u.StartsWith("https://", StringComparison.OrdinalIgnoreCase) || u.StartsWith("http://", StringComparison.OrdinalIgnoreCase)) {
                    slot.WebView.LoadUrl(u);
                } else {
                    ShowToast(S["QuadInvalidUrlToast"]);
                }
            },
            negativeText: $"/u/{index}",
            onNegative: () => slot.WebView.LoadUrl(slot.HomeUrl));
    }

    void UpdateTileState(int index, Color dotColor, string url) {
        if (isDestroyed || index < 0 || index >= tiles.Length) {
            return;
        }
        RunOnUiThread(() => {
            if (isDestroyed) {
                return;
            }
            TileSlot slot = tiles[index];
            slot.StatusDot.SetTextColor(dotColor);
            if (!string.IsNullOrWhiteSpace(url)) {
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
            }
        });
    }

    int Dp(float v) => OneUiTheme.Dp(this, v);

    void ShowToast(string msg) => RunOnUiThread(() => {
        if (!isDestroyed) {
            Toast.MakeText(this, msg, ToastLength.Short)?.Show();
        }
    });

    protected override void OnDestroy() {
        isDestroyed = true;
        for (int i = 0; i < tiles.Length; i++) {
            try {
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
        base.OnDestroy();
    }

    sealed class QuadWebViewClient(QuadAiStudioActivity owner, int slotIndex) : WebViewClient {
        public override bool ShouldOverrideUrlLoading(WebView view, IWebResourceRequest request) {
            string scheme = request?.Url?.Scheme ?? "";
            // Strictly allow http/https navigation inside the WebView; block file:/content:/javascript:/intent:
            if (string.Equals(scheme, "https", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(scheme, "http", StringComparison.OrdinalIgnoreCase)) {
                return false;
            }
            return true;
        }

        public override void OnPageStarted(WebView view, string url, Bitmap favicon) {
            base.OnPageStarted(view, url, favicon);
            owner.UpdateTileState(slotIndex, OneUiTheme.FunctionalAmber, url);
        }

        public override void OnPageFinished(WebView view, string url) {
            base.OnPageFinished(view, url);
            owner.UpdateTileState(slotIndex, OneUiTheme.FunctionalGreen, url);
        }

        public override void OnReceivedError(WebView view, IWebResourceRequest request, WebResourceError error) {
            base.OnReceivedError(view, request, error);
            if (request?.IsForMainFrame == true) {
                owner.UpdateTileState(slotIndex, OneUiTheme.FunctionalRed, request.Url?.ToString() ?? "");
            }
        }
    }

    sealed class InsetsListener(QuadAiStudioActivity owner, View target) : Java.Lang.Object, View.IOnApplyWindowInsetsListener {
        public WindowInsets OnApplyWindowInsets(View v, WindowInsets insets) {
            try {
                if (OperatingSystem.IsAndroidVersionAtLeast(30)) {
                    Insets sys = insets.GetInsets(WindowInsets.Type.SystemBars());
                    target.SetPadding(sys.Left, sys.Top, sys.Right, sys.Bottom);
                } else {
#pragma warning disable CS0618, CA1422
                    target.SetPadding(insets.SystemWindowInsetLeft, insets.SystemWindowInsetTop, insets.SystemWindowInsetRight, insets.SystemWindowInsetBottom);
#pragma warning restore CS0618, CA1422
                }
            } catch {
                target.SetPadding(0, owner.Dp(24), 0, 0);
            }
            return insets;
        }
    }
}
