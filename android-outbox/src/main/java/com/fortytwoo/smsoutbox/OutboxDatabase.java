package com.fortytwoo.smsoutbox;

import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import android.database.sqlite.SQLiteOpenHelper;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;

final class OutboxDatabase extends SQLiteOpenHelper {
    private static final String DATABASE_NAME = "reliable-outbox.db";
    private static final int DATABASE_VERSION = 2;
    private static final String CURSOR_KEY = "last_scanned_sms_id";

    private static final String GENERATION = "configuration_generation";
    private static final String ENDPOINT = "relay_endpoint";
    private static final String SEALED_KEY = "encrypted_api_key";
    private static final String SCAN_SINCE = "scan_since_ms";
    private static final String AUTH_REJECTED =
            "state = 'pending' AND last_error IN ('http_401', 'http_403')";

    static final class State {
        final String generation;
        final String endpoint;
        final String sealedKey;
        final long afterId;
        final long since;

        State(Map<String, String> values) {
            generation = values.getOrDefault(GENERATION, "");
            endpoint = values.get(ENDPOINT);
            sealedKey = values.get(SEALED_KEY);
            afterId = number(values.get(CURSOR_KEY));
            since = generation.isEmpty() ? 0 : number(values.get(SCAN_SINCE));
        }

        boolean canScan() {
            // A legacy zero could be either an explicit replay or a failed first lookup.
            return generation.isEmpty() ? afterId > 0 : afterId >= 0 && since >= 0;
        }

        private static long number(String value) {
            try {
                return Long.parseLong(value);
            } catch (NumberFormatException ignored) {
                return -1;
            }
        }
    }

    static final class PendingItem {
        final long rowId;
        final MessageRecord message;
        final int attempts;

        PendingItem(long rowId, MessageRecord message, int attempts) {
            this.rowId = rowId;
            this.message = message;
            this.attempts = attempts;
        }
    }

    static final class Stats {
        final int pending;
        final int delivered;
        final boolean authorizationFailed;

        Stats(int pending, int delivered, boolean authorizationFailed) {
            this.pending = pending;
            this.delivered = delivered;
            this.authorizationFailed = authorizationFailed;
        }
    }

    OutboxDatabase(Context context) {
        super(context, DATABASE_NAME, null, DATABASE_VERSION);
        setWriteAheadLoggingEnabled(true);
    }

    @Override
    public void onConfigure(SQLiteDatabase db) {
        super.onConfigure(db);
        db.setForeignKeyConstraintsEnabled(true);
    }

    @Override
    public void onCreate(SQLiteDatabase db) {
        db.execSQL("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)");
        db.execSQL(
                "CREATE TABLE outbox ("
                        + "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                        + "sms_id INTEGER NOT NULL UNIQUE,"
                        + "received_at_ms INTEGER NOT NULL,"
                        + "source_received_at TEXT NOT NULL DEFAULT '',"
                        + "sender TEXT NOT NULL,"
                        + "content TEXT NOT NULL,"
                        + "subscription_id INTEGER NOT NULL,"
                        + "sim_info TEXT NOT NULL,"
                        + "state TEXT NOT NULL DEFAULT 'pending',"
                        + "attempts INTEGER NOT NULL DEFAULT 0,"
                        + "next_attempt_at_ms INTEGER NOT NULL DEFAULT 0,"
                        + "last_error TEXT NOT NULL DEFAULT '',"
                        + "created_at_ms INTEGER NOT NULL,"
                        + "delivered_at_ms INTEGER NOT NULL DEFAULT 0"
                        + ")");
        db.execSQL(
                "CREATE INDEX idx_outbox_due "
                        + "ON outbox(state, next_attempt_at_ms, sms_id)");
    }

    @Override
    public void onUpgrade(SQLiteDatabase db, int oldVersion, int newVersion) {
        if (oldVersion != 1 || newVersion != 2) {
            throw new IllegalStateException("Unsupported database upgrade " + oldVersion + " -> " + newVersion);
        }
        // SQLiteOpenHelper wraps the upgrade in one transaction. The original
        // wall time was never saved by v1. Freeze it once in the upgrade zone.
        db.execSQL("ALTER TABLE outbox ADD COLUMN source_received_at TEXT NOT NULL DEFAULT ''");
        // Keep the two fixed rejection codes so a new key can release their
        // backoff. Other v1 errors may contain private exception messages.
        db.execSQL("UPDATE outbox SET source_received_at = COALESCE("
                + "strftime('%Y-%m-%d %H:%M:%S', received_at_ms / 1000, 'unixepoch', 'localtime'),"
                + "CAST(received_at_ms AS TEXT)), last_error = CASE WHEN " + AUTH_REJECTED
                + " THEN last_error ELSE '' END WHERE state = 'pending'");
        db.update("outbox", clearedPayload(), "state = 'delivered'", new String[0]);
    }

    synchronized State state() {
        return readState(getReadableDatabase());
    }

    private static State readState(SQLiteDatabase db) {
        Map<String, String> values = new HashMap<>();
        try (Cursor cursor = db.query("metadata", new String[]{"key", "value"},
                null, null, null, null, null)) {
            while (cursor.moveToNext()) {
                values.put(cursor.getString(0), cursor.getString(1));
            }
        }
        return new State(values);
    }

    synchronized void configure(String endpoint, String sealedKey, Long newCursor, long since) {
        if (newCursor != null && (newCursor < 0 || since < 0)) {
            throw new IllegalArgumentException("invalid_scan_baseline");
        }
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            if (newCursor != null) {
                putMetadata(db, CURSOR_KEY, Long.toString(newCursor));
                putMetadata(db, SCAN_SINCE, Long.toString(since));
            } else {
                State current = readState(db);
                if (!current.canScan()) throw new IllegalStateException("missing_scan_baseline");
                // Preserve progress made while the new key was being sealed.
                putMetadata(db, SCAN_SINCE, Long.toString(current.since));
            }
            putMetadata(db, ENDPOINT, endpoint);
            putMetadata(db, SEALED_KEY, sealedKey);
            putMetadata(db, GENERATION, UUID.randomUUID().toString());
            // Rejection applies to the previous configuration. Keep retry history
            // and leave unrelated network/provider backoff unchanged.
            ContentValues retry = new ContentValues();
            retry.put("next_attempt_at_ms", 0L);
            retry.put("last_error", "");
            db.update("outbox", retry, AUTH_REJECTED, new String[0]);
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    synchronized int enqueueAndAdvance(List<MessageRecord> messages, State expected) {
        return enqueue(messages, expected, true);
    }

    synchronized int enqueueWithoutAdvancingCursor(List<MessageRecord> messages, State expected) {
        return enqueue(messages, expected, false);
    }

    private int enqueue(List<MessageRecord> messages, State expected, boolean advanceCursor) {
        if (messages.isEmpty()) {
            return 0;
        }
        SQLiteDatabase db = getWritableDatabase();
        int inserted = 0;
        db.beginTransaction();
        try {
            State current = readState(db);
            if (!current.generation.equals(expected.generation)) {
                return 0;
            }
            if (advanceCursor && (!current.canScan() || current.afterId != expected.afterId
                    || current.since != expected.since)) {
                return 0;
            }
            long maxId = current.afterId;
            long now = System.currentTimeMillis();
            for (MessageRecord message : messages) {
                ContentValues values = new ContentValues();
                values.put("sms_id", message.smsId);
                values.put("received_at_ms", message.receivedAtMillis);
                values.put("source_received_at", message.sourceReceivedAt);
                values.put("sender", message.sender);
                values.put("content", message.content);
                values.put("subscription_id", message.subscriptionId);
                values.put("sim_info", message.simInfo);
                values.put("state", "pending");
                values.put("attempts", 0);
                values.put("next_attempt_at_ms", 0);
                values.put("last_error", "");
                values.put("created_at_ms", now);
                long row = db.insertWithOnConflict(
                        "outbox", null, values, SQLiteDatabase.CONFLICT_IGNORE);
                if (row != -1L) {
                    inserted++;
                } else if (!alreadyQueued(db, message.smsId)) {
                    // IGNORE can suppress constraints other than the unique
                    // SMS id. Only an actual duplicate can advance the cursor.
                    throw new IllegalStateException("outbox_write_failed");
                }
                maxId = Math.max(maxId, message.smsId);
            }
            if (advanceCursor) {
                putMetadata(db, CURSOR_KEY, Long.toString(maxId));
            }
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
        return inserted;
    }

    private static boolean alreadyQueued(SQLiteDatabase db, long smsId) {
        try (Cursor cursor = db.query("outbox", new String[]{"id"}, "sms_id = ?",
                new String[]{Long.toString(smsId)}, null, null, null)) {
            return cursor.moveToFirst();
        }
    }

    synchronized List<PendingItem> due(long nowMillis, int limit, String generation) {
        List<PendingItem> result = new ArrayList<>();
        SQLiteDatabase db = getReadableDatabase();
        try (Cursor cursor = db.query(
                "outbox",
                new String[]{
                        "id", "sms_id", "received_at_ms", "sender", "content",
                        "subscription_id", "sim_info", "attempts", "source_received_at"
                },
                "state = 'pending' AND next_attempt_at_ms <= ? "
                        + "AND COALESCE((SELECT value FROM metadata WHERE key = ?), '') = ?",
                new String[]{Long.toString(nowMillis), GENERATION, generation},
                null,
                null,
                // Live broadcasts use negative durable IDs. Preserve their
                // priority over history scans, in arrival order within each.
                "CASE WHEN sms_id < 0 THEN 0 ELSE 1 END, id ASC",
                Integer.toString(Math.max(1, limit)))) {
            while (cursor.moveToNext()) {
                MessageRecord message = new MessageRecord(
                        cursor.getLong(1),
                        cursor.getLong(2),
                        cursor.getString(3),
                        cursor.getString(4),
                        cursor.getInt(5),
                        cursor.getString(6),
                        cursor.getString(8));
                result.add(new PendingItem(cursor.getLong(0), message, cursor.getInt(7)));
            }
        }
        return result;
    }

    private static ContentValues clearedPayload() {
        // Retain only the queue identity and counters needed for dedup and
        // status after ACK. The delivery client never reads these rows again.
        ContentValues values = new ContentValues();
        values.put("sender", "");
        values.put("content", "");
        values.put("subscription_id", -1);
        values.put("sim_info", "");
        values.put("source_received_at", "");
        values.put("received_at_ms", 0);
        values.put("last_error", "");
        return values;
    }

    synchronized void markDelivered(long rowId, long nowMillis) {
        ContentValues values = clearedPayload();
        values.put("state", "delivered");
        values.put("delivered_at_ms", nowMillis);
        getWritableDatabase().update("outbox", values, "id = ? AND state = 'pending'",
                new String[]{Long.toString(rowId)});
    }

    synchronized boolean markFailed(long rowId, int attempts, long nextAttemptAt,
                                    String error, String generation) {
        ContentValues values = new ContentValues();
        values.put("attempts", attempts);
        values.put("next_attempt_at_ms", nextAttemptAt);
        values.put("last_error", safeError(error));
        return getWritableDatabase().update("outbox", values,
                "id = ? AND state = 'pending' "
                        + "AND COALESCE((SELECT value FROM metadata WHERE key = ?), '') = ?",
                new String[]{Long.toString(rowId), GENERATION, generation}) == 1;
    }

    synchronized void pruneDelivered(long olderThanMillis) {
        getWritableDatabase().delete(
                "outbox",
                "state = 'delivered' AND delivered_at_ms > 0 AND delivered_at_ms < ?",
                new String[]{Long.toString(olderThanMillis)});
    }

    synchronized Stats stats() {
        try (Cursor cursor = getReadableDatabase().query(
                "outbox", new String[]{
                        "COUNT(CASE WHEN state = 'pending' THEN 1 END)",
                        "COUNT(CASE WHEN state = 'delivered' THEN 1 END)",
                        "COUNT(CASE WHEN " + AUTH_REJECTED + " THEN 1 END)"
                }, null,
                null, null, null, null)) {
            if (!cursor.moveToFirst()) throw new IllegalStateException("queue_status_unavailable");
            return new Stats(cursor.getInt(0), cursor.getInt(1), cursor.getInt(2) != 0);
        }
    }

    private static void putMetadata(SQLiteDatabase db, String key, String value) {
        ContentValues values = new ContentValues();
        values.put("key", key);
        values.put("value", value);
        if (db.insertWithOnConflict("metadata", null, values, SQLiteDatabase.CONFLICT_REPLACE) == -1) {
            throw new IllegalStateException("metadata_write_failed");
        }
    }

    private static String safeError(String error) {
        if (error == null) {
            return "unknown";
        }
        String normalized = error.replace('\n', ' ').replace('\r', ' ');
        return normalized.substring(0, Math.min(512, normalized.length()));
    }
}
