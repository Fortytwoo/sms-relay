package com.fortytwoo.smsoutbox;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.net.URI;
import java.net.URISyntaxException;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.KeyStoreException;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

final class SecureConfig {
    private static final String PREFS = "reliable_delivery_config";
    private static final String ENDPOINT = "endpoint";
    private static final String ENCRYPTED_API_KEY = "api_key_ciphertext";
    private static final String KEY_ALIAS = "sms_reliable_outbox_api_key";
    private static final String BOUND_KEY_PREFIX = "v2:";

    static final class Value {
        final String endpoint;
        final String apiKey;

        Value(String endpoint, String apiKey) {
            this.endpoint = endpoint;
            this.apiKey = apiKey;
        }
    }

    private SecureConfig() {
    }

    static boolean validEndpoint(String endpoint) {
        if (endpoint == null) return false;
        try {
            URI uri = new URI(endpoint);
            return "https".equalsIgnoreCase(uri.getScheme()) && uri.getHost() != null
                    && uri.getRawUserInfo() == null && uri.getRawFragment() == null
                    && !uri.getRawAuthority().endsWith(":")
                    && uri.getPort() != 0 && uri.getPort() <= 65535;
        } catch (URISyntaxException invalid) {
            return false;
        }
    }

    static boolean validApiKey(String apiKey) {
        if (apiKey == null || apiKey.length() != 64) return false;
        for (int i = 0; i < apiKey.length(); i++) {
            char c = apiKey.charAt(i);
            if (c < '!' || c > '~') return false;
        }
        return true;
    }

    static String seal(String endpoint, String apiKey) throws Exception {
        byte[] encrypted = encrypt(apiKey.getBytes(StandardCharsets.UTF_8), endpoint);
        return BOUND_KEY_PREFIX + Base64.encodeToString(encrypted, Base64.NO_WRAP);
    }

    // Run only after the SQLite transaction commits. Recreating a lost database must
    // not reactivate a retired endpoint, and unrelated preferences must survive.
    static boolean retireLegacy(Context context) {
        try {
            SharedPreferences prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            if (!prefs.contains(ENDPOINT) && !prefs.contains(ENCRYPTED_API_KEY)) return true;
            return prefs.edit().remove(ENDPOINT).remove(ENCRYPTED_API_KEY).commit();
        } catch (RuntimeException unavailable) {
            return false;
        }
    }

    // A temporarily locked Keystore must not prevent an already configured device from
    // persisting an incoming broadcast. Only delivery needs to decrypt the stored key.
    static boolean isConfigured(Context context, OutboxDatabase.State state) {
        if (!state.generation.isEmpty()) {
            return state.endpoint != null && !state.endpoint.isEmpty()
                    && state.sealedKey != null && !state.sealedKey.isEmpty();
        }
        if (state.endpoint != null || state.sealedKey != null) return false;
        SharedPreferences preferences = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        return preferences.contains(ENDPOINT) && preferences.contains(ENCRYPTED_API_KEY);
    }

    static Value load(Context context, OutboxDatabase.State state) {
        try {
            String endpoint = state.endpoint;
            String encoded = state.sealedKey;
            if (state.generation.isEmpty()) {
                // Only pre-upgrade devices use preferences. Never revive stale credentials
                // if the atomic record exists but is incomplete or cannot be decrypted.
                if (endpoint != null || encoded != null) return null;
                SharedPreferences preferences = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
                endpoint = preferences.getString(ENDPOINT, "");
                encoded = preferences.getString(ENCRYPTED_API_KEY, "");
            }
            if (!validEndpoint(endpoint) || encoded == null || encoded.isEmpty()) return null;
            boolean bound = !state.generation.isEmpty();
            if (bound && !encoded.startsWith(BOUND_KEY_PREFIX)) return null;
            if (bound) encoded = encoded.substring(BOUND_KEY_PREFIX.length());
            byte[] key = decrypt(Base64.decode(encoded, Base64.NO_WRAP), bound ? endpoint : null);
            String apiKey = new String(key, StandardCharsets.UTF_8);
            return validApiKey(apiKey) ? new Value(endpoint, apiKey) : null;
        } catch (Exception ignored) {
            return null;
        }
    }

    private static synchronized SecretKey key(boolean create) throws Exception {
        KeyStore keyStore = KeyStore.getInstance("AndroidKeyStore");
        keyStore.load(null);
        if (!keyStore.containsAlias(KEY_ALIAS)) {
            if (!create) throw new KeyStoreException("missing_configuration_key");
            KeyGenerator generator = KeyGenerator.getInstance(
                    KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
            generator.init(new KeyGenParameterSpec.Builder(
                    KEY_ALIAS,
                    KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setRandomizedEncryptionRequired(true)
                    .build());
            generator.generateKey();
        }
        return ((KeyStore.SecretKeyEntry) keyStore.getEntry(KEY_ALIAS, null)).getSecretKey();
    }

    private static byte[] encrypt(byte[] plaintext, String endpoint) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key(true));
        cipher.updateAAD(endpoint.getBytes(StandardCharsets.UTF_8));
        byte[] iv = cipher.getIV();
        byte[] ciphertext = cipher.doFinal(plaintext);
        byte[] result = new byte[1 + iv.length + ciphertext.length];
        result[0] = (byte) iv.length;
        System.arraycopy(iv, 0, result, 1, iv.length);
        System.arraycopy(ciphertext, 0, result, 1 + iv.length, ciphertext.length);
        return result;
    }

    private static byte[] decrypt(byte[] encrypted, String endpoint) throws Exception {
        int ivLength = encrypted.length == 0 ? 0 : encrypted[0] & 0xff;
        if (ivLength < 12 || encrypted.length <= 1 + ivLength) {
            throw new IllegalArgumentException("invalid_encrypted_configuration");
        }
        byte[] iv = new byte[ivLength];
        byte[] ciphertext = new byte[encrypted.length - 1 - ivLength];
        System.arraycopy(encrypted, 1, iv, 0, ivLength);
        System.arraycopy(encrypted, 1 + ivLength, ciphertext, 0, ciphertext.length);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key(false), new GCMParameterSpec(128, iv));
        if (endpoint != null) cipher.updateAAD(endpoint.getBytes(StandardCharsets.UTF_8));
        return cipher.doFinal(ciphertext);
    }
}

