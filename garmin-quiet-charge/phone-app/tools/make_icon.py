"""앱 아이콘(벡터)을 만든다. 직접 그린 둥근 러닝 시계에, 번개를 품은 종(충전 중 알림)을 넣었다."""
import math, sys
BG, STRAP, EDGE, RING = (sys.argv[1:5] + ['#1A2329', '#3D4B55', '#DCE5EA', '#2EC4D9'][len(sys.argv) - 1:])[:4]
HEAD = '<?xml version="1.0" encoding="utf-8"?>\n<vector xmlns:android="http://schemas.android.com/apk/res/android" android:width="108dp" android:height="108dp" android:viewportWidth="108" android:viewportHeight="108">\n'
def path(d, fill=None, stroke=None, w=0, cap='butt', join='round'):
    s = f'    <path android:pathData="{d}"'
    if fill: s += f' android:fillColor="{fill}"'
    if stroke: s += f' android:strokeColor="{stroke}" android:strokeWidth="{w}" android:strokeLineCap="{cap}" android:strokeLineJoin="{join}"'
    return s + '/>\n'
def polar(a, r): a = math.radians(a); return 54 + r * math.cos(a), 54 + r * math.sin(a)
def arc(a0, a1, r):
    x0, y0 = polar(a0, r); x1, y1 = polar(a1, r)
    return f'M{x0:.2f},{y0:.2f} A{r},{r} 0 {int(a1 - a0 > 180)} 1 {x1:.2f},{y1:.2f}'
def circle(r): return f'M{54-r},54 a{r},{r} 0 1,0 {2*r},0 a{r},{r} 0 1,0 -{2*r},0 Z'
def around(d, k):  # 가운데(54,54)를 기준으로 키운다
    out, nums = [], d.split(' ')
    for t in nums:
        c = t[0] if t[0].isalpha() else ''; b = t[len(c):]
        out.append(c + ','.join(f'{54 + (float(v) - 54) * k:.2f}' for v in b.split(',')) if b else c)
    return ' '.join(out)
BELL = around('M54,40.5 C47.6,40.5 43.8,45.2 43.8,51.2 L43.8,57.2 L41,61.6 C40.6,62.5 41.1,63.4 42.1,63.4 L65.9,63.4 C66.9,63.4 67.4,62.5 67,61.6 L64.2,57.2 L64.2,51.2 C64.2,45.2 60.4,40.5 54,40.5 Z', 1.0)
strap = 'M41,0 L67,0 L71,32 L37,32 Z M37,76 L71,76 L67,108 L41,108 Z'
KNOB, FACE = '#93A2AC', '#212A30'
knobs = [(-33, -23), (23, 33), (147, 157), (175.5, 184.5), (203, 213)]
SMALL_BOLT = 'M56.4,45.2 L49.2,54.2 L53,54.2 L51.2,60.4 L58.8,51 L54.8,51 Z'
CLAP = 'M50.3,64.4 A3.7,3.7 0 0 0 57.7,64.4 Z'
ticks = ''.join(path('M{:.2f},{:.2f} L{:.2f},{:.2f}'.format(*polar(a, 25.2), *polar(a, 23.4)), None, '#A9B6BE', 1.1) for a in range(0, 360, 30))
fg = HEAD + path(strap, STRAP)
fg += ''.join(path(arc(a, b, 28.6), None, KNOB, 3.4, cap='round') for a, b in knobs)
fg += path(circle(27.8), EDGE) + path(circle(26.4), FACE) + ticks + path(circle(22.4), '#070A0C') + path(circle(20.6), None, RING, 2.4)
fg += path(around(BELL, 0.92), '#F4F8FA') + path(CLAP, '#F4F8FA') + path(SMALL_BOLT, '#070A0C') + '</vector>\n'
open('res/drawable/icon_fg.xml', 'w').write(fg)
mono = HEAD + path(strap, '#59000000') + ''.join(path(arc(a, b, 28.6), None, '#000000', 3.4, cap='round') for a, b in knobs)
mono += path(circle(26), None, '#000000', 3.4) + path(around(BELL, 0.92), '#000000') + path(CLAP, '#000000') + '</vector>\n'
open('res/drawable/icon_mono.xml', 'w').write(mono)
import re
p = 'res/values/colors.xml'; s = open(p).read()
open(p, 'w').write(re.sub(r'(name="icon_bg">)[^<]*', r'\g<1>' + BG, s))
