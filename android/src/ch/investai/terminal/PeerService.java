package ch.investai.terminal;

import android.app.*;
import android.content.Intent;
import android.os.IBinder;
import android.webkit.CookieManager;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicReference;

/** User-started paper review worker. Credentials are scoped to the current session in memory. */
public final class PeerService extends Service {
    private static final String CHANNEL="qunbit-compute";
    private static final String ORIGIN=ServiceConfig.ORIGIN;
    static volatile boolean running;
    private volatile boolean stopping;
    private Thread worker;
    private String session;
    static boolean enabled(android.content.Context ctx){
        return ctx.getSharedPreferences("qwen-peer",MODE_PRIVATE).getBoolean("enabled",false);
    }
    static void enable(android.content.Context ctx,boolean value){
        ctx.getSharedPreferences("qwen-peer",MODE_PRIVATE).edit().putBoolean("enabled",value).apply();
    }
    static String sessionCookie() {
        String cookies=CookieManager.getInstance().getCookie(ORIGIN+"/");
        if(cookies!=null) for(String part:cookies.split(";"))
            if(part.trim().startsWith("__Host-qunbit-session="))return part.trim();
        return "";
    }
    public IBinder onBind(Intent intent){return null;}
    public int onStartCommand(Intent intent,int flags,int id){
        if(intent!=null && "stop".equals(intent.getAction()))enable(this,false);
        if(!enabled(this)){halt();return START_NOT_STICKY;}
        if(worker!=null)return START_STICKY;
        NotificationManager notices=getSystemService(NotificationManager.class);
        notices.createNotificationChannel(new NotificationChannel(CHANNEL,"Cómputo de Qwen",NotificationManager.IMPORTANCE_LOW));
        PendingIntent stop=PendingIntent.getService(this,1742,new Intent(this,PeerService.class).setAction("stop"),PendingIntent.FLAG_IMMUTABLE);
        startForeground(1742,new Notification.Builder(this,CHANNEL).setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("Qwen en segundo plano").setContentText("Disponible para analizar propuestas paper.")
            .setOngoing(true).addAction(android.R.drawable.ic_delete,"Detener",stop).build());
        session=sessionCookie();
        if(session.isEmpty() || !notices.areNotificationsEnabled()){halt();return START_NOT_STICKY;}
        running=true;
        worker=new Thread(this::poll,"qunbit-background-peer");worker.start();
        return START_STICKY;
    }
    private void halt(){stopping=true;stopSelf();}
    public void onDestroy(){stopping=true;running=false;if(worker!=null)worker.interrupt();stopForeground(STOP_FOREGROUND_REMOVE);super.onDestroy();}
    private JSONObject post(JSONObject body)throws Exception {
        if(stopping || !session.equals(sessionCookie()))throw new SecurityException();
        HttpURLConnection c=(HttpURLConnection)new URL(ORIGIN+"/api/qwen").openConnection();
        try{
            c.setInstanceFollowRedirects(false);c.setConnectTimeout(6000);c.setReadTimeout(10000);c.setRequestMethod("POST");c.setDoOutput(true);
            c.setRequestProperty("Cookie",CookieManager.getInstance().getCookie(ORIGIN+"/"));
            c.setRequestProperty("Origin",ORIGIN);c.setRequestProperty("Content-Type","application/json");
            try(OutputStream out=c.getOutputStream()){out.write(body.toString().getBytes(StandardCharsets.UTF_8));}
            int status=c.getResponseCode();
            if(status==401 || status==403)throw new SecurityException();
            if(status!=200)throw new IOException("HTTP "+status);
            try(InputStream input=c.getInputStream();ByteArrayOutputStream data=new ByteArrayOutputStream()){
                byte[] chunk=new byte[2048];int n;
                while((n=input.read(chunk))!=-1){if(data.size()+n>32000)throw new IOException("size");data.write(chunk,0,n);}
                return new JSONObject(data.toString("UTF-8"));
            }
        }finally{c.disconnect();}
    }
    private void poll(){
        DeviceQwen engine=new DeviceQwen(this);
        String device=engine.installationId();
        try{
            while(!stopping){
                try{
                    AndroidReceipt.kick(this);
                    JSONObject task=post(new JSONObject().put("action","peer_task").put("device_id",device)
                        .put("device_name",android.os.Build.BRAND+" "+android.os.Build.MODEL)).optJSONObject("task");
                    if(task!=null && task.getDouble("expires")*1000>System.currentTimeMillis()){
                        CountDownLatch done=new CountDownLatch(1);
                        String taskId=task.getString("id");
                        String token=task.getString("token");
                        double expires=task.getDouble("expires");
                        AtomicReference<JSONObject> reported=new AtomicReference<>();
                        engine.command("peer",new JSONObject().put("id",taskId).put("context",task.getString("prompt")).toString(),
                            (id,state,text,ms)->{
                                if("loading".equals(state))return;
                                try {
                                    String verdict=text.trim();
                                    boolean usable="answer".equals(state) && ("PASS".equals(verdict) || "WAIT".equals(verdict));
                                    JSONObject packet=new JSONObject().put("device_id",device).put("task_id",taskId).put("token",token);
                                    if(usable && System.currentTimeMillis()<expires*1000){
                                        packet.put("action","peer_vote").put("opinion",verdict);
                                    }else{
                                        String outcome=usable ? "late" : "answer".equals(state) && "ABSTAIN".equals(verdict) ? "abstained" : "error";
                                        packet.put("action","peer_observation").put("status",outcome);
                                    }
                                    if(ms>0 && ms<=180000)packet.put("inference_ms",ms);
                                    reported.set(packet);
                                } catch(Exception ignored){} finally{done.countDown();}
                            });
                        if(done.await(185,TimeUnit.SECONDS)){
                            JSONObject packet=reported.get();
                            if(packet!=null)post(packet);
                        }else{
                            post(new JSONObject().put("action","peer_observation").put("device_id",device)
                                .put("task_id",taskId).put("token",token).put("status","error"));
                        }
                    }
                }catch(SecurityException revoked){break;}catch(InterruptedException stopped){break;}catch(Exception temporary){/* Retry on the next poll. */}
                Thread.sleep(10000);
            }
        }catch(InterruptedException stopped){Thread.currentThread().interrupt();}finally{halt();}
    }
}
