package app.quietcharge;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.ComponentName;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.format.DateFormat;
import android.view.View;
import android.widget.Button;
import android.widget.CompoundButton;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;

import java.util.Date;

/** 준비 상태를 보여 주고 필요한 설정 화면을 열어 준다. */
public final class MainActivity extends Activity {

    private Prefs prefs;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private LinearLayout page;
    private TextView access;
    private TextView watch;
    private TextView battery;
    private TextView garmin;
    private TextView last;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = new Prefs(this);
        page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        int pad = dp(20);
        page.setPadding(pad, dp(8), pad, dp(40));

        note("시계가 충전 중이면 알림을 넘기고, 아닐 때만 시계로 보내요. 위에서부터 차례로 해 주세요.");

        access = step("1. 알림 읽기 허용");
        button("설정 열기", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                openAccess();
            }
        });
        note("'제한된 설정'이라고 나오면 아래에서 앱 정보를 열고, 오른쪽 위 점 3개 > '제한된 설정 허용'을 누른 뒤 다시 해 주세요.");
        button("앱 정보 열기", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                open(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, self()));
            }
        });

        watch = step("2. 시계 연결");
        button("다시 확인", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                checkWatch();
            }
        });

        battery = step("3. 배터리 제한 풀기");
        button("제한 풀기", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                open(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, self()));
            }
        });

        last = step("4. 시험해 보기");
        button("시계로 시험 알림 보내기", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                sendTest();
            }
        });

        garmin = step("5. 가민 기본 알림 끄기 (마지막에)");
        note("시험이 잘되면, 여는 화면에서 'Connect'의 알림 읽기를 꺼 주세요. 켜 두면 충전 중에도 전처럼 울려요. 되돌리려면 다시 켜면 돼요.");
        button("설정 열기", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                open(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS));
            }
        });

        step("설정");
        toggle("시계로 알림 보내기", prefs.enabled(), new CompoundButton.OnCheckedChangeListener() {
            @Override
            public void onCheckedChanged(CompoundButton b, boolean on) {
                prefs.enabled(on);
            }
        });
        toggle("걸려 오는 전화도 이 앱으로 보내기", prefs.calls(), new CompoundButton.OnCheckedChangeListener() {
            @Override
            public void onCheckedChanged(CompoundButton b, boolean on) {
                prefs.calls(on);
            }
        });
        button("알림을 보낼 앱 고르기", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startActivity(new Intent(MainActivity.this, AppsActivity.class));
            }
        });
        note("알림 내용은 가민 커넥트를 거쳐 시계로만 가요. 이 앱에는 인터넷 권한이 없고, 내용을 저장하지 않아요.");

        ScrollView scroll = new ScrollView(this);
        scroll.addView(page);
        setContentView(scroll);
    }

    @Override
    protected void onResume() {
        super.onResume();
        refresh();
        checkWatch();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        super.onDestroy();
    }

    private void refresh() {
        show(access, listens(getPackageName()), "허용됨", "아직 허용하지 않았어요");
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        show(battery, pm != null && pm.isIgnoringBatteryOptimizations(getPackageName()),
                "풀려 있어요", "제한이 걸려 있어 알림이 늦거나 빠질 수 있어요");
        show(garmin, !listens(Rules.GARMIN), "가민 기본 알림이 꺼져 있어요", "가민 기본 알림이 켜져 있어요");
        showLast();
    }

    private void showLast() {
        long at = prefs.lastAt();
        if (at == 0) {
            show(last, false, "", "아직 보낸 알림이 없어요");
            return;
        }
        String time = DateFormat.getTimeFormat(this).format(new Date(at));
        show(last, prefs.lastResult() == Outbox.OK, "마지막 전송 " + time + " 성공",
                "마지막 전송 " + time + " 실패: " + reason(prefs.lastResult()));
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
        show(watch, false, "", "확인하는 중…");
        GarminLink.get(this).check(new GarminLink.Check() {
            @Override
            public void result(int s) {
                String bad = s == GarminLink.NO_GARMIN ? "가민 커넥트 앱에 연결하지 못했어요"
                        : s == GarminLink.WATCH_OFF ? "시계가 가민 커넥트에 연결되어 있지 않아요"
                        : "시계에 '충전 무진동' 앱이 없다고 나와요. 4번 시험이 되면 괜찮아요";
                show(watch, s == GarminLink.READY, "시계와 시계 앱을 찾았어요", bad);
            }
        });
    }

    private void sendTest() {
        show(last, false, "", "보내는 중…");
        final long now = System.currentTimeMillis();
        Forwarder.get(this).add("test", Outbox.message(now, "시험 알림", "휴대폰에서 보냄",
                "충전 중이 아니면 이 알림이 진동해요."));
        for (int i = 1; i <= 10; i++) {
            handler.postDelayed(new Runnable() {
                @Override
                public void run() {
                    if (prefs.lastAt() >= now) showLast();
                }
            }, i * 1000L);
        }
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

    // ---- 화면 조각 ----

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private TextView text(String s, int sp, int top) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextSize(sp);
        t.setPadding(0, dp(top), 0, dp(4));
        page.addView(t);
        return t;
    }

    private void note(String s) {
        text(s, 14, 4).setAlpha(0.75f);
    }

    /** 제목을 넣고, 그 아래 상태를 적을 칸을 돌려준다. */
    private TextView step(String title) {
        text(title, 19, 28);
        TextView status = text("", 16, 0);
        status.setVisibility(View.GONE);
        return status;
    }

    private void show(TextView t, boolean ok, String good, String bad) {
        t.setVisibility(View.VISIBLE);
        t.setText(ok ? "✓ " + good : "• " + bad);
    }

    private void button(String s, View.OnClickListener l) {
        Button b = new Button(this);
        b.setText(s);
        b.setAllCaps(false);
        b.setOnClickListener(l);
        page.addView(b);
    }

    private void toggle(String s, boolean on, CompoundButton.OnCheckedChangeListener l) {
        Switch w = new Switch(this);
        w.setText(s);
        w.setTextSize(16);
        w.setChecked(on);
        w.setMinHeight(dp(52));
        w.setOnCheckedChangeListener(l);
        page.addView(w);
    }
}
