package app.quietcharge;

/** 시계 글꼴에 없는 글자(이모지 등)를 빼고 길이를 줄인다. */
final class Clean {
    private Clean() {}

    static String text(CharSequence raw, int max) {
        if (raw == null) return "";
        StringBuilder out = new StringBuilder();
        boolean space = false;
        for (int i = 0; i < raw.length(); i++) {
            char c = raw.charAt(i);
            boolean drop = Character.isSurrogate(c) || c == '\u200d' || c == '\u200b' || c == '\ufeff'
                    || (c >= '\ufe00' && c <= '\ufe0f') || (c >= '\u2066' && c <= '\u2069')
                    || (c >= '\u202a' && c <= '\u202e') || c == '\u200e' || c == '\u200f';
            if (drop) continue;
            if (Character.isWhitespace(c) || Character.isISOControl(c) || c == '\u00a0') {
                space = out.length() > 0;
                continue;
            }
            if (space) {
                out.append(' ');
                space = false;
            }
            out.append(c);
        }
        if (out.length() > max) {
            out.setLength(max - 1);
            out.append('…');
        }
        return out.toString();
    }
}
