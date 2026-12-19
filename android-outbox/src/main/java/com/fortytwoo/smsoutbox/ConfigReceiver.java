package com.fortytwoo.smsoutbox;

import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.util.Log;

public final class ConfigReceiver extends BroadcastReceiver {
    private static final String TAG = "SmsReliableOutbox";
    private static final String ACTION_CONFIGURE = "com.fortytwoo.smsoutbox.CONFIGURE";
    private static final String ACTION_STATUS = "com.fortytwoo.smsoutbox.STATUS";
    private static final String ACTION_KICK = "com.fortytwoo.smsoutbox.KICK";
    private static final String BOOTSTRAP_AFTER_ID = "bootstrap_after_id";

    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent == null ? "" : intent.getAction();
        try {
            if (ACTION_CONFIGURE.equals(action)) {
                configure(context, intent);
            } else if (ACTION_STATUS.equals(action)) {
                reportStatus(context);
            } else if (ACTION_KICK.equals(action)) {
                startDelivery(context, false);
            } else {
                fail("unsupported_action");
            }
        } catch (Exception error) {
            Log.e(TAG, "configuration command failed: " + error.getClass().getSimpleName());
            fail("command_failed");
        }
    }

    private void fail(String code) {
        setResult(Activity.RESULT_CANCELED, "error:" + code, null);
    }

    private void startDelivery(Context context, boolean configured) {
        try {
            SmsEventReceiver.start(context);
            setResult(Activity.RESULT_OK, configured ? "configured" : "kicked", null);
        } catch (RuntimeException unavailable) {
            // A background start restriction cannot roll back a committed configuration.
            if (configured) {
                setResult(Activity.RESULT_OK, "configured_start_deferred", null);
            } else {
                fail("service_start_deferred");
            }
        }
    }

    private void configure(Context context, Intent intent) {
        String endpoint = intent.getStringExtra("endpoint");
        String apiKey = intent.getStringExtra("api_key");
        if (!SecureConfig.validEndpoint(endpoint)) {
            fail("invalid_https_endpoint");
            return;
        }
        if (!SecureConfig.validApiKey(apiKey)) {
            fail("invalid_api_key");
            return;
        }

        Long newCursor = null;
        if (intent.hasExtra(BOOTSTRAP_AFTER_ID)) {
            newCursor = intent.getLongExtra(BOOTSTRAP_AFTER_ID, -1L);
            if (newCursor < 0L) {
                fail("invalid_bootstrap_after_id");
                return;
            }
        }
        try (OutboxDatabase database = new OutboxDatabase(context)) {
            OutboxDatabase.State state = database.state();
            long since = 0L;
            if (newCursor == null && (!state.canScan() || !SecureConfig.isConfigured(context, state))) {
                long snapshotTime = System.currentTimeMillis();
                try {
                    newCursor = SmsScanner.latestSmsId(context);
                } catch (SecurityException denied) {
                    fail("sms_permission_denied");
                    return;
                } catch (RuntimeException unavailable) {
                    fail("inbox_unavailable");
                    return;
                }
                // Distinguish a successful empty snapshot from explicit replay of all IDs.
                if (newCursor == 0L) since = snapshotTime;
            }
            String sealed;
            try {
                sealed = SecureConfig.seal(endpoint, apiKey);
            } catch (Exception unavailable) {
                fail("key_storage_unavailable");
                return;
            }
            database.configure(endpoint, sealed, newCursor, since);
        }
        if (!SecureConfig.retireLegacy(context)) {
            Log.w(TAG, "configuration saved but legacy cleanup unavailable");
        }
        startDelivery(context, true);
    }

    private void reportStatus(Context context) {
        OutboxDatabase.Stats stats;
        OutboxDatabase.State state;
        try (OutboxDatabase database = new OutboxDatabase(context)) {
            stats = database.stats();
            state = database.state();
        }
        boolean configured = SecureConfig.load(context, state) != null;
        boolean ready = configured && state.canScan();
        long systemLatestSmsId = -1;
        int visibleAfterCursor = -1;
        String scanStatus = "not_ready";
        try {
            systemLatestSmsId = SmsScanner.latestSmsId(context);
            if (ready) {
                visibleAfterCursor = SmsScanner.countAfter(context, state.afterId, state.since);
                scanStatus = visibleAfterCursor >= 0 ? "ok" : "unavailable";
            }
        } catch (SecurityException denied) {
            scanStatus = "permission_denied";
        } catch (RuntimeException unavailable) {
            scanStatus = "unavailable";
        }
        String status = "configured=" + configured
                + " scan_ready=" + ready
                + " scan_status=" + scanStatus
                + " last_scanned_sms_id=" + state.afterId
                + " system_latest_sms_id=" + systemLatestSmsId
                + " visible_after_cursor=" + visibleAfterCursor
                + " authorization_failed=" + stats.authorizationFailed
                + " pending=" + stats.pending
                + " delivered=" + stats.delivered;
        setResult(Activity.RESULT_OK, status, null);
    }
}
