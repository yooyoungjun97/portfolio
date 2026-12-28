package app.quietcharge;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.graphics.Shader;
import android.graphics.Typeface;
import android.view.View;

/** 버튼 다섯 개 달린 둥근 러닝 시계. 데이터 칸 세 개로 지금 상태를 보여 준다. */
final class WatchView extends View {

    private static final int DIAL = 0xFF050709;
    private static final int DIAL_TEXT = 0xFFF3F7F9;
    private static final int DIAL_SUB = 0xFF8D9CA6;
    private static final int DIAL_LINE = 0xFF27323A;
    private static final int GOOD = 0xFF2EC4D9;
    private static final int BAD = 0xFFFFB547;
    private static final int OFF = 0xFF55636C;

    private final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Typeface digits = Typeface.create("sans-serif-condensed", Typeface.BOLD);
    private final Typeface medium = Typeface.create("sans-serif-medium", Typeface.NORMAL);
    private final float size;

    private String topValue = "";
    private boolean topBad;
    private String midLabel = "";
    private String midPrefix = "";
    private String midValue = "";
    private boolean midBad;
    private String lowLabel = "충전 중";
    private String lowValue = "조용";
    private int ring = GOOD;
    private int parts = 1;
    private boolean[] filled = {true};

    WatchView(Context c, float sizeDp) {
        super(c);
        size = sizeDp;
    }

    void fields(String top, boolean topBad, String midLabel, String midPrefix, String midValue, boolean midBad, String low) {
        topValue = top;
        this.topBad = topBad;
        this.midLabel = midLabel;
        this.midPrefix = midPrefix;
        this.midValue = midValue;
        this.midBad = midBad;
        lowValue = low;
        setContentDescription("시계 " + top + ", " + midLabel + " " + midPrefix + " " + midValue + ", 충전 중 " + low);
        invalidate();
    }

    void ring(Status.Mode mode, boolean[] filled) {
        ring = mode == Status.Mode.PROBLEM ? BAD : mode == Status.Mode.OFF ? OFF : GOOD;
        this.filled = filled;
        parts = filled.length;
        invalidate();
    }

    @Override
    protected void onMeasure(int w, int h) {
        setMeasuredDimension(MeasureSpec.getSize(w), Math.round(dp(size + 56)));
    }

    private float dp(float v) {
        return v * getResources().getDisplayMetrics().density;
    }

    @Override
    protected void onDraw(Canvas c) {
        float cx = getWidth() / 2f;
        float cy = getHeight() / 2f;
        float r = dp(size) / 2f;
        strap(c, cx, cy, r);
        buttons(c, cx, cy, r);
        p.setStyle(Paint.Style.FILL);
        p.setColor(getContext().getColor(R.color.case_edge));
        c.drawCircle(cx, cy, r, p);
        p.setColor(getContext().getColor(R.color.case_face));
        c.drawCircle(cx, cy, r - dp(2), p);
        ticks(c, cx, cy, r - dp(7));
        p.setStyle(Paint.Style.FILL);
        p.setColor(DIAL);
        float dial = r - dp(17);
        c.drawCircle(cx, cy, dial, p);
        ringOf(c, cx, cy, dial - dp(6));
        face(c, cx, cy, dial);
    }

    private void strap(Canvas c, float cx, float cy, float r) {
        int color = getContext().getColor(R.color.strap);
        int clear = getContext().getColor(R.color.bg);
        float top = r * 0.60f;
        float far = r * 0.50f;
        for (int s = -1; s <= 1; s += 2) {
            float edge = cy + s * getHeight() / 2f;
            float in = cy + s * r * 0.80f;
            Path strap = new Path();
            strap.moveTo(cx - top, in);
            strap.lineTo(cx - far, edge);
            strap.lineTo(cx + far, edge);
            strap.lineTo(cx + top, in);
            strap.close();
            p.setStyle(Paint.Style.FILL);
            p.setShader(new LinearGradient(0, in, 0, edge, new int[]{color, color, mix(color, clear, 0.35f), mix(color, clear, 0.82f), clear},
                    new float[]{0f, 0.2f, 0.5f, 0.8f, 1f}, Shader.TileMode.CLAMP));
            c.drawPath(strap, p);
            p.setShader(null);
        }
    }

    private static int mix(int a, int b, float t) {
        int r = 0xFF;
        for (int s = 16; s >= 0; s -= 8) {
            int x = (a >> s) & 0xFF;
            int y = (b >> s) & 0xFF;
            r = (r << 8) | Math.round(x + (y - x) * t);
        }
        return r;
    }

    private void buttons(Canvas c, float cx, float cy, float r) {
        p.setStyle(Paint.Style.FILL);
        p.setColor(getContext().getColor(R.color.case_edge));
        for (int a : new int[]{-30, 30, 150, 180, 210}) {
            c.save();
            c.rotate(a, cx, cy);
            float half = dp(a == 180 ? 11 : 14);
            c.drawRoundRect(new RectF(cx + r - dp(4), cy - half, cx + r + dp(6), cy + half), dp(3), dp(3), p);
            c.restore();
        }
    }

    private void ticks(Canvas c, float cx, float cy, float r) {
        p.setStyle(Paint.Style.STROKE);
        p.setStrokeCap(Paint.Cap.BUTT);
        for (int i = 0; i < 60; i++) {
            boolean big = i % 5 == 0;
            p.setStrokeWidth(dp(big ? 2 : 1));
            p.setColor(big ? 0xFFB9C5CC : 0xFF66757F);
            c.save();
            c.rotate(i * 6, cx, cy);
            c.drawLine(cx, cy - r - dp(big ? 3 : 1.5f), cx, cy - r + dp(big ? 5 : 3), p);
            c.restore();
        }
    }

    private void ringOf(Canvas c, float cx, float cy, float r) {
        p.setStyle(Paint.Style.STROKE);
        p.setStrokeWidth(dp(5));
        p.setStrokeCap(Paint.Cap.BUTT);
        RectF box = new RectF(cx - r, cy - r, cx + r, cy + r);
        float gap = parts > 1 ? 5f : 0f;
        float sweep = 360f / parts;
        for (int i = 0; i < parts; i++) {
            p.setColor(filled[i] ? ring : DIAL_LINE);
            c.drawArc(box, -90 + i * sweep + gap / 2, sweep - gap, false, p);
        }
    }

    private void face(Canvas c, float cx, float cy, float dial) {
        float lineY = dial * 0.33f;
        float half = (float) Math.sqrt(dial * dial - lineY * lineY) - dp(20);
        p.setStyle(Paint.Style.STROKE);
        p.setStrokeWidth(dp(1));
        p.setColor(DIAL_LINE);
        c.drawLine(cx - half, cy - lineY, cx + half, cy - lineY, p);
        c.drawLine(cx - half, cy + lineY, cx + half, cy + lineY, p);
        p.setStyle(Paint.Style.FILL);
        p.setTextAlign(Paint.Align.CENTER);

        label(c, "시계", cx, cy - dial * 0.64f);
        value(c, topValue, cx, cy - dial * 0.42f, topBad);

        label(c, midLabel, cx, cy - dial * 0.185f);
        p.setTypeface(digits);
        p.setTextSize(dp(size * 0.20f));
        float wide = p.measureText(midValue);
        p.setTypeface(medium);
        p.setTextSize(dp(size * 0.062f));
        float pre = midPrefix.isEmpty() ? 0 : p.measureText(midPrefix) + dp(6);
        float x = cx - (wide + pre) / 2;
        float y = cy + dial * 0.215f;
        p.setTextAlign(Paint.Align.LEFT);
        p.setColor(DIAL_SUB);
        c.drawText(midPrefix, x, y, p);
        p.setTypeface(digits);
        p.setTextSize(dp(size * 0.20f));
        p.setColor(midBad ? BAD : DIAL_TEXT);
        c.drawText(midValue, x + pre, y, p);
        p.setTextAlign(Paint.Align.CENTER);

        label(c, lowLabel, cx, cy + dial * 0.49f);
        value(c, lowValue, cx, cy + dial * 0.71f, false);
    }

    private void label(Canvas c, String s, float x, float y) {
        p.setTypeface(medium);
        p.setTextSize(dp(size * 0.047f));
        p.setColor(DIAL_SUB);
        c.drawText(s, x, y, p);
    }

    private void value(Canvas c, String s, float x, float y, boolean bad) {
        p.setTypeface(Typeface.DEFAULT_BOLD);
        p.setTextSize(dp(size * 0.082f));
        p.setColor(bad ? BAD : DIAL_TEXT);
        c.drawText(s, x, y, p);
    }
}
