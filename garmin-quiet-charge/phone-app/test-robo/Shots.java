import android.content.*;
import android.graphics.*;
import android.graphics.drawable.*;
import android.os.*;
import android.view.*;
import app.quietcharge.*;
import java.io.*;
import java.util.*;
import org.junit.*;
import org.junit.runner.RunWith;
import org.robolectric.*;
import org.robolectric.annotation.*;
import org.robolectric.shadows.*;

/** 실제 안드로이드 14 그리기 코드로 화면 그림을 만든다. */
@RunWith(RobolectricTestRunner.class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = 34)
public class Shots {
    static final String DAY = "ko-rKR-w412dp-h892dp-port-notnight-xxhdpi", NIGHT = "ko-rKR-w412dp-h892dp-port-night-xxhdpi";
    static final String OUT = System.getProperty("shots");

    static Object field(Object o, String n) throws Exception { java.lang.reflect.Field f = o.getClass().getDeclaredField(n); f.setAccessible(true); return f.get(o); }

    void shoot(String quals, String name, boolean access, int watch, boolean battery, int lastResult, boolean garminOn, boolean done, boolean open, String note, int hour) throws Exception {
        RuntimeEnvironment.setQualifiers(quals);
        Context c = RuntimeEnvironment.getApplication();
        Calendar t = Calendar.getInstance(); t.set(Calendar.HOUR_OF_DAY, hour); t.set(Calendar.MINUTE, 24);
        SharedPreferences.Editor e = c.getSharedPreferences("settings", 0).edit().clear();
        if (lastResult >= 0) e.putLong("lastAt", t.getTimeInMillis()).putInt("lastResult", lastResult).putBoolean("everOk", true);
        e.putBoolean("setupDone", done).putBoolean("calls", done).commit();
        String l = (access ? "app.quietcharge/app.quietcharge.ForwardService:" : "") + (garminOn ? "com.garmin.android.apps.connectmobile/x.Y" : "");
        android.provider.Settings.Secure.putString(c.getContentResolver(), "enabled_notification_listeners", l);
        Shadows.shadowOf((PowerManager) c.getSystemService(Context.POWER_SERVICE)).setIgnoringBatteryOptimizations(c.getPackageName(), battery);
        android.content.pm.ActivityInfo ai = new android.content.pm.ActivityInfo(); ai.packageName = "com.garmin.android.apps.connectmobile"; ai.name = "x.Main"; ai.exported = true; ai.applicationInfo = new android.content.pm.ApplicationInfo(); ai.applicationInfo.packageName = ai.packageName;
        Shadows.shadowOf(c.getPackageManager()).addOrUpdateActivity(ai);
        Shadows.shadowOf(c.getPackageManager()).addIntentFilterForActivity(new ComponentName(ai.packageName, ai.name), launcher());
        MainActivity a = Robolectric.setupActivity(MainActivity.class);
        ShadowLooper.idleMainLooper();
        for (Object[] x : new Object[][]{{"watch", watch}, {"stepsOpen", open}, {"testNote", note}}) { java.lang.reflect.Field f = MainActivity.class.getDeclaredField((String) x[0]); f.setAccessible(true); f.set(a, x[1]); }
        java.lang.reflect.Method m = MainActivity.class.getDeclaredMethod("draw"); m.setAccessible(true); m.invoke(a);
        ShadowLooper.idleMainLooper();
        save(a.getWindow().getDecorView(), name, a);
    }

    static IntentFilter launcher() { IntentFilter f = new IntentFilter(Intent.ACTION_MAIN); f.addCategory(Intent.CATEGORY_LAUNCHER); return f; }

    void save(View v, String name, android.app.Activity a) throws Exception {
        int w = a.getResources().getDisplayMetrics().widthPixels, h = a.getResources().getDisplayMetrics().heightPixels;
        View scroll = ((ViewGroup) a.findViewById(android.R.id.content)).getChildAt(0);
        v.measure(View.MeasureSpec.makeMeasureSpec(w, View.MeasureSpec.EXACTLY), View.MeasureSpec.makeMeasureSpec(h, View.MeasureSpec.EXACTLY));
        v.layout(0, 0, w, h);
        if (scroll instanceof android.widget.ScrollView) System.out.println(name + " content " + ((ViewGroup) scroll).getChildAt(0).getHeight() / 3 + "dp of " + scroll.getHeight() / 3);
        Bitmap b = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        v.draw(new Canvas(b));
        try (FileOutputStream f = new FileOutputStream(OUT + "/" + name + ".png")) { b.compress(Bitmap.CompressFormat.PNG, 100, f); }
    }

    @Test public void screens() throws Exception {
        for (String n : new String[]{"day", "night"}) {
            String q = n.equals("day") ? DAY : NIGHT;
            shoot(q, n + "-ok", true, 0, true, 0, false, true, false, "", 15);
            shoot(q, n + "-setup", true, 0, false, -1, true, false, false, "", 15);
            shoot(q, n + "-lost", true, 1, true, 0, false, true, false, "", 15);
        }
        shoot(DAY, "day-ok-open", true, 0, true, 0, false, true, true, "시계로 보냈어요. 충전 중이면 조용한 게 정상이에요.", 15);
        shoot(DAY, "day-first", false, -1, false, -1, true, false, false, "", 15);
    }

    @Test public void apps() throws Exception {
        for (String n : new String[]{"day", "night"}) {
            RuntimeEnvironment.setQualifiers(n.equals("day") ? DAY : NIGHT);
            Context c = RuntimeEnvironment.getApplication();
            c.getSharedPreferences("settings", 0).edit().putStringSet("blocked", new HashSet<>(Arrays.asList("p2", "p5"))).commit();
            AppsActivity a = Robolectric.setupActivity(AppsActivity.class);
            Class<?> k = Class.forName("app.quietcharge.AppsActivity$App");
            java.lang.reflect.Constructor<?> mk = k.getDeclaredConstructor(String.class, String.class, Drawable.class); mk.setAccessible(true);
            List<Object> l = new ArrayList<>(); int i = 0;
            for (String s : new String[]{"갤러리", "메시지", "배달 앱", "은행", "지도", "카카오톡", "캘린더", "쇼핑", "이메일"}) {
                GradientDrawable d = new GradientDrawable(); d.setCornerRadius(42); d.setColor(Color.HSVToColor(new float[]{(i * 47) % 360, 0.35f, 0.7f})); d.setSize(120, 120);
                l.add(mk.newInstance("p" + i++, s, d));
            }
            Thread.sleep(300); ShadowLooper.idleMainLooper();
            java.lang.reflect.Method f = AppsActivity.class.getDeclaredMethod("fill", android.widget.ListView.class, List.class); f.setAccessible(true);
            f.invoke(a, ((ViewGroup) a.findViewById(android.R.id.content)).getChildAt(0), l);
            save(a.getWindow().getDecorView(), n + "-apps", a);
        }
    }

    @Test public void icon() throws Exception {
        RuntimeEnvironment.setQualifiers(DAY);
        AdaptiveIconDrawable d = (AdaptiveIconDrawable) RuntimeEnvironment.getApplication().getDrawable(R.mipmap.icon);
        for (int size : new int[]{144, 180, 720}) {
            Bitmap b = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888); Canvas c = new Canvas(b);
            Path p = new Path(); float n = 4.2f, r = size / 2f;   // 갤럭시처럼 둥근 네모
            for (int i = 0; i <= 720; i++) { double t = i * Math.PI / 360; double x = Math.cos(t), y = Math.sin(t); float X = (float) (r + r * Math.signum(x) * Math.pow(Math.abs(x), 2 / n)), Y = (float) (r + r * Math.signum(y) * Math.pow(Math.abs(y), 2 / n)); if (i == 0) p.moveTo(X, Y); else p.lineTo(X, Y); }
            int in = Math.round(size * 0.25f);
            c.clipPath(p);
            for (Drawable x : new Drawable[]{d.getBackground(), d.getForeground()}) { x.setBounds(-in, -in, size + in, size + in); x.draw(c); }
            try (FileOutputStream f = new FileOutputStream(OUT + "/icon-" + size + ".png")) { b.compress(Bitmap.CompressFormat.PNG, 100, f); }
        }
    }
}
