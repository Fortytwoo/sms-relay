package com.fortytwoo.smsoutbox;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

final class MessageRecord {
    final long smsId;
    final long receivedAtMillis;
    final String sourceReceivedAt;
    final String sender;
    final String content;
    final int subscriptionId;
    final String simInfo;

    MessageRecord(
            long smsId,
            long receivedAtMillis,
            String sender,
            String content,
            int subscriptionId,
            String simInfo) {
        // Match SmsForwarder's local wall time once. A retry after a time-zone
        // change must have the same identity, even if the first ACK was lost.
        this(smsId, receivedAtMillis, sender, content, subscriptionId, simInfo,
                new SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
                        .format(new Date(receivedAtMillis)));
    }

    MessageRecord(
            long smsId,
            long receivedAtMillis,
            String sender,
            String content,
            int subscriptionId,
            String simInfo,
            String sourceReceivedAt) {
        this.smsId = smsId;
        this.receivedAtMillis = receivedAtMillis;
        this.sourceReceivedAt = sourceReceivedAt;
        this.sender = sender == null ? "" : sender;
        this.content = content == null ? "" : content;
        this.subscriptionId = subscriptionId;
        this.simInfo = simInfo == null ? "" : simInfo;
    }
}

