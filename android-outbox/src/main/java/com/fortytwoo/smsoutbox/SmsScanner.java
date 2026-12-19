package com.fortytwoo.smsoutbox;

import android.content.Context;
import android.database.Cursor;
import android.net.Uri;
import android.telephony.SubscriptionInfo;
import android.telephony.SubscriptionManager;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

final class SmsScanner {
    private static final Uri INBOX_URI = Uri.parse("content://sms/inbox");
    private static final int BATCH_SIZE = 100;
    private static final String[] ID_ONLY = {"_id"};
    private static final String[] PROJECTION = {
            "_id", "address", "body", "date", "sub_id"
    };

    private SmsScanner() {
    }

    static long latestSmsId(Context context) {
        try (Cursor cursor = context.getContentResolver().query(
                INBOX_URI,
                ID_ONLY,
                null,
                null,
                "_id DESC")) {
            if (cursor == null) throw new IllegalStateException("sms_provider_unavailable");
            if (!cursor.moveToFirst()) return 0L;
            long id = cursor.getLong(0);
            if (id <= 0) throw new IllegalStateException("sms_provider_invalid_id");
            return id;
        }
    }

    private static Cursor queryAfter(Context context, String[] columns, long afterId, long since) {
        if (afterId < 0 || since < 0) throw new IllegalStateException("missing_scan_baseline");
        Cursor cursor = context.getContentResolver().query(
                INBOX_URI,
                columns,
                since == 0 ? "_id > ?" : "_id > ? AND date >= ?",
                since == 0 ? new String[]{Long.toString(afterId)}
                        : new String[]{Long.toString(afterId), Long.toString(since)},
                "_id ASC");
        if (cursor == null) throw new IllegalStateException("sms_provider_unavailable");
        return cursor;
    }

    static int countAfter(Context context, long afterId, long since) {
        try (Cursor cursor = queryAfter(context, ID_ONLY, afterId, since)) {
            return cursor.getCount();
        }
    }

    static List<MessageRecord> scanAfter(Context context, long afterId, long since) {
        List<MessageRecord> result = new ArrayList<>();
        Map<Integer, String> simBySubscription = new HashMap<>();
        try (Cursor cursor = queryAfter(context, PROJECTION, afterId, since)) {
            long previous = afterId;
            // Never materialize the full inbox to replay history. The caller
            // commits this batch with its high-water mark before the next scan.
            while (result.size() < BATCH_SIZE && cursor.moveToNext()) {
                long id = cursor.getLong(0);
                if (id <= previous) throw new IllegalStateException("sms_provider_invalid_order");
                previous = id;
                int subscriptionId = cursor.isNull(4) ? -1 : cursor.getInt(4);
                result.add(new MessageRecord(
                        id,
                        cursor.getLong(3),
                        cursor.getString(1),
                        cursor.getString(2),
                        subscriptionId,
                        simBySubscription.computeIfAbsent(subscriptionId, sub -> simInfo(context, sub))));
            }
        }
        return result;
    }

    @SuppressWarnings("deprecation")
    static String simInfo(Context context, int subscriptionId) {
        if (subscriptionId < 0) return "SIM__";
        String slot = "SIM";
        String carrier = "";
        String phone = "";
        try {
            SubscriptionManager manager = (SubscriptionManager) context.getSystemService(
                    Context.TELEPHONY_SUBSCRIPTION_SERVICE);
            SubscriptionInfo info = manager == null
                    ? null
                    : manager.getActiveSubscriptionInfo(subscriptionId);
            if (info != null) {
                int index = info.getSimSlotIndex();
                if (index >= 0) {
                    slot = "SIM" + (index + 1);
                }
                CharSequence displayCarrier = info.getCarrierName();
                carrier = displayCarrier == null ? "" : clean(displayCarrier.toString());
                phone = clean(info.getNumber());
            }
        } catch (RuntimeException ignored) {
            // Optional carrier information may be unavailable during SIM
            // changes or when permissions are withheld. Preserve the SMS.
        }
        return slot + "_" + carrier + "_" + phone;
    }

    private static String clean(String value) {
        return value == null
                ? ""
                : value.replace('_', ' ').replace('\n', ' ').replace('\r', ' ').trim();
    }
}
