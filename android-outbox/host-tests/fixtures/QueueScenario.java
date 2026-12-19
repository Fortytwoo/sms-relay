package com.fortytwoo.smsoutbox;

import android.content.ContentResolver;
import android.content.Context;
import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import android.net.Uri;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.TimeZone;

public final class QueueScenario {
    private static final long RECEIVED = 1704067200123L;

    private static MessageRecord message(long id) {
        return new MessageRecord(id, RECEIVED, "sender", "synthetic", 3, "sim");
    }

    private static void check(boolean condition, String detail) {
        if (!condition) throw new AssertionError(detail);
    }

    private static void verifyTombstone(SQLiteDatabase sql) {
        try (Cursor rows = sql.query("outbox", new String[]{"COUNT(*)"},
                "state = 'delivered' AND sender = '' AND content = '' AND sim_info = '' "
                        + "AND subscription_id = -1 AND last_error = '' AND source_received_at = ''",
                null, null, null, null)) {
            check(rows.moveToFirst() && rows.getInt(0) == 1, "ACK retained a payload");
        }
    }

    private static void beforeRetry(OutboxDatabase db) {
        TimeZone.setDefault(TimeZone.getTimeZone("GMT+08:00"));
        db.configure("https://test.invalid", "sealed", 40L, 0);
        check(db.enqueueAndAdvance(Collections.singletonList(message(41)), db.state()) == 1, "enqueue");
        OutboxDatabase.PendingItem item = db.due(0, 1, db.state().generation).get(0);
        check(item.message.sourceReceivedAt.equals("2024-01-01 08:00:00"), "local wall time");
        check(db.markFailed(item.rowId, 3, 5000, "http_503", db.state().generation), "retry not saved");
    }

    private static void afterRestart(OutboxDatabase db) {
        TimeZone.setDefault(TimeZone.getTimeZone("GMT-04:00"));
        db.configure("https://new.invalid", "new-key", 40L, 0);
        check(db.enqueueAndAdvance(Collections.singletonList(message(41)), db.state()) == 0, "duplicate");
        OutboxDatabase.State current = db.state();
        check(current.afterId == 41 && db.due(4999, 1, current.generation).isEmpty(), "backoff lost");
        OutboxDatabase.PendingItem item = db.due(5000, 1, current.generation).get(0);
        check(item.attempts == 3 && item.message.sourceReceivedAt.equals("2024-01-01 08:00:00"),
                "retry regenerated the timestamp");
        check(!db.markFailed(item.rowId, 4, 8000, "http_401", "retired-generation"),
                "old credential failure overwrote retry state");
        check(!db.stats().authorizationFailed && db.due(5000, 1, current.generation).size() == 1,
                "stale response delayed a retry");
        db.markDelivered(item.rowId, 6000);
        check(!db.markFailed(item.rowId, 4, 8000, "late_failure", current.generation), "ACK overwritten");
        verifyTombstone(db.getReadableDatabase());
        db.configure("https://new.invalid", "another-key", 40L, 0);
        check(db.enqueueAndAdvance(Collections.singletonList(message(41)), db.state()) == 0,
                "acknowledged SMS re-enqueued");
        check(db.stats().pending == 0 && db.stats().delivered == 1, "late failure or replay changed ACK");
        db.pruneDelivered(6001);
        check(db.stats().delivered == 0, "retention expiry");
    }

    private static void upgrade(OutboxDatabase db) {
        SQLiteDatabase sql = db.getWritableDatabase();
        // Recreate the v1 schema in the disposable host database.
        sql.execSQL("DROP TABLE outbox");
        sql.execSQL("CREATE TABLE outbox (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                + "sms_id INTEGER NOT NULL UNIQUE, received_at_ms INTEGER NOT NULL,"
                + "sender TEXT NOT NULL, content TEXT NOT NULL, subscription_id INTEGER NOT NULL,"
                + "sim_info TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',"
                + "attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at_ms INTEGER NOT NULL DEFAULT 0,"
                + "last_error TEXT NOT NULL DEFAULT '', created_at_ms INTEGER NOT NULL,"
                + "delivered_at_ms INTEGER NOT NULL DEFAULT 0)");
        sql.execSQL("CREATE INDEX idx_outbox_due ON outbox(state,next_attempt_at_ms,sms_id)");
        sql.execSQL("INSERT INTO metadata VALUES('last_scanned_sms_id','41')");
        sql.execSQL("INSERT INTO outbox VALUES"
                + "(1,-1,1704067200123,'s','pending body',3,'sim','pending',4,5000,'IOException: detail',1,0),"
                + "(2,41,1704067200123,'s','old body',3,'sim','delivered',1,0,'',1,2),"
                + "(3,39,1704067200123,'s','auth one',3,'sim','pending',6,21600000,'http_401',1,0),"
                + "(4,40,1704067200123,'s','auth two',3,'sim','pending',7,21600000,'http_403',1,0),"
                + "(5,38,1704067200123,'s','network',3,'sim','pending',3,10000,'http_503',1,0)");
        sql.beginTransaction();
        try {
            db.onUpgrade(sql, 1, 2);
            sql.setTransactionSuccessful();
        } finally {
            sql.endTransaction();
        }
        check(db.state().afterId == 41 && db.state().canScan(), "legacy cursor lost");
        check(db.stats().pending == 4 && db.stats().delivered == 1, "legacy rows lost");
        check(db.stats().authorizationFailed, "upgrade discarded the pending authorization warning");
        try (Cursor rows = sql.query("outbox", new String[]{"COUNT(*)"},
                "last_error NOT IN ('', 'http_401', 'http_403')", null, null, null, null)) {
            check(rows.moveToFirst() && rows.getInt(0) == 0, "upgrade retained old error details");
        }
        check(db.due(4999, 2, "").isEmpty(), "backoff lost on upgrade");
        OutboxDatabase.PendingItem item = db.due(5000, 2, "").get(0);
        check(item.attempts == 4 && item.message.smsId == -1 && item.message.content.equals("pending body")
                && item.message.sourceReceivedAt.length() == 19, "migration damaged broadcast");
        db.configure("https://test.invalid", "new-key", null, 0);
        String generation = db.state().generation;
        List<OutboxDatabase.PendingItem> due = db.due(0, 10, generation);
        check(due.size() == 2 && due.get(0).message.smsId == 39 && due.get(1).message.smsId == 40,
                "new credentials should unblock only the two rejected items");
        check(due.get(0).attempts == 6 && due.get(1).attempts == 7 && !db.stats().authorizationFailed,
                "rotation lost retry history or retained a stale warning");
        check(db.due(5000, 10, generation).size() == 3 && db.due(10000, 10, generation).size() == 4,
                "unrelated retry deadlines changed");
        verifyTombstone(sql);
    }

    private static void rollback(OutboxDatabase db) {
        db.configure("https://test.invalid", "sealed", 10L, 0);
        db.getWritableDatabase().execSQL("CREATE TRIGGER skip_row BEFORE INSERT ON outbox "
                + "WHEN NEW.sms_id=12 BEGIN SELECT RAISE(IGNORE); END");
        try {
            db.enqueueAndAdvance(Arrays.asList(message(11), message(12)), db.state());
            throw new AssertionError("missing row accepted as duplicate");
        } catch (IllegalStateException expected) {
            check("outbox_write_failed".equals(expected.getMessage()), "unexpected write failure");
        }
        check(db.state().afterId == 10 && db.stats().pending == 0, "partial batch committed");
    }

    private static void broadcast(OutboxDatabase db) {
        db.configure("https://test.invalid", "sealed", 30L, 0);
        OutboxDatabase.State old = db.state();
        db.enqueueAndAdvance(Collections.singletonList(message(31)), old);
        List<MessageRecord> records = Collections.singletonList(message(-1));
        check(db.enqueueWithoutAdvancingCursor(records, old) == 1, "scan invalidated broadcast");
        check(db.enqueueWithoutAdvancingCursor(records, old) == 0, "broadcast duplicated");
        db.configure("https://new.invalid", "new-key", null, 0);
        check(db.enqueueWithoutAdvancingCursor(Collections.singletonList(message(-2)), old) == 0,
                "stale broadcast accepted across configuration change");
        check(db.state().afterId == 31 && db.stats().pending == 2, "rotation altered progress");
        check(db.due(0, 2, old.generation).isEmpty(), "stale generation claimed queue");
        List<OutboxDatabase.PendingItem> due = db.due(0, 2, db.state().generation);
        check(due.size() == 2 && due.get(0).message.smsId == -1, "live broadcast priority lost");
    }

    private static final class Inbox extends ContentResolver {
        int bodyQueries;
        @Override
        public Cursor query(Uri uri, String[] columns, String where, String[] args, String order) {
            if (where == null) return new Cursor(Collections.singletonList(new String[]{"0"}));
            boolean idsOnly = Arrays.equals(columns, new String[]{"_id"});
            if (!idsOnly) bodyQueries++;
            List<String[]> rows = new ArrayList<>();
            for (long id = Long.parseLong(args[0]) + 1; id <= 203; id++) {
                String value = Long.toString(id);
                rows.add(idsOnly ? new String[]{value}
                        : new String[]{value, "fixture", "message", Long.toString(RECEIVED), "3"});
            }
            return new Cursor(rows);
        }
    }

    private static void bulk(OutboxDatabase db, Context context, Inbox inbox) {
        db.configure("https://test.invalid", "sealed", 0L, 0);
        check(SmsScanner.countAfter(context, 0, 0) == 203 && inbox.bodyQueries == 0,
                "STATUS read message bodies or returned a page count");
        for (int expected : new int[]{100, 100, 3, 0}) {
            OutboxDatabase.State state = db.state();
            List<MessageRecord> records = SmsScanner.scanAfter(context, state.afterId, state.since);
            check(records.size() == expected, "unexpected scan page size");
            check(db.enqueueAndAdvance(records, state) == expected, "scan page lost inserts");
        }
        check(db.stats().pending == 203 && db.state().afterId == 203, "incomplete recovery");
    }

    public static void main(String[] args) {
        Inbox inbox = new Inbox();
        Context context = new Context() {
            @Override public ContentResolver getContentResolver() { return inbox; }
            @Override public Object getSystemService(String name) {
                throw new IllegalStateException("synthetic radio unavailable");
            }
        };
        try (OutboxDatabase db = new OutboxDatabase(context)) {
            switch (args[0]) {
                case "before-retry": beforeRetry(db); break;
                case "after-restart": afterRestart(db); break;
                case "upgrade": upgrade(db); break;
                case "rollback": rollback(db); break;
                case "broadcast": broadcast(db); break;
                case "bulk": bulk(db, context, inbox); break;
                case "bad-id":
                    try {
                        SmsScanner.latestSmsId(context);
                        throw new AssertionError("invalid ID accepted as empty inbox");
                    } catch (IllegalStateException expected) {
                        check("sms_provider_invalid_id".equals(expected.getMessage()), "unexpected failure");
                    }
                    break;
                default: throw new AssertionError(args[0]);
            }
        }
    }
}
