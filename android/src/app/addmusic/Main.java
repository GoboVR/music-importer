package app.addmusic;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.*;

/** A window onto the Add Music web page, with file picking and "Share to Add Music". */
public class Main extends Activity {
    private WebView web;
    private ValueCallback<Uri[]> picking;
    private String home;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        home = Config.URL;
        web = new WebView(this);
        web.getSettings().setJavaScriptEnabled(true);
        web.setFitsSystemWindows(true);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                if (r.getUrl().toString().startsWith("retry:")) { v.loadUrl(home); return true; }
                return !Uri.parse(home).getHost().equals(r.getUrl().getHost());
            }

            @Override
            public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (!r.isForMainFrame()) return;
                v.loadDataWithBaseURL(null, "<meta name=viewport content='width=device-width'>"
                    + "<body style='font:20px sans-serif;text-align:center;padding:40px 20px;background:#141210;color:#f5f2ee'>"
                    + "<h2>Can't reach the music server</h2><p>Open the <b>Tailscale</b> app and turn it on, then try again.</p>"
                    + "<p><a style='color:#fb923c' href='retry:'>Try again</a></p>", "text/html", "utf-8", null);
            }
        });
        // Also gives the page its confirm and alert dialogs.
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> callback, FileChooserParams p) {
                if (picking != null) picking.onReceiveValue(null);
                picking = callback;
                boolean pictures = String.join(",", p.getAcceptTypes()).startsWith("image");
                Intent pick = new Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType(pictures ? "image/*" : "audio/*")
                    .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, p.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
                startActivityForResult(pick, 1);
                return true;
            }
        });
        setContentView(web);
        open(getIntent());
    }

    private void open(Intent intent) {
        String text = Intent.ACTION_SEND.equals(intent.getAction()) ? intent.getStringExtra(Intent.EXTRA_TEXT) : null;
        web.loadUrl(text == null ? home : home + "/?q=" + Uri.encode(text));
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (Intent.ACTION_SEND.equals(intent.getAction())) open(intent);
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        if (request != 1 || picking == null) return;
        Uri[] uris = null;
        if (result == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                uris = new Uri[data.getClipData().getItemCount()];
                for (int i = 0; i < uris.length; i++) uris[i] = data.getClipData().getItemAt(i).getUri();
            } else if (data.getData() != null) {
                uris = new Uri[] {data.getData()};
            }
        }
        picking.onReceiveValue(uris);
        picking = null;
    }

    @Override
    public void onBackPressed() {
        moveTaskToBack(true);  // keep a half-filled form when Back is pressed
    }
}
