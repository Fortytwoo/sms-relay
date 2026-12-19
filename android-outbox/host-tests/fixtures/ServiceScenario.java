package com.fortytwoo.smsoutbox;

import android.app.NotificationManager;
import android.content.ContentResolver;
import android.content.Context;
import android.content.Intent;
import android.net.ConnectivityManager;
import android.os.UserManager;
import android.provider.Telephony.Sms.Intents;
import android.telephony.SmsMessage;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

public class ServiceScenario {
    private static final String OLD = "https://old.example.test/v1/messages";
    private static final String NEXT = "https://next.example.test/v1/messages";

    static void check(boolean ok, String message) {
        if (!ok) throw new AssertionError(message);
    }

    static void configure(OutboxDatabase db, String endpoint, long cursor) {
        try {
            db.configure(endpoint, SecureConfig.seal(endpoint, "x".repeat(64)), cursor, 0);
        } catch (Exception error) {
            throw new AssertionError(error);
        }
    }

    static void queue(OutboxDatabase db, long id) {
        MessageRecord message = new MessageRecord(id, 1, "test", "fixture", 0, "");
        db.enqueueWithoutAdvancingCursor(Collections.singletonList(message), db.state());
    }

    static void inject(Object object, String field, Object value) throws Exception {
        Field f = object.getClass().getDeclaredField(field);
        f.setAccessible(true);
        f.set(object, value);
    }

    static void broadcast(Context context, OutboxDatabase db) {
        SmsEventReceiver receiver = new SmsEventReceiver();
        Intent sms = new Intent(Intents.SMS_RECEIVED_ACTION, null);
        SmsMessage[] parts = {new SmsMessage("part1"), new SmsMessage("part2")};
        Intents.parts = parts;
        receiver.onReceive(context, sms);
        check(db.stats().pending == 0, "stored an unconfigured broadcast");
        configure(db, OLD, 10);
        int starts = Context.starts;
        UserManager.locked = true;
        receiver.onReceive(context, sms);
        UserManager.locked = false;
        receiver.onReceive(context, new Intent("unsupported", null));
        check(Context.starts == starts && db.stats().pending == 0, "invalid or locked broadcast");
        Context.restricted = true;
        Intents.parts = new SmsMessage[]{parts[0], null};
        receiver.onReceive(context, sms);
        check(db.stats().pending == 0, "persisted a partial message");
        Intents.parts = parts;
        long before = System.currentTimeMillis();
        receiver.onReceive(context, sms);
        receiver.onReceive(context, sms);
        List<OutboxDatabase.PendingItem> rows = db.due(System.currentTimeMillis(), 20, db.state().generation);
        check(rows.size() == 1 && db.state().afterId == 10, "lost or duplicated a broadcast");
        MessageRecord saved = rows.get(0).message;
        check(saved.receivedAtMillis >= before && saved.receivedAtMillis <= System.currentTimeMillis()
                && saved.smsId < 0 && saved.content.equals("part1part2"), "incorrect multipart or receipt time");
    }

    static void lifecycle(ReliableDeliveryService service, OutboxDatabase db) throws Exception {
        ConnectivityManager.offline = true;
        service.onCreate();
        Field field = ReliableDeliveryService.class.getDeclaredField("executor");
        field.setAccessible(true);
        ScheduledExecutorService worker = (ScheduledExecutorService) field.get(service);
        ConnectivityManager.NetworkCallback callback = ConnectivityManager.registered;
        try {
            service.onStartCommand(null, 0, 1);
            worker.submit(() -> {}).get(10, TimeUnit.SECONDS);
            check(db.stats().pending == 1 && RelayClient.received.isEmpty()
                    && NotificationManager.last.text.contains("联网"), "offline startup lost pending item");
            ConnectivityManager.offline = false;
            callback.onCapabilitiesChanged(new android.net.Network(), new android.net.NetworkCapabilities());
            worker.submit(() -> {}).get(10, TimeUnit.SECONDS);
            check(db.stats().pending == 0 && RelayClient.received.equals(Arrays.asList(-1L)),
                    "validated network did not drain immediately");
        } finally {
            service.onDestroy();
        }
        callback.onAvailable(new android.net.Network());
        check(ConnectivityManager.registered == null && worker.awaitTermination(10, TimeUnit.SECONDS),
                "worker or callback leaked after service stop");
    }

    public static void main(String[] args) throws Exception {
        TestKeyStore.install();
        ReliableDeliveryService service = new ReliableDeliveryService();
        OutboxDatabase db = new OutboxDatabase(service);
        if (args[0].equals("broadcast")) {
            broadcast(service, db);
            return;
        }
        configure(db, OLD, 10);
        queue(db, -1);
        ContentResolver.id = 10;
        if (args[0].equals("lifecycle")) {
            lifecycle(service, db);
            return;
        }
        inject(service, "database", db);
        inject(service, "connectivityManager", new ConnectivityManager());
        Method cycle = service.getClass().getDeclaredMethod("processOnce");
        cycle.setAccessible(true);
        if (args[0].equals("rollback")) {
            ContentResolver.id = 11;
            db.getWritableDatabase().execSQL("CREATE TRIGGER fail_scan BEFORE INSERT ON outbox "
                    + "WHEN NEW.sms_id > 0 BEGIN SELECT RAISE(ABORT, 'synthetic'); END");
            cycle.invoke(service);
            check(db.state().afterId == 10 && db.stats().pending == 0
                    && RelayClient.received.equals(Arrays.asList(-1L)), "scan rollback blocked pending delivery");
            return;
        }
        if (args[0].equals("offline")) {
            ConnectivityManager.offline = true;
            Context.denied = "read";
            ContentResolver.idsOnly = true;
            cycle.invoke(service);
            check(RelayClient.received.isEmpty() && db.stats().pending == 1
                    && NotificationManager.last.action != null, "missing permission or offline status");
            Context.denied = "";
            ContentResolver.idsOnly = false;
            ContentResolver.mode = "null";
            ConnectivityManager.offline = false;
            NotificationManager.denied = true;
            cycle.invoke(service);
            check(RelayClient.received.equals(Arrays.asList(-1L)) && db.stats().pending == 0
                    && db.state().afterId == 10, "null query or denied notification blocked recovery");
            return;
        }
        if (args[0].equals("retry")) {
            RelayClient.failure = "http_401";
            cycle.invoke(service);
            check(NotificationManager.last.text.contains("密钥"), "no authentication failure feedback");
            cycle.invoke(service);
            check(RelayClient.received.size() == 1 && db.stats().pending == 1
                    && db.due(System.currentTimeMillis(), 1, db.state().generation).isEmpty(),
                    "failed message ignored backoff or was acknowledged");
            check(NotificationManager.last.text.contains("密钥"),
                    "authentication warning disappeared before recovery");
            return;
        }
        if (args[0].equals("rotate-after-rejection")) {
            RelayClient.failure = "http_403";
            cycle.invoke(service);
            check(db.due(System.currentTimeMillis(), 1, db.state().generation).isEmpty(),
                    "rejection did not schedule a retry");
            configure(db, NEXT, 10);
            RelayClient.failure = "";
            cycle.invoke(service);
            check(RelayClient.endpoints.equals(Arrays.asList(OLD, NEXT))
                    && db.stats().pending == 0 && !NotificationManager.last.text.contains("密钥"),
                    "new credentials inherited a rejection from the previous configuration");
            check(RelayClient.times.get(1) - RelayClient.times.get(0) >= 5000L,
                    "configuration retry ignored request spacing");
            return;
        }
        if (args[0].equals("rotate-failed")) {
            RelayClient.failure = "http_401";
            RelayClient.duringSend = () -> configure(db, NEXT, 100);
            cycle.invoke(service);
            check(db.due(System.currentTimeMillis(), 1, db.state().generation).size() == 1,
                    "stale failure delayed the new credential");
            return;
        }
        if (args[0].equals("rotate")) {
            queue(db, -2);
            RelayClient.duringSend = () -> configure(db, NEXT, 100);
            cycle.invoke(service);
            check(RelayClient.endpoints.equals(Arrays.asList(OLD)) && db.stats().pending == 1,
                    "batch continued after configuration change");
            cycle.invoke(service);
            check(RelayClient.endpoints.equals(Arrays.asList(OLD, NEXT)) && db.stats().pending == 0,
                    "new configuration did not recover pending item");
            return;
        }
        if (args[0].equals("overlap")) {
            ContentResolver.id = 11;
            ContentResolver.duringScan = () -> configure(db, NEXT, 100);
            cycle.invoke(service);
            check(RelayClient.received.isEmpty() && db.state().afterId == 100
                    && db.stats().pending == 1, "stale cycle crossed configuration boundary");
            cycle.invoke(service);
            check(RelayClient.received.equals(Arrays.asList(-1L))
                    && RelayClient.endpoints.equals(Arrays.asList(NEXT)), "wrong endpoint");
            return;
        }
        ContentResolver.mode = "denied";
        cycle.invoke(service);
        check(RelayClient.received.equals(Arrays.asList(-1L)) && NotificationManager.last.action != null
                && db.stats().pending == 0 && db.stats().delivered == 1 && db.state().afterId == 10,
                "broadcast was not acknowledged independently of scanning");
        ContentResolver.mode = "ok";
        ContentResolver.id = 11;
        cycle.invoke(service);
        check(RelayClient.received.equals(Arrays.asList(-1L, 11L)) && NotificationManager.last.action == null
                && db.state().afterId == 11 && db.stats().delivered == 2, "scan did not recover");
        check(RelayClient.times.get(1) - RelayClient.times.get(0) >= 5000L, "adjacent cycles skipped pacing");
    }
}
