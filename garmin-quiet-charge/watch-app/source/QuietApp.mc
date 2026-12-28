import Toybox.Application;
import Toybox.Background;
import Toybox.Communications;
import Toybox.Lang;
import Toybox.System;
import Toybox.WatchUi;

// 시작점. 화면(QuietView)과 앱이 닫혀 있을 때 도는 부분(QuietService)을 잇는다.
(:background)
class QuietApp extends Application.AppBase {

    function initialize() {
        AppBase.initialize();
    }

    function getInitialView() {
        // 처음 시험판이 걸어 둔 5분 타이머가 남아 있으면 지운다.
        Background.deleteTemporalEvent();
        if (QuietState.isOn()) {
            Background.registerForPhoneAppMessageEvent();
        }
        // 이 앱을 열어 둔 동안에는 화면 쪽에서 직접 받는다.
        Communications.registerForPhoneAppMessages(method(:onPhone));

        var view = new QuietView();
        return [view, new QuietDelegate(view)];
    }

    function getServiceDelegate() {
        return [new QuietService()];
    }

    function onPhone(msg) as Void {
        QuietInbox.receive(msg.data);
        WatchUi.requestUpdate();
    }

    function onBackgroundData(data) {
        WatchUi.requestUpdate();
    }
}
