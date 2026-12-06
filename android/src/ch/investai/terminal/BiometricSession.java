package ch.investai.terminal;

import android.app.Activity;
import android.content.SharedPreferences;
import android.hardware.biometrics.BiometricManager;
import android.hardware.biometrics.BiometricPrompt;
import android.os.Build;
import android.os.CancellationSignal;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import android.webkit.CookieManager;
import java.io.InputStream;
import java.io.ByteArrayOutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import org.json.JSONObject;

/** One origin-bound, server-revocable session. No password or biometric data leaves the system prompt. */
final class BiometricSession {
    interface Reply { void done(String status,String message); }
    private static final String COOKIE="__Host-qunbit-session", KEY="qunbit.bio.session.v1";
    private final Activity host;
    private final String origin;
    private final SharedPreferences prefs;
    private int generation;
    private CancellationSignal prompt;
    private boolean busy;
    BiometricSession(Activity host,String origin){
        this.host=host;this.origin=origin;
        prefs=host.getSharedPreferences("biometric-session",0);
    }
    boolean enrolled(){return prefs.contains("ciphertext");}
    boolean available(){
        if(Build.VERSION.SDK_INT<30)return false;
        BiometricManager manager=host.getSystemService(BiometricManager.class);
        return manager!=null && manager.canAuthenticate(BiometricManager.Authenticators.BIOMETRIC_STRONG)==BiometricManager.BIOMETRIC_SUCCESS;
    }
    String state(){
        String active=token();
        if(enrolled() && active!=null && !binding(active).equals(prefs.getString("binding","")))forget();
        return enrolled()?"enabled":available()?"available":"unavailable";
    }
    private String binding(String token){
        try{return Base64.encodeToString(java.security.MessageDigest.getInstance("SHA-256").digest(token.getBytes(StandardCharsets.US_ASCII)),Base64.NO_WRAP);}
        catch(Exception impossible){throw new IllegalStateException(impossible);}
    }
    void cancel(){generation++;busy=false;if(prompt!=null){prompt.cancel();prompt=null;}}
    void forget(){
        cancel();prefs.edit().clear().commit();
        try{KeyStore ks=KeyStore.getInstance("AndroidKeyStore");ks.load(null);ks.deleteEntry(KEY);}catch(Exception ignored){}
    }
    void clearCookie(Runnable then){
        CookieManager cm=CookieManager.getInstance();
        cm.setCookie(origin+"/",COOKIE+"=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax", ignored->{cm.flush();then.run();});
    }
    private String token(){
        String value=CookieManager.getInstance().getCookie(origin+"/"),result=null;
        if(value!=null)for(String pair:value.split(";")){
            String s=pair.trim();
            if(s.startsWith(COOKIE+"=")){
                if(result!=null)return null;
                result=s.substring(COOKIE.length()+1);
            }
        }
        return result!=null && result.matches("[A-Za-z0-9_-]{43}")?result:null;
    }
    private Cipher cipher(boolean write)throws Exception{
        KeyStore ks=KeyStore.getInstance("AndroidKeyStore");ks.load(null);
        SecretKey key;
        if(write){
            KeyGenerator gen=KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES,"AndroidKeyStore");
            gen.init(new KeyGenParameterSpec.Builder(KEY,KeyProperties.PURPOSE_ENCRYPT|KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setUserAuthenticationRequired(true).setUserAuthenticationParameters(0,KeyProperties.AUTH_BIOMETRIC_STRONG)
                .setInvalidatedByBiometricEnrollment(true).build());
            key=gen.generateKey();
        }else key=(SecretKey)ks.getKey(KEY,null);
        Cipher c=Cipher.getInstance("AES/GCM/NoPadding");
        if(write)c.init(Cipher.ENCRYPT_MODE,key);
        else c.init(Cipher.DECRYPT_MODE,key,new GCMParameterSpec(128,Base64.decode(prefs.getString("iv",""),Base64.NO_WRAP)));
        c.updateAAD(origin.getBytes(StandardCharsets.UTF_8));return c;
    }
    private String owner(String token)throws Exception{
        HttpURLConnection conn=(HttpURLConnection)new URL(origin+"/api/me").openConnection();
        try{
            conn.setInstanceFollowRedirects(false);conn.setConnectTimeout(6000);conn.setReadTimeout(10000);conn.setUseCaches(false);
            conn.setRequestProperty("Cookie",COOKIE+"="+token);
            int code=conn.getResponseCode();
            if(code==401 || code==403)return null;
            if(code!=200)throw new java.io.IOException();
            try(InputStream in=conn.getInputStream();ByteArrayOutputStream out=new ByteArrayOutputStream()){
                byte[] bytes=new byte[2048];int n;
                while((n=in.read(bytes))!=-1){if(out.size()+n>16384)throw new java.io.IOException();out.write(bytes,0,n);}
                JSONObject user=new JSONObject(out.toString("UTF-8"));
                String name=user.optString("username","");if(name.isEmpty())throw new java.io.IOException();return name;
            }
        }finally{conn.disconnect();}
    }
    private interface Checked {void done(String owner);}
    private void verify(int epoch,String value,Reply reply,Checked action){
        new Thread(()->{
            try{String username=owner(value);host.runOnUiThread(()->{
                if(epoch!=generation)return;
                action.done(username);
            });}catch(Exception e){host.runOnUiThread(()->{
                if(epoch!=generation)return;busy=false;reply.done("error","No se pudo verificar la sesión con el servidor.");
            });}
        },"qunbit-biometric-session").start();
    }
    void start(boolean write,Reply reply){
        if(busy)return;
        if(!available()){reply.done("unavailable","Usa tu contraseña. Este dispositivo necesita biometría fuerte configurada.");return;}
        if(write && enrolled()){reply.done("enabled","La biometría ya está activa.");return;}
        if(!write && !enrolled()){reply.done("available","Inicia sesión con tu contraseña para activar la biometría.");return;}
        busy=true;int epoch=++generation;
        if(write){
            String value=token();
            if(value==null){busy=false;reply.done("error","Primero inicia sesión.");return;}
            verify(epoch,value,reply,name->{
                if(name==null || !value.equals(token())){busy=false;reply.done("error","Inicia sesión de nuevo.");return;}
                authenticate(true,epoch,value,name,reply);
            });
        }else authenticate(false,epoch,null,null,reply);
    }
    private void authenticate(boolean write,int epoch,String value,String name,Reply reply){
        try{
            Cipher c=cipher(write);
            prompt=new CancellationSignal();
            new BiometricPrompt.Builder(host).setTitle(write?"Activar la biometría de Qunbit":"Desbloquear Qunbit")
                .setAllowedAuthenticators(BiometricManager.Authenticators.BIOMETRIC_STRONG)
                .setNegativeButton("Cancelar",host.getMainExecutor(),(d,w)->{
                    if(epoch==generation){cancel();reply.done("cancelled","Acceso cancelado.");}
                }).build().authenticate(new BiometricPrompt.CryptoObject(c),prompt,host.getMainExecutor(),new BiometricPrompt.AuthenticationCallback(){
                    @Override public void onAuthenticationError(int code,CharSequence msg){
                        if(epoch!=generation)return;cancel();reply.done("cancelled","No se ha desbloqueado la sesión.");
                    }
                    @Override public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult result){
                        if(epoch!=generation)return;
                        prompt=null;
                        try{
                            Cipher unlocked=result.getCryptoObject().getCipher();
                            if(write){
                                if(!value.equals(token()))throw new IllegalStateException();
                                byte[] blob=unlocked.doFinal(new JSONObject().put("token",value).put("owner",name).toString().getBytes(StandardCharsets.UTF_8));
                                if(!prefs.edit().putString("binding",binding(value)).putString("iv",Base64.encodeToString(unlocked.getIV(),Base64.NO_WRAP))
                                    .putString("ciphertext",Base64.encodeToString(blob,Base64.NO_WRAP)).commit())throw new IllegalStateException();
                                busy=false;reply.done("enabled","Acceso biométrico activado para esta sesión.");
                            }else{
                                JSONObject record=new JSONObject(new String(unlocked.doFinal(Base64.decode(prefs.getString("ciphertext",""),Base64.NO_WRAP)),StandardCharsets.UTF_8));
                                String saved=record.getString("token");
                                if(token()!=null && !saved.equals(token())){forget();reply.done("expired","Ha cambiado la cuenta activa.");return;}
                                verify(epoch,saved,reply,verified->{
                                    if(verified==null || !verified.equals(record.optString("owner"))){forget();reply.done("expired","La sesión ha caducado. Inicia sesión de nuevo.");return;}
                                    if (saved.equals(token())) {
                                        busy=false;
                                        reply.done("unlocked","Sesión verificada.");
                                        return;
                                    }
                                    CookieManager cm=CookieManager.getInstance();
                                    cm.setCookie(origin+"/",COOKIE+"="+saved+"; Path=/; Secure; HttpOnly; SameSite=Lax",ok->{
                                        if(epoch!=generation)return;
                                        busy=false;cm.flush();
                                        reply.done(Boolean.TRUE.equals(ok)?"unlocked":"error",Boolean.TRUE.equals(ok)?"Sesión verificada.":"No se pudo recuperar la sesión.");
                                    });
                                });
                            }
                        }catch(Exception e){forget();reply.done("expired","Vuelve a iniciar sesión para activar la biometría.");}
                    }
                });
        }catch(Exception e){forget();reply.done("expired","Vuelve a iniciar sesión para activar la biometría.");}
    }
}
