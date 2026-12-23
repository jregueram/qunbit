package ch.investai.terminal;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.net.Network;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import java.util.concurrent.TimeUnit;

public final class UpdateJob extends JobService {
    static final String OPEN = "ch.investai.terminal.UPDATE";
    static final String PREFS = "android-updates";
    static final String CHANNEL = "qunbit-releases";
    private static final int ID = 7310;
    private Thread worker;

    static void schedule(Context context) {
        NotificationManager notices = context.getSystemService(NotificationManager.class);
        notices.createNotificationChannel(new NotificationChannel(CHANNEL, "Actualizaciones de Qunbit",
                NotificationManager.IMPORTANCE_DEFAULT));
        JobScheduler scheduler = context.getSystemService(JobScheduler.class);
        JobInfo previous = scheduler.getPendingJob(ID);
        long interval = TimeUnit.MINUTES.toMillis(15);
        if (previous == null || previous.getIntervalMillis() != interval) {
            scheduler.schedule(new JobInfo.Builder(ID, new ComponentName(context, UpdateJob.class))
                    .setPeriodic(interval).setPersisted(true)
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).build());
        }
    }

    static synchronized void notifyRelease(Context context, UpdateRelease release) {
        NotificationManager notices = context.getSystemService(NotificationManager.class);
        if (!notices.areNotificationsEnabled() || notices.getNotificationChannel(CHANNEL).getImportance() ==
                NotificationManager.IMPORTANCE_NONE || context.getSharedPreferences(PREFS, MODE_PRIVATE)
                .getInt("notified", 0) >= release.code) return;
        Intent show = new Intent(context, TerminalActivity.class).setAction(OPEN)
                .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent tap = PendingIntent.getActivity(context, ID, show, PendingIntent.FLAG_IMMUTABLE);
        notices.notify(ID, new Notification.Builder(context, CHANNEL)
                .setSmallIcon(android.R.drawable.stat_sys_download_done).setAutoCancel(true)
                .setContentTitle("Actualización de Qunbit")
                .setContentText("La versión " + release.name + " está disponible en Más.")
                .setContentIntent(tap).build());
        context.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putInt("notified", release.code).apply();
    }

    @Override public boolean onStartJob(JobParameters params) {
        worker = new Thread(() -> {
            UpdateRelease received = null;
            try {
                // Private HTTPS must follow the app's normal VPN route.
                AndroidReceipt.kick(this);
                received = UpdateRelease.latest(this, null);
                if (received != null) {
                    if (!SelfUpdate.prepare(this, received)) notifyRelease(this, received);
                }
            } catch (Exception error) {
                android.util.Log.i("QunbitUpdate", "Scheduled check deferred: " + error.getClass().getSimpleName());
            }

            final Thread finished = Thread.currentThread();
            new Handler(Looper.getMainLooper()).post(() -> {
                if (worker != finished) return;
                worker = null;
                jobFinished(params, false);
            });
        }, "qunbit-update-job");
        worker.start();
        return true;
    }

    @Override public boolean onStopJob(JobParameters params) {
        if (worker != null) worker.interrupt();
        worker = null;
        return false;
    }
}
