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
    void last(int result, long at) { p.edit().putInt("lastResult", result).putLong("lastAt", at).apply(); }
}
