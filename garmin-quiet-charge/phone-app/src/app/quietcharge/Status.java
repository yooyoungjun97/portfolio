package app.quietcharge;

/** 화면에 무엇을 보여 줄지 정한다. 안드로이드 없이 시험할 수 있게 값만 받는다. */
final class Status {

    static final int CHECKING = -1;

    enum Mode { SETUP, WORKING, PROBLEM, OFF }

    static final int ACCESS = 0;
    static final int WATCH = 1;
    static final int BATTERY = 2;
    static final int TEST = 3;
    static final int GARMIN = 4;
    static final int STEPS = 5;

    // 받은 값
    boolean access;
    int watch = CHECKING;
    boolean battery;
    boolean everOk;
    boolean garminOff;
    boolean enabled = true;
    boolean setupDone;
    long lastAt;
    int lastResult;

    boolean done(int step) {
        switch (step) {
            case ACCESS: return access;
            case WATCH: return watchOk();
            case BATTERY: return battery;
            case TEST: return everOk;
            default: return garminOff;
        }
    }

    /** 직접 넣은 시계 앱은 없다고 나올 때가 있어, 알림이 간 적이 있으면 연결된 것으로 본다. */
    boolean watchOk() {
        return watch == GarminLink.READY
                || (watch == GarminLink.NO_WATCH_APP && everOk)
                || (watch == CHECKING && setupDone);
    }

    int doneCount() {
        int n = 0;
        for (int i = 0; i < STEPS; i++) if (done(i)) n++;
        return n;
    }

    /** 아직 안 끝난 첫 단계. 모두 끝났으면 -1. */
    int next() {
        for (int i = 0; i < STEPS; i++) if (!done(i)) return i;
        return -1;
    }

    Mode mode() {
        if (next() >= 0) return setupDone ? Mode.PROBLEM : Mode.SETUP;
        if (!enabled) return Mode.OFF;
        return lastFailed() && lastResult != Outbox.NO_WATCH ? Mode.PROBLEM : Mode.WORKING;
    }

    boolean lastFailed() {
        return lastAt > 0 && lastResult != Outbox.OK;
    }

    String headline() {
        switch (mode()) {
            case SETUP: {
                int left = STEPS - doneCount();
                return left == 1 ? "한 단계만 남았어요" : left == STEPS ? "시계와 연결해 볼까요?" : left + "단계 남았어요";
            }
            case OFF: return "알림 보내기를 꺼 뒀어요";
            case WORKING: return "잘 작동하고 있어요";
            default: break;
        }
        switch (next()) {
            case ACCESS: return "알림을 읽지 못하고 있어요";
            case WATCH: return watch == GarminLink.NO_GARMIN ? "가민 커넥트와 끊겼어요" : "시계와 연결이 끊겼어요";
            case BATTERY: return "배터리 제한이 다시 걸렸어요";
            case GARMIN: return "가민 기본 알림이 켜져 있어요";
            default: return "마지막 알림이 가지 않았어요";
        }
    }

    String detail() {
        switch (mode()) {
            case SETUP: return "아래 단계를 끝내면 충전할 때 시계가 조용해져요.";
            case OFF: return "지금은 시계로 알림이 가지 않아요. 아래에서 다시 켤 수 있어요.";
            case WORKING:
                return lastFailed() ? "마지막 알림은 시계가 떨어져 있어서 가지 않았어요. 지금은 연결돼 있어요."
                        : "알림이 오면 시계가 진동하고, 충전 중에는 조용해요.";
            default: break;
        }
        switch (next()) {
            case ACCESS: return "알림 읽기를 다시 허용하면 이어서 보내요.";
            case WATCH: return watchReason(watch);
            case BATTERY: return "그대로 두면 알림이 늦거나 빠질 수 있어요.";
            case GARMIN: return "이대로면 충전 중에도 전처럼 울려요. 'Connect'의 알림 읽기를 꺼 주세요.";
            default: return MainActivity.reason(lastResult) + ". 시험 알림으로 다시 확인해 보세요.";
        }
    }

    static String watchReason(int watch) {
        if (watch == GarminLink.NO_GARMIN) return "가민 커넥트 앱이 켜져 있는지 확인해 주세요.";
        if (watch == GarminLink.WATCH_OFF) return "시계가 가까이 있고 가민 커넥트에 연결돼 있는지 확인해 주세요.";
        if (watch == GarminLink.NO_WATCH_APP) return "시계에 '충전 무진동' 앱이 없다고 나와요. 4번 시험이 되면 괜찮아요.";
        return "확인하는 중이에요.";
    }

    String watchWord() {
        if (watchOk()) return "연결됨";
        return watch == CHECKING ? "확인 중" : watch == GarminLink.NO_WATCH_APP ? "앱 없음" : "끊김";
    }
}
