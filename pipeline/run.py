#!/usr/bin/env python3
"""Cloud pipeline (runs on GitHub Actions):
  DTC GPS  +  น้ำมัน.xlsx (via service account)  ->  classify 3 categories
  -> write fleet-status.json at repo root.

Secrets via env: DTC_TOKEN, GDRIVE_SA_KEY (service-account JSON string).
"""
import base64
import io
import json
import math
import os
import re
import ssl
import urllib.request
from datetime import datetime, timezone, timedelta

import openpyxl
from google.oauth2 import service_account
from googleapiclient.discovery import build as gbuild
from googleapiclient.http import MediaIoBaseDownload

# ---------- constants ----------
DTC_BASE = "https://gps.dtc.co.th:8099"
FUEL_FILE_ID = "1E-cflW4meaIDhXrv9BxTd1FCXdhX08MUkZnW0DL8Ras"   # ไฟล์ "น้ำมัน" (Google Sheet) ตั้งแต่ 12 พย 69
# (xlsx ตัวเก่า 1tf9x5I7... ถูกเปลี่ยนชื่อเป็น "น้ำมัน(ไม่ใช้).xlsx" — ห้ามกลับไปใช้)
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# ไฟล์แม่แบบรถ+คนขับ (Google Sheet "ทะเบียน-คนขับ-สินประดิษฐ์") — เพิ่ม/ลบรถ แก้คนขับ ที่นี่ที่เดียว
MASTER_FILE_ID = "1PoZlg99nOb6zuGJto95ibMyv-4_9f3CGNlHUqBZexIM"
# ไฟล์ข้อมูล GPS เจ้าที่ 2 (vendor POST เข้า webhook ทุก 30 นาที)
GPS2_FILE_ID = "1IXj3cR32oGcecXvledIlFV0O5lKvX-fV"
# แผนที่ VIN -> เลขรถ (เติมเมื่อ vendor ยืนยัน / เปลี่ยน label เป็นทะเบียนแล้วไม่ต้องใช้)
GPS2_VIN_MAP = {
    "MP1GXZ77NRT001113": "4100",
    "MP1GXZ77NRT001115": "4102",
}
COUNT = 3

# จุดกึ่งกลางจังหวัด (คร่าว ๆ) — แปลงพิกัด GPS เจ้าที่ 2 เป็นจังหวัด
PROV_CENTROIDS = {
    "ศรีสะเกษ": (15.12, 104.32), "อุบลราชธานี": (15.24, 104.85),
    "อำนาจเจริญ": (15.86, 104.63), "ยโสธร": (15.79, 104.15),
    "ร้อยเอ็ด": (16.05, 103.65), "สุรินทร์": (14.88, 103.49),
    "บุรีรัมย์": (14.99, 103.10), "นครราชสีมา": (14.97, 102.10),
    "สระแก้ว": (13.82, 102.07), "สระบุรี": (14.53, 100.91),
    "ปราจีนบุรี": (14.05, 101.37), "นครนายก": (14.20, 101.21),
    "พระนครศรีอยุธยา": (14.35, 100.57), "ฉะเชิงเทรา": (13.69, 101.07),
    "ลพบุรี": (14.80, 100.65), "ปทุมธานี": (14.02, 100.53),
    "ชลบุรี": (13.36, 100.98), "นนทบุรี": (13.86, 100.51),
    "ระยอง": (12.68, 101.28), "สุพรรณบุรี": (14.47, 100.12),
    "กรุงเทพมหานคร": (13.75, 100.50), "จันทบุรี": (12.61, 102.10),
    "สมุทรปราการ": (13.60, 100.60), "นครปฐม": (13.82, 100.06),
    "สมุทรสาคร": (13.55, 100.27), "ตราด": (12.24, 102.51),
    "อ่างทอง": (14.59, 100.45), "มหาสารคาม": (16.18, 103.30),
    "กาญจนบุรี": (14.02, 99.53),
}

GROUPS = {
    "dump": ["1290", "1571", "2270", "2943"],
    "pen": ["1266", "1268", "1286"],
    "flatbed": ["1163", "1169", "1300", "1974", "2187", "2592", "2792", "2827",
                "3001", "3066", "3070", "3604", "3606", "3608", "3610", "3637", "3971",
                "4100", "4102"],
}
GROUP_OF = {n: g for g, ns in GROUPS.items() for n in ns}


def group_from_dtc(type_name):
    """แปลง 'ประเภทรถ' ที่ตั้งในแอป DTC (จัดการข้อมูลรถ -> truck_type_name ใน realtime) เป็น key กลุ่ม.
    ว่าง/ไม่รู้จัก -> None (ไป fallback รายการ GROUPS ในโค้ด). ทน typo เช่น 'พิ้นเรียบ'."""
    t = (type_name or "").strip()
    if not t:
        return None
    if "เรียบ" in t or "เทรลเลอร์" in t:
        return "flatbed"
    if "ดั้ม" in t or "ดัมพ์" in t or "dump" in t.lower():
        return "dump"
    if "คอก" in t:
        return "pen"
    return None
GROUP_LABEL = {"dump": "ดั้ม", "pen": "คอก", "flatbed": "พื้นเรียบ", "other": "ไม่ระบุกลุ่ม"}
MANUAL_GROUPS_FILE = "truck-groups.json"   # ตั้งจากแอป (หน้าจัดการข้อมูลรถ) ผ่าน workflow_dispatch set_group


def load_manual_groups(path=MANUAL_GROUPS_FILE):
    """{เลขรถ: กลุ่ม} ที่ตั้งจากแอป — ไม่มีไฟล์/พัง -> {}"""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): str(v) for k, v in (d.get("groups") or {}).items()
                if str(v) in ("dump", "pen", "flatbed")}
    except Exception:
        return {}


def resolve_group(num, manual_groups=None, rt=None):
    """กลุ่มรถ + ที่มา: ตั้งจากแอป > ประเภทรถใน DTC > รายการในโค้ด > ไม่ระบุกลุ่ม
    คืน (group, src) โดย src ∈ manual|dtc|code|none (แอปโชว์ที่มาในหน้าจัดการข้อมูลรถ)"""
    mg = (manual_groups or {}).get(num)
    if mg in ("dump", "pen", "flatbed"):
        return mg, "manual"
    dg = group_from_dtc((rt or {}).get("truck_type_name"))
    if dg:
        return dg, "dtc"
    if num in GROUP_OF:
        return GROUP_OF[num], "code"
    return "other", "none"
GROUP_ORDER = ["dump", "pen", "flatbed", "other"]
CAT_ORDER = ["find_outbound", "find_return", "working", "parked"]


def leg_of(cat, reason):
    """ทิศงานของรถหมวดกำลังทำงาน (แอปใช้แบ่ง "งานไป" / "งานกลับ"):
    out = ขาไป (รอออก/กำลังจะออก/เพิ่งออกงาน/กำลังไปส่ง) · back = ขากลับ (กำลังขนกลับ/ส่งของแล้วมีงานกลับต่อ)
    None = ไม่ทราบ (เช่น รอเชื่อม GPS) หรือไม่ใช่หมวดกำลังทำงาน"""
    if cat != "working":
        return None
    r = reason or ""
    if "ขนกลับ" in r or "งานกลับ" in r or "ขากลับ" in r:   # รวม "อยู่ที่ X — รับของขากลับ"
        return "back"
    if any(k in r for k in ("ไปส่ง", "รอออก", "ออกงาน", "กำลังจะออก")):
        return "out"
    return None
CAT_LABEL = {"find_outbound": "หางานไป", "find_return": "หางานกลับ",
             "working": "อยู่ระหว่างทำงาน", "parked": "รถจอด"}
EXCLUDE = {"2168", "1288", "1250"}

DRIVER = {
    "1571": "ตั้ม", "2270": "สอ", "2943": "ต้อม", "1266": "เพชร", "1268": "สิน",
    "1286": "เดวิด", "1290": "ยอด", "1169": "ศักดิ์", "2187": "ป้อม", "1163": "ต่อ",
    "1300": "เอ็ม2", "1974": "พัน", "2592": "บิน", "2792": "หมู", "2827": "มิตร",
    "3001": "จำนง", "3066": "คอม", "3070": "เอ็ม", "3604": "บี", "3606": "สุพจ",
    "3608": "อำนาจ", "3610": "พจ", "3637": "เล่", "3971": "แม็ก",
}

PROV_IDX = {
    "ศรีสะเกษ": 0, "อุบลราชธานี": 0, "อำนาจเจริญ": 0, "ยโสธร": 0, "ร้อยเอ็ด": 0,
    "สุรินทร์": 1,
    "บุรีรัมย์": 2, "นครราชสีมา": 3, "สระแก้ว": 3, "สระบุรี": 4, "ปราจีนบุรี": 4,
    "นครนายก": 4, "พระนครศรีอยุธยา": 5, "ฉะเชิงเทรา": 5, "ลพบุรี": 5, "ปทุมธานี": 6,
    "ชลบุรี": 6, "นนทบุรี": 7, "ระยอง": 7, "สุพรรณบุรี": 8, "กรุงเทพมหานคร": 8,
    "จันทบุรี": 8, "สมุทรปราการ": 9, "นครปฐม": 9, "สมุทรสาคร": 9, "ตราด": 9,
    "กาญจนบุรี": 9,
    # รถวิ่งผ่านจริงแต่เดิมไม่มีในตาราง (20 พย 69) → เดิมตกโซนไกล "เลยจุดนับ" ทั้งที่ยังขาไป
    "มหาสารคาม": 1, "อ่างทอง": 6,
}
HOME = {"ศรีสะเกษ", "อุบลราชธานี", "สุรินทร์"}

# province-name aliases found inside route waypoints -> canonical province
PROVINCE_ALIASES = {
    "ศรีสะเกษ": "ศรีสะเกษ", "ศก": "ศรีสะเกษ", "อุบล": "อุบลราชธานี", "อบ": "อุบลราชธานี",
    "สุรินทร์": "สุรินทร์", "บุรีรัมย์": "บุรีรัมย์", "นครราชสีมา": "นครราชสีมา",
    "โคราช": "นครราชสีมา", "สระแก้ว": "สระแก้ว", "สระบุรี": "สระบุรี",
    "ปราจีน": "ปราจีนบุรี", "ฉะเชิงเทรา": "ฉะเชิงเทรา", "อยุธยา": "พระนครศรีอยุธยา",
    "ปทุมธานี": "ปทุมธานี", "นนทบุรี": "นนทบุรี", "ชลบุรี": "ชลบุรี", "ระยอง": "ระยอง",
    "จันทบุรี": "จันทบุรี", "ตราด": "ตราด", "สมุทรปราการ": "สมุทรปราการ",
    "สมุทรสาคร": "สมุทรสาคร", "นครปฐม": "นครปฐม", "สุพรรณบุรี": "สุพรรณบุรี",
    "กาญ": "กาญจนบุรี", "กรุงเทพ": "กรุงเทพมหานคร", "กทม": "กรุงเทพมหานคร",
    "ร้อยเอ็ด": "ร้อยเอ็ด", "ยโสธร": "ยโสธร", "อำนาจ": "อำนาจเจริญ",
}

# place/customer name (substring) -> province  (from truck-fleet-accounting place DB)
PLACE_DB = {
    "ยูนิเวอร์แซล": "สมุทรสาคร", "ยูนิทรินิตี้": "สมุทรปราการ", "ไทยลี": "สมุทรปราการ",
    "ไทยฟ้า": "สมุทรปราการ",
    "กระชับมิตร": "สระบุรี", "จงเช่อ": "ระยอง", "ปลวกแดง": "ระยอง",
    "แหลมฉบัง": "ชลบุรี", "ลาน99": "ชลบุรี", "ลาน 99": "ชลบุรี",   # ลาน99 = แหลมฉบัง (เจ้าของ 30 ธค 69)
    "ราชสีมาไรซ์": "นครราชสีมา", "โคกกรวด": "นครราชสีมา", "นครหลวง": "พระนครศรีอยุธยา",
    "คลอง7": "ปทุมธานี", "แคปปิตอล": "พระนครศรีอยุธยา", "บางไทร": "พระนครศรีอยุธยา",
    "เอี่ยมศิริ": "ศรีสะเกษ", "บีบีพี": "สุรินทร์", "bbp": "สุรินทร์",
    "เอี่ยมอุบล": "อุบลราชธานี", "ผักบุ้ง": "ศรีสะเกษ", "ย่งล้ง": "สุรินทร์",
    "ชัยทิพย์": "สระบุรี", "สตึก": "บุรีรัมย์", "อุทัยโปรดิว": "สมุทรปราการ",
    "บ้านโคก": "ศรีสะเกษ", "เฮียเหลา": "ชลบุรี", "อุบลอินเตอร์": "อุบลราชธานี",
    "โตเต็ม": "ศรีสะเกษ", "เอี่ยมอีสาน": "อุบลราชธานี", "เอี่ยมอำนาจ": "อำนาจเจริญ",
    "ธัญหิรัณย์": "ศรีสะเกษ", "ซันฟลาวเวอร์": "อุบลราชธานี", "สินทวีการเกษตร": "ศรีสะเกษ",
    "ซินเคอหยวน": "ระยอง", "ประสิทธิ์ชัย": "อุบลราชธานี", "cps": "ศรีสะเกษ",
    "หนองกี่": "บุรีรัมย์", "จงเจริญ": "ศรีสะเกษ", "ตั้งไพบูลย์": "ศรีสะเกษ",
    "พัฒนกิจ": "ศรีสะเกษ", "ธัญกิจไรซ์": "ศรีสะเกษ", "แสงเจริญเขื่องใน": "อุบลราชธานี",
    "แสงเจริญ": "ศรีสะเกษ", "เอกไรซ์": "อุบลราชธานี", "ส.เจริญกิจ": "ศรีสะเกษ",
    "แซเอี้ยง": "ศรีสะเกษ", "โอแลม": "นนทบุรี", "บีวีซีเจริญทรัพย์": "สมุทรปราการ",
    "ส.สินทวี": "ศรีสะเกษ", "โพนทราย": "ร้อยเอ็ด", "สุขสวัสดิ์ค้าไม้": "นนทบุรี",
    "วัดมหาวงศ์": "สมุทรปราการ", "ทาทาระยอง": "ระยอง", "ทาทาบ่อวิน": "ชลบุรี",
    "ปูนมอร์ต้า": "สระบุรี", "แก่งคอย": "สระบุรี", "สยามมอร์ตาร์": "สระบุรี",
    "โชคชัยไพบูลย์": "ศรีสะเกษ", "มังกรทองปราสาท": "สุรินทร์", "สยามไฟเบอร์": "สระบุรี",
    "ปุ๋ยกระต่าย": "พระนครศรีอยุธยา", "ดีซี": "ปทุมธานี", "ไทยบำรุง": "ศรีสะเกษ",
    "สินประดิษฐ์การโยธา": "ศรีสะเกษ", "คำเขื่อนแก้วกรีน": "ศรีสะเกษ", "หนองแห่": "อำนาจเจริญ",
    "ปราสาท": "สุรินทร์", "พูนศักดิ์": "สุรินทร์", "เมืองวัสดุ": "อุบลราชธานี",
    "อุบลวัสดุ": "อุบลราชธานี", "เจียเม้ง": "ศรีสะเกษ", "ซีพีโนนคูณ": "ศรีสะเกษ",
    "โนนคูณ": "ศรีสะเกษ", "พิบูล": "อุบลราชธานี", "บกด หนองแค": "สระบุรี",
    "ซีแพ็คหนองแค": "สระบุรี", "หนองแค": "สระบุรี", "นอร์ทอีส": "สระบุรี",
    "เตียเหลียง": "อุบลราชธานี", "ดูโฮม": "พระนครศรีอยุธยา",
    "เซ็นจูรี่": "ระยอง",               # เจ้าของบอก 20 พย 69 (ยังไม่มีสถานีใน DTC)
    # ชื่อที่ตรงกับสถานีใน DTC ไม่ต้องเพิ่มที่นี่ — classify ใช้พิกัดสถานีบอกจังหวัดเอง
    # known districts -> province
    "หน้าพระลาน": "สระบุรี", "เขื่องใน": "อุบลราชธานี", "บางกรวย": "นนทบุรี",
    "บางบัวทอง": "นนทบุรี", "บางปะหัน": "พระนครศรีอยุธยา", "พระประแดง": "สมุทรปราการ",
    "มหาชนะชัย": "ยโสธร", "กันทรารมย์": "ศรีสะเกษ", "วังน้อย": "พระนครศรีอยุธยา",
    "บุณฑริก": "อุบลราชธานี", "บ่อวิน": "ชลบุรี",
    # common spelling variants seen in the fuel file
    "สมุทรปรากร": "สมุทรปราการ", "สมุทปราการ": "สมุทรปราการ",
    "สมุทรปราการ": "สมุทรปราการ", "อยุธยา": "พระนครศรีอยุธยา",
    "ยูนิวเอร์แซล": "สมุทรสาคร",
}
_RESOLVE = {**PLACE_DB, **{k.lower(): v for k, v in PLACE_DB.items()},
            **PROVINCE_ALIASES}
_RESOLVE_KEYS = sorted(_RESOLVE, key=len, reverse=True)


def resolve_province(name):
    """Map a route waypoint (place/customer/province name) to a province."""
    if not name:
        return None
    n = name.strip()
    nl = n.lower()
    for k in _RESOLVE_KEYS:
        if k in n or k in nl:
            return _RESOLVE[k]
    return None
THAI_MONTH = {1: "มค", 2: "กพ", 3: "มีค", 4: "เมย", 5: "พค", 6: "มิย",
              7: "กค", 8: "สค", 9: "กย", 10: "ตค", 11: "พย", 12: "ธค"}

# ---------- DTC stations (POI) + ETA ----------
# route-waypoint substring -> POI name (normalized, no spaces) for arrival/ETA
DEST_POI = {
    "นนทบุรี": "เจียเม้งนนทบุรี",
    "แหลมฉบัง": "โกดังแหลมฉบัง", "ลาน99": "โกดังแหลมฉบัง", "ลาน 99": "โกดังแหลมฉบัง", "เมืองวัสดุ": "เมืองวัสดุ",
    "แก่งคอย": "แก่งคอย", "สยามมอร์ตาร์": "สยามมอร์ตาร์แก่งคอย2",
    "ปูนมอร์ต้า": "สยามมอร์ตาร์แก่งคอย2",
    "นครหลวง": "ซีพีนครหลวง", "ซีพีนครหลวง": "ซีพีนครหลวง",
    "บีบีพี": "BBPRiceMill", "bbp": "BBPRiceMill",
    "ดีซี": "ศูนย์กระจายสินค้าดูโฮมลำลูกกา", "ลำลูกกา": "ศูนย์กระจายสินค้าดูโฮมลำลูกกา",
    "ดูโฮมอยุธยา": "ดูโฮมอยุธยา", "ดูโฮม อยุธยา": "ดูโฮมอยุธยา",
    "ทีเจ": "บริษัททีเจครอปอยุธยาจำกัด",
    "จงเช่อ": "จงเช่อ", "ปลวกแดง": "จงเช่อ",
    "ศิริมหาชัย ศก": "ศิริมหาชัย ศก", "ศิริมหาชัย ศรีสะเกษ": "ศิริมหาชัย ศก",
}
HOME_POI = "สินประดิษฐ์"          # ฐานบ้าน — ใช้คิด ETA ขากลับ
TRUCK_FACTOR = 1.2                 # รถบรรทุกช้ากว่าเวลารถเก๋งของ OSRM

# ---- เฟส 4: ตรวจนอกเส้นทาง (ขาไปเท่านั้น กันเตือนมั่ว) ----
OFFROUTE_KM = 25                   # ห่างเส้นถนนมาตรฐานเกินนี้ = เบี่ยง
# จังหวัดที่อยู่เฉพาะสายใดสายหนึ่ง (โซนบ้าน/บุรีรัมย์/โคราชใช้ร่วมได้ ไม่อยู่ในนี้)
LINE_CENTRAL_ONLY = {"สระบุรี", "ลพบุรี", "พระนครศรีอยุธยา", "ปทุมธานี",
                     "นนทบุรี", "กรุงเทพมหานคร", "สมุทรปราการ", "นครปฐม",
                     "สมุทรสาคร", "สุพรรณบุรี", "กาญจนบุรี"}
LINE_EAST_ONLY = {"สระแก้ว", "ปราจีนบุรี", "นครนายก", "ฉะเชิงเทรา",
                  "ชลบุรี", "ระยอง", "จันทบุรี", "ตราด"}


def _norm(s):
    return re.sub(r"\s+", "", s or "")


def fetch_pois(token):
    """DTC POIs -> {norm_name: {name, lat, lon, radius, poly:[(lat,lon)..]}}
    Circle (type C) has lat/lon+area_m; polygon (type P) has WKT geo_polygon."""
    try:
        d = dtc_post("/getPOI", {"api_token_key": token})
    except Exception:
        return {}
    out = {}
    for p in d.get("data", []):
        name = (p.get("poi_name") or "").strip()
        if not name:
            continue
        key = _norm(name)
        st = out.setdefault(key, {"name": name, "lat": None, "lon": None,
                                  "radius": 0, "poly": None})
        try:
            lat, lon = float(p.get("lat") or 0), float(p.get("lon") or 0)
        except (TypeError, ValueError):
            lat = lon = 0
        if lat and lon:                       # circle point
            st["name"] = name                 # prefer point-style entry's name
            st["lat"], st["lon"] = lat, lon
            try:
                st["radius"] = max(float(p.get("area_m") or 0), 150)
            except (TypeError, ValueError):
                st["radius"] = 200
        gp = p.get("geo_polygon") or ""
        nums = re.findall(r"(-?\d+\.?\d*)\s+(-?\d+\.?\d*)", gp)
        if nums:
            poly = [(float(la), float(lo)) for lo, la in nums]   # WKT = lon lat
            st["poly"] = poly
            if not st["lat"]:                 # centroid as reference point
                st["lat"] = sum(x for x, _ in poly) / len(poly)
                st["lon"] = sum(y for _, y in poly) / len(poly)
    return out


def _haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _in_poly(lat, lon, poly):
    inside = False
    n = len(poly)
    for i in range(n):
        la1, lo1 = poly[i]
        la2, lo2 = poly[(i + 1) % n]
        if (lo1 > lon) != (lo2 > lon):
            t = (lon - lo1) / (lo2 - lo1)
            if lat < la1 + t * (la2 - la1):
                inside = not inside
    return inside


def station_of(lat, lon, pois):
    """POI display-name the point is inside. Polygon stations use point-in-polygon
    ONLY (no radius buffer); circle stations use radius + small buffer."""
    for st in pois.values():
        if st["poly"]:
            if _in_poly(lat, lon, st["poly"]):
                return st["name"]
        elif st["lat"] and _haversine_m(lat, lon, st["lat"], st["lon"]) <= (st["radius"] or 200) + 100:
            return st["name"]
    return None


def match_dest_poi(out_name, pois):
    """หา POI ปลายทางขาไป: 1) ตารางผูกมือ DEST_POI  2) auto-match ชื่อสถานี
    ↔ ชื่อปลายทาง (สถานีใหม่ใน DTC ที่ตั้งชื่อมีคำของปลายทาง = ผูกเองอัตโนมัติ)"""
    if not out_name:
        return None
    n = _norm(out_name)
    if len(n) < 3:
        return None
    # 1) ตารางผูกมือ (กรณีชื่อไม่ตรงกัน)
    for k in sorted(DEST_POI, key=len, reverse=True):
        if _norm(k) in n:
            st = pois.get(_norm(DEST_POI[k]))
            if st:
                return st
    # 2) AUTO: สถานีที่ชื่อมีคำของปลายทาง (หรือกลับกัน) — เลือกที่ทับซ้อนยาวสุด
    best = None
    for st in pois.values():
        sn = _norm(st["name"])
        if len(sn) < 3:
            continue
        if n in sn or sn in n:
            if best is None or len(_norm(st["name"])) > len(_norm(best["name"])):
                best = st
    return best


_osrm_fail = 0


def osrm_eta_hours(lat1, lon1, lat2, lon2):
    """Driving hours (truck-adjusted) via OSRM public server; None on failure."""
    global _osrm_fail
    if _osrm_fail >= 2:                       # server down → stop trying this run
        return None
    url = (f"https://router.project-osrm.org/route/v1/driving/"
           f"{lon1},{lat1};{lon2},{lat2}?overview=false")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "spd-fleetview"})
        with urllib.request.urlopen(req, timeout=12) as r:
            d = json.loads(r.read().decode("utf-8"))
        sec = d["routes"][0]["duration"]
        _osrm_fail = 0
        return sec / 3600.0 * TRUCK_FACTOR
    except Exception:
        _osrm_fail += 1
        return None


_route_geom_cache = {}


def osrm_route_geometry(lat1, lon1, lat2, lon2, cache_key=None):
    """เส้นถนนมาตรฐาน (พิกัดเรียงตามเส้น) จาก OSRM; None ถ้าดึงไม่ได้"""
    global _osrm_fail
    if cache_key and cache_key in _route_geom_cache:
        return _route_geom_cache[cache_key]
    if _osrm_fail >= 2:
        return None
    url = (f"https://router.project-osrm.org/route/v1/driving/"
           f"{lon1},{lat1};{lon2},{lat2}?overview=full&geometries=geojson")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "spd-fleetview"})
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode("utf-8"))
        coords = d["routes"][0]["geometry"]["coordinates"]   # [[lon,lat],...]
        pts = [(c[1], c[0]) for c in coords[::5]] or [(lat2, lon2)]
        if cache_key:
            _route_geom_cache[cache_key] = pts
        return pts
    except Exception:
        _osrm_fail += 1
        return None


_LINE_SHARED = HOME | {"บุรีรัมย์", "นครราชสีมา", "ร้อยเอ็ด", "ยโสธร", "อำนาจเจริญ"}


def off_route_check(tlat, tlon, prov, dest_prov, home, dest_poi):
    """คืนข้อความเตือนถ้าเบี่ยงเส้นทาง (เฉพาะขาไป) — None ถ้าปกติ/ตรวจไม่ได้
    กติกา: รถบริษัทวิ่ง 2 สาย (กลาง/ตะวันออก) — ทั้งสองสายถือว่า "ปกติ" เสมอ
    1) ผิดสายชัดเจน: ปลายทางสายหนึ่ง แต่รถอยู่จังหวัดของอีกสายล้วน → เตือน
    2) รถอยู่จังหวัดนอกทั้งสองสาย (เช่น ขอนแก่น) → เช็คระยะจากเส้น OSRM"""
    if not prov:
        return None
    if dest_prov in LINE_CENTRAL_ONLY and prov in LINE_EAST_ONLY:
        return "⚠️ นอกเส้นทาง (อยู่สายตะวันออก แต่ปลายทางสายกลาง)"
    if dest_prov in LINE_EAST_ONLY and prov in LINE_CENTRAL_ONLY:
        return "⚠️ นอกเส้นทาง (อยู่สายกลาง แต่ปลายทางสายตะวันออก)"
    # อยู่บนสายที่รู้จัก (สายไหนก็ได้) = ปกติ — ไม่ใช้ OSRM ตัดสิน (กันเตือนมั่ว)
    if prov in LINE_CENTRAL_ONLY or prov in LINE_EAST_ONLY or prov in _LINE_SHARED:
        return None
    # จังหวัดแปลกนอกทั้งสองสาย → วัดระยะจากเส้นถนนมาตรฐาน
    if not (dest_poi and dest_poi.get("lat") and home and home.get("lat")):
        return f"⚠️ อยู่นอกเส้นทางปกติ ({prov})"
    line = osrm_route_geometry(home["lat"], home["lon"],
                               dest_poi["lat"], dest_poi["lon"],
                               cache_key=_norm(dest_poi["name"]))
    if not line:
        return f"⚠️ อยู่นอกเส้นทางปกติ ({prov})"
    dmin = min(_haversine_m(tlat, tlon, la, lo) for la, lo in line) / 1000
    if dmin > OFFROUTE_KM:
        return f"⚠️ นอกเส้นทาง ({prov} — ห่างเส้นปกติ ~{round(dmin)} กม.)"
    return None


def fmt_eta(h):
    if h is None:
        return None
    if h < 0.95:
        m = max(int(round(h * 60 / 10.0) * 10), 10)
        return f"~{m} นาที"
    half = round(h * 2) / 2
    return f"~{half:g} ชม."

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE


def thai_today(now):
    return f"{now.day} {THAI_MONTH[now.month]} {(now.year + 543) % 100:02d}"


_dtc_down = False   # DTC ค้าง/ล่มในรอบนี้ → เลิกเรียกต่อทั้งรอบ (ส่วนอื่นยังอัปเดต ด้วยตำแหน่งล่าสุดที่มี)


def dtc_available():
    return not _dtc_down


def _is_timeout(e):
    return isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)


def dtc_post(path, body, retries=3):
    """เรียก DTC API · หลุดเป็นพัก ๆ (TLS reset) = ลองซ้ำ (เว้น 4,8,12 วิ)
    · ค้างจนหมดเวลา 2 ครั้ง = DTC ล่ม → ตั้ง _dtc_down แล้วไม่เรียกซ้ำทั้งรอบ
      (เดิมลองครบทุกครั้ง + ทั้งรอบซ้ำ 4 หน = รอบละ ~16 นาที เกินรอบ 15 นาที รอบถัดไปโดนยกเลิก)"""
    global _dtc_down
    if _dtc_down:
        raise RuntimeError("DTC unavailable (this run)")
    last = None
    timeouts = 0
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(
                DTC_BASE + path, data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=40, context=_ctx) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:              # DTC หลุดเป็นพัก ๆ (TLS reset) — ลองซ้ำก่อนยอมแพ้
            last = e
            if _is_timeout(e):
                timeouts += 1
                if timeouts >= 2:
                    _dtc_down = True
                    break
            if i < retries:
                import time
                time.sleep(4 * (i + 1))     # 4,8,12s ≈ 24s window ต่อ 1 รอบ run
    raise last


def pull_dtc(token):
    vm = dtc_post("/getVehicleMaster", {"api_token_key": token})
    vehicles = vm.get("data")
    if not isinstance(vehicles, list) or not vehicles:
        # ตอบ 200 แต่ไม่มีรายการรถ (token/โควต้าผิด ฯลฯ) ≠ สำเร็จ — เดิมล้างตำแหน่งทุกคันแล้วนับว่า DTC ปกติ
        raise RuntimeError(f"DTC getVehicleMaster ไม่มีข้อมูล: {str({k: vm.get(k) for k in vm if k != 'data'})[:160]}")
    gps_ids = [v["gps_id"] for v in vehicles]
    rt = dtc_post("/getRealtimeData", {"api_token_key": token, "gps_list": gps_ids})
    data = rt.get("data")
    if not isinstance(data, list) or not data:
        raise RuntimeError(f"DTC getRealtimeData ไม่มีข้อมูล: {str({k: rt.get(k) for k in rt if k != 'data'})[:160]}")
    return vehicles, data


_hist_failed = set()     # gps_id ที่ดึงประวัติไม่สำเร็จรอบนี้ (≠ ไม่มีจุดจริง) → ผู้เรียกใช้ของเดิมแทน


def fetch_history(token, gps_id, start, end):
    """จุดพิกัดย้อนหลังของรถ 1 คัน (DTC /getHistory) — list ของ dict ต่อจุด
    ดึงพัง (เช่น TLS reset ซ้ำ) → [] และจด gps_id ไว้ใน _hist_failed"""
    try:
        d = dtc_post("/getHistory", {"api_token_key": token, "gps_id": gps_id,
                                     "start_period": start, "end_period": end})
        _hist_failed.discard(gps_id)
        return d.get("data", []) or []
    except Exception:
        _hist_failed.add(gps_id)
        return []


def downsample(points, max_pts=150):
    if len(points) <= max_pts:
        return points
    step = len(points) / max_pts
    out = [points[int(i * step)] for i in range(max_pts)]
    if out[-1] is not points[-1]:
        out.append(points[-1])
    return out


def build_tracks(token, vehicles, roster, now):
    """เส้นทางที่วิ่ง 'วันนี้' ของทุกคัน (สำหรับหน้าแผนที่ในแอป) -> tracks.json
    ต่อคัน: จุด [lat, lon, "HH:MM", speed] ตั้งแต่เที่ยงคืนถึงตอนนี้ (downsample ~150 จุด)"""
    gps_by_num = {v["vehicle_name"].replace("70-", ""): v["gps_id"] for v in vehicles}
    start = now.strftime("%Y-%m-%d 00:00:00")
    end = now.strftime("%Y-%m-%d %H:%M:%S")
    tracks = {}
    for num in roster:
        gid = gps_by_num.get(num)
        if not gid:
            continue
        pts = fetch_history(token, gid, start, end)
        if gid in _hist_failed:
            tracks["_failed"] = tracks.get("_failed", []) + [num]
            continue
        cleaned = []
        for p in pts:
            try:
                la, lo = float(p.get("lat") or 0), float(p.get("lon") or 0)
            except (TypeError, ValueError):
                continue
            if not la or not lo:
                continue
            t = (p.get("time") or "")[11:16]          # "HH:MM"
            try:
                sp = int(float(p.get("gps_speed") or 0))
            except (TypeError, ValueError):
                sp = 0
            # น้ำมัน "75/100" -> 75 ; NaN/ไม่มีเซนเซอร์ -> None
            fuel = None
            o = str(p.get("oil") or "")
            if "/" in o:
                head = o.split("/")[0]
                try:
                    fuel = int(float(head))
                except (TypeError, ValueError):
                    fuel = None
            cleaned.append([round(la, 5), round(lo, 5), t, sp, fuel])
        if cleaned:
            tracks[num] = downsample(cleaned)
    return {"generated_at": now.isoformat(), "date": now.strftime("%Y-%m-%d"),
            "tracks": tracks}


# ---------- DTC ล่ม: ใช้ข้อมูลรอบก่อนแทน (ส่วนอื่นยังอัปเดตต่อ) ----------
_TYPE_WORD = {"dump": "ดั้ม", "pen": "คอก", "flatbed": "พื้นเรียบ"}


def _iter_trucks(doc):
    for c in (doc or {}).get("categories", []):
        for g in c.get("groups", []):
            yield from g.get("trucks", [])


# ---------- ตัวจับผิด: สถานะเปลี่ยนทั้งที่รถไม่ขยับ + งาน/คนขับเดิม ----------
# แปลว่ากติกาตัดสินจากเวลา/เข็มทิศล้วน ซึ่งมักผิด (1300 ไป → หาไป ตอนเที่ยงคืน 25 พย เพราะวันที่ลงงานหลุดช่วง)
# รอบแรกหลัง deploy โค้ดใหม่ก็จะเตือนคันที่เปลี่ยนเพราะโค้ด = ใช้ตรวจว่าเปลี่ยนเฉพาะคันที่ตั้งใจ
FLIP_MOVE_M = 500        # ขยับไม่ถึงนี้ระหว่าง 2 รอบ (~15 นาที) = ไม่ได้ขยับ (GPS แกว่งตอนจอด < 100 ม.)


def _side(t):
    """ฝั่งที่แอปโชว์: หางานไป/หางานกลับ/รถจอด/ระหว่างงานไป/ระหว่างงานกลับ"""
    c = t.get("category")
    if c == "working":
        return {"out": "ระหว่างงานไป", "back": "ระหว่างงานกลับ"}.get(t.get("leg"), "ระหว่างงาน (ไม่ทราบทิศ)")
    return CAT_LABEL.get(c, c or "?")


def detect_flips(prev_doc, trucks, now):
    """คันที่ฝั่งเปลี่ยนจากรอบก่อน ทั้งที่ ตำแหน่งแทบเดิม + งานในไฟล์น้ำมันเดิม + คนขับเดิม -> [alert]"""
    prev = {t.get("number"): t for t in _iter_trucks(prev_doc)}
    out = []
    for t in trucks:
        p = prev.get(t.get("number"))
        if not p:
            continue
        if "manual" in (t.get("side_src"), p.get("side_src")):
            continue                         # ผู้ใช้ย้ายเอง / การย้ายเองหมดผล = ตั้งใจ ไม่ใช่ระบบสลับเอง
        a, b = _side(p), _side(t)
        if a == b:
            continue
        if (p.get("job_key") or None) != (t.get("job_key") or None):
            continue                         # ลงงานใหม่/แก้งานในไฟล์ = เปลี่ยนได้
        if (p.get("driver") or "") != (t.get("driver") or ""):
            continue                         # เปลี่ยน/ถอนคนขับ = เปลี่ยนได้
        try:
            moved = _haversine_m(float(p["lat"]), float(p["lon"]), float(t["lat"]), float(t["lon"]))
        except (TypeError, ValueError, KeyError):
            continue                         # ไม่มีพิกัดรอบใดรอบหนึ่ง = ตัดสินไม่ได้
        if moved > FLIP_MOVE_M:
            continue                         # รถขยับจริง
        if "ค้างเกิน" in (t.get("reason") or ""):
            continue                         # กติกางานค้างเกิน 7 วัน (ตั้งใจ)
        out.append({"t": now.isoformat(timespec="minutes"), "n": t.get("number"), "from": a, "to": b,
                    "moved_m": round(moved), "job": t.get("job_key"), "loc": t.get("location_text"),
                    "from_reason": (p.get("reason") or "")[:140], "to_reason": (t.get("reason") or "")[:140]})
    return out


def recent_flip_alerts(now, path="flip-alerts.jsonl", hours=24, cap=30):
    """เตือนของตัวจับผิดใน 24 ชม.ล่าสุด (ใหม่สุดก่อน) → fleet-status.json ช่อง flip_alerts ให้แอปโชว์กระดิ่ง"""
    since = (now - timedelta(hours=hours)).isoformat(timespec="minutes")
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()[-400:]
    except FileNotFoundError:
        return []
    for line in lines:
        try:
            a = json.loads(line)
        except ValueError:
            continue
        if str(a.get("t") or "") < since:
            continue
        out.append({"id": f"{a.get('n')}|{a.get('t')}", "t": a.get("t"), "n": a.get("n"),
                    "from": a.get("from"), "to": a.get("to"), "loc": a.get("loc"),
                    "to_reason": (a.get("to_reason") or "")[:120]})
    out.sort(key=lambda a: str(a["t"]), reverse=True)
    return out[:cap]


# ---------- ย้ายฝั่งเองจากแอป (truck-sides.json ที่ set_side.py เขียน) ----------
# ทับผลจัดหมวดชั่วคราว จนกว่า: รถวิ่งเกิน SIDE_MOVE_M / งานในไฟล์น้ำมันเปลี่ยน / ครบ SIDE_MAX_H ชม.
SIDE_MAX_H = 24
SIDE_MOVE_M = 2000
_SIDE_SET = {"find_out": ("find_outbound", None), "find_back": ("find_return", None),
             "work_out": ("working", "out"), "work_back": ("working", "back")}


def load_side_overrides(path="truck-sides.json"):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return dict(d.get("sides") or {}) if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_side_overrides(sides, path="truck-sides.json"):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"sides": dict(sorted(sides.items()))}, f, ensure_ascii=False, indent=2)
        f.write("\n")


def apply_side_overrides(trucks, sides, now):
    """ใช้การย้ายเองกับรถในรอบนี้ → (sides ที่ยังมีผล, [ข้อความ log]) · แก้ trucks ในที่"""
    keep, log = {}, []
    by_num = {t.get("number"): t for t in trucks}
    for num, ov in (sides or {}).items():
        t = by_num.get(num)
        spec = _SIDE_SET.get((ov or {}).get("side"))
        if not t or not spec:
            log.append(f"{num}: ทิ้ง (ไม่พบรถ/ฝั่งไม่รู้จัก)")
            continue
        try:
            age_h = (now - datetime.fromisoformat(str(ov.get("at")))).total_seconds() / 3600
        except (TypeError, ValueError):
            age_h = SIDE_MAX_H + 1
        moved = None
        try:
            moved = _haversine_m(float(ov["lat"]), float(ov["lon"]), float(t["lat"]), float(t["lon"]))
        except (TypeError, ValueError, KeyError):
            pass
        if (ov.get("job_key") or None) != (t.get("job_key") or None):
            log.append(f"{num}: หมดผล (งานในไฟล์เปลี่ยน)")
            continue
        if moved is not None and moved > SIDE_MOVE_M:
            log.append(f"{num}: หมดผล (รถวิ่งแล้ว {moved / 1000:.1f} กม.)")
            continue
        if age_h > SIDE_MAX_H:
            log.append(f"{num}: หมดผล (ครบ {SIDE_MAX_H} ชม.)")
            continue
        keep[num] = ov
        cat, leg = spec
        label = {"find_out": "หางานไป", "find_back": "หางานกลับ",
                 "work_out": "ระหว่างงานไป", "work_back": "ระหว่างงานกลับ"}[ov["side"]]
        orig = t.get("reason") or ""
        t.update(category=cat, leg=leg, side_src="manual", eta_hours=None,
                 reason=f"ย้ายเอง → {label} (จนรถวิ่ง/ลงงานใหม่/ครบ 24 ชม.) · ระบบว่า: {orig}")
        log.append(f"{num}: ใช้ ({label})")
    return keep, log


def stale_realtime(prev_doc):
    """DTC ล่ม: สร้าง record แบบ DTC จากตำแหน่งล่าสุดในรอบก่อน (fleet-status.json เดิม)
    → classify ทำงานเหมือนเดิม (งานจากไฟล์น้ำมันยังอัปเดต) แต่ติด _stale: ไม่คิด ETA/นอกเส้นทาง
    + ป้าย "GPS ขาด (ตำแหน่งล่าสุด HH:MM)" · ประเภทรถที่มาจาก DTC คงตามรอบก่อน"""
    out = []
    for t in _iter_trucks(prev_doc):
        if not (t.get("lat") and t.get("lon")):
            continue
        out.append({
            "truck_name": f"70-{t['number']}", "lat": t["lat"], "lon": t["lon"],
            "province_th": t.get("province"), "district_th": t.get("district"),
            "heading": t.get("heading"), "gps_speed": None, "time": t.get("updated"),
            "status_name_th": "GPS ขาด",
            "truck_type_name": (_TYPE_WORD.get(t.get("group"))
                                if t.get("group_src") == "dtc" else None),
            "_stale": True, "_dtc_stale": True,
        })
    return out


def stale_pois(prev_doc):
    """สถานีสำรองตอนดึง POI จาก DTC ไม่ได้: สถานีที่รถเคยอยู่ในรอบก่อน (ชื่อ + พิกัดรถตอนนั้น)
    → station_of / match_dest_poi ใช้ต่อได้ (รถตำแหน่งเดิม = สถานีเดิม)"""
    out = {}
    for t in _iter_trucks(prev_doc):
        name, la, lo = t.get("at_station"), t.get("lat"), t.get("lon")
        if not (name and la and lo):
            continue
        key = _norm(name)
        if key in out:                       # สถานีเดียวกันหลายคัน — เก็บทุกจุด (key หลักยังค้นด้วยชื่อได้)
            key = f"{key}#{t['number']}"
        out[key] = {"name": name, "lat": la, "lon": lo, "radius": 150, "poly": None}
    return out


def prev_fuel(prev_doc):
    """ไฟล์น้ำมันดึงไม่ได้: งานของแต่ละคัน (เส้นทาง+วันที่) จาก job_key ใน fleet-status.json รอบก่อน
    -> รูปแบบเดียวกับ parse_fuel {เลขรถ: {route, date}}"""
    out = {}
    for t in _iter_trucks(prev_doc):
        jk = t.get("job_key")
        if t.get("number") and jk:
            route, _, date = jk.partition("|")
            out[t["number"]] = {"route": route, "date": date or None}
    return out


def prev_tracks_today(now):
    """DTC ล่ม: ใช้เส้นทางวันนี้ที่สร้างไว้ก่อนหน้า (ไม่ดึงประวัติใหม่) — ข้ามวัน = เริ่มว่าง"""
    today = now.strftime("%Y-%m-%d")
    try:
        with open("tracks.json", encoding="utf-8") as f:
            old = json.load(f)
        tracks = dict(old.get("tracks") or {}) if old.get("date") == today else {}
    except Exception:
        tracks = {}
    return {"generated_at": now.isoformat(), "date": today, "tracks": tracks}


# กล่อง GPS ไม่ส่งตำแหน่งใหม่เกินนี้ = "GPS ขาด" (เช่น ถอดไฟ/ใช้ไฟสำรอง — 3066 ค้างที่โคราช 25+ ชม.)
# ข้อมูลจริง 100 รอบ: ปกติตำแหน่งใหม่ทุก 2–5 นาที · GPS เจ้าที่ 2 ~30 นาที → 1 ชม. ไม่ติดคันปกติ
# รถจอดไม่มีคนขับไม่นับ (กล่องหลับเองตอนจอดนาน เช่น 1286 ส่งทุก 6–22 ชม.)
GPS_LOST_H = 1
_TH_MON_ABBR = ("", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
                "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")


def _gps_time(rt):
    """เวลาตำแหน่งล่าสุดของรถ (เวลาไทย ไม่มี tz — DTC และ GPS เจ้าที่ 2 ใช้รูปแบบเดียวกัน) · อ่านไม่ได้ = None"""
    s = str((rt or {}).get("time") or "")[:19].replace("T", " ")
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def gps_age_hours(rt, now):
    """ตำแหน่งเก่ากี่ชั่วโมงเทียบเวลารอบนี้ · ไม่รู้เวลา/ไม่ส่ง now = None"""
    t = _gps_time(rt)
    if t is None or now is None:
        return None
    return (now.replace(tzinfo=None) - t).total_seconds() / 3600


def _gps_lost_suffix(rt, now=None):
    """ " · GPS ขาด (ตำแหน่งล่าสุด 13:21)" · ข้ามวัน = "(ตำแหน่งล่าสุด 19 พ.ย. 13:21)" """
    t = _gps_time(rt)
    if t is None:
        hhmm = str(rt.get("time") or "")[11:16]
        return f" · GPS ขาด (ตำแหน่งล่าสุด {hhmm})" if hhmm else " · GPS ขาด"
    when = t.strftime("%H:%M")
    if now is not None and t.date() != now.replace(tzinfo=None).date():
        when = f"{t.day} {_TH_MON_ABBR[t.month]} {when}"
    return f" · GPS ขาด (ตำแหน่งล่าสุด {when})"


# ---------- ความจำต่อเที่ยว: ถึงปลายทางขาไปแล้วหรือยัง ----------
# เดิมตัดสินไป/กลับจากการขยับใน 15 นาที + เข็มทิศ → รถจอด/รถติด/ถนนโค้ง = ไป/กลับสลับไปมา
# ตอนนี้จำต่อเที่ยว (เก็บใน fleet-status.json ช่อง trip): ถึงปลายทาง/วกกลับแล้ว = ขากลับจนจบเที่ยว
BASE_LATLON = (15.0990, 104.5748)   # สถานีฐานสินประดิษฐ์ (สำรองตอนดึง POI ไม่ได้)
TURNBACK_KM = 25                    # ห่างบ้านลดจากจุดไกลสุดของเที่ยว (นอกโซนบ้าน) เกินนี้ = วกกลับแล้ว
# ลงงานแล้วยังไม่ออก (รอโหลด/รอออกหลายวัน) = ยังฝั่งกำลังไป · เกินนี้ถือว่างานค้าง/ยกเลิก → กลับไปใช้กติกาวันที่เดิม
# (≤ หน้าต่างประวัติ route-track 10 วัน → ความจำเที่ยวที่ตั้งจากประวัติยังครอบคลุมตั้งแต่วันลงงาน)
PENDING_MAX_DAYS = 7


def thai_date_iso(s):
    """'18 พย 69' -> '2026-11-18' · อ่านไม่ได้ = None"""
    try:
        d, m, y = str(s).split()[:3]
        mon = next(k for k, v in THAI_MONTH.items() if v == m)
        return f"{1957 + int(y):04d}-{mon:02d}-{int(d):02d}"
    except Exception:
        return None


def job_age_days(fdate, now):
    """อายุงาน (วัน) นับจากวันที่ลงงานถึงวันนี้ · ไม่รู้วันที่/ไม่ส่ง now = None"""
    d0 = thai_date_iso(fdate) if fdate else None
    if not d0 or now is None:
        return None
    return (now.replace(tzinfo=None).date() - datetime.strptime(d0, "%Y-%m-%d").date()).days


def _dest_id(name):
    """ปลายทาง → รหัสเทียบเที่ยว: จังหวัดถ้ารู้ (ทนแก้คำสะกด เช่น ยูนิวเอร์แซล→ยูนิเวอร์แซล) ไม่รู้ = ชื่อ"""
    return resolve_province(name) or _norm(name)


def trip_key(wps, fdate):
    """ลายนิ้วมือเที่ยว = ต้นทาง>ปลายทางขาไป|วันลงงาน (มาเติมงานกลับต่อท้ายทีหลัง = เที่ยวเดิม)"""
    if len(wps) < 2 or not fdate:
        return None
    return f"{_norm(wps[0])}>{_dest_id(wps[1])}|{str(fdate).strip()}"


def load_route_history(now, days=10, path="route-track.jsonl"):
    """จุด GPS ที่สะสมไว้ (route-track.jsonl) ย้อนหลัง ~10 วัน -> {เลขรถ: [(เวลา, เส้นทาง, lat, lon)]}
    ใช้ตั้งความจำเที่ยวตอนรอบก่อนยังไม่มี (เพิ่งเปิดใช้ / ข้อมูลรอบก่อนหาย)"""
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                t = str(r.get("t") or "")
                if t[:10] < since or not r.get("la") or not r.get("lo"):
                    continue
                out.setdefault(str(r.get("n")), []).append((t, r.get("r") or "", r["la"], r["lo"]))
    except FileNotFoundError:
        pass
    for pts in out.values():
        pts.sort()
    return out


def trip_start(num, key, wps, idx_out, fdate, prev_trips, history, home_ll):
    """สถานะเที่ยวตอนเริ่มรอบนี้: จากรอบก่อน (key เดียวกัน) หรือตั้งจากประวัติจุด GPS ของงานนี้
    -> {key, max_km: ไกลบ้านสุดของเที่ยว (นอกโซนบ้าน), reached: ถึงปลายทาง/วกกลับแล้ว,
        seen: เคยเห็นเที่ยวนี้วิ่งจริงแล้ว (ใช้ความจำตัดสินได้)}"""
    p = (prev_trips or {}).get(num)
    if p and p.get("key") == key:
        return {"key": key, "max_km": float(p.get("max_km") or 0),
                "reached": bool(p.get("reached")), "seen": bool(p.get("seen"))}
    st = {"key": key, "max_km": 0.0, "reached": False, "seen": False}
    d0 = thai_date_iso(fdate)
    if not d0:
        return st
    w0, d1 = _norm(wps[0]), _dest_id(wps[1])
    for t, route, la, lo in (history or {}).get(num, []):
        if t[:10] < d0:
            continue
        rw = route_waypoints(route)
        if not rw or _norm(rw[0]) != w0:
            continue
        # จุดที่วิ่งตอนยังลงแค่ลูกค้า (ยังไม่ลงปลายทาง) = เที่ยวเดียวกัน → นับด้วย (มาลงปลายทางทีหลังไม่ลืม)
        if len(rw) >= 2 and _dest_id(rw[1]) != d1:
            continue
        # งานกลับ (จุดที่ 3+) ต้องเป็นเส้นเดียวกัน — งานเก่าที่ต้นทาง/จังหวัดปลายทางซ้ำกันแต่ขนกลับยังวิ่งอยู่
        # เช้าวันลงงานใหม่ ไม่ใช่เที่ยวนี้ (3610 9 ธค 69: ขากลับแหลมฉบังเมื่อเช้าถูกนับเป็นงานเฮียเหลา
        # → "ถึงปลายทางแล้ว" ทั้งที่เพิ่งออก)
        # (งานนี้มาเติมงานกลับทีหลังได้ แต่จุดในประวัติที่มีงานกลับมากกว่า/ต่างจากงานนี้ = คนละเที่ยว)
        if len(rw) > len(wps) or any(_norm(a) != _norm(b) for a, b in zip(rw[2:], wps[2:])):
            continue
        zi = PROV_IDX.get(province_from_coords(la, lo))
        if zi is None or zi <= 1:              # โซนบ้าน (รวมไปรับของต้นทาง) ไม่นับ
            continue
        km = _haversine_m(home_ll[0], home_ll[1], la, lo) / 1000
        if (idx_out is not None and zi >= idx_out) or st["max_km"] - km >= TURNBACK_KM:
            st["reached"] = True
        st["max_km"] = max(st["max_km"], km)
        st["seen"] = True
    return st


def drive_service(sa_json):
    info = json.loads(sa_json.lstrip("﻿").strip())
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive.readonly"])
    return gbuild("drive", "v3", credentials=creds, cache_discovery=False)


# ---------- ปฏิทินงาน -> assign-jobs.json (หน้าจัดงานในแอป) ----------
# ปฏิทินหลักที่ลงงาน (แชร์ให้ SA แบบ read-only) — id คืออีเมลเจ้าของ → อ่านจาก secret CALENDAR_ID
# (repo นี้ public — ห้ามเขียนอีเมลลงโค้ด)
CALENDAR_ID = os.environ.get("CALENDAR_ID", "").strip()
CAL_JOB_HOURS = (7, 21)                        # อ่านปฏิทินอัตโนมัติ 2 รอบ/วัน (เช้า/ค่ำ เวลาไทย)
_KAN_RE = re.compile(r"\s+(\d+)\s*คัน\s*$")   # "... N คัน" ท้ายชื่อ
_TAILNUM_RE = re.compile(r"(\d+)\s*$")        # เลขติดท้ายลูกค้า (เช่น "เตียเหลียง1")


def calendar_service(sa_json):
    info = json.loads(sa_json.lstrip("﻿").strip())
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/calendar.readonly"])
    return gbuild("calendar", "v3", credentials=creds, cache_discovery=False)


def _job_from_event(ev):
    """event ปฏิทิน -> job dict (ทุก event = งาน). None เฉพาะไม่มีชื่อ/วันที่.
    จำนวนรถอ่าน 2 แบบ: '... N คัน' ท้ายชื่อ | เลขติดท้ายลูกค้า 'เตียเหลียงN-ปลายทาง'.
    ไม่ระบุจำนวน = 1 คัน."""
    title = (ev.get("summary") or "").strip()
    if not title:
        return None
    st = ev.get("start") or {}
    date = st.get("date") or (st.get("dateTime") or "")[:10]   # all-day หรือ timed
    if not date:
        return None
    count = None
    route = title
    m = _KAN_RE.search(title)                 # แบบ "N คัน"
    if m:
        count = int(m.group(1))
        route = title[:m.start()].strip()
    if "-" in route:
        cust, dest = route.split("-", 1)
        cust, dest = cust.strip(), dest.strip()
    else:
        cust, dest = route.strip(), ""
    if count is None and "-" in route:        # แบบเลขติดท้ายลูกค้า (เฉพาะเส้นทางมี "-")
        m2 = _TAILNUM_RE.search(cust)
        if m2:
            count = int(m2.group(1))
            cust = cust[:m2.start()].strip()
    if count is None:
        count = 1
    return {"id": ev.get("id"), "date": date, "customer": cust,
            "destination": dest, "count": count, "title": title}


def fetch_calendar_jobs(sa_json, now):
    """อ่านปฏิทินหลัก เอาเฉพาะ event ที่มี 'N คัน' ตั้งแต่วันนี้ถึง +60 วัน."""
    if not CALENDAR_ID:
        raise RuntimeError("ไม่มี CALENDAR_ID (ตั้งใน GitHub secret) — ข้ามการอ่านปฏิทินรอบนี้")
    svc = calendar_service(sa_json)
    today = now.date().isoformat()
    tmin = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    tmax = (now + timedelta(days=60)).isoformat()
    resp = svc.events().list(calendarId=CALENDAR_ID, timeMin=tmin, timeMax=tmax,
                             singleEvents=True, orderBy="startTime",
                             maxResults=250).execute()
    jobs = []
    for ev in resp.get("items", []):
        j = _job_from_event(ev)
        if j and j["date"] >= today:
            jobs.append(j)
    return jobs


def download_fuel(svc):
    """ไฟล์น้ำมัน -> xlsx ในหน่วยความจำ (ให้ parse_fuel/openpyxl อ่านแบบเดิม)
    Google Sheet = export เป็น xlsx (ได้ค่าที่คำนวณแล้วของสูตร · Drive จำกัด export ~10MB, ตอนนี้ ~4MB)
    xlsx ที่ฝากบน Drive = โหลดตรง"""
    mime = svc.files().get(fileId=FUEL_FILE_ID, fields="mimeType").execute().get("mimeType")
    if mime == "application/vnd.google-apps.spreadsheet":
        req = svc.files().export_media(fileId=FUEL_FILE_ID, mimeType=XLSX_MIME)
    else:
        req = svc.files().get_media(fileId=FUEL_FILE_ID)
    buf = io.BytesIO()
    dl = MediaIoBaseDownload(buf, req)
    done = False
    while not done:
        _, done = dl.next_chunk()
    buf.seek(0)
    return buf


def fetch_master(svc):
    """อ่านไฟล์แม่แบบรถ+คนขับ (Google Sheet -> CSV):
    คอลัมน์ A=ทะเบียน ("70-1163/1164"), B=ชื่อเล่น, C=ชื่อจริง
    คืน (roster:list[เลขรถ], drivers:{เลขรถ: ชื่อเล่น}) — คืน (None, None) ถ้าอ่านไม่ได้
    เพิ่ม/ลบแถวในไฟล์ = รถเข้า-ออกระบบอัตโนมัติรอบถัดไป"""
    try:
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, svc.files().export_media(
            fileId=MASTER_FILE_ID, mimeType="text/csv"))
        done = False
        while not done:
            _, done = dl.next_chunk()
        text = buf.getvalue().decode("utf-8-sig")
        import csv as _csv
        roster, drivers = [], {}
        for row in _csv.reader(io.StringIO(text)):
            if not row:
                continue
            m = re.match(r"\s*70-(\d+)", row[0] or "")
            if not m:
                continue
            num = m.group(1)
            roster.append(num)
            nick = (row[1].strip() if len(row) > 1 and row[1] else "")
            if nick:
                drivers[num] = nick
        return (roster, drivers) if roster else (None, None)
    except Exception as e:
        print("WARN: fetch_master failed ->", repr(e))
        return None, None


_THAI_RE = re.compile(r"[ก-๙]")


def _looks_like_route(s):
    """เส้นทางจริง = มีอักษรไทย และ (มี '-' คั่นจุด หรือขึ้นต้น 'ทอย')
    — กันโน้ตอื่นในช่อง B เช่น 'บรรณ ขึ้นจ่าย 532' หรือ '400+185-(185)=400'"""
    return bool(_THAI_RE.search(s)) and ("-" in s or s.strip().startswith("ทอย"))


def parse_fuel(xlsx_buf):
    wb = openpyxl.load_workbook(xlsx_buf, data_only=True)
    out = {}
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(min_col=1, max_col=2, values_only=True))
        route = date = None
        ridx = None
        for i in range(len(rows) - 1, -1, -1):
            b = rows[i][1]
            if isinstance(b, str) and b.strip() and _looks_like_route(b):
                route, ridx = b.rstrip(), i
                break
        if ridx is not None:
            for j in range(ridx, -1, -1):
                a = rows[j][0]
                if a is not None and str(a).strip():
                    date = str(a).strip()
                    break
        digits = "".join(c for c in ws.title if c.isdigit())
        if digits:
            out[digits] = {"route": route, "date": date}
    return out


def province_index(prov):
    return PROV_IDX.get(prov, 5)


def province_from_coords(lat, lon, max_km=90):
    """จังหวัดโดยประมาณจากพิกัด (เทียบจุดกึ่งกลางจังหวัดที่ใกล้สุด)"""
    best, bd = None, None
    for prov, (la, lo) in PROV_CENTROIDS.items():
        d = _haversine_m(lat, lon, la, lo)
        if bd is None or d < bd:
            best, bd = prov, d
    return best if (bd is not None and bd <= max_km * 1000) else None


def fetch_gps2(svc, now):
    """อ่านข้อมูล GPS เจ้าที่ 2 จาก Drive (webhook เขียนไว้) -> {เลขรถ: record แบบ DTC}
    คืน {} ถ้าอ่านไม่ได้/ข้อมูลเก่าเกิน 3 ชม."""
    try:
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, svc.files().get_media(fileId=GPS2_FILE_ID))
        done = False
        while not done:
            _, done = dl.next_chunk()
        wrapper = json.loads(buf.getvalue().decode("utf-8-sig"))
        payload = wrapper.get("payload")
        if isinstance(payload, str):
            payload = json.loads(payload)
        vehicles = (payload or {}).get("vehicles", [])
        # อายุข้อมูล (received_at เป็น UTC)
        age_min = None
        try:
            ra = wrapper.get("received_at", "")
            rt_utc = datetime.strptime(ra[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=timezone.utc)
            age_min = (now - rt_utc).total_seconds() / 60
        except Exception:
            pass
        if age_min is not None and age_min > 180:
            print(f"WARN: gps2 data stale ({age_min:.0f} min) -> skip")
            return {}
        out = {}
        for v in vehicles:
            plate = str(v.get("plate") or "")
            m = re.match(r"\s*70-(\d+)", plate)
            num = m.group(1) if m else GPS2_VIN_MAP.get(plate.strip())
            if not num:
                continue
            try:
                la, lo = float(v.get("lat") or 0), float(v.get("lon") or 0)
            except (TypeError, ValueError):
                continue
            if not la or not lo:
                continue
            try:
                sp = float(v.get("speed") or 0)
            except (TypeError, ValueError):
                sp = 0
            prov = province_from_coords(la, lo)
            try:
                fuel = int(float(v.get("fuel")))     # กันเคส vendor ส่งเป็น string
            except (TypeError, ValueError):
                fuel = None
            out[num] = {
                "truck_name": f"70-{num}", "lat": la, "lon": lo,
                "gps_speed": round(sp), "heading": v.get("heading"),
                "time": v.get("time"), "province_th": prov, "district_th": None,
                "status_name_th": "รถวิ่ง" if sp > 5 else "รถจอด",
                "_gps2": True, "_fuel": fuel,
                "_stale": bool(age_min is not None and age_min > 90),
            }
        return out
    except Exception as e:
        print("WARN: fetch_gps2 failed ->", repr(e))
        return {}


def destination_of(route):
    if not route:
        return None
    parts = [p.strip() for p in route.split("-")]
    last = next((p for p in reversed(parts) if p), None)
    if last and "งาน" in last:
        last = last.split("งาน")[0].strip()
    return last or None


def route_waypoints(route):
    """Cleaned non-empty waypoints; strip 'งาน[ลูกค้า]' suffix on each point."""
    if not route:
        return []
    out = []
    for p in route.split("-"):
        p = p.strip()
        if not p:
            continue
        if "งาน" in p:
            p = p.split("งาน")[0].strip()
        if p:
            out.append(p)
    return out


def classify(vehicles, realtime, fuel, recent_dates, unknown=None, pois=None,
             roster=None, drivers=None, gps2=None, prev_pos=None, future_dates=None,
             manual_groups=None, prev_trips=None, history=None, now=None, prev_status=None):
    pois = pois or {}
    prev_status = prev_status or {}       # รอบก่อน {เลขรถ: {job_key, category, reason}} — ตัวจับผิด/ฝั่งเดิม
    future_dates = future_dates or set()
    prev_pos = prev_pos or {}
    home_st = pois.get(_norm(HOME_POI))
    home_ll = ((home_st["lat"], home_st["lon"]) if home_st and home_st.get("lat")
               else BASE_LATLON)
    num_by_gps = {v["gps_id"]: v["vehicle_name"].replace("70-", "") for v in vehicles}
    rt_by_num = {}
    for r in realtime:
        num = (r.get("truck_name") or "").replace("70-", "") or num_by_gps.get(r.get("gps_id"), "")
        rt_by_num[num] = r
    # เติมรถจาก GPS เจ้าที่ 2 (คันที่ DTC ไม่มี — หรือมีแค่ตำแหน่งค้างจากรอบก่อนตอน DTC ล่ม)
    for num, r in (gps2 or {}).items():
        if num not in rt_by_num or rt_by_num[num].get("_dtc_stale"):
            rt_by_num[num] = r
    trucks = []
    fleet = set(roster) if roster else set(GROUP_OF)   # roster จากไฟล์แม่แบบ (fallback: โค้ด)
    for num in sorted(fleet - EXCLUDE):
        # กลุ่ม: ตั้งจากแอป > ประเภทรถใน DTC > รายการในโค้ด > "ไม่ระบุกลุ่ม"
        group, gsrc = resolve_group(num, manual_groups, rt_by_num.get(num))
        f = fuel.get(num, {})
        route, fdate = f.get("route"), f.get("date")
        # job_key = ลายนิ้วมืองานในไฟล์น้ำมัน (เส้นทาง+วันที่) — โน้ตส่วนตัวในแอปเคลียร์เมื่อค่านี้เปลี่ยน (ลงงานใหม่).
        # ไม่มีงาน/เส้นทางว่าง -> None (ไม่ใช่ "|") เพื่อให้แอปแยก "ไม่รู้งาน" ออกจาก "งานเปลี่ยน" กันลบโน้ตพลาด.
        # strip กัน fingerprint กระพริบจาก whitespace/ฟอร์แมตวันที่.
        jk = (f"{route.strip()}|{str(fdate).strip() if fdate else ''}"
              if route and route.strip() else None)
        is_toy = bool(route) and route.strip().startswith("ทอย")
        has_return = bool(route) and not route.rstrip().endswith("-") and not is_toy
        disp_dest = destination_of(route)        # what the app shows
        wps = route_waypoints(route)
        # ลงแค่ชื่อลูกค้าขาไป (เช่น "ชัยวัฒนา-") = รับงานไปแล้ว ยังไม่ลงปลายทาง — จุดเดียวคือที่รับของ
        # ไม่ใช่ปลายทาง (เดิมถือเป็นปลายทาง → ลูกค้าอยู่โซนบ้าน = "ถึงปลายทางแล้ว รอรับงานกลับ" ผิดฝั่ง)
        dest_pending = len(wps) == 1 and not is_toy
        if dest_pending:
            has_return = False
        # outbound destination = 2nd waypoint (จุดที่ 2); fall back to 1st/last
        out_name = (None if dest_pending
                    else wps[1] if len(wps) >= 2 else (wps[-1] if wps else None))
        # จุดที่ 2 อยู่โซนบ้าน (รับของเพิ่มที่ 2 เช่น "เจียเม้ง-พูนศักดิ์-สุพรรณบุรี-") ≠ ปลายทางขาไป
        # → ใช้จุดถัดไปที่อยู่นอกโซนบ้าน (ไม่มี = คงจุดที่ 2: งานส่งในโซนบ้านแบบเดิม)
        if out_name and len(wps) >= 3 and (PROV_IDX.get(resolve_province(out_name), 9) <= 1):
            for _w in wps[2:]:
                if PROV_IDX.get(resolve_province(_w), -1) >= 2:
                    out_name = _w
                    break
        idx_out = PROV_IDX.get(resolve_province(out_name)) if out_name else None
        # ไฟล์ทะเบียนคือความจริง: ช่องคนขับว่าง = ไม่มีคนขับ (ไม่ fallback รายคัน)
        driver = (drivers.get(num, "") if drivers is not None
                  else DRIVER.get(num, ""))
        rt = rt_by_num.get(num)

        if not driver:                      # ไม่มีคนขับ = รถจอด
            prov = dist = at_p = None
            la = lo = spd = fu = upd = None
            if rt is not None:
                prov, dist = rt.get("province_th"), rt.get("district_th")
                la, lo = rt.get("lat"), rt.get("lon")
                spd, upd, fu = rt.get("gps_speed"), rt.get("time"), rt.get("_fuel")
                try:
                    at_p = station_of(float(la or 0), float(lo or 0), pois) if la else None
                except (TypeError, ValueError):
                    at_p = None
            reason = "ไม่มีคนขับ — รถจอด" + (f" · 📍{at_p}" if at_p else "")
            p_lost = bool(rt is not None and rt.get("_dtc_stale"))   # จอดนานกล่องหลับเอง ≠ GPS ขาด
            if p_lost:
                reason += _gps_lost_suffix(rt, now)
            loc = f"{prov} · {dist}" if prov and dist else (prov or "—")
            trucks.append(dict(number=num, driver="", group=group, group_src=gsrc, category="parked",
                               gps_status="รถจอด", province=prov, district=dist,
                               location_text=loc, destination=disp_dest, reason=reason,
                               lat=la, lon=lo, speed=spd, heading=None, updated=upd,
                               gps_lost=p_lost,
                               from_file=rt is None, stale=bool(rt and rt.get("_stale")),
                               at_station=at_p,
                               eta_hours=None, fuel=fu, off_route=False, job_key=jk))
            continue

        if rt is None:  # ไม่มี GPS ใน DTC (เช่น 1163, รถ GPS เจ้าที่ 2) -> ใช้ไฟล์ล้วน
            if not route:   # ไม่มีทั้ง GPS และงานในไฟล์ (เช่น รถใหม่รอเชื่อม GPS เจ้าที่ 2)
                trucks.append(dict(number=num, driver=driver, group=group, group_src=gsrc, category="working",
                                   gps_status="รอเชื่อม GPS", province=None, district=None,
                                   location_text="—", destination=None,
                                   reason="รอเชื่อมข้อมูล GPS (เจ้าที่ 2) / ยังไม่มีงานในไฟล์",
                                   lat=None, lon=None, speed=None, heading=None, updated=None,
                                   from_file=True, stale=True, job_key=jk))
                continue
            if is_toy:     # ล็อกทอย = หางานไปเสมอ (ทอยแทรกต้องรู้ตำแหน่ง — ไม่มี GPS ถือทอยปกติ)
                cat, reason = "find_outbound", "งานทอย ว่างรับงานไป (จากไฟล์)"
            elif dest_pending:
                cat, reason = "working", f"รับงาน {wps[0]} แล้ว กำลังจะออก — ยังไม่ลงปลายทาง (จากไฟล์)"
            else:
                cat = "find_outbound" if has_return else "find_return"
                reason = ("ไฟล์มีงานกลับแล้ว → กลับถึงบ้าน ว่าง (จากไฟล์)" if has_return
                          else "ไฟล์ลงท้าย - → ส่งของแล้ว รอรับกลับ (จากไฟล์)")
            trucks.append(dict(number=num, driver=driver, group=group, group_src=gsrc, category=cat, leg=leg_of(cat, reason),
                               gps_status="ไม่มี GPS", province=None, district=None,
                               location_text="—", destination=disp_dest, reason=reason, lat=None,
                               lon=None, speed=None, heading=None, updated=None,
                               from_file=True, stale=False, job_key=jk))
            continue

        prov, dist = rt.get("province_th"), rt.get("district_th")
        if not prov or str(prov).strip() in ("-", ""):
            # DTC ส่งจังหวัด "-" บางรอบ (พิกัดยังดี) → เดิมตกโซน 5 = "เลยจุดนับขาไป" ทั้งที่จอดบ้าน
            # ใช้สถานีที่จอดอยู่ก่อน แล้วค่อยจุดกลางจังหวัดที่ใกล้สุด
            try:
                _pla, _plo = float(rt.get("lat") or 0), float(rt.get("lon") or 0)
            except (TypeError, ValueError):
                _pla = _plo = 0
            if _pla and _plo:
                _st = station_of(_pla, _plo, pois)
                _sp = pois.get(_norm(_st)) if _st else None
                if _sp and _sp.get("lat"):
                    prov = province_from_coords(_sp["lat"], _sp["lon"]) or prov
                if not prov or str(prov).strip() in ("-", ""):
                    prov = province_from_coords(_pla, _plo) or prov
                if prov and prov != "-" and (not dist or str(dist).strip() == "-"):
                    dist = None
        idx_now = PROV_IDX.get(prov)
        if idx_now is None and prov and prov != "-" and unknown is not None:
            unknown.add(f"จังหวัดปัจจุบัน:{prov}")   # ไม่มีในตารางโซน → ตกไปเดาจากโซน (ควรเพิ่ม)
        # GPS ขาด = ไม่รู้ว่าตอนนี้รถอยู่ไหน: DTC ล่ม (ตำแหน่งจากรอบก่อน) หรือกล่อง GPS ไม่ส่งตำแหน่งใหม่เกิน GPS_LOST_H
        # → ไม่คิด ETA/นอกเส้นทาง · ไม่เอาตำแหน่งค้างมาอัปเดตความจำเที่ยว · หมวดคงตามตำแหน่งล่าสุด
        _age = gps_age_hours(rt, now)
        gps_lost = bool(rt.get("_dtc_stale")) or (_age is not None and _age > GPS_LOST_H)
        try:
            heading = float(rt.get("heading")) if rt.get("heading") is not None else None
        except (TypeError, ValueError):
            heading = None
        head_out = heading is not None and 200 <= heading <= 340
        is_recent = fdate in recent_dates       # today or yesterday
        is_future = fdate in future_dates       # ลงล่วงหน้า (พรุ่งนี้ขึ้นไป) = จองงานแล้ว รอออก
        # ทิศจากการเคลื่อนที่จริง (เทียบตำแหน่งรอบก่อน ~30 นาที) — แม่นกว่าเข็มทิศชั่วขณะ
        mv = None
        try:
            _tla = float(rt.get("lat") or 0) if rt else 0
            _tlo = float(rt.get("lon") or 0) if rt else 0
            if home_st and home_st.get("lat") and _tla and prev_pos.get(num):
                d_now = _haversine_m(_tla, _tlo, home_st["lat"], home_st["lon"])
                pla, plo = prev_pos[num]
                d_prev = _haversine_m(pla, plo, home_st["lat"], home_st["lon"])
                if d_now - d_prev > 1500:
                    mv = "out"       # ห่างฐานมากขึ้น = กำลังวิ่งออก
                elif d_prev - d_now > 1500:
                    mv = "home"      # เข้าใกล้ฐาน = กำลังกลับ
        except (TypeError, ValueError):
            mv = None
        # --- station awareness (DTC POI) ---
        try:
            tlat, tlon = float(rt.get("lat") or 0), float(rt.get("lon") or 0)
        except (TypeError, ValueError):
            tlat = tlon = 0
        at_st = station_of(tlat, tlon, pois) if (tlat and tlon) else None
        dest_poi = match_dest_poi(out_name, pois) if not is_toy else None
        at_dest = bool(at_st and dest_poi and _norm(at_st) == _norm(dest_poi["name"]))
        # ปลายทางไม่มีในตารางชื่อ แต่ตรงกับสถานีใน DTC → ใช้พิกัดสถานีบอกจังหวัด
        # (เจ้าของเพิ่มสถานีใน DTC = ระบบรู้จักปลายทางนั้นเอง ไม่ต้องแก้โค้ด)
        if idx_out is None and dest_poi and dest_poi.get("lat"):
            idx_out = PROV_IDX.get(province_from_coords(dest_poi["lat"], dest_poi["lon"]))

        # --- ความจำเที่ยว (งานไป/ไป-กลับ ไม่ใช่ทอย): ถึงปลายทาง/วกกลับแล้ว = ขากลับจนจบเที่ยว ---
        tkey = None if is_toy else trip_key(wps, fdate)
        st = trip_start(num, tkey, wps, idx_out, fdate, prev_trips, history, home_ll) if tkey else None
        if st is not None and not gps_lost:      # ตำแหน่งค้าง (DTC ล่ม/GPS ขาด) ไม่ใช่หลักฐานใหม่
            if at_dest:
                st["reached"] = True
            if tlat and tlon and idx_now is not None and idx_now >= 2:   # นอกโซนบ้านเท่านั้น
                km = _haversine_m(home_ll[0], home_ll[1], tlat, tlon) / 1000
                # (เดิมมี mv=="home" ด้วย: เข้าใกล้บ้าน >1.5 กม. รอบเดียวจากจอดพัก/ถนนโค้ง
                #  = ล็อก "ส่งแล้ว" ทั้งเที่ยว ทั้งที่ยังวิ่งไปต่อ — 2792 5 ธค, 2270 25 ธค, 2187 24 ธค 69)
                if ((idx_out is not None and idx_now >= idx_out)
                        or st["max_km"] - km >= TURNBACK_KM):
                    st["reached"] = True
                st["max_km"] = max(st["max_km"], km)
                if mv in ("out", "home"):        # เห็นวิ่งจริง (ไม่ใช่จอดนิ่งรอบแรก)
                    st["seen"] = True
            if st["reached"]:
                st["seen"] = True
        reached = bool(st and st["reached"])
        known = bool(st and st["seen"])
        # ลงงานแล้วยังไม่ออก: ความจำเที่ยวไม่เคยเห็นรถออกนอกโซนบ้านเลยตั้งแต่ลงงานนี้ (รอโหลด/รอออกหลายวัน)
        # เดิมพ้น "วันนี้/เมื่อวาน" ก็ตกเป็น "ว่าง" ผิดฝั่ง (1300 ลง 23 พย ยังโหลดที่อุบล 25 พย)
        age_d = job_age_days(fdate, now)
        fresh_job = age_d is None or age_d <= PENDING_MAX_DAYS
        not_departed = fresh_job and bool(st and not st["reached"] and not st["seen"] and not st["max_km"])
        when = "" if is_recent or not fdate else f" (ลงงาน {' '.join(str(fdate).split()[:2])})"

        if is_toy:
            # งานทอย ("ทอย ...") = ล็อก "หางานไป" เสมอ ไม่ดูตำแหน่ง/เข็มทิศ/ทิศวิ่ง (เจ้าของสั่ง 26 พย 69:
            # บรรทัดที่ขึ้นต้น "ทอย" คือทอยปกติทั้งหมด · เดิมโซน 2 ตัดสินจากทิศ → โหลดที่บุรีรัมย์แล้วโผล่ "หางานกลับ")
            # ยกเว้นถ้าลงว่า "ทอยแทรก ..." (ทอยระหว่างเที่ยวยาว) — รถยังอยู่ไกล โซน 3+ = รอรับงานกลับ
            if (route.strip().startswith("ทอยแทรก")
                    and idx_now is not None and idx_now >= 3):
                cat, reason = "find_return", "งานทอยแทรก (ระหว่างเที่ยวยาว) รถยังอยู่ไกล รอรับงานกลับ"
            else:
                cat, reason = "find_outbound", "งานทอย ว่างรับงานไป"
        elif dest_pending:
            # ลงแค่ลูกค้าขาไป = งานไปที่ยังไม่ลงปลายทาง → ฝั่งกำลังไปเสมอ
            # (ไม่รู้ปลายทาง = ตัดสิน "ถึงแล้ว/วกกลับ" ไม่ได้ · ลงปลายทางเมื่อไรก็กลับไปใช้ความจำเที่ยวตามปกติ)
            cust = wps[0]
            zi = idx_now if idx_now is not None else 5
            if is_future:
                cat, reason = "working", f"มีงาน {cust} รอออก ({' '.join(fdate.split()[:2])}) — ยังไม่ลงปลายทาง"
            elif zi <= 1 and fresh_job:
                cat, reason = "working", f"รับงาน {cust} แล้ว กำลังจะออก{when} — ยังไม่ลงปลายทาง"
            elif zi <= 1:                        # ลงไว้นานเกินจริงแต่ยังอยู่บ้าน = งานค้าง/ยกเลิก
                cat, reason = "find_outbound", f"อยู่บ้าน งาน {cust}{when} ค้างเกิน {PENDING_MAX_DAYS} วัน ยังไม่ออก → ถือว่าว่าง"
            else:
                cat, reason = "working", f"กำลังไปส่ง (งาน {cust} — ยังไม่ลงปลายทาง)"
        elif idx_now is None or idx_out is None:
            # FALLBACK: map จังหวัดไม่ได้ → ใช้ logic โซนแบบเดิม (จุดนับ index 3)
            if unknown is not None and idx_out is None and out_name:
                unknown.add(out_name)
            zi = idx_now if idx_now is not None else 5
            if not has_return:
                if zi >= 2 and reached:          # ความจำเที่ยว: ส่งแล้ว/วกกลับแล้ว
                    cat, reason = "find_return", "ส่งของแล้ว รอรับงานกลับ (ประเมินจากโซน)"
                elif zi >= 2 and known:          # เห็นวิ่งออกมาแล้ว ยังไม่วกกลับ = ยังไปส่ง (ไม่ใช้จุดนับ)
                    cat, reason = "working", "กำลังไปส่ง (ประเมินจากโซน)"
                elif zi >= COUNT:
                    cat, reason = "find_return", "เลยจุดนับขาไป รอรับงานกลับ (ประเมินจากโซน)"
                elif zi <= 1 and reached:        # ส่งของแล้ววนกลับถึงบ้าน (ยังไม่มีงานกลับ)
                    cat, reason = "find_outbound", "ส่งของแล้ว กลับถึงบ้าน ว่าง (ประเมินจากโซน)"
                elif zi <= 1 and is_future:      # งานลงล่วงหน้า = จองแล้ว รอออก
                    cat, reason = "working", f"มีงาน {out_name} รอออก ({' '.join(fdate.split()[:2])})"
                elif zi <= 1 and not is_recent and not_departed:
                    cat, reason = "working", f"รับงานขาไปแล้ว กำลังจะออก{when}"
                elif zi <= 1 and not is_recent:
                    cat, reason = "find_outbound", "อยู่บ้าน งานเก่า → ว่าง (ประเมินจากโซน)"
                elif reached:                    # วกกลับแล้ว ยังไม่มีงานกลับ
                    cat, reason = "find_return", "ส่งของแล้ว รอรับงานกลับ (ประเมินจากโซน)"
                else:
                    cat, reason = "working", "กำลังไปส่ง (ประเมินจากโซน)"
            else:
                if zi <= 1:
                    if reached:                  # ไปส่งแล้ววนกลับถึงบ้าน = จบเที่ยว
                        cat, reason = "find_outbound", "ถึงบ้านแล้ว ว่าง (ประเมินจากโซน)"
                    elif is_recent and head_out:
                        cat, reason = "working", "เพิ่งออกงาน (ประเมินจากโซน)"
                    elif is_future:              # งานลงล่วงหน้า = จองแล้ว รอออก
                        cat, reason = "working", f"มีงาน {out_name} รอออก ({' '.join(fdate.split()[:2])})"
                    elif not_departed:           # ลงงานแล้วยังไม่เคยออก = รอออก (ไม่ใช่ "ถึงบ้านแล้ว")
                        cat, reason = "working", f"รับงานขาไปแล้ว กำลังจะออก{when}"
                    else:
                        cat, reason = "find_outbound", "ถึงบ้านแล้ว ว่าง (ประเมินจากโซน)"
                elif known and not reached:      # เห็นเที่ยวนี้วิ่งมาแล้ว ยังไม่วกกลับ = ยังไปส่ง
                    cat, reason = "working", "กำลังไปส่ง (ประเมินจากโซน)"
                else:
                    cat, reason = "working", "กำลังขนกลับ (ประเมินจากโซน)"
        else:
            # ROUTE-PROGRESS: เทียบตำแหน่งรถกับปลายทางขาไปจริงของเที่ยวนี้
            if not has_return:                    # รู้แค่ขาไป (ลงท้าย "-")
                if at_dest:                       # อยู่ในสถานีปลายทางจริง (POI)
                    cat, reason = "find_return", f"ถึง {at_st} แล้ว — ส่งของแล้ว รอรับงานกลับ"
                elif idx_now >= idx_out:
                    cat, reason = "find_return", f"ถึงปลายทางขาไป ({out_name}) แล้ว ส่งของแล้ว รอรับงานกลับ"
                elif idx_now <= 1:
                    if reached:                   # ส่งของแล้ววนกลับถึงบ้าน (ยังไม่มีงานกลับ)
                        cat, reason = "find_outbound", "ส่งของแล้ว กลับถึงบ้าน ว่างพร้อมรับงานไป"
                    elif is_future:
                        cat, reason = "working", f"มีงาน {out_name} รอออก ({' '.join(fdate.split()[:2])})"
                    elif is_recent or not_departed:   # ลงหลายวันแต่ยังไม่เคยออก = ยังรอออก
                        cat, reason = "working", f"รับงานขาไปแล้ว กำลังจะออก{when}"
                    else:
                        cat, reason = "find_outbound", "ว่าง พร้อมรับงานไป"
                elif reached:                     # ส่งแล้ว กำลังวิ่งกลับเปล่า = ต้องหางานกลับ
                    cat, reason = "find_return", f"ส่งของที่ {out_name} แล้ว รอรับงานกลับ"
                else:
                    cat, reason = "working", f"กำลังไปส่ง — ถึง {prov} แล้ว ยังไม่ถึง {out_name}"
            else:                                 # มีงานกลับครบเที่ยว
                if at_dest:
                    cat, reason = "working", f"อยู่ที่ {at_st} — ส่งของ (มีงานกลับต่อ)"
                elif idx_now <= 1:                # โซนบ้าน
                    if reached:                   # ไปส่งแล้ววนกลับถึงบ้าน = จบเที่ยว (ไม่ใช่ "เพิ่งออกงาน")
                        cat, reason = "find_outbound", "ขนกลับถึงบ้านแล้ว ว่างรับงานไป"
                    elif is_recent and (mv == "out" or head_out):
                        cat, reason = "working", f"เพิ่งออกงาน กำลังไปส่ง ({out_name})"
                    elif is_future:
                        cat, reason = "working", f"มีงาน {out_name} รอออก ({' '.join(fdate.split()[:2])})"
                    elif not_departed:            # ลงงานแล้วยังไม่เคยออก (รอโหลด) ≠ "ขนกลับถึงบ้านแล้ว"
                        cat, reason = "working", f"รับงานขาไปแล้ว กำลังจะออก{when}"
                    else:
                        cat, reason = "find_outbound", "ขนกลับถึงบ้านแล้ว ว่างรับงานไป"
                elif reached or mv == "home":
                    # ถึงปลายทาง/วกกลับแล้ว (จำต่อเที่ยว) หรือมุ่งเข้าบ้านชัดเจน = ขากลับ — จอดพักก็ไม่สลับ
                    near = " ใกล้ถึงบ้าน" if idx_now == 2 else ""
                    cat, reason = "working", "กำลังขนกลับ" + near
                elif known or (idx_out is not None and idx_now < idx_out
                               and (mv == "out" or head_out)):
                    # เห็นเที่ยวนี้วิ่งมาแล้วแต่ยังไม่ถึงปลายทาง = ยังไปส่ง (จอดพัก/รถติด/ถนนโค้งไม่สลับ)
                    # หรือยังไม่มีความจำ + สัญญาณวิ่งออก (POSITION-PRIMARY แบบเดิม)
                    cat, reason = "working", f"กำลังไปส่ง ({out_name})"
                else:
                    # ยังไม่มีความจำเที่ยวนี้ + ไม่ขยับ = ขนกลับไว้ก่อน (default ปลอดภัยแบบเดิม)
                    near = " ใกล้ถึงบ้าน" if idx_now == 2 else ""
                    cat, reason = "working", "กำลังขนกลับ" + near

        # --- ETA ต่อท้ายเหตุผล (ทุกคันใน 3 หมวดที่มีพิกัด รวมงานทอย) ---
        # กำลังไปส่ง = ETA ถึงสถานีปลายทาง · คันอื่น = ETA กลับถึงฐาน
        eta_h = None
        # ตำแหน่งค้าง = ไม่รู้ระยะจริง · ยังไม่ลงปลายทาง = ไม่รู้จะไปไหน → ไม่บอก ETA (ไม่เดา "ถึงบ้าน")
        if tlat and tlon and not gps_lost and not dest_pending:
            def _eta_to(dlat, dlon):
                """OSRM ก่อน; ล่มก็ประมาณจากระยะทางตรง (คูณแฟกเตอร์ถนน 1.3, 60 กม./ชม.)"""
                h = osrm_eta_hours(tlat, tlon, dlat, dlon)
                if h is None:
                    h = (_haversine_m(tlat, tlon, dlat, dlon) / 1000) * 1.3 / 60
                return h

            # ช่วงขาไป (รับงานแล้ว/กำลังจะออก/กำลังไปส่ง) → ETA ชี้ปลายทางเสมอ
            outbound_phase = (cat == "working" and not at_dest and
                              ("กำลังไปส่ง" in reason or "กำลังจะออก" in reason
                               or "เพิ่งออกงาน" in reason))
            dest_tgt = None
            dest_label = None
            if outbound_phase:
                if dest_poi and dest_poi.get("lat"):
                    dest_tgt = (dest_poi["lat"], dest_poi["lon"])
                    dest_label = dest_poi["name"]
                else:                      # ไม่มีสถานี → ใช้จุดกลางจังหวัดปลายทาง
                    dp = resolve_province(out_name) if out_name else None
                    if dp in PROV_CENTROIDS:
                        dest_tgt = PROV_CENTROIDS[dp]
                        dest_label = dp
            if dest_tgt:
                eta_h = _eta_to(dest_tgt[0], dest_tgt[1])
                e = fmt_eta(eta_h)
                if e:
                    reason += f" · อีก {e} ถึง {dest_label}"
            elif outbound_phase:
                pass               # ขาไปแต่หาพิกัดปลายทางไม่ได้ → ไม่บอก ETA (เดิมตกไป "อีก ~X ชม. ถึงบ้าน")
            elif cat == "find_return" and not (
                    reached and not at_dest
                    and not (idx_now is not None and idx_out is not None and idx_now >= idx_out)):
                eta_h = 0.0        # ถึงปลายทางแล้ว จอดรอรับงานกลับ — ไม่คำนวณ ETA กลับบ้านให้สับสน
                # (ส่งแล้ววิ่งกลับเปล่าระหว่างทาง → ไปตกเงื่อนไขท้ายสุด: ETA กลับบ้าน)
            elif cat == "working" and has_return and wps:
                # ขากลับ → ETA ถึง "ปลายทางสุดท้ายที่เขียนในไฟล์น้ำมัน" (ไม่ใช่บ้านลอย ๆ)
                fname = wps[-1]
                fpoi = match_dest_poi(fname, pois)
                ftgt = flabel = None
                if fpoi and fpoi.get("lat"):
                    ftgt, flabel = (fpoi["lat"], fpoi["lon"]), fpoi["name"]
                else:
                    fp = resolve_province(fname)
                    if fp in PROV_CENTROIDS:
                        ftgt, flabel = PROV_CENTROIDS[fp], fname
                if ftgt:
                    if _haversine_m(tlat, tlon, ftgt[0], ftgt[1]) <= 1500:
                        eta_h = 0.0
                        reason += " · ถึงปลายทางแล้ว"
                    else:
                        eta_h = _eta_to(ftgt[0], ftgt[1])
                        e = fmt_eta(eta_h)
                        if e:
                            reason += f" · อีก {e} ถึง {flabel}"
                else:
                    home = pois.get(_norm(HOME_POI))
                    if home and home.get("lat"):
                        eta_h = _eta_to(home["lat"], home["lon"])
                        e = fmt_eta(eta_h)
                        if e:
                            reason += f" · อีก {e} ถึงบ้าน"
            else:
                # ETA กลับฐาน — ทุกคันใน 3 หมวด ไม่ว่าอยู่ที่ไหน
                home = pois.get(_norm(HOME_POI))
                if home and home.get("lat"):
                    if _haversine_m(tlat, tlon, home["lat"], home["lon"]) <= 1000:
                        eta_h = 0.0            # อยู่ที่ฐานแล้ว
                        reason += " · ถึงฐานแล้ว"
                    else:
                        eta_h = _eta_to(home["lat"], home["lon"])
                        e = fmt_eta(eta_h)
                        if e:
                            reason += f" · อีก {e} ถึงบ้าน"
        # อยู่ในสถานีที่ตรงกับ "จุดกลาง" ของเส้นทาง = จุดรับของขากลับ → แสดงตามจริง
        if cat == "working" and at_st and has_return and len(wps) > 2:
            sn = _norm(at_st)
            for w in wps[2:-1]:
                wn = _norm(w)
                if len(wn) >= 3 and (wn in sn or sn in wn):
                    reason = f"อยู่ที่ {at_st} — รับของขากลับ"
                    break

        # --- เฟส 4: ตรวจนอกเส้นทาง (เฉพาะช่วงกำลังวิ่งไปส่ง และไม่ได้อยู่ในสถานีบริษัท) ---
        off = None
        if (cat == "working" and tlat and tlon and not is_toy and not at_st
                and not gps_lost and "กำลังไปส่ง" in reason):
            dest_prov = resolve_province(out_name) if out_name else None
            off = off_route_check(tlat, tlon, prov, dest_prov,
                                  pois.get(_norm(HOME_POI)), dest_poi)
            if off:
                reason += " · " + off

        # รถจอดอยู่ในสถานีอื่นที่รู้จัก (ไม่ใช่ปลายทาง) → บอกไว้
        if at_st and at_st not in reason:
            reason += f" · 📍{at_st}"

        is_gps2 = bool(rt.get("_gps2"))
        if is_gps2:
            reason += " · GPS เจ้าที่ 2"
            if rt.get("_stale") and not gps_lost:     # GPS ขาด บอกเวลาในป้ายท้ายแล้ว ไม่ซ้ำ
                reason += f" (ข้อมูลเมื่อ {(rt.get('time') or '')[11:16]})"
        if gps_lost:
            reason += _gps_lost_suffix(rt, now)
        loc = f"{prov} · {dist}" if prov and dist else (prov or "—")
        trucks.append(dict(number=num, driver=driver, group=group, group_src=gsrc, category=cat, leg=leg_of(cat, reason),
                           gps_status=rt.get("status_name_th") or "", province=prov,
                           district=dist, location_text=loc, destination=disp_dest, reason=reason,
                           lat=rt.get("lat"), lon=rt.get("lon"), speed=rt.get("gps_speed"),
                           heading=heading, updated=rt.get("time"), from_file=False,
                           gps_lost=gps_lost,
                           stale=bool(rt.get("_stale")) or gps_lost,
                           trip=({**st, "max_km": round(st["max_km"], 1)} if st else None),
                           at_station=at_st,
                           eta_hours=(round(eta_h, 1) if eta_h is not None else None),
                           fuel=rt.get("_fuel"), off_route=bool(off), job_key=jk))
    return trucks


def build_doc(trucks, now):
    cats = []
    counts = {}
    for ck in CAT_ORDER:
        ct = [t for t in trucks if t["category"] == ck]
        counts[ck] = len(ct)
        groups = []
        for gk in GROUP_ORDER:
            gt = [t for t in ct if t["group"] == gk]
            if gt:
                groups.append({"key": gk, "label": GROUP_LABEL[gk], "trucks": gt})
        cats.append({"key": ck, "label": CAT_LABEL[ck], "count": len(ct), "groups": groups})
    need = counts["find_outbound"] + counts["find_return"]
    return {
        "schema_version": 1,
        "generated_at": now.isoformat(),
        "summary": {"need_work": need, "find_outbound": counts["find_outbound"],
                    "find_return": counts["find_return"], "working": counts["working"],
                    "parked": counts.get("parked", 0)},
        "categories": cats,
    }


def main():
    global _dtc_down
    token = os.environ["DTC_TOKEN"]
    sa_json = os.environ["GDRIVE_SA_KEY"]
    now = datetime.now(timezone(timedelta(hours=7)))
    today = thai_today(now)
    recent_dates = {today, thai_today(now - timedelta(days=1))}  # today + yesterday
    future_dates = {thai_today(now + timedelta(days=k)) for k in range(1, 15)}  # พรุ่งนี้..+14 วัน (งานลงล่วงหน้า = จองแล้ว รอออก)
    # DTC ล่ม/ค้าง → ไม่ล้มทั้งรอบ: ไฟล์น้ำมัน, GPS เจ้าที่ 2, ทะเบียน, ปฏิทิน ยังอัปเดตต่อ
    # รถ DTC ใช้ตำแหน่งล่าสุดจากรอบก่อน + ป้าย "GPS ขาด (ตำแหน่งล่าสุด HH:MM)"
    try:
        vehicles, realtime = pull_dtc(token)
        dtc_ok = True
    except Exception as e:
        _dtc_down = True
        dtc_ok = False
        vehicles, realtime = [], []
        print(f"::warning title=DTC down::DTC ไม่ตอบ ({e!r:.150}) — ใช้ตำแหน่งล่าสุดจากรอบก่อน")
    svc = drive_service(sa_json)
    # ไฟล์น้ำมันดึง/อ่านไม่ได้ (เช่น Google ตอบ 500, หมดเวลา) → ใช้งานจากรอบก่อน ไม่ล้มทั้งรอบ
    # (เดิมล้มครบ 4 ครั้ง → อีเมล "All jobs have failed" + ข้อมูลรถหยุดอัปเดต)
    fuel_ok = True
    try:
        fuel = parse_fuel(download_fuel(svc))
    except Exception as e:
        fuel_ok, fuel = False, None
        print(f"::warning title=ไฟล์น้ำมันดึงไม่ได้::{e!r:.150} — ใช้งานในไฟล์จากรอบก่อนแทน")
    pois = fetch_pois(token)
    roster, drivers = fetch_master(svc)      # รถ+คนขับจากไฟล์แม่แบบ (แก้ไฟล์ = อัปเดตเอง)
    manual_groups = load_manual_groups()     # กลุ่มที่ตั้งจากแอป (truck-groups.json)
    gps2 = fetch_gps2(svc, now)              # รถ GPS เจ้าที่ 2 (webhook -> Drive)
    # รอบก่อน (ไฟล์เดิมใน repo): ตำแหน่งเดิมไว้ดูทิศการเคลื่อนที่จริง + ใช้แทนตอน DTC ล่ม
    prev_doc = {}
    try:
        with open("fleet-status.json", encoding="utf-8") as f:
            prev_doc = json.load(f)
    except Exception:
        pass
    prev_pos = {t["number"]: (t["lat"], t["lon"]) for t in _iter_trucks(prev_doc)
                if t.get("lat") and t.get("lon")}
    prev_trips = {t["number"]: t["trip"] for t in _iter_trucks(prev_doc) if t.get("trip")}
    master_ok = roster is not None
    if not master_ok:
        # ไฟล์แม่แบบดึงไม่ได้ (Drive 500 ฯลฯ) → รถ+คนขับจากรอบก่อน (เดิมตกไปรายการในโค้ดที่เก่าหลายเดือน:
        # รถหาย คนขับผิด และการย้ายฝั่งเองของคันที่หายถูกลบทิ้งถาวร)
        _prev = [t for t in _iter_trucks(prev_doc) if t.get("number")]
        if _prev:
            roster = [t["number"] for t in _prev]
            drivers = {t["number"]: t["driver"] for t in _prev if t.get("driver")}
            print(f"WARN: master file unavailable -> {len(roster)} trucks/drivers from previous run")
    history = load_route_history(now)        # ตั้งความจำเที่ยวที่รอบก่อนยังไม่มี
    if not dtc_ok:
        realtime = stale_realtime(prev_doc)
    if not pois:                             # ดึงสถานีจาก DTC ไม่ได้ → สถานีที่รถเคยอยู่ในรอบก่อน
        pois = stale_pois(prev_doc)
        print(f"WARN: DTC POIs unavailable -> {len(pois)} stations from previous run")
    if fuel is None:                         # ไฟล์น้ำมันดึงไม่ได้ → งานของแต่ละคันจากรอบก่อน
        fuel = prev_fuel(prev_doc)
        print(f"WARN: fuel file unavailable -> {len(fuel)} jobs from previous run")
    unknown = set()
    trucks = classify(vehicles, realtime, fuel, recent_dates, unknown, pois,
                      roster, drivers, gps2, prev_pos, future_dates, manual_groups,
                      prev_trips, history, now=now,
                      prev_status={t["number"]: {"job_key": t.get("job_key"), "category": t.get("category"),
                                                 "reason": t.get("reason")}
                                   for t in _iter_trucks(prev_doc) if t.get("number")})
    # ย้ายฝั่งเองจากแอป (กระดิ่ง) → ทับผลจัดหมวดจนกว่ารถวิ่ง/ลงงานใหม่/ครบ 24 ชม.
    try:
        sides = load_side_overrides()
        if sides:
            kept, side_log = apply_side_overrides(trucks, sides, now)
            if not master_ok:                # รายชื่อรถรอบนี้ไม่ใช่ของจริง → อย่าทิ้งการย้ายของคันที่ไม่เห็น
                kept = {**{k: v for k, v in sides.items() if k not in {t["number"] for t in trucks}}, **kept}
            print("side-overrides:", "; ".join(side_log))
            if kept != sides:
                save_side_overrides(kept)
    except Exception as e:
        print("WARN: side overrides failed ->", repr(e))
    # ตัวจับผิด: ฝั่งเปลี่ยนทั้งที่รถไม่ขยับ + งาน/คนขับเดิม → เตือนใน log Actions + เก็บ flip-alerts.jsonl
    try:
        alerts = detect_flips(prev_doc, trucks, now)
        for a in alerts:
            print(f"::warning title=สถานะเปลี่ยนทั้งที่รถไม่ขยับ::{a['n']} {a['from']} → {a['to']}"
                  f" ({a['loc']}) | {a['to_reason'][:90]}")
        if alerts:
            with open("flip-alerts.jsonl", "a", encoding="utf-8") as f:
                for a in alerts:
                    f.write(json.dumps(a, ensure_ascii=False) + "\n")
        print(f"flip-alerts: +{len(alerts)}")
    except Exception as e:
        print("WARN: flip detector failed ->", repr(e))
    # สะสมประวัติ GPS2 (ไว้ทำกราฟน้ำมันรายเที่ยวของรถเจ้าที่ 2)
    try:
        if gps2:
            # เจ้าที่ 2 ส่งทุก ~30 นาที แต่เรารันทุก 15 → ตำแหน่งเดิมซ้ำ (เวลาเดียวกับรอบก่อน) ไม่ต้องเขียนซ้ำ
            prev_t = {t["number"]: t.get("updated") for t in _iter_trucks(prev_doc)}
            with open("gps2-history.jsonl", "a", encoding="utf-8") as f:
                for num, r in gps2.items():
                    if r.get("time") and prev_t.get(num) == r.get("time"):
                        continue
                    f.write(json.dumps({"num": num, "time": r.get("time"),
                                        "lat": r.get("lat"), "lon": r.get("lon"),
                                        "speed": r.get("gps_speed"),
                                        "fuel": r.get("_fuel")},
                                       ensure_ascii=False) + "\n")
    except Exception as e:
        print("WARN: gps2 history append failed ->", repr(e))
    # เฟส 1 (สถิติเส้นทาง): สะสมจุด GPS ติดป้าย "เส้นทาง" ของรถที่กำลังวิ่งงาน
    # -> route-track.jsonl : ไว้สร้าง "เส้นปกติต่อคู่" ในเฟส 2 (ตรวจรถไม่ใช้เส้นปกติ).
    # เก็บเฉพาะ working + เคลื่อนที่ (กันจุดซ้ำตอนจอด). พังก็ไม่ล้มรอบหลัก.
    try:
        recs = []
        for t in trucks:
            jk = t.get("job_key")
            if not jk:
                continue
            route = jk.split("|", 1)[0].strip()
            la, lo = t.get("lat"), t.get("lon")
            if not route or not la or not lo:
                continue
            if t.get("category") != "working":
                continue
            if t.get("stale"):
                continue  # GPS ค้าง/เก่า → ตำแหน่งซ้ำเดิม ไม่เก็บ (กันเส้นปกติเพี้ยน)
            sp = t.get("speed")
            if sp is not None and sp <= 0:
                continue
            recs.append({"t": t.get("updated"), "n": t.get("number"), "r": route,
                         "la": round(la, 5), "lo": round(lo, 5), "sp": sp})
        if recs:
            with open("route-track.jsonl", "a", encoding="utf-8") as f:
                for rec in recs:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"route-track: +{len(recs)} pts")
    except Exception as e:
        print("WARN: route-track append failed ->", repr(e))
    doc = build_doc(trucks, now)
    # สถานะ GPS DTC รอบนี้ · dtc_last_ok = รอบล่าสุดที่ DTC ตอบ (แอปรุ่นหน้าใช้ขึ้นแถบเตือนได้)
    doc["dtc_ok"] = dtc_ok
    doc["master_ok"] = master_ok             # false = ไฟล์แม่แบบรถ/คนขับดึงไม่ได้ (ใช้ของรอบก่อน)
    doc["fuel_ok"] = fuel_ok                 # false = ไฟล์น้ำมันดึงไม่ได้รอบนี้ (งานใช้ของรอบก่อน)
    try:                                     # เตือนตัวจับผิด 24 ชม. → กระดิ่งในแอป
        doc["flip_alerts"] = recent_flip_alerts(now)
    except Exception as e:
        print("WARN: flip_alerts for app failed ->", repr(e))
        doc["flip_alerts"] = []
    doc["dtc_last_ok"] = (now.isoformat() if dtc_ok
                          else prev_doc.get("dtc_last_ok") or prev_doc.get("generated_at"))
    with open("fleet-status.json", "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    # เส้นทางที่วิ่งวันนี้ (สำหรับหน้าแผนที่) — พังก็ไม่ล้มรอบหลัก
    try:
        fleet_nums = sorted((set(roster) if roster else set(GROUP_OF)) - EXCLUDE)
        prev_tr = prev_tracks_today(now)
        if dtc_ok and dtc_available():
            tr = build_tracks(token, vehicles, fleet_nums, now)
            failed = tr["tracks"].pop("_failed", [])
            if not dtc_available():          # DTC ล่มกลางทาง → คันที่ดึงไม่ทันใช้ของเดิม
                for k, v in prev_tr["tracks"].items():
                    tr["tracks"].setdefault(k, v)
            for k in failed:                 # ดึงคันนี้พัง (DTC ยังตอบคันอื่น) → ใช้เส้นทางวันนี้ที่มีอยู่
                if k in prev_tr["tracks"]:
                    tr["tracks"][k] = prev_tr["tracks"][k]
        else:
            tr = prev_tr                     # DTC ล่ม → คงเส้นทางวันนี้ที่มีอยู่ (ไม่ดึงใหม่)
        # รถ GPS เจ้าที่ 2: สร้างเส้นทางจากประวัติที่เราสะสมเอง (gps2-history.jsonl)
        try:
            today_str = now.strftime("%Y-%m-%d")
            g2pts = {}
            with open("gps2-history.jsonl", encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    tm = str(rec.get("time") or "")
                    if not tm.startswith(today_str):
                        continue
                    num = rec.get("num")
                    la, lo = rec.get("lat"), rec.get("lon")
                    if not (num and la and lo):
                        continue
                    fu = rec.get("fuel")
                    g2pts.setdefault(num, {})[tm] = [round(float(la), 5),
                                                     round(float(lo), 5),
                                                     tm[11:16],
                                                     int(rec.get("speed") or 0),
                                                     (int(fu) if fu is not None else None)]
            for num, bym in g2pts.items():
                # DTC ล่ม = tracks มาจากรอบก่อน → เส้นทางรถเจ้าที่ 2 ต้องทับด้วยของสด
                if num not in tr["tracks"] or not dtc_available():
                    pts = [bym[k] for k in sorted(bym)]
                    if pts:
                        tr["tracks"][num] = downsample(pts)
        except FileNotFoundError:
            pass
        with open("tracks.json", "w", encoding="utf-8") as f:
            json.dump(tr, f, ensure_ascii=False, separators=(",", ":"))
        print(f"tracks: {len(tr['tracks'])} trucks")
    except Exception as e:
        print("WARN: build_tracks failed ->", repr(e))
    # --- งานจากปฏิทิน -> assign-jobs.json (อ่าน 2 รอบ/วัน เช้า/ค่ำ หรือรอบกดปุ่ม) ---
    _manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if _manual or (now.hour in CAL_JOB_HOURS and now.minute < 15):
        try:
            jobs = fetch_calendar_jobs(sa_json, now)
            with open("assign-jobs.json", "w", encoding="utf-8") as f:
                json.dump({"generated_at": now.isoformat(), "jobs": jobs},
                          f, ensure_ascii=False, indent=1)
            print(f"assign-jobs: {len(jobs)} jobs (calendar, manual={_manual})")
        except Exception as e:
            print("WARN: assign-jobs (calendar) failed ->", repr(e))
    else:
        print("assign-jobs: skip (นอกรอบอ่านปฏิทิน 07/21 น.)")
    n_eta = sum(1 for t in trucks if t.get("eta_hours"))
    n_st = sum(1 for t in trucks if t.get("at_station"))
    src = f"master-file({len(roster)})" if roster else "code-fallback"
    print(f"today={today} dtc_ok={dtc_ok} recent={sorted(recent_dates)} vehicles={len(vehicles)} "
          f"realtime={len(realtime)} trucks={len(trucks)} roster={src} pois={len(pois)} "
          f"at_station={n_st} eta={n_eta} summary={doc['summary']}")
    if unknown:
        print("UNKNOWN places (fell back to zone logic):", ", ".join(sorted(unknown)))


if __name__ == "__main__":
    main()
