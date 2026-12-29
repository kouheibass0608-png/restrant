"""ユアトリップの空室カレンダーのデータがHTMLのどこにあるかを調べる (1回だけ読み込む)。"""
import re, urllib.request
URL = "https://urtrip.jp/disney-hotel-miracosta-booking-guide/"
req = urllib.request.Request(URL, headers={"User-Agent": "restrant-vacancy-watcher/1.0"})
with urllib.request.urlopen(req, timeout=60) as r:
    body = r.read(); print("HTTP", r.status, dict(r.headers)); 
h = body.decode("utf-8", "replace")
print("length", len(h))
for pat in ["一部更新", "FullCalendar", "2027-02-08", "2027-02-11", "空室がある部屋", "20270208", "360,000", "360000"]:
    ps = [m.start() for m in re.finditer(re.escape(pat), h)]
    print("==", pat, len(ps), ps[:20])
    for p in ps[:3]:
        print("   >>", h[max(0, p-300):p+700].replace("\n", "⏎"))
print("== scripts")
for m in re.finditer(r"<script[^>]*src=[\"']([^\"']+)", h): print(m.group(1))
