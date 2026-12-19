package com.fortytwoo.smsoutbox;

import android.content.Context;
import android.content.Intent;
import android.content.ContentResolver;
import android.database.sqlite.SQLiteDatabase;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.Arrays;
import java.util.Base64;
import javax.crypto.Cipher;

public class ConfigurationScenario {
    private static final Context CONTEXT = new Context();
    static final String OLD = "https://old.example.test", NEXT = "https://next.example.test";

    static ConfigReceiver configure(String endpoint, Long explicit) {
        Intent intent = new Intent();
        intent.endpoint = endpoint;
        if (explicit != null) intent.cursor = explicit;
        return send(intent);
    }

    private static ConfigReceiver send(Intent intent) {
        ConfigReceiver receiver = new ConfigReceiver();
        receiver.onReceive(CONTEXT, intent);
        return receiver;
    }

    static void check(boolean ok, String what) {
        if (!ok) throw new AssertionError(what);
    }

    private static void legacy(OutboxDatabase db, Long cursor) throws Exception {
        // Reproduce the original IV-length, IV, ciphertext format without endpoint AAD.
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, store.getKey("sms_reliable_outbox_api_key", null));
        byte[] iv = cipher.getIV();
        byte[] sealed = cipher.doFinal("y".repeat(64).getBytes(StandardCharsets.UTF_8));
        byte[] record = ByteBuffer.allocate(1 + iv.length + sealed.length)
                .put((byte) iv.length).put(iv).put(sealed).array();
        android.content.SharedPreferences.fixture.put("endpoint", OLD);
        android.content.SharedPreferences.fixture.put("api_key_ciphertext", Base64.getEncoder().encodeToString(record));
        if (cursor != null) db.getWritableDatabase().execSQL(
                "INSERT INTO metadata VALUES ('last_scanned_sms_id','" + cursor + "')");
    }

    private static void queue(OutboxDatabase db, long id) {
        db.enqueueWithoutAdvancingCursor(Arrays.asList(new MessageRecord(id,1,"test","fixture",0,"")), db.state());
    }

    private static void invalidCommands(OutboxDatabase db) {
        check(configure(OLD, 45L).result == -1, "initial config");
        String generation = db.state().generation;
        for (String endpoint : new String[]{null, "http://example.test", "https:opaque", "https:///missing",
                "https://name:password@example.test", "https://example.test:65536", NEXT + "#fragment"}) {
            ConfigReceiver result = configure(endpoint, 0L);
            check(result.result == 0 && result.message.equals("error:invalid_https_endpoint"), "invalid endpoint accepted");
        }
        Intent intent = new Intent();
        intent.endpoint = NEXT;
        for (Object cursor : new Object[]{-1L, Long.MIN_VALUE, "0", 0}) {
            intent.cursor = cursor;
            check(send(intent).message.equals("error:invalid_bootstrap_after_id"), "invalid replay accepted");
        }
        intent.cursor = 0L;
        for (String key : new String[]{null, "short", "x".repeat(63) + "\n", " ".repeat(64)}) {
            intent.key = key;
            check(send(intent).message.equals("error:invalid_api_key"), "invalid key accepted");
        }
        intent.action = "com.fortytwoo.smsoutbox.UNKNOWN";
        check(send(intent).message.equals("error:unsupported_action"), "unknown action accepted");
        check(SmsEventReceiver.starts == 1 && generation.equals(db.state().generation)
                && db.stats().pending == 1, "invalid command changed running state");
    }

    private static void status() {
        check(configure(OLD, 45L).result == -1, "initial config");
        Intent intent = new Intent();
        intent.action = "com.fortytwoo.smsoutbox.STATUS";
        ContentResolver.idsOnly = true;
        for (String mode : new String[]{"ok", "empty", "denied", "null", "null-scan"}) {
            ContentResolver.mode = mode;
            String result = send(intent).message;
            String status = mode.equals("denied") ? "permission_denied" : mode.startsWith("null") ? "unavailable" : "ok";
            int visible = mode.equals("ok") ? 1 : mode.equals("empty") ? 0 : -1;
            check(result.contains("scan_status=" + status + " ")
                    && result.contains("visible_after_cursor=" + visible + " ")
                    && result.contains("pending=1") && !result.contains(OLD)
                    && !result.contains("x".repeat(64)), "wrong or unsafe STATUS response");
        }
    }

    private static void deferredStart(OutboxDatabase db) {
        SmsEventReceiver.restricted = true;
        ConfigReceiver result = configure(OLD, 45L);
        check(result.result == -1 && result.message.equals("configured_start_deferred")
                && db.state().afterId == 45, "start failure hid committed configuration");
        Intent intent = new Intent();
        intent.action = "com.fortytwoo.smsoutbox.KICK";
        check(send(intent).message.equals("error:service_start_deferred"), "start failure detail leaked");
        SmsEventReceiver.restricted = false;
        check(send(intent).message.equals("kicked"), "retry failed");
    }

    private static void endpointBinding(OutboxDatabase db) throws Exception {
        legacy(db, 45L);
        android.content.SharedPreferences.fixture.put("other", "keep");
        String legacyKey = android.content.SharedPreferences.fixture.get("api_key_ciphertext");
        check(SecureConfig.load(CONTEXT, db.state()).apiKey.equals("y".repeat(64)), "legacy key unavailable");
        check(configure(NEXT, null).result == -1, "migration failed");
        check(android.content.SharedPreferences.fixture.equals(java.util.Collections.singletonMap("other", "keep")),
                "legacy endpoint could reactivate or unrelated preference removed");
        TestKeyStore.unavailable = true;
        check(SecureConfig.isConfigured(CONTEXT, db.state()) && SecureConfig.load(CONTEXT, db.state()) == null,
                "locked key changed queue eligibility or enabled delivery");
        TestKeyStore.unavailable = false;
        check(SecureConfig.load(CONTEXT, db.state()).apiKey.equals("x".repeat(64)), "new key unavailable");
        db.getWritableDatabase().execSQL("UPDATE metadata SET value='" + OLD + "' WHERE key='relay_endpoint'");
        check(SecureConfig.load(CONTEXT, db.state()) == null, "endpoint mismatch accepted or legacy key revived");
        db.getWritableDatabase().execSQL("UPDATE metadata SET value='" + legacyKey + "' WHERE key='encrypted_api_key'");
        check(SecureConfig.load(CONTEXT, db.state()) == null, "new record accepted unbound legacy key");
    }

    public static void main(String[] args) throws Exception {
        TestKeyStore.install();
        OutboxDatabase db = new OutboxDatabase(CONTEXT);
        SQLiteDatabase sql = db.getWritableDatabase();
        String mode = args[0];
        if (mode.equals("after-restart")) {
            OutboxDatabase.State state = db.state();
            check(state.canScan() && state.afterId == 45 && OLD.equals(state.endpoint), "torn config after restart");
            check(SecureConfig.load(CONTEXT,state).apiKey.equals("x".repeat(64)), "wrong persisted key");
            check(!state.sealedKey.contains("x".repeat(64)), "cleartext key persisted");
            check(db.stats().pending == 1, "queue changed after failed configuration");
            return;
        }

        queue(db, -1);
        if (mode.equals("invalid-command")) {
            invalidCommands(db);
        } else if (mode.equals("start-deferred")) {
            deferredStart(db);
        } else if (mode.equals("status")) {
            status();
        } else if (mode.equals("endpoint-binding")) {
            endpointBinding(db);
        } else if (mode.equals("first") || mode.equals("rotation") || mode.equals("replay")) {
            if (!mode.equals("first")) legacy(db,45L);
            check(configure(NEXT, mode.equals("replay") ? 10L : null).result == -1, "configure failed");
            long expected = mode.equals("first") ? 100 : mode.equals("rotation") ? 45 : 10;
            check(db.state().afterId == expected && db.stats().pending == 1, "cursor or pending changed");
        } else if (mode.equals("unknown-count")) {
            check(configure(OLD,45L).result == -1,"initial config");
            ContentResolver.mode="null-scan";
            Intent status=new Intent();status.action="com.fortytwoo.smsoutbox.STATUS";
            ConfigReceiver receiver=new ConfigReceiver();receiver.onReceive(CONTEXT,status);
            check(receiver.result==-1 && receiver.message.contains("system_latest_sms_id=100 ")
                    && receiver.message.contains("visible_after_cursor=-1 "), "unknown count reported as zero");
        } else if (mode.equals("corrupt-legacy-key")) {
            legacy(db,45L);
            android.content.SharedPreferences.fixture.put("api_key_ciphertext","not-a-valid-old-key");
            check(configure(NEXT,null).result == -1, "rotation rejected");
            check(db.state().afterId == 45 && db.stats().pending == 1, "legacy backlog skipped");
        } else if (mode.equals("clock-corrected")) {
            check(configure(NEXT,null).result == -1, "first config");
            OutboxDatabase.State state = db.state();
            ContentResolver.id=state.afterId+1;
            ContentResolver.received=1;
            check(SmsScanner.scanAfter(CONTEXT,state.afterId,state.since).size()==1,
                    "positive high-water blocked newer ID with corrected device clock");
        } else if (mode.equals("denied") || mode.equals("null")) {
            ContentResolver.mode = mode;
            ConfigReceiver result = configure(NEXT,null);
            String code = mode.equals("denied") ? "sms_permission_denied" : "inbox_unavailable";
            check(result.result == 0 && result.message.equals("error:" + code), "invalid baseline or unsafe error");
            check(SecureConfig.load(CONTEXT,db.state()) == null && !db.state().canScan(), "config became usable");
        } else if (mode.equals("empty") || mode.equals("legacy-zero")) {
            if (mode.equals("legacy-zero")) {
                legacy(db,0L);
                check(!db.state().canScan(), "unverified legacy zero enabled history");
            }
            ContentResolver.mode = "empty";
            check(configure(NEXT,null).result == -1, "empty inbox rejected");
            OutboxDatabase.State state = db.state();
            check(state.canScan() && state.afterId == 0 && state.since > 0, "no privacy floor");
            ContentResolver.mode = "ok";
            ContentResolver.received = state.since - 1;
            check(SmsScanner.scanAfter(CONTEXT,0,state.since).isEmpty(), "previously hidden history scanned");
            ContentResolver.received = state.since + 1;
            check(SmsScanner.scanAfter(CONTEXT,0,state.since).size() == 1, "new SMS skipped");
            check(configure(NEXT,0L).result == -1 && db.state().since == 0 && db.state().canScan(),
                    "explicit replay from zero lost");
        } else if (mode.equals("seal-failed") || mode.equals("write-failed") || mode.equals("commit-failed")) {
            legacy(db,null);
            TestKeyStore.unavailable = mode.equals("seal-failed");
            if (mode.equals("write-failed")) sql.execSQL("CREATE TRIGGER fail_write BEFORE INSERT ON metadata "
                    + "WHEN NEW.key='configuration_generation' BEGIN SELECT RAISE(ABORT,'synthetic'); END");
            sql.failCommit = mode.equals("commit-failed");
            check(configure(NEXT,0L).result != -1, "configuration succeeded despite fault");
            TestKeyStore.unavailable = false;
            OutboxDatabase.State state = db.state();
            check(!state.canScan() && state.generation.isEmpty(), "failed change activated replay");
            check(OLD.equals(SecureConfig.load(CONTEXT,state).endpoint), "old credentials lost");
            check(db.stats().pending == 1, "pending changed");
        } else if (mode.equals("stale-scan")) {
            check(configure(OLD,45L).result == -1, "first config");
            OutboxDatabase.State old = db.state();
            check(configure(NEXT,100L).result == -1, "reconfigure");
            MessageRecord stale = new MessageRecord(46,1,"test","old",0,"");
            check(db.enqueueAndAdvance(Arrays.asList(stale), old) == 0, "in-flight scan committed");
            check(db.state().afterId == 100 && db.stats().pending == 1, "new cursor overwritten");
            check(db.due(Long.MAX_VALUE,20,old.generation).isEmpty(), "old endpoint claimed new queue");
            check(db.due(Long.MAX_VALUE,20,db.state().generation).size() == 1, "pending unreachable");
        } else if (mode.equals("interrupt-writer")) {
            check(configure(OLD,45L).result == -1, "initial config");
            java.nio.file.Files.createFile(java.nio.file.Paths.get(System.getProperty("test.db") + ".interrupt"));
            check(configure(NEXT,0L).result != -1, "writer interruption was not observed");
        } else if (mode.equals("before-restart")) {
            check(configure(OLD,45L).result == -1, "initial config");
            sql.failCommit = true;
            check(configure(NEXT,0L).result != -1, "fault not seen");
        } else {
            throw new AssertionError(mode);
        }
    }
}
