package ch.investai.terminal;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.widget.Toast;
import java.io.File;
import java.util.concurrent.TimeUnit;

final class AppUpdates {
    private static final long INTERVAL = TimeUnit.MINUTES.toMillis(5);
    private static final int SETTINGS_REQUEST = 638;
    private final Activity host;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final SharedPreferences prefs;
    private Thread check, transfer;
    private boolean active;
    private int shown;
    private File awaitingPermission;
    private AlertDialog progress;
    private final Runnable periodic = new Runnable() {
        @Override public void run() {
            runCheck();
            main.postDelayed(this, INTERVAL);
        }
    };

    AppUpdates(Activity host, Bundle state) {
        this.host = host;
        this.prefs = host.getSharedPreferences(UpdateJob.PREFS, Activity.MODE_PRIVATE);
        String pending = state == null ? null : state.getString("update-apk-after-settings");
        if (pending != null && pending.matches("qunbit-[1-9][0-9]{0,9}\\.apk"))
            awaitingPermission = new File(new File(host.getCacheDir(), "updates"), pending);
    }

    void start() {
        UpdateJob.schedule(host);
        if (Build.VERSION.SDK_INT >= 33 && !prefs.getBoolean("asked-notifications", false)
                && host.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("asked-notifications", true).apply();
            host.requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 639);
        }
    }

    void save(Bundle state) {
        if (awaitingPermission != null)
            state.putString("update-apk-after-settings", awaitingPermission.getName());
    }

    void resume() {
        active = true;
        AndroidReceipt.kick(host);
        main.removeCallbacks(periodic);
        main.post(periodic);
    }

    void pause() {
        active = false;
        main.removeCallbacks(periodic);
    }

    void close() {
        pause();
        if (check != null) check.interrupt();
        if (transfer != null) transfer.interrupt();
        if (progress != null) progress.dismiss();
    }

    void fromNotice() {
        shown = 0;
        if (active) runCheck();
    }

    private void runCheck() {
        if (check != null || transfer != null || awaitingPermission != null) return;
        check = new Thread(() -> {
            UpdateRelease release = null;
            try {
                AndroidReceipt.kick(host);
                release = UpdateRelease.latest(host, null);
                if (release != null) {
                    UpdateJob.notifyRelease(host, release);
                    if (SelfUpdate.prepare(host, release)) release = null;
                }
            }
            catch (Exception ignored) { /* Network outages must not interrupt trading views. */ }
            final UpdateRelease found = release;
            main.post(() -> {
                check = null;
                if (!active || host.isFinishing() || host.isDestroyed() || found == null || shown == found.code) return;
                shown = found.code;
                new AlertDialog.Builder(host).setTitle("Actualizar Qunbit")
                        .setMessage("La versión " + found.name + " está disponible. Android te pedirá confirmar la instalación.")
                        .setNegativeButton("Más tarde", null)
                        .setPositiveButton("Descargar e instalar", (dialog, button) -> download(found)).show();
            });
        }, "qunbit-update-check");
        check.start();
    }

    private void download(UpdateRelease release) {
        if (transfer != null) return;
        progress = new AlertDialog.Builder(host).setTitle("Descargando Qunbit")
                .setMessage("Se comprobarán la descarga y la firma de la aplicación.")
                .setCancelable(false).setNegativeButton("Cancelar", (dialog, button) -> {
                    if (transfer != null) transfer.interrupt();
                }).show();
        transfer = new Thread(() -> {
            File apk = null;
            try { apk = release.download(host); }
            catch (Exception ignored) { /* Never pass an unverified file to the installer. */ }
            final File ready = apk;
            final boolean cancelled = Thread.currentThread().isInterrupted();
            main.post(() -> {
                transfer = null;
                if (host.isFinishing() || host.isDestroyed()) return;
                progress.dismiss();
                if (cancelled) return;
                if (ready == null) {
                    if (active) new AlertDialog.Builder(host).setTitle("Actualización pendiente")
                            .setMessage("No se pudo descargar y verificar el APK de esta versión.")
                            .setNegativeButton("Cerrar", null)
                            .setPositiveButton("Reintentar", (d, b) -> download(release)).show();
                    return;
                }
                if (active) install(ready);
                else shown = 0; // Offer it again when the user returns.
            });
        }, "qunbit-update-download");
        transfer.start();
    }

    private void install(File apk) {
        try {
            if (!host.getPackageManager().canRequestPackageInstalls()) {
                awaitingPermission = apk;
                Intent settings = new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + host.getPackageName()));
                host.startActivityForResult(settings, SETTINGS_REQUEST);
                return;
            }
            SelfUpdate.beforeManualInstall(host);
            Uri uri = new Uri.Builder().scheme("content").authority(UpdateFile.AUTHORITY)
                    .appendPath(apk.getName()).build();
            Intent install = new Intent(Intent.ACTION_INSTALL_PACKAGE).setData(uri)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            install.setClipData(ClipData.newRawUri("APK de Qunbit", uri));
            host.startActivity(install);
        } catch (android.content.ActivityNotFoundException | SecurityException ex) {
            awaitingPermission = null;
            Toast.makeText(host, "Android no permite abrir el instalador en este dispositivo.", Toast.LENGTH_LONG).show();
        }
    }

    boolean afterSettings(int request) {
        if (request != SETTINGS_REQUEST) return false;
        File apk = awaitingPermission;
        awaitingPermission = null;
        if (apk != null && apk.isFile() && host.getPackageManager().canRequestPackageInstalls()) install(apk);
        else Toast.makeText(host, "Actualización pendiente de autorización en Android.", Toast.LENGTH_LONG).show();
        return true;
    }
}
