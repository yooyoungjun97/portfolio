import Toybox.Application;
import Toybox.Lang;
import Toybox.System;

// 화면과 백그라운드가 함께 쓰는 상태: 켜짐 여부와 최근 기록(시각과 결과만).
(:background)
module QuietState {

    // 기록 한 줄의 결과
    const SHOWN = 1;    // 알림을 띄움
    const SKIPPED = 2;  // 충전 중이라 넘김
    const FAILED = 3;   // 알림을 띄우려다 오류
    const LATE = 4;     // 너무 늦게 와서 버림

    const MAX_LOG = 4;

    function isCharging() {
        return System.getSystemStats().charging == true;
    }

    function isOn() {
        return Application.Storage.getValue("on") != false;
    }

    function setOn(on) {
        Application.Storage.setValue("on", on);
    }

    // 최근 것이 맨 앞. 한 줄은 [시, 분, 결과]
    function getLog() {
        var log = Application.Storage.getValue("log");
        return log == null ? [] : log;
    }

    function addLog(result) {
        var now = System.getClockTime();
        var old = getLog();
        var log = [[now.hour, now.min, result]];
        for (var i = 0; i < old.size() && log.size() < MAX_LOG; i++) {
            log.add(old[i]);
        }
        Application.Storage.setValue("log", log);
    }
}
