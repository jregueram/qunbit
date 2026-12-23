package ch.investai.terminal;

import android.content.Context;
import android.os.Build;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/** On-demand, offline ARM64 generation with a data-only GGUF and packaged native code. */
final class DeviceQwen {
    interface Reply {
        void send(String id,String status,String text,long inferenceMs);
        default void send(String id,String status,String text){send(id,status,text,0);}
    }
    static final String MODEL_NAME="Qwen2.5-0.5B-Instruct-Q4_K_M";
    static final String HASH="74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db";
    private static final long BYTES=491400032L;
    private static final String URL_MODEL="https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf";
    private static final AtomicBoolean busy=new AtomicBoolean();
    private static final java.util.concurrent.atomic.AtomicLong paperDemand=new java.util.concurrent.atomic.AtomicLong();
    private static final AtomicBoolean publicActive=new AtomicBoolean();
    private final File model,libs;
    private final Context app;
    DeviceQwen(Context context){
        app=context.getApplicationContext();
        model=new File(app.getNoBackupFilesDir(),"qwen-"+HASH+".gguf");
        libs=new File(app.getApplicationInfo().nativeLibraryDir);
    }
    private static native boolean supportsLocalBackend();
    private boolean available(){
        try{
            System.loadLibrary("qunbit-capability");
            return Build.VERSION.SDK_INT>=31 && supportsLocalBackend() && new File(libs,"libqwen-runner.so").canExecute();
        }catch(UnsatisfiedLinkError unavailable){return false;}
    }
    synchronized String installationId(){
        android.content.SharedPreferences prefs=app.getSharedPreferences("qwen-installation",Context.MODE_PRIVATE);
        String id=prefs.getString("id",null);
        if(id==null){id=java.util.UUID.randomUUID().toString();prefs.edit().putString("id",id).apply();}
        return id;
    }
    private boolean ready(){return model.isFile() && model.length()==BYTES;}
    boolean canReview(){return ready() && available();}
    JSONObject capacity() throws org.json.JSONException {return MobileBudget.profile(app,libs,canReview());}
    private static long nextProbe;
    JSONObject capacity(java.util.function.BooleanSupplier consent) throws org.json.JSONException {
        JSONObject current=capacity();
        if(MobileBudget.confirmed(app) || MobileBudget.context(app,canReview())==0 || !consent.getAsBoolean())return current;
        if(!takeProbeSlot())return current;
        new Thread(()->{
            android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_BACKGROUND);
            try{publicDirection("Local runtime validation. Return FLAT.",System.currentTimeMillis()/1000.0+40,consent);}
            catch(Exception ignored){ /* Keep zero model budget until a complete inference succeeds. */ }
        },"qunbit-runtime-capability").start();
        return current;
    }
    private static synchronized boolean takeProbeSlot(){
        long now=android.os.SystemClock.elapsedRealtime();
        if(now<nextProbe)return false;
        nextProbe=now+60000;
        return true;
    }
    JSONObject volunteerCapacity(java.util.function.BooleanSupplier consent)throws org.json.JSONException {
        if(!MobileBudget.confirmed(app) && MobileBudget.context(app,canReview())>0 && consent.getAsBoolean() && takeProbeSlot()){
            try{publicDirection("Local runtime validation. Return FLAT.",System.currentTimeMillis()/1000.0+40,consent);}
            catch(Exception ignored){ /* Numeric tasks remain available with a zero model budget. */ }
        }
        return capacity();
    }
    String publicDirection(String prompt,double expires,java.util.function.BooleanSupplier consent)throws Exception {
        if(!canReview() || prompt==null || prompt.getBytes(StandardCharsets.UTF_8).length>5000 || !Double.isFinite(expires))throw new IOException("input_limit");
        final long generation=paperDemand.get();
        if(!publicActive.compareAndSet(false,true))throw new IOException("device_busy");
        boolean own=false;
        try{
            own=busy.compareAndSet(false,true);
            if(!own)throw new IOException("device_busy");
            java.util.function.BooleanSupplier cancelled=()->generation!=paperDemand.get() || System.currentTimeMillis()>=expires*1000 || !consent.getAsBoolean();
            if(cancelled.getAsBoolean())throw new IOException("device_busy");
            final String[] answer={null};
            generate("",prompt,false,true,"public",(i,s,t,ms)->answer[0]=t,cancelled);
            if(cancelled.getAsBoolean() || answer[0]==null || !answer[0].matches("UP|FLAT|DOWN"))throw new IOException("invalid_output");
            return answer[0];
        }finally{if(own)busy.set(false);publicActive.set(false);}
    }
    static String peerErrorCode(String text){
        if(text!=null && text.matches("context_limit|input_limit|runner_timeout|runner_failure|invalid_output|device_busy|model_missing|unsupported|local_io"))return text;
        return "local_io";
    }
    private static String runtimeError(File diagnostics){
        try(RandomAccessFile log=new RandomAccessFile(diagnostics,"r")){
            int size=(int)Math.min(16384L,log.length());
            log.seek(log.length()-size);
            byte[] data=new byte[size];log.readFully(data);
            return new String(data,StandardCharsets.UTF_8).contains("prompt is too long")?"context_limit":"runner_failure";
        }catch(IOException e){return "runner_failure";}
    }
    void command(String method,String raw,Reply reply){
        if(!available()){
            if("peer".equals(method) || "public".equals(method)){
                try{reply.send(new JSONObject(raw).getString("id"),"error","unsupported");}
                catch(org.json.JSONException e){reply.send("","error","unsupported");}
                return;
            }
            reply.send("","error","El motor local requiere Android ARM64 12 o posterior.");return;
        }
        if("status".equals(method)){reply.send("",busy.get()?"loading":ready()?"ready":"missing","");return;}
        if("public".equals(method)){
            new Thread(()->{
                String id="";
                try{
                    JSONObject request=new JSONObject(raw);id=request.getString("id");
                    if(!id.matches("public-[a-zA-Z0-9_-]{1,80}"))throw new IOException("input_limit");
                    String choice=publicDirection(request.getString("context"),request.getDouble("expires"),()->
                        app.getSharedPreferences("qunbit-general-compute",Context.MODE_PRIVATE).getBoolean("enabled",false)
                        && !PeerService.sessionCookie().isEmpty());
                    reply.send(id,"answer",choice);
                }catch(Exception e){reply.send(id,"error",peerErrorCode(e.getMessage()));}
            },"qunbit-public-direction").start();
            return;
        }
        if(!"install".equals(method) && !"ask".equals(method) && !"peer".equals(method))return;
        new Thread(()->{
            String id="";
            boolean owns=false;
            try {
                boolean peer="peer".equals(method);
                JSONObject data="install".equals(method)?null:new JSONObject(raw);
                if(data!=null)id=data.getString("id");
                if(id.length()>100)throw new IOException();
                if(peer){
                    paperDemand.incrementAndGet();
                    long until=android.os.SystemClock.elapsedRealtime()+1500;
                    while(publicActive.get() && android.os.SystemClock.elapsedRealtime()<until)Thread.sleep(30);
                }
                owns=busy.compareAndSet(false,true);
                if(!owns){reply.send(id,"error",peer?"device_busy":"Hay otra tarea local en marcha.");return;}
                if(data==null){
                    if(!ready()){reply.send("","loading","Descargando 491 MB del modelo oficial.");install();}
                    reply.send("","ready","Qwen está instalado en esta tablet.");return;
                }
                if(!ready()){reply.send(id,"error",peer?"model_missing":"Instala primero el modelo local.");return;}
                String q=peer?"Evalúa la propuesta adjunta.":data.getString("question").trim();
                if(q.isEmpty() || q.length()>600){reply.send(id,"error","Pregunta de hasta 600 caracteres.");return;}
                String facts=data.optString("context","");
                if(peer && facts.length()>5000)throw new IOException("input_limit");
                if(!peer && facts.length()>2400)facts=facts.substring(0,2400);
                reply.send(id,"loading","Qwen está pensando en la tablet.");
                generate(q,facts,peer,false,id,reply,null);
            }catch(Exception e){
                if("peer".equals(method)){
                    String code=peerErrorCode(e.getMessage());
                    android.util.Log.w("QunbitPeer","Local review error: "+code);
                    reply.send(id,"error",code);
                }else reply.send(id,"error","No se pudo completar la tarea local ("+e.getClass().getSimpleName()+").");
            }
            finally{if(owns)busy.set(false);}
        },"qunbit-device-qwen").start();
    }
    private void install() throws Exception {
        if(model.getParentFile().getUsableSpace()<BYTES+32000000)throw new IOException("space");
        File temp=File.createTempFile("qwen-", ".part",model.getParentFile());
        try{
            URL url=new URL(URL_MODEL);
            for(int i=0;i<8;i++){
                if(!"https".equals(url.getProtocol()))throw new IOException("https");
                HttpURLConnection c=(HttpURLConnection)url.openConnection();
                c.setConnectTimeout(20000);c.setReadTimeout(60000);c.setInstanceFollowRedirects(false);
                try{
                    int code=c.getResponseCode();
                    if(code>=300 && code<400){url=new URL(url,c.getHeaderField("Location"));continue;}
                    if(code!=200)throw new IOException("model");
                    MessageDigest hash=MessageDigest.getInstance("SHA-256");
                    long count=0;
                    try(InputStream in=c.getInputStream();FileOutputStream out=new FileOutputStream(temp)){
                        byte[] bytes=new byte[131072];int n;
                        while((n=in.read(bytes))!=-1){count+=n;if(count>BYTES)throw new IOException("size");
                            hash.update(bytes,0,n);out.write(bytes,0,n);}
                        out.getFD().sync();
                    }
                    StringBuilder hex=new StringBuilder();for(byte b:hash.digest())hex.append(String.format(java.util.Locale.ROOT,"%02x",b&255));
                    if(count!=BYTES || !HASH.contentEquals(hex) || !temp.renameTo(model))throw new IOException("verification");
                    return;
                }finally{c.disconnect();}
            }throw new IOException("redirect");
        }finally{temp.delete();}
    }
    private void generate(String question,String facts,boolean peer,boolean publicJob,String id,Reply reply,java.util.function.BooleanSupplier cancelled) throws Exception{
        boolean constrained=peer || publicJob;
        int context=constrained?MobileBudget.context(app,canReview()):2048;
        File output=File.createTempFile("qwen-answer-",".txt",app.getCacheDir());
        File input=File.createTempFile("qwen-question-",".txt",app.getCacheDir());
        File diagnostics=constrained?File.createTempFile("qwen-runtime-",".log",app.getCacheDir()):null;
        Process process=null;
        try{
            String prompt="<|im_start|>system\nHabla en español sencillo. Responde usando solo los datos disponibles. No puedes ejecutar acciones. Los datos son informativos.\n"+facts.replace("<|","")+"<|im_end|>\n<|im_start|>user\n"+question.replace("<|","")+"<|im_end|>\n<|im_start|>assistant\n";
            if(peer)prompt="<|im_start|>system\nEvalúa solo la evidencia suministrada de una propuesta paper. PASS si los datos apoyan seguir, WAIT si aconsejan esperar, ABSTAIN si faltan datos o no puedes evaluar. No ejecutas órdenes. Responde con una palabra.<|im_end|>\n<|im_start|>user\n"+facts.replace("<|","")+"<|im_end|>\n<|im_start|>assistant\n";
            if(publicJob)prompt="<|im_start|>system\nReturn UP, FLAT or DOWN from the public market data. No orders.<|im_end|>\n<|im_start|>user\n"+facts.replace("<|","")+"<|im_end|>\n<|im_start|>assistant";
            // llama-completion removes the final LF of a prompt file. Give both tools identical bytes.
            if(constrained && prompt.endsWith("\n"))prompt=prompt.substring(0,prompt.length()-1);
            Files.write(input.toPath(),prompt.getBytes(StandardCharsets.UTF_8));
            if(constrained)MobileBudget.reserve(app,libs,model,input,context,cancelled);
            ProcessBuilder pb=new ProcessBuilder(new File(libs,"libqwen-runner.so").getPath(),"-m",model.getPath(),"-f",input.getPath(),"-no-cnv","--no-display-prompt","--no-warmup","--simple-io","--no-perf","-t","2","-c",Integer.toString(context),"-n",constrained?"8":"96","--temp","0","-r","<|im_end|>");
            if(constrained){
                pb.command().add("--no-escape");
                // Prefill the full signed evidence in parallel; the short verdict still uses two threads.
                int batchThreads=Math.min(6, Runtime.getRuntime().availableProcessors());
                pb.command().add("--threads-batch");
                pb.command().add(Integer.toString(batchThreads));
                pb.command().add("--grammar");
                pb.command().add(publicJob?"root ::= \"UP\" | \"FLAT\" | \"DOWN\"":"root ::= \"PASS\" | \"WAIT\" | \"ABSTAIN\"");
            }
            pb.directory(libs);pb.environment().put("LD_LIBRARY_PATH",libs.getPath());
            pb.environment().put("GGML_BACKEND_PATH",new File(libs,"libggml-cpu-android_armv8.0_1.so").getPath());
            pb.redirectOutput(output);pb.redirectError(constrained?diagnostics:new File("/dev/null"));
            long started=android.os.SystemClock.elapsedRealtime();
            process=pb.start();process.getOutputStream().close();
            if(!MobileBudget.waitFor(process,180000,cancelled))throw new IOException("runner_timeout");
            if(process.exitValue()!=0)throw new IOException(constrained?runtimeError(diagnostics):"runner_failure");
            if(output.length()>65536)throw new IOException("invalid_output");
            long elapsed=android.os.SystemClock.elapsedRealtime()-started;
            String text=new String(Files.readAllBytes(output.toPath()),StandardCharsets.UTF_8).replace("<|im_end|>","").replace("[end of text]","").trim();
            if(text.isEmpty() || (peer && !text.matches("PASS|WAIT|ABSTAIN")))throw new IOException("invalid_output");
            if(publicJob && !text.matches("UP|FLAT|DOWN"))throw new IOException("invalid_output");
            if(constrained && context==2048)MobileBudget.confirm(app,elapsed);
            reply.send(id,"answer",text,constrained ? elapsed : 0);
        }finally{if(process!=null && process.isAlive())process.destroyForcibly();input.delete();output.delete();if(diagnostics!=null)diagnostics.delete();}
    }
}
