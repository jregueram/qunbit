package ch.investai.terminal;

import android.app.*;
import android.content.Intent;
import android.os.IBinder;
import android.webkit.CookieManager;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;

/** User-started public statistics and shadow comparisons. Credentials are scoped to the current session in memory. */
public final class PeerService extends Service {
    @Override protected void dump(java.io.FileDescriptor fd, java.io.PrintWriter writer, String[] args) {
        if (!AndroidReceipt.usbProof(this, writer, args)) super.dump(fd, writer, args);
    }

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
            .setContentTitle("Cómputo de Qunbit").setContentText("Estadísticas y comparaciones en segundo plano.")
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
    private boolean generalAllowed(){
        return !stopping && enabled(this) && session.equals(sessionCookie())
            && getSharedPreferences("qunbit-general-compute",MODE_PRIVATE).getBoolean("enabled",false);
    }
    private boolean publicJob(DeviceQwen engine,String device,JSONObject job) throws Exception {
        if(job==null || !generalAllowed())return false;
        String id=job.getString("id"),token=job.getString("token");
        double end=job.getDouble("expires");
        if(!id.matches("[0-9a-f]{32}") || !token.matches("[0-9a-f]{64}") || !Double.isFinite(end)
            || end*1000<=System.currentTimeMillis() || !generalAllowed())return false;
        JSONObject payload=job.getJSONObject("payload"),result;
        if("public_direction_5m_v1".equals(job.optString("kind")) && payload.length()==1 && payload.opt("prompt") instanceof String){
            String value=engine.publicDirection(payload.getString("prompt"),end,this::generalAllowed);
            result=new JSONObject().put("direction",value);
        }else if("public_history_5m_v1".equals(job.optString("kind")) && payload.length()==1){
            org.json.JSONArray values=payload.getJSONArray("returns_bp");
            if(values.length()<32 || values.length()>141)return false;
            int[] r=new int[values.length()];
            for(int i=0;i<r.length;i++){
                if(!(values.get(i) instanceof Integer))return false;
                r[i]=values.getInt(i);
            }
            org.json.JSONArray starts=new org.json.JSONArray();
            for(int i:HistoryWindows.nearest(r))starts.put(i);
            result=new JSONObject().put("starts",starts);
        }else if("public_return_summary_v1".equals(job.optString("kind")) && payload.has("returns_bp")){
            org.json.JSONArray values=payload.getJSONArray("returns_bp");
            int count=values.length(),sum=0,positive=0,min=10000,max=-10000;
            if(count<1 || count>32)return false;
            for(int i=0;i<count;i++){
                if(!(values.get(i) instanceof Integer))return false;
                int value=values.getInt(i);if(value < -10000 || value>10000)return false;
                sum+=value;if(value>0)positive++;min=Math.min(min,value);max=Math.max(max,value);
            }
            result=new JSONObject().put("count",count).put("sum_bp",sum).put("positive",positive)
                .put("minimum_bp",min).put("maximum_bp",max);
        }else return false;
        if(!generalAllowed() || end*1000<=System.currentTimeMillis())return false;
        return post(new JSONObject().put("action","general_result").put("device_id",device)
            .put("task_id",id).put("token",token).put("result",result)).optBoolean("accepted");
    }
    private void poll(){
        android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_BACKGROUND);
        DeviceQwen engine=new DeviceQwen(this);
        String device=engine.installationId();
        try{
            while(!stopping){
                boolean completed=false;
                try{
                    AndroidReceipt.kick(this);
                    if(!enabled(this) || !session.equals(sessionCookie()))break;
                    if(generalAllowed()){
                        JSONObject claim=new JSONObject().put("action","peer_task_general").put("device_id",device).put("history_v1",true)
                            .put("device_name",android.os.Build.BRAND+" "+android.os.Build.MODEL)
                            .put("capacity",engine.capacity(this::generalAllowed));
                        // One job per pull. Ignore any legacy private review, including after a server rollback.
                        if(generalAllowed())completed=publicJob(engine,device,post(claim).optJSONObject("general"));
                    }
                }catch(SecurityException revoked){break;}catch(InterruptedException stopped){break;}
                catch(Exception temporary){/* Let the lease expire. Back off after an error. */}
                Thread.sleep(completed ? 1500 : 10000);
            }
        }catch(InterruptedException stopped){Thread.currentThread().interrupt();}finally{halt();}
    }
}
