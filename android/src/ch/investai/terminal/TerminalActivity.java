package ch.investai.terminal;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.content.pm.PackageManager;
import android.provider.DocumentsContract;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.webkit.*;
import android.widget.*;
import java.io.ByteArrayInputStream;
import java.net.URI;
import java.util.Locale;
import java.io.InputStream;
import java.util.Collections;
import java.nio.charset.StandardCharsets;

public final class TerminalActivity extends Activity {
    private static final boolean PREVIEW = ServiceConfig.ORIGIN.isEmpty();
    private static final String origin = PREVIEW ? "https://appassets.androidplatform.net" : ServiceConfig.ORIGIN;
    private static final int PAPER = Color.rgb(242,240,232), INK = Color.rgb(23,43,41);
    private WebView terminal;
    private DeviceQwen deviceQwen;
    private boolean qwenPage(String url){
        if(PREVIEW || url==null)return false;
        Uri uri=Uri.parse(url);String path=uri.getPath();
        return sameServer(uri) && ("/".equals(path) || "/index.html".equals(path));
    }

    private static final int PICK_PHOTO = 17;
    private ValueCallback<Uri[]> pendingPhoto;
    private AppUpdates updates;
    private static final int SAVE_EXPORT = 18;
    private String exportKind;
    private boolean exportBusy;
    private static final int SAVE_PERSONAL = 19;
    private boolean pendingStatement, personalSavePending;

    private boolean financePage(WebView web) {
        if (web != terminal || web == null || web.getUrl() == null) return false;
        Uri page = Uri.parse(web.getUrl());
        return sameServer(page) && ("/".equals(page.getPath()) || "/index.html".equals(page.getPath()))
                && "mas".equals(page.getFragment());
    }


    private void finishPhoto(Uri chosen) {
        ValueCallback<Uri[]> callback = pendingPhoto;
        pendingPhoto = null;
        if (callback != null) callback.onReceiveValue(chosen == null ? null : new Uri[]{chosen});
    }

    private boolean communityPage(WebView web) {
        if (web != terminal || web == null || web.getUrl() == null) return false;
        Uri page = Uri.parse(web.getUrl());
        return sameServer(page) && "/community.html".equals(page.getPath());
    }

    private void enablePhotoPicker() {
        terminal.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onJsPrompt(WebView web,String url,String message,String value,JsPromptResult result){
                if(!message.startsWith("qunbit-device-qwen:"))return super.onJsPrompt(web,url,message,value,result);
                result.confirm("");
                if(terminal!=web || !qwenPage(url) || !qwenPage(web.getUrl()) || value==null || value.length()>12000)return true;
                String method=message.substring("qunbit-device-qwen:".length());
                if(deviceQwen==null)deviceQwen=new DeviceQwen(TerminalActivity.this);
                DeviceQwen.Reply reply=(id,state,text)->runOnUiThread(()->{
                    if(terminal!=web || !qwenPage(web.getUrl()))return;
                    org.json.JSONObject event=new org.json.JSONObject();
                    try{event.put("id",id);if(id.isEmpty() && state.equals("ready")){event.put("deviceId",deviceQwen.installationId());event.put("deviceName",android.os.Build.BRAND+" "+android.os.Build.MODEL);}event.put("status",state);event.put("text",text);}
                    catch(org.json.JSONException impossible){return;}
                    web.evaluateJavascript("window.dispatchEvent(new CustomEvent('qunbit-local-qwen',{detail:"+event.toString()+"}))",null);
                });
                if("install".equals(method)){
                    new android.app.AlertDialog.Builder(TerminalActivity.this).setTitle("Instalar Qwen en esta tablet")
                        .setMessage("Descarga de 491 MB de Qwen2.5 0.5B (licencia Apache 2.0). Después podrás generar respuestas en el dispositivo.")
                        .setPositiveButton("Descargar",(dialog,which)->deviceQwen.command(method,value,reply))
                        .setNegativeButton("Cancelar",(dialog,which)->deviceQwen.command("status","",reply)).show();
                }else deviceQwen.command(method,value,reply);
                return true;
            }
            @Override public boolean onShowFileChooser(WebView web, ValueCallback<Uri[]> result,
                                                       FileChooserParams params) {
                boolean statement = financePage(web);
                if ((!communityPage(web) && !statement) || pendingPhoto != null ||
                    params.getMode() != FileChooserParams.MODE_OPEN) {
                    result.onReceiveValue(null);
                    return true;
                }
                pendingPhoto = result;
                pendingStatement = statement;
                Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT);
                pick.addCategory(Intent.CATEGORY_OPENABLE);
                if (statement) {
                    pick.setType("*/*");
                } else {
                pick.setType("image/*");
                pick.putExtra(Intent.EXTRA_MIME_TYPES, new String[]{"image/jpeg", "image/png", "image/webp"});
                }
                try {
                    startActivityForResult(pick, PICK_PHOTO);
                } catch (android.content.ActivityNotFoundException e) {
                    finishPhoto(null);
                    Toast.makeText(TerminalActivity.this, "Selector de fotos no disponible.", Toast.LENGTH_SHORT).show();
                }
                return true;
            }
        });
    }

    @Override protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (updates != null && updates.afterSettings(requestCode)) return;
        if (requestCode == SAVE_PERSONAL) {
            boolean pending = personalSavePending;
            personalSavePending = false;
            Uri target = data == null ? null : data.getData();
            if (!pending || resultCode != RESULT_OK || target == null || !"content".equals(target.getScheme()) || !financePage(terminal)) return;
            terminal.evaluateJavascript("window.PersonalFinance.takeExport()", result -> {
                try {
                    Object value = new org.json.JSONTokener(result).nextValue();
                    if (!(value instanceof String)) throw new IllegalStateException();
                    byte[] content = ((String)value).getBytes(StandardCharsets.UTF_8);
                    if (content.length == 0 || content.length > 4 * 1024 * 1024) throw new IllegalStateException();
                    new Thread(() -> {
                        boolean ok = false;
                        try (java.io.OutputStream out = getContentResolver().openOutputStream(target,"wt")) {
                            if (out != null) { out.write(content); ok = true; }
                        } catch (Exception ignored) {}
                        final boolean saved = ok;
                        runOnUiThread(() -> Toast.makeText(this,saved ? "Archivo guardado" : "No se pudo guardar",Toast.LENGTH_SHORT).show());
                    },"finanzas-export").start();
                } catch (Exception e) { Toast.makeText(this,"No se pudo recuperar el informe",Toast.LENGTH_SHORT).show(); }
            });
            return;
        }
        if (requestCode == SAVE_EXPORT) {
            String kind=exportKind;
            exportKind=null;
            Uri target=data==null ? null : data.getData();
            if(resultCode!=RESULT_OK || target==null || !"content".equals(target.getScheme()) || kind==null) return;
            String cookie=CookieManager.getInstance().getCookie(origin);
            if(cookie==null) return;
            exportBusy=true;
            new Thread(() -> {
                boolean success=false;
                try {
                    ResearchExport.save(origin,cookie,kind,getCacheDir(),getContentResolver(),target);
                    success=true;
                } catch(Exception ignored) { }
                final boolean saved=success;
                runOnUiThread(() -> {
                    exportBusy=false;
                    Toast.makeText(this,saved ? "Archivo JSON guardado" : "No se pudo guardar. Comprueba la conexión y vuelve a intentarlo.",Toast.LENGTH_LONG).show();
                });
            },"qunbit-export").start();
            return;
        }
        if (requestCode != PICK_PHOTO) return;
        Uri photo = null;
        if (resultCode == RESULT_OK && data != null && (pendingStatement ? financePage(terminal) : communityPage(terminal))) {
            Uri uri = data.getData();
            try {
                if (uri != null && "content".equals(uri.getScheme()) && DocumentsContract.isDocumentUri(this, uri) &&
                    (data.getFlags() & Intent.FLAG_GRANT_READ_URI_PERMISSION) != 0 &&
                    checkUriPermission(uri, android.os.Process.myPid(), android.os.Process.myUid(),
                                       Intent.FLAG_GRANT_READ_URI_PERMISSION) == PackageManager.PERMISSION_GRANTED) {
                    String type = getContentResolver().getType(uri);
                    if (pendingStatement || "image/jpeg".equals(type) || "image/png".equals(type) || "image/webp".equals(type)) photo = uri;
                }
            } catch (RuntimeException ignored) {
                // Un proveedor puede retirar su documento mientras se cierra el selector.
            }
        }
        pendingStatement=false;
        finishPhoto(photo);
    }

    @Override protected void onPause() {
        if (updates != null) updates.pause();
        super.onPause();
        CookieManager.getInstance().flush();
    }

    @Override protected void onDestroy() {
        if (updates != null) updates.close();
        finishPhoto(null);
        super.onDestroy();
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setFlags(WindowManager.LayoutParams.FLAG_SECURE, WindowManager.LayoutParams.FLAG_SECURE);
        connect();
        if (!PREVIEW && ServiceConfig.DEVICE_TOKEN.isEmpty()) {
            updates = new AppUpdates(this, state);
            updates.start();
        }
    }
    @Override protected void onResume() {
        super.onResume();
        if (updates != null) updates.resume();
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (updates != null && UpdateJob.OPEN.equals(intent.getAction())) updates.fromNotice();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        if (updates != null) updates.save(state);
    }
    private int dp(int value) { return Math.round(value * getResources().getDisplayMetrics().density); }
    private static String validated(String input) throws Exception {
        URI u = new URI(input.trim()).parseServerAuthority();
        if(!"https".equalsIgnoreCase(u.getScheme()) || u.getHost()==null || u.getUserInfo()!=null ||
            u.getRawQuery()!=null || u.getRawFragment()!=null || (!u.getRawPath().isEmpty() && !"/".equals(u.getRawPath())) ||
            u.getPort()==0 || u.getPort()>65535 || u.getHost().endsWith(".")) {
            throw new IllegalArgumentException();
        }
        return "https://"+u.getHost().toLowerCase(Locale.ROOT)+(u.getPort()==-1 || u.getPort()==443 ? "" : ":"+u.getPort());
    }
    private boolean sameServer(Uri uri) {
        try {
            return uri.getHost()!=null && uri.getUserInfo()==null &&
                origin.equals(validated(uri.getScheme()+"://"+uri.getEncodedAuthority()));
        } catch(Exception e) { return false; }
    }
    private boolean officialNews(Uri uri) {
        String host=uri.getHost();
        return "https".equals(uri.getScheme()) && uri.getUserInfo()==null &&
            (uri.getPort()==-1 || uri.getPort()==443) && host!=null &&
            (host.equals("ecb.europa.eu") || host.endsWith(".ecb.europa.eu") ||
             java.util.Arrays.asList("www.sec.gov","data.sec.gov","www.newyorkfed.org","markets.newyorkfed.org",
                "www.federalreserve.gov","www.snb.ch","docs.coinmetrics.io","community-api.coinmetrics.io",
                "docs.kraken.com","arxiv.org","quantum.cloud.ibm.com").contains(host) ||
             (("www.bbc.co.uk".equals(host) || "www.bbc.com".equals(host)) &&
              uri.getPath()!=null && (uri.getPath().startsWith("/news/") || uri.getPath().startsWith("/mundo/"))));
    }
    private void browse(Uri uri) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW,uri).addCategory(Intent.CATEGORY_BROWSABLE));
        } catch(android.content.ActivityNotFoundException e) {
            Toast.makeText(this,"Instala un navegador para abrir esta página.",Toast.LENGTH_LONG).show();
        }
    }
    private TextView label(String value,int sp) {
        TextView text=new TextView(this); text.setText(value); text.setTextColor(PAPER); text.setTextSize(sp); return text;
    }
    private void disposeWebView() {
        if(terminal!=null) {
            finishPhoto(null);
            terminal.stopLoading(); terminal.setWebViewClient(new WebViewClient());
            terminal.destroy(); terminal=null;
        }
    }
    private void status(String heading, String detail, boolean retry) {
        FrameLayout surface=new FrameLayout(this); surface.setBackgroundColor(INK); surface.setFitsSystemWindows(true);
        setContentView(surface); disposeWebView();
        ScrollView scroll=new ScrollView(this);
        FrameLayout.LayoutParams panel=new FrameLayout.LayoutParams(Math.min(getResources().getDisplayMetrics().widthPixels,dp(500)), -2, Gravity.CENTER);
        surface.addView(scroll,panel);
        LinearLayout form=new LinearLayout(this); form.setOrientation(LinearLayout.VERTICAL); form.setPadding(dp(24),dp(20),dp(24),dp(20)); scroll.addView(form);
        ImageView mark=new ImageView(this); mark.setImageResource(getResources().getIdentifier("qunbit","drawable",getPackageName())); mark.setContentDescription("Qunbit"); form.addView(mark,dp(64),dp(64));
        TextView title=label(heading,30); title.setPadding(0,dp(20),0,dp(8)); form.addView(title);
        form.addView(label(detail,16));
        if(retry){ Button reconnect=new Button(this); reconnect.setText("Reconectar"); form.addView(reconnect); reconnect.setOnClickListener(v -> connect()); }
    }
    private static WebResourceResponse inMemory(int code, String mime, String body) {
        return new WebResourceResponse(mime,"utf-8",code,code==200 ? "OK" : "Unavailable",Collections.singletonMap("Cache-Control","no-store"),new ByteArrayInputStream(body.getBytes(StandardCharsets.UTF_8)));
    }
    private WebResourceResponse preview(WebResourceRequest request) {
        String path=request.getUrl().getPath();
        if (!"GET".equals(request.getMethod())) return inMemory(503,"application/json","{}");
        if ("/api/config".equals(path)) return inMemory(200,"application/json","{\"registration_available\":false,\"service_pending\":true}");
        if ("/api/me".equals(path)) return inMemory(401,"application/json","{}");
        String asset=path==null || path.isEmpty() || "/".equals(path) ? "index.html" : path.substring(1);
        String mime;
        switch(asset){
            case "index.html": case "community.html": mime="text/html"; break;
            case "qwen-peer.js": case "app.js": case "personal.js": case "views.js": case "markets.js": case "community.js": mime="application/javascript"; break;
            case "style.css": case "personal.css": case "community.css": mime="text/css"; break;
            case "qunbit-icon.png": mime="image/png"; break;
            case "qunbit-logo.svg": case "qunbit-logo-inverse.svg": case "qunbit-symbol.svg": mime="image/svg+xml"; break;
            case "instrument.woff2": case "plex.woff2": mime="font/woff2"; break;
            default: return inMemory(404,"text/plain","");
        }
        try{
            InputStream raw=getAssets().open("terminal/"+asset);
            return new WebResourceResponse(mime,null,200,"OK",Collections.singletonMap("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self'; frame-src 'none'; form-action 'self'; object-src 'none'; base-uri 'none'"),raw);
        }catch(java.io.IOException e){return inMemory(404,"text/plain","");}
    }
    private void connect() {
        FrameLayout surface=new FrameLayout(this); surface.setFitsSystemWindows(true); surface.setBackgroundColor(INK); setContentView(surface); disposeWebView();
        terminal=new WebView(this); surface.addView(terminal); terminal.setBackgroundColor(INK);
        terminal.setImportantForAutofill(WebView.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
        WebSettings web=terminal.getSettings();
        web.setJavaScriptEnabled(true); web.setAllowFileAccess(false); web.setAllowContentAccess(false); web.setDomStorageEnabled(false);
        web.setUserAgentString(web.getUserAgentString()+" QunbitExport/1 QunbitFinance/1");
        web.setCacheMode(WebSettings.LOAD_NO_CACHE); web.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        CookieManager.getInstance().setAcceptCookie(true); CookieManager.getInstance().setAcceptThirdPartyCookies(terminal,false);
        enablePhotoPicker();
        terminal.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView w,WebResourceRequest req) {
                Uri u=req.getUrl();
                if(!sameServer(u)) {
                    if(!PREVIEW && req.isForMainFrame() && req.hasGesture() && officialNews(u)) browse(u);
                    return true;
                }
                if ("/banca/enlazar".equals(u.getPath())) {
                    if (!PREVIEW && req.isForMainFrame() && req.hasGesture()) browse(Uri.parse(origin+"/#finanzas"));
                    return true;
                }
                if ("/guardar-finanzas".equals(u.getPath()) || "/imprimir-finanzas".equals(u.getPath())) {
                    if (PREVIEW || !req.isForMainFrame() || !req.hasGesture() || !financePage(w)) return true;
                    if ("/imprimir-finanzas".equals(u.getPath())) {
                        android.print.PrintManager printer = (android.print.PrintManager)getSystemService(PRINT_SERVICE);
                        if (printer != null) printer.print("Informe financiero Qunbit",w.createPrintDocumentAdapter("Informe financiero Qunbit"),null);
                        return true;
                    }
                    String ext = u.getQueryParameter("formato");
                    if (personalSavePending || !("json".equals(ext) || "csv".equals(ext))) return true;
                    Intent pick = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                        .setType("csv".equals(ext) ? "text/csv" : "application/json").putExtra(Intent.EXTRA_TITLE,"qunbit-personal."+ext);
                    personalSavePending=true;
                    try { startActivityForResult(pick,SAVE_PERSONAL); }
                    catch (android.content.ActivityNotFoundException e) { personalSavePending=false; }
                    return true;
                }
                if("/guardar-json".equals(u.getPath())) {
                    String kind=u.getQueryParameter("kind");
                    if(!PREVIEW && req.isForMainFrame() && req.hasGesture() && !exportBusy && exportKind==null &&
                       ("operations".equals(kind)||"learning".equals(kind))) {
                        exportKind=kind;
                        Intent pick=new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                            .setType("application/json").putExtra(Intent.EXTRA_TITLE,"operations".equals(kind)?"operaciones_qunbit.json":"autoaprendizaje_qunbit.json");
                        try { startActivityForResult(pick,SAVE_EXPORT); }
                        catch(android.content.ActivityNotFoundException e) { exportKind=null; Toast.makeText(TerminalActivity.this,"Selector de archivos no disponible",Toast.LENGTH_SHORT).show(); }
                    }
                    return true;
                }
                if(!PREVIEW && req.isForMainFrame() && "/auth/google/start".equals(u.getPath())) {
                    String remember=u.getQueryParameter("remember");
                    browse(Uri.parse(origin+"/auth/google/start"+("1".equals(remember)?"?remember=1":"?remember=0")));
                    return true;
                }
                return false;
            }
            @Override public void onPageFinished(WebView web,String url){
                if(web==terminal && qwenPage(url))web.evaluateJavascript(
                    "if(!window.QunbitLocalQwen){window.QunbitLocalQwen=Object.freeze({status:()=>prompt('qunbit-device-qwen:status',''),install:()=>prompt('qunbit-device-qwen:install',''),ask:x=>prompt('qunbit-device-qwen:ask',x),peer:x=>prompt('qunbit-device-qwen:peer',x)});window.dispatchEvent(new Event('qunbit-local-ready'));}",null);
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView w,WebResourceRequest req) {
                if(sameServer(req.getUrl())) return PREVIEW ? preview(req) : null;
                return new WebResourceResponse("text/plain","utf-8",403,"Forbidden",null,new ByteArrayInputStream(new byte[0]));
            }
            @Override public void onReceivedError(WebView w,WebResourceRequest req,WebResourceError err) {
                if(req.isForMainFrame()) w.post(() -> {if(terminal==w) status("Servidor inaccesible","Comprueba la conexión a Internet y vuelve a intentarlo.",true);});
            }
            @Override public void onReceivedSslError(WebView w,SslErrorHandler h,android.net.http.SslError e) {
                h.cancel(); w.post(() -> {if(terminal==w) status("Conexión no segura","El servidor no ha presentado un certificado TLS válido.",true);});
            }
        });
        final WebView current=terminal;
        if(ServiceConfig.DEVICE_TOKEN.isEmpty()) {
            current.loadUrl(origin+"/");
        } else {
            CookieManager.getInstance().setCookie(origin+"/","__Host-qunbit-device="+ServiceConfig.DEVICE_TOKEN+
                "; Path=/; Secure; HttpOnly; SameSite=Strict", ok -> {
                if(terminal!=current)return;
                if(Boolean.TRUE.equals(ok))current.loadUrl(origin+"/");
                else status("Acceso al dispositivo","El terminal no pudo iniciar su sesión privada.",true);
            });
        }
    }

}
