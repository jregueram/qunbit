package ch.investai.terminal;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Network;
import android.os.Build;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.DigestOutputStream;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Locale;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

final class UpdateRelease {
    final int code;
    final String name;
    private final long size;
    private final String hash;

    private UpdateRelease(int code, String name, long size, String hash) {
        this.code = code;
        this.name = name;
        this.size = size;
        this.hash = hash;
    }

    private static long version(PackageInfo info) {
        return Build.VERSION.SDK_INT >= 28 ? info.getLongVersionCode() : info.versionCode;
    }

    private static long read(Network network, String path, OutputStream out, long limit) throws IOException {
        URL url = new URL(ServiceConfig.ORIGIN + path);
        HttpsURLConnection http = (HttpsURLConnection) (network == null
                ? url.openConnection() : network.openConnection(url));
        http.setInstanceFollowRedirects(false);
        http.setUseCaches(false);
        http.setConnectTimeout(12000);
        http.setReadTimeout(60000); // Render Free can take time to wake up.
        try {
            if (http.getResponseCode() != 200 || http.getContentLengthLong() > limit)
                throw new IOException("Respuesta de actualización no válida");
            try (InputStream input = http.getInputStream()) {
                byte[] buffer = new byte[8192];
                long total = 0;
                int n;
                while ((n = input.read(buffer)) != -1) {
                    if (Thread.currentThread().isInterrupted() || (total += n) > limit)
                        throw new IOException("Descarga interrumpida");
                    out.write(buffer, 0, n);
                }
                return total;
            }
        } finally {
            http.disconnect();
        }
    }

    static UpdateRelease latest(Context ctx, Network network) throws Exception {
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        read(network, "/android/latest.json", body, 8192);
        JSONObject data = new JSONObject(new String(body.toByteArray(), StandardCharsets.UTF_8));
        long code = data.getLong("versionCode");
        long size = data.getLong("size");
        String name = data.getString("versionName");
        String sha = data.getString("sha256").toLowerCase(Locale.ROOT);
        if (code < 1 || code > Integer.MAX_VALUE || size < 1 || size > 64L * 1024 * 1024
                || !name.matches("[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}") || !sha.matches("[0-9a-f]{64}"))
            throw new IOException("Ficha de versión incorrecta");
        return code > version(ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0))
                ? new UpdateRelease((int)code, name, size, sha) : null;
    }

    private static Signature[] signers(PackageInfo info) {
        return Build.VERSION.SDK_INT >= 28
                ? (info.signingInfo == null ? null : info.signingInfo.getApkContentsSigners()) : info.signatures;
    }

    File download(Context ctx) throws Exception {
        File directory = new File(ctx.getCacheDir(), "updates");
        if (!directory.isDirectory() && !directory.mkdirs() && !directory.isDirectory())
            throw new IOException("Almacenamiento no disponible");
        File part = File.createTempFile("download-", ".apk", directory);
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            try (DigestOutputStream out = new DigestOutputStream(new FileOutputStream(part), digest)) {
                if (read(null, "/android/qunbit-" + code + ".apk", out, size) != size)
                    throw new IOException("La descarga está incompleta");
            }
            StringBuilder actualHash = new StringBuilder(64);
            for (byte b : digest.digest()) actualHash.append(String.format(Locale.ROOT, "%02x", b & 255));
            if (!hash.contentEquals(actualHash)) throw new IOException("La huella del APK no coincide");
            PackageManager pm = ctx.getPackageManager();
            int flags = Build.VERSION.SDK_INT >= 28 ? PackageManager.GET_SIGNING_CERTIFICATES : PackageManager.GET_SIGNATURES;
            PackageInfo incoming = pm.getPackageArchiveInfo(part.getAbsolutePath(), flags);
            PackageInfo current = pm.getPackageInfo(ctx.getPackageName(), flags);
            if (incoming == null || !ctx.getPackageName().equals(incoming.packageName)
                    || version(incoming) != code || version(current) >= code || !name.equals(incoming.versionName))
                throw new IOException("Paquete de actualización incompatible");
            Signature[] own = signers(current), other = signers(incoming);
            if (own == null || other == null || own.length == 0 || own.length != other.length
                    || !new HashSet<>(Arrays.asList(own)).equals(new HashSet<>(Arrays.asList(other))))
                throw new IOException("La firma no corresponde a Qunbit");
            File result = new File(directory, "qunbit-" + code + ".apk");
            Files.move(part.toPath(), result.toPath(), StandardCopyOption.REPLACE_EXISTING);
            return result;
        } finally {
            part.delete();
        }
    }
}
