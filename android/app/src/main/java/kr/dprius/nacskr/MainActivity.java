package kr.dprius.nacskr;

import android.Manifest;
import android.annotation.SuppressLint;
import android.annotation.TargetApi;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.webkit.GeolocationPermissions;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.Toast;

import java.util.Locale;

/**
 * NACS 전국 고속도로 전기차 충전소 — Android WebView 래퍼.
 *
 * - 기본 주소: BuildConfig.APP_URL (기본 https://nacs.nosori.duckdns.org/, 빌드 시 -PappUrl= 로 교체)
 * - 위치 권한: 지도 "내 위치" → WebChromeClient.onGeolocationPermissionsShowPrompt 에서 런타임 권한 요청
 * - 외부 앱/내비(tmap://, kakaonavi://, nmap://, tel:, mailto:, intent:, 외부 https) → ACTION_VIEW 로 넘김
 * - 뒤로가기: 상세 시트가 열려 있으면 시트만 닫고, 아니면 WebView 뒤로, 더 없으면 종료
 * - SwipeRefreshLayout 은 지도 드래그와 충돌하므로 넣지 않는다 (화면 오른쪽 위 새로고침 버튼 사용)
 */
public class MainActivity extends Activity {

    private static final int REQ_LOCATION = 1001;

    private View root;
    private WebView webView;
    private View loadingView;
    private View errorView;

    private boolean mainFrameFailed = false;
    private boolean firstLoadDone = false;

    private String pendingGeoOrigin;
    private GeolocationPermissions.Callback pendingGeoCallback;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        root = findViewById(R.id.root);
        webView = findViewById(R.id.webview);
        loadingView = findViewById(R.id.loading_view);
        errorView = findViewById(R.id.error_view);

        Button retry = findViewById(R.id.retry_button);
        retry.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                loadStartUrl();
            }
        });

        applyEdgeToEdge();
        webView.setBackgroundColor(getColor(R.color.nacs_bg));

        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setGeolocationEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setUseWideViewPort(true);
        s.setLoadWithOverviewMode(false);
        s.setSupportZoom(false);
        s.setBuiltInZoomControls(false);
        s.setDisplayZoomControls(false);
        s.setMediaPlaybackRequiresUserGesture(true);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setUserAgentString(s.getUserAgentString() + " NacsKrApp/" + BuildConfig.VERSION_NAME);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request == null ? null : request.getUrl();
                if (uri == null) return false;
                String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
                String host = uri.getHost() == null ? "" : uri.getHost().toLowerCase(Locale.ROOT);

                if ("http".equals(scheme) || "https".equals(scheme)) {
                    if (isAppHost(host)) return false;   // 같은 사이트는 앱 안에서 그대로
                    openExternal(uri);                   // 외부 지도·내비·웹 링크는 기본 앱으로
                    return true;
                }
                if ("about".equals(scheme) || "data".equals(scheme)
                        || "blob".equals(scheme) || "javascript".equals(scheme)) {
                    return false;
                }
                // tmap:// kakaonavi:// nmap:// tel: mailto: intent: ...
                openExternal(uri);
                return true;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (!mainFrameFailed) {
                    firstLoadDone = true;
                    showContent();
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                // 하위 리소스(타일 등) 오류가 아니라 페이지(본문) 자체가 실패한 경우만 오류 화면
                if (request != null && request.isForMainFrame()) {
                    mainFrameFailed = true;
                    showError();
                }
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse errorResponse) {
                if (request != null && request.isForMainFrame() && errorResponse != null
                        && errorResponse.getStatusCode() >= 500) {
                    mainFrameFailed = true;
                    showError();
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback callback) {
                if (hasLocationPermission()) {
                    callback.invoke(origin, true, true);
                    return;
                }
                // 한 번의 권한 요청에 응답이 올 때까지 보관
                pendingGeoOrigin = origin;
                pendingGeoCallback = callback;
                requestPermissions(new String[]{
                        Manifest.permission.ACCESS_FINE_LOCATION,
                        Manifest.permission.ACCESS_COARSE_LOCATION
                }, REQ_LOCATION);
            }
        });

        if (savedInstanceState != null && webView.restoreState(savedInstanceState) != null) {
            mainFrameFailed = false;
            firstLoadDone = true;
            showContent();
        } else {
            loadStartUrl();
        }
    }

    // ---------- Android 15(API 35) edge-to-edge 대응 ----------
    private boolean isNightMode() {
        int mode = getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK;
        return mode == Configuration.UI_MODE_NIGHT_YES;
    }

    private void applyEdgeToEdge() {
        if (Build.VERSION.SDK_INT >= 30) applyEdgeToEdge30();
    }

    @TargetApi(30)
    private void applyEdgeToEdge30() {
        getWindow().setDecorFitsSystemWindows(false);
        root.setOnApplyWindowInsetsListener(new View.OnApplyWindowInsetsListener() {
            @Override
            public WindowInsets onApplyWindowInsets(View v, WindowInsets insets) {
                android.graphics.Insets bars = insets.getInsets(
                        WindowInsets.Type.systemBars()
                                | WindowInsets.Type.displayCutout()
                                | WindowInsets.Type.ime());
                v.setPadding(bars.left, bars.top, bars.right, bars.bottom);
                return WindowInsets.CONSUMED;
            }
        });
        WindowInsetsController controller = getWindow().getInsetsController();
        if (controller != null) {
            int light = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
            controller.setSystemBarsAppearance(isNightMode() ? 0 : light, light);
        }
    }

    // ---------- URL ----------
    private boolean isAppHost(String host) {
        String appHost = Uri.parse(BuildConfig.APP_URL).getHost();
        if (appHost == null) return false;
        return host.equals(appHost.toLowerCase(Locale.ROOT));
    }

    private void openExternal(Uri uri) {
        try {
            Intent intent;
            if ("intent".equalsIgnoreCase(uri.getScheme())) {
                intent = Intent.parseUri(uri.toString(), Intent.URI_INTENT_SCHEME);
            } else {
                intent = new Intent(Intent.ACTION_VIEW, uri);
            }
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(intent);
        } catch (ActivityNotFoundException e) {
            Toast.makeText(this, R.string.no_app_to_open_link, Toast.LENGTH_SHORT).show();
        } catch (Exception e) {
            Toast.makeText(this, R.string.no_app_to_open_link, Toast.LENGTH_SHORT).show();
        }
    }

    // ---------- 화면 상태 ----------
    private void loadStartUrl() {
        mainFrameFailed = false;
        errorView.setVisibility(View.GONE);
        if (!firstLoadDone) loadingView.setVisibility(View.VISIBLE);
        webView.setVisibility(View.VISIBLE);
        webView.loadUrl(BuildConfig.APP_URL);
    }

    private void showContent() {
        mainFrameFailed = false;
        loadingView.setVisibility(View.GONE);
        errorView.setVisibility(View.GONE);
        webView.setVisibility(View.VISIBLE);
    }

    private void showError() {
        loadingView.setVisibility(View.GONE);
        errorView.setVisibility(View.VISIBLE);
        webView.setVisibility(View.INVISIBLE);
    }

    // ---------- 위치 권한 ----------
    private boolean hasLocationPermission() {
        return checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
                || checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != REQ_LOCATION) return;
        boolean granted = false;
        if (grantResults != null) {
            for (int r : grantResults) {
                if (r == PackageManager.PERMISSION_GRANTED) {
                    granted = true;
                    break;
                }
            }
        }
        if (pendingGeoCallback != null) {
            try {
                pendingGeoCallback.invoke(pendingGeoOrigin, granted, granted);
            } catch (Exception ignored) {
            }
            pendingGeoCallback = null;
            pendingGeoOrigin = null;
        }
        if (!granted) {
            Toast.makeText(this, R.string.location_permission_needed, Toast.LENGTH_LONG).show();
        }
    }

    // ---------- 뒤로가기 ----------
    @Override
    public void onBackPressed() {
        if (errorView.getVisibility() == View.VISIBLE) {
            if (webView != null && webView.canGoBack()) {
                mainFrameFailed = false;
                errorView.setVisibility(View.GONE);
                webView.setVisibility(View.VISIBLE);
                webView.goBack();
            } else {
                finish();
            }
            return;
        }
        if (webView == null) {
            super.onBackPressed();
            return;
        }
        // 상세 시트가 열려 있으면 시트만 닫는다 (index.html 의 body.sheet-open)
        webView.evaluateJavascript(
                "(function(){try{return document.body&&document.body.classList.contains('sheet-open')?'1':'0';}catch(e){return '0';}})()",
                new ValueCallback<String>() {
                    @Override
                    public void onReceiveValue(String value) {
                        if ("\"1\"".equals(value)) {
                            closeSheet();
                        } else {
                            if (webView != null && webView.canGoBack()) webView.goBack();
                            else finish();
                        }
                    }
                });
    }

    private void closeSheet() {
        if (webView == null) return;
        // index.html 의 상세 시트 닫기 버튼([data-close])을 누른 것과 같은 동작
        webView.evaluateJavascript(
                "(function(){try{var b=document.querySelector('#sheet [data-close]');"
                        + "if(b){b.click();return 'closed';}"
                        + "document.body.classList.remove('sheet-open');"
                        + "var s=document.getElementById('sheet');if(s){s.classList.remove('open');}"
                        + "return 'fallback';}catch(e){return 'err';}})()",
                null);
    }

    // ---------- 생명주기 ----------
    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        if (webView != null) webView.saveState(outState);
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (webView != null) webView.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (webView != null) webView.onResume();
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.setWebChromeClient(null);
            webView.setWebViewClient(null);
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
