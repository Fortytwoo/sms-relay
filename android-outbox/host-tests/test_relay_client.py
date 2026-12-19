"""Exercise RelayClient offline, substituting the SDK's Gson streams for android.util."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HOST = Path(__file__).resolve().parent
SOURCE = HOST.parent / "src/main/java/com/fortytwoo/smsoutbox"


class RelayClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sdk = Path(os.getenv("ANDROID_HOME") or os.getenv("ANDROID_SDK_ROOT") or Path.home() / "Android/Sdk")
        jars = sorted((sdk / "cmdline-tools").glob("*/lib/external/com/google/code/gson/gson/*/gson-*.jar"))
        if not jars:
            raise unittest.SkipTest("Android SDK command-line tools with Gson are required")

        temp = tempfile.TemporaryDirectory(prefix="relay-client-")
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        cls.classpath = os.pathsep.join((temp.name, str(jars[-1])))
        source = (SOURCE / "RelayClient.java").read_text(encoding="utf-8")
        (root / "RelayClient.java").write_text(
            source.replace("import android.util.Json", "import com.google.gson.stream.Json"),
            encoding="utf-8",
        )
        (root / "Build.java").write_text(
            'package android.os; public class Build { public static final String MANUFACTURER="test", MODEL="fake"; }',
            encoding="utf-8",
        )
        subprocess.run([
            "javac", "-encoding", "UTF-8", "--release", "8", "-Xlint:-options", "-cp", cls.classpath, "-d", temp.name,
            root / "RelayClient.java", root / "Build.java", SOURCE / "MessageRecord.java",
            HOST / "fixtures/RelayClientScenario.java",
        ], check=True, timeout=90)

    def scenario(self, name):
        subprocess.run([
            "java", "-cp", self.classpath, "com.fortytwoo.smsoutbox.RelayClientScenario", name,
        ], check=True, timeout=60)

    def test_ack_and_retry_across_time_zones(self):
        self.scenario("retry")

    def test_malformed_or_oversized_response_never_acknowledges(self):
        self.scenario("response")

    def test_transport_errors_and_sensitive_data(self):
        self.scenario("transport")
