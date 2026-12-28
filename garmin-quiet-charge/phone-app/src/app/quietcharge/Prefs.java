package app.quietcharge;

import android.content.Context;
import android.content.SharedPreferences;

import java.util.HashSet;
import java.util.Set;

/** 설정값. 알림 내용은 저장하지 않는다. */
final class Prefs {
    private final SharedPreferences p;

    Prefs(Context c) {
        p = c.getSharedPreferences("settings", Context.MODE_PRIVATE);
    }

    boolean enabled() { return p.getBoolean("enabled", true); }
    void enabled(boolean v) { p.edit().putBoolean("enabled", v).apply(); }

    boolean calls() { return p.getBoolean("calls", false); }
    void calls(boolean v) { p.edit().putBoolean("calls", v).apply(); }

    Set<String> blocked() { return new HashSet<String>(p.getStringSet("blocked", new HashSet<String>())); }
    void blocked(Set<String> v) { p.edit().putStringSet("blocked", new HashSet<String>(v)).apply(); }

    long lastAt() { return p.getLong("lastAt", 0); }
    int lastResult() { return p.getInt("lastResult", 0); }
    void last(int result, long at) {
        SharedPreferences.Editor e = p.edit().putInt("lastResult", result).putLong("lastAt", at);
        if (result == Outbox.OK) e.putBoolean("everOk", true);
        e.apply();
    }

    /** 한 번이라도 시계까지 간 적이 있는지. 0.1.0에서 올라온 경우에는 마지막 결과로 안다. */
    boolean everOk() { return p.getBoolean("everOk", lastAt() > 0 && lastResult() == Outbox.OK); }

    /** 준비 단계를 모두 끝낸 적이 있는지. */
    boolean setupDone() { return p.getBoolean("setupDone", false); }
    void setupDone(boolean v) { p.edit().putBoolean("setupDone", v).apply(); }
}
