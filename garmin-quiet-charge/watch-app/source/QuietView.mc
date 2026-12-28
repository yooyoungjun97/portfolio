import Toybox.Attention;
import Toybox.Background;
import Toybox.Graphics;
import Toybox.Lang;
import Toybox.System;
import Toybox.Timer;
import Toybox.WatchUi;

class QuietView extends WatchUi.View {

    var _timer = null;
    var _message = null;

    function initialize() {
        View.initialize();
    }

    function onShow() {
        // 케이블을 꽂거나 빼면 화면이 바로 바뀌도록 1초마다 다시 그린다.
        _timer = new Timer.Timer();
        _timer.start(method(:onTick), 1000, true);
    }

    function onHide() {
        if (_timer != null) {
            _timer.stop();
            _timer = null;
        }
    }

    function onTick() as Void {
        WatchUi.requestUpdate();
    }

    // 충전 중이면 진동하지 않는다.
    function ringNow() {
        if (QuietState.isCharging()) {
            _message = QuietText.pick("충전 중: 조용해야 정상", "Charging: no buzz = OK");
            return false;
        }
        if (Attention has :vibrate) {
            Attention.vibrate([new Attention.VibeProfile(100, 1000)]);
        }
        _message = QuietText.pick("방금 진동이 와야 정상", "You should feel a buzz");
        return true;
    }

    function turnOn() {
        QuietState.setOn(true);
        Background.registerForPhoneAppMessageEvent();
        _message = null;
    }

    function turnOff() {
        QuietState.setOn(false);
        Background.deletePhoneAppMessageEvent();
        _message = null;
    }

    // 화면에 쓸 줄들: [글, 색]
    function getLines() {
        var lines = [];
        var settings = System.getDeviceSettings();

        if (QuietState.isCharging()) {
            lines.add([QuietText.pick("충전 중", "Charging"), Graphics.COLOR_GREEN]);
        } else {
            lines.add([QuietText.pick("충전 안 함", "Not charging"), Graphics.COLOR_ORANGE]);
        }

        if (QuietState.isOn()) {
            lines.add([QuietText.pick("알림 받기 켜짐", "Alerts: on"), Graphics.COLOR_WHITE]);
        } else {
            lines.add([QuietText.pick("알림 받기 꺼짐", "Alerts: off"), Graphics.COLOR_RED]);
        }

        if (_message != null) {
            lines.add([_message, Graphics.COLOR_YELLOW]);
        }

        // 시계 설정 때문에 진동이 안 오는 경우를 가려낸다.
        if (!settings.vibrateOn) {
            lines.add([QuietText.pick("시계 진동이 꺼져 있어요", "Watch vibration is off"), Graphics.COLOR_RED]);
        }
        if ((settings has :doNotDisturb) && settings.doNotDisturb) {
            lines.add([QuietText.pick("방해금지가 켜져 있어요", "Do Not Disturb is on"), Graphics.COLOR_RED]);
        }

        var log = QuietState.getLog();
        for (var i = 0; i < log.size(); i++) {
            lines.add([formatLog(log[i]), Graphics.COLOR_LT_GRAY]);
        }

        lines.add([QuietText.pick("START: 메뉴", "START: menu"), Graphics.COLOR_BLUE]);
        return lines;
    }

    function formatLog(entry) {
        var result;
        if (entry[2] == QuietState.SHOWN) {
            result = QuietText.pick("알림 띄움", "alert shown");
        } else if (entry[2] == QuietState.SKIPPED) {
            result = QuietText.pick("충전 중 넘김", "skipped");
        } else if (entry[2] == QuietState.LATE) {
            result = QuietText.pick("늦어서 버림", "too late");
        } else {
            result = QuietText.pick("오류", "error");
        }
        return entry[0].format("%02d") + ":" + entry[1].format("%02d") + " " + result;
    }

    function onUpdate(dc) {
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_BLACK);
        dc.clear();

        var font = Graphics.FONT_XTINY;
        var lines = getLines();
        var step = dc.getFontHeight(font);
        var x = dc.getWidth() / 2;
        var y = (dc.getHeight() - step * (lines.size() - 1)) / 2;

        for (var i = 0; i < lines.size(); i++) {
            dc.setColor(lines[i][1], Graphics.COLOR_TRANSPARENT);
            dc.drawText(x, y, font, lines[i][0], Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
            y += step;
        }
    }
}
