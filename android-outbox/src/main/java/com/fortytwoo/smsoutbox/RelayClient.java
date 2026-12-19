package com.fortytwoo.smsoutbox;

import android.os.Build;
import android.util.JsonReader;
import android.util.JsonToken;
import android.util.JsonWriter;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.StringReader;
import java.io.StringWriter;
import java.net.MalformedURLException;
import java.net.SocketTimeoutException;
import java.net.URI;
import java.net.URISyntaxException;
import java.net.UnknownHostException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.TimeUnit;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLException;

final class RelayClient {
    private static final int MAX_RESPONSE_BYTES = 65_536;
    private static final int READ_TIMEOUT_MS = 20_000;

    static final class Result {
        final boolean success;
        final boolean duplicate;
        final long relayId;
        final String error;

        Result(boolean success, boolean duplicate, long relayId, String error) {
            this.success = success;
            this.duplicate = duplicate;
            this.relayId = relayId;
            this.error = error;
        }
    }

    Result deliver(SecureConfig.Value config, MessageRecord message) {
        HttpsURLConnection connection = null;
        try {
            URI endpoint = new URI(config.endpoint);
            if (!"https".equalsIgnoreCase(endpoint.getScheme())) {
                return failure("endpoint_must_use_https");
            }
            if (endpoint.getHost() == null || endpoint.getRawUserInfo() != null
                    || endpoint.getRawFragment() != null) {
                return failure("invalid_endpoint");
            }
            byte[] body = encodeMessage(message);

            connection = (HttpsURLConnection) endpoint.toURL().openConnection();
            // Never forward a message or its custom authentication header to a redirect target.
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setConnectTimeout(15_000);
            connection.setReadTimeout(READ_TIMEOUT_MS);
            connection.setRequestMethod("POST");
            connection.setDoOutput(true);
            connection.setRequestProperty("Content-Type", "application/json");
            connection.setRequestProperty("X-API-Key", config.apiKey);
            connection.setFixedLengthStreamingMode(body.length);
            try (OutputStream stream = connection.getOutputStream()) {
                stream.write(body);
            }

            int status = connection.getResponseCode();
            if (status < 100 || status > 599) {
                return failure("invalid_response");
            }
            if (status < 200 || status >= 300) {
                return failure("http_" + status);
            }
            try (InputStream stream = connection.getInputStream()) {
                return readAcknowledgement(stream, connection.getContentLengthLong());
            }
        } catch (URISyntaxException | MalformedURLException error) {
            return failure("invalid_endpoint");
        } catch (SocketTimeoutException error) {
            return failure("timeout");
        } catch (UnknownHostException error) {
            return failure("dns_failed");
        } catch (SSLException error) {
            return failure("tls_failed");
        } catch (IOException error) {
            return failure("network_failed");
        } catch (RuntimeException error) {
            // Result.error is persisted and logged. Exception messages can contain payloads or keys.
            return failure("delivery_failed");
        } finally {
            if (connection != null) {
                connection.disconnect();
            }
        }
    }

    private static Result failure(String code) {
        return new Result(false, false, 0, code);
    }

    private static byte[] encodeMessage(MessageRecord message) throws IOException {
        StringWriter body = new StringWriter();
        try (JsonWriter writer = new JsonWriter(body)) {
            writer.beginObject();
            writer.name("type").value("sms");
            writer.name("from").value(message.sender);
            writer.name("content").value(message.content);
            writer.name("received_at").value(message.sourceReceivedAt);
            writer.name("sim_info").value(message.simInfo);
            writer.name("device_name").value(Build.MANUFACTURER + " " + Build.MODEL);
            writer.name("app_version").value("reliable-outbox/1.1.1");
            writer.endObject();
        }
        return body.toString().getBytes(StandardCharsets.UTF_8);
    }

    private static Result readAcknowledgement(InputStream stream, long expected) throws IOException {
        if (stream == null) {
            return failure("invalid_response");
        }
        if (expected > MAX_RESPONSE_BYTES) {
            return failure("response_too_large");
        }
        // Read one byte past the limit: a complete-looking prefix is not an acknowledgement.
        byte[] bytes = new byte[(expected >= 0 ? (int) expected : MAX_RESPONSE_BYTES) + 1];
        long started = System.nanoTime();
        int size = 0;
        while (size < bytes.length) {
            int count = stream.read(bytes, size, bytes.length - size);
            if (System.nanoTime() - started >= TimeUnit.MILLISECONDS.toNanos(READ_TIMEOUT_MS)) {
                return failure("timeout");
            }
            if (count < 0) {
                break;
            }
            if (count == 0) {
                return failure("invalid_response");
            }
            size += count;
        }
        if (size > MAX_RESPONSE_BYTES) {
            return failure("response_too_large");
        }
        if (expected >= 0 && size != expected) {
            return failure("invalid_response");
        }
        try {
            String response = StandardCharsets.UTF_8.newDecoder()
                    .decode(ByteBuffer.wrap(bytes, 0, size)).toString();
            return parseAcknowledgement(response);
        } catch (IOException | IllegalStateException | NumberFormatException error) {
            return failure("invalid_response");
        }
    }

    private static Result parseAcknowledgement(String response) throws IOException {
        try (JsonReader reader = new JsonReader(new StringReader(response))) {
            reader.beginObject();
            Boolean ok = null;
            boolean duplicate = false;
            long id = 0;
            while (reader.hasNext()) {
                String key = reader.nextName();
                if ("ok".equals(key)) {
                    if (ok != null || reader.peek() != JsonToken.BOOLEAN) {
                        return failure("invalid_response");
                    }
                    ok = reader.nextBoolean();
                } else if ("duplicate".equals(key) && reader.peek() == JsonToken.BOOLEAN) {
                    duplicate = reader.nextBoolean();
                } else if ("id".equals(key) && reader.peek() == JsonToken.NUMBER) {
                    id = Long.parseLong(reader.nextString());
                } else {
                    reader.skipValue();
                }
            }
            reader.endObject();
            if (reader.peek() != JsonToken.END_DOCUMENT) {
                return failure("invalid_response");
            }
            if (!Boolean.TRUE.equals(ok)) {
                return failure("server_not_ok");
            }
            return new Result(true, duplicate, id, "");
        }
    }
}
