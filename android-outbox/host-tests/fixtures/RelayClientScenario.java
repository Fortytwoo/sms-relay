package com.fortytwoo.smsoutbox;

import com.google.gson.Gson;
import com.google.gson.JsonObject;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.net.URLConnection;
import java.net.URLStreamHandler;
import java.net.UnknownHostException;
import java.nio.charset.StandardCharsets;
import java.security.cert.Certificate;
import java.util.Arrays;
import java.util.Collections;
import java.util.TimeZone;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLException;

// Only the immutable values passed in by ReliableDeliveryService are needed here.
final class SecureConfig {
    static final class Value {
        String endpoint = "https://relay.invalid/v1/messages";
        String apiKey = String.join("", Collections.nCopies(64, "K"));
    }
}

public final class RelayClientScenario {
    private static final SecureConfig.Value CONFIG = new SecureConfig.Value();
    private static final RelayClient CLIENT = new RelayClient();
    private static final String ACK = "{\"ok\":true}";
    private static FakeConnection active;
    private static MessageRecord message;

    private static final class FakeConnection extends HttpsURLConnection {
        final ByteArrayOutputStream request = new ByteArrayOutputStream() {
            @Override public void close() { written = true; }
        };
        final int status;
        byte[] response;
        long length = -1;
        IOException error;
        boolean disconnected, written, closed;

        FakeConnection(int status, String body) throws IOException {
            super(new URL(CONFIG.endpoint));
            this.status = status;
            this.response = body.getBytes(StandardCharsets.UTF_8);
            active = this;
        }

        @Override public OutputStream getOutputStream() { return request; }
        @Override public int getResponseCode() throws IOException {
            expect(written && fixedContentLength == request.size(), "fixed-length UTF-8 body closed before response");
            expect("POST".equals(getRequestMethod()) && getDoOutput(), "POST");
            expect("application/json".equals(getRequestProperty("Content-Type")), "content type");
            expect(CONFIG.apiKey.equals(getRequestProperty("X-API-Key")), "write key header");
            expect(!getInstanceFollowRedirects() && !getUseCaches(), "no redirects or caching");
            expect(getReadTimeout() == 20_000 && getConnectTimeout() == 15_000, "timeouts");
            if (error != null) throw error;
            return status;
        }
        @Override public long getContentLengthLong() { return length; }
        @Override public InputStream getInputStream() {
            expect(status >= 200 && status < 300, "do not read failed response bodies");
            return new ByteArrayInputStream(response) {
                @Override public void close() { closed = true; }
            };
        }
        @Override public InputStream getErrorStream() { throw new AssertionError("read error body"); }
        @Override public void disconnect() { disconnected = true; }
        @Override public String getCipherSuite() { return ""; }
        @Override public Certificate[] getLocalCertificates() { return null; }
        @Override public Certificate[] getServerCertificates() { return null; }
        @Override public boolean usingProxy() { return false; }
        @Override public void connect() {}
    }

    public static void main(String[] args) throws Exception {
        // This JVM never opens a socket, even if client endpoint checks regress.
        URL.setURLStreamHandlerFactory(protocol -> new URLStreamHandler() {
            @Override protected URLConnection openConnection(URL url) {
                expect(active != null && url.toString().equals(active.getURL().toString()), "unexpected request");
                return active;
            }
        });
        TimeZone.setDefault(TimeZone.getTimeZone("Asia/Singapore"));
        message = new MessageRecord(1, 1_700_000_000_000L, "sender", "合成样例 \"AbCd\"\n", 2, "SIM2");
        switch (args[0]) {
            case "retry": retry(); break;
            case "response": response(); break;
            case "transport": transport(); break;
            default: throw new AssertionError("unknown scenario");
        }
    }

    private static void retry() throws Exception {
        FakeConnection first = new FakeConnection(200, "");
        first.error = new SocketTimeoutException("sensitive " + CONFIG.apiKey);
        failed(first, "timeout");
        TimeZone.setDefault(TimeZone.getTimeZone("America/New_York"));
        FakeConnection next = new FakeConnection(200,
                "{\"ok\":true,\"extension\":[{\"ok\":false}],\"duplicate\":true,\"id\":314,\"tag\":\"合成\"}");
        next.length = next.response.length;
        RelayClient.Result result = CLIENT.deliver(CONFIG, message);
        expect(result.success && result.duplicate && result.relayId == 314 && result.error.isEmpty(), "duplicate ACK");
        expect(next.closed && next.disconnected, "response closed");
        expect(Arrays.equals(first.request.toByteArray(), next.request.toByteArray()), "stable retry identity");
        String json = next.request.toString("UTF-8");
        JsonObject body = new Gson().fromJson(json, JsonObject.class);
        expect(body.get("received_at").getAsString().equals("2023-11-15 06:13:20"), "original local timestamp");
        expect(body.get("content").getAsString().equals(message.content), "UTF-8 and escaping");
        expect(!json.contains(CONFIG.apiKey), "key not in body");
        new FakeConnection(201, ACK);
        expect(CLIENT.deliver(CONFIG, message).success, "minimal success ACK");
    }

    private static void response() throws Exception {
        for (String malformed : new String[]{"", "[]", "not json", "{\"ok\":", "{\"ok\":\"true\"}",
                "{\"ok\":1}", "{\"ok\":null}", "{\"ok\":false,\"ok\":true}", ACK + ACK, ACK + " extra"}) {
            failed(new FakeConnection(200, malformed), "invalid_response");
        }
        failed(new FakeConnection(200, "{\"ok\":false}"), "server_not_ok");
        failed(new FakeConnection(200, "{\"nested\":{\"ok\":true}}"), "server_not_ok");
        FakeConnection broken = new FakeConnection(200, "{\"tag\":\"X\",\"ok\":true}");
        broken.response[8] = (byte) 0xff;
        failed(broken, "invalid_response");
        FakeConnection shortBody = new FakeConnection(200, ACK);
        shortBody.length = shortBody.response.length + 1;
        failed(shortBody, "invalid_response");
        FakeConnection longBody = new FakeConnection(200, ACK + " ");
        longBody.length = ACK.length();
        failed(longBody, "invalid_response");
        String padded = ACK + String.join("", Collections.nCopies(65_536 - ACK.length(), " "));
        new FakeConnection(200, padded);
        expect(CLIENT.deliver(CONFIG, message).success, "exact response limit");
        failed(new FakeConnection(200, padded + " "), "response_too_large");
        FakeConnection tooLarge = new FakeConnection(200, ACK);
        tooLarge.length = 65_537;
        failed(tooLarge, "response_too_large");
    }

    private static void transport() throws Exception {
        for (int status : new int[]{301, 307, 401, 403, 429, 503}) {
            failed(new FakeConnection(status, ACK), "http_" + status);
        }
        failed(new FakeConnection(-1, ACK), "invalid_response");
        String sensitive = message.content + CONFIG.apiKey;
        for (IOException failure : new IOException[]{
                new UnknownHostException(sensitive), new SSLException(sensitive), new IOException(sensitive)}) {
            FakeConnection fake = new FakeConnection(200, ACK);
            fake.error = failure;
            failed(fake, failure instanceof SSLException ? "tls_failed"
                    : failure instanceof UnknownHostException ? "dns_failed" : "network_failed");
        }
        active = null;
        CONFIG.endpoint = "http://relay.invalid/v1/messages";
        expect("endpoint_must_use_https".equals(CLIENT.deliver(CONFIG, message).error), "reject plaintext");
        CONFIG.endpoint = "https://account@relay.invalid/v1/messages";
        expect("invalid_endpoint".equals(CLIENT.deliver(CONFIG, message).error), "reject userinfo");
    }

    private static void failed(FakeConnection fake, String expected) {
        RelayClient.Result result = CLIENT.deliver(CONFIG, message);
        expect(!result.success && result.relayId == 0 && !result.duplicate, "failed delivery");
        expect(expected.equals(result.error), "sanitized error " + expected);
        expect(fake.disconnected, "connection released");
    }

    private static void expect(boolean condition, String label) {
        if (!condition) throw new AssertionError(label);
    }
}
