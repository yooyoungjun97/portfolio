package app.quietcharge;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;

import com.garmin.android.connectiq.ConnectIQ;
import com.garmin.android.connectiq.IQApp;
import com.garmin.android.connectiq.IQDevice;

import java.util.ArrayList;
import java.util.List;

/** 가민 커넥트 앱을 거쳐 시계 앱과 이야기한다. 모두 메인 스레드에서 부른다. */
final class GarminLink implements Outbox.Link {

    /** 시계 앱 manifest.xml 의 id 와 같아야 한다. */
    static final String WATCH_APP_ID = "fb1961cd080b443da558a7b645fc15a5";

    interface Check { void result(int state); }
    static final int READY = 0;
    static final int WATCH_OFF = 1;
    static final int NO_GARMIN = 2;
    static final int NO_WATCH_APP = 3;

    private interface Ready { void run(ConnectIQ iq, boolean fresh) throws Exception; void failed(); }

    private static GarminLink instance;
    private final Context context;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final List<Ready> queue = new ArrayList<Ready>();
    private ConnectIQ iq;
    private boolean ready;
    private boolean starting;

    private GarminLink(Context c) {
        context = c.getApplicationContext();
    }

    static GarminLink get(Context c) {
        if (instance == null) instance = new GarminLink(c);
        return instance;
    }

    private void whenReady(Ready r) {
        if (ready) {
            call(r, false);
            return;
        }
        queue.add(r);
        if (starting) return;
        starting = true;
        try {
            iq = ConnectIQ.getInstance(context, ConnectIQ.IQConnectType.WIRELESS);
            iq.initialize(context, false, new ConnectIQ.ConnectIQListener() {
                @Override
                public void onSdkReady() {
                    handler.post(new Runnable() {
                        @Override
                        public void run() {
                            ready = true;
                            starting = false;
                            for (Ready q : takeQueue()) call(q, true);
                        }
                    });
                }

                @Override
                public void onInitializeError(ConnectIQ.IQSdkErrorStatus status) {
                    handler.post(new Runnable() {
                        @Override
                        public void run() {
                            giveUp();
                        }
                    });
                }

                @Override
                public void onSdkShutDown() {
                    handler.post(new Runnable() {
                        @Override
                        public void run() {
                            ready = false;
                        }
                    });
                }
            });
        } catch (Exception e) {
            giveUp();
        }
    }

    private List<Ready> takeQueue() {
        List<Ready> all = new ArrayList<Ready>(queue);
        queue.clear();
        return all;
    }

    private void giveUp() {
        ready = false;
        starting = false;
        for (Ready q : takeQueue()) q.failed();
    }

    private void call(Ready r, boolean fresh) {
        try {
            r.run(iq, fresh);
        } catch (Exception e) {
            // 가민 커넥트가 다시 시작되면 연결이 끊긴다. 한 번만 새로 연결해 본다.
            ready = false;
            if (fresh) {
                r.failed();
            } else {
                try {
                    iq.shutdown(context);
                } catch (Exception ignored) {
                    // 이미 끊긴 연결이다.
                }
                whenReady(r);
            }
        }
    }

    private static List<IQDevice> connected(ConnectIQ iq) throws Exception {
        List<IQDevice> devices = iq.getConnectedDevices();
        return devices == null ? new ArrayList<IQDevice>() : devices;
    }

    @Override
    public void send(final List<Object> message, final Outbox.Done done) {
        whenReady(new Ready() {
            boolean waited;

            @Override
            public void run(ConnectIQ iq, boolean fresh) throws Exception {
                List<IQDevice> devices = connected(iq);
                if (devices.isEmpty()) {
                    if (fresh && !waited) {
                        // 막 연결했을 때는 시계 목록이 잠깐 비어 있을 수 있다.
                        waited = true;
                        final Ready self = this;
                        handler.postDelayed(new Runnable() {
                            @Override
                            public void run() {
                                whenReady(self);
                            }
                        }, 3000);
                    } else {
                        done.done(Outbox.NO_WATCH);
                    }
                    return;
                }
                iq.sendMessage(devices.get(0), new IQApp(WATCH_APP_ID), message,
                        new ConnectIQ.IQSendMessageListener() {
                            @Override
                            public void onMessageStatus(IQDevice d, IQApp a, final ConnectIQ.IQMessageStatus s) {
                                handler.post(new Runnable() {
                                    @Override
                                    public void run() {
                                        done.done(result(s));
                                    }
                                });
                            }
                        });
            }

            @Override
            public void failed() {
                done.done(Outbox.NO_GARMIN);
            }
        });
    }

    private static int result(ConnectIQ.IQMessageStatus s) {
        if (s == ConnectIQ.IQMessageStatus.SUCCESS) return Outbox.OK;
        if (s == ConnectIQ.IQMessageStatus.FAILURE_DEVICE_NOT_CONNECTED) return Outbox.NO_WATCH;
        return Outbox.FAILED;
    }

    void check(final Check check) {
        whenReady(new Ready() {
            @Override
            public void run(ConnectIQ iq, boolean fresh) throws Exception {
                List<IQDevice> devices = connected(iq);
                if (devices.isEmpty()) {
                    check.result(WATCH_OFF);
                    return;
                }
                iq.getApplicationInfo(WATCH_APP_ID, devices.get(0), new ConnectIQ.IQApplicationInfoListener() {
                    @Override
                    public void onApplicationInfoReceived(IQApp app) {
                        post(READY);
                    }

                    @Override
                    public void onApplicationNotInstalled(String id) {
                        post(NO_WATCH_APP);
                    }

                    private void post(final int state) {
                        handler.post(new Runnable() {
                            @Override
                            public void run() {
                                check.result(state);
                            }
                        });
                    }
                });
            }

            @Override
            public void failed() {
                check.result(NO_GARMIN);
            }
        });
    }
}
