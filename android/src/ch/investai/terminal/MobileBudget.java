package ch.investai.terminal;

import android.app.ActivityManager;
import android.content.Context;
import android.os.SystemClock;
import org.json.JSONObject;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.TimeUnit;
import java.util.function.BooleanSupplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Runtime, weights and tokenizer share the same pinned distribution. */
final class MobileBudget {
    static final int OUTPUT=8, MARGIN=64;
    private static final Pattern COUNT=Pattern.compile("Total number of tokens: ([0-9]{1,6})\\s*$");
    static int context(Context app,boolean ready) {
        if(!ready)return 0;
        ActivityManager manager=app.getSystemService(ActivityManager.class);
        if(manager==null)return 0;
        ActivityManager.MemoryInfo m=new ActivityManager.MemoryInfo();
        manager.getMemoryInfo(m);
        long gib=1024L*1024L*1024L;
        if(m.lowMemory || m.availMem<gib)return 0;
        return 2048; // Effective llama.cpp -c used by this build.
    }
    static JSONObject profile(Context app,File libs,boolean ready) throws org.json.JSONException {
        int n=confirmed(app)?context(app,ready):0;
        ActivityManager manager=app.getSystemService(ActivityManager.class);
        ActivityManager.MemoryInfo memory=new ActivityManager.MemoryInfo();
        if(manager!=null)manager.getMemoryInfo(memory);
        android.content.SharedPreferences prefs=app.getSharedPreferences("qunbit-token-budget",Context.MODE_PRIVATE);
        JSONObject measured=new JSONObject().put("concurrency",1)
            .put("free_ram_mib",manager==null?JSONObject.NULL:memory.availMem/(1024L*1024L));
        if(prefs.contains("sample_at"))measured.put("sample_at",prefs.getLong("sample_at",0))
            .put("sample_elapsed_ms",prefs.getLong("sample_elapsed_ms",0))
            .put("sample_input_tokens",prefs.getInt("sample_input_tokens",0));
        return new JSONObject().put("telemetry",measured).put("protocol",1).put("cpu_class",Runtime.getRuntime().availableProcessors()>=4?"extended":"simple")
            .put("runtime_id",n>0?"llama.cpp-b12986-android-arm64":JSONObject.NULL)
            .put("model_id",n>0?DeviceQwen.MODEL_NAME:JSONObject.NULL)
            .put("model_sha256",n>0?DeviceQwen.HASH:JSONObject.NULL)
            .put("context_tokens",n).put("max_output_tokens",n>0?OUTPUT:0).put("safety_tokens",n>0?MARGIN:0)
            .put("counting_mode",n==0?"none":new File(libs,"libqwen-tokenizer.so").canExecute()?"gguf-exact":"utf8-upper-bound");
    }
    private static final String PROOF="b12986-"+DeviceQwen.HASH+"-ctx2048-v1";
    static boolean confirmed(Context app){
        return app.getSharedPreferences("qunbit-token-budget",Context.MODE_PRIVATE).getBoolean(PROOF,false);
    }
    static void confirm(Context app,long elapsed){
        android.content.SharedPreferences prefs=app.getSharedPreferences("qunbit-token-budget",Context.MODE_PRIVATE);
        android.content.SharedPreferences.Editor update=prefs.edit().putBoolean(PROOF,true);
        if(elapsed>0 && "gguf-exact".equals(prefs.getString("counting_mode","")))
            update.putLong("sample_at",System.currentTimeMillis()/1000).putLong("sample_elapsed_ms",elapsed)
                .putInt("sample_input_tokens",prefs.getInt("last_input_tokens",0));
        update.apply();
    }
    static boolean waitFor(Process p,long limit,BooleanSupplier cancel)throws InterruptedException,IOException {
        long end=SystemClock.elapsedRealtime()+limit;
        while(!p.waitFor(150,TimeUnit.MILLISECONDS)){
            if(cancel!=null && cancel.getAsBoolean())throw new IOException("device_busy");
            if(SystemClock.elapsedRealtime()>=end)return false;
        }
        if(cancel!=null && cancel.getAsBoolean())throw new IOException("device_busy");
        return true;
    }
    static void environment(ProcessBuilder p,File libs){
        p.directory(libs);p.environment().put("LD_LIBRARY_PATH",libs.getPath());
        p.environment().put("GGML_BACKEND_PATH",new File(libs,"libggml-cpu-android_armv8.0_1.so").getPath());
    }
    static void reserve(Context app,File libs,File model,File input,int context,BooleanSupplier cancel)throws Exception {
        if(context<=OUTPUT+MARGIN || input.length()>16384)throw new IOException("context_limit");
        File tool=new File(libs,"libqwen-tokenizer.so");
        int tokens=(int)input.length()+2;
        String mode="utf8-upper-bound";
        if(tool.canExecute()){
            File out=File.createTempFile("qwen-token-count-",".txt",app.getCacheDir());
            Process child=null;
            try{
                ProcessBuilder pb=new ProcessBuilder(tool.getPath(),"-m",model.getPath(),"-f",input.getPath(),
                    "--no-escape","--ids","--show-count","--offline","--log-disable");
                environment(pb,libs);pb.redirectOutput(out);pb.redirectError(new File("/dev/null"));
                child=pb.start();child.getOutputStream().close();
                if(waitFor(child,3500,cancel) && child.exitValue()==0 && out.length()<150000){
                    try(RandomAccessFile file=new RandomAccessFile(out,"r")){
                        byte[] tail=new byte[(int)Math.min(file.length(),120)];
                        file.seek(file.length()-tail.length);file.readFully(tail);
                        Matcher m=COUNT.matcher(new String(tail,StandardCharsets.UTF_8));
                        if(m.find()){tokens=Integer.parseInt(m.group(1));mode="gguf-exact";}
                    }
                }
            }catch(IOException e){
                if("device_busy".equals(e.getMessage()))throw e;
                // Tokenizer unavailability leaves the byte upper bound in force.
            }finally{if(child!=null && child.isAlive())child.destroyForcibly();out.delete();}
        }
        app.getSharedPreferences("qunbit-token-budget",Context.MODE_PRIVATE).edit()
           .putInt("last_input_tokens",tokens).putInt("context_tokens",context).putString("counting_mode",mode).apply();
        if(tokens<1 || tokens+OUTPUT+MARGIN>context)throw new IOException("context_limit");
    }
}
