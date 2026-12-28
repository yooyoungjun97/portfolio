package app.quietcharge;

import java.util.*;

public final class LogicTest {
    static int passed;
    static void ok(boolean c, String m) {
        if (!c) { System.out.println("FAIL " + m); System.exit(1); }
        passed++;
        System.out.println("ok   " + m);
    }
    static final Set<String> NONE = new HashSet<>();
    static final long NOW = 1_800_000_000_000L;
    static Rules.Noti kakao(String text, long when) {
        Rules.Noti n = new Rules.Noti();
        n.pkg = "com.kakao.talk"; n.key = "k1"; n.category = "msg"; n.importance = 4;
        n.postTime = NOW; n.when = when; n.title = "엄마"; n.text = text;
        return n;
    }
    static Rules.Verdict go(Rules r, Rules.Noti n) { return r.decide(n, true, false, NONE, "app.quietcharge", NOW); }

    public static void main(String[] a) {
        Rules r = new Rules();
        ok(go(r, kakao("안녕", 1)) == Rules.Verdict.SEND, "카톡은 보낸다");
        ok(go(r, kakao("안녕", 1)) == Rules.Verdict.REPEAT, "같은 알림이 다시 올라오면 안 보낸다");
        ok(go(r, kakao("안녕", 2)) == Rules.Verdict.SEND, "같은 말이라도 새 메시지면 보낸다");
        Rules.Noti n = kakao("요약", 3); n.key = "g"; n.flags = Rules.FLAG_GROUP_SUMMARY; ok(go(r, n) == Rules.Verdict.SUMMARY, "묶음 요약은 안 보낸다");
        n = kakao("음악", 3); n.key = "o"; n.flags = Rules.FLAG_ONGOING; ok(go(r, n) == Rules.Verdict.ONGOING, "계속 떠 있는 알림은 안 보낸다");
        n = kakao("조용", 3); n.key = "s"; n.importance = 2; ok(go(r, n) == Rules.Verdict.SILENT, "무음 알림은 안 보낸다");
        n = kakao("방해", 3); n.key = "d"; n.allowedByDnd = false; ok(go(r, n) == Rules.Verdict.DND, "휴대폰 방해금지면 안 보낸다");
        n = kakao("갱신", 9); n.flags = Rules.FLAG_ONLY_ALERT_ONCE; ok(go(r, n) == Rules.Verdict.REPEAT, "한 번만 울리는 알림의 갱신은 안 보낸다");
        n = kakao("옛날", 3); n.key = "old"; n.postTime = NOW - 61_000; ok(go(r, n) == Rules.Verdict.OLD, "1분 넘은 알림은 안 보낸다");
        n = kakao("x", 3); n.key = "b"; ok(r.decide(n, true, false, new HashSet<>(Arrays.asList("com.kakao.talk")), "", NOW) == Rules.Verdict.APP_OFF, "꺼 둔 앱은 안 보낸다");
        ok(r.decide(kakao("y", 7), false, false, NONE, "", NOW) == Rules.Verdict.OFF, "전체 끄기");
        n = kakao("z", 3); n.pkg = Rules.GARMIN; ok(go(r, n) == Rules.Verdict.OWN, "가민 커넥트 알림은 안 보낸다");
        n = new Rules.Noti(); n.pkg = "com.samsung.android.incallui"; n.key = "c"; n.category = "call"; n.postTime = NOW; n.flags = Rules.FLAG_ONGOING; n.incomingCall = true;
        ok(go(r, n) == Rules.Verdict.CALL_OFF, "전화는 처음에 꺼져 있다");
        ok(r.decide(n, true, true, NONE, "", NOW) == Rules.Verdict.SEND, "켜면 걸려 오는 전화를 보낸다");
        ok(r.decide(n, true, true, NONE, "", NOW) == Rules.Verdict.REPEAT, "전화 한 통에 한 번만 보낸다");
        n.incomingCall = false; ok(r.decide(n, true, true, NONE, "", NOW) == Rules.Verdict.ONGOING, "통화 중 표시는 안 보낸다");

        ok(Clean.text("안녕😀\n  하세요\u200d❤\ufe0f", 40).equals("안녕 하세요❤"), "이모지와 줄바꿈 정리");
        ok(Clean.text("가나다라마바사", 5).equals("가나다라…"), "길면 줄인다");
        ok(Clean.text(null, 5).isEmpty() && Clean.text("😀😀", 5).isEmpty(), "빈 글");

        final List<Runnable> later = new ArrayList<>(); final long[] t = {NOW}; final List<List<Object>> sent = new ArrayList<>(); final List<Outbox.Done> done = new ArrayList<>(); final List<Integer> res = new ArrayList<>();
        Outbox o = new Outbox((m, d) -> { sent.add(m); done.add(d); }, new Outbox.Clock() { public long now() { return t[0]; } public void after(long ms, Runnable r) { later.add(r); } }, (x, at) -> res.add(x));
        o.add("a", Outbox.message(t[0], "카카오톡", "엄마", "1")); o.add("b", Outbox.message(t[0], "문자", "은행", "2")); o.add("a", Outbox.message(t[0], "카카오톡", "엄마", "3")); o.add("a", Outbox.message(t[0], "카카오톡", "엄마", "4"));
        ok(sent.size() == 1 && o.size() == 2, "한 번에 하나씩 보낸다");
        done.get(0).done(Outbox.OK); done.get(1).done(Outbox.OK); done.get(2).done(Outbox.OK);
        ok(sent.size() == 3 && sent.get(2).get(4).equals("4"), "밀린 대화는 최신 것만 보낸다");
        done.get(0).done(Outbox.FAILED); ok(res.size() == 3, "늦게 온 옛 답은 무시한다");
        o.add("a", Outbox.message(t[0], "", "", "5")); o.add("b", Outbox.message(t[0], "", "", "6")); done.get(3).done(Outbox.NO_WATCH);
        ok(o.size() == 0 && sent.size() == 4, "시계가 없으면 밀린 것을 버린다");
        o.add("a", Outbox.message(t[0], "", "", "7")); o.add("b", Outbox.message(t[0], "", "", "8")); ok(sent.size() == 5, "답을 기다린다"); t[0] += 10_000; for (Runnable r1 : new ArrayList<>(later)) r1.run();
        ok(sent.size() == 6, "답이 안 오면 10초 뒤 저절로 다음 것을 보낸다");
        done.get(4).done(Outbox.OK); ok(res.size() == 4, "포기한 전송의 답은 무시한다"); done.get(5).done(Outbox.OK);
        o.add("a", Outbox.message(t[0], "", "", "9")); o.add("b", Outbox.message(t[0], "", "", "10")); t[0] += 61_000; done.get(6).done(Outbox.OK);
        ok(sent.size() == 7 && o.size() == 0, "1분 넘게 밀린 것은 버린다");
        o.add("x", Outbox.message(t[0], "", "", "11")); for (int i = 0; i < 50; i++) o.add("k" + i, Outbox.message(t[0], "", "", "")); ok(o.size() == 20, "줄은 20개까지");
        List<Object> m = Outbox.message(NOW, "a", "b", "c"); ok(m.size() == 5 && m.get(0).equals(1) && m.get(1).equals(1_800_000_000), "시계와 약속한 모양");
        System.out.println(passed + " passed");
    }
}
