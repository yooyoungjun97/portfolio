import Toybox.Lang;
import Toybox.System;

// 시계 언어가 한국어면 한국어로, 아니면 영어로 보여 준다.
module QuietText {

    function isKorean() {
        return System.getDeviceSettings().systemLanguage == System.LANGUAGE_KOR;
    }

    function pick(kor, eng) {
        return isKorean() ? kor : eng;
    }
}
