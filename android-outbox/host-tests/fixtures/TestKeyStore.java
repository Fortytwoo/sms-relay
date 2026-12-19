package com.fortytwoo.smsoutbox;

import java.io.*;
import java.security.*;
import java.security.cert.Certificate;
import java.util.*;
import javax.crypto.spec.SecretKeySpec;

// In-memory AndroidKeyStore stand-in; SecureConfig and the AES-GCM implementation stay real.
// A fixed synthetic key lets independent JVMs reopen a test database after a restart.
public final class TestKeyStore extends KeyStoreSpi {
    static boolean unavailable;
    private final Key key = new SecretKeySpec(new byte[32], "AES");

    public static void install() {
        Provider provider = new Provider("OutboxHost", "1", "synthetic keystore") {};
        provider.put("KeyStore.AndroidKeyStore", TestKeyStore.class.getName());
        Security.addProvider(provider);
    }
    public KeyStore.Entry engineGetEntry(String alias, KeyStore.ProtectionParameter protection) {
        return new KeyStore.SecretKeyEntry((javax.crypto.SecretKey) key);
    }
    public Key engineGetKey(String alias, char[] password) { return key; }
    public boolean engineContainsAlias(String alias) { return true; }
    public boolean engineIsKeyEntry(String alias) { return true; }
    public void engineLoad(InputStream input, char[] password) throws IOException {
        if (unavailable) throw new IOException("synthetic keystore unavailable");
    }
    public Enumeration<String> engineAliases() { return Collections.enumeration(Collections.singleton("fixture")); }
    public int engineSize() { return 1; }
    public Date engineGetCreationDate(String alias) { return new Date(0); }
    public boolean engineIsCertificateEntry(String alias) { return false; }
    public Certificate[] engineGetCertificateChain(String alias) { return null; }
    public Certificate engineGetCertificate(String alias) { return null; }
    public String engineGetCertificateAlias(Certificate certificate) { return null; }
    public void engineDeleteEntry(String alias) { throw new UnsupportedOperationException(); }
    public void engineSetCertificateEntry(String alias, Certificate cert) { throw new UnsupportedOperationException(); }
    public void engineSetKeyEntry(String alias, Key k, char[] pwd, Certificate[] chain) { throw new UnsupportedOperationException(); }
    public void engineSetKeyEntry(String alias, byte[] k, Certificate[] chain) { throw new UnsupportedOperationException(); }
    public void engineStore(OutputStream stream, char[] pwd) { throw new UnsupportedOperationException(); }
}
