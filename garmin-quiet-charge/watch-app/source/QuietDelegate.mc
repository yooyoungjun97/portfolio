import Toybox.Lang;
import Toybox.WatchUi;

// START 버튼(또는 화면 누르기)으로 메뉴를 연다.
class QuietDelegate extends WatchUi.BehaviorDelegate {

    var _view;

    function initialize(view) {
        BehaviorDelegate.initialize();
        _view = view;
    }

    function onSelect() {
        return openMenu();
    }

    function onMenu() {
        return openMenu();
    }

    function openMenu() {
        var menu = new WatchUi.Menu2({:title => QuietText.pick("메뉴", "Menu")});
        menu.addItem(new WatchUi.MenuItem(
            QuietText.pick("지금 울려 보기", "Buzz now"),
            QuietText.pick("충전 중이면 조용해요", "Silent if charging"),
            "now", {}));

        if (QuietState.isOn()) {
            menu.addItem(new WatchUi.MenuItem(
                QuietText.pick("알림 받기 끄기", "Turn alerts off"), null, "off", {}));
        } else {
            menu.addItem(new WatchUi.MenuItem(
                QuietText.pick("알림 받기 켜기", "Turn alerts on"), null, "on", {}));
        }

        WatchUi.pushView(menu, new QuietMenuDelegate(_view), WatchUi.SLIDE_UP);
        return true;
    }
}

class QuietMenuDelegate extends WatchUi.Menu2InputDelegate {

    var _view;

    function initialize(view) {
        Menu2InputDelegate.initialize();
        _view = view;
    }

    function onSelect(item) {
        var id = item.getId();
        if ("now".equals(id)) {
            _view.ringNow();
        } else if ("on".equals(id)) {
            _view.turnOn();
        } else {
            _view.turnOff();
        }
        WatchUi.popView(WatchUi.SLIDE_DOWN);
    }
}
