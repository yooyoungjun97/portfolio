package app.quietcharge;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;

/** 어떤 알림을 시계로 보낼지 정한다. 안드로이드 없이도 시험할 수 있게 값만 받는다. */
final class Rules {

    static final String GARMIN = "com.garmin.android.apps.connectmobile";
    static final long MAX_AGE_MS = 60_000;

    // android.app.Notification 의 값과 같다.
    static final int FLAG_ONGOING = 0x2;
    static final int FLAG_ONLY_ALERT_ONCE = 0x8;
    static final int FLAG_FOREGROUND_SERVICE = 0x40;
    static final int FLAG_GROUP_SUMMARY = 0x200;
    static final int IMPORTANCE_DEFAULT = 3;

    static final class Noti {
        String pkg = "";
        String key = "";
        String category = "";
        int flags;
        int importance = IMPORTANCE_DEFAULT;
        boolean allowedByDnd = true;
        boolean incomingCall;
        long postTime;
        long when;
        String title = "";
        String text = "";
    }

    enum Verdict { SEND, OFF, OWN, APP_OFF, OLD, CALL_OFF, ONGOING, SUMMARY, SILENT, DND, EMPTY, REPEAT }

    private static final int MAX_SEEN = 200;
    private final Map<String, Integer> seen = new LinkedHashMap<String, Integer>() {
        @Override
        protected boolean removeEldestEntry(Map.Entry<String, Integer> eldest) {
            return size() > MAX_SEEN;
        }
    };

    Verdict decide(Noti n, boolean enabled, boolean calls, Set<String> blocked, String ownPkg, long now) {
        if (!enabled) return Verdict.OFF;
        if (n.pkg.equals(ownPkg) || n.pkg.equals(GARMIN)
                || n.pkg.equals("android") || n.pkg.equals("com.android.systemui")) return Verdict.OWN;
        if (now - n.postTime > MAX_AGE_MS) return Verdict.OLD;

        if (n.category.equals("call")) {
            // 걸려 오는 전화만 한 번 보낸다. 통화 중, 거는 중 표시는 보내지 않는다.
            if (!n.incomingCall) return Verdict.ONGOING;
            if (!calls) return Verdict.CALL_OFF;
            if (seen.containsKey(n.key)) return Verdict.REPEAT;
            seen.put(n.key, 0);
            return Verdict.SEND;
        }

        if (blocked.contains(n.pkg)) return Verdict.APP_OFF;
        if ((n.flags & (FLAG_ONGOING | FLAG_FOREGROUND_SERVICE)) != 0) return Verdict.ONGOING;
        if (n.category.equals("transport") || n.category.equals("progress")
                || n.category.equals("service")) return Verdict.ONGOING;
        if ((n.flags & FLAG_GROUP_SUMMARY) != 0) return Verdict.SUMMARY;
        if (n.importance < IMPORTANCE_DEFAULT) return Verdict.SILENT;
        if (!n.allowedByDnd) return Verdict.DND;
        if (n.title.isEmpty() && n.text.isEmpty()) return Verdict.EMPTY;

        // 내용은 저장하지 않고, 같은 알림인지 견줄 숫자만 메모리에 둔다.
        int mark = (n.title + "\n" + n.text + "\n" + n.when).hashCode();
        Integer before = seen.get(n.key);
        if (before != null && (before == mark || (n.flags & FLAG_ONLY_ALERT_ONCE) != 0)) return Verdict.REPEAT;
        seen.put(n.key, mark);
        return Verdict.SEND;
    }

    void removed(String key) {
        seen.remove(key);
    }
}
