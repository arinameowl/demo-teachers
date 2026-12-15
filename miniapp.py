"""Telegram Mini App API and static frontend for The Teachers lead bot."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from pathlib import Path
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl
from zipfile import BadZipFile, ZipFile

import aiosqlite
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from spanish_lead_content import load_spanish_lead, load_spanish_media, load_spanish_level_units, spanish_unit_questions, questions_for, strip_answers

import config
import database as db

log = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent
APP_DIR = BASE_DIR / "miniapp"
DATA_DIR = BASE_DIR / "data"

app = FastAPI(title="The Teachers Learning App", docs_url=None, redoc_url=None)

LANGUAGES = {
    "en": {"name": "Английский", "available": True},
    "es": {"name": "Испанский", "available": True},
    "zh": {"name": "Китайский", "available": False},
    "ko": {"name": "Корейский", "available": False},
}

class ProgressUpdate(BaseModel):
    language: str = Field(pattern="^(en|es|zh|ko)$")
    material_id: str = Field(pattern="^(podcast|book|series)$")
    status: str = Field(pattern="^(started|completed)$")


class QuizSubmission(BaseModel):
    material_id: str = Field(pattern="^(podcast|book|series)$")
    answers: list = Field(default_factory=list, max_length=20)


class SpanishQuizSubmission(BaseModel):
    variant: str = Field(pattern="^(es_es|es_mx)$")
    resource_id: str = Field(pattern="^(book|series|podcast)$")
    section: str = Field(pattern="^(after_watching|after_listening)$")
    answers: list = Field(default_factory=list, max_length=30)


class SpanishUnitSubmission(BaseModel):
    variant: str = Field(pattern="^(es_es|es_mx)$")
    unit_id: str = Field(pattern="^es_(a1|a2|b1)_[a-z0-9_]+$")
    answers: list = Field(default_factory=list, max_length=10)


class AppEvent(BaseModel):
    event_name: str = Field(pattern="^(material_opened|exercise_started|book_opened|media_opened)$")
    event_data: str = Field(default="", max_length=120)


class EnglishDailyStart(BaseModel):
    activity_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class EnglishDailyExerciseSubmission(BaseModel):
    lesson_id: str = Field(pattern=r"^day-0[1-7]$")
    exercise_id: str = Field(pattern=r"^(ex-[1-5]|weekly-check)$")
    answers: list = Field(default_factory=list, max_length=100)
    activity_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


def validate_init_data(init_data: str, max_age: int = 86400) -> dict:
    """Validate Telegram WebApp initData using the bot token (Telegram spec)."""
    if not init_data or not config.BOT_TOKEN or config.BOT_TOKEN == "ВАШ_ТОКЕН_ЛИД_БОТА":
        raise HTTPException(status_code=401, detail="Telegram authorization required")
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = parsed.pop("hash")
        auth_date = int(parsed.get("auth_date", "0"))
    except (ValueError, KeyError):
        raise HTTPException(status_code=401, detail="Invalid Telegram initData")
    if time.time() - auth_date > max_age or auth_date > time.time() + 60:
        raise HTTPException(status_code=401, detail="Telegram session expired")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise HTTPException(status_code=401, detail="Telegram authorization failed")
    try:
        user = json.loads(parsed["user"])
        user_id = int(user["id"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Telegram user not found")
    return {"id": user_id, "first_name": user.get("first_name", ""), "username": user.get("username", "")}


async def authorized_user(authorization: str | None = Header(default=None)) -> dict:
    if not authorization or not authorization.startswith("tma "):
        raise HTTPException(status_code=401, detail="Missing Telegram initData")
    user = validate_init_data(authorization[4:])
    # Любой авторизованный запрос из Mini App считается активностью:
    # это перезапускает таймер reactivation, даже без действий в Telegram-чате.
    await db.touch_user(user["id"])
    return user



def require_english_daily_admin(user: dict = Depends(authorized_user)) -> dict:
    """Restrict private English Daily preview APIs to the configured Telegram allowlist."""
    if user["id"] not in config.ENGLISH_DAILY_ADMIN_IDS:
        # Return 404 rather than disclose the existence of a private preview endpoint.
        raise HTTPException(status_code=404, detail="Not found")
    return user


@app.get("/api/english-daily/access")
async def english_daily_access(user: dict = Depends(authorized_user)):
    """Tell the frontend whether this Telegram account can see the private preview."""
    return {"enabled": user["id"] in config.ENGLISH_DAILY_ADMIN_IDS}


@lru_cache(maxsize=1)
def _load_english_daily_content() -> dict:
    path = BASE_DIR / "data" / "english_daily_week1.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.exception("English Daily lesson bank could not be loaded")
        raise HTTPException(status_code=503, detail="Программа English Daily пока недоступна")
    if not isinstance(data.get("lessons"), list) or len(data["lessons"]) != 7:
        raise HTTPException(status_code=503, detail="Программа English Daily не прошла проверку структуры")
    return data


def _english_daily_public_exercise(exercise: dict) -> dict:
    safe = {key: value for key, value in exercise.items() if key != "items"}
    safe["items"] = [
        {key: value for key, value in item.items() if key not in {"answer", "accepted", "explanation"}}
        for item in exercise.get("items", [])
    ]
    return safe


def _english_daily_public_check(check: dict | None) -> dict | None:
    if not check:
        return None
    safe = {key: value for key, value in check.items() if key != "items"}
    safe["items"] = [
        {key: value for key, value in item.items() if key not in {"answer", "accepted", "explanation"}}
        for item in check.get("items", [])
    ]
    return safe


def _english_daily_normalize_answer(value: object) -> str:
    text_value = str(value or "").strip().casefold().replace("’", "'")
    text_value = text_value.replace("/", " ")
    text_value = re.sub(r"[^\w\s']", " ", text_value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text_value).strip()


def _english_daily_parse_date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Некорректная дата активности")
    today = datetime.now(timezone.utc).date()
    if parsed < today - timedelta(days=2) or parsed > today + timedelta(days=1):
        raise HTTPException(status_code=422, detail="Дата активности вне допустимого диапазона")
    return parsed.isoformat()


@app.get("/api/english-daily/curriculum")
async def english_daily_curriculum(
    local_date: str,
    user: dict = Depends(require_english_daily_admin),
):
    """Return the seven-day private curriculum and its separate progress record."""
    today = _english_daily_parse_date(local_date)
    now = datetime.now(timezone.utc).isoformat()
    data = _load_english_daily_content()
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute(
            "INSERT OR IGNORE INTO english_daily_enrollments (user_id, enrolled_at, updated_at) VALUES (?, ?, ?)",
            (user["id"], now, now),
        )
        await conn.execute(
            "UPDATE english_daily_enrollments SET updated_at = ? WHERE user_id = ?",
            (now, user["id"]),
        )
        cur = await conn.execute(
            "SELECT * FROM english_daily_lesson_progress WHERE user_id = ?",
            (user["id"],),
        )
        progress_rows = {row["lesson_id"]: dict(row) for row in await cur.fetchall()}
        cur = await conn.execute(
            "SELECT activity_date FROM english_daily_activity WHERE user_id = ? ORDER BY activity_date DESC LIMIT 60",
            (user["id"],),
        )
        activity_dates = [row["activity_date"] for row in await cur.fetchall()]
        await conn.commit()

    date_set = set(activity_dates)
    streak = 0
    cursor = date.fromisoformat(today)
    if cursor.isoformat() not in date_set:
        cursor -= timedelta(days=1)
    while cursor.isoformat() in date_set:
        streak += 1
        cursor -= timedelta(days=1)

    lessons = []
    completed_days = 0
    current_day = 7
    for lesson in data["lessons"]:
        row = progress_rows.get(lesson["id"], {})
        completed = json.loads(row.get("completed_exercises") or "[]")
        exercise_count = len(lesson.get("exercises", []))
        status = row.get("status", "not_started")
        if status == "completed":
            completed_days += 1
        elif current_day == 7:
            current_day = lesson["day"]
        lessons.append({
            "id": lesson["id"],
            "day": lesson["day"],
            "title": lesson["title"],
            "subtitle": lesson["subtitle"],
            "duration": lesson.get("duration", ""),
            "status": status,
            "completed_exercises": len(completed),
            "exercise_count": exercise_count,
            "progress_percent": round(len(completed) / exercise_count * 100) if exercise_count else 0,
        })
    return {
        "program": data["program"],
        "lessons": lessons,
        "completed_days": completed_days,
        "current_day": 8 if completed_days == 7 else current_day,
        "streak": streak,
        "active_days": len(date_set),
    }


@app.get("/api/english-daily/lesson/{lesson_id}")
async def english_daily_lesson(
    lesson_id: str,
    user: dict = Depends(require_english_daily_admin),
):
    data = _load_english_daily_content()
    lesson = next((item for item in data["lessons"] if item["id"] == lesson_id), None)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Урок не найден")
    safe_lesson = {key: value for key, value in lesson.items() if key not in {"exercises", "finalCheck"}}
    safe_lesson["exercises"] = [_english_daily_public_exercise(item) for item in lesson.get("exercises", [])]
    safe_lesson["finalCheck"] = _english_daily_public_check(lesson.get("finalCheck"))
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            "SELECT status, completed_exercises FROM english_daily_lesson_progress WHERE user_id = ? AND lesson_id = ?",
            (user["id"], lesson_id),
        )
        row = await cur.fetchone()
    safe_lesson["progress"] = {
        "status": row["status"] if row else "not_started",
        "completed_exercises": json.loads(row["completed_exercises"] or "[]") if row else [],
    }
    return safe_lesson


@app.post("/api/english-daily/lesson/{lesson_id}/start")
async def english_daily_start_lesson(
    lesson_id: str,
    payload: EnglishDailyStart,
    user: dict = Depends(require_english_daily_admin),
):
    activity_date = _english_daily_parse_date(payload.activity_date)
    data = _load_english_daily_content()
    lesson = next((item for item in data["lessons"] if item["id"] == lesson_id), None)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Урок не найден")
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute(
            "INSERT OR IGNORE INTO english_daily_enrollments (user_id, enrolled_at, updated_at) VALUES (?, ?, ?)",
            (user["id"], now, now),
        )
        await conn.execute(
            "INSERT INTO english_daily_lesson_progress (user_id, lesson_id, status, started_at, updated_at) "
            "VALUES (?, ?, 'started', ?, ?) "
            "ON CONFLICT(user_id, lesson_id) DO UPDATE SET "
            "status=CASE WHEN english_daily_lesson_progress.status='completed' THEN 'completed' ELSE 'started' END, "
            "started_at=COALESCE(english_daily_lesson_progress.started_at, excluded.started_at), updated_at=excluded.updated_at",
            (user["id"], lesson_id, now, now),
        )
        await conn.execute(
            "INSERT OR IGNORE INTO english_daily_activity (user_id, activity_date, created_at) VALUES (?, ?, ?)",
            (user["id"], activity_date, now),
        )
        await conn.commit()
    return {"ok": True}


@app.post("/api/english-daily/submit")
async def english_daily_submit(
    payload: EnglishDailyExerciseSubmission,
    user: dict = Depends(require_english_daily_admin),
):
    activity_date = _english_daily_parse_date(payload.activity_date)
    data = _load_english_daily_content()
    lesson = next((item for item in data["lessons"] if item["id"] == payload.lesson_id), None)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Урок не найден")

    is_weekly_check = payload.exercise_id == "weekly-check"
    if is_weekly_check:
        if lesson["id"] != "day-07" or not lesson.get("finalCheck"):
            raise HTTPException(status_code=404, detail="Мини-тест не найден")
        exercise = lesson["finalCheck"]
    else:
        exercise = next((item for item in lesson.get("exercises", []) if item["id"] == payload.exercise_id), None)
        if exercise is None:
            raise HTTPException(status_code=404, detail="Упражнение не найдено")

    items = exercise.get("items", [])
    if len(payload.answers) != len(items):
        raise HTTPException(status_code=422, detail="Ответьте на все задания")
    if not items:
        raise HTTPException(status_code=422, detail="В этом упражнении пока нет заданий")

    results = []
    score = 0
    for index, (item, given) in enumerate(zip(items, payload.answers)):
        expected = item.get("answer")
        explanation = item.get("explanation", "")
        if exercise["type"] in {"choice", "matching"}:
            ok = isinstance(given, int) and not isinstance(given, bool) and given == expected
            options = item.get("options") if exercise["type"] == "choice" else exercise.get("options", [])
            expected_display = options[expected] if isinstance(expected, int) and 0 <= expected < len(options) else ""
            given_display = options[given] if isinstance(given, int) and 0 <= given < len(options) else ""
        elif exercise["type"] == "fill":
            accepted = item.get("accepted", [expected])
            normalized = _english_daily_normalize_answer(given)
            ok = isinstance(given, str) and normalized in {
                _english_daily_normalize_answer(value) for value in accepted
            }
            expected_display = expected
            given_display = str(given or "")
        else:
            raise HTTPException(status_code=500, detail="Неподдерживаемый тип упражнения")
        score += int(ok)
        results.append({
            "index": index,
            "correct": ok,
            "expected": expected_display,
            "given": given_display,
            "explanation": explanation,
        })

    total = len(items)
    all_correct = score == total
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO english_daily_attempts (user_id, lesson_id, exercise_id, score, total, answers_json, attempted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user["id"], payload.lesson_id, payload.exercise_id, score, total, json.dumps(payload.answers, ensure_ascii=False), now),
        )
        await conn.execute(
            "INSERT OR IGNORE INTO english_daily_enrollments (user_id, enrolled_at, updated_at) VALUES (?, ?, ?)",
            (user["id"], now, now),
        )
        await conn.execute(
            "INSERT OR IGNORE INTO english_daily_activity (user_id, activity_date, created_at) VALUES (?, ?, ?)",
            (user["id"], activity_date, now),
        )

        lesson_completed = False
        completed_exercises = []
        if not is_weekly_check:
            cur = await conn.execute(
                "SELECT completed_exercises FROM english_daily_lesson_progress WHERE user_id = ? AND lesson_id = ?",
                (user["id"], payload.lesson_id),
            )
            previous = await cur.fetchone()
            if previous:
                try:
                    completed_exercises = json.loads(previous[0] or "[]")
                except json.JSONDecodeError:
                    completed_exercises = []
            if all_correct and payload.exercise_id not in completed_exercises:
                completed_exercises.append(payload.exercise_id)
            exercise_count = len(lesson.get("exercises", []))
            lesson_completed = len(completed_exercises) >= exercise_count
            percent = round(score / total * 100) if total else 0
            status = "completed" if lesson_completed else "started"
            await conn.execute(
                "INSERT INTO english_daily_lesson_progress "
                "(user_id, lesson_id, status, completed_exercises, best_score, last_score, attempts, started_at, completed_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(user_id, lesson_id) DO UPDATE SET "
                "status=CASE WHEN english_daily_lesson_progress.status='completed' THEN 'completed' ELSE excluded.status END, "
                "completed_exercises=excluded.completed_exercises, "
                "best_score=MAX(english_daily_lesson_progress.best_score, excluded.best_score), "
                "last_score=excluded.last_score, attempts=english_daily_lesson_progress.attempts+1, "
                "started_at=COALESCE(english_daily_lesson_progress.started_at, excluded.started_at), "
                "completed_at=CASE WHEN english_daily_lesson_progress.status='completed' THEN english_daily_lesson_progress.completed_at "
                "WHEN excluded.status='completed' THEN excluded.completed_at ELSE NULL END, "
                "updated_at=excluded.updated_at",
                (user["id"], payload.lesson_id, status, json.dumps(completed_exercises), percent, percent, now, now if lesson_completed else None, now),
            )
        await conn.execute(
            "UPDATE english_daily_enrollments SET updated_at = ? WHERE user_id = ?",
            (now, user["id"]),
        )
        await conn.commit()

    return {
        "score": score,
        "total": total,
        "completed": all_correct,
        "lesson_completed": lesson_completed,
        "results": results,
        "completed_exercises": completed_exercises,
    }


@app.get("/english-daily-assets/{asset_name}")
async def english_daily_asset(asset_name: str):
    """Serve the optimized lesson images; the actual course content stays behind owner auth."""
    if not re.fullmatch(r"[a-z0-9-]+\.webp", asset_name):
        raise HTTPException(status_code=404, detail="Image not found")
    for archive_name in (
        "english_daily_assets_01.zip",
        "english_daily_assets_02.zip",
        "english_daily_assets_03.zip",
        "english_daily_assets_04.zip",
        "english_daily_assets_05.zip",
        "english_daily_assets_06.zip",
    ):
        archive_path = BASE_DIR / "data" / archive_name
        if not archive_path.is_file():
            continue
        try:
            with ZipFile(archive_path) as archive:
                if asset_name in archive.namelist():
                    return Response(
                        content=archive.read(asset_name),
                        media_type="image/webp",
                        headers={"Cache-Control": "public, max-age=86400"},
                    )
        except (BadZipFile, OSError):
            log.exception("English Daily image archive could not be read: %s", archive_name)
    raise HTTPException(status_code=404, detail="Image not found")



def _task_url(value: str) -> str:
    match = re.search(r"https?://\S+", value or "")
    return match.group(0).rstrip(".,)") if match else ""


def _embed_url(value: str) -> str:
    """Return an embeddable player URL only for known YouTube/Vimeo links."""
    value = value or ""
    yt = re.search(r"(?:youtu\.be/|youtube\.com/watch\?v=)([A-Za-z0-9_-]{6,})", value)
    if yt:
        return f"https://www.youtube-nocookie.com/embed/{yt.group(1)}?playsinline=1&rel=0"
    vm = re.search(r"vimeo\.com/(?:video/)?(\d+)", value)
    if vm:
        return f"https://player.vimeo.com/video/{vm.group(1)}?title=0&byline=0&portrait=0"
    return ""


def _load_exercise_bank() -> dict:
    path = BASE_DIR / "data" / "learning_exercises.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _exercise_key(level: str, material_id: str) -> str:
    return f"en_{level}_{material_id}"

def _load_book_exercises(level: str) -> dict:
    if level not in {"A1", "A2", "B1"}:
        return {}
    path = DATA_DIR / f"book_{level.lower()}_exercises.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.exception("Не удалось загрузить интерактивные упражнения к книге %s", level)
        return {}


def _material_cards(level: str | None) -> list[dict]:
    if level not in {"A1", "A2", "B1"}:
        return []
    try:
        data = json.loads(Path(config.MATERIALS_PATH).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    source = data.get(level, {})
    cards = []
    podcast = source.get("podcast", {})
    if podcast:
        media_url = podcast.get("file_url", "")
        cards.append({"id": "podcast", "type": "audio", "title": podcast.get("title", "Подкаст"),
                      "description": podcast.get("text", ""), "media_url": media_url,
                      "embed_url": _embed_url(media_url),
                      "has_exercises": bool(_load_exercise_bank().get(_exercise_key(level, "podcast"))), "available": True})
    series = source.get("series", {})
    episode = series.get("episode", {})
    if episode:
        media_url = episode.get("file_url", "")
        cards.append({"id": "series", "type": "video", "title": f"{series.get('show', 'Сериал')} — {episode.get('title', '')}",
                      "description": episode.get("about", ""), "media_url": media_url,
                      "embed_url": _embed_url(media_url),
                      "has_exercises": bool(_load_exercise_bank().get(_exercise_key(level, "series"))), "available": True})
    return cards


@app.get("/")
async def index():
    # The Mini App is updated alongside API code; prevent clients/proxies from
    # keeping an older HTML shell after a deployment.
    return FileResponse(
        APP_DIR / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/health")
async def health():
    """Readiness probe: report healthy only when the persistent DB is reachable."""
    try:
        async with aiosqlite.connect(config.DB_PATH, timeout=3) as conn:
            cur = await conn.execute("SELECT 1")
            await cur.fetchone()
            cur = await conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                "AND name IN ('users', 'funnel_events', 'learning_progress')"
            )
            required_tables = (await cur.fetchone())[0]
        if required_tables != 3:
            raise HTTPException(status_code=503, detail="Database schema is not ready")
    except HTTPException:
        raise
    except Exception:
        log.exception("Readiness check failed: database unavailable")
        raise HTTPException(status_code=503, detail="Database unavailable")
    return {"status": "ok", "database": "ok"}


@app.get("/english-daily-preview")
async def english_daily_preview_page():
    """Serve an empty shell; all preview content and APIs remain server-side gated."""
    return FileResponse(
        APP_DIR / "english-daily-preview.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/api/app/bootstrap")
async def bootstrap(user: dict = Depends(authorized_user)):
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
        if not row:
            await conn.execute(
                "INSERT INTO users (user_id, username, first_name, stage, created_at, source, last_active_at) VALUES (?, ?, ?, 'new', datetime('now'), 'miniapp', datetime('now'))",
                (user["id"], user.get("username", ""), user.get("first_name", "")),
            )
            await conn.commit()
            cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user["id"],))
            row = await cur.fetchone()
        profile = dict(row)
        cur = await conn.execute(
            "SELECT language, material_id, status, updated_at FROM learning_progress WHERE user_id = ?",
            (user["id"],),
        )
        progress = [dict(r) for r in await cur.fetchall()]
    if profile.get("level") in {"A1", "A2", "B1"}:
        if profile.get("stage") not in {"nurtured", "trial_requested"}:
            await db.update_user(user["id"], stage="learning_space_opened")
        await db.log_funnel_event(user["id"], "learning_space_opened")
    return {
        "profile": {"first_name": profile.get("first_name"), "goal": profile.get("goal"),
                    "level": profile.get("level"), "level_source": profile.get("level_source"), "language": profile.get("language") or "en"},
        "bot_username": config.BOT_USERNAME,
        "languages": LANGUAGES,
        "selected_language": profile.get("language") or "en",
        "materials": _material_cards(profile.get("level")),
        "progress": progress,
        "notice": "",
    }


@app.post("/api/app/event")
async def track_app_event(payload: AppEvent, user: dict = Depends(authorized_user)):
    """Track meaningful Mini App actions without accepting arbitrary event names."""
    await db.log_funnel_event(user["id"], payload.event_name, payload.event_data)
    return {"ok": True}


@app.get("/api/app/spanish-lead/{variant}")
async def get_spanish_lead(variant: str, user: dict = Depends(authorized_user)):
    """Return the selected Spanish variant without exposing answer keys."""
    async with aiosqlite.connect(config.DB_PATH) as conn:
        cur = await conn.execute("SELECT level, language FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    if not row or row[1] != "es" or row[0] not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=409, detail="Сначала выберите испанский и определите уровень в боте")
    try:
        data = load_spanish_lead(variant)
        media = load_spanish_media(row[0], variant)
    except (ValueError, OSError, json.JSONDecodeError, KeyError):
        raise HTTPException(status_code=404, detail="Материалы испанского варианта не найдены")
    book = data["book"]["books"][0] if row[0] == "A1" else None
    return {
        "variant": variant,
        "level": row[0],
        "book": strip_answers(book) if book else None,
        "podcast": strip_answers(media.get("podcast")) if media.get("podcast") else None,
        "series": strip_answers(media.get("series")) if media.get("series") else None,
        "videos": media.get("videos", []),
    }


@app.get("/api/app/spanish-library/{variant}")
async def get_spanish_library(variant: str, user: dict = Depends(authorized_user)):
    async with aiosqlite.connect(config.DB_PATH) as conn:
        cur = await conn.execute("SELECT level, language FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    if not row or row[1] != "es" or row[0] not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=409, detail="Сначала выберите испанский и определите уровень в боте")
    try:
        units = load_spanish_level_units(row[0], variant)
    except (ValueError, OSError, json.JSONDecodeError, KeyError):
        log.exception("Spanish curriculum load failed")
        raise HTTPException(status_code=500, detail="Не удалось загрузить программу испанского")
    safe_units = []
    for unit in units:
        safe_variant = {**unit["variant"], "exercises": [
            {k: v for k, v in q.items() if k != "answer"}
            for q in unit["variant"].get("exercises", [])
        ]}
        safe_units.append({**unit, "variant": safe_variant})
    return {"language": "es", "level": row[0], "variant": variant, "units": safe_units}


@app.post("/api/app/spanish-unit/submit")
async def submit_spanish_unit(payload: SpanishUnitSubmission, user: dict = Depends(authorized_user)):
    async with aiosqlite.connect(config.DB_PATH) as conn:
        cur = await conn.execute("SELECT level, language FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    if not row or row[1] != "es" or row[0] not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=409, detail="Сначала выберите испанский и определите уровень в боте")
    questions = spanish_unit_questions(row[0], payload.variant, payload.unit_id)
    if not questions:
        raise HTTPException(status_code=404, detail="Упражнения к этому уроку не найдены")
    if len(payload.answers) != len(questions):
        raise HTTPException(status_code=422, detail="Ответьте на все задания")
    results = []
    correct = 0
    for index, (question, given) in enumerate(zip(questions, payload.answers)):
        expected = question["answer"]
        ok = isinstance(given, int) and not isinstance(given, bool) and given == expected
        correct += int(ok)
        results.append({
            "index": index,
            "correct": ok,
            "expected": question["options"][expected],
            "explanation": question.get("explanation", ""),
            "given": question["options"][given] if isinstance(given, int) and 0 <= given < len(question["options"]) else "",
        })
    total = len(questions)
    await db.log_funnel_event(user["id"], "exercise_submitted", f"es:{row[0]}:{payload.unit_id}:{correct}/{total}")
    if correct == total:
        async with aiosqlite.connect(config.DB_PATH) as conn:
            await conn.execute(
                "INSERT INTO learning_progress (user_id, language, material_id, status, updated_at) VALUES (?, 'es', ?, 'completed', datetime('now')) "
                "ON CONFLICT(user_id, language, material_id) DO UPDATE SET status='completed', updated_at=excluded.updated_at",
                (user["id"], payload.unit_id),
            )
            await conn.commit()
    return {"correct": correct, "total": total, "results": results, "completed": correct == total}


@app.post("/api/app/spanish-lead/submit")
async def submit_spanish_lead(payload: SpanishQuizSubmission, user: dict = Depends(authorized_user)):
    try:
        data = load_spanish_lead(payload.variant)
    except (ValueError, OSError, json.JSONDecodeError):
        raise HTTPException(status_code=404, detail="Материалы испанского варианта не найдены")

    if payload.resource_id == "book":
        questions = data["book"]["books"][0].get("questions", [])
    elif payload.resource_id == "podcast":
        media = load_spanish_media("A1", payload.variant)
        questions = questions_for(media.get("podcast") or {}, payload.section)
    else:
        resource = data["video"] if payload.resource_id == "video" else data["series"]
        questions = questions_for(resource, payload.section)

    if not questions:
        raise HTTPException(status_code=404, detail="В этом разделе пока нет заданий с проверкой")
    if len(payload.answers) != len(questions):
        raise HTTPException(status_code=422, detail="Ответьте на все задания")

    results = []
    correct = 0
    for index, (question, given) in enumerate(zip(questions, payload.answers)):
        expected = question.get("answer")
        ok = isinstance(given, int) and not isinstance(given, bool) and given == expected
        correct += int(ok)
        options = question.get("options", [])
        expected_text = options[expected] if isinstance(expected, int) and 0 <= expected < len(options) else ""
        explanation = question.get("explanation") or ""
        if not explanation and expected_text:
            prompt = question.get("question") or question.get("prompt") or "задание"
            if "Su" in options and "Sus" in options:
                explanation = "Su используется с существительным в единственном числе, а sus — во множественном. Здесь далее говорится о нескольких hijas, поэтому нужна форма sus."
            elif "¿Cuál es correcta?" in prompt:
                explanation = "Подлежащее Leonor стоит в единственном числе, поэтому нужна форма es; существительное hija также употребляется в единственном числе."
            else:
                explanation = "Вопрос «" + prompt + "» проверяет понимание содержания материала. Вариант «" + expected_text + "» соответствует факту или смыслу, который требуется определить; остальные варианты не подтверждаются формулировкой задания."
        results.append({
            "index": index,
            "correct": ok,
            "expected": expected_text,
            "given": options[given] if isinstance(given, int) and not isinstance(given, bool) and 0 <= given < len(options) else "",
            "explanation": explanation,
        })

    total = len(questions)
    event_data = f"es:{payload.variant}:{payload.resource_id}:{payload.section}:{correct}/{total}"
    await db.log_funnel_event(user["id"], "exercise_submitted", event_data)
    if correct == total:
        async with aiosqlite.connect(config.DB_PATH) as conn:
            await conn.execute(
                "INSERT INTO learning_progress (user_id, language, material_id, status, updated_at) VALUES (?, 'es', ?, 'completed', datetime('now')) "
                "ON CONFLICT(user_id, language, material_id) DO UPDATE SET status='completed', updated_at=datetime('now')",
                (user["id"], f"{payload.variant}_{payload.resource_id}"),
            )
            await conn.commit()
    return {"correct": correct, "total": total, "results": results, "completed": correct == total}


@app.get("/api/app/books/{level}")
async def get_book_fragment(level: str, user: dict = Depends(authorized_user)):
    if level not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=404, detail="Фрагмент для этого уровня не найден")
    async with aiosqlite.connect(config.DB_PATH) as conn:
        cur = await conn.execute("SELECT level FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    if not row or row[0] != level:
        raise HTTPException(status_code=403, detail="Можно открыть книгу только для своего уровня")
    path = DATA_DIR / "book_fragments.json"
    try:
        books = json.loads(path.read_text(encoding="utf-8"))
        book = books[level]
    except (OSError, json.JSONDecodeError, KeyError):
        raise HTTPException(status_code=500, detail="Не удалось загрузить фрагмент книги")
    return book



@app.get("/api/app/library")
async def get_learning_library(user: dict = Depends(authorized_user)):
    """Return the text-based book available for the learner's current level."""
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT level FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    level = row["level"] if row else None
    if level not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=409, detail="Сначала определите уровень в боте")
    try:
        fragments = json.loads((DATA_DIR / "book_fragments.json").read_text(encoding="utf-8"))
        book = fragments[level]
        exercises_path = DATA_DIR / f"book_{level.lower()}_exercises.json"
        exercises = json.loads(exercises_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, KeyError):
        raise HTTPException(status_code=500, detail="Не удалось загрузить книгу и упражнения")
    return {
        "level": level,
        "books": [{
            "id": book.get("id", f"book_{level.lower()}"),
            "level": level,
            "title": book.get("title", "Книга"),
            "author": book.get("author", ""),
            "has_exercises": bool(exercises.get("questions")),
        }],
        "worksheets": [],
    }


@app.get("/api/app/book-exercises/{level}")
async def get_book_exercises(level: str, user: dict = Depends(authorized_user)):
    """Return the reading worksheet for the learner's own level."""
    if level not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=404, detail="Упражнения для этого уровня не найдены")
    async with aiosqlite.connect(config.DB_PATH) as conn:
        cur = await conn.execute("SELECT level FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    if not row or row[0] != level:
        raise HTTPException(status_code=403, detail="Можно открыть упражнения только для своего уровня")
    exercises = _load_book_exercises(level)
    questions = exercises.get("questions", [])
    if not questions:
        raise HTTPException(status_code=404, detail="Интерактивные упражнения к книге пока не настроены")
    return {
        "id": exercises.get("id", f"book_{level.lower()}_exercises"),
        "level": level,
        "title": exercises.get("title", "Упражнения к книге"),
        "questions": [{k: v for k, v in question.items() if k != "answer"} for question in questions],
    }

@app.get("/api/app/exercises/{material_id}")
async def get_exercises(material_id: str, user: dict = Depends(authorized_user)):
    if material_id not in {"podcast", "book", "series"}:
        raise HTTPException(status_code=404, detail="Упражнения не найдены")
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT level FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    level = row["level"] if row else None
    if level not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=409, detail="Сначала определите уровень в боте")
    if material_id == "book":
        questions = _load_book_exercises(level).get("questions", [])
    else:
        questions = _load_exercise_bank().get(_exercise_key(level, material_id))
    if not questions:
        raise HTTPException(status_code=404, detail="Для этого материала упражнения пока не перенесены")
    safe_questions = []
    for q in questions:
        safe_questions.append({k: v for k, v in q.items() if k != "answer"})
    return {"level": level, "material_id": material_id, "questions": safe_questions}


@app.post("/api/app/exercises/submit")
async def submit_exercises(payload: QuizSubmission, user: dict = Depends(authorized_user)):
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT level FROM users WHERE user_id = ?", (user["id"],))
        row = await cur.fetchone()
    level = row["level"] if row else None
    if level not in {"A1", "A2", "B1"}:
        raise HTTPException(status_code=409, detail="Сначала определите уровень в боте")
    if payload.material_id == "book":
        questions = _load_book_exercises(level).get("questions", [])
    else:
        questions = _load_exercise_bank().get(_exercise_key(level, payload.material_id))
    if not questions:
        raise HTTPException(status_code=404, detail="Упражнения не найдены")
    if len(payload.answers) != len(questions):
        raise HTTPException(status_code=422, detail="Ответьте на все задания")
    results = []
    correct = 0
    for i, q in enumerate(questions):
        given = payload.answers[i]
        expected = q.get("answer")
        # Bound free-text submissions before comparing or echoing them in results.
        if isinstance(given, str) and len(given) > 500:
            given = given[:500]
        if q["type"] == "choice":
            ok = isinstance(given, int) and not isinstance(given, bool) and 0 <= given < len(q.get("options", [])) and given == expected
            expected_display = q["options"][expected]
        elif q["type"] == "text":
            accepted = q.get("accepted", [expected])
            ok = isinstance(given, str) and given.strip().casefold() in [str(x).strip().casefold() for x in accepted]
            expected_display = expected
        else:
            ok = False
            expected_display = ""
        correct += int(ok)
        results.append({
            "index": i,
            "correct": ok,
            "expected": expected_display,
            "given": given if given is not None else "",
            "explanation": q.get("explanation", ""),
        })
    total = len(questions)
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO funnel_events (user_id, event_name, event_data, created_at) VALUES (?, 'exercise_submitted', ?, datetime('now'))",
            (user["id"], f"en:{payload.material_id}:{correct}/{total}"),
        )
        await conn.commit()
    if correct == total:
        async with aiosqlite.connect(config.DB_PATH) as conn:
            await conn.execute(
                "INSERT INTO learning_progress (user_id, language, material_id, status, updated_at) VALUES (?, 'en', ?, 'completed', datetime('now')) "
                "ON CONFLICT(user_id, language, material_id) DO UPDATE SET status='completed', updated_at=datetime('now')",
                (user["id"], payload.material_id),
            )
            await conn.execute(
                "INSERT INTO funnel_events (user_id, event_name, event_data, created_at) VALUES (?, 'miniapp_exercise_completed', ?, datetime('now'))",
                (user["id"], f"en:{payload.material_id}:{correct}/{total}"),
            )
            await conn.commit()
    return {"correct": correct, "total": total, "results": results, "completed": correct == total}


@app.post("/api/app/progress")
async def save_progress(payload: ProgressUpdate, user: dict = Depends(authorized_user)):
    if payload.language not in {"en", "es"}:
        raise HTTPException(status_code=409, detail="Материалы этого языка ещё не загружены")
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO learning_progress (user_id, language, material_id, status, updated_at) VALUES (?, ?, ?, ?, datetime('now')) "
            "ON CONFLICT(user_id, language, material_id) DO UPDATE SET "
            "status=CASE WHEN learning_progress.status='completed' AND excluded.status='started' "
            "THEN 'completed' ELSE excluded.status END, updated_at=excluded.updated_at",
            (user["id"], payload.language, payload.material_id, payload.status),
        )
        await conn.execute(
            "INSERT INTO funnel_events (user_id, event_name, event_data, created_at) VALUES (?, 'miniapp_progress', ?, datetime('now'))",
            (user["id"], f"{payload.language}:{payload.material_id}:{payload.status}"),
        )
        await conn.commit()
    return {"ok": True}
