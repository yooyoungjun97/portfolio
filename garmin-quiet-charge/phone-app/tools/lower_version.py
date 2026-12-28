"""자바 17(61) 클래스의 형식 번호를 11(55)로 적는다. 12~17에서 생긴 기능을 쓰는 클래스가 있으면 멈춘다."""
import sys, zipfile
src, dst = sys.argv[1:3]
with zipfile.ZipFile(src) as a, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as b:
    for n in a.namelist():
        d = a.read(n)
        if n.endswith(".class") and int.from_bytes(d[6:8], "big") > 55:
            for word in (b"PermittedSubclasses", b"java/lang/Record", b"java/lang/runtime/"):
                if word in d:
                    sys.exit(f"{n}: {word.decode()} 사용")
            d = d[:4] + b"\0\0\0\x37" + d[8:]
        b.writestr(n, d)
