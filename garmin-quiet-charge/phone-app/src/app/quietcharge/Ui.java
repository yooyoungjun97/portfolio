package app.quietcharge;

import android.app.Activity;
import android.content.res.ColorStateList;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

/** 두 화면이 함께 쓰는 조각들. */
final class Ui {
    static final Typeface MEDIUM = Typeface.create("sans-serif-medium", Typeface.NORMAL);
    static final int FILL = ViewGroup.LayoutParams.MATCH_PARENT;
    static final int WRAP = ViewGroup.LayoutParams.WRAP_CONTENT;

    private final Activity a;

    Ui(Activity a) {
        this.a = a;
    }

    int dp(float v) {
        return Math.round(v * a.getResources().getDisplayMetrics().density);
    }

    int color(int id) {
        return a.getColor(id);
    }

    LinearLayout column() {
        LinearLayout l = new LinearLayout(a);
        l.setOrientation(LinearLayout.VERTICAL);
        return l;
    }

    LinearLayout row() {
        LinearLayout l = new LinearLayout(a);
        l.setGravity(Gravity.CENTER_VERTICAL);
        return l;
    }

    /** 여러 줄을 담는 둥근 판. */
    LinearLayout panel(int color) {
        LinearLayout l = column();
        GradientDrawable g = new GradientDrawable();
        g.setColor(color);
        g.setCornerRadius(dp(24));
        l.setBackground(g);
        l.setClipToOutline(true);
        return l;
    }

    TextView text(String s, float sp, int color, Typeface face) {
        TextView t = new TextView(a);
        t.setText(keepWords(s));
        t.setContentDescription(s);
        t.setTextSize(sp);
        t.setTextColor(color(color));
        t.setTypeface(face);
        return t;
    }

    /** 한글 낱말 가운데에서 줄이 바뀌지 않게 글자 사이를 보이지 않는 이음 글자로 잇는다. */
    static String keepWords(String s) {
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (i > 0 && !Character.isWhitespace(c) && !Character.isWhitespace(s.charAt(i - 1))) b.append('\u2060');
            b.append(c);
        }
        return b.toString();
    }

    ImageView icon(int id, int color, float size) {
        ImageView v = new ImageView(a);
        v.setImageResource(id);
        v.setImageTintList(ColorStateList.valueOf(color(color)));
        v.setLayoutParams(new LinearLayout.LayoutParams(dp(size), dp(size)));
        return v;
    }

    View line(float left) {
        View v = new View(a);
        v.setBackgroundColor(color(R.color.line));
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(FILL, Math.max(1, dp(1)));
        p.leftMargin = dp(left);
        p.rightMargin = dp(20);
        v.setLayoutParams(p);
        return v;
    }

    /** 채운 버튼. */
    TextView filled(String s, View.OnClickListener l) {
        return button(s, R.color.on_accent, color(R.color.accent), l);
    }

    /** 옅은 버튼. */
    TextView soft(String s, View.OnClickListener l) {
        int c = color(R.color.accent);
        return button(s, R.color.accent, (c & 0x00FFFFFF) | 0x1F000000, l);
    }

    private TextView button(String s, int text, int fill, View.OnClickListener l) {
        TextView t = text(s, 16, text, MEDIUM);
        t.setGravity(Gravity.CENTER);
        t.setMinHeight(dp(48));
        t.setPadding(dp(20), dp(11), dp(20), dp(11));
        GradientDrawable g = new GradientDrawable();
        g.setColor(fill);
        g.setCornerRadius(dp(26));
        t.setBackground(new RippleDrawable(ColorStateList.valueOf(color(R.color.press)), g, null));
        t.setOnClickListener(l);
        return t;
    }

    Drawable ripple() {
        return new RippleDrawable(ColorStateList.valueOf(color(R.color.press)), null, new android.graphics.drawable.ColorDrawable(0xFFFFFFFF));
    }

    static LinearLayout.LayoutParams at(int w, int h, int left, int top, int right, int bottom) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(w, h);
        p.setMargins(left, top, right, bottom);
        return p;
    }

    static LinearLayout.LayoutParams grow() {
        return new LinearLayout.LayoutParams(0, WRAP, 1);
    }
}
