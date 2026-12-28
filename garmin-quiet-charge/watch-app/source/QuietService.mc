import Toybox.Background;
import Toybox.Lang;
import Toybox.System;

// 앱이 닫혀 있어도 휴대폰에서 메시지가 오면 시계가 불러 주는 부분.
(:background)
class QuietService extends System.ServiceDelegate {

    function initialize() {
        ServiceDelegate.initialize();
    }

    function onPhoneAppMessage(msg) {
        QuietInbox.receive(msg.data);
        Background.exit(null);
    }

    // 처음 시험판의 타이머가 남아 있을 때만 불린다. 지우고 끝낸다.
    function onTemporalEvent() {
        try {
            Background.deleteTemporalEvent();
        } catch (e) {
        }
        Background.exit(null);
    }
}
