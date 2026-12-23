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

    /** One-time response to an authorized system dumpsys request on an already-running component. */
    static boolean usbProof(Context context, java.io.PrintWriter output, String[] args) {
        if (args == null || args.length != 2 || !"qunbit-usb-proof".equals(args[0])) return false;
        if (args[1] == null || !args[1].matches("[a-f0-9]{64}")) return true;
        // Never create or expose an installation id during a read-only health observation.
        String id = context.getSharedPreferences("qwen-installation", Context.MODE_PRIVATE).getString("id", null);
        if (id == null) return true;
        try {
            javax.crypto.Mac mac = javax.crypto.Mac.getInstance("HmacSHA256");
            mac.init(new javax.crypto.spec.SecretKeySpec(id.getBytes(StandardCharsets.US_ASCII), "HmacSHA256"));
            byte[] proof = mac.doFinal(("Qunbit USB health v1:" + args[1]).getBytes(StandardCharsets.US_ASCII));
            StringBuilder hex = new StringBuilder();
            for (byte b : proof) hex.append(String.format(java.util.Locale.ROOT, "%02x", b & 255));
            output.println("QUNBIT_USB_PROOF=" + hex);
        } catch (java.security.GeneralSecurityException unavailable) {
            // No proof is preferable to attributing this phone by its model.
        }
        return true;
    }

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
