package ch.investai.terminal;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.SharedPreferences;
import android.os.Build;
import android.os.PowerManager;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Locale;

/** Constrained public-candle jobs, identified only by a random installation credential. */
public final class ContributionJob extends JobService {
    private static final int WORK = 20941, REVOKE = 20942, WORK_NOW = 20943;
    private static final java.util.concurrent.atomic.AtomicBoolean workActive = new java.util.concurrent.atomic.AtomicBoolean();
    private static final java.util.concurrent.atomic.AtomicBoolean statsBusy = new java.util.concurrent.atomic.AtomicBoolean();
    private static long statsAttempt;
    private final java.util.concurrent.ConcurrentMap<Integer, Thread> tasks = new java.util.concurrent.ConcurrentHashMap<>();
    private static SharedPreferences prefs(Context c) {
        return c.getSharedPreferences("public-contribution-v1", MODE_PRIVATE);
    }
    private static JSONObject data(Context c, boolean includeCredential) throws Exception {
        SharedPreferences p = prefs(c);
        String key = p.getString("credential", "");
        int cores = Runtime.getRuntime().availableProcessors();
        String brand = Build.BRAND.toLowerCase(Locale.ROOT);
        String model = Build.MODEL.toLowerCase(Locale.ROOT);
        String family = brand.contains("redmi") || model.contains("redmi") ? "redmi" :
            ((brand.contains("xiaomi") || brand.contains("poco")) && c.getResources().getConfiguration().smallestScreenWidthDp >= 600 ? "xiaomi-pad" : "android");
        return new JSONObject().put("limits",limits(p)).put("credential", includeCredential ? key : key.isEmpty() ? "" : "registered")
            .put("mode", p.getString("mode", "off")).put("family", family).put("capacity",new DeviceQwen(c).capacity())
            .put("cores", cores <= 2 ? "1-2" : cores <= 4 ? "3-4" : cores <= 8 ? "5-8" : "9+");
    }
    private static JSONObject limits(SharedPreferences p) throws Exception {
        return new JSONObject().put("hourly",p.getInt("hourly",4)).put("model",p.getBoolean("model",true));
    }
    static synchronized String bridge(Context c, String op, String arg) {
        SharedPreferences p = prefs(c);
        JobScheduler scheduler = c.getSystemService(JobScheduler.class);
        if (scheduler == null) return "{}";
        try {
            String key = p.getString("credential", "");
            if ("status".equals(op)) return data(c, false).toString();
            if ("stats".equals(op)) {
                if (key.isEmpty() || !"on".equals(p.getString("mode", ""))) return "{}";
                long now = android.os.SystemClock.elapsedRealtime();
                if ((statsAttempt == 0 || now - statsAttempt >= 15000) && statsBusy.compareAndSet(false,true)) {
                    statsAttempt = now;
                    new Thread(() -> {
                        try {
                            JSONObject report = post("stats",new JSONObject().put("credential",key));
                            synchronized (ContributionJob.class) {
                                if (key.equals(p.getString("credential","")) && "on".equals(p.getString("mode","")))
                                    p.edit().putString("public_stats",report.toString()).apply();
                            }
                        } catch(Exception ignored) { /* Stale/unavailable data stays explicit in the page. */ }
                        finally { statsBusy.set(false); }
                    },"qunbit-public-stats").start();
                }
                return p.getString("public_stats","{}");
            }
            if ("limits".equals(op)) {
                JSONObject v=new JSONObject(arg);
                int h=v.getInt("hourly");
                if(h<0 || h>60)return "{}";
                return new JSONObject().put("ok",p.edit().putInt("hourly",h).putBoolean("model",v.getBoolean("model")).commit()).toString();
            }
            if ("prepare".equals(op)) {
                if (!key.isEmpty()) return "{}";
                byte[] bytes = new byte[32];
                new SecureRandom().nextBytes(bytes);
                StringBuilder hex = new StringBuilder(64);
                for (byte b : bytes) hex.append(String.format(Locale.ROOT, "%02x", b & 255));
                if (!p.edit().putString("credential", hex.toString()).putString("mode", "pending").commit()) return "{}";
                return data(c, true).toString();
            }
            if ("stop".equals(op) && !key.isEmpty()) {
                if (!p.edit().putString("mode", "revoke").commit()) return "{}";
                scheduler.cancel(WORK); scheduler.cancel(WORK_NOW);
                JobInfo cleanup = new JobInfo.Builder(REVOKE, new ComponentName(c, ContributionJob.class))
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).setPersisted(true).build();
                scheduler.schedule(cleanup);
                return data(c, true).toString();
            }
            if ("forget".equals(op) && key.equals(arg) && "revoke".equals(p.getString("mode", ""))) {
                p.edit().clear().commit();
                return "{\"ok\":true}";
            }
            if ("start".equals(op) && key.equals(arg) && !key.isEmpty() && "pending".equals(p.getString("mode", ""))) {
                JobInfo job = new JobInfo.Builder(WORK, new ComponentName(c, ContributionJob.class))
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_UNMETERED).setRequiresCharging(true)
                    .setRequiresBatteryNotLow(true).setRequiresDeviceIdle(true).setPersisted(true)
                    .setPeriodic(15 * 60 * 1000L).build();
                if (scheduler.schedule(job) == JobScheduler.RESULT_SUCCESS &&
                    p.edit().putString("mode", "on").commit()) {
                    // One initial, short job after explicit opt-in. Charging, unmetered
                    // network and battery constraints remain in force; periodic work stays idle-only.
                    JobInfo first = new JobInfo.Builder(WORK_NOW, new ComponentName(c, ContributionJob.class))
                        .setRequiredNetworkType(JobInfo.NETWORK_TYPE_UNMETERED).setRequiresCharging(true)
                        .setRequiresBatteryNotLow(true).setPersisted(false).build();
                    try { scheduler.schedule(first); } catch (RuntimeException ignored) {
                        // The persistent periodic worker remains registered if the
                        // optional first task cannot be scheduled on this phone.
                    }
                    return "{\"ok\":true}";
                }
                scheduler.cancel(WORK);
            }
        } catch (Exception ignored) { /* UI displays an actionable status. */ }
        return "{}";
    }
    private static JSONObject post(String route, JSONObject body) throws Exception {
        String origin = ServiceConfig.ORIGIN;
        if (!origin.startsWith("https://")) throw new IOException("origin");
        HttpURLConnection c = (HttpURLConnection)new URL(origin + "/api/contributions/" + route).openConnection();
        try {
            c.setInstanceFollowRedirects(false); c.setConnectTimeout(6000); c.setReadTimeout(7000);
            c.setRequestMethod("POST"); c.setDoOutput(true);
            c.setRequestProperty("Origin", origin); c.setRequestProperty("Cookie", "");
            c.setRequestProperty("Content-Type", "application/json");
            try (OutputStream out = c.getOutputStream()) { out.write(body.toString().getBytes(StandardCharsets.UTF_8)); }
            int status=c.getResponseCode();
            if(status!=200)throw new IOException("HTTP "+status);
            try (InputStream in = c.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
                byte[] buf = new byte[1024]; int n;
                while ((n=in.read(buf)) != -1) {
                    if (out.size() + n > 8192) throw new IOException("size");
                    out.write(buf, 0, n);
                }
                return new JSONObject(out.toString("UTF-8"));
            }
        } finally { c.disconnect(); }
    }
    private boolean eligible(String key) {
        if ((tasks.get(WORK) != Thread.currentThread() && tasks.get(WORK_NOW) != Thread.currentThread()) ||
                Thread.currentThread().isInterrupted()) return false;
        SharedPreferences p = prefs(this);
        if (!"on".equals(p.getString("mode", "")) || !key.equals(p.getString("credential", ""))) return false;
        PowerManager power = getSystemService(PowerManager.class);
        return power != null && !power.isPowerSaveMode() &&
            (Build.VERSION.SDK_INT < 29 || power.getCurrentThermalStatus() < PowerManager.THERMAL_STATUS_MODERATE);
    }
    private void process(String key) throws Exception {
        if (!eligible(key)) return;
        JSONObject payload = new JSONObject().put("credential", key);
        DeviceQwen engine=new DeviceQwen(this);
        JSONObject preference=limits(prefs(this));
        if(preference.getInt("hourly")==0)return;
        JSONObject claim=new JSONObject().put("credential",key).put("limits",preference)
            .put("capacity",preference.getBoolean("model")?engine.volunteerCapacity(()->eligible(key)):engine.capacity());
        JSONObject response;
        try{response=post("claim",claim);}
        catch(IOException error){throw error;}
        JSONObject job=response.optJSONObject("job");
        if(job==null || !eligible(key) || !job.getString("id").matches("[a-f0-9]{32}")
            || !job.getString("token").matches("[a-f0-9]{64}") || System.currentTimeMillis()>=job.getDouble("expires")*1000)return;
        if("public_direction_5m_v1".equals(job.optString("kind")) && prefs(this).getBoolean("model",true)){
            JSONObject data=job.getJSONObject("payload");
            if(data.length()!=1 || !(data.opt("prompt") instanceof String))return;
            String direction=engine.publicDirection(data.getString("prompt"),job.getDouble("expires"),()->eligible(key));
            if(eligible(key) && System.currentTimeMillis()<job.getDouble("expires")*1000)
                post("complete",payload.put("id",job.getString("id")).put("token",job.getString("token"))
                    .put("result",new JSONObject().put("direction",direction)));
            return;
        }
        if(!"public_return_summary_v1".equals(job.optString("kind")))return;
        JSONArray values = job.getJSONObject("payload").getJSONArray("returns_bp");
        int count = values.length(), sum = 0, pos = 0, min = Integer.MAX_VALUE, max = Integer.MIN_VALUE;
        if (count < 1 || count > 32 || !job.getString("id").matches("[a-f0-9]{32}") ||
            !job.getString("token").matches("[a-f0-9]{64}")) return;
        for (int i=0; i<count; i++) {
            if (!(values.get(i) instanceof Integer)) return;
            int n = values.getInt(i);
            if (n < -10000 || n > 10000) return;
            sum += n; if (n > 0) pos++; min = Math.min(min,n); max = Math.max(max,n);
        }
        if (eligible(key) && System.currentTimeMillis() < job.getDouble("expires")*1000)
            post("complete", payload.put("id",job.getString("id")).put("token",job.getString("token"))
                .put("result", new JSONObject().put("count",count).put("sum_bp",sum).put("positive",pos)
                     .put("minimum_bp",min).put("maximum_bp",max)));
    }
    @Override public boolean onStartJob(JobParameters params) {
        String key = prefs(this).getString("credential", "");
        if (key.isEmpty()) return false;
        final boolean calculation = params.getJobId() != REVOKE;
        if (calculation && !workActive.compareAndSet(false,true)) return false;
        Thread runner = new Thread(() -> {
            boolean retry = false;
            try {
                if (params.getJobId() == REVOKE) {
                    if ("revoke".equals(prefs(this).getString("mode", "")) &&
                        post("revoke", new JSONObject().put("credential", key)).optBoolean("revoked"))
                        bridge(this, "forget", key);
                } else process(key);
            } catch (Exception ignored) { retry = params.getJobId() == REVOKE; }
            finally { if(calculation) workActive.set(false); }
            final boolean reschedule = retry;
            final Thread current = Thread.currentThread();
            new android.os.Handler(getMainLooper()).post(() -> {
                if (tasks.remove(params.getJobId(), current)) jobFinished(params, reschedule);
            });
        }, "qunbit-public-candles");
        Thread previous = tasks.put(params.getJobId(), runner);
        if (previous != null) previous.interrupt();
        runner.start(); return true;
    }
    @Override public boolean onStopJob(JobParameters params) {
        Thread old = tasks.remove(params.getJobId());
        if (old != null) old.interrupt();
        return params.getJobId() == REVOKE;
    }
}
