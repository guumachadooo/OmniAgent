using Android.App;
using Android.Content;
using Android.OS;

namespace OmniAgentAndroid;

/// <summary>
/// Compatibility launcher trampoline that opens or reveals the persistent Quad 2x2 workspace
/// hosted inside <see cref="MainActivity"/> so tabs stay 100% active in background when switching
/// back to OmniAgent's main tabs.
/// </summary>
[Activity(
    Label = "Quad 2x2 AI Studio",
    Exported = false,
    Theme = "@style/OmniAgentTheme")]
public sealed class QuadAiStudioActivity : Activity {
    protected override void OnCreate(Bundle savedInstanceState) {
        base.OnCreate(savedInstanceState);
        Intent intent = new(this, typeof(MainActivity));
        intent.AddFlags(ActivityFlags.SingleTop | ActivityFlags.ClearTop);
        intent.PutExtra(MainActivity.ExtraOpenQuad, true);
        StartActivity(intent);
        Finish();
    }
}
