import android.app.Notification;
import android.content.*;
import android.content.pm.*;
import android.os.*;
import android.service.notification.*;
import android.view.*;
import android.widget.*;
import app.quietcharge.*;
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
@Config(manifest = Config.NONE, sdk = 27)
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
        app = shadowOf(RuntimeEnvironment.application);
        garmin.c = RuntimeEnvironment.application;
        PackageInfo p = new PackageInfo(); p.packageName = GCM; p.versionCode = 99999; p.applicationInfo = new ApplicationInfo(); p.applicationInfo.packageName = GCM; p.applicationInfo.name = "Connect"; p.applicationInfo.enabled = true;
        shadowOf(RuntimeEnvironment.application.getPackageManager()).addPackage(p);
        app.setComponentNameAndServiceForBindService(new ComponentName(GCM, "x"), garmin);
    }
    static String GarminLinkName() { return "app.quietcharge.GarminLink"; }

    static StatusBarNotification post(ForwardService s, String pkg, int id, String title, String text) {
        Notification n = new Notification.Builder(RuntimeEnvironment.application, "c").setSmallIcon(android.R.drawable.btn_star).setContentTitle(title).setContentText(text).setWhen(System.currentTimeMillis() + id).setCategory("msg").build();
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
        shadowOf(RuntimeEnvironment.application.getPackageManager()).removePackage(GCM);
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

    @Test public void screensOpenAndButtonsWork() {
        garmin.devices.add(new IQDevice(77L, "Forerunner 265"));
        MainActivity a = Robolectric.setupActivity(MainActivity.class);
        View root = a.findViewById(android.R.id.content);
        List<String> t = new ArrayList<>(); texts(root, t); System.out.println("SCREEN " + t);
        ArrayList<View> found = new ArrayList<>();
        root.findViewsWithText(found, "시계로 시험 알림 보내기", View.FIND_VIEWS_WITH_TEXT); assertEquals(1, found.size());
        found.get(0).performClick(); ShadowLooper.runUiThreadTasksIncludingDelayedTasks();
        assertEquals(1, garmin.sent.size());
        t.clear(); texts(root, t); System.out.println("AFTER " + t); assertTrue(t.toString(), t.toString().contains("시계와 시계 앱을 찾았어요"));
        assertTrue(t.toString().contains("성공"));
        for (String b : new String[]{"설정 열기", "앱 정보 열기", "제한 풀기", "알림을 보낼 앱 고르기", "다시 확인"}) {
            found.clear(); root.findViewsWithText(found, b, View.FIND_VIEWS_WITH_TEXT); assertFalse(b, found.isEmpty());
            for (View v : found) { v.performClick(); Intent i = shadowOf(a).getNextStartedActivity(); System.out.println(b + " -> " + (i == null ? "-" : i.getAction() + " " + i.getComponent())); }
        }
        Robolectric.setupActivity(AppsActivity.class);
    }
}
