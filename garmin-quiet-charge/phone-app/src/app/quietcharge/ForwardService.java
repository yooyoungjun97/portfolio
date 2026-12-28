package app.quietcharge;

import android.app.Notification;
import android.content.ComponentName;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;

/** 휴대폰에 뜨는 알림을 읽어 시계로 넘긴다. */
public final class ForwardService extends NotificationListenerService {

    private final Rules rules = new Rules();
    private Prefs prefs;

    @Override
    public void onCreate() {
        super.onCreate();
        prefs = new Prefs(this);
    }

    @Override
    public void onListenerDisconnected() {
        // 시스템이 연결을 끊으면 다시 이어 달라고 한다.
        requestRebind(new ComponentName(this, ForwardService.class));
    }

    @Override
    public void onNotificationPosted(StatusBarNotification sbn, RankingMap ranks) {
        try {
            handle(sbn, ranks);
        } catch (RuntimeException e) {
            // 모양이 특이한 알림 하나 때문에 전체가 멈추지 않게 한다. 내용은 남기지 않는다.
        }
    }

    private void handle(StatusBarNotification sbn, RankingMap ranks) {
        Notification raw = sbn.getNotification();
        if (raw == null) return;
        Rules.Noti n = read(sbn, raw);
        Ranking rank = new Ranking();
        if (ranks != null && ranks.getRanking(sbn.getKey(), rank)) {
            n.importance = rank.getImportance();
            n.allowedByDnd = rank.matchesInterruptionFilter();
        }
        long now = System.currentTimeMillis();
        Rules.Verdict v = rules.decide(n, prefs.enabled(), prefs.calls(), prefs.blocked(), getPackageName(), now);
        if (v != Rules.Verdict.SEND) return;

        String app = Clean.text(appName(n.pkg), 20);
        String title = n.incomingCall ? "전화" : app;
        String body = n.text.isEmpty() ? (n.incomingCall ? "전화가 왔어요" : app) : n.text;
        Forwarder.get(this).add(n.key, Outbox.message(now, title, n.title, body));
    }

    @Override
    public void onNotificationRemoved(StatusBarNotification sbn) {
        if (sbn == null) return;
        rules.removed(sbn.getKey());
        // 보내기 전에 휴대폰에서 이미 확인한 알림은 시계로 보내지 않는다.
        Forwarder.get(this).remove(sbn.getKey());
    }

    static Rules.Noti read(StatusBarNotification sbn, Notification raw) {
        Rules.Noti n = new Rules.Noti();
        Bundle x = raw.extras == null ? new Bundle() : raw.extras;
        n.pkg = sbn.getPackageName();
        n.key = sbn.getKey();
        n.category = raw.category == null ? "" : raw.category;
        n.flags = raw.flags;
        n.postTime = sbn.getPostTime();
        n.when = raw.when;
        CharSequence title = x.getCharSequence(Notification.EXTRA_TITLE);
        CharSequence text = x.getCharSequence(Notification.EXTRA_TEXT);
        if (text == null || text.length() == 0) {
            CharSequence[] lines = x.getCharSequenceArray(Notification.EXTRA_TEXT_LINES);
            if (lines != null && lines.length > 0) text = lines[lines.length - 1];
        }
        if (text == null || text.length() == 0) text = x.getCharSequence(Notification.EXTRA_BIG_TEXT);
        n.title = Clean.text(title, 40);
        n.text = Clean.text(text, 200);
        if (n.text.isEmpty() && text != null && text.length() > 0) n.text = "(이모티콘)";
        if (n.category.equals(Notification.CATEGORY_CALL)) {
            // 1 = 걸려 오는 전화(안드로이드 12부터). 값이 없으면 전체 화면으로 띄우는 알림인지로 가린다.
            int type = x.getInt("android.callType", 0);
            n.incomingCall = type == 1 || (type == 0 && raw.fullScreenIntent != null);
        }
        return n;
    }

    private String appName(String pkg) {
        PackageManager pm = getPackageManager();
        try {
            return String.valueOf(pm.getApplicationLabel(pm.getApplicationInfo(pkg, 0)));
        } catch (PackageManager.NameNotFoundException e) {
            return "휴대폰 알림";
        }
    }
}
