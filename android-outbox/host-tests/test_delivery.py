"""Exercise the real receiver and service with synthetic Android events and a fake relay."""
import unittest

from test_configuration import HostCase, PACKAGE


class ServiceTest(HostCase):
    fixture_sources = ("ServiceScenario",)
    production_sources = ("OutboxDatabase", "MessageRecord", "SmsScanner", "SecureConfig",
                          "ReliableDeliveryService", "SmsEventReceiver", "BackoffPolicy")
    scenario_class = "ServiceScenario"

    @classmethod
    def stubs(cls):
        fixtures = super().stubs()
        del fixtures[PACKAGE + ".SmsEventReceiver"]
        fixtures.update({
            "android.Manifest": """public class Manifest {public static class permission {
                public static final String READ_SMS="read", RECEIVE_SMS="receive";
            }}""",
            "android.R": "public class R {public static class drawable {public static int stat_notify_sync;}}",
            "android.content.pm.PackageManager": "public class PackageManager {public static int PERMISSION_GRANTED=0;}",
            "android.content.Context": """public class Context {
                public static final String NOTIFICATION_SERVICE="notification", CONNECTIVITY_SERVICE="connectivity",
                    POWER_SERVICE="power", TELEPHONY_SUBSCRIPTION_SERVICE="subscriptions", USER_SERVICE="user";
                public static final int MODE_PRIVATE=0;
                public static boolean restricted;
                public static int starts;
                public static String denied="";
                public Object getSystemService(String name){
                    if (NOTIFICATION_SERVICE.equals(name)) return new android.app.NotificationManager();
                    if (USER_SERVICE.equals(name)) return new android.os.UserManager();
                    if (CONNECTIVITY_SERVICE.equals(name)) return new android.net.ConnectivityManager();
                    return null;
                }
                public void startForegroundService(Intent service){
                    starts++;
                    if (restricted) throw new IllegalStateException("background start restricted");
                }
                public String getPackageName(){return "test";}
                public int checkSelfPermission(String name){return denied.equals(name) ? -1 : 0;}
                public SharedPreferences getSharedPreferences(String name,int mode){return new SharedPreferences();}
                public ContentResolver getContentResolver(){return new ContentResolver();}
            }""",
            "android.content.Intent": """public class Intent {
                public static final String ACTION_BOOT_COMPLETED="boot", ACTION_USER_UNLOCKED="unlock",
                    ACTION_MY_PACKAGE_REPLACED="upgrade";
                public String action;
                public Intent(Context c,Class<?> type){}
                public Intent(String action, android.net.Uri uri){this.action=action;}
                public String getAction(){return action;}
                public void setAction(String s){action=s;}
                public int getIntExtra(String s,int fallback){return fallback;}
            }""",
            "android.provider.Settings": """public class Settings {
                public static final String ACTION_APPLICATION_DETAILS_SETTINGS="settings";
            }""",
            "android.net.Uri": """public class Uri {
                public static Uri parse(String s){return new Uri();}
                public static Uri fromParts(String a,String b,String c){return new Uri();}
            }""",
            "android.provider.Telephony": """import android.telephony.SmsMessage;
                public class Telephony {public static class Sms {public static class Intents {
                    public static final String SMS_RECEIVED_ACTION="sms";
                    public static SmsMessage[] parts;
                    public static SmsMessage[] getMessagesFromIntent(android.content.Intent i){return parts;}
                }}}""",
            "android.telephony.SubscriptionManager": """public class SubscriptionManager {
                public static final String EXTRA_SUBSCRIPTION_INDEX="index";
                public SubscriptionInfo getActiveSubscriptionInfo(int id){return null;}
            }""",
            "android.telephony.SmsMessage": """public class SmsMessage {
                String body;
                public SmsMessage(String text){body=text;}
                public String getMessageBody(){return body;}
                public String getOriginatingAddress(){return "fixture";}
                public long getTimestampMillis(){return 1234L;}
            }""",
            "android.os.UserManager": """public class UserManager {
                public static boolean locked;
                public boolean isUserUnlocked(){return !locked;}
            }""",
            "android.os.IBinder": "public interface IBinder {}",
            "android.os.PowerManager": """public class PowerManager {
                public static final int PARTIAL_WAKE_LOCK=1;
                public WakeLock newWakeLock(int type,String tag){return new WakeLock();}
                public static class WakeLock {
                    public void setReferenceCounted(boolean value){} public void acquire(long timeout){}
                    public boolean isHeld(){return true;} public void release(){}
                }
            }""",
            "android.os.SystemClock": """public class SystemClock {
                public static long elapsedRealtime(){return System.nanoTime()/1000000L;}
            }""",
            "android.app.PendingIntent": """public class PendingIntent {
                public static final int FLAG_IMMUTABLE=1;
                public static PendingIntent getActivity(android.content.Context c,int id,android.content.Intent i,int flags){
                    if (flags!=FLAG_IMMUTABLE || !"settings".equals(i.action)) throw new AssertionError();
                    return new PendingIntent();
                }
            }""",
            "android.app.Notification": """public class Notification {
                public static final int VISIBILITY_SECRET=-1;
                public String text; public int visibility; public PendingIntent action;
                public static class Builder {
                    Notification n=new Notification();
                    public Builder(android.content.Context c,String channel){}
                    public Builder setSmallIcon(int id){return this;}
                    public Builder setContentTitle(String s){return this;}
                    public Builder setContentText(String s){n.text=s;return this;}
                    public Builder setVisibility(int i){n.visibility=i;return this;}
                    public Builder setOngoing(boolean value){return this;}
                    public Builder setOnlyAlertOnce(boolean value){return this;}
                    public Builder setContentIntent(PendingIntent a){n.action=a;return this;}
                    public Notification build(){return n;}
                }
            }""",
            "android.app.NotificationManager": """public class NotificationManager {
                public static final int IMPORTANCE_LOW=1;
                public static Notification last;
                public static boolean denied;
                public void createNotificationChannel(NotificationChannel c){}
                public void notify(int id,Notification n){
                    if (denied) throw new SecurityException();
                    if (n.visibility!=Notification.VISIBILITY_SECRET || n.text.contains("fixture"))
                        throw new AssertionError("notification privacy");
                    last=n;
                }
            }""",
            "android.app.NotificationChannel": """public class NotificationChannel {
                public NotificationChannel(String id,String name,int importance){}
                public void setDescription(String description){}
            }""",
            "android.app.Service": """public class Service extends android.content.Context {
                public static final int START_STICKY=1, START_NOT_STICKY=2;
                public void onCreate(){} public void onDestroy(){} public void stopSelf(){}
                public android.os.IBinder onBind(android.content.Intent i){return null;}
                public int onStartCommand(android.content.Intent i,int f,int id){return 0;}
                public void startForeground(int id,Notification n){}
            }""",
            "android.net.Network": "public class Network {}",
            "android.net.ConnectivityManager": """public class ConnectivityManager {
                public static boolean offline;
                public static NetworkCallback registered;
                public Network getActiveNetwork(){return offline ? null : new Network();}
                public NetworkCapabilities getNetworkCapabilities(Network n){return new NetworkCapabilities();}
                public void registerDefaultNetworkCallback(NetworkCallback c){registered=c;}
                public void unregisterNetworkCallback(NetworkCallback c){if (registered==c) registered=null;}
                public static class NetworkCallback {
                    public void onAvailable(Network n){}
                    public void onCapabilitiesChanged(Network n,NetworkCapabilities c){}
                }
            }""",
            "android.net.NetworkCapabilities": """public class NetworkCapabilities {
                public static final int NET_CAPABILITY_INTERNET=12, NET_CAPABILITY_VALIDATED=16;
                public boolean hasCapability(int value){return true;}
            }""",
            PACKAGE + ".RelayClient": """class RelayClient {
                static final java.util.List<Long> received=new java.util.ArrayList<>();
                static final java.util.List<String> endpoints=new java.util.ArrayList<>();
                static final java.util.List<Long> times=new java.util.ArrayList<>();
                static String failure="";
                static Runnable duringSend;
                static class Result {boolean success=failure.isEmpty(); String error=failure;}
                Result deliver(SecureConfig.Value config,MessageRecord m){
                    times.add(android.os.SystemClock.elapsedRealtime());
                    received.add(m.smsId);endpoints.add(config.endpoint);
                    if (duringSend!=null) {Runnable action=duringSend;duringSend=null;action.run();}
                    return new Result();
                }
            }""",
        })
        return fixtures

    def test_pending_ack_and_scan_recovery(self):
        self.scenario("denied")

    def test_reconfiguration_during_scan_discards_stale_results_and_claims(self):
        self.scenario("overlap")

    def test_rotation_interrupts_old_batch(self):
        self.scenario("rotate")

    def test_offline_recovery_and_notification_denial(self):
        self.scenario("offline")

    def test_broadcast_requires_configuration_and_survives_restricted_start(self):
        self.scenario("broadcast")

    def test_failure_respects_backoff(self):
        self.scenario("retry")

    def test_reconfiguration_retries_authentication_failures_after_normal_spacing(self):
        self.scenario("rotate-after-rejection")

    def test_lifecycle_and_validated_network_callback(self):
        self.scenario("lifecycle")

    def test_scan_rollback_does_not_block_existing_pending(self):
        self.scenario("rollback")

    def test_rejected_old_credential_does_not_delay_rotated_key(self):
        self.scenario("rotate-failed")


if __name__ == "__main__":
    unittest.main()
