package ch.investai.terminal;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInstaller;
import android.os.Build;
import java.io.File;
import java.io.FileInputStream;
import java.io.OutputStream;

/** Submit verified self-updates to Android and return any required confirmation to the user. */
public final class SelfUpdate extends BroadcastReceiver {
    private static final String STATUS = "ch.investai.terminal.INSTALL_STATUS";
    private static final int CONFIRM = 7312;

    private static SharedPreferences state(Context context) {
        return context.getSharedPreferences("qunbit-install-session", Context.MODE_PRIVATE);
    }

    static synchronized boolean prepare(Context context, UpdateRelease release) {
        NotificationManager notices = context.getSystemService(NotificationManager.class);
        if (Build.VERSION.SDK_INT < 31 || !context.getPackageManager().canRequestPackageInstalls()
                || !notices.areNotificationsEnabled() || notices.getNotificationChannel(UpdateJob.CHANNEL) == null
                || notices.getNotificationChannel(UpdateJob.CHANNEL).getImportance() == NotificationManager.IMPORTANCE_NONE) return false;
        SharedPreferences prefs = state(context);
        PackageInstaller installer = context.getPackageManager().getPackageInstaller();
        int previous = prefs.getInt("session", -1);
        if (previous >= 0 && installer.getSessionInfo(previous) != null) {
            if (prefs.getInt("code", 0) == release.code) return true;
            // A newer stable release supersedes the previous staging session.
            try { installer.abandonSession(previous); } catch (RuntimeException ignored) { return false; }
        }
        if (prefs.getInt("manual", 0) >= release.code) return false;
        int session = -1;
        try {
            File apk = release.download(context);
            PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(
                    PackageInstaller.SessionParams.MODE_FULL_INSTALL);
            params.setAppPackageName(context.getPackageName());
            params.setSize(apk.length());
            params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED);
            session = installer.createSession(params);
            try (PackageInstaller.Session install = installer.openSession(session)) {
                try (FileInputStream in = new FileInputStream(apk);
                     OutputStream out = install.openWrite("base.apk", 0, apk.length())) {
                    byte[] buffer = new byte[32768];
                    for (int n; (n=in.read(buffer)) != -1; ) {
                        if (Thread.currentThread().isInterrupted()) throw new java.io.InterruptedIOException();
                        out.write(buffer,0,n);
                    }
                    install.fsync(out);
                }
                Intent event = new Intent(context, SelfUpdate.class).setAction(STATUS);
                PendingIntent callback = PendingIntent.getBroadcast(context, session, event,
                        PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_MUTABLE);
                if (!prefs.edit().putInt("session",session).putInt("code",release.code)
                        .putString("name",release.name).putBoolean("confirm",false).commit())
                    throw new java.io.IOException("No se pudo registrar la sesión Android");
                install.commit(callback.getIntentSender());
            }
            return true;
        } catch (Exception unavailable) {
            if (session >= 0) {
                try { installer.abandonSession(session); } catch (RuntimeException ignored) { }
                if (prefs.getInt("session",-1)==session) prefs.edit().remove("session").apply();
            }
            return false;
        }
    }

    // A foreground download explicitly accepted by the owner supersedes the existing OS prompt.
    static void beforeManualInstall(Context context) {
        SharedPreferences prefs=state(context);
        int session=prefs.getInt("session",-1);
        if (session>=0 && prefs.getBoolean("confirm",false)) {
            prefs.edit().remove("session").putInt("manual",prefs.getInt("code",0)).apply();
            try { context.getPackageManager().getPackageInstaller().abandonSession(session); }
            catch (RuntimeException ignored) { }
            context.getSystemService(NotificationManager.class).cancel(CONFIRM);
        }
    }

    @Override public void onReceive(Context context, Intent event) {
        if (Intent.ACTION_MY_PACKAGE_REPLACED.equals(event.getAction())) {
            if (ServiceConfig.ORIGIN.isEmpty() || !ServiceConfig.DEVICE_TOKEN.isEmpty()) return;
            UpdateJob.schedule(context);
            PendingResult reply=goAsync();
            new Thread(() -> {
                try { AndroidReceipt.report(context.getApplicationContext()); }
                catch (Exception ignored) { /* The active session will acknowledge later. */ }
                finally { reply.finish(); }
            }, "qunbit-post-install").start();
            context.getSystemService(NotificationManager.class).cancel(7310);
            context.getSystemService(NotificationManager.class).cancel(CONFIRM);
            return;
        }
        if (!STATUS.equals(event.getAction())) return;
        SharedPreferences prefs=state(context);
        int session=event.getIntExtra(PackageInstaller.EXTRA_SESSION_ID,-1);
        if (session<0 || prefs.getInt("session",-1)!=session) return;
        int status=event.getIntExtra(PackageInstaller.EXTRA_STATUS,PackageInstaller.STATUS_FAILURE);
        NotificationManager notices=context.getSystemService(NotificationManager.class);
        if (status==PackageInstaller.STATUS_PENDING_USER_ACTION) {
            prefs.edit().putBoolean("confirm",true).apply();
            Intent confirm=event.getParcelableExtra(Intent.EXTRA_INTENT);
            if (confirm==null || !notices.areNotificationsEnabled()) return;
            confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            PendingIntent tap=PendingIntent.getActivity(context,CONFIRM,confirm,
                    PendingIntent.FLAG_UPDATE_CURRENT|PendingIntent.FLAG_IMMUTABLE);
            notices.cancel(7310);
            notices.notify(CONFIRM,new Notification.Builder(context,UpdateJob.CHANNEL)
                    .setSmallIcon(android.R.drawable.stat_sys_download_done).setAutoCancel(true)
                    .setContentTitle("Confirma la actualización de Qunbit")
                    .setContentText("Android tiene preparada la versión "+prefs.getString("name","")+".")
                    .setContentIntent(tap).build());
        } else {
            if (status!=PackageInstaller.STATUS_SUCCESS) {
                prefs.edit().putInt("manual",prefs.getInt("code",0)).apply();
                // The ordinary release notification may have been dismissed before Android replied.
                context.getSharedPreferences(UpdateJob.PREFS,Context.MODE_PRIVATE).edit().remove("notified").apply();
            }
            prefs.edit().remove("session").remove("confirm").apply();
            notices.cancel(CONFIRM);
        }
    }
}
