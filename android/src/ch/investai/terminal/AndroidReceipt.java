package ch.investai.terminal;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.os.Build;
import android.os.SystemClock;
import android.webkit.CookieManager;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import org.json.JSONObject;

/** Acknowledge the package Android is actually running to the current authenticated owner. */
final class AndroidReceipt {
    private static long next;
    private static boolean sending;

    static synchronized void kick(Context context) {
        long now = SystemClock.elapsedRealtime();
        if (sending || now < next) return;
        sending = true;
        next = now + 60000;
        Context app = context.getApplicationContext();
        new Thread(() -> {
            try { report(app); }
            catch (Exception ignored) { /* A later foreground or background check retries. */ }
            finally { synchronized (AndroidReceipt.class) { sending = false; } }
        }, "qunbit-installed-version").start();
    }

    static void report(Context app) throws Exception {
        String origin = ServiceConfig.ORIGIN;
        if (PeerService.sessionCookie().isEmpty()) return;
        String cookies = CookieManager.getInstance().getCookie(origin + "/");
        if (cookies == null || cookies.isEmpty()) return;
        PackageInfo installed = app.getPackageManager().getPackageInfo(app.getPackageName(), 0);
        long version = Build.VERSION.SDK_INT >= 28 ? installed.getLongVersionCode() : installed.versionCode;
        JSONObject body = new JSONObject().put("action", "device_version_report")
                .put("device_id", new DeviceQwen(app).installationId())
                .put("device_name", Build.BRAND + " " + Build.MODEL)
                .put("package", installed.packageName).put("versionCode", version)
                .put("versionName", installed.versionName);
        HttpURLConnection connection = (HttpURLConnection)new URL(origin + "/api/qwen").openConnection();
        try {
            connection.setInstanceFollowRedirects(false);
            connection.setConnectTimeout(4000);
            connection.setReadTimeout(4000);
            connection.setRequestMethod("POST");
            connection.setRequestProperty("Content-Type", "application/json");
            connection.setRequestProperty("Origin", origin);
            connection.setRequestProperty("Cookie", cookies);
            connection.setDoOutput(true);
            try (OutputStream out = connection.getOutputStream()) {
                out.write(body.toString().getBytes(StandardCharsets.UTF_8));
            }
            connection.getResponseCode();
        } finally { connection.disconnect(); }
    }
}
