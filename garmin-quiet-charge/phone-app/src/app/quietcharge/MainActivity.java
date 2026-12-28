package app.quietcharge;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.ComponentName;
import android.content.Intent;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.format.DateFormat;
import android.view.Gravity;
import android.view.View;
import android.widget.CompoundButton;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;

import java.text.SimpleDateFormat;
import java.util.Calendar;
import java.util.Date;
import java.util.Locale;

/** 평소에는 잘 되는지만 보여 주고, 준비가 덜 됐거나 문제가 생기면 할 일을 앞에 꺼낸다. */
public final class MainActivity extends Activity {

    private static final String[] TITLES = {
            "알림 읽기 허용", "시계 연결", "배터리 제한 풀기", "시험 알림 보내기", "가민 기본 알림 끄기"};
    private static final String RESTRICTED =
            "'제한된 설정'이라고 막히면 앱 정보의 점 3개 메뉴에서 '제한된 설정 허용'을 눌러 주세요.";
    private static final int ANSWER_SECONDS = 13;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private Prefs prefs;
    private Ui ui;
    private LinearLayout page;
    private int watch = Status.CHECKING;
    private int opened = -1;
    private boolean stepsOpen;
    private long testAt;
    private String testNote = "";

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = new Prefs(this);
        ui = new Ui(this);
        page = ui.column();
        page.setPadding(ui.dp(16), 0, ui.dp(16), ui.dp(32));
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(ui.color(R.color.bg));
        scroll.setVerticalScrollBarEnabled(false);
        scroll.addView(page);
        setContentView(scroll);
    }

    @Override
    protected void onResume() {
        super.onResume();
        draw();
        checkWatch();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        super.onDestroy();
    }

    // ---- 상태 읽기 ----

    private Status read() {
        Status s = new Status();
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        s.access = listens(getPackageName());
        s.watch = watch;
        s.battery = pm != null && pm.isIgnoringBatteryOptimizations(getPackageName());
        s.everOk = prefs.everOk();
        s.garminOff = !listens(Rules.GARMIN);
        s.enabled = prefs.enabled();
        s.setupDone = prefs.setupDone();
        s.lastAt = prefs.lastAt();
        s.lastResult = prefs.lastResult();
        if (!s.setupDone && s.next() < 0) {
            prefs.setupDone(true);
            s.setupDone = true;
        }
        return s;
    }

    static String reason(int result) {
        if (result == Outbox.NO_WATCH) return "시계가 연결되어 있지 않아요";
        if (result == Outbox.NO_GARMIN) return "가민 커넥트에 연결하지 못했어요";
        return "시계가 받지 못했어요";
    }

    private boolean listens(String pkg) {
        String all = Settings.Secure.getString(getContentResolver(), "enabled_notification_listeners");
        if (all == null) return false;
        for (String one : all.split(":")) {
            ComponentName c = ComponentName.unflattenFromString(one);
            if (c != null && c.getPackageName().equals(pkg)) return true;
        }
        return false;
    }

    private void checkWatch() {
        GarminLink.get(this).check(new GarminLink.Check() {
            @Override
            public void result(int state) {
                watch = state;
                draw();
            }
        });
    }

    private void sendTest() {
        final long now = System.currentTimeMillis();
        testAt = now;
        testNote = "보내는 중…";
        draw();
        Forwarder.get(this).add("test", Outbox.message(now, "시험 알림", "휴대폰에서 보냄",
                "충전 중이 아니면 이 알림이 진동해요."));
        for (int i = 1; i <= ANSWER_SECONDS; i++) {
            final boolean end = i == ANSWER_SECONDS;
            handler.postDelayed(new Runnable() {
                @Override
                public void run() {
                    answer(now, end);
                }
            }, i * 1000L);
        }
    }

    private void answer(long sentAt, boolean end) {
        if (testAt != sentAt) return;
        if (prefs.lastAt() >= sentAt) {
            testAt = 0;
            testNote = prefs.lastResult() == Outbox.OK
                    ? "시계로 보냈어요. 충전 중이면 조용한 게 정상이에요." : reason(prefs.lastResult()) + ".";
        } else if (end) {
            testAt = 0;
            testNote = "가민 커넥트가 답하지 않았어요. 잠시 뒤 다시 보내 보세요.";
        } else {
            return;
        }
        draw();
    }

    private void openAccess() {
        if (Build.VERSION.SDK_INT >= 30) {
            Intent i = new Intent(Settings.ACTION_NOTIFICATION_LISTENER_DETAIL_SETTINGS);
            i.putExtra(Settings.EXTRA_NOTIFICATION_LISTENER_COMPONENT_NAME,
                    new ComponentName(this, ForwardService.class).flattenToString());
            try {
                startActivity(i);
                return;
            } catch (ActivityNotFoundException e) {
                // 아래의 전체 목록 화면으로 간다.
            }
        }
        open(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS));
    }

    private void open(Intent i) {
        try {
            startActivity(i);
        } catch (ActivityNotFoundException e) {
            startActivity(new Intent(Settings.ACTION_SETTINGS));
        }
    }

    private Uri self() {
        return Uri.fromParts("package", getPackageName(), null);
    }

    // ---- 화면 ----

    private void draw() {
        Status s = read();
        Status.Mode mode = s.mode();
        page.removeAllViews();

        TextView name = ui.text("충전 무진동 알림", 17, R.color.text, Ui.MEDIUM);
        page.addView(name, Ui.at(Ui.WRAP, Ui.WRAP, ui.dp(8), ui.dp(16), 0, 0));
        page.addView(watchFace(s, mode), Ui.at(Ui.FILL, Ui.WRAP, 0, 0, 0, 0));

        TextView head = ui.text(s.headline(), 26, R.color.text, Typeface.DEFAULT_BOLD);
        head.setGravity(Gravity.CENTER);
        page.addView(head, Ui.at(Ui.FILL, Ui.WRAP, ui.dp(8), ui.dp(4), ui.dp(8), 0));
        boolean broken = mode == Status.Mode.PROBLEM && s.next() >= 0;
        TextView detail = ui.text(broken ? "" : s.detail(), 16, R.color.sub, Typeface.DEFAULT);
        detail.setGravity(Gravity.CENTER);
        detail.setLineSpacing(ui.dp(3), 1);
        if (!broken) page.addView(detail, Ui.at(Ui.FILL, Ui.WRAP, ui.dp(16), ui.dp(6), ui.dp(16), 0));

        if (mode == Status.Mode.SETUP) {
            steps(s, true, 24);
        } else if (broken) {
            fix(s);
        } else {
            test();
        }
        settings();
        if (mode != Status.Mode.SETUP) steps(s, false, 12);

        TextView privacy = ui.text("알림 내용은 가민 커넥트를 거쳐 시계로만 가요. 이 앱에는 인터넷 권한이 없고, 내용을 저장하지 않아요.",
                13, R.color.sub, Typeface.DEFAULT);
        privacy.setLineSpacing(ui.dp(2), 1);
        page.addView(privacy, Ui.at(Ui.FILL, Ui.WRAP, ui.dp(12), ui.dp(16), ui.dp(12), 0));
    }

    private View watchFace(Status s, Status.Mode mode) {
        WatchView w = new WatchView(this, mode == Status.Mode.SETUP ? 212 : 264);
        String low = s.garminOff ? "조용" : "울림";
        if (mode == Status.Mode.SETUP) {
            boolean[] filled = new boolean[Status.STEPS];
            for (int i = 0; i < filled.length; i++) filled[i] = s.done(i);
            w.ring(mode, filled);
            w.fields(s.watchWord(), false, "준비", "", s.doneCount() + "/" + Status.STEPS, false, low);
            return w;
        }
        w.ring(mode, new boolean[]{true});
        String[] t = when(s.lastAt);
        w.fields(s.watchWord(), !s.watchOk(), s.lastFailed() ? "마지막 알림 못 감" : "마지막 알림",
                t[0], t[1], s.lastFailed(), low);
        return w;
    }

    /** 오늘이면 [오후, 3:24], 아니면 [, 12.26]. */
    private String[] when(long at) {
        if (at == 0) return new String[]{"", "--"};
        Calendar then = Calendar.getInstance();
        then.setTimeInMillis(at);
        Calendar now = Calendar.getInstance();
        boolean today = then.get(Calendar.YEAR) == now.get(Calendar.YEAR)
                && then.get(Calendar.DAY_OF_YEAR) == now.get(Calendar.DAY_OF_YEAR);
        Date d = new Date(at);
        if (!today) return new String[]{"", new SimpleDateFormat("M.d", Locale.KOREAN).format(d)};
        if (DateFormat.is24HourFormat(this)) return new String[]{"", new SimpleDateFormat("H:mm", Locale.KOREAN).format(d)};
        return new String[]{new SimpleDateFormat("a", Locale.KOREAN).format(d), new SimpleDateFormat("h:mm", Locale.KOREAN).format(d)};
    }

    private void test() {
        page.addView(ui.filled("시험 알림 보내기", act(Status.TEST)), Ui.at(Ui.WRAP, Ui.WRAP, 0, ui.dp(18), 0, 0));
        ((LinearLayout.LayoutParams) page.getChildAt(page.getChildCount() - 1).getLayoutParams()).gravity = Gravity.CENTER_HORIZONTAL;
        if (!testNote.isEmpty()) {
            TextView n = ui.text(testNote, 14, R.color.sub, Typeface.DEFAULT);
            n.setGravity(Gravity.CENTER);
            page.addView(n, Ui.at(Ui.FILL, Ui.WRAP, ui.dp(16), ui.dp(8), ui.dp(16), 0));
        }
        gap(24);
    }

    /** 고장 났을 때 바로 고칠 수 있는 판. */
    private void fix(Status s) {
        int step = s.next();
        LinearLayout box = ui.panel(ui.color(R.color.warn_panel));
        box.setPadding(ui.dp(20), ui.dp(18), ui.dp(20), ui.dp(18));
        String say = step == Status.ACCESS ? s.detail() + " " + RESTRICTED : s.detail();
        TextView how = ui.text(say, 16, R.color.text, Typeface.DEFAULT);
        how.setLineSpacing(ui.dp(3), 1);
        box.addView(how, Ui.at(Ui.FILL, Ui.WRAP, 0, 0, 0, ui.dp(14)));
        buttons(box, step, true);
        page.addView(box, Ui.at(Ui.FILL, Ui.WRAP, 0, ui.dp(16), 0, 0));
        gap(12);
    }

    private void gap(int size) {
        page.addView(new View(this), new LinearLayout.LayoutParams(1, ui.dp(size)));
    }

    private void settings() {
        LinearLayout box = ui.panel(ui.color(R.color.panel));
        toggle(box, "시계로 알림 보내기", "", prefs.enabled(), new CompoundButton.OnCheckedChangeListener() {
            @Override
            public void onCheckedChanged(CompoundButton b, boolean on) {
                prefs.enabled(on);
                // 스위치가 다 움직인 뒤에 화면을 바꾼다.
                handler.postDelayed(new Runnable() {
                    @Override
                    public void run() {
                        draw();
                    }
                }, 250);
            }
        });
        box.addView(ui.line(20));
        toggle(box, "전화도 보내기", "가민 커넥트의 전화 알림은 꺼 주세요", prefs.calls(), new CompoundButton.OnCheckedChangeListener() {
            @Override
            public void onCheckedChanged(CompoundButton b, boolean on) {
                prefs.calls(on);
            }
        });
        box.addView(ui.line(20));
        int off = prefs.blocked().size();
        LinearLayout apps = line(box, "알림을 보낼 앱", off == 0 ? "모든 앱" : off + "개 앱 끔", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startActivity(new Intent(MainActivity.this, AppsActivity.class));
            }
        });
        apps.addView(ui.icon(R.drawable.ic_next, R.color.sub, 24));
        page.addView(box, Ui.at(Ui.FILL, Ui.WRAP, 0, 0, 0, 0));
    }

    private LinearLayout line(LinearLayout box, String title, String sub, View.OnClickListener l) {
        LinearLayout row = ui.row();
        row.setMinimumHeight(ui.dp(64));
        row.setPadding(ui.dp(20), ui.dp(12), ui.dp(16), ui.dp(12));
        if (l != null) {
            row.setBackground(ui.ripple());
            row.setOnClickListener(l);
        }
        LinearLayout words = ui.column();
        words.addView(ui.text(title, 17, R.color.text, Typeface.DEFAULT));
        if (!sub.isEmpty()) words.addView(ui.text(sub, 14, R.color.sub, Typeface.DEFAULT), Ui.at(Ui.WRAP, Ui.WRAP, 0, ui.dp(2), 0, 0));
        row.addView(words, Ui.grow());
        box.addView(row);
        return row;
    }

    private void toggle(LinearLayout box, String title, String sub, boolean on, CompoundButton.OnCheckedChangeListener l) {
        final Switch w = new Switch(this);
        w.setChecked(on);
        w.setContentDescription(title);
        w.setOnCheckedChangeListener(l);
        line(box, title, sub, new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                w.toggle();
            }
        }).addView(w);
    }

    // ---- 준비 단계 ----

    private void steps(final Status s, boolean setup, int top) {
        final LinearLayout box = ui.panel(ui.color(R.color.panel));
        if (!setup) {
            int left = Status.STEPS - s.doneCount();
            LinearLayout head = line(box, "연결 설정", left == 0 ? "5단계 모두 끝났어요" : left + "단계를 확인해 주세요", new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    stepsOpen = !stepsOpen;
                    draw();
                }
            });
            View arrow = ui.icon(R.drawable.ic_down, R.color.sub, 24);
            arrow.setRotation(stepsOpen ? 180 : 0);
            head.addView(arrow);
        }
        if (setup || stepsOpen) {
            int now = opened >= 0 ? opened : setup ? s.next() : -1;
            for (int i = 0; i < Status.STEPS; i++) {
                if (i > 0 || !setup) box.addView(ui.line(60));
                step(box, s, i, i == now);
            }
        }
        page.addView(box, Ui.at(Ui.FILL, Ui.WRAP, 0, ui.dp(top), 0, setup ? ui.dp(12) : 0));
    }

    private void step(LinearLayout box, final Status s, final int i, boolean open) {
        boolean done = s.done(i);
        LinearLayout row = ui.row();
        row.setMinimumHeight(ui.dp(56));
        row.setPadding(ui.dp(20), ui.dp(10), ui.dp(20), ui.dp(10));
        row.setBackground(ui.ripple());
        row.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                opened = opened == i ? -1 : i;
                draw();
            }
        });
        if (done) {
            row.addView(ui.icon(R.drawable.ic_check, R.color.accent, 24));
        } else {
            TextView n = ui.text(String.valueOf(i + 1), 18, open ? R.color.accent : R.color.sub, Typeface.create("sans-serif-condensed", Typeface.BOLD));
            n.setGravity(Gravity.CENTER);
            row.addView(n, new LinearLayout.LayoutParams(ui.dp(24), Ui.WRAP));
        }
        TextView title = ui.text(TITLES[i], 17, done && !open ? R.color.sub : R.color.text, open ? Ui.MEDIUM : Typeface.DEFAULT);
        LinearLayout.LayoutParams p = Ui.grow();
        p.leftMargin = ui.dp(16);
        row.addView(title, p);
        row.setContentDescription(TITLES[i] + (done ? ", 끝남" : ", 아직"));
        box.addView(row);
        if (!open) return;
        LinearLayout more = ui.column();
        more.setPadding(ui.dp(60), 0, ui.dp(20), ui.dp(18));
        String text = i == Status.WATCH && !done ? Status.watchReason(s.watch) : howTo(i);
        TextView how = ui.text(text, 15, R.color.sub, Typeface.DEFAULT);
        how.setLineSpacing(ui.dp(2), 1);
        more.addView(how, Ui.at(Ui.FILL, Ui.WRAP, 0, 0, 0, ui.dp(12)));
        buttons(more, i, !done);
        box.addView(more);
    }

    private static String howTo(int step) {
        switch (step) {
            case Status.ACCESS: return "휴대폰에 온 알림을 시계로 보내려면 필요해요. " + RESTRICTED;
            case Status.WATCH: return "가민 커넥트를 거쳐 시계와 이어져요.";
            case Status.BATTERY: return "제한이 걸려 있으면 알림이 늦거나 빠질 수 있어요.";
            case Status.TEST: return "시계를 충전기에서 빼 두세요. 진동이 오면 끝이에요.";
            default: return "여는 화면에서 'Connect'를 꺼 주세요. 켜 두면 충전 중에도 전처럼 울려요. 다시 켜면 예전으로 돌아가요.";
        }
    }

    private void buttons(LinearLayout box, int step, boolean main) {
        String[] names = {"허용하러 가기", "다시 확인", "제한 풀기", "시험 알림 보내기", "끄러 가기"};
        String s = main ? names[step] : step == Status.WATCH || step == Status.TEST ? names[step] : "설정 열기";
        LinearLayout row = ui.row();
        row.addView(main ? ui.filled(s, act(step)) : ui.soft(s, act(step)));
        if (step == Status.ACCESS) {
            row.addView(ui.soft("앱 정보", new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    open(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, self()));
                }
            }), Ui.at(Ui.WRAP, Ui.WRAP, ui.dp(8), 0, 0, 0));
        }
        final Intent garmin = getPackageManager().getLaunchIntentForPackage(Rules.GARMIN);
        if (step == Status.WATCH && garmin != null) {
            row.addView(ui.soft("가민 커넥트 열기", new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    open(garmin);
                }
            }), Ui.at(Ui.WRAP, Ui.WRAP, ui.dp(8), 0, 0, 0));
        }
        box.addView(row);
        if (step == Status.TEST && !testNote.isEmpty()) {
            box.addView(ui.text(testNote, 14, R.color.sub, Typeface.DEFAULT), Ui.at(Ui.FILL, Ui.WRAP, 0, ui.dp(10), 0, 0));
        }
    }

    private View.OnClickListener act(final int step) {
        return new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                switch (step) {
                    case Status.ACCESS:
                        openAccess();
                        break;
                    case Status.WATCH:
                        watch = Status.CHECKING;
                        draw();
                        checkWatch();
                        break;
                    case Status.BATTERY:
                        open(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, self()));
                        break;
                    case Status.TEST:
                        sendTest();
                        break;
                    default:
                        open(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS));
                }
            }
        };
    }
}
