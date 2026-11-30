from __future__ import annotations
from PIL import Image
import json
import asyncio
import logging
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import List, Optional, Literal

import cloudinary
import cloudinary.uploader
import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, ConfigDict, Field
from pymongo.errors import PyMongoError

# Configuration
ROOT_DIR = Path(__file__).resolve().parent
load_dotenv(ROOT_DIR / ".env")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("dogs-music-parody")

APP_NAME = "dogs-music-parody"
HF_SPACE_URL = "https://kulkas2pintu-wan777.hf.space"
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
ONE_MIN_AI_API_KEY = os.getenv("ONE_MIN_AI_API_KEY", "").strip()
GENERATION_ACCESS_CODE = os.getenv("GENERATION_ACCESS_CODE", "").strip()
WAN_TIMEOUT_SECONDS = 900
generation_lock = asyncio.Lock()
active_generation: asyncio.Task | None = None

MAX_UPLOAD_BYTES = 50 * 1024 * 1024

ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
ALLOWED_AUDIO_EXTENSIONS = {"mp3", "m4a", "wav", "aac", "ogg", "flac"}
ALLOWED_VIDEO_EXTENSIONS = {"mp4", "mov", "m4v", "webm"}

# Main app setup
app = FastAPI(
    title="Naughty Dawgs API",
    version="2.0.0",
)

# Keep environment names compatible with the existing deployment.
MONGO_URL = os.getenv("MONGO_URL", "").strip()
DB_NAME = os.getenv("DB_NAME", "").strip() or "dogs_music_parody"

if not MONGO_URL:
    MONGO_URL = "mongodb://localhost:27017"
    logger.warning(
        "MONGO_URL is not set, so the app fell back to %s. A hosted instance "
        "cannot reach that address; set MONGO_URL to the Atlas connection "
        "string.",
        MONGO_URL,
    )

mongo_client = AsyncIOMotorClient(MONGO_URL, serverSelectionTimeoutMS=5000)
db = mongo_client[DB_NAME]

MONGO_URI_PATTERN = re.compile(r"mongodb(\+srv)?://[^\s\"']+")
MONGO_CLUSTER_PATTERN = re.compile(r"[A-Za-z0-9.-]+\.mongodb\.net")


def safe_database_error(exc: Exception) -> str:
    """Describe a database failure without leaking the connection string."""

    message = f"{type(exc).__name__}: {exc}"
    message = MONGO_URI_PATTERN.sub("mongodb://<redacted>", message)
    message = MONGO_CLUSTER_PATTERN.sub("<cluster>", message)
    return message[:300]
cloudinary.config(secure=True)  # Reads CLOUDINARY_URL when configured.
if not os.getenv("CLOUDINARY_URL"):
    cloudinary.config(
        cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
        api_key=os.getenv("CLOUDINARY_API_KEY"),
        api_secret=os.getenv("CLOUDINARY_API_SECRET"),
    )
if not (ONE_MIN_AI_API_KEY or HF_TOKEN):
    logger.warning("Set ONE_MIN_AI_API_KEY or HF_TOKEN to enable video generation.")


api_router = APIRouter(prefix="/api")


# ============================================================
# Models
# ============================================================

class MediaUpload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4())
    )

    storage_path: str
    original_filename: str
    content_type: str
    size: int
    media_type: str
    is_deleted: bool = False

    created_at: str = Field(
        default_factory=lambda: datetime.now(
            timezone.utc
        ).isoformat()
    )


class GenerateVideoRequest(BaseModel):
    subject_media_ids: List[str] = Field(min_length=1, max_length=1)
    audio_file_id: Optional[str] = None
    prompt: str = Field(min_length=1, max_length=2500)
    duration: int = Field(default=10, ge=3, le=15)
    audio_start_seconds: float = Field(default=0, ge=0, le=86400)
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = "16:9"


class VideoGeneration(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4())
    )

    subject_media_ids: List[str]
    audio_file_id: Optional[str] = None
    prompt: str
    duration: int = 10
    audio_start_seconds: float = 0
    aspect_ratio: str = "16:9"

    status: str = "pending"
    provider_job_id: Optional[str] = None
    video_path: Optional[str] = None
    error_message: Optional[str] = None

    created_at: str = Field(
        default_factory=lambda: datetime.now(
            timezone.utc
        ).isoformat()
    )

    completed_at: Optional[str] = None


# ============================================================
# File helpers
# ============================================================

def file_extension(filename: Optional[str]) -> str:
    if not filename or "." not in filename:
        return ""

    return filename.rsplit(".", 1)[-1].lower().strip()


def validate_upload(
    filename: Optional[str],
    content_type: Optional[str],
    media_type: str,
    size: int,
) -> str:

    if size <= 0:
        raise HTTPException(
            status_code=400,
            detail="The selected file is empty.",
        )

    if size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="File is larger than 50 MB.",
        )

    ext = file_extension(filename)
    normalized_type = media_type.strip().lower()

    if normalized_type in {"image", "subject"}:
        valid_content_type = (
            content_type is not None
            and content_type.startswith("image/")
        )

        if (
            ext not in ALLOWED_IMAGE_EXTENSIONS
            and not valid_content_type
        ):
            raise HTTPException(
                status_code=400,
                detail="Select a valid image file.",
            )

        return "image"

    if normalized_type in {"audio", "music"}:
        valid_content_type = content_type is not None and (
            content_type.startswith("audio/")
            or content_type.startswith("video/")
        )

        if (
            ext not in ALLOWED_AUDIO_EXTENSIONS
            and ext not in ALLOWED_VIDEO_EXTENSIONS
            and not valid_content_type
        ):
            raise HTTPException(
                status_code=400,
                detail="Select a valid audio file.",
            )

        return "audio"

    if normalized_type == "welcome_video":
        valid_content_type = (
            content_type is not None
            and content_type.startswith("video/")
        )

        if (
            ext not in ALLOWED_VIDEO_EXTENSIONS
            and not valid_content_type
        ):
            raise HTTPException(
                status_code=400,
                detail="Select a valid video file.",
            )

        return "welcome_video"

    raise HTTPException(
        status_code=400,
        detail="Invalid media type.",
    )


# ============================================================
# Cloudinary
# ============================================================


def upload_to_cloudinary(
    path: str,
    data: bytes,
    resource_type: str = "auto",
) -> str:

    # Cloudinary's image limit is 10 MB.
    # Automatically resize and compress large subject images.
    if resource_type == "image" and len(data) > 9 * 1024 * 1024:
        try:
            image = Image.open(BytesIO(data))
            image = image.convert("RGB")

            # Reduce extremely large image dimensions.
            image.thumbnail((1920, 1920), Image.LANCZOS)

            compressed = BytesIO()

            quality = 90

            while quality >= 45:
                compressed.seek(0)
                compressed.truncate(0)

                image.save(
                    compressed,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                )

                if compressed.tell() < 9 * 1024 * 1024:
                    break

                quality -= 10

            data = compressed.getvalue()

            logger.info(
                "Compressed image for Cloudinary: %s bytes",
                len(data),
            )

        except Exception as exc:
            logger.error(
                "Image compression failed: %s",
                exc,
            )

    public_id = str(Path(path).with_suffix(""))

    result = cloudinary.uploader.upload(
        BytesIO(data),
        public_id=public_id,
        resource_type=resource_type,
        overwrite=True,
    )

    secure_url = result.get("secure_url")

    if not secure_url:
        raise RuntimeError(
            "Cloudinary did not return a file URL."
        )

    return secure_url

async def download_bytes(
    url: str,
    timeout: float = 180.0,
) -> bytes:

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
    ) as client:

        response = await client.get(url)
        response.raise_for_status()

        return response.content


# ============================================================
# Hugging Face Wan
# ============================================================

def normalize_aspect_ratio(value: str) -> str:
    return value if value in {"1:1", "16:9", "9:16"} else "16:9"


def wan_request_data(image_url: str, prompt: str, duration: float) -> list:
    """The 16 positional arguments /generate_video on the Space expects."""

    return [
        {"path": image_url, "meta": {"_type": "gradio.FileData"}},
        None, prompt, 4, "", duration, 1, 1, 42, True,
        6, "UniPCMultistep", 3, 16, True, True,
    ]


async def request_one_min_video(image_url: str, prompt: str, duration: int) -> str:
    image = await download_bytes(image_url)
    # Cloudinary URLs can refer to GIFs or older uploads. Send a supported first frame.
    with Image.open(BytesIO(image)) as photo:
        frame = BytesIO()
        photo.convert("RGB").save(frame, format="JPEG", quality=92)
    async with httpx.AsyncClient(
        base_url="https://api.1min.ai/api/", timeout=WAN_TIMEOUT_SECONDS,
        headers={"API-KEY": ONE_MIN_AI_API_KEY},
    ) as client:
        upload = await client.post("assets", files={"asset": ("subject.jpg", frame.getvalue(), "image/jpeg")})
        upload.raise_for_status()
        path = upload.json().get("asset", {}).get("key")
        if not path:
            raise RuntimeError("1min.AI did not return an uploaded image path.")
        response = await client.post("features", json={
            "type": "IMAGE_TO_VIDEO", "model": "wan2.7-i2v", "conversationId": "IMAGE_TO_VIDEO",
            "promptObject": {
                "mode": "first_frame", "imageUrl": path, "prompt": prompt,
                "resolution": "720P", "duration": duration,
            },
        })
        response.raise_for_status()
        record = response.json().get("aiRecord", {})
        url = record.get("temporaryUrl")
        if record.get("status") != "SUCCESS" or not isinstance(url, str) or not url.startswith("https://"):
            raise RuntimeError("1min.AI did not return a completed video.")
        return url


async def generate_wan_video(image_url: str, prompt: str, duration: int) -> str:
    try:
        async with asyncio.timeout(WAN_TIMEOUT_SECONDS):
            if ONE_MIN_AI_API_KEY:
                return await request_one_min_video(image_url, prompt, duration)
            return await _request_wan_video(image_url, prompt, duration)
    except (TimeoutError, httpx.TimeoutException):
        raise RuntimeError("The shared video generator timed out. Try again later.") from None


async def _request_wan_video(image_url: str, prompt: str, duration: int) -> str:
    headers = {"Authorization": f"Bearer {HF_TOKEN}"} if HF_TOKEN else {}
    data = wan_request_data(image_url, prompt, duration)
    async with httpx.AsyncClient(timeout=WAN_TIMEOUT_SECONDS, follow_redirects=True, headers=headers) as client:
        response = await client.post(
            f"{HF_SPACE_URL}/gradio_api/call/generate_video", json={"data": data}
        )
        response.raise_for_status()
        event_id = response.json().get("event_id")
        if not event_id:
            raise RuntimeError("The video generator did not return a job ID.")
        async with client.stream(
            "GET", f"{HF_SPACE_URL}/gradio_api/call/generate_video/{event_id}"
        ) as stream:
            stream.raise_for_status()
            event = ""
            async for line in stream.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    payload = json.loads(line[5:].strip())
                    if event == "error":
                        message = str(payload or "The shared generator is busy or its daily GPU quota is exhausted. Try again later.")
                        raise RuntimeError(message[:700])
                    if event == "complete":
                        if isinstance(payload, list) and len(payload) > 1 and isinstance(payload[1], dict):
                            url = payload[1].get("url")
                            if url and url.startswith(HF_SPACE_URL + "/"):
                                return url
                        raise RuntimeError("The generator finished without a video download.")
    raise RuntimeError("The shared video generator timed out. Try again later.")


# ============================================================
# Audio merging
# ============================================================

async def merge_music(
    video_data: bytes,
    audio_data: bytes,
    audio_ext: str,
    start_seconds: float = 0,
) -> bytes:

    if not shutil.which("ffmpeg"):
        raise RuntimeError(
            "FFmpeg is not installed on the server."
        )

    with tempfile.TemporaryDirectory() as temp_dir:

        video_path = Path(temp_dir) / "video.mp4"
        audio_path = Path(
            temp_dir
        ) / f"music.{audio_ext or 'mp3'}"
        output_path = Path(temp_dir) / "finished.mp4"

        video_path.write_bytes(video_data)
        audio_path.write_bytes(audio_data)

        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-ss",
            str(start_seconds),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-af",
            "apad",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        _, stderr = await process.communicate()

        if (
            process.returncode != 0
            or not output_path.exists()
        ):
            raise RuntimeError(
                "FFmpeg could not add the music: "
                + stderr.decode(
                    errors="ignore"
                )[-600:]
            )

        return output_path.read_bytes()


# ============================================================
# Database status helpers
# ============================================================

async def set_video_status(
    video_id: str,
    status: str,
    **fields: object,
) -> None:

    await db.video_generations.update_one(
        {"id": video_id},
        {
            "$set": {
                "status": status,
                **fields,
            }
        },
    )


# ============================================================
# Background video job
# ============================================================

async def generate_video_background(
    video_id: str,
) -> None:

    try:
        record = await db.video_generations.find_one(
            {"id": video_id},
            {"_id": 0},
        )

        if not record:
            return

        subject_ids = (
            record.get("subject_media_ids")
            or []
        )

        if not subject_ids:
            raise RuntimeError(
                "Upload at least one subject image."
            )

        subject = await db.media_uploads.find_one(
            {
                "id": subject_ids[0],
                "media_type": "image",
                "is_deleted": False,
            },
            {"_id": 0},
        )

        if not subject:
            raise RuntimeError(
                "The selected subject image "
                "was not found."
            )

        await set_video_status(video_id, "generating")
        generated_url = await generate_wan_video(
            subject["storage_path"], record["prompt"], record["duration"]
        )
        video_data = await download_bytes(generated_url, timeout=300.0)

        audio_file_id = record.get(
            "audio_file_id"
        )

        if audio_file_id:
            await set_video_status(
                video_id,
                "adding_music",
            )

            audio_record = (
                await db.media_uploads.find_one(
                    {
                        "id": audio_file_id,
                        "media_type": "audio",
                        "is_deleted": False,
                    },
                    {"_id": 0},
                )
            )

            if not audio_record:
                raise RuntimeError(
                    "The selected music file "
                    "was not found."
                )

            audio_data = await download_bytes(
                audio_record["storage_path"]
            )

            video_data = await merge_music(
                video_data,
                audio_data,
                file_extension(
                    audio_record.get(
                        "original_filename"
                    )
                ),
                start_seconds=record.get("audio_start_seconds", 0),
            )

        await set_video_status(
            video_id,
            "saving",
        )

        video_url = await asyncio.to_thread(
            upload_to_cloudinary,
            f"{APP_NAME}/videos/{video_id}.mp4",
            video_data,
            resource_type="video",
        )

        await set_video_status(
            video_id,
            "completed",
            video_path=video_url,
            completed_at=datetime.now(
                timezone.utc
            ).isoformat(),
            error_message=None,
        )

    except Exception as exc:
        logger.exception(
            "Video generation failed for %s",
            video_id,
        )

        await set_video_status(
            video_id,
            "failed",
            error_message=str(exc)[:1000],
        )


# ============================================================
# API routes
# ============================================================

@api_router.get("/")
async def api_root() -> dict:
    return {
        "message": (
            "NAUGHTY DAWGS - "
            "AN ODB PRODUCTION API"
        ),
        "version": "2.0.0",
        "video_provider": "1min.AI Wan" if ONE_MIN_AI_API_KEY else "Hugging Face Wan",
    }


@api_router.get("/health")
async def health() -> dict:

    try:
        await db.command("ping")
        database = "connected"
        database_error = None

    except Exception as exc:
        database = "unavailable"
        database_error = safe_database_error(exc)

    return {
        "status": (
            "ok"
            if database == "connected"
            else "degraded"
        ),
        "database": database,
        "database_error": database_error,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "video_provider_configured": bool(ONE_MIN_AI_API_KEY or HF_TOKEN),
        "storage_configured": bool(
            os.getenv("CLOUDINARY_URL")
            or os.getenv("CLOUDINARY_CLOUD_NAME")
        ),
    }


@api_router.post(
    "/upload-media",
    response_model=MediaUpload,
)
async def upload_media(
    file: UploadFile = File(...),
    media_type: str = Query(...),
) -> MediaUpload:

    data = await file.read(MAX_UPLOAD_BYTES + 1)

    normalized_type = validate_upload(
        file.filename,
        file.content_type,
        media_type,
        len(data),
    )

    media_id = str(uuid.uuid4())

    guessed_extension = mimetypes.guess_extension(
        file.content_type or ""
    )

    ext = (
        file_extension(file.filename)
        or (
            guessed_extension.lstrip(".")
            if guessed_extension
            else ""
        )
        or "bin"
    )

    if normalized_type == "image":
        resource_type = "image"

    elif normalized_type == "welcome_video":
        resource_type = "video"

    else:
        resource_type = "auto"

    storage_path = await asyncio.to_thread(
        upload_to_cloudinary,
        (
            f"{APP_NAME}/uploads/"
            f"{media_id}.{ext}"
        ),
        data,
        resource_type=resource_type,
    )

    upload = MediaUpload(
        id=media_id,
        storage_path=storage_path,
        original_filename=(
            file.filename
            or f"upload.{ext}"
        ),
        content_type=(
            file.content_type
            or "application/octet-stream"
        ),
        size=len(data),
        media_type=normalized_type,
    )

    await db.media_uploads.insert_one(
        upload.model_dump()
    )

    return upload


@api_router.get("/files/{file_id}")
async def get_file(file_id: str):

    record = await db.media_uploads.find_one(
        {
            "id": file_id,
            "is_deleted": False,
        },
        {"_id": 0},
    )

    if not record:
        raise HTTPException(
            status_code=404,
            detail="File not found.",
        )

    return RedirectResponse(
        record["storage_path"]
    )


@api_router.post(
    "/welcome-video",
    response_model=MediaUpload,
)
async def upload_welcome_video(
    file: UploadFile = File(...),
) -> MediaUpload:

    data = await file.read(MAX_UPLOAD_BYTES + 1)

    validate_upload(
        file.filename,
        file.content_type,
        "welcome_video",
        len(data),
    )

    await db.media_uploads.update_many(
        {
            "media_type": "welcome_video",
            "is_deleted": False,
        },
        {
            "$set": {
                "is_deleted": True,
            }
        },
    )

    media_id = str(uuid.uuid4())
    ext = file_extension(file.filename) or "mp4"

    storage_path = await asyncio.to_thread(
        upload_to_cloudinary,
        (
            f"{APP_NAME}/welcome/"
            f"{media_id}.{ext}"
        ),
        data,
        resource_type="video",
    )

    upload = MediaUpload(
        id=media_id,
        storage_path=storage_path,
        original_filename=(
            file.filename
            or "welcome-video.mp4"
        ),
        content_type=(
            file.content_type
            or "video/mp4"
        ),
        size=len(data),
        media_type="welcome_video",
    )

    await db.media_uploads.insert_one(
        upload.model_dump()
    )

    return upload


@api_router.head("/welcome-video")
@api_router.get("/welcome-video")
async def get_welcome_video():

    record = await db.media_uploads.find_one(
        {
            "media_type": "welcome_video",
            "is_deleted": False,
        },
        sort=[("created_at", -1)],
    )

    if not record:
        raise HTTPException(
            status_code=404,
            detail="No welcome video uploaded.",
        )

    video_url = record["storage_path"]
    # Cloudinary converts legacy phone recordings to browser-compatible MP4.
    if video_url.startswith("https://res.cloudinary.com/") and video_url.lower().endswith(".3gp"):
        video_url = video_url[:-4] + ".mp4"
    return RedirectResponse(
        video_url, headers={"Cache-Control": "public, max-age=3600"}
    )


@api_router.post(
    "/generate-video",
    response_model=VideoGeneration,
)
async def generate_video(
    request: GenerateVideoRequest,
    authorization: Optional[str] = Header(default=None),
) -> VideoGeneration:

    global active_generation

    if not GENERATION_ACCESS_CODE:
        raise HTTPException(503, "Video generation needs a generation access code configured on the server.")
    scheme, _, code = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(code.encode(), GENERATION_ACCESS_CODE.encode()):
        raise HTTPException(401, "Enter the correct generation access code.")

    prompt = request.prompt.strip()

    if not prompt:
        raise HTTPException(
            status_code=400,
            detail="Enter a video prompt.",
        )

    if not request.subject_media_ids:
        raise HTTPException(
            status_code=400,
            detail="Upload a subject image first.",
        )

    if not (ONE_MIN_AI_API_KEY or HF_TOKEN):
        raise HTTPException(503, "Video generation is unavailable until ONE_MIN_AI_API_KEY or HF_TOKEN is configured.")

    subject = await db.media_uploads.find_one({
        "id": request.subject_media_ids[0], "media_type": "image", "is_deleted": False,
    })
    if not subject:
        raise HTTPException(404, "The selected subject image was not found.")
    if request.audio_file_id:
        audio = await db.media_uploads.find_one({
            "id": request.audio_file_id, "media_type": "audio", "is_deleted": False,
        })
        if not audio:
            raise HTTPException(404, "The selected music file was not found.")

    generation = VideoGeneration(
        subject_media_ids=(
            request.subject_media_ids
        ),
        audio_file_id=request.audio_file_id,
        prompt=prompt,
        duration=request.duration,
        audio_start_seconds=request.audio_start_seconds,
        aspect_ratio=normalize_aspect_ratio(
            request.aspect_ratio
        ),
    )

    async with generation_lock:
        if active_generation is not None and not active_generation.done():
            raise HTTPException(429, "A video is already generating. Try again when it finishes.")
        await db.video_generations.insert_one(generation.model_dump())
        active_generation = asyncio.create_task(generate_video_background(generation.id))

    return generation


@api_router.get("/videos", response_model=List[VideoGeneration])
async def list_videos() -> List[VideoGeneration]:
    records = await db.video_generations.find({}, {"_id": 0}).sort("created_at", -1).to_list(50)
    return [VideoGeneration(**record) for record in records]


@api_router.get(
    "/videos/{video_id}",
    response_model=VideoGeneration,
)
async def get_video_status(
    video_id: str,
) -> VideoGeneration:

    record = await db.video_generations.find_one(
        {"id": video_id},
        {"_id": 0},
    )

    if not record:
        raise HTTPException(
            status_code=404,
            detail="Video generation not found.",
        )

    return VideoGeneration(**record)


@api_router.get("/video-file/{video_id}", include_in_schema=False)
@api_router.get(
    "/videos/{video_id}/content"
)
async def get_video_content(
    video_id: str,
):

    record = await db.video_generations.find_one(
        {"id": video_id},
        {"_id": 0},
    )

    if not record:
        raise HTTPException(
            status_code=404,
            detail="Video generation not found.",
        )

    if (
        record.get("status") != "completed"
        or not record.get("video_path")
    ):
        raise HTTPException(
            status_code=409,
            detail="Video is not ready yet.",
        )

    return RedirectResponse(
        record["video_path"]
    )


# ============================================================
# App setup
# ============================================================

@app.exception_handler(PyMongoError)
async def database_unavailable_handler(
    _request, exc: PyMongoError
) -> JSONResponse:
    logger.error("Database request failed: %s", safe_database_error(exc))

    return JSONResponse(
        status_code=503,
        content={
            "detail": (
                "The server cannot reach its database right now. "
                "Try again in a minute."
            )
        },
    )


@app.on_event("startup")
async def log_database_connection() -> None:
    """Make the real connection result visible in the deployment logs."""

    try:
        await db.command("ping")
        logger.info("Database connection OK (db=%s).", DB_NAME)

    except Exception as exc:
        logger.error(
            "Database connection FAILED: %s", safe_database_error(exc)
        )


app.include_router(api_router)


cors_origins = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS",
        "*",
    ).split(",")
    if origin.strip()
]


app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=(
        cors_origins != ["*"]
    ),
    allow_methods=["*"],
    allow_headers=["*"],
)


static_dir = ROOT_DIR / "static"
static_dir.mkdir(exist_ok=True)

app.mount(
    "/",
    StaticFiles(
        directory=static_dir,
        html=True,
    ),
    name="static",
)


@app.on_event("shutdown")
async def shutdown_database() -> None:
    mongo_client.close()
