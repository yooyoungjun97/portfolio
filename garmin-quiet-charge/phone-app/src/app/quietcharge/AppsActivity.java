package app.quietcharge;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.os.Bundle;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AdapterView;
import android.widget.BaseAdapter;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.Switch;
import android.widget.TextView;

import java.text.Collator;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;

/** 앱마다 알림을 보낼지 고른다. 처음에는 모두 켜져 있다. */
public final class AppsActivity extends Activity {

    private Ui ui;

    static final class App {
        final String pkg;
        final String name;
        final Drawable icon;
        App(String pkg, String name, Drawable icon) { this.pkg = pkg; this.name = name; this.icon = icon; }
    }

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        ui = new Ui(this);
        final ListView list = new ListView(this);
        list.setBackgroundColor(ui.color(R.color.bg));
        list.setVerticalScrollBarEnabled(false);
        list.setDivider(null);
        list.setSelector(ui.ripple());
        list.addHeaderView(header(), null, false);
        setContentView(list);
        new Thread(new Runnable() {
            @Override
            public void run() {
                final List<App> apps = load();
                runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        if (!isDestroyed()) fill(list, apps);
                    }
                });
            }
        }).start();
    }

    private List<App> load() {
        PackageManager pm = getPackageManager();
        Intent launcher = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
        List<App> apps = new ArrayList<App>();
        Set<String> had = new HashSet<String>();
        had.add(getPackageName());
        had.add(Rules.GARMIN);
        for (ResolveInfo r : pm.queryIntentActivities(launcher, 0)) {
            String pkg = r.activityInfo.packageName;
            if (had.add(pkg)) {
                apps.add(new App(pkg, String.valueOf(r.activityInfo.applicationInfo.loadLabel(pm)),
                        r.activityInfo.applicationInfo.loadIcon(pm)));
            }
        }
        final Collator order = Collator.getInstance(Locale.KOREAN);
        Collections.sort(apps, new Comparator<App>() {
            @Override
            public int compare(App a, App b) {
                return order.compare(a.name, b.name);
            }
        });
        return apps;
    }

    private void fill(final ListView list, final List<App> apps) {
        final Prefs prefs = new Prefs(this);
        final Set<String> blocked = prefs.blocked();
        final BaseAdapter adapter = new BaseAdapter() {
            @Override public int getCount() { return apps.size(); }
            @Override public Object getItem(int i) { return apps.get(i); }
            @Override public long getItemId(int i) { return i; }
            @Override
            public View getView(int i, View old, ViewGroup parent) {
                LinearLayout row = old instanceof LinearLayout ? (LinearLayout) old : row();
                App app = apps.get(i);
                ((ImageView) row.getChildAt(0)).setImageDrawable(app.icon);
                ((TextView) row.getChildAt(1)).setText(app.name);
                ((Switch) row.getChildAt(2)).setChecked(!blocked.contains(app.pkg));
                row.setContentDescription(app.name + (blocked.contains(app.pkg) ? ", 꺼짐" : ", 켜짐"));
                return row;
            }
        };
        list.setAdapter(adapter);
        list.setOnItemClickListener(new AdapterView.OnItemClickListener() {
            @Override
            public void onItemClick(AdapterView<?> parent, View view, int position, long id) {
                int i = position - list.getHeaderViewsCount();
                if (i < 0) return;
                String pkg = apps.get(i).pkg;
                if (!blocked.remove(pkg)) blocked.add(pkg);
                prefs.blocked(blocked);
                adapter.notifyDataSetChanged();
            }
        });
    }

    private LinearLayout row() {
        LinearLayout row = ui.row();
        row.setMinimumHeight(ui.dp(68));
        row.setPadding(ui.dp(20), ui.dp(10), ui.dp(16), ui.dp(10));
        row.addView(new ImageView(this), new LinearLayout.LayoutParams(ui.dp(40), ui.dp(40)));
        LinearLayout.LayoutParams p = Ui.grow();
        p.leftMargin = ui.dp(16);
        row.addView(ui.text("", 17, R.color.text, Typeface.DEFAULT), p);
        // 줄 전체를 눌러 바꾸므로 스위치는 보여 주기만 한다.
        Switch w = new Switch(this);
        w.setClickable(false);
        w.setFocusable(false);
        row.addView(w);
        return row;
    }

    private View header() {
        LinearLayout box = ui.column();
        ImageView back = ui.icon(R.drawable.ic_back, R.color.text, 48);
        back.setPadding(ui.dp(12), ui.dp(12), ui.dp(12), ui.dp(12));
        back.setBackground(ui.ripple());
        back.setContentDescription("뒤로");
        back.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                finish();
            }
        });
        box.addView(back, Ui.at(ui.dp(48), ui.dp(48), ui.dp(8), ui.dp(8), 0, 0));
        box.addView(ui.text("알림을 보낼 앱", 28, R.color.text, Typeface.DEFAULT_BOLD), Ui.at(Ui.WRAP, Ui.WRAP, ui.dp(20), ui.dp(16), 0, 0));
        box.addView(ui.text("끈 앱의 알림은 시계로 가지 않아요.", 15, R.color.sub, Typeface.DEFAULT), Ui.at(Ui.WRAP, Ui.WRAP, ui.dp(20), ui.dp(6), 0, ui.dp(16)));
        return box;
    }
}
