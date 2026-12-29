"""ユアトリップの空室カレンダーのデータがHTMLのどこにあるかを調べる (各1回だけ読み込む)。"""
import re, urllib.request
def get(u):
    req = urllib.request.Request(u, headers={"User-Agent": "restrant-vacancy-watcher/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")
h = get("https://urtrip.jp/disney-hotel-miracosta-booking-guide/")
i = h.index("VACANCY_CALENDAR\""); j = h.index("2027-02-08")
print("## calendar head"); print(h[i:i+200])
k = h.rfind("<script", 0, j); e = h.index("</script>", j)
print("## data script", k, e); print(h[k:e+9])
print("## after", h[e:e+800])
for n in ("120", "131", "132", "117"):
    for m in re.finditer(r'id="room_%s"' % n, h):
        print("## room", n, m.start()); print(h[max(0, m.start()-300):m.start()+2500])
print("## all room ids")
for m in re.finditer(r'id="(room_\d+)"', h): print(m.group(1), m.start())
print("## h3"); 
for m in re.finditer(r"<h[23][^>]*>.*?</h[23]>", h, re.S): print(m.start(), m.group(0)[:200])
print("## js"); print(get("https://urtrip.jp/wp-content/uploads/upload_area/js/tdr_room_calendar.js"))
