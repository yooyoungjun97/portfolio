package app.quietcharge;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;

/** 앱 안에서 하나만 쓰는 보낼 줄. */
final class Forwarder {
    private static Outbox outbox;

    private Forwarder() {}

    static Outbox get(Context c) {
        if (outbox == null) {
            final Handler handler = new Handler(Looper.getMainLooper());
            final Prefs prefs = new Prefs(c.getApplicationContext());
            outbox = new Outbox(GarminLink.get(c), new Outbox.Clock() {
                @Override
                public long now() {
                    return System.currentTimeMillis();
                }

                @Override
                public void after(long ms, Runnable r) {
                    handler.postDelayed(r, ms);
                }
            }, new Outbox.Report() {
                @Override
                public void result(int result, long at) {
                    prefs.last(result, at);
                }
            });
        }
        return outbox;
    }
}
