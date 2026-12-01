using System.Text.RegularExpressions;

using Android.App;
using Android.Graphics;
using Android.Graphics.Drawables;
using Android.OS;
using Android.Views;
using Android.Webkit;
using Android.Widget;

using AndroidX.WebKit;

namespace OmniAgentAndroid.Services;

public sealed partial class QuadWorkspaceController {
    string ExtractChromeVersion() {
        string raw = WebSettings.GetDefaultUserAgent(activity) ?? "";
        Match m = Regex.Match(raw, @"Chrome/(\d+(?:\.\d+)*)");
        return m.Success ? m.Groups[1].Value : "136.0.0.0";
    }

    string BuildDynamicDesktopUserAgent() {
        string chromeVer = ExtractChromeVersion();
        return $"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chromeVer} Safari/537.36";
    }

    string BuildCleanMobileChromeUserAgent() {
        string raw = WebSettings.GetDefaultUserAgent(activity) ?? "";
        string clean = raw.Replace("; wv)", ")");
        clean = Regex.Replace(clean, @"Version/\d+(\.\d+)*\s*", "");
        return clean;
    }

    void ApplyUserAgent(WebSettings s) => ApplyUserAgent(s, useDesktopUa);

    void ApplyUserAgent(WebSettings s, bool desktopMode) {
        s.UserAgentString = desktopMode ? BuildDynamicDesktopUserAgent() : BuildCleanMobileChromeUserAgent();
        ApplyWebKitAuthHardening(s, desktopMode);
    }

    void ApplyWebKitAuthHardening(WebSettings s, bool desktopMode) {
        try {
#pragma warning disable CS0618
            if (WebViewFeature.IsFeatureSupported(WebViewFeature.RequestedWithHeaderAllowList)) {
                WebSettingsCompat.SetRequestedWithHeaderOriginAllowList(s, new HashSet<string>());
            }
#pragma warning restore CS0618
        } catch (Exception ex) {
            OmniLogger.Warn("QUAD_AUTH", $"X-Requested-With suppression skipped: {ex.Message}");
        }

        try {
            if (WebViewFeature.IsFeatureSupported(WebViewFeature.UserAgentMetadata)) {
                string fullVer = ExtractChromeVersion();
                int dotIdx = fullVer.IndexOf('.');
                string majorVer = dotIdx > 0 ? fullVer[..dotIdx] : fullVer;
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
    }

    void CloseActiveLoginModal(bool reloadQuadTiles) {
        activity.RunOnUiThread(() => {
            WebView loginWv = activeLoginWebView;
            Dialog dlg = activeLoginDialog;
            activeLoginWebView = null;
            activeLoginDialog = null;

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
        topBar.SetPadding(Dp(12), Dp(10), Dp(10), Dp(10));

        TextView titleTv = new(activity) {
            Text = S["QuadLoginModalTitle"],
            TextSize = 13.5f,
            Typeface = Typeface.DefaultBold,
        };
        titleTv.SetTextColor(Color.White);
        titleTv.SetSingleLine(true);
        topBar.AddView(titleTv, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WrapContent, 1f));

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

        // Clean full-screen WebView: mobile Chrome UA + AndroidX.WebKit X-Requested-With suppression + Sec-CH-UA + ZERO JS injection
        WebView loginWv = new(activity);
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
        ls.SetSupportMultipleWindows(false);
        ApplyUserAgent(ls, desktopMode: false);

        CookieManager cm = CookieManager.Instance;
        cm?.SetAcceptCookie(true);
        cm?.SetAcceptThirdPartyCookies(loginWv, true);

        loginWv.SetWebViewClient(new LoginModalWebViewClient(this));
        container.AddView(loginWv, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MatchParent, 0, 1f));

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
        OmniLogger.Info("QUAD_AUTH", "Opened native full-screen Google Login modal (X-Requested-With suppressed, zero JS injection).");
        loginWv.LoadUrl(loginUrl);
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
