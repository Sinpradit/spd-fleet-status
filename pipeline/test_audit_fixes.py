# -*- coding: utf-8 -*-
"""เคสจากการตรวจบั๊ก 30 ธค 69 (ข้อมูลจริงใน fleet-status.json ย้อนหลัง)
รัน: python pipeline/test_audit_fixes.py   (ออฟไลน์ ไม่ยิงเน็ต)"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run  # noqa: E402

run._osrm_fail = 99
C = run.PROV_CENTROIDS
HOME = run.BASE_LATLON
POIS = {run._norm(run.HOME_POI): {"name": run.HOME_POI, "lat": HOME[0], "lon": HOME[1],
                                   "radius": 300, "poly": None}}
TODAY = "20 พย 69"
fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  <- {detail}"))
    if not cond:
        fails.append(name)


def one(prov, pos, route, *, prev=None, heading=90, trips=None, date=TODAY, num="9999", gps=True):
    rec = {"truck_name": f"70-{num}", "province_th": prov, "district_th": "อ.",
           "lat": pos[0], "lon": pos[1], "heading": heading, "gps_speed": 0,
           "status_name_th": "รถจอด", "time": "2026-11-20 12:00:00"}
    out = run.classify([], [rec] if gps else [], {num: {"route": route, "date": date}}, {TODAY}, set(),
                       POIS, roster=[num], drivers={num: "ทดสอบ"}, gps2=None,
                       prev_pos={num: prev or pos}, future_dates=set(), manual_groups={},
                       prev_trips=trips or {}, history={}, now=None)
    return out[0]


def toward_home(pos, km):
    """จุดที่ใกล้บ้านขึ้น km กม. (ตามเส้นตรงไปบ้าน)"""
    d = run._haversine_m(pos[0], pos[1], HOME[0], HOME[1]) / 1000
    f = km / d
    return (pos[0] + (HOME[0] - pos[0]) * f, pos[1] + (HOME[1] - pos[1]) * f)


# 1) เข้าใกล้บ้าน 1.8 กม. รอบเดียว (จอดพัก/ถนนโค้ง) ≠ ส่งของแล้ว (2792 5 ธค 69, 2270 25 ธค 69)
R = "เจียเม้ง-แหลมฉบัง-"
K = run.trip_key(run.route_waypoints(R), TODAY)
BUR = C["บุรีรัมย์"]
km = run._haversine_m(HOME[0], HOME[1], BUR[0], BUR[1]) / 1000
t = one("บุรีรัมย์", toward_home(BUR, 1.8), R, prev=BUR,
        trips={"9999": {"key": K, "max_km": km, "reached": False, "seen": True}})
check("ขยับเข้าบ้าน 1.8 กม. รอบเดียว = ยังไปส่ง", t["category"] == "working" and not t["trip"]["reached"],
      (t["category"], t["reason"], t["trip"]))
# วกกลับจริง ≥ 25 กม. ยังนับว่าส่งแล้ว
t = one("บุรีรัมย์", toward_home(BUR, 30), R, prev=toward_home(BUR, 28),
        trips={"9999": {"key": K, "max_km": km, "reached": False, "seen": True}})
check("วกกลับ 30 กม. = ส่งแล้ว รอรับงานกลับ", t["category"] == "find_return" and t["trip"]["reached"],
      (t["category"], t["reason"]))

# 2) ขาเดียว ปลายทางไม่รู้จังหวัด + ความจำเห็นวิ่งออกมาแล้ว → ยังไปส่ง ไม่ใช่ "เลยจุดนับขาไป" (2187 24 ธค 69)
RU = "กิจอุดม-คลองเตยไม่รู้จัก-"
KU = run.trip_key(run.route_waypoints(RU), TODAY)
KOR = C["นครราชสีมา"]
t = one("นครราชสีมา", KOR, RU, trips={"9999": {"key": KU, "max_km": 230, "reached": False, "seen": True}})
check("ปลายทางไม่รู้จังหวัด เห็นวิ่งออก = กำลังไปส่ง", t["category"] == "working" and t["leg"] == "out",
      (t["category"], t["reason"]))
check("ขาไปหาปลายทางไม่ได้ = ไม่บอก ETA ถึงบ้าน", "ถึงบ้าน" not in t["reason"], t["reason"])
t = one("นครราชสีมา", KOR, RU, trips={"9999": {"key": KU, "max_km": 300, "reached": True, "seen": True}})
check("ปลายทางไม่รู้จังหวัด ส่งแล้ว = รอรับงานกลับ", t["category"] == "find_return", (t["category"], t["reason"]))
t = one("นครราชสีมา", KOR, RU)
check("ไม่มีความจำ = จุดนับโซนแบบเดิม", t["category"] == "find_return", (t["category"], t["reason"]))

# 3) DTC ส่งจังหวัด "-" (พิกัดดี) ตอนจอดบ้าน ≠ โซน 5 (3070 12 ธค 69 08:04)
SSK = C["ศรีสะเกษ"]
t = one("-", SSK, "เจียเม้ง-แหลมฉบัง-")
check("จังหวัด '-' ใช้พิกัดแทน → ยังรอออก", t["category"] == "working" and t["province"] == "ศรีสะเกษ",
      (t["category"], t["province"], t["reason"]))

# 4) จุดที่ 2 อยู่โซนบ้าน (รับของเพิ่ม) → ปลายทางขาไปคือจุดนอกโซนบ้านถัดไป
t = one("สุรินทร์", C["สุรินทร์"], "เจียเม้ง-พูนศักดิ์-สุพรรณบุรี-", heading=270)
check("รับของจุดที่ 2 ในโซนบ้าน ≠ ถึงปลายทาง", t["category"] != "find_return", (t["category"], t["reason"]))

# 5) งานทอย ไม่มี GPS = หางานไป (ล็อกทอย)
t = one(None, (0, 0), "ทอย โชคชัยไพบูลย์-ซีพีโนนคูณ", gps=False)
check("ทอย ไม่มี GPS = หางานไป", t["category"] == "find_outbound", (t["category"], t["reason"]))

print("\nALL PASS" if not fails else f"\n{len(fails)} FAIL: {fails}")
sys.exit(1 if fails else 0)
