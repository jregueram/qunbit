package ch.investai.terminal;

import android.content.ContentResolver;
import android.net.Uri;
import android.util.Base64;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;

final class ResearchExport {
    private static JSONObject request(String origin, String cookie, JSONObject body) throws Exception {
        HttpURLConnection conn = (HttpURLConnection)new URL(origin + "/api/export/json").openConnection();
        try {
            conn.setInstanceFollowRedirects(false);
            conn.setConnectTimeout(15000);
            conn.setReadTimeout(60000);
            conn.setRequestMethod("POST");
            conn.setRequestProperty("Content-Type","application/json");
            conn.setRequestProperty("Origin",origin);
            conn.setRequestProperty("Cookie",cookie);
            conn.setDoOutput(true);
            try (OutputStream out=conn.getOutputStream()) {
                out.write(body.toString().getBytes(StandardCharsets.UTF_8));
            }
            if (conn.getResponseCode()!=200) throw new IOException("Respuesta " + conn.getResponseCode());
            try (InputStream in=conn.getInputStream(); ByteArrayOutputStream data=new ByteArrayOutputStream()) {
                byte[] buf=new byte[8192];
                int n;
                while ((n=in.read(buf))!=-1) {
                    if (data.size()+n>524288) throw new IOException("Respuesta demasiado grande");
                    data.write(buf,0,n);
                }
                return new JSONObject(data.toString("UTF-8"));
            }
        } finally { conn.disconnect(); }
    }

    static void save(String origin, String cookie, String kind, File cache, ContentResolver resolver, Uri target) throws Exception {
        JSONObject start=request(origin,cookie,new JSONObject().put("kind",kind));
        long size=start.getLong("size");
        if (size<=0) throw new IOException("Archivo vacío");
        File temp=File.createTempFile("qunbit-export-", ".json",cache);
        try {
            try (OutputStream file=new BufferedOutputStream(new FileOutputStream(temp))) {
                long offset=0;
                while (offset<size) {
                    JSONObject part=request(origin,cookie,new JSONObject().put("id",start.getString("id")).put("offset",offset));
                    byte[] bytes=Base64.decode(part.getString("data"),Base64.DEFAULT);
                    long next=offset+bytes.length;
                    if(next<=offset || next>size || next!=part.getLong("next")) throw new IOException("Fragmento incompleto");
                    file.write(bytes);
                    offset=next;
                }
            }
            try(InputStream in=new FileInputStream(temp); OutputStream out=resolver.openOutputStream(target,"wt")) {
                if(out==null) throw new IOException("Destino no disponible");
                byte[] buf=new byte[32768]; int n;
                while((n=in.read(buf))!=-1) out.write(buf,0,n);
            }
        } finally { temp.delete(); }
    }
}
