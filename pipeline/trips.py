#!/usr/bin/env python3
"""Trip extraction (เฟส 3): ตัด "เที่ยว" ของรถแต่ละคันจากประวัติ GPS
เที่ยว = ออกจากฐานบริษัท (สถานี "สินประดิษฐ์") -> กลับเข้าฐาน (ข้ามวันได้)
ผลลัพธ์ trips.json: สรุปต่อเที่ยว + ซีรีส์น้ำมัน/ระยะทาง (ให้แอปวาดกราฟรายเที่ยว)

Env: DTC_TOKEN (+ GDRIVE_SA_KEY ไม่จำเป็น — ใช้ GPS ล้วน)
"""
import json
import os
from datetime import datetime, timezone, timedelta

import run as run_mod  # noqa: E402
from run import (dtc_post, dtc_available, fetch_history, fetch_pois, _haversine_m,
                 _norm, EXCLUDE, GROUP_OF)

DAYS_BACK = 7            # สแกนย้อนหลังกี่วัน (เที่ยวยาว ~3-4 วัน + เผื่อ)
BASE_NAME = "สินประดิษฐ์"  # สถานีฐานบริษัท
BASE_EXTRA_M = 300       # buffer เพิ่มจากรัศมีสถานี
MIN_TRIP_KM = 50         # ไกลสุดจากฐานต้องเกินนี้ถึงนับเป็น "เที่ยว" (ตัดวิ่งวนใกล้บ้าน)
MAX_TRIPS_KEEP = 5       # เก็บล่าสุดกี่เที่ยวต่อคัน
SERIES_PTS = 80          # จุดกราฟต่อเที่ยว


def base_geometry(token):
    pois = fetch_pois(token)
    st = pois.get(_norm(BASE_NAME))
    if not st or not st.get("lat"):
        raise SystemExit("base station not found: " + BASE_NAME)
    r = (st.get("radius") or 200) + BASE_EXTRA_M
    return st["lat"], st["lon"], r


def parse_pts(raw_pts):
    """history dicts -> [(dt, lat, lon, fuel%|None)] เรียงเวลา"""
    out = []
    for p in raw_pts:
        try:
            la, lo = float(p.get("lat") or 0), float(p.get("lon") or 0)
            if not la or not lo:
                continue
            dt = datetime.strptime(p["time"][:19], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, KeyError):
            continue
        fuel = None
        o = str(p.get("oil") or "")
        if "/" in o:
            try:
                fuel = int(float(o.split("/")[0]))
            except (TypeError, ValueError):
                fuel = None
        out.append((dt, la, lo, fuel))
    out.sort(key=lambda x: x[0])
    return out


def segment_trips(pts, blat, blon, brad):
    """ตัดช่วง ออกฐาน->กลับฐาน; คืน list ของ segment (list จุด) + segment ที่ยังไม่จบ"""
    trips, cur = [], None
    prev_in = True
    for pt in pts:
        in_base = _haversine_m(pt[1], pt[2], blat, blon) <= brad
        if prev_in and not in_base:
            cur = [pt]                     # เพิ่งออกจากฐาน
        elif cur is not None:
            cur.append(pt)
            if in_base:                    # กลับถึงฐาน = จบเที่ยว
                trips.append((cur, False))
                cur = None
        prev_in = in_base
    if cur is not None and len(cur) >= 2:
        trips.append((cur, True))          # เที่ยวที่ยังวิ่งอยู่
    return trips


def _smooth_fuel(seg):
    """median 3 จุด ลดสัญญาณเซนเซอร์เด้ง; คืน list ค่าน้ำมัน (None ได้)"""
    vals = [p[3] for p in seg]
    out = []
    for i in range(len(vals)):
        win = [v for v in vals[max(0, i - 1):i + 2] if v is not None]
        out.append(sorted(win)[len(win) // 2] if win else None)
    return out


def summarize(seg, ongoing, blat, blon, window_start=None):
    dist = 0.0
    maxd = 0.0
    for i in range(1, len(seg)):
        dist += _haversine_m(seg[i - 1][1], seg[i - 1][2], seg[i][1], seg[i][2])
        maxd = max(maxd, _haversine_m(seg[i][1], seg[i][2], blat, blon))
    dist_km, maxd_km = dist / 1000, maxd / 1000
    if maxd_km < MIN_TRIP_KM:
        return None                        # วิ่งวนใกล้บ้าน ไม่นับ
    t0, t1 = seg[0][0], seg[-1][0]
    # เที่ยวชนขอบหน้าต่างสแกน = เริ่มจริงก่อนหน้านั้น (เวลา/กม. เป็นค่าขั้นต่ำ)
    start_estimated = bool(window_start and (t0 - window_start).total_seconds() < 3600)
    sm = _smooth_fuel(seg)
    fuels = [v for v in sm if v is not None]
    refuels = 0
    for i in range(1, len(sm)):
        a, b = sm[i - 1], sm[i]
        if a is not None and b is not None and b - a >= 10:
            refuels += 1
    if refuels > 6:
        refuels = None                     # สัญญาณเซนเซอร์เด้งเกินเหตุ นับไม่ได้
    # ซีรีส์สำหรับกราฟ: [เวลา "d/m HH:MM", fuel, กม.สะสม]
    series = []
    cum = 0.0
    for i, p in enumerate(seg):
        if i:
            cum += _haversine_m(seg[i - 1][1], seg[i - 1][2], p[1], p[2]) / 1000
        series.append([p[0].strftime("%d/%m %H:%M"),
                       p[3], round(cum, 1)])
    if len(series) > SERIES_PTS:
        step = len(series) / SERIES_PTS
        series = [series[int(i * step)] for i in range(SERIES_PTS)] + [series[-1]]
    return {
        "start": t0.strftime("%Y-%m-%d %H:%M"),
        "start_estimated": start_estimated,
        "end": None if ongoing else t1.strftime("%Y-%m-%d %H:%M"),
        "ongoing": ongoing,
        "hours": round((t1 - t0).total_seconds() / 3600, 1),
        "km": round(dist_km),
        "max_km_from_base": round(maxd_km),
        "fuel_start": fuels[0] if fuels else None,
        "fuel_end": fuels[-1] if fuels else None,
        "refuels": refuels,
        "series": series,
    }


MIN_REFUEL_JUMP = 10     # น้ำมันเพิ่ม >= นี้ = เติมน้ำมัน
MAX_CYCLES_KEEP = 3      # เก็บกี่รอบถังล่าสุด
CYCLE_SERIES_PTS = 60


def fuel_cycles(pts):
    """รอบถังน้ำมัน: ตัดช่วง 'เติม -> ก่อนเติมรอบถัดไป' จากสตรีมทั้งหน้าต่าง
    คืน list รอบ (ใหม่สุดก่อน) หรือ None ถ้าเซนเซอร์เด้งเกินเชื่อถือ"""
    sm = _smooth_fuel(pts)
    refuel_idx = [i for i in range(1, len(sm))
                  if sm[i] is not None and sm[i - 1] is not None
                  and sm[i] - sm[i - 1] >= MIN_REFUEL_JUMP]
    if len(refuel_idx) > 12:
        return None                       # สัญญาณเด้งผิดปกติ
    if not any(v is not None for v in sm):
        return []
    bounds = [0] + refuel_idx + [len(pts)]
    cycles = []
    for bi in range(len(bounds) - 1):
        s, e = bounds[bi], bounds[bi + 1]
        seg = pts[s:e]
        segsm = sm[s:e]
        fu = [(i, v) for i, v in enumerate(segsm) if v is not None]
        if len(seg) < 5 or len(fu) < 2:
            continue
        km = 0.0
        for i in range(s + 1, e):
            km += _haversine_m(pts[i - 1][1], pts[i - 1][2],
                               pts[i][1], pts[i][2]) / 1000
        f0, f1 = fu[0][1], fu[-1][1]
        drop = f0 - f1
        series = []
        cum = 0.0
        for i in range(len(seg)):
            if i:
                cum += _haversine_m(seg[i - 1][1], seg[i - 1][2],
                                    seg[i][1], seg[i][2]) / 1000
            series.append([seg[i][0].strftime("%d/%m %H:%M"),
                           segsm[i], round(cum, 1)])
        if len(series) > CYCLE_SERIES_PTS:
            step = len(series) / CYCLE_SERIES_PTS
            series = [series[int(i * step)]
                      for i in range(CYCLE_SERIES_PTS)] + [series[-1]]
        cycles.append({
            "refueled_at": seg[0][0].strftime("%Y-%m-%d %H:%M"),
            "starts_at_refuel": bi > 0,     # รอบแรกอาจเริ่มกลางถัง (ขอบหน้าต่าง)
            "until": seg[-1][0].strftime("%Y-%m-%d %H:%M"),
            "open": bi == len(bounds) - 2,  # รอบล่าสุด ยังไม่เติมรอบใหม่
            "fuel_start": f0,
            "fuel_end": f1,
            "km": round(km),
            "km_per_pct": round(km / drop, 1) if drop >= 5 and km > 10 else None,
            "series": series,
        })
    return cycles[-MAX_CYCLES_KEEP:][::-1]


def gps2_streams():
    """สตรีมของรถ GPS เจ้าที่ 2 จาก gps2-history.jsonl -> {num: [(dt,lat,lon,fuel)]}"""
    out = {}
    try:
        with open("gps2-history.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    dt = datetime.strptime(str(r["time"])[:19], "%Y-%m-%d %H:%M:%S")
                    la, lo = float(r["lat"]), float(r["lon"])
                except (TypeError, ValueError, KeyError):
                    continue
                fu = r.get("fuel")
                out.setdefault(r.get("num"), {})[dt] = (dt, la, lo,
                                                        int(fu) if fu is not None else None)
    except FileNotFoundError:
        pass
    return {n: [byt[k] for k in sorted(byt)] for n, byt in out.items()}


def main():
    token = os.environ["DTC_TOKEN"]
    now = datetime.now(timezone(timedelta(hours=7)))
    start = (now - timedelta(days=DAYS_BACK)).strftime("%Y-%m-%d 00:00:00")
    end = now.strftime("%Y-%m-%d %H:%M:%S")
    # DTC ล่ม/ค้าง (หรือดึงสถานีฐานไม่ได้) → คง trips.json เดิมไว้ ไม่ล้ม workflow รอบหน้าค่อยคำนวณใหม่
    try:
        blat, blon, brad = base_geometry(token)
        vm = dtc_post("/getVehicleMaster", {"api_token_key": token})
    except (Exception, SystemExit) as e:
        print(f"::warning title=trips skipped::{e!r:.160} — คง trips.json เดิมไว้")
        return
    gid_by_num = {v["vehicle_name"].replace("70-", ""): v["gps_id"]
                  for v in vm.get("data", [])}
    ws = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")   # ขอบหน้าต่างสแกน

    result = {}
    cycles = {}
    failed = set()
    for num, gid in sorted(gid_by_num.items()):
        if num in EXCLUDE:
            continue
        pts = parse_pts(fetch_history(token, gid, start, end))
        if gid in run_mod._hist_failed:  # ดึงพัง (≠ ไม่มีจุด) → ใช้ของเดิมคันนี้ ไม่ลบทิ้ง 3 ชม.
            failed.add(num)
            continue
        if len(pts) < 5:
            continue
        trips = []
        for seg, ongoing in segment_trips(pts, blat, blon, brad):
            s = summarize(seg, ongoing, blat, blon, ws)
            if s:
                trips.append(s)
        if trips:
            result[num] = trips[-MAX_TRIPS_KEEP:][::-1]   # ใหม่สุดก่อน
        cy = fuel_cycles(pts)
        if cy:
            cycles[num] = cy

    if not dtc_available():              # DTC ล่มกลางทาง → ประวัติไม่ครบ อย่าเขียนทับของเดิม
        print("::warning title=trips skipped::DTC ล่มระหว่างดึงประวัติ — คง trips.json เดิมไว้")
        return

    # รถ GPS เจ้าที่ 2 (จากประวัติสะสมของเรา)
    for num, pts in gps2_streams().items():
        # หน้าต่างเดียวกับรถ DTC — เดิมส่งประวัติทั้งหมดตั้งแต่ ก.ค. → เติมน้ำมัน > 12 ครั้ง = fuel_cycles ว่างตลอด
        pts = [p for p in pts if p[0] >= ws]
        if num in EXCLUDE or len(pts) < 5:
            continue
        if num not in result:
            trips = []
            for seg, ongoing in segment_trips(pts, blat, blon, brad):
                s = summarize(seg, ongoing, blat, blon, ws)
                if s:
                    trips.append(s)
            if trips:
                result[num] = trips[-MAX_TRIPS_KEEP:][::-1]
        if num not in cycles:
            cy = fuel_cycles(pts)
            if cy:
                cycles[num] = cy

    if failed:
        try:
            with open("trips.json", encoding="utf-8") as f:
                old = json.load(f)
            for num in failed:
                if num in (old.get("trips") or {}):
                    result.setdefault(num, old["trips"][num])
                if num in (old.get("fuel_cycles") or {}):
                    cycles.setdefault(num, old["fuel_cycles"][num])
            print(f"trips: ดึงประวัติไม่สำเร็จ {sorted(failed)} → ใช้ของเดิม")
        except (OSError, ValueError):
            pass

    doc = {"generated_at": now.isoformat(), "days_back": DAYS_BACK,
           "trips": result, "fuel_cycles": cycles}
    with open("trips.json", "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    ntr = sum(len(v) for v in result.values())
    ncy = sum(len(v) for v in cycles.values())
    print(f"trips.json: {len(result)} trucks, {ntr} trips, "
          f"{len(cycles)} trucks with fuel cycles ({ncy} cycles)")


if __name__ == "__main__":
    main()
