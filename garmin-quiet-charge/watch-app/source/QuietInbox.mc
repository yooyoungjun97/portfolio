import Toybox.Application;
import Toybox.Lang;
import Toybox.Notifications;
import Toybox.System;
import Toybox.Time;

// 휴대폰에서 온 알림 하나를 띄울지 넘길지 정한다. 내용은 저장하지 않는다.
// 휴대폰 앱과 약속한 모양: [1, 보낸 시각(초), 제목, 부제목, 내용]
(:background)
module QuietInbox {

    const FORMAT = 1;
    const MAX_AGE = 120;  // 2분 넘게 밀린 알림은 버린다.

    function receive(data) {
        if (!(data instanceof Lang.Array) || data.size() < 5 || data[0] != FORMAT) {
            return;
        }
        if (!QuietState.isOn() || isRepeat(data)) {
            return;
        }
        if (QuietState.isCharging()) {
            QuietState.addLog(QuietState.SKIPPED);
        } else if (Time.now().value() - data[1] > MAX_AGE) {
            QuietState.addLog(QuietState.LATE);
        } else {
            QuietState.addLog(show(data));
        }
    }

    // 화면 쪽과 닫혀 있을 때 쪽이 같은 메시지를 두 번 받아도 한 번만 울린다.
    function isRepeat(data) {
        var mark = data[1].toString() + ":" + (data[2] + data[3] + data[4]).hashCode();
        if (mark.equals(Application.Storage.getValue("mark"))) {
            return true;
        }
        Application.Storage.setValue("mark", mark);
        return false;
    }

    function show(data) {
        try {
            Notifications.showNotification(data[2], data[3], {
                :body => data[4],
                :dismissPrevious => true
            });
            return QuietState.SHOWN;
        } catch (e) {
            return QuietState.FAILED;
        }
    }
}
