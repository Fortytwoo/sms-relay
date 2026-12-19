package com.fortytwoo.smsoutbox;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.UserManager;
import android.provider.Telephony;
import android.telephony.SmsMessage;
import android.telephony.SubscriptionManager;
import android.util.Log;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Collections;
import java.util.Objects;

public final class SmsEventReceiver extends BroadcastReceiver {
    private static final String TAG = "SmsReliableOutbox";

    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent == null ? null : intent.getAction();
        boolean sms = Telephony.Sms.Intents.SMS_RECEIVED_ACTION.equals(action);
        if (!sms && !Intent.ACTION_BOOT_COMPLETED.equals(action)
                && !Intent.ACTION_USER_UNLOCKED.equals(action)
                && !Intent.ACTION_MY_PACKAGE_REPLACED.equals(action)) {
            return;
        }
        UserManager userManager = (UserManager) context.getSystemService(Context.USER_SERVICE);
        if (userManager != null && !userManager.isUserUnlocked()) {
            return;
        }
        if (sms) {
            enqueueBroadcast(context, intent, System.currentTimeMillis());
        }
        try {
            start(context);
        } catch (IllegalStateException | SecurityException error) {
            // A restricted background start must not crash an already running service.
            // The next allowed start will drain the persisted queue.
            Log.w(TAG, "service start deferred: " + error.getClass().getSimpleName());
        }
    }

    private static void enqueueBroadcast(Context context, Intent intent, long receivedAt) {
        try (OutboxDatabase database = new OutboxDatabase(context)) {
            OutboxDatabase.State state = database.state();
            if (!SecureConfig.isConfigured(context, state)) {
                return;
            }
            SmsMessage[] parts = Telephony.Sms.Intents.getMessagesFromIntent(intent);
            if (parts == null || parts.length == 0 || parts[0] == null) {
                Log.w(TAG, "SMS broadcast contained no message parts");
                return;
            }
            String sender = parts[0].getOriginatingAddress();
            // The SMS centre timestamp can predate device receipt by hours. Use it only
            // for repeated broadcast identity; use device receipt time like the inbox.
            long sentAt = 0L;
            StringBuilder content = new StringBuilder();
            for (SmsMessage part : parts) {
                if (part == null || !Objects.equals(sender, part.getOriginatingAddress())
                        || part.getMessageBody() == null) {
                    Log.w(TAG, "incomplete SMS broadcast; waiting for inbox scan");
                    return;
                }
                content.append(part.getMessageBody());
                long timestamp = part.getTimestampMillis();
                if (timestamp > 0 && (sentAt == 0 || timestamp < sentAt)) {
                    sentAt = timestamp;
                }
            }
            String body = content.toString();
            if (body.trim().isEmpty()) {
                return;
            }
            int subscriptionId = intent.getIntExtra(
                    SubscriptionManager.EXTRA_SUBSCRIPTION_INDEX,
                    intent.getIntExtra("subscription", intent.getIntExtra("sub_id", -1)));
            long durableId = stableBroadcastId(
                    sender, body, sentAt > 0 ? sentAt : receivedAt, subscriptionId);
            MessageRecord message = new MessageRecord(
                    durableId,
                    receivedAt,
                    sender,
                    body,
                    subscriptionId,
                    SmsScanner.simInfo(context, subscriptionId));
            database.enqueueWithoutAdvancingCursor(Collections.singletonList(message), state);
        } catch (Exception error) {
            Log.e(TAG, "unable to persist SMS broadcast: " + error.getClass().getSimpleName());
        }
    }

    private static long stableBroadcastId(
            String sender, String content, long receivedAt, int subscriptionId) throws Exception {
        String canonical = (sender == null ? "" : sender)
                + "\n" + (content == null ? "" : content)
                + "\n" + receivedAt
                + "\n" + subscriptionId;
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(
                canonical.getBytes(StandardCharsets.UTF_8));
        long value = 0L;
        for (int index = 0; index < 8; index++) {
            value = (value << 8) | (digest[index] & 0xffL);
        }
        value &= Long.MAX_VALUE;
        return value == 0L ? -Math.max(1L, receivedAt) : -value;
    }

    static void start(Context context) {
        Intent service = new Intent(context, ReliableDeliveryService.class);
        service.setAction(ReliableDeliveryService.ACTION_PROCESS);
        context.startForegroundService(service);
    }
}
