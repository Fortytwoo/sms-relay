package com.fortytwoo.smsoutbox;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.Uri;
import android.os.IBinder;
import android.os.PowerManager;
import android.os.SystemClock;
import android.provider.Settings;
import android.util.Log;

import java.util.List;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

public final class ReliableDeliveryService extends Service {
    static final String ACTION_PROCESS = "com.fortytwoo.smsoutbox.PROCESS";
    private static final String TAG = "SmsReliableOutbox";
    private static final String CHANNEL_ID = "sms_reliable_outbox";
    private static final int NOTIFICATION_ID = 9201;
    private static final long POLL_INTERVAL_SECONDS = 30L;
    private static final long BETWEEN_REQUESTS_MS = 5_000L;
    private static final long DELIVERED_RETENTION_MS = 7L * 24L * 3_600_000L;
    private static final String PERMISSION_REQUIRED = "请在设置中允许短信权限";
    private static final String AUTH_FAILED = "授权失败，请检查转发密钥";

    private final AtomicBoolean kickQueued = new AtomicBoolean(false);
    private volatile ScheduledExecutorService executor;
    private volatile boolean stopping;
    private long nextRequestAt;
    private OutboxDatabase database;
    private ConnectivityManager connectivityManager;
    private ConnectivityManager.NetworkCallback networkCallback;

    @Override
    public void onCreate() {
        super.onCreate();
        try {
            createChannel();
            startForeground(NOTIFICATION_ID, notification("正在启动", false));
        } catch (IllegalStateException | SecurityException error) {
            Log.w(TAG, "foreground start unavailable: " + error.getClass().getSimpleName());
            stopping = true;
            stopSelf();
            return;
        }
        database = new OutboxDatabase(this);
        connectivityManager = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
        executor = Executors.newSingleThreadScheduledExecutor();
        executor.scheduleWithFixedDelay(
                this::processSafely,
                POLL_INTERVAL_SECONDS,
                POLL_INTERVAL_SECONDS,
                TimeUnit.SECONDS);
        registerNetworkCallback();
        Log.i(TAG, "reliable delivery service started");
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (stopping) {
            return START_NOT_STICKY;
        }
        kick();
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        stopping = true;
        if (connectivityManager != null && networkCallback != null) {
            try {
                connectivityManager.unregisterNetworkCallback(networkCallback);
            } catch (RuntimeException ignored) {
                // Already unregistered.
            }
        }
        if (executor != null) {
            // Close only after an in-flight acknowledgement has finished, off the main thread.
            executor.execute(database::close);
            executor.shutdown();
        }
        super.onDestroy();
    }

    private void registerNetworkCallback() {
        if (connectivityManager == null) {
            return;
        }
        networkCallback = new ConnectivityManager.NetworkCallback() {
            @Override
            public void onAvailable(Network network) {
                kick();
            }

            @Override
            public void onCapabilitiesChanged(Network network, NetworkCapabilities capabilities) {
                if (capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)) {
                    kick();
                }
            }
        };
        try {
            connectivityManager.registerDefaultNetworkCallback(networkCallback);
        } catch (RuntimeException error) {
            Log.w(TAG, "unable to register network callback: " + error.getClass().getSimpleName());
        }
    }

    private void kick() {
        ScheduledExecutorService current = executor;
        if (stopping || current == null || !kickQueued.compareAndSet(false, true)) {
            return;
        }
        try {
            current.execute(() -> {
                kickQueued.set(false);
                processSafely();
            });
        } catch (RejectedExecutionException ignored) {
            // A connectivity callback can race with onDestroy.
            kickQueued.set(false);
        }
    }

    private void processSafely() {
        if (stopping) {
            return;
        }
        PowerManager.WakeLock wakeLock = null;
        try {
            PowerManager powerManager = (PowerManager) getSystemService(Context.POWER_SERVICE);
            if (powerManager != null) {
                wakeLock = powerManager.newWakeLock(
                        PowerManager.PARTIAL_WAKE_LOCK, "smsoutbox:delivery");
                wakeLock.setReferenceCounted(false);
                wakeLock.acquire(120_000L);
            }
        } catch (SecurityException error) {
            Log.w(TAG, "wake lock unavailable");
        }
        try {
            processOnce();
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (Exception error) {
            Log.e(TAG, "delivery cycle failed: " + error.getClass().getSimpleName());
            updateNotification("暂时无法处理短信，将自动重试", false);
        } finally {
            if (wakeLock != null && wakeLock.isHeld()) {
                wakeLock.release();
            }
        }
    }

    private void processOnce() throws InterruptedException {
        // Expire acknowledged queue records even while offline or the keystore is unavailable.
        database.pruneDelivered(System.currentTimeMillis() - DELIVERED_RETENTION_MS);
        OutboxDatabase.State state = database.state();
        SecureConfig.Value config = SecureConfig.load(this, state);
        if (config == null) {
            updateNotification(SecureConfig.isConfigured(this, state)
                    ? "转发配置不可用，请检查密钥" : "等待配置转发服务", false);
            return;
        }

        String scanIssue = scanInbox(state);
        if (stopping || !state.generation.equals(database.state().generation)) {
            return;
        }
        if (!networkValidated()) {
            showStatus(scanIssue, "等待联网");
            return;
        }

        RelayClient client = new RelayClient();
        List<OutboxDatabase.PendingItem> due = database.due(System.currentTimeMillis(), 20, state.generation);
        if (!due.isEmpty()) {
            showStatus(scanIssue, "正在转发");
        }
        String status = "";
        for (OutboxDatabase.PendingItem item : due) {
            // Both network callbacks and incoming broadcasts can trigger adjacent cycles.
            long wait;
            while (!stopping && (wait = nextRequestAt - SystemClock.elapsedRealtime()) > 0) {
                Thread.sleep(wait);
            }
            if (stopping || !state.generation.equals(database.state().generation)) {
                return;
            }
            if (!networkValidated()) {
                status = "等待联网";
                break;
            }
            RelayClient.Result result = client.deliver(config, item.message);
            nextRequestAt = SystemClock.elapsedRealtime() + BETWEEN_REQUESTS_MS;
            long now = System.currentTimeMillis();
            if (result.success) {
                database.markDelivered(item.rowId, now);
            } else {
                // An old, rejected credential must not delay the replacement credential.
                int attempts = item.attempts + 1;
                long delay = BackoffPolicy.delayMillis(attempts);
                if (!database.markFailed(item.rowId, attempts, now + delay, result.error, state.generation)) {
                    return;
                }
                status = "http_401".equals(result.error) || "http_403".equals(result.error)
                        ? AUTH_FAILED : "转发失败，将自动重试";
                break;
            }
        }
        showStatus(scanIssue, status);
    }

    private String scanInbox(OutboxDatabase.State state) {
        if (!state.canScan()) {
            return "请重新配置短信扫描起点";
        }
        if (checkSelfPermission(Manifest.permission.READ_SMS) != PackageManager.PERMISSION_GRANTED) {
            return PERMISSION_REQUIRED;
        }
        try {
            List<MessageRecord> messages = SmsScanner.scanAfter(this, state.afterId, state.since);
            database.enqueueAndAdvance(messages, state);
        } catch (SecurityException denied) {
            return PERMISSION_REQUIRED;
        } catch (RuntimeException unavailable) {
            // A failed query or rolled-back scan must not block earlier pending messages.
            Log.w(TAG, "inbox scan unavailable: " + unavailable.getClass().getSimpleName());
            return "暂时无法扫描收件箱，将自动重试";
        }
        return checkSelfPermission(Manifest.permission.RECEIVE_SMS) == PackageManager.PERMISSION_GRANTED
                ? "" : PERMISSION_REQUIRED;
    }

    private void showStatus(String scanIssue, String status) {
        OutboxDatabase.Stats stats = database.stats();
        String count = "待转发 " + stats.pending + " 条";
        String prefix = scanIssue.isEmpty() ? status : scanIssue;
        if (prefix.isEmpty() && stats.authorizationFailed) prefix = AUTH_FAILED;
        String text = prefix.isEmpty()
                ? count + " · 近 7 天已确认 " + stats.delivered + " 条"
                : prefix + " · " + count;
        updateNotification(text, PERMISSION_REQUIRED.equals(scanIssue));
    }

    private boolean networkValidated() {
        if (connectivityManager == null) {
            return false;
        }
        Network active = connectivityManager.getActiveNetwork();
        if (active == null) {
            return false;
        }
        NetworkCapabilities capabilities = connectivityManager.getNetworkCapabilities(active);
        return capabilities != null
                && capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                && capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED);
    }

    private void createChannel() {
        NotificationManager manager = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (manager != null) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID,
                    "短信转发",
                    NotificationManager.IMPORTANCE_LOW);
            channel.setDescription("显示待转发短信和重试状态");
            manager.createNotificationChannel(channel);
        }
    }

    private Notification notification(String text, boolean permissionRequired) {
        Notification.Builder builder = new Notification.Builder(this, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("短信转发")
                .setContentText(text)
                .setVisibility(Notification.VISIBILITY_SECRET)
                .setOngoing(true)
                .setOnlyAlertOnce(true);
        if (permissionRequired) {
            Intent settings = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.fromParts("package", getPackageName(), null));
            builder.setContentIntent(PendingIntent.getActivity(this, 0, settings, PendingIntent.FLAG_IMMUTABLE));
        }
        return builder.build();
    }

    private void updateNotification(String text, boolean permissionRequired) {
        if (stopping) {
            return;
        }
        try {
            NotificationManager manager = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (manager != null) {
                manager.notify(NOTIFICATION_ID, notification(text, permissionRequired));
            }
        } catch (RuntimeException error) {
            // A denied or unavailable notification must not block delivery.
            Log.w(TAG, "notification unavailable: " + error.getClass().getSimpleName());
        }
    }
}
