package app.quietcharge;

import java.util.ArrayList;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * 시계로 보낼 줄. 한 번에 하나씩 보내고, 같은 대화의 밀린 알림은 최신 것만 남기며,
 * 오래되었거나 시계가 연결되지 않았으면 버린다. 나중에 몰아서 울리지 않게 하려는 것이다.
 */
final class Outbox {

    static final int OK = 0;
    static final int NO_WATCH = 1;
    static final int NO_GARMIN = 2;
    static final int FAILED = 3;

    static final long EXPIRE_MS = 60_000;
    static final long STUCK_MS = 10_000;
    static final int MAX_WAITING = 20;

    interface Done { void done(int result); }
    interface Link { void send(List<Object> message, Done done); }
    interface Clock { long now(); void after(long ms, Runnable r); }
    interface Report { void result(int result, long at); }

    private static final class Item {
        final List<Object> message;
        final long at;
        Item(List<Object> message, long at) { this.message = message; this.at = at; }
    }

    private final Link link;
    private final Clock clock;
    private final Report report;
    private final Map<String, Item> waiting = new LinkedHashMap<String, Item>();
    private int turn;
    private boolean busy;

    Outbox(Link link, Clock clock, Report report) {
        this.link = link;
        this.clock = clock;
        this.report = report;
    }

    /** 시계 앱과 약속한 모양: [형식 번호, 보낸 시각(초), 제목, 부제목, 내용] */
    static List<Object> message(long nowMs, String title, String sub, String body) {
        List<Object> m = new ArrayList<Object>();
        m.add(1);
        m.add((int) (nowMs / 1000));
        m.add(title);
        m.add(sub);
        m.add(body);
        return m;
    }

    void add(String key, List<Object> message) {
        waiting.remove(key);
        waiting.put(key, new Item(message, clock.now()));
        while (waiting.size() > MAX_WAITING) {
            Iterator<String> it = waiting.keySet().iterator();
            it.next();
            it.remove();
        }
        pump();
    }

    void remove(String key) {
        waiting.remove(key);
    }

    int size() {
        return waiting.size();
    }

    private void pump() {
        long now = clock.now();
        if (busy) return;
        Item next = null;
        Iterator<Item> it = waiting.values().iterator();
        while (it.hasNext() && next == null) {
            Item item = it.next();
            it.remove();
            if (now - item.at <= EXPIRE_MS) next = item;
        }
        if (next == null) {
            busy = false;
            return;
        }
        busy = true;
        final int mine = ++turn;
        // 가민 커넥트가 답을 주지 않을 때가 있어, 그때는 기다리지 않고 다음 것을 보낸다.
        clock.after(STUCK_MS, new Runnable() {
            @Override
            public void run() {
                if (mine != turn || !busy) return;
                busy = false;
                pump();
            }
        });
        link.send(next.message, new Done() {
            @Override
            public void done(int result) {
                if (mine != turn || !busy) return;
                busy = false;
                report.result(result, clock.now());
                if (result == NO_WATCH || result == NO_GARMIN) {
                    waiting.clear();
                } else {
                    pump();
                }
            }
        });
    }
}
