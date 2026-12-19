package android.database.sqlite;

import android.content.ContentValues;
import android.database.Cursor;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;

// Translate the narrow Android database API used by OutboxDatabase to host SQLite.
// Keep transactions on a single connection so rollback, queries and constraints are real.
public class SQLiteDatabase {
    public static final int CONFLICT_IGNORE = 4, CONFLICT_REPLACE = 5;
    private final BufferedReader reader;
    private final PrintWriter writer;
    private boolean successful;
    public boolean failCommit;

    public SQLiteDatabase() {
        try {
            Process process = new ProcessBuilder(System.getProperty("test.python"),
                    System.getProperty("test.bridge"), System.getProperty("test.db"))
                    .redirectError(ProcessBuilder.Redirect.INHERIT).start();
            reader = new BufferedReader(new InputStreamReader(process.getInputStream(), StandardCharsets.UTF_8));
            writer = new PrintWriter(new OutputStreamWriter(process.getOutputStream(), StandardCharsets.UTF_8), true);
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }

    static class Result {
        int changes;
        long lastId;
        List<String[]> rows = new ArrayList<>();
    }

    private static String encode(String s) {
        return s == null ? "-" : Base64.getEncoder().encodeToString(s.getBytes(StandardCharsets.UTF_8));
    }

    private static String decode(String s) {
        return s.equals("-") ? null : new String(Base64.getDecoder().decode(s), StandardCharsets.UTF_8);
    }

    private Result execute(String sql, String... args) {
        StringJoiner line = new StringJoiner("\t").add(encode(sql));
        if (args != null) for (String arg : args) line.add(encode(arg));
        writer.println(line);
        try {
            String[] header = reader.readLine().split("\t", -1);
            if (!header[0].equals("OK")) throw new IllegalStateException(decode(header[1]));
            Result result = new Result();
            result.changes = Integer.parseInt(header[1]);
            result.lastId = Long.parseLong(header[2]);
            for (int i = 0; i < Integer.parseInt(header[3]); i++) {
                String[] fields = reader.readLine().split("\t", -1);
                for (int j = 0; j < fields.length; j++) fields[j] = decode(fields[j]);
                result.rows.add(fields);
            }
            return result;
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }

    public void setForeignKeyConstraintsEnabled(boolean enabled) {}
    public void execSQL(String sql) { execute(sql); }
    public void beginTransaction() { execute("BEGIN IMMEDIATE"); successful = false; }
    public void setTransactionSuccessful() { successful = true; }
    public void endTransaction() {
        if (successful && failCommit) {
            execute("ROLLBACK");
            throw new IllegalStateException("synthetic_commit_failure");
        }
        execute(successful ? "COMMIT" : "ROLLBACK");
    }
    public Cursor query(String table, String[] columns, String where, String[] args,
                        String group, String having, String order) {
        return query(table, columns, where, args, group, having, order, null);
    }
    public Cursor query(String table, String[] columns, String where, String[] args,
                        String group, String having, String order, String limit) {
        if (group != null || having != null) throw new AssertionError("unsupported query");
        String sql = "SELECT " + String.join(",", columns) + " FROM " + table
                + (where == null ? "" : " WHERE " + where)
                + (order == null ? "" : " ORDER BY " + order)
                + (limit == null ? "" : " LIMIT " + limit);
        return new Cursor(execute(sql, args).rows);
    }
    public long insertWithOnConflict(String table, String unused, ContentValues values, int mode) {
        String placeholders = String.join(",", Collections.nCopies(values.size(), "?"));
        String sql = "INSERT OR " + (mode == CONFLICT_IGNORE ? "IGNORE" : "REPLACE") + " INTO "
                + table + "(" + String.join(",", values.keySet()) + ") VALUES (" + placeholders + ")";
        Result result = execute(sql, values.values().stream().map(Object::toString).toArray(String[]::new));
        return result.changes == 0 ? -1L : result.lastId;
    }
    public int update(String table, ContentValues values, String where, String[] args) {
        List<String> assignments = new ArrayList<>(), params = new ArrayList<>();
        values.forEach((key, value) -> {assignments.add(key + "=?"); params.add(value.toString());});
        Collections.addAll(params, args);
        return execute("UPDATE " + table + " SET " + String.join(",", assignments) + " WHERE " + where,
                params.toArray(new String[0])).changes;
    }
    public int delete(String table, String where, String[] args) {
        return execute("DELETE FROM " + table + " WHERE " + where, args).changes;
    }
}
