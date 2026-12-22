package uz.nanocalc;

import android.annotation.SuppressLint;
import android.app.DownloadManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.IntentFilter;
import android.content.pm.PackageInfo;
import android.os.Build;
import android.os.Environment;
import android.provider.Settings;
import androidx.core.content.ContextCompat;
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
    private long updId = -1;
    private boolean pendingInstall = false;

    private File updFile() {
        return new File(getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS), "Nano-calc-update.apk");
    }

    private final BroadcastReceiver dlDone = new BroadcastReceiver() {
        @Override
        public void onReceive(Context c, Intent i) {
            long id = i.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1);
            if (id != updId) return;
            updId = -1;
            DownloadManager dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
            int status = -1;
            try (android.database.Cursor cur = dm.query(new DownloadManager.Query().setFilterById(id))) {
                if (cur != null && cur.moveToFirst())
                    status = cur.getInt(cur.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS));
            } catch (Exception ignored) { }
            if (status == DownloadManager.STATUS_SUCCESSFUL) installUpdate();
            else toastJs("Не удалось скачать обновление");
        }
    };

    private void installUpdate() {
        File f = updFile();
        if (!f.exists()) { toastJs("Файл обновления не найден"); return; }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !getPackageManager().canRequestPackageInstalls()) {
            pendingInstall = true;
            toastJs("Разрешите установку обновлений для Nano-calc и вернитесь назад");
            try {
                startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + getPackageName())));
            } catch (Exception ignored) { }
            return;
        }
        pendingInstall = false;
        Uri uri = FileProvider.getUriForFile(this, "uz.nanocalc.files", f);
        Intent i = new Intent(Intent.ACTION_VIEW);
        i.setDataAndType(uri, "application/vnd.android.package-archive");
        i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
        try { startActivity(i); } catch (Exception e) { toastJs("Не удалось открыть установщик"); }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (pendingInstall && (Build.VERSION.SDK_INT < Build.VERSION_CODES.O || getPackageManager().canRequestPackageInstalls()))
            installUpdate();
    }

    @Override
    protected void onDestroy() {
        try { unregisterReceiver(dlDone); } catch (Exception ignored) { }
        super.onDestroy();
    }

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
        ContextCompat.registerReceiver(this, dlDone, new IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE), ContextCompat.RECEIVER_EXPORTED);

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
        public void downloadUpdate(String url) {
            runOnUiThread(() -> {
                if (!url.startsWith("https://github.com/dadamirzayev-source/nano-calc/")) return;
                if (updId != -1) { toastJs("Обновление уже скачивается"); return; }
                try {
                    File f = updFile();
                    if (f.exists()) f.delete();
                    DownloadManager.Request r = new DownloadManager.Request(Uri.parse(url))
                            .setTitle("Nano-calc: обновление")
                            .setMimeType("application/vnd.android.package-archive")
                            .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE)
                            .setDestinationInExternalFilesDir(MainActivity.this, Environment.DIRECTORY_DOWNLOADS, "Nano-calc-update.apk");
                    updId = ((DownloadManager) getSystemService(DOWNLOAD_SERVICE)).enqueue(r);
                    toastJs("Скачиваю обновление…");
                } catch (Exception e) {
                    toastJs("Не удалось начать скачивание");
                }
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
