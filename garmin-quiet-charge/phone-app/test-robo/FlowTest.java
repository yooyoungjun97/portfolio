import android.app.Notification;
import android.content.*;
import android.content.pm.*;
import android.os.*;
import android.service.notification.*;
import android.view.*;
import android.widget.*;
import app.quietcharge.*;
import android.provider.Settings;
import com.garmin.android.apps.connectmobile.connectiq.IConnectIQService;
import com.garmin.android.connectiq.*;
import com.garmin.monkeybrains.serialization.Serializer;
import java.util.*;
import org.junit.*;
import org.junit.runner.RunWith;
import org.robolectric.*;
import org.robolectric.annotation.Config;
import org.robolectric.shadows.*;
import static org.junit.Assert.*;
import static org.robolectric.Shadows.shadowOf;

/** 가짜 가민 커넥트를 붙여, 실제 가민 라이브러리를 거쳐 알림이 나가는지 본다. */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34, qualifiers = "ko-rKR-w412dp-h892dp-xxhdpi")
public class FlowTest {
    static final String GCM = "com.garmin.android.apps.connectmobile";
    static class Garmin extends IConnectIQService.Stub {
        List<IQDevice> devices = new ArrayList<>();
        List<Object> sent = new ArrayList<>();
        String status = "SUCCESS", appId, pkg, action;
        Context c; boolean mute, hasApp = true;
        public boolean openStore(String s) { return false; }
        public List<IQDevice> getConnectedDevices() { return devices; }
        public List<IQDevice> getKnownDevices() { return devices; }
        public int getStatus(IQDevice d) { return 0; }
        public void getApplicationInfo(String a, String b, IQDevice d, String id) {
            Intent i = new Intent(b); i.setPackage(a); if (!ConnectIQ.APPLICATION_INFO.equals(b)) { i = new Intent(a); i.setPackage(b); }
            i.putExtra(ConnectIQ.EXTRA_REMOTE_DEVICE, d); i.putExtra(ConnectIQ.EXTRA_APPLICATION_ID, id); i.putExtra(ConnectIQ.EXTRA_APPLICATION_VERSION, hasApp ? 2 : 65535);
            c.sendBroadcast(i);
        }
        public void openApplication(String a, String b, IQDevice d, IQApp p) { }
        public void sendMessage(IQMessage m, IQDevice d, IQApp p) {
            try { sent.addAll(IQMessageHelperProxy.read(m)); } catch (Throwable t) { throw new RuntimeException(t); }
            appId = p.getApplicationId(); pkg = m.notificationPackage; action = m.notificationAction;
            Intent i = new Intent(m.notificationAction); i.setPackage(m.notificationPackage);
            if (mute) return; i.putExtra(ConnectIQ.EXTRA_REMOTE_DEVICE, d);
            i.putExtra(ConnectIQ.EXTRA_REMOTE_APPLICATION, p);
            i.putExtra(ConnectIQ.EXTRA_APPLICATION_ID, p.getApplicationId()); i.putExtra(ConnectIQ.EXTRA_STATUS, ConnectIQ.IQMessageStatus.valueOf(status).ordinal());
            c.sendBroadcast(i);
        }
        public void sendImage(IQMessage m, IQDevice d, IQApp p) { }
        public void registerApp(IQApp a, String b, String c) { }
        public void sendTransientMessage(IQMessage m, IQDevice d, IQApp p) { sendMessage(m, d, p); }
        public String getPartNumber(IQDevice d) { return ""; }
        public List<IQDevice> getLinkedCompanionDevices() { return devices; }
        public void unregisterApp(IQApp a, String b) { }
        public void registerAppWithBindingService(String a, String b, String c) { }
        public void unregisterAppWithBindingService(String a, String b) { }
    }
    static Object plain(Object o) {
        if (o instanceof com.garmin.monkeybrains.serialization.MonkeyType) o = ((com.garmin.monkeybrains.serialization.MonkeyType<?>) o).toJava();
        if (o instanceof List) { List<Object> l = new ArrayList<>(); for (Object x : (List<?>) o) l.add(plain(x)); return l; }
        return o;
    }
    static class IQMessageHelperProxy {
        static List<Object> read(IQMessage m) throws Exception {
            List<Object> out = new ArrayList<>();
            for (com.garmin.monkeybrains.serialization.MonkeyType<?> t : Serializer.deserialize(m.messageData)) out.add(plain(t));
            return out;
        }
    }

    Garmin garmin = new Garmin();
    ShadowApplication app;

    @Before public void up() throws Exception {
        for (Object[] f : new Object[][]{{GarminLinkName(), "instance"}, {"app.quietcharge.Forwarder", "outbox"}, {"com.garmin.android.connectiq.ConnectIQ", "sInstance"}, {"com.garmin.android.connectiq.ConnectIQ", "sConnectType"}}) {
            java.lang.reflect.Field x = Class.forName((String) f[0]).getDeclaredField((String) f[1]); x.setAccessible(true); x.set(null, null);
        }
        app = shadowOf((android.app.Application) RuntimeEnvironment.getApplication());
        garmin.c = RuntimeEnvironment.getApplication();
        PackageInfo p = new PackageInfo(); p.packageName = GCM; p.versionCode = 99999; p.applicationInfo = new ApplicationInfo(); p.applicationInfo.packageName = GCM; p.applicationInfo.name = "Connect"; p.applicationInfo.enabled = true; p.applicationInfo.flags |= ApplicationInfo.FLAG_INSTALLED;
        shadowOf(RuntimeEnvironment.getApplication().getPackageManager()).installPackage(p);
        app.setComponentNameAndServiceForBindService(new ComponentName(GCM, "x"), garmin);
    }
    static String GarminLinkName() { return "app.quietcharge.GarminLink"; }

    static StatusBarNotification post(ForwardService s, String pkg, int id, String title, String text) {
        Notification n = new Notification.Builder(RuntimeEnvironment.getApplication(), "c").setSmallIcon(android.R.drawable.btn_star).setContentTitle(title).setContentText(text).setWhen(System.currentTimeMillis() + id).setCategory("msg").build();
        StatusBarNotification b = new StatusBarNotification(pkg, pkg, id, null, 1, 1, 0, n, android.os.Process.myUserHandle(), System.currentTimeMillis());
        s.onNotificationPosted(b, null);
        ShadowLooper.runUiThreadTasksIncludingDelayedTasks();
        return b;
    }

    @Test public void notificationReachesTheWatch() {
        garmin.devices.add(new IQDevice(77L, "Forerunner 265"));
        ForwardService s = Robolectric.setupService(ForwardService.class);
        post(s, "com.kakao.talk", 1, "엄마", "저녁 먹자😀");
        System.out.println("SENT " + garmin.sent + " to " + garmin.appId);
        assertEquals(1, garmin.sent.size());
        List<?> m = (List<?>) garmin.sent.get(0);
        assertEquals(5, m.size()); assertEquals(1, m.get(0)); assertEquals("엄마", m.get(3)); assertEquals("저녁 먹자", m.get(4));
        post(s, "com.kakao.talk", 2, "엄마", "어디야");
        assertEquals("두 번째도 나가야 한다", 2, garmin.sent.size());
    }

    @Test public void noWatchThenWatchComesBack() {
        ForwardService s = Robolectric.setupService(ForwardService.class);
        post(s, "com.kakao.talk", 1, "엄마", "없음");
        assertEquals(0, garmin.sent.size());
        garmin.devices.add(new IQDevice(77L, "Forerunner 265"));
        post(s, "com.kakao.talk", 2, "엄마", "이제 옴");
        assertEquals(1, garmin.sent.size());
    }

    @Test public void noGarminConnectDoesNotCrash() {
        shadowOf(RuntimeEnvironment.getApplication().getPackageManager()).removePackage(GCM);
        ForwardService s = Robolectric.setupService(ForwardService.class);
        post(s, "com.kakao.talk", 1, "엄마", "x");
        assertEquals(0, garmin.sent.size());
    }

    @Test public void silentGarminDoesNotBlockTheNextOne() {
        garmin.mute = true; garmin.devices.add(new IQDevice(77L, "Forerunner 265"));
        ForwardService s = Robolectric.setupService(ForwardService.class);
        post(s, "com.kakao.talk", 1, "엄마", "하나"); post(s, "com.kakao.talk", 2, "아빠", "둘");
        assertEquals(2, garmin.sent.size());
    }

    static void texts(View v, List<String> out) {
        if (v instanceof TextView && v.getVisibility() == View.VISIBLE) out.add(((TextView) v).getText().toString());
        if (v instanceof ViewGroup) for (int i = 0; i < ((ViewGroup) v).getChildCount(); i++) texts(((ViewGroup) v).getChildAt(i), out);
    }

    static View find(View root, String text) {
        for (View v : all(root)) if (v instanceof TextView && v.getContentDescription() != null && v.getContentDescription().toString().equals(text)) return v;
        return null;
    }
    static List<View> all(View v) {
        List<View> l = new ArrayList<>(); l.add(v);
        if (v instanceof ViewGroup) for (int i = 0; i < ((ViewGroup) v).getChildCount(); i++) l.addAll(all(((ViewGroup) v).getChildAt(i)));
        return l;
    }
    static void tap(View v) { while (!v.hasOnClickListeners()) v = (View) v.getParent(); v.performClick(); ShadowLooper.runUiThreadTasksIncludingDelayedTasks(); }
    String tapGoes(MainActivity a, String text) { View v = find(a.findViewById(android.R.id.content), text); assertNotNull(text, v); tap(v); Intent i = shadowOf(a).getNextStartedActivity(); return i == null ? "-" : String.valueOf(i.getAction()) + (i.getComponent() == null ? "" : " " + i.getComponent().getShortClassName()); }

    @Test public void setupToEverydayAndEveryButton() {
        Context c = RuntimeEnvironment.getApplication();
        garmin.devices.add(new IQDevice(77L, "Forerunner 265"));
        Settings.Secure.putString(c.getContentResolver(), "enabled_notification_listeners", GCM + "/x.Y");
        MainActivity a = Robolectric.setupActivity(MainActivity.class);
        ShadowLooper.runUiThreadTasksIncludingDelayedTasks();
        View root = a.findViewById(android.R.id.content);
        assertNotNull(find(root, "4단계 남았어요"));
        assertEquals("android.settings.NOTIFICATION_LISTENER_DETAIL_SETTINGS", tapGoes(a, "허용하러 가기"));
        assertEquals("android.settings.APPLICATION_DETAILS_SETTINGS", tapGoes(a, "앱 정보"));
        Settings.Secure.putString(c.getContentResolver(), "enabled_notification_listeners", GCM + "/x.Y:" + c.getPackageName() + "/app.quietcharge.ForwardService");
        tap(find(root, "시계 연결")); tap(find(root, "시계 연결"));
        assertEquals("android.settings.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS", tapGoes(a, "제한 풀기"));
        shadowOf((PowerManager) c.getSystemService(Context.POWER_SERVICE)).setIgnoringBatteryOptimizations(c.getPackageName(), true);
        tap(find(root, "시계 연결")); tap(find(root, "시계 연결"));
        List<View> tests = new ArrayList<>(); for (View v : all(root)) if (v instanceof TextView && "시험 알림 보내기".contentEquals(v.getContentDescription() == null ? "" : v.getContentDescription()) && v.hasOnClickListeners()) tests.add(v);
        assertEquals(1, tests.size()); tap(tests.get(0));
        assertEquals(1, garmin.sent.size());
        assertNotNull(find(root, "한 단계만 남았어요"));
        assertEquals("android.settings.ACTION_NOTIFICATION_LISTENER_SETTINGS", tapGoes(a, "끄러 가기"));
        Settings.Secure.putString(c.getContentResolver(), "enabled_notification_listeners", c.getPackageName() + "/app.quietcharge.ForwardService");
        a = Robolectric.setupActivity(MainActivity.class); ShadowLooper.runUiThreadTasksIncludingDelayedTasks(); root = a.findViewById(android.R.id.content);
        assertNotNull(find(root, "잘 작동하고 있어요"));
        assertEquals("null .AppsActivity", tapGoes(a, "알림을 보낼 앱").replace("app.quietcharge", ""));
        SharedPreferences p = c.getSharedPreferences("settings", 0);
        tap(find(root, "전화도 보내기")); assertTrue(p.getBoolean("calls", false));
        tap(find(root, "시계로 알림 보내기")); assertFalse(p.getBoolean("enabled", true)); assertNotNull(find(root, "알림 보내기를 꺼 뒀어요"));
        tap(find(root, "시계로 알림 보내기")); assertTrue(p.getBoolean("enabled", false)); assertNotNull(find(root, "잘 작동하고 있어요"));
        tap(find(root, "연결 설정")); assertNotNull(find(root, "배터리 제한 풀기"));
        garmin.devices.clear();
        a = Robolectric.setupActivity(MainActivity.class); ShadowLooper.runUiThreadTasksIncludingDelayedTasks(); root = a.findViewById(android.R.id.content);
        assertNotNull(find(root, "시계와 연결이 끊겼어요"));
        garmin.devices.add(new IQDevice(77L, "Forerunner 265")); tap(find(root, "다시 확인"));
        assertNotNull(find(root, "잘 작동하고 있어요"));
    }

    @Test public void updateFromOldVersionKeepsSettings() {
        Context c = RuntimeEnvironment.getApplication();
        c.getSharedPreferences("settings", 0).edit().putBoolean("calls", true).putStringSet("blocked", new HashSet<>(Arrays.asList("x"))).putLong("lastAt", System.currentTimeMillis()).putInt("lastResult", 0).commit();
        Settings.Secure.putString(c.getContentResolver(), "enabled_notification_listeners", c.getPackageName() + "/app.quietcharge.ForwardService");
        shadowOf((PowerManager) c.getSystemService(Context.POWER_SERVICE)).setIgnoringBatteryOptimizations(c.getPackageName(), true);
        garmin.devices.add(new IQDevice(77L, "Forerunner 265"));
        MainActivity a = Robolectric.setupActivity(MainActivity.class); ShadowLooper.runUiThreadTasksIncludingDelayedTasks();
        View root = a.findViewById(android.R.id.content);
        assertNotNull(find(root, "잘 작동하고 있어요")); assertNotNull(find(root, "1개 앱 끔"));
        assertTrue(c.getSharedPreferences("settings", 0).getBoolean("calls", false));
    }

    @Test public void appListTurnsAppsOffAndOn() throws Exception {
        Context c = RuntimeEnvironment.getApplication();
        ActivityInfo i = new ActivityInfo(); i.packageName = "com.kakao.talk"; i.name = "x.Main"; i.exported = true; i.applicationInfo = new ApplicationInfo(); i.applicationInfo.packageName = i.packageName; i.applicationInfo.nonLocalizedLabel = "카카오톡";
        shadowOf(c.getPackageManager()).addOrUpdateActivity(i);
        IntentFilter f = new IntentFilter(Intent.ACTION_MAIN); f.addCategory(Intent.CATEGORY_LAUNCHER);
        shadowOf(c.getPackageManager()).addIntentFilterForActivity(new ComponentName(i.packageName, i.name), f);
        AppsActivity a = Robolectric.setupActivity(AppsActivity.class);
        ListView l = (ListView) ((ViewGroup) a.findViewById(android.R.id.content)).getChildAt(0);
        for (int n = 0; n < 40 && l.getAdapter() == null; n++) { Thread.sleep(50); ShadowLooper.runUiThreadTasksIncludingDelayedTasks(); }
        assertEquals(2, l.getAdapter().getCount());
        View row = l.getAdapter().getView(1, null, l); assertEquals("카카오톡, 켜짐", row.getContentDescription().toString());
        l.performItemClick(row, 1, 1); assertEquals(Collections.singleton("com.kakao.talk"), c.getSharedPreferences("settings", 0).getStringSet("blocked", null));
        l.performItemClick(row, 1, 1); assertTrue(c.getSharedPreferences("settings", 0).getStringSet("blocked", null).isEmpty());
    }
}
