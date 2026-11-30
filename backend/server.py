from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request, UploadFile, File, Form
from starlette.middleware.cors import CORSMiddleware
from starlette.staticfiles import StaticFiles
from starlette.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, ValidationError
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from typing import Literal, Optional
from pathlib import Path
from datetime import datetime, timezone, timedelta, time as datetime_time
from zoneinfo import ZoneInfo
import os
import uuid
import re
import jwt
import bcrypt
import logging
import math
import requests
from io import BytesIO
from marketing_profile import MarketingProfilePatch, MarketingRegistrationProfile, profile_update, profile_values
from payroll_tax import PTKP_TER_CATEGORY, monthly_ter
from ktp_images import normalize_ktp_image

ROOT_DIR = Path(__file__).parent
UPLOAD_DIR = ROOT_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
PRIVATE_KTP_DIR = ROOT_DIR / "uploads-private" / "ktp"

MAX_PHOTO_SIZE = 5 * 1024 * 1024
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/jpg", "image/webp"}
JAKARTA_TZ = ZoneInfo("Asia/Jakarta")
DAY_NAMES_ID = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
BASE_SALARY = 4_000_000
WORKING_DAYS = 26

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url, tz_aware=True)
db = client[os.environ["DB_NAME"]]

app = FastAPI()
api_router = APIRouter(prefix="/api")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

JWT_ALGORITHM = "HS256"


def get_jwt_secret() -> str:
    return os.environ["JWT_SECRET"]


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


def create_access_token(user_id: str, email: str) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "exp": datetime.now(timezone.utc) + timedelta(hours=12),
        "type": "access",
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


async def get_current_admin(request: Request) -> dict:
    auth_header = request.headers.get("Authorization", "")
    token = auth_header[7:] if auth_header.startswith("Bearer ") else None
    if not token:
        raise HTTPException(status_code=401, detail="Tidak terautentikasi")
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "access":
            raise HTTPException(status_code=401, detail="Token tidak valid")
        user = await db.users.find_one({"_id": ObjectId(payload["sub"])})
        if not user or user.get("role") != "admin":
            raise HTTPException(status_code=401, detail="Bukan admin")
        user["_id"] = str(user["_id"])
        user.pop("password_hash", None)
        return user
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token kedaluwarsa")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token tidak valid")


async def get_current_marketing(request: Request) -> dict:
    auth_header = request.headers.get("Authorization", "")
    token = auth_header[7:] if auth_header.startswith("Bearer ") else None
    if not token:
        raise HTTPException(status_code=401, detail="Tidak terautentikasi")
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "marketing_access":
            raise HTTPException(status_code=401, detail="Token tidak valid")
        if not ObjectId.is_valid(payload.get("sub", "")):
            raise HTTPException(status_code=401, detail="Token tidak valid")
        account = await db.marketing_accounts.find_one({"_id": ObjectId(payload["sub"]), "is_active": True})
        if not account:
            raise HTTPException(status_code=401, detail="Akun marketing tidak aktif")
        if payload.get("auth_version", 0) != account.get("auth_version", 0):
            raise HTTPException(status_code=401, detail="Sesi sudah tidak berlaku. Silakan login kembali.")
        if not ObjectId.is_valid(account.get("marketing_id", "")):
            raise HTTPException(status_code=401, detail="Akun marketing tidak valid")
        marketing = await db.marketing.find_one({"_id": ObjectId(account["marketing_id"])})
        if not marketing or (marketing.get("profile") or {}).get("is_active") is False:
            raise HTTPException(status_code=403, detail="Akun marketing tidak aktif")
        return {"account": account, "marketing": marketing}
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Token tidak valid")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token kedaluwarsa")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token tidak valid")


class LoginInput(BaseModel):
    email: str
    password: str


class MarketingLoginInput(BaseModel):
    username: str
    password: str


class MarketingAccountInput(BaseModel):
    username: str
    password: str


class MarketingAccountStatusInput(BaseModel):
    is_active: bool


class MarketingPasswordInput(BaseModel):
    password: str


class MarketingPasswordChangeInput(BaseModel):
    current_password: str
    new_password: str


class AttendanceCorrectionInput(BaseModel):
    attendance_id: str
    corrected_date: Optional[str] = None
    reason: str


class AttendanceCorrectionReviewInput(BaseModel):
    decision: Literal["approve", "reject"]
    review_note: Optional[str] = None


class MarketingInput(BaseModel):
    name: str


class SalaryAdjustmentInput(BaseModel):
    name: str
    month: str
    amount: int
    note: Optional[str] = None
    kind: Literal["other", "cash_advance", "absence_note"] = "other"


MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def serialize_attendance(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "date": doc["date"],
        "day_name": doc["day_name"],
        "photo_url": doc.get("photo_url"),
        "location": doc.get("location"),
        "created_at": doc.get("created_at"),
    }


def serialize_marketing(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "created_at": doc.get("created_at"),
    }


def serialize_marketing_profile(doc: dict) -> dict:
    ktp = doc.get("ktp_photo")
    return {
        **serialize_marketing(doc),
        "code": f"MKT-{str(doc['_id']).upper()}",
        "profile": profile_values(doc),
        "inventory_history": doc.get("inventory_history", []),
        "ktp_photo": {
            "url": f"/api/marketing/{doc['_id']}/ktp",
            "uploaded_at": ktp.get("uploaded_at"),
        } if ktp else None,
    }


def serialize_salary_adjustment(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "month": doc["month"],
        "amount": doc["amount"],
        "note": doc.get("note", ""),
        "kind": doc.get("kind", "other"),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


def salary_adjustment_snapshot(doc: Optional[dict]) -> Optional[dict]:
    if not doc:
        return None
    return {
        "name": doc["name"],
        "month": doc["month"],
        "amount": int(doc["amount"]),
        "note": doc.get("note", ""),
        "kind": doc.get("kind", "other"),
    }


def serialize_salary_adjustment_audit(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "adjustment_id": doc["adjustment_id"],
        "name": doc["name"],
        "month": doc["month"],
        "action": doc["action"],
        "actor_email": doc["actor_email"],
        "created_at": doc["created_at"],
        "before": doc.get("before"),
        "after": doc.get("after"),
    }


async def record_salary_adjustment_audit(
    adjustment_id: str,
    action: str,
    before: Optional[dict],
    after: Optional[dict],
    admin: dict,
):
    snapshot = after or before
    await db.salary_adjustment_audit.insert_one({
        "adjustment_id": adjustment_id,
        "name": snapshot["name"],
        "name_lower": snapshot["name"].lower(),
        "month": snapshot["month"],
        "action": action,
        "actor_email": admin.get("email", "Admin"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "before": before,
        "after": after,
    })


def today_jakarta():
    return datetime.now(JAKARTA_TZ).date()


def attendance_window_status(now: Optional[datetime] = None) -> dict:
    current = now or datetime.now(JAKARTA_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=JAKARTA_TZ)
    else:
        current = current.astimezone(JAKARTA_TZ)
    is_holiday = current.weekday() == 6
    cutoff_passed = current.time().replace(tzinfo=None) >= datetime_time(20, 0)
    can_submit = not is_holiday and not cutoff_passed
    return {
        "date": current.date().isoformat(),
        "day_name": DAY_NAMES_ID[current.weekday()],
        "status": "holiday" if is_holiday else "open" if can_submit else "closed",
        "is_holiday": is_holiday,
        "cutoff_passed": cutoff_passed,
        "can_submit": can_submit,
        "cutoff": "20:00",
        "server_time": current.isoformat(),
    }


def reject_sunday_attendance(date_value):
    if date_value.weekday() == 6:
        raise HTTPException(status_code=400, detail="Hari Minggu adalah hari libur. Absensi tidak dapat dicatat pada hari Minggu.")


async def find_marketing_by_name(name: str) -> Optional[dict]:
    return await db.marketing.find_one({"name_lower": name.strip().lower()})


async def require_registered_marketing(name: str) -> dict:
    marketing = await find_marketing_by_name(name)
    if not marketing:
        raise HTTPException(status_code=404, detail="Nama marketing tidak terdaftar")
    return marketing


def parse_location(latitude: str, longitude: str, accuracy: Optional[str]) -> dict:
    try:
        lat = float(latitude)
        lng = float(longitude)
        acc = float(accuracy) if accuracy not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Lokasi GPS tidak valid")
    if not math.isfinite(lat) or not math.isfinite(lng) or lat < -90 or lat > 90 or lng < -180 or lng > 180:
        raise HTTPException(status_code=400, detail="Koordinat GPS tidak valid")
    if acc is not None and (not math.isfinite(acc) or acc < 0):
        raise HTTPException(status_code=400, detail="Nilai akurasi GPS tidak valid")
    if acc is not None and acc > 150:
        raise HTTPException(status_code=400, detail=f"Akurasi lokasi ±{round(acc)} m masih terlalu rendah (maksimal 150 m). Aktifkan Lokasi presisi untuk situs ini dan coba lagi.")
    return {"latitude": lat, "longitude": lng, "accuracy": acc}


def reverse_geocode(lat: float, lng: float) -> str:
    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"format": "jsonv2", "lat": lat, "lon": lng, "zoom": 18, "addressdetails": 1},
            headers={"User-Agent": "AbsensiP24/1.0"},
            timeout=4,
        )
        if response.ok:
            data = response.json()
            return (data.get("display_name") or "").strip()
    except Exception:
        return ""
    return ""


def load_watermark_font(size: int):
    from PIL import ImageFont

    for font_path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ):
        try:
            return ImageFont.truetype(font_path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def wrap_text(draw, text: str, font, max_width: int) -> list[str]:
    words = text.split()
    lines = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= max_width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def add_photo_watermark(content: bytes, metadata: Optional[dict]) -> bytes:
    if not metadata:
        return content
    from PIL import Image, ImageDraw, ImageOps

    image = Image.open(BytesIO(content))
    image = ImageOps.exif_transpose(image).convert("RGB")
    draw = ImageDraw.Draw(image, "RGBA")
    width, height = image.size
    font_size = max(18, width // 34)
    font = load_watermark_font(font_size)
    small_font = load_watermark_font(max(15, width // 42))
    padding = max(18, width // 45)
    line_gap = max(6, width // 180)
    max_text_width = width - padding * 2

    lines = []
    lines.append(f"Waktu server: {metadata['captured_at_label']}")
    lines.append(f"GPS: {metadata['latitude']:.6f}, {metadata['longitude']:.6f}")
    if metadata.get("accuracy") is not None:
        lines.append(f"Akurasi: ±{metadata['accuracy']:.0f} meter")
    if metadata.get("address"):
        address_lines = wrap_text(draw, f"Lokasi: {metadata['address']}", small_font, max_text_width)
        lines.extend(address_lines[:3])

    line_heights = []
    for index, line in enumerate(lines):
        current_font = font if index < 3 else small_font
        bbox = draw.textbbox((0, 0), line, font=current_font)
        line_heights.append(bbox[3] - bbox[1])
    box_height = padding * 2 + sum(line_heights) + line_gap * (len(lines) - 1)
    y0 = max(0, height - box_height)
    draw.rectangle([(0, y0), (width, height)], fill=(0, 0, 0, 172))

    y = y0 + padding
    for index, line in enumerate(lines):
        current_font = font if index < 3 else small_font
        draw.text((padding, y), line, font=current_font, fill=(255, 255, 255, 255))
        y += line_heights[index] + line_gap

    output = BytesIO()
    image.save(output, format="JPEG", quality=88, optimize=True)
    return output.getvalue()


async def save_photo(photo: UploadFile, metadata: Optional[dict] = None) -> str:
    if photo.content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="File harus berupa gambar (JPG/PNG/WebP)")
    content = await photo.read()
    if len(content) > MAX_PHOTO_SIZE:
        raise HTTPException(status_code=400, detail="Ukuran foto maksimal 5MB")
    try:
        content = add_photo_watermark(content, metadata)
    except Exception:
        raise HTTPException(status_code=400, detail="Foto tidak bisa diproses")
    if len(content) > MAX_PHOTO_SIZE:
        raise HTTPException(status_code=400, detail="Ukuran foto setelah diberi lokasi melebihi 5MB")
    filename = f"{uuid.uuid4()}.jpg"
    (UPLOAD_DIR / filename).write_bytes(content)
    return f"/api/uploads/{filename}"


@api_router.get("/")
async def root():
    return {"message": "API Absensi Karyawan"}


@api_router.post("/auth/login")
async def login(input: LoginInput, request: Request):
    email = input.email.lower().strip()
    identifier = email
    attempt = await db.login_attempts.find_one({"identifier": identifier})
    if attempt and attempt.get("count", 0) >= 5:
        locked_until = attempt.get("locked_until")
        if locked_until and datetime.now(timezone.utc) < locked_until:
            raise HTTPException(status_code=429, detail="Terlalu banyak percobaan. Coba lagi dalam 15 menit.")

    user = await db.users.find_one({"email": email})
    if not user or not verify_password(input.password, user["password_hash"]):
        await db.login_attempts.update_one(
            {"identifier": identifier},
            {
                "$inc": {"count": 1},
                "$set": {"locked_until": datetime.now(timezone.utc) + timedelta(minutes=15)},
            },
            upsert=True,
        )
        raise HTTPException(status_code=401, detail="Email atau password salah")

    await db.login_attempts.delete_one({"identifier": identifier})
    token = create_access_token(str(user["_id"]), email)
    return {"access_token": token, "email": email, "name": user.get("name", "Admin")}


@api_router.get("/auth/me")
async def me(admin=Depends(get_current_admin)):
    return admin


def serialize_marketing_account(account: Optional[dict]) -> Optional[dict]:
    if not account:
        return None
    return {
        "username": account["username"],
        "is_active": account.get("is_active", True),
        "created_at": account.get("created_at"),
        "updated_at": account.get("updated_at"),
    }


@api_router.post("/marketing/auth/login")
async def marketing_login(input: MarketingLoginInput):
    username = input.username.strip().lower()
    identifier = f"marketing:{username}"
    attempt = await db.login_attempts.find_one({"identifier": identifier})
    if attempt and attempt.get("count", 0) >= 5:
        locked_until = attempt.get("locked_until")
        if locked_until and datetime.now(timezone.utc) < locked_until:
            raise HTTPException(status_code=429, detail="Terlalu banyak percobaan. Coba lagi dalam 15 menit.")

    account = await db.marketing_accounts.find_one({"username": username, "is_active": True})
    password_hash = account.get("password_hash") if account else None
    password_valid = len(input.password.encode("utf-8")) <= 72 and bool(password_hash) and verify_password(input.password, password_hash)
    if not account or not password_valid:
        await db.login_attempts.update_one(
            {"identifier": identifier},
            {"$inc": {"count": 1}, "$set": {"locked_until": datetime.now(timezone.utc) + timedelta(minutes=15)}},
            upsert=True,
        )
        raise HTTPException(status_code=401, detail="Username atau password salah")

    marketing = await db.marketing.find_one({"_id": ObjectId(account["marketing_id"])})
    if not marketing or (marketing.get("profile") or {}).get("is_active") is False:
        raise HTTPException(status_code=403, detail="Akun marketing tidak aktif")
    await db.login_attempts.delete_one({"identifier": identifier})
    token = jwt.encode(
        {"sub": str(account["_id"]), "role": "marketing", "auth_version": account.get("auth_version", 0), "exp": datetime.now(timezone.utc) + timedelta(hours=12), "type": "marketing_access"},
        get_jwt_secret(), algorithm=JWT_ALGORITHM,
    )
    return {"access_token": token, "username": username, "name": marketing["name"]}


@api_router.get("/marketing/auth/me")
async def marketing_me(current=Depends(get_current_marketing)):
    account, marketing = current["account"], current["marketing"]
    return {"username": account["username"], "name": marketing["name"]}


@api_router.get("/marketing/me/performance")
async def marketing_performance(month: Optional[str] = None, current=Depends(get_current_marketing)):
    marketing = current["marketing"]
    if month and (not MONTH_RE.fullmatch(month) or not 1 <= int(month[5:]) <= 12):
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
    query = {"$or": [
        {"marketing_id": str(marketing["_id"])},
        {"marketing_id": {"$exists": False}, "name_lower": marketing["name_lower"]},
    ]}
    if month:
        query["date"] = {"$regex": f"^{month}-"}
    entries = await db.attendance.find(query).sort("date", -1).to_list(1000)
    return {
        "name": marketing["name"],
        "month": month,
        "attendance_days": len(entries),
        "attendance": [{
            "id": str(doc["_id"]),
            "date": doc["date"],
            "day_name": doc.get("day_name", ""),
            "photo_url": doc.get("photo_url"),
        } for doc in entries],
    }


def serialize_attendance_correction(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "marketing_id": doc["marketing_id"],
        "marketing_name": doc["marketing_name"],
        "attendance_id": doc["attendance_id"],
        "original_date": doc["original_date"],
        "corrected_date": doc.get("corrected_date"),
        "reason": doc["reason"],
        "status": doc["status"],
        "created_at": doc["created_at"],
        "reviewed_at": doc.get("reviewed_at"),
        "reviewed_by": doc.get("reviewed_by"),
        "review_note": doc.get("review_note", ""),
    }


@api_router.put("/marketing/me/password")
async def change_marketing_password(input: MarketingPasswordChangeInput, current=Depends(get_current_marketing)):
    account = current["account"]
    if len(input.current_password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password saat ini tidak sesuai")
    if not verify_password(input.current_password, account["password_hash"]):
        raise HTTPException(status_code=400, detail="Password saat ini tidak sesuai")
    if len(input.new_password) < 10 or len(input.new_password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password baru harus 10-72 byte")
    result = await db.marketing_accounts.update_one(
        {"_id": account["_id"], "auth_version": account.get("auth_version", 0)},
        {"$set": {"password_hash": hash_password(input.new_password), "updated_at": datetime.now(timezone.utc).isoformat()}, "$inc": {"auth_version": 1}},
    )
    if not result.matched_count:
        raise HTTPException(status_code=409, detail="Akun berubah. Login ulang sebelum mengubah password.")
    return {"message": "Password berhasil diperbarui. Silakan login kembali."}


@api_router.get("/marketing/me/correction-requests")
async def list_my_attendance_corrections(month: Optional[str] = None, current=Depends(get_current_marketing)):
    if month and (not MONTH_RE.fullmatch(month) or not 1 <= int(month[5:]) <= 12):
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
    query = {"marketing_id": str(current["marketing"]["_id"])}
    if month:
        query["original_date"] = {"$regex": f"^{month}-"}
    docs = await db.attendance_correction_requests.find(query).sort("created_at", -1).to_list(500)
    return [serialize_attendance_correction(doc) for doc in docs]


@api_router.get("/marketing/me/salary-slip")
async def get_my_salary_slip(month: str, current=Depends(get_current_marketing)):
    if not MONTH_RE.fullmatch(month) or not 1 <= int(month[5:]) <= 12:
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
    return await build_salary_slip(current["marketing"], month)


@api_router.post("/marketing/me/correction-requests", status_code=201)
async def create_attendance_correction(input: AttendanceCorrectionInput, current=Depends(get_current_marketing)):
    marketing = current["marketing"]
    reason = input.reason.strip()
    if len(reason) < 10 or len(reason) > 1000:
        raise HTTPException(status_code=400, detail="Alasan harus berisi 10-1000 karakter")
    if not ObjectId.is_valid(input.attendance_id):
        raise HTTPException(status_code=400, detail="ID absensi tidak valid")
    corrected_date = (input.corrected_date or "").strip() or None
    if corrected_date:
        try:
            parsed_date = datetime.strptime(corrected_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Format tanggal koreksi tidak valid")
        if parsed_date.isoformat() != corrected_date:
            raise HTTPException(status_code=400, detail="Format tanggal koreksi tidak valid")
        if parsed_date > today_jakarta():
            raise HTTPException(status_code=400, detail="Tanggal koreksi tidak boleh di masa depan")
        reject_sunday_attendance(parsed_date)

    attendance_id = ObjectId(input.attendance_id)
    attendance = await db.attendance.find_one({
        "_id": attendance_id,
        "$or": [
            {"marketing_id": str(marketing["_id"])},
            {"marketing_id": {"$exists": False}, "name_lower": marketing["name_lower"]},
        ],
    })
    if not attendance:
        raise HTTPException(status_code=404, detail="Data absensi tidak ditemukan pada akun ini")
    if corrected_date == attendance["date"]:
        raise HTTPException(status_code=400, detail="Tanggal baru sama dengan tanggal absensi saat ini")
    if await db.attendance_correction_requests.find_one({"attendance_id": str(attendance_id), "status": {"$in": ["pending", "reviewing"]}}):
        raise HTTPException(status_code=409, detail="Pengajuan untuk data absensi ini masih menunggu admin")

    doc = {
        "marketing_id": str(marketing["_id"]),
        "marketing_name": marketing["name"],
        "attendance_id": str(attendance_id),
        "original_date": attendance["date"],
        "corrected_date": corrected_date,
        "reason": reason,
        "status": "pending",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        result = await db.attendance_correction_requests.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Pengajuan untuk data absensi ini masih menunggu admin")
    doc["_id"] = result.inserted_id
    return serialize_attendance_correction(doc)


@api_router.get("/attendance-correction-requests")
async def list_attendance_corrections(status: str = "pending", admin=Depends(get_current_admin)):
    if status not in {"pending", "approved", "rejected", "all"}:
        raise HTTPException(status_code=400, detail="Status pengajuan tidak valid")
    query = {} if status == "all" else {"status": status}
    docs = await db.attendance_correction_requests.find(query).sort("created_at", -1).to_list(1000)
    return [serialize_attendance_correction(doc) for doc in docs]


@api_router.patch("/attendance-correction-requests/{request_id}")
async def review_attendance_correction(request_id: str, input: AttendanceCorrectionReviewInput, admin=Depends(get_current_admin)):
    if not ObjectId.is_valid(request_id):
        raise HTTPException(status_code=400, detail="ID pengajuan tidak valid")
    oid = ObjectId(request_id)
    correction = await db.attendance_correction_requests.find_one({"_id": oid, "status": "pending"})
    if not correction:
        raise HTTPException(status_code=404, detail="Pengajuan tidak ditemukan atau sudah ditinjau")

    attendance = None
    attendance_id = None
    if input.decision == "approve" and correction.get("corrected_date"):
        corrected_date = datetime.strptime(correction["corrected_date"], "%Y-%m-%d").date()
        reject_sunday_attendance(corrected_date)
        attendance_id = ObjectId(correction["attendance_id"])
        marketing_id = correction["marketing_id"]
        marketing = await db.marketing.find_one({"_id": ObjectId(marketing_id)})
        if not marketing:
            raise HTTPException(status_code=404, detail="Data marketing terkait tidak ditemukan")
        attendance = await db.attendance.find_one({
            "_id": attendance_id,
            "date": correction["original_date"],
            "$or": [
                {"marketing_id": marketing_id},
                {"marketing_id": {"$exists": False}, "name_lower": marketing["name_lower"]},
            ],
        })
        if not attendance:
            raise HTTPException(status_code=409, detail="Data absensi sudah berubah. Periksa data sebelum meninjau pengajuan.")
        duplicate = await db.attendance.find_one({
            "name_lower": attendance["name_lower"],
            "date": correction["corrected_date"],
            "_id": {"$ne": attendance_id},
        })
        if duplicate:
            raise HTTPException(status_code=409, detail="Marketing sudah memiliki absensi pada tanggal yang diminta")
    reviewed_at = datetime.now(timezone.utc).isoformat()
    claim = await db.attendance_correction_requests.update_one(
        {"_id": oid, "status": "pending"},
        {"$set": {
            "status": "reviewing",
            "review_decision": input.decision,
            "reviewed_at": reviewed_at,
            "reviewed_by": admin.get("email", "Admin"),
            "review_note": (input.review_note or "").strip()[:1000],
        }},
    )
    if not claim.matched_count:
        raise HTTPException(status_code=409, detail="Pengajuan sudah diproses admin lain")

    if input.decision == "approve" and correction.get("corrected_date"):
        try:
            updated = await db.attendance.update_one(
                {"_id": attendance_id, "date": correction["original_date"]},
                {"$set": {"date": correction["corrected_date"], "day_name": DAY_NAMES_ID[datetime.strptime(correction["corrected_date"], "%Y-%m-%d").date().weekday()]}},
            )
            if not updated.matched_count:
                raise HTTPException(status_code=409, detail="Data absensi berubah saat pengajuan diproses")
        except (DuplicateKeyError, HTTPException) as error:
            await db.attendance_correction_requests.update_one(
                {"_id": oid, "status": "reviewing"},
                {"$set": {"status": "pending"}, "$unset": {"review_decision": "", "reviewed_at": "", "reviewed_by": "", "review_note": ""}},
            )
            if isinstance(error, DuplicateKeyError):
                raise HTTPException(status_code=409, detail="Marketing sudah memiliki absensi pada tanggal yang diminta")
            raise

    final_status = "approved" if input.decision == "approve" else "rejected"
    await db.attendance_correction_requests.update_one(
        {"_id": oid, "status": "reviewing"},
        {"$set": {"status": final_status}, "$unset": {"review_decision": ""}},
    )
    return serialize_attendance_correction(await db.attendance_correction_requests.find_one({"_id": oid}))


@api_router.get("/marketing/{marketing_id}/account")
async def get_marketing_account(marketing_id: str, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    if not await db.marketing.find_one({"_id": oid}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")
    account = await db.marketing_accounts.find_one({"marketing_id": str(oid)})
    return serialize_marketing_account(account)


@api_router.post("/marketing/{marketing_id}/account", status_code=201)
async def create_marketing_account(marketing_id: str, input: MarketingAccountInput, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    marketing = await db.marketing.find_one({"_id": oid})
    if not marketing:
        raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")
    username = input.username.strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", username):
        raise HTTPException(status_code=400, detail="Username harus 3-40 karakter: huruf, angka, titik, garis bawah, atau tanda hubung")
    if len(input.password) < 10 or len(input.password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password harus 10-72 byte")
    if await db.marketing_accounts.find_one({"marketing_id": str(oid)}):
        raise HTTPException(status_code=409, detail="Akun marketing ini sudah dibuat")
    account = {
        "marketing_id": str(oid), "username": username, "password_hash": hash_password(input.password),
        "is_active": True, "auth_version": 0, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        result = await db.marketing_accounts.insert_one(account)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Username sudah digunakan atau akun sudah dibuat")
    account["_id"] = result.inserted_id
    return serialize_marketing_account(account)


@api_router.put("/marketing/{marketing_id}/account/password")
async def reset_marketing_password(marketing_id: str, input: MarketingPasswordInput, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    if len(input.password) < 10 or len(input.password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password harus 10-72 byte")
    result = await db.marketing_accounts.update_one(
        {"marketing_id": str(oid)},
        {"$set": {"password_hash": hash_password(input.password), "updated_at": datetime.now(timezone.utc).isoformat()}, "$inc": {"auth_version": 1}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Akun marketing belum dibuat")
    return {"message": "Password akun berhasil direset"}


@api_router.patch("/marketing/{marketing_id}/account")
async def set_marketing_account_status(marketing_id: str, input: MarketingAccountStatusInput, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    result = await db.marketing_accounts.update_one(
        {"marketing_id": str(oid)},
        {"$set": {"is_active": input.is_active, "updated_at": datetime.now(timezone.utc).isoformat()}, "$inc": {"auth_version": 1}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Akun marketing belum dibuat")
    return serialize_marketing_account(await db.marketing_accounts.find_one({"marketing_id": str(oid)}))


@api_router.get("/marketing")
async def list_marketing_public(q: Optional[str] = None):
    query = {}
    if q:
        q = q.strip().lower()
        if q:
            query["name_lower"] = {"$regex": re.escape(q)}
    docs = await db.marketing.find(query).sort("name", 1).to_list(1000)
    return [serialize_marketing(d) for d in docs]


@api_router.get("/marketing/available")
async def list_available_marketing(q: Optional[str] = None):
    today = today_jakarta().isoformat()
    attended_names = await db.attendance.distinct("name_lower", {"date": today})
    query = {"name_lower": {"$nin": attended_names}, "profile.is_active": {"$ne": False}}
    if q:
        q = q.strip().lower()
        if q:
            query["name_lower"]["$regex"] = re.escape(q)
    docs = await db.marketing.find(query).sort("name", 1).to_list(1000)
    return [serialize_marketing(d) for d in docs]


@api_router.get("/attendance/status")
async def get_attendance_status():
    return attendance_window_status()


@api_router.get("/marketing/profiles")
async def list_marketing_profiles(q: Optional[str] = None, admin=Depends(get_current_admin)):
    query = {}
    if q and q.strip():
        query["name_lower"] = {"$regex": re.escape(q.strip().lower())}
    docs = await db.marketing.find(query).sort("name", 1).to_list(1000)
    return [serialize_marketing_profile(doc) for doc in docs]


@api_router.patch("/marketing/{marketing_id}/profile")
async def update_marketing_profile(
    marketing_id: str, input: MarketingProfilePatch, admin=Depends(get_current_admin)
):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    doc = await db.marketing.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")
    values = profile_update(input)
    if not values:
        return serialize_marketing_profile(doc)
    mutation = build_profile_mutation(doc, input, admin)
    await db.marketing.update_one({"_id": oid}, mutation)
    updated = await db.marketing.find_one({"_id": oid})
    return serialize_marketing_profile(updated)


def build_profile_mutation(doc: dict, input: MarketingProfilePatch, admin: dict) -> dict:
    values = profile_update(input)
    previous = profile_values(doc)["inventory"]
    inventory_changes = {
        key.rsplit(".", 1)[1]: value
        for key, value in values.items()
        if key.startswith("profile.inventory.") and previous.get(key.rsplit(".", 1)[1]) != value
    }
    now = datetime.now(timezone.utc).isoformat()
    mutation = {"$set": {**values, "profile_updated_at": now}}
    if inventory_changes:
        mutation["$push"] = {"inventory_history": {
            "at": now,
            "by": admin.get("email", "Admin"),
            "changes": inventory_changes,
            "previous": {key: previous.get(key) for key in inventory_changes},
        }}
    return mutation


@api_router.put("/marketing/{marketing_id}/ktp")
async def upload_marketing_ktp(
    marketing_id: str,
    photo: UploadFile = File(...),
    changes: str = Form("{}"),
    admin=Depends(get_current_admin),
):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    doc = await db.marketing.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")
    try:
        input = MarketingProfilePatch.model_validate_json(changes)
    except ValidationError:
        raise HTTPException(status_code=400, detail="Data profil tidak valid. Periksa kembali isian profil")
    target, metadata = await save_private_ktp(photo, admin)
    mutation = build_profile_mutation(doc, input, admin)
    mutation["$set"]["ktp_photo"] = metadata
    try:
        result = await db.marketing.update_one({"_id": oid}, mutation)
        if not result.matched_count:
            raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")
    except Exception:
        target.unlink(missing_ok=True)
        raise
    # Retain replaced files; no existing KTP is deleted by an upload.
    updated = await db.marketing.find_one({"_id": oid})
    return serialize_marketing_profile(updated)


async def save_private_ktp(photo: UploadFile, admin: dict):
    if photo.content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="Gunakan gambar KTP JPG, PNG, atau WebP")
    content = await photo.read(MAX_PHOTO_SIZE + 1)
    if len(content) > MAX_PHOTO_SIZE:
        raise HTTPException(status_code=400, detail="Ukuran foto KTP maksimal 5MB")
    try:
        normalized = await run_in_threadpool(normalize_ktp_image, content)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    PRIVATE_KTP_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.jpg"
    target = PRIVATE_KTP_DIR / filename
    with target.open("xb") as output:
        output.write(normalized)
    metadata = {
        "filename": filename,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
        "uploaded_by": admin.get("email", "Admin"),
    }
    return target, metadata


@api_router.get("/marketing/{marketing_id}/ktp")
async def get_marketing_ktp(marketing_id: str, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    doc = await db.marketing.find_one({"_id": oid})
    photo = doc.get("ktp_photo") if doc else None
    filename = photo.get("filename", "") if photo else ""
    if not re.fullmatch(r"[a-f0-9]{32}\.jpg", filename):
        raise HTTPException(status_code=404, detail="Foto KTP belum tersedia")
    path = PRIVATE_KTP_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Foto KTP belum tersedia")
    return FileResponse(path, media_type="image/jpeg", headers={
        "Cache-Control": "no-store, private",
        "X-Content-Type-Options": "nosniff",
    })


@api_router.post("/marketing", status_code=201)
async def create_marketing(
    name: str = Form(...),
    profile: str = Form(...),
    photo: UploadFile = File(...),
    admin=Depends(get_current_admin),
):
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama marketing wajib diisi")
    if len(name) > 150:
        raise HTTPException(status_code=400, detail="Nama marketing maksimal 150 karakter")
    try:
        details = MarketingRegistrationProfile.model_validate_json(profile)
    except ValidationError as error:
        messages = "; ".join(issue["msg"] for issue in error.errors(include_url=False))
        raise HTTPException(status_code=400, detail=f"Profil belum lengkap atau tidak valid: {messages}")
    existing = await find_marketing_by_name(name)
    if existing:
        raise HTTPException(status_code=409, detail="Nama marketing sudah ada")
    target, metadata = await save_private_ktp(photo, admin)
    doc = {
        "name": name,
        "name_lower": name.lower(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "profile": details.model_dump(),
        "ktp_photo": metadata,
    }
    # Record the initial handover against an empty inventory, not its saved copy.
    initial_inventory = build_profile_mutation({}, details, admin).get("$push")
    if initial_inventory:
        doc["inventory_history"] = [initial_inventory["inventory_history"]]
    try:
        result = await db.marketing.insert_one(doc)
    except DuplicateKeyError:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=409, detail="Nama marketing sudah ada")
    except Exception:
        target.unlink(missing_ok=True)
        raise
    doc["_id"] = result.inserted_id
    return serialize_marketing_profile(doc)


@api_router.put("/marketing/{marketing_id}")
async def update_marketing(marketing_id: str, input: MarketingInput, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    name = input.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama marketing wajib diisi")
    doc = await db.marketing.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")
    duplicate = await db.marketing.find_one({"name_lower": name.lower(), "_id": {"$ne": oid}})
    if duplicate:
        raise HTTPException(status_code=409, detail="Nama marketing sudah ada")
    await db.marketing.update_one({"_id": oid}, {"$set": {"name": name, "name_lower": name.lower()}})
    doc.update({"name": name, "name_lower": name.lower()})
    return serialize_marketing(doc)


@api_router.delete("/marketing/{marketing_id}")
async def delete_marketing(marketing_id: str, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    result = await db.marketing.delete_one({"_id": oid})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")
    return {"message": "Data marketing berhasil dihapus"}


@api_router.post("/attendance", status_code=201)
async def submit_attendance(
    name: str = Form(...),
    photo: UploadFile = File(...),
    latitude: str = Form(...),
    longitude: str = Form(...),
    location_accuracy: Optional[str] = Form(None),
):
    window = attendance_window_status()
    if window["is_holiday"]:
        raise HTTPException(status_code=403, detail="Hari Minggu adalah hari libur. Absensi tidak dibuka.")
    if not window["can_submit"]:
        raise HTTPException(status_code=403, detail="Waktu absensi hari ini berakhir pukul 20.00 WIB.")
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama lengkap wajib diisi")
    marketing = await require_registered_marketing(name)
    if (marketing.get("profile") or {}).get("is_active") is False:
        raise HTTPException(status_code=403, detail="Marketing sudah nonaktif")
    server_now = datetime.fromisoformat(window["server_time"])
    today = server_now.date()
    date_str = today.isoformat()
    existing = await db.attendance.find_one({"name_lower": marketing["name_lower"], "date": date_str})
    if existing:
        raise HTTPException(status_code=409, detail="Anda sudah melakukan absensi hari ini")
    location = parse_location(latitude, longitude, location_accuracy)
    address = reverse_geocode(location["latitude"], location["longitude"])
    location.update(
        {
            "address": address,
            "maps_url": f"https://maps.google.com/?q={location['latitude']:.6f},{location['longitude']:.6f}",
            "captured_at": server_now.isoformat(),
            "captured_at_label": server_now.strftime("%d %B %Y %H:%M:%S WIB"),
        }
    )
    photo_url = await save_photo(photo, location)
    doc = {
        "marketing_id": str(marketing["_id"]),
        "name": marketing["name"],
        "name_lower": marketing["name_lower"],
        "date": date_str,
        "day_name": DAY_NAMES_ID[today.weekday()],
        "photo_url": photo_url,
        "location": location,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        result = await db.attendance.insert_one(doc)
    except DuplicateKeyError:
        try:
            (UPLOAD_DIR / Path(photo_url).name).unlink(missing_ok=True)
        except OSError:
            logger.warning("Unable to remove unused attendance photo after duplicate submission")
        raise HTTPException(status_code=409, detail="Anda sudah melakukan absensi hari ini")
    doc["_id"] = result.inserted_id
    return serialize_attendance(doc)


@api_router.get("/attendance")
async def list_attendance(month: Optional[str] = None, admin=Depends(get_current_admin)):
    query = {}
    if month:
        if not MONTH_RE.match(month):
            raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
        query["date"] = {"$regex": f"^{month}"}
    docs = await db.attendance.find(query).sort([("date", -1), ("created_at", -1)]).to_list(2000)
    return [serialize_attendance(d) for d in docs]


@api_router.get("/attendance/missing")
async def list_missing_attendance(admin=Depends(get_current_admin)):
    window = attendance_window_status()
    date = window["date"]
    if window["is_holiday"]:
        return {**window, "names": [], "count": 0}
    attended_names = await db.attendance.distinct("name_lower", {"date": date})
    docs = await db.marketing.find(
        {
            "name_lower": {"$nin": attended_names},
            "profile.is_active": {"$ne": False},
        },
        {"name": 1},
    ).sort("name", 1).to_list(1000)
    return {**window, "names": [doc["name"] for doc in docs], "count": len(docs)}


@api_router.post("/attendance/manual", status_code=201)
async def add_attendance_manual(
    name: str = Form(...),
    date: str = Form(...),
    photo: Optional[UploadFile] = File(None),
    admin=Depends(get_current_admin),
):
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama lengkap wajib diisi")
    marketing = await require_registered_marketing(name)
    try:
        d = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Format tanggal tidak valid")
    if d > today_jakarta():
        raise HTTPException(status_code=400, detail="Tanggal absensi tidak boleh di masa depan")
    reject_sunday_attendance(d)
    existing = await db.attendance.find_one({"name_lower": marketing["name_lower"], "date": date})
    if existing:
        raise HTTPException(status_code=409, detail="Data absensi untuk nama dan tanggal ini sudah ada")
    photo_url = await save_photo(photo) if photo and photo.filename else None
    doc = {
        "marketing_id": str(marketing["_id"]),
        "name": marketing["name"],
        "name_lower": marketing["name_lower"],
        "date": date,
        "day_name": DAY_NAMES_ID[d.weekday()],
        "photo_url": photo_url,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    result = await db.attendance.insert_one(doc)
    doc["_id"] = result.inserted_id
    return serialize_attendance(doc)


@api_router.put("/attendance/{attendance_id}")
async def update_attendance(
    attendance_id: str,
    name: Optional[str] = Form(None),
    date: Optional[str] = Form(None),
    photo: Optional[UploadFile] = File(None),
    admin=Depends(get_current_admin),
):
    try:
        oid = ObjectId(attendance_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    doc = await db.attendance.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Data tidak ditemukan")
    update = {}
    new_name = (name or doc["name"]).strip()
    new_date = date or doc["date"]
    marketing = await require_registered_marketing(new_name)
    try:
        d = datetime.strptime(new_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Format tanggal tidak valid")
    if d > today_jakarta():
        raise HTTPException(status_code=400, detail="Tanggal absensi tidak boleh di masa depan")
    reject_sunday_attendance(d)
    dup = await db.attendance.find_one({"name_lower": marketing["name_lower"], "date": new_date, "_id": {"$ne": oid}})
    if dup:
        raise HTTPException(status_code=409, detail="Data absensi untuk nama dan tanggal ini sudah ada")
    update["name"] = marketing["name"]
    update["name_lower"] = marketing["name_lower"]
    update["marketing_id"] = str(marketing["_id"])
    update["date"] = new_date
    update["day_name"] = DAY_NAMES_ID[d.weekday()]
    if photo and photo.filename:
        update["photo_url"] = await save_photo(photo)
    await db.attendance.update_one({"_id": oid}, {"$set": update})
    doc.update(update)
    return serialize_attendance(doc)


@api_router.delete("/attendance/{attendance_id}")
async def delete_attendance(attendance_id: str, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(attendance_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    result = await db.attendance.delete_one({"_id": oid})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Data tidak ditemukan")
    return {"message": "Data absensi berhasil dihapus"}


@api_router.get("/salary-adjustments")
async def list_salary_adjustments(month: str, admin=Depends(get_current_admin)):
    if not MONTH_RE.match(month):
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
    docs = await db.salary_adjustments.find({"month": month, "is_deleted": {"$ne": True}}).sort([("name", 1), ("created_at", 1)]).to_list(5000)
    return [serialize_salary_adjustment(d) for d in docs]


@api_router.get("/salary-adjustments/audit")
async def list_salary_adjustment_audit(
    month: str,
    name: str,
    admin=Depends(get_current_admin),
):
    if not MONTH_RE.fullmatch(month) or not 1 <= int(month[5:]) <= 12:
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
    normalized_name = name.strip().lower()
    if not normalized_name:
        raise HTTPException(status_code=400, detail="Nama marketing wajib diisi")
    docs = await db.salary_adjustment_audit.find({
        "month": month,
        "name_lower": normalized_name,
    }).sort("created_at", -1).to_list(5000)
    return [serialize_salary_adjustment_audit(doc) for doc in docs]


@api_router.post("/salary-adjustments", status_code=201)
async def create_salary_adjustment(input: SalaryAdjustmentInput, admin=Depends(get_current_admin)):
    if not MONTH_RE.match(input.month):
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
    if input.kind == "absence_note" and (input.amount != 0 or not (input.note or "").strip()):
        raise HTTPException(status_code=400, detail="Keterangan tidak masuk wajib diisi dan tidak memakai nominal")
    if input.kind != "absence_note" and input.amount == 0:
        raise HTTPException(status_code=400, detail="Nominal tidak boleh 0")
    if input.kind == "cash_advance" and input.amount > 0:
        raise HTTPException(status_code=400, detail="Kasbon harus dicatat sebagai potongan")
    marketing = await require_registered_marketing(input.name)
    doc = {
        "name": marketing["name"],
        "name_lower": marketing["name_lower"],
        "month": input.month,
        "amount": int(input.amount),
        "note": (input.note or "").strip(),
        "kind": input.kind,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": None,
    }
    result = await db.salary_adjustments.insert_one(doc)
    doc["_id"] = result.inserted_id
    try:
        await record_salary_adjustment_audit(
            str(result.inserted_id), "created", None, salary_adjustment_snapshot(doc), admin
        )
    except Exception:
        await db.salary_adjustments.delete_one({"_id": result.inserted_id})
        raise
    return serialize_salary_adjustment(doc)


@api_router.put("/salary-adjustments/{adjustment_id}")
async def update_salary_adjustment(adjustment_id: str, input: SalaryAdjustmentInput, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(adjustment_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    if not MONTH_RE.match(input.month):
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
    if input.kind == "absence_note" and (input.amount != 0 or not (input.note or "").strip()):
        raise HTTPException(status_code=400, detail="Keterangan tidak masuk wajib diisi dan tidak memakai nominal")
    if input.kind != "absence_note" and input.amount == 0:
        raise HTTPException(status_code=400, detail="Nominal tidak boleh 0")
    if input.kind == "cash_advance" and input.amount > 0:
        raise HTTPException(status_code=400, detail="Kasbon harus dicatat sebagai potongan")
    doc = await db.salary_adjustments.find_one({"_id": oid, "is_deleted": {"$ne": True}})
    if not doc:
        raise HTTPException(status_code=404, detail="Penyesuaian gaji tidak ditemukan")
    marketing = await require_registered_marketing(input.name)
    update = {
        "name": marketing["name"],
        "name_lower": marketing["name_lower"],
        "month": input.month,
        "amount": int(input.amount),
        "note": (input.note or "").strip(),
        "kind": input.kind,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    result = await db.salary_adjustments.update_one({"_id": oid, "is_deleted": {"$ne": True}}, {"$set": update})
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="Penyesuaian gaji tidak ditemukan")
    updated_doc = {**doc, **update}
    try:
        await record_salary_adjustment_audit(
            str(oid), "updated", salary_adjustment_snapshot(doc), salary_adjustment_snapshot(updated_doc), admin
        )
    except Exception:
        await db.salary_adjustments.update_one(
            {"_id": oid},
            {"$set": {key: doc.get(key) for key in ("name", "name_lower", "month", "amount", "note", "kind", "updated_at")}},
        )
        raise
    return serialize_salary_adjustment(updated_doc)


@api_router.delete("/salary-adjustments/{adjustment_id}")
async def delete_salary_adjustment(adjustment_id: str, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(adjustment_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    doc = await db.salary_adjustments.find_one({"_id": oid, "is_deleted": {"$ne": True}})
    if not doc:
        raise HTTPException(status_code=404, detail="Penyesuaian gaji tidak ditemukan")
    deleted_at = datetime.now(timezone.utc).isoformat()
    result = await db.salary_adjustments.update_one(
        {"_id": oid, "is_deleted": {"$ne": True}},
        {"$set": {"is_deleted": True, "deleted_at": deleted_at}},
    )
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="Penyesuaian gaji tidak ditemukan")
    try:
        await record_salary_adjustment_audit(
            str(oid), "deleted", salary_adjustment_snapshot(doc), None, admin
        )
    except Exception:
        await db.salary_adjustments.update_one(
            {"_id": oid}, {"$unset": {"is_deleted": "", "deleted_at": ""}}
        )
        raise
    return {"message": "Penyesuaian gaji diarsipkan dan tidak lagi dihitung"}


@api_router.get("/salary-slips/{marketing_id}")
async def get_salary_slip(marketing_id: str, month: str, admin=Depends(get_current_admin)):
    try:
        oid = ObjectId(marketing_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID marketing tidak valid")
    if not MONTH_RE.fullmatch(month) or not 1 <= int(month[5:]) <= 12:
        raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")

    marketing = await db.marketing.find_one({"_id": oid})
    if not marketing:
        raise HTTPException(status_code=404, detail="Data marketing tidak ditemukan")

    return await build_salary_slip(marketing, month)


async def build_salary_slip(marketing: dict, month: str) -> dict:
    oid = marketing["_id"]

    attendance = await db.attendance.find(
        {"name_lower": marketing["name_lower"], "date": {"$regex": f"^{month}-"}}
    ).to_list(35)
    adjustments = await db.salary_adjustments.find(
        {"name_lower": marketing["name_lower"], "month": month, "is_deleted": {"$ne": True}}
    ).sort("created_at", 1).to_list(5000)
    slip = await db.salary_slips.find_one({"marketing_id": str(oid), "month": month})

    earnings = [
        {"label": item.get("note") or "Tambahan gaji", "amount": int(item["amount"])}
        for item in adjustments
        if item["amount"] > 0
    ]
    deductions = [
        {"label": item.get("note") or "Potongan gaji", "amount": abs(int(item["amount"]))}
        for item in adjustments
        if item["amount"] < 0 and item.get("kind", "other") != "cash_advance"
    ]
    cash_advance_deduction = sum(
        abs(int(item["amount"])) for item in adjustments
        if item["amount"] < 0 and item.get("kind") == "cash_advance"
    )
    absence_notes = [
        item["note"].strip() for item in adjustments
        if item.get("kind") == "absence_note" and item.get("note", "").strip()
    ]
    attendance_days = len(attendance)
    attendance_pay = int(attendance_days * BASE_SALARY / WORKING_DAYS + 0.5)
    period_closed = month < today_jakarta().strftime("%Y-%m")
    salary_basis = max(BASE_SALARY, attendance_pay) if period_closed else attendance_pay
    gross_pay = salary_basis + sum(item["amount"] for item in earnings)
    absence_deduction = max(0, salary_basis - attendance_pay)
    ptkp_status = profile_values(marketing).get("ptkp_by_year", {}).get(month[:4], "")
    ter_category = PTKP_TER_CATEGORY.get(ptkp_status)
    annual_reconciliation_required = month.endswith("-12")
    tax_calculated = ter_category is not None and not annual_reconciliation_required
    pph21_rate_bps, pph21_amount = monthly_ter(ter_category, gross_pay) if tax_calculated else (None, None)
    total_deductions = absence_deduction + cash_advance_deduction + sum(item["amount"] for item in deductions) + (pph21_amount or 0)

    return {
        "marketing_id": str(oid),
        "name": marketing["name"],
        "month": month,
        "attendance_days": attendance_days,
        "daily_rate": BASE_SALARY / WORKING_DAYS,
        "attendance_pay": salary_basis,
        "absence_deduction": absence_deduction,
        "absence_notes": absence_notes,
        "cash_advance_deduction": cash_advance_deduction,
        "earnings": earnings,
        "deductions": deductions,
        "pph21_amount": pph21_amount,
        "pph21_rate_percent": pph21_rate_bps / 100 if pph21_rate_bps is not None else None,
        "pph21_category": ter_category,
        "ptkp_status": ptkp_status or None,
        "pph21_recorded": tax_calculated,
        "legacy_manual_pph21_saved": slip is not None,
        "annual_reconciliation_required": annual_reconciliation_required,
        "gross_pay": gross_pay,
        "total_deductions": total_deductions,
        "net_pay": gross_pay - total_deductions if tax_calculated else None,
        "updated_at": slip.get("updated_at") if slip else None,
    }


@api_router.put("/salary-slips/{marketing_id}")
async def save_salary_slip_tax(
    marketing_id: str,
    admin=Depends(get_current_admin),
):
    raise HTTPException(status_code=409, detail="PPh 21 kini dihitung otomatis dari status PTKP dan bruto bulanan.")


@api_router.get("/recap")
async def recap(month: Optional[str] = None, admin=Depends(get_current_admin)):
    query = {}
    if month:
        if not MONTH_RE.match(month):
            raise HTTPException(status_code=400, detail="Format bulan harus YYYY-MM")
        query["date"] = {"$regex": f"^{month}"}
    docs = await db.attendance.find(query).to_list(5000)
    grouped = {}
    for d in docs:
        key = d["name_lower"]
        if key not in grouped:
            grouped[key] = {"name": d["name"], "total_days": 0}
        grouped[key]["total_days"] += 1
    daily_rate = BASE_SALARY / WORKING_DAYS
    result = [
        {
            "name": g["name"],
            "total_days": g["total_days"],
            "daily_rate": daily_rate,
            "total_salary": g["total_days"] * daily_rate,
        }
        for g in grouped.values()
    ]
    result.sort(key=lambda x: x["name"].lower())
    return result


async def seed_admin():
    admin_email = os.environ["ADMIN_EMAIL"].lower()
    admin_password = os.environ["ADMIN_PASSWORD"]
    existing = await db.users.find_one({"email": admin_email})
    if existing is None:
        await db.users.insert_one(
            {
                "email": admin_email,
                "password_hash": hash_password(admin_password),
                "name": "Admin",
                "role": "admin",
                "created_at": datetime.now(timezone.utc),
            }
        )
        logger.info("Admin user seeded")
    elif not verify_password(admin_password, existing["password_hash"]):
        await db.users.update_one({"email": admin_email}, {"$set": {"password_hash": hash_password(admin_password)}})


async def recover_interrupted_correction_reviews():
    pending = await db.attendance_correction_requests.find({"status": "reviewing"}).to_list(1000)
    for request in pending:
        decision = request.get("review_decision")
        final_status = "pending"
        if decision == "reject":
            final_status = "rejected"
        elif decision == "approve":
            corrected_date = request.get("corrected_date")
            if not corrected_date:
                final_status = "approved"
            elif await db.attendance.find_one({"_id": ObjectId(request["attendance_id"]), "date": corrected_date}):
                final_status = "approved"
        update = {"$set": {"status": final_status}, "$unset": {"review_decision": ""}}
        if final_status == "pending":
            update["$unset"].update({"reviewed_at": "", "reviewed_by": "", "review_note": ""})
        await db.attendance_correction_requests.update_one(
            {"_id": request["_id"], "status": "reviewing"}, update
        )


@app.on_event("startup")
async def startup():
    await db.users.create_index("email", unique=True)
    await db.marketing.create_index("name_lower", unique=True)
    await db.marketing_accounts.create_index("marketing_id", unique=True)
    await db.marketing_accounts.create_index("username", unique=True)
    await db.attendance_correction_requests.create_index(
        "attendance_id", unique=True, partialFilterExpression={"status": "pending"}
    )
    await db.attendance_correction_requests.create_index([("marketing_id", 1), ("created_at", -1)])
    await db.attendance.create_index([("name_lower", 1), ("date", 1)], unique=True)
    await db.salary_adjustments.create_index([("name_lower", 1), ("month", 1)])
    await db.salary_adjustment_audit.create_index([("name_lower", 1), ("month", 1), ("created_at", -1)])
    await db.salary_slips.create_index([("marketing_id", 1), ("month", 1)], unique=True)
    await db.login_attempts.create_index("identifier")
    await recover_interrupted_correction_reviews()
    await seed_admin()


@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()


app.include_router(api_router)
app.mount("/api/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

cors_origins = [origin.strip() for origin in os.environ.get("CORS_ORIGINS", "*").split(",") if origin.strip()]
allow_all_origins = "*" in cors_origins

app.add_middleware(
    CORSMiddleware,
    allow_credentials=not allow_all_origins,
    allow_origins=["*"] if allow_all_origins else cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)
