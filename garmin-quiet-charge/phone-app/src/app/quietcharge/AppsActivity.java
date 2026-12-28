package app.quietcharge;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.os.Bundle;
import android.view.View;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.ListView;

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

    static final class App {
        final String pkg;
        final String name;
        App(String pkg, String name) { this.pkg = pkg; this.name = name; }
        @Override public String toString() { return name; }
    }

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        final ListView list = new ListView(this);
        list.setChoiceMode(ListView.CHOICE_MODE_MULTIPLE);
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
                apps.add(new App(pkg, String.valueOf(r.activityInfo.applicationInfo.loadLabel(pm))));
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
        list.setAdapter(new ArrayAdapter<App>(this, android.R.layout.simple_list_item_multiple_choice, apps));
        Set<String> blocked = prefs.blocked();
        for (int i = 0; i < apps.size(); i++) list.setItemChecked(i, !blocked.contains(apps.get(i).pkg));
        list.setOnItemClickListener(new AdapterView.OnItemClickListener() {
            @Override
            public void onItemClick(AdapterView<?> parent, View view, int position, long id) {
                Set<String> now = prefs.blocked();
                String pkg = apps.get(position).pkg;
                if (list.isItemChecked(position)) now.remove(pkg); else now.add(pkg);
                prefs.blocked(now);
            }
        });
    }
}
