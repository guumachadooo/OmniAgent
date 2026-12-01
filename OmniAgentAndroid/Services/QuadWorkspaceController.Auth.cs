using System.Text.RegularExpressions;

using Android.App;
using Android.Content;
using Android.Graphics;
using Android.Graphics.Drawables;
using Android.OS;
using Android.Views;
using Android.Webkit;
using Android.Widget;

using AndroidX.WebKit;

using CavernizeAndroid.Theme;
using CavernizeAndroid.Views;

namespace OmniAgentAndroid.Services;

public sealed partial class QuadWorkspaceController {
    const string EdgeCookieEditorStoreUrl =
        "https://microsoftedge.microsoft.com/addons/detail/cookieeditor/neaplmfkghagebokkhpjpoebhdledlfi";
    const string GoogleAccountsHomeUrl = "https://accounts.google.com/";

    bool loggedWebKitCaps;
    bool loginModalUseFirefoxUa;
    LinearLayout activeLoginRejectedBar;

    string ExtractChromeVersion() {
        string raw = WebSettings.GetDefaultUserAgent(activity) ?? "";
        Match m = Regex.Match(raw, @"Chrome/(\d+(?:\.\d+)*)");
        return m.Success ? m.Groups[1].Value : "136.0.0.0";
    }

    string ExtractChromeMajorVersion() {
        string full = ExtractChromeVersion();
        int dot = full.IndexOf('.');
        return dot > 0 ? full[..dot] : full;
    }

    string BuildDynamicDesktopUserAgent() {
        string chromeVer = ExtractChromeVersion();
        return $"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chromeVer} Safari/537.36";
    }

    string BuildCleanMobileChromeUserAgent() {
        // Use Chrome's standard reduced Android UA (never leaks device Build/... or '; wv)')
        string major = ExtractChromeMajorVersion();
        return $"Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Mobile Safari/537.36";
    }

    static string BuildFirefoxMobileUserAgent() =>
        "Mozilla/5.0 (Android 15; Mobile; rv:136.0) Gecko/136.0 Firefox/136.0";

    void ApplyUserAgent(WebSettings s) => ApplyUserAgent(s, useDesktopUa);

    void ApplyUserAgent(WebSettings s, bool desktopMode) {
        s.UserAgentString = desktopMode ? BuildDynamicDesktopUserAgent() : BuildCleanMobileChromeUserAgent();
        ApplyWebKitAuthHardening(s, desktopMode, isFirefoxUa: false);
    }

    void ApplyWebKitAuthHardening(WebSettings s, bool desktopMode, bool isFirefoxUa) {
        bool xrwSupported = false;
        bool uamSupported = false;
        try {
#pragma warning disable CS0618
            xrwSupported = WebViewFeature.IsFeatureSupported(WebViewFeature.RequestedWithHeaderAllowList);
            if (xrwSupported) {
                WebSettingsCompat.SetRequestedWithHeaderOriginAllowList(s, new HashSet<string>());
            }
#pragma warning restore CS0618
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD_AUTH", $"X-Requested-With suppression skipped: {ex.Message}");
        }

        try {
            uamSupported = WebViewFeature.IsFeatureSupported(WebViewFeature.UserAgentMetadata);
            if (uamSupported && !isFirefoxUa) {
                string fullVer = ExtractChromeVersion();
                string majorVer = ExtractChromeMajorVersion();
                List<UserAgentMetadata.BrandVersion> brands = [
                    new UserAgentMetadata.BrandVersion.Builder()
                        .SetBrand("Chromium")
                        .SetMajorVersion(majorVer)
                        .SetFullVersion(fullVer)
                        .Build(),
                    new UserAgentMetadata.BrandVersion.Builder()
                        .SetBrand("Google Chrome")
                        .SetMajorVersion(majorVer)
                        .SetFullVersion(fullVer)
                        .Build(),
                    new UserAgentMetadata.BrandVersion.Builder()
                        .SetBrand("Not-A.Brand")
                        .SetMajorVersion("99")
                        .SetFullVersion("99.0.0.0")
                        .Build(),
                ];

                UserAgentMetadata.Builder builder = new UserAgentMetadata.Builder()
                    .SetBrandVersionList(brands)
                    .SetFullVersion(fullVer)
                    .SetWow64(false);

                if (desktopMode) {
                    builder
                        .SetPlatform("Linux")
                        .SetPlatformVersion("6.6.0")
                        .SetArchitecture("x86")
                        .SetModel("")
                        .SetMobile(false)
                        .SetBitness(64);
                } else {
                    builder
                        .SetPlatform("Android")
                        .SetPlatformVersion(string.IsNullOrWhiteSpace(Build.VERSION.Release) ? "15" : Build.VERSION.Release)
                        .SetArchitecture("")
                        .SetModel(Build.Model ?? "")
                        .SetMobile(true)
                        .SetBitness(UserAgentMetadata.BitnessDefault);
                }

                WebSettingsCompat.SetUserAgentMetadata(s, builder.Build());
            }
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD_AUTH", $"Sec-CH-UA UserAgentMetadata skipped: {ex.Message}");
        }

        if (!loggedWebKitCaps) {
            loggedWebKitCaps = true;
            OmniLogger.Info("QUAD_AUTH", $"WebKit auth caps: RequestedWithAllowList={xrwSupported}, UserAgentMetadata={uamSupported}, chrome={ExtractChromeVersion()}");
        }
    }

    void OpenUrlInEdgeOrBrowser(string url) {
        try {
            string[] edgePackages = ["com.microsoft.emmx", "com.microsoft.emmx.canary", "com.microsoft.emmx.beta"];
            foreach (string pkg in edgePackages) {
                try {
                    Intent edgeIntent = new(Intent.ActionView, Android.Net.Uri.Parse(url));
                    edgeIntent.SetPackage(pkg);
                    edgeIntent.AddFlags(ActivityFlags.NewTask);
                    activity.StartActivity(edgeIntent);
                    return;
                } catch {
                    // Try next browser package
                }
            }
            Intent fallback = new(Intent.ActionView, Android.Net.Uri.Parse(url));
            fallback.AddFlags(ActivityFlags.NewTask);
            activity.StartActivity(fallback);
        } catch (Exception ex) {
            OmniLogger.Error("QUAD", $"Could not open URL in system browser: {url}", ex);
            ShowToast(ex.Message);
        }
    }

    void ShowIncompleteCookiesDiagnosticDialog(
        GoogleSessionCookieImporter.ImportResult res,
        GoogleSessionCookieImporter.CookieJarAudit jar) {
        if (isDisposed) {
            return;
        }
        LinearLayout box = new(activity) { Orientation = Orientation.Vertical };
        box.SetPadding(Dp(16), Dp(8), Dp(16), Dp(4));

        string sidMark = jar.HasStrictGoogleSid ? "✓" : "✗";
        string lsidMark = jar.HasStrictAccountsLsid ? "✓" : "✗";
        string osidMark = jar.HasAiStudioOsid ? "✓" : "✗";

        string reason = res.HttpOnlyCount == 0
            ? S["QuadDiagReasonNoHttpOnly"]
            : (!jar.HasStrictAccountsLsid ? S["QuadDiagReasonMissingLsid"] : S["QuadDiagReasonIncomplete"]);

        string checklist = string.Format(
            S["QuadDiagChecklistFmt"],
            res.ImportedCount,
            res.HttpOnlyCount,
            sidMark,
            lsidMark,
            osidMark,
            reason);

        TextView msgTv = new(activity) {
            Text = checklist,
            TextSize = 12.5f,
        };
        msgTv.SetTextColor(Color.ParseColor("#E7EEFF"));
        msgTv.SetLineSpacing(Dp(2), 1.15f);
        box.AddView(msgTv);

        Button storeBtn = MakeBarButton(S["QuadInstallCookieEditorBtn"], primary: true);
        ApplyBarButtonStyle(storeBtn, Color.ParseColor("#0F766E"), Color.ParseColor("#2DD4BF"), Color.White);
        storeBtn.Click += (_, _) => OpenUrlInEdgeOrBrowser(EdgeCookieEditorStoreUrl);
        box.AddView(storeBtn, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent) { TopMargin = Dp(12) });

        LinearLayout stepsRow = new(activity) { Orientation = Orientation.Horizontal };
        stepsRow.SetPadding(0, Dp(8), 0, 0);

        Button step1Btn = MakeBarButton(S["QuadStep1AiStudioBtn"], primary: false);
        step1Btn.Click += (_, _) => OpenUrlInEdgeOrBrowser(DefaultQuadHomeUrl);
        LinearLayout.LayoutParams s1Lp = new(0, ViewGroup.LayoutParams.WrapContent, 1f) { RightMargin = Dp(6) };
        stepsRow.AddView(step1Btn, s1Lp);

        Button step2Btn = MakeBarButton(S["QuadStep2AccountsBtn"], primary: false);
        step2Btn.Click += (_, _) => OpenUrlInEdgeOrBrowser(GoogleAccountsHomeUrl);
        stepsRow.AddView(step2Btn, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f));
        box.AddView(stepsRow);

        OneUiModalDialog.Show(
            activity,
            S["QuadDiagTitle"],
            customContent: box,
            icon: OneUiIconType.Lock,
            iconBadgeColor: OneUiTheme.FunctionalAmber,
            positiveText: S["QuadPasteSessionBtn"],
            onPositive: () => OnPasteSessionClicked(),
            negativeText: S["OkBtn"]);
    }

    void CloseActiveLoginModal(bool reloadQuadTiles) {
        activity.RunOnUiThread(() => {
            WebView loginWv = activeLoginWebView;
            Dialog dlg = activeLoginDialog;
            activeLoginWebView = null;
            activeLoginDialog = null;
            activeLoginRejectedBar = null;

            try { CookieManager.Instance?.Flush(); } catch { }
            if (loginWv != null) {
                try {
                    loginWv.StopLoading();
                    (loginWv.Parent as ViewGroup)?.RemoveView(loginWv);
                    loginWv.Destroy();
                } catch {
                    // Best effort cleanup
                }
            }
            if (dlg != null) {
                try {
                    if (dlg.IsShowing) {
                        dlg.Dismiss();
                    }
                } catch {
                    // Best effort dismiss
                }
            }
            if (reloadQuadTiles && !isDisposed) {
                bannerDismissedManually = false;
                if (authBanner != null) {
                    authBanner.Visibility = ViewStates.Gone;
                }
                LoadHomeAllTiles();
            }
        });
    }

    void ShowGoogleLoginModal() {
        if (isDisposed) {
            return;
        }
        CloseActiveLoginModal(reloadQuadTiles: false);

        Dialog dlg = new(activity);
        dlg.RequestWindowFeature((int)WindowFeatures.NoTitle);
        dlg.SetCancelable(true);

        LinearLayout container = new(activity) {
            Orientation = Orientation.Vertical,
        };
        container.SetBackgroundColor(Color.ParseColor("#0A0D14"));

        LinearLayout topBar = new(activity) {
            Orientation = Orientation.Horizontal,
        };
        topBar.SetBackgroundColor(Color.ParseColor("#111726"));
        topBar.SetGravity(GravityFlags.CenterVertical);
        topBar.SetPadding(Dp(10), Dp(9), Dp(8), Dp(9));

        TextView titleTv = new(activity) {
            Text = S["QuadLoginModalTitle"],
            TextSize = 13f,
            Typeface = Typeface.DefaultBold,
        };
        titleTv.SetTextColor(Color.White);
        titleTv.SetSingleLine(true);
        topBar.AddView(titleTv, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f));

        WebView loginWv = new(activity);

        Button uaBtn = MakeBarButton(loginModalUseFirefoxUa ? "Firefox" : "Chrome", primary: false);
        uaBtn.Click += (_, _) => {
            loginModalUseFirefoxUa = !loginModalUseFirefoxUa;
            uaBtn.Text = loginModalUseFirefoxUa ? "Firefox" : "Chrome";
            ApplyLoginModalUserAgent(loginWv.Settings);
            if (activeLoginRejectedBar != null) {
                activeLoginRejectedBar.Visibility = ViewStates.Gone;
            }
            string enc = Uri.EscapeDataString(DefaultQuadHomeUrl);
            loginWv.LoadUrl($"https://accounts.google.com/ServiceLogin?continue={enc}&passive=false");
        };
        topBar.AddView(uaBtn, BarLp(6));

        Button doneBtn = MakeBarButton(S["QuadLoginDoneBtn"], primary: true);
        ApplyBarButtonStyle(doneBtn, Color.ParseColor("#0F766E"), Color.ParseColor("#2DD4BF"), Color.White);
        doneBtn.Click += (_, _) => {
            ShowToast(S["QuadLoginSuccessToast"]);
            CloseActiveLoginModal(reloadQuadTiles: true);
        };
        topBar.AddView(doneBtn, BarLp(6));

        Button closeBtn = MakeBarButton("✕", primary: false);
        closeBtn.Click += (_, _) => CloseActiveLoginModal(reloadQuadTiles: false);
        topBar.AddView(closeBtn, BarLp(0));

        container.AddView(topBar, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        // Clean full-screen WebView: reduced Chrome or Firefox UA + zero JS injection
        loginWv.SetBackgroundColor(Color.ParseColor("#0A0D14"));
        WebSettings ls = loginWv.Settings;
        ls.JavaScriptEnabled = true;
        ls.DomStorageEnabled = true;
        ls.DatabaseEnabled = true;
        ls.AllowFileAccess = false;
        ls.AllowContentAccess = true;
        ls.MixedContentMode = MixedContentHandling.NeverAllow;
        ls.LoadWithOverviewMode = true;
        ls.UseWideViewPort = true;
        ls.SetSupportZoom(true);
        ls.BuiltInZoomControls = true;
        ls.DisplayZoomControls = false;
        ls.SetSupportMultipleWindows(true);
        ls.JavaScriptCanOpenWindowsAutomatically = true;
        ApplyLoginModalUserAgent(ls);

        CookieManager cm = CookieManager.Instance;
        cm?.SetAcceptCookie(true);
        cm?.SetAcceptThirdPartyCookies(loginWv, true);

        loginWv.SetWebViewClient(new LoginModalWebViewClient(this));
        loginWv.SetWebChromeClient(new LoginModalWebChromeClient(loginWv));
        container.AddView(loginWv, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, 0, 1f));

        // Inline auto-revealed fallback bar if Google rejects embedded WebView
        LinearLayout rejectedBar = new(activity) {
            Orientation = Orientation.Vertical,
            Visibility = ViewStates.Gone,
        };
        rejectedBar.SetBackgroundColor(Color.ParseColor("#2A1818"));
        rejectedBar.SetPadding(Dp(12), Dp(9), Dp(12), Dp(9));

        TextView rejTv = new(activity) {
            Text = S["QuadLoginRejectedBanner"],
            TextSize = 12f,
        };
        rejTv.SetTextColor(Color.ParseColor("#FECACA"));
        rejTv.SetPadding(0, 0, 0, Dp(7));
        rejectedBar.AddView(rejTv);

        LinearLayout rejActions = new(activity) { Orientation = Orientation.Horizontal };
        Button rejCookieBtn = MakeBarButton(S["QuadInstallCookieEditorBtn"], primary: true);
        ApplyBarButtonStyle(rejCookieBtn, Color.ParseColor("#0F766E"), Color.ParseColor("#2DD4BF"), Color.White);
        rejCookieBtn.Click += (_, _) => OpenUrlInEdgeOrBrowser(EdgeCookieEditorStoreUrl);
        rejActions.AddView(rejCookieBtn, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f) { RightMargin = Dp(6) });

        Button rejPasteBtn = MakeBarButton(S["QuadPasteSessionBtn"], primary: false);
        rejPasteBtn.Click += (_, _) => {
            CloseActiveLoginModal(reloadQuadTiles: false);
            OnPasteSessionClicked();
        };
        rejActions.AddView(rejPasteBtn, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f));
        rejectedBar.AddView(rejActions);
        activeLoginRejectedBar = rejectedBar;
        container.AddView(rejectedBar, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.WrapContent));

        dlg.SetContentView(container);
        dlg.Window?.SetLayout(ViewGroup.LayoutParams.MatchParent, ViewGroup.LayoutParams.MatchParent);
        dlg.Window?.SetBackgroundDrawable(new ColorDrawable(Color.ParseColor("#0A0D14")));
        dlg.DismissEvent += (_, _) => {
            if (ReferenceEquals(activeLoginDialog, dlg)) {
                CloseActiveLoginModal(reloadQuadTiles: false);
            }
        };

        activeLoginDialog = dlg;
        activeLoginWebView = loginWv;
        dlg.Show();

        string encodedContinue = Uri.EscapeDataString(DefaultQuadHomeUrl);
        string loginUrl = $"https://accounts.google.com/ServiceLogin?continue={encodedContinue}&passive=false";
        OmniLogger.Info("QUAD_AUTH", $"Opened native full-screen Google Login modal (ua={(loginModalUseFirefoxUa ? "firefox" : "chrome-reduced")}, zero JS injection).");
        loginWv.LoadUrl(loginUrl);
    }

    void ApplyLoginModalUserAgent(WebSettings ls) {
        if (loginModalUseFirefoxUa) {
            ls.UserAgentString = BuildFirefoxMobileUserAgent();
            ApplyWebKitAuthHardening(ls, desktopMode: false, isFirefoxUa: true);
        } else {
            ApplyUserAgent(ls, desktopMode: false);
        }
    }

    void NotifyLoginModalRejected(string safeHostPath) {
        OmniLogger.Warn("QUAD_AUTH", $"Google Login modal rejected embedded WebView at {safeHostPath}");
        activity.RunOnUiThread(() => {
            if (activeLoginRejectedBar != null) {
                activeLoginRejectedBar.Visibility = ViewStates.Visible;
            }
        });
    }

    static string SanitizeHostAndPathOnly(string url) {
        if (Uri.TryCreate(url, UriKind.Absolute, out Uri uri)) {
            return $"{uri.Host}{uri.AbsolutePath}";
        }
        return "(invalid-url)";
    }

    sealed class LoginModalWebChromeClient(WebView mainWebView) : WebChromeClient {
        public override bool OnCreateWindow(WebView view, bool isDialog, bool isUserGesture, Message resultMsg) {
            if (resultMsg?.Obj is WebView.WebViewTransport transport) {
                transport.WebView = mainWebView;
                resultMsg.SendToTarget();
                return true;
            }
            return false;
        }
    }

    sealed class LoginModalWebViewClient(QuadWorkspaceController owner) : WebViewClient {
        bool completed;

        public override bool ShouldOverrideUrlLoading(WebView view, IWebResourceRequest request) {
            string scheme = request?.Url?.Scheme ?? "";
            return !string.Equals(scheme, "https", StringComparison.OrdinalIgnoreCase)
                && !string.Equals(scheme, "http", StringComparison.OrdinalIgnoreCase);
        }

        public override void OnPageFinished(WebView view, string url) {
            base.OnPageFinished(view, url);
            if (completed || string.IsNullOrWhiteSpace(url)) {
                return;
            }
            string safeHp = SanitizeHostAndPathOnly(url);
            OmniLogger.Info("QUAD_AUTH", $"Login modal page finished: {safeHp}");

            if (safeHp.Contains("/signin/rejected", StringComparison.OrdinalIgnoreCase)
                || safeHp.Contains("disallowed_useragent", StringComparison.OrdinalIgnoreCase)
                || safeHp.Contains("/signin/v2/deniedsigninrejected", StringComparison.OrdinalIgnoreCase)) {
                owner.NotifyLoginModalRejected(safeHp);
                return;
            }

            if (Uri.TryCreate(url, UriKind.Absolute, out Uri uri)
                && string.Equals(uri.Host, "aistudio.google.com", StringComparison.OrdinalIgnoreCase)) {
                completed = true;
                try { CookieManager.Instance?.Flush(); } catch { }
                OmniLogger.Info("QUAD_AUTH", "Native Google Login modal landed on aistudio.google.com -> reloading all 4 Quad tiles.");
                owner.ShowToast(S["QuadLoginSuccessToast"]);
                owner.CloseActiveLoginModal(reloadQuadTiles: true);
            }
        }
    }
}
