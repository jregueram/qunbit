package ch.investai.terminal;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.provider.OpenableColumns;
import java.io.File;
import java.io.FileNotFoundException;
import java.util.ArrayList;

/** Allows the Android installer to read just the verified APK named in its temporary URI grant. */
public final class UpdateFile extends ContentProvider {
    static final String AUTHORITY = "ch.investai.terminal.updates";

    @Override public boolean onCreate() { return true; }

    private File file(Uri uri) {
        String path = uri.getEncodedPath();
        if (!AUTHORITY.equals(uri.getAuthority()) || path == null || !path.matches("/qunbit-[1-9][0-9]{0,9}\\.apk"))
            throw new IllegalArgumentException("APK desconocido");
        return new File(new File(getContext().getCacheDir(), "updates"), path.substring(1));
    }

    @Override public String getType(Uri uri) {
        file(uri);
        return "application/vnd.android.package-archive";
    }

    @Override public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        if (!"r".equals(mode)) throw new FileNotFoundException("Solo lectura");
        return ParcelFileDescriptor.open(file(uri), ParcelFileDescriptor.MODE_READ_ONLY);
    }

    @Override public Cursor query(Uri uri, String[] projection, String sel, String[] args, String order) {
        File apk = file(uri);
        if (projection == null) projection = new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE};
        ArrayList<String> columns = new ArrayList<>();
        ArrayList<Object> values = new ArrayList<>();
        for (String column : projection) {
            if (OpenableColumns.DISPLAY_NAME.equals(column)) {
                columns.add(column);
                values.add(apk.getName());
            } else if (OpenableColumns.SIZE.equals(column)) {
                columns.add(column);
                values.add(apk.length());
            }
        }
        MatrixCursor cursor = new MatrixCursor(columns.toArray(new String[0]), 1);
        if (apk.isFile()) cursor.addRow(values);
        return cursor;
    }

    @Override public Uri insert(Uri uri, ContentValues values) { throw new UnsupportedOperationException(); }
    @Override public int delete(Uri uri, String sel, String[] args) { throw new UnsupportedOperationException(); }
    @Override public int update(Uri uri, ContentValues val, String sel, String[] args) { throw new UnsupportedOperationException(); }
}
