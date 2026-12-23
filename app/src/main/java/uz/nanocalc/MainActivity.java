package uz.nanocalc;

import android.annotation.SuppressLint;
import android.content.pm.PackageInfo;
import android.os.Build;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;

import androidx.activity.OnBackPressedCallback;
import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.appcompat.app.AppCompatActivity;
import androidx.biometric.BiometricManager;
import androidx.biometric.BiometricPrompt;
import androidx.core.content.ContextCompat;
import androidx.core.content.FileProvider;
import androidx.webkit.WebViewAssetLoader;
import android.webkit.WebViewClient;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;

public class MainActivity extends AppCompatActivity {

    private static final String START_URL = "https://appassets.androidplatform.net/assets/index.html";

    private WebView web;
    private ValueCallback<Uri[]> fileCallback;
    private String pendingData;

    // Выбор файла для импорта
    private final ActivityResultLauncher<Intent> pickFile = registerForActivityResult(
            new ActivityResultContracts.StartActivityForResult(), r -> {
                if (fileCallback == null) return;
                Uri[] res = WebChromeClient.FileChooserParams.parseResult(r.getResultCode(), r.getData());
                fileCallback.onReceiveValue(res);
                fileCallback = null;
            });

    // Сохранение файла (экспорт, коммерческое предложение)
    private final ActivityResultLauncher<Intent> createFile = registerForActivityResult(
            new ActivityResultContracts.StartActivityForResult(), r -> {
                Uri uri = r.getData() != null ? r.getData().getData() : null;
                String data = pendingData;
                pendingData = null;
                if (r.getResultCode() != RESULT_OK || uri == null || data == null) return;
                try (OutputStream os = getContentResolver().openOutputStream(uri)) {
                    if (os == null) throw new Exception("no stream");
                    os.write(data.getBytes(StandardCharsets.UTF_8));
                    toastJs("Файл сохранён");
                } catch (Exception e) {
                    toastJs("Не удалось сохранить файл");
                }
            });

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        web = new WebView(this);
        web.setBackgroundColor(0xFFEEF1F5);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);

        final WebViewAssetLoader loader = new WebViewAssetLoader.Builder()
                .addPathHandler("/assets/", new WebViewAssetLoader.AssetsPathHandler(this))
                .build();

        web.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                return loader.shouldInterceptRequest(request.getUrl());
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri u = request.getUrl();
                if ("appassets.androidplatform.net".equals(u.getHost())) return false;
                try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (Exception ignored) { }
                return true;
            }
        });

        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = cb;
                Intent i = new Intent(Intent.ACTION_GET_CONTENT);
                i.addCategory(Intent.CATEGORY_OPENABLE);
                i.setType("*/*");
                try {
                    pickFile.launch(Intent.createChooser(i, "Файл резервной копии"));
                } catch (Exception e) {
                    fileCallback = null;
                    return false;
                }
                return true;
            }
        });

        web.addJavascriptInterface(new Bridge(), "NanoApp");

        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                web.evaluateJavascript("window.nanoBack?nanoBack():false", v -> {
                    if (!"true".equals(v)) finish();
                });
            }
        });

        if (savedInstanceState != null) web.restoreState(savedInstanceState);
        else web.loadUrl(START_URL);
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (web != null) web.evaluateJavascript("window.nanoPause&&nanoPause()", null);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (web != null) web.evaluateJavascript("window.nanoResume&&nanoResume()", null);
    }

    private static final int BIO = BiometricManager.Authenticators.BIOMETRIC_STRONG | BiometricManager.Authenticators.BIOMETRIC_WEAK;

    private void bioResult(boolean ok) {
        web.post(() -> web.evaluateJavascript("window.nanoBio&&nanoBio(" + ok + ")", null));
    }

    private void bioPrompt() {
        try {
            BiometricPrompt p = new BiometricPrompt(this, ContextCompat.getMainExecutor(this), new BiometricPrompt.AuthenticationCallback() {
                @Override
                public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult r) { bioResult(true); }

                @Override
                public void onAuthenticationError(int code, CharSequence msg) { bioResult(false); }
            });
            p.authenticate(new BiometricPrompt.PromptInfo.Builder()
                    .setTitle("Вход в Nano-calc")
                    .setSubtitle("Приложите палец")
                    .setNegativeButtonText("Ввести PIN")
                    .setAllowedAuthenticators(BIO)
                    .build());
        } catch (Exception e) {
            bioResult(false);
        }
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    private void toastJs(String msg) {
        String safe = msg.replace("\\", "\\\\").replace("'", "\\'");
        web.post(() -> web.evaluateJavascript("window.nanoToast&&nanoToast('" + safe + "')", null));
    }

    /** Мост для страницы: window.NanoApp */
    private class Bridge {
        @JavascriptInterface
        public String version() {
            try {
                PackageInfo p = getPackageManager().getPackageInfo(getPackageName(), 0);
                long code = Build.VERSION.SDK_INT >= 28 ? p.getLongVersionCode() : p.versionCode;
                return code + "|" + p.versionName;
            } catch (Exception e) { return "0|"; }
        }

        @JavascriptInterface
        public boolean bioAvailable() {
            try {
                return BiometricManager.from(MainActivity.this).canAuthenticate(BIO) == BiometricManager.BIOMETRIC_SUCCESS;
            } catch (Exception e) { return false; }
        }

        @JavascriptInterface
        public void bioAuth() {
            runOnUiThread(MainActivity.this::bioPrompt);
        }

        @JavascriptInterface
        public String device() {
            String m = android.os.Build.MODEL == null ? "" : android.os.Build.MODEL;
            String b = android.os.Build.MANUFACTURER == null ? "" : android.os.Build.MANUFACTURER;
            return (m.toLowerCase().startsWith(b.toLowerCase()) ? m : b + " " + m).trim();
        }

        @JavascriptInterface
        public void openUpdate(String url, String key) {
            runOnUiThread(() -> {
                if (!url.startsWith("https://")) return;
                if (android.os.Build.VERSION.SDK_INT >= 29) {
                    try {
                        String name = "Nano-calc-" + System.currentTimeMillis() / 1000 + ".apk";
                        android.app.DownloadManager.Request r = new android.app.DownloadManager.Request(Uri.parse(url))
                                .setTitle("Nano-calc: новая версия")
                                .setDescription("Нажмите, чтобы установить")
                                .setMimeType("application/vnd.android.package-archive")
                                .setNotificationVisibility(android.app.DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                                .setDestinationInExternalPublicDir(android.os.Environment.DIRECTORY_DOWNLOADS, name);
                        if (key != null && !key.isEmpty()) r.addRequestHeader("X-Key", key);
                        ((android.app.DownloadManager) getSystemService(DOWNLOAD_SERVICE)).enqueue(r);
                        toastJs("Скачиваю… Когда загрузка завершится, нажмите на уведомление «Nano-calc: новая версия»");
                        return;
                    } catch (Exception ignored) { }
                }
                toastJs("На этой версии Android обновление скачивается через бота: отправьте ему /apk");
            });
        }

        @JavascriptInterface
        public void copy(String text) {
            runOnUiThread(() -> {
                ClipboardManager cm = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
                if (cm != null) {
                    cm.setPrimaryClip(ClipData.newPlainText("Nano-calc", text));
                    toastJs("Скопировано");
                }
            });
        }

        @JavascriptInterface
        public void shareText(String text) {
            runOnUiThread(() -> {
                Intent i = new Intent(Intent.ACTION_SEND);
                i.setType("text/plain");
                i.putExtra(Intent.EXTRA_TEXT, text);
                startActivity(Intent.createChooser(i, "Отправить клиенту"));
            });
        }

        @JavascriptInterface
        public void saveFile(String name, String mime, String data) {
            runOnUiThread(() -> {
                pendingData = data;
                Intent i = new Intent(Intent.ACTION_CREATE_DOCUMENT);
                i.addCategory(Intent.CATEGORY_OPENABLE);
                i.setType(mime);
                i.putExtra(Intent.EXTRA_TITLE, name);
                try {
                    createFile.launch(i);
                } catch (Exception e) {
                    pendingData = null;
                    shareFile(name, mime, data);
                }
            });
        }

        @JavascriptInterface
        public void shareFile(String name, String mime, String data) {
            runOnUiThread(() -> {
                try {
                    File dir = new File(getCacheDir(), "share");
                    dir.mkdirs();
                    File f = new File(dir, name.replaceAll("[^A-Za-z0-9._-]", "_"));
                    try (FileOutputStream os = new FileOutputStream(f)) {
                        os.write(data.getBytes(StandardCharsets.UTF_8));
                    }
                    Uri uri = FileProvider.getUriForFile(MainActivity.this, "uz.nanocalc.files", f);
                    Intent i = new Intent(Intent.ACTION_SEND);
                    i.setType(mime);
                    i.putExtra(Intent.EXTRA_STREAM, uri);
                    i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                    startActivity(Intent.createChooser(i, "Отправить файл"));
                } catch (Exception e) {
                    toastJs("Не удалось отправить файл");
                }
            });
        }
    }
}
