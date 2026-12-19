"""Host integration tests for real Android configuration/queue logic against temporary SQLite.

Run with a JDK: python android-outbox/host-tests/test_configuration.py
The content provider and Android Keystore are test doubles.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PACKAGE = "com.fortytwoo.smsoutbox"
SOURCES = ROOT / "src/main/java/com/fortytwoo/smsoutbox"


def classes():
    return {
        "android.app.Activity": "public class Activity { public static final int RESULT_OK=-1, RESULT_CANCELED=0; }",
        "android.content.Context": """public class Context {
            public static final String NOTIFICATION_SERVICE="notification", CONNECTIVITY_SERVICE="connectivity",
                POWER_SERVICE="power", TELEPHONY_SUBSCRIPTION_SERVICE="subscriptions";
            public Object getSystemService(String name){return null;}
            public static final int MODE_PRIVATE=0;
            public SharedPreferences getSharedPreferences(String name,int mode){return new SharedPreferences();}
            public ContentResolver getContentResolver(){return new ContentResolver();}
        }""",
        "android.content.ContentResolver": """import android.database.Cursor;
        import java.util.*;
        public class ContentResolver {
            public static String mode="ok";
            public static long received=1, id=100;
            public static Runnable duringScan;
            public static boolean idsOnly;
            public Cursor query(android.net.Uri u,String[] cols,String where,String[] args,String order){
                if (idsOnly && !Arrays.equals(cols,new String[]{"_id"}))
                    throw new AssertionError("STATUS requested more than IDs");
                if (mode.equals("denied")) throw new SecurityException("test provider unavailable");
                if (mode.equals("null") || (where!=null && mode.equals("null-scan"))) return null;
                if (mode.equals("empty")) return new Cursor(Collections.emptyList());
                if (where==null) return new Cursor(Collections.singletonList(new String[]{Long.toString(id)}));
                if (duringScan!=null) {Runnable action=duringScan;duringScan=null;action.run();}
                if (where.equals("_id > ? AND date >= ?")) {
                    if (received<Long.parseLong(args[1])) return new Cursor(Collections.emptyList());
                } else if (!where.equals("_id > ?")) throw new AssertionError("unexpected provider selection");
                if (id<=Long.parseLong(args[0])) return new Cursor(Collections.emptyList());
                return new Cursor(Collections.singletonList(new String[]{Long.toString(id),"test","fixture",
                        Long.toString(received),null}));
            }
        }""",
        "android.content.BroadcastReceiver": """public abstract class BroadcastReceiver {
            public int result; public String message;
            public abstract void onReceive(Context c, Intent i);
            public void setResult(int status,String message,Object extras){result=status;this.message=message;}
        }""",
        "android.content.Intent": """public class Intent {
            public Object cursor; public String endpoint; public String key="x".repeat(64);
            public String action="com.fortytwoo.smsoutbox.CONFIGURE";
            public String getAction(){return action;}
            public String getStringExtra(String k){return k.equals("endpoint") ? endpoint : key;}
            public boolean hasExtra(String k){return k.equals("bootstrap_after_id") && cursor!=null;}
            public long getLongExtra(String k,long fallback){return cursor instanceof Long ? (Long)cursor : fallback;}
        }""",
        "android.net.Uri": """public class Uri {
            public static Uri parse(String s){return new Uri();}
            public String getScheme(){return "https";}
        }""",
        "android.util.Log": """public class Log {
            public static int i(String t,String s){return 0;} public static int w(String t,String s){return 0;}
            public static int e(String t,String s){return 0;} public static int d(String t,String s){return 0;}
        }""",
        "android.telephony.SubscriptionManager": """public class SubscriptionManager {
            public SubscriptionInfo getActiveSubscriptionInfo(int id){return null;}
        }""",
        "android.telephony.SubscriptionInfo": """public class SubscriptionInfo {
            public int getSimSlotIndex(){return 0;} public CharSequence getCarrierName(){return "";}
            public String getNumber(){return "";}
        }""",
        "android.content.ContentValues": "public class ContentValues extends java.util.LinkedHashMap<String,Object> {}",
        "android.database.Cursor": """import java.util.List;
        public class Cursor implements AutoCloseable {
            private final List<String[]> rows; private int index=-1;
            public Cursor(List<String[]> rows){this.rows=rows;}
            public int getCount(){return rows.size();}
            public boolean moveToFirst(){index=0;return index<rows.size();}
            public boolean moveToNext(){return ++index<rows.size();}
            public boolean isNull(int col){return getString(col)==null;}
            public String getString(int col){return rows.get(index)[col];}
            public long getLong(int col){return Long.parseLong(getString(col));}
            public int getInt(int col){return Integer.parseInt(getString(col));}
            public void close(){}
        }""",
        "android.database.sqlite.SQLiteOpenHelper": """public abstract class SQLiteOpenHelper implements AutoCloseable {
            public static final SQLiteDatabase DB=new SQLiteDatabase();
            public SQLiteOpenHelper(android.content.Context c,String n,Object f,int v){
                try (android.database.Cursor q=DB.query("sqlite_master",new String[]{"name"},
                        "type='table' AND name='metadata'",null,null,null,null)){
                    if (!q.moveToFirst()) onCreate(DB);
                }
            }
            public SQLiteDatabase getWritableDatabase(){return DB;}
            public SQLiteDatabase getReadableDatabase(){return DB;}
            public void setWriteAheadLoggingEnabled(boolean b){}
            public void onConfigure(SQLiteDatabase db){}
            public abstract void onCreate(SQLiteDatabase db);
            public abstract void onUpgrade(SQLiteDatabase db,int a,int b);
            public void close(){}
        }""",
        "android.content.SharedPreferences": """public class SharedPreferences {
            public static final java.util.Map<String,String> fixture=new java.util.HashMap<>();
            public boolean contains(String key){return fixture.containsKey(key);}
            public String getString(String key,String fallback){return fixture.getOrDefault(key,fallback);}
            public Editor edit(){return new Editor();}
            public static class Editor {
                private final java.util.List<String> removed=new java.util.ArrayList<>();
                public Editor remove(String key){removed.add(key);return this;}
                public boolean commit(){for(String key:removed) fixture.remove(key);return true;}
            }
        }""",
        "android.util.Base64": """public class Base64 {
            public static final int NO_WRAP=2;
            public static String encodeToString(byte[] bytes,int flags){return java.util.Base64.getEncoder().encodeToString(bytes);}
            public static byte[] decode(String s,int flags){return java.util.Base64.getDecoder().decode(s);}
        }""",
        "android.security.keystore.KeyProperties": """public class KeyProperties {
            public static final String KEY_ALGORITHM_AES="AES", BLOCK_MODE_GCM="GCM", ENCRYPTION_PADDING_NONE="NoPadding";
            public static final int PURPOSE_ENCRYPT=1, PURPOSE_DECRYPT=2;
        }""",
        "android.security.keystore.KeyGenParameterSpec": """public class KeyGenParameterSpec
                implements java.security.spec.AlgorithmParameterSpec {
            public static class Builder {
                public Builder(String alias,int purposes){}
                public Builder setBlockModes(String value){return this;}
                public Builder setEncryptionPaddings(String value){return this;}
                public Builder setRandomizedEncryptionRequired(boolean value){return this;}
                public KeyGenParameterSpec build(){return new KeyGenParameterSpec();}
            }
        }""",
        PACKAGE + ".SmsEventReceiver": """class SmsEventReceiver {
            static int starts;
            static boolean restricted;
            static void start(android.content.Context c){
                starts++;
                if (restricted) throw new IllegalStateException("synthetic private detail");
            }
        }""",
    }


class HostCase(unittest.TestCase):
    fixture_sources = ("ConfigurationScenario",)
    production_sources = ("ConfigReceiver", "OutboxDatabase", "MessageRecord", "SmsScanner", "SecureConfig")
    scenario_class = "ConfigurationScenario"
    platform = None

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        files = [HERE / "fixtures" / name for name in ("SQLiteDatabase.java", "TestKeyStore.java")]
        for name, body in cls.stubs().items():
            path = cls.root.joinpath(*name.split(".")).with_suffix(".java")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("package " + name.rsplit(".", 1)[0] + ";\n" + body, encoding="utf-8")
            files.append(path)
        files += [SOURCES / (name + ".java") for name in cls.production_sources]
        files += [HERE / "fixtures" / (name + ".java") for name in cls.fixture_sources]
        cp = ["-cp", str(cls.platform)] if cls.platform else []
        subprocess.run(["javac", "-encoding", "UTF-8", *cp, "-d", cls.root, *files], check=True)

    @classmethod
    def stubs(cls):
        return classes()

    def scenario(self, *steps):
        cp = os.pathsep.join(str(p) for p in (self.root, self.platform) if p)
        with tempfile.TemporaryDirectory() as directory:
            for step in steps:
                subprocess.run(["java", "-Dtest.python=" + sys.executable,
                                "-Dtest.bridge=" + str(HERE / "sqlite_host.py"),
                                "-Dtest.db=" + str(Path(directory) / "synthetic.sqlite"),
                                "-cp", cp, PACKAGE + "." + self.scenario_class, step], check=True, timeout=45)


class ConfigurationTest(HostCase):
    def test_invalid_commands_do_not_overwrite_configuration_or_start_service(self):
        self.scenario("invalid-command")

    def test_saved_configuration_survives_service_start_restrictions(self):
        self.scenario("start-deferred")

    def test_status_only_reads_ids_and_distinguishes_unavailable_and_empty(self):
        self.scenario("status")

    def test_legacy_key_and_endpoint_binding_after_upgrade(self):
        self.scenario("endpoint-binding")

    def test_rotation_preserves_checkpoint_and_queue(self):
        self.scenario("rotation")

    def test_explicit_replay_preserves_queue(self):
        self.scenario("replay")

    def test_first_setup_preserves_broadcast_queue(self):
        self.scenario("first")

    def test_status_marks_null_scan_count_unknown(self):
        self.scenario("unknown-count")

    def test_failed_baseline_does_not_publish_credentials(self):
        for mode in ("denied", "null"):
            with self.subTest(mode=mode):
                self.scenario(mode)

    def test_positive_legacy_cursor_survives_unreadable_old_key(self):
        self.scenario("corrupt-legacy-key")

    def test_positive_high_water_survives_clock_correction(self):
        self.scenario("clock-corrected")

    def test_empty_snapshot_and_ambiguous_legacy_zero(self):
        for mode in ("empty", "legacy-zero"):
            with self.subTest(mode=mode):
                self.scenario(mode)

    def test_failed_publication_with_old_credentials_and_missing_cursor(self):
        for mode in ("seal-failed", "write-failed", "commit-failed"):
            with self.subTest(mode=mode):
                self.scenario(mode)

    def test_inflight_scan_cannot_overwrite_new_range_or_claim_new_queue(self):
        self.scenario("stale-scan")

    def test_writer_interruption_before_commit_survives_restart(self):
        self.scenario("interrupt-writer", "after-restart")

    def test_rolled_back_configuration_survives_process_restart(self):
        self.scenario("before-restart", "after-restart")


if __name__ == "__main__":
    unittest.main()
