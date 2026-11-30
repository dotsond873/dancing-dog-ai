"""Offline regression checks: pytest backend/test_generation.py."""
import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import server


def _request(method, path, **kwargs):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        ) as client:
            return await getattr(client, method)(path, **kwargs)

    return asyncio.run(run())


@pytest.mark.parametrize("duration", [2, 30, 60])
def test_api_rejects_durations_outside_the_supported_range(duration):
    response = _request(
        "post",
        "/api/generate-video",
        json={"subject_media_ids": ["pet"], "prompt": "Do the Dougie", "duration": duration},
    )
    assert response.status_code == 422


def test_clips_are_ten_seconds_by_default():
    request = server.GenerateVideoRequest(subject_media_ids=["pet"], prompt="Dougie")
    assert request.duration == 10

    record = server.VideoGeneration(subject_media_ids=["pet"], prompt="Dougie")
    assert record.duration == 10


def test_wan_payload_matches_the_space_signature():
    data = server.wan_request_data("https://media.example/pet.png", "Dougie", 10)

    # /generate_video takes 16 positional arguments, in this order:
    # image, last_image, prompt, steps, negative_prompt, duration_seconds, ...
    assert len(data) == 16
    assert data[0]["path"] == "https://media.example/pet.png"
    assert data[1] is None
    assert data[2] == "Dougie"
    assert data[5] == 10


def test_music_may_arrive_in_a_video_container():
    assert server.validate_upload("ringtone.mp4", "video/mp4", "audio", 2048) == "audio"
    assert server.validate_upload("song.mp3", "audio/mpeg", "music", 2048) == "audio"

    with pytest.raises(server.HTTPException):
        server.validate_upload("notes.txt", "text/plain", "audio", 2048)


def test_health_reports_which_integrations_are_configured(monkeypatch):
    async def ping(*args, **kwargs):
        return {"ok": 1}

    monkeypatch.setattr(server, "db", SimpleNamespace(command=ping))
    monkeypatch.setattr(server, "HF_TOKEN", "configured-token")

    body = _request("get", "/api/health").json()

    assert body["status"] == "ok"
    assert body["video_provider_configured"] is True
    assert "ffmpeg" in body


def test_playback_redirect_and_legacy_route(monkeypatch):
    collection = SimpleNamespace(find_one=AsyncMock(return_value={
        "id": "finished", "status": "completed", "video_path": "https://media.example/dance.mp4"
    }))
    monkeypatch.setattr(server, "db", SimpleNamespace(video_generations=collection))

    for path in ["/api/videos/finished/content", "/api/video-file/finished"]:
        response = _request("get", path)
        assert response.status_code == 307
        assert response.headers["location"] == "https://media.example/dance.mp4"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_music_offset_and_short_song_keep_the_clip_length(tmp_path):
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.wav"
    output = tmp_path / "finished.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "color=black:s=160x90:r=10:d=10",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)
    ], check=True, capture_output=True)
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", str(audio)
    ], check=True, capture_output=True)
    output.write_bytes(asyncio.run(server.merge_music(
        video.read_bytes(), audio.read_bytes(), "wav", start_seconds=1
    )))
    metadata = json.loads(subprocess.check_output([
        "ffprobe", "-v", "quiet", "-show_format", "-show_streams", "-of", "json", str(output)
    ]))
    assert abs(float(metadata["format"]["duration"]) - 10) < 0.3
    assert {s["codec_type"] for s in metadata["streams"]} == {"video", "audio"}


def test_missing_hugging_face_token_fails_before_creating_a_job(monkeypatch):
    monkeypatch.setattr(server, "GENERATION_ACCESS_CODE", "test-code")
    monkeypatch.setattr(server, "ONE_MIN_AI_API_KEY", "")
    monkeypatch.setattr(server, "HF_TOKEN", "")
    monkeypatch.setattr(server, "db", None)
    response = _request(
        "post", "/api/generate-video", headers={"Authorization": "Bearer test-code"},
        json={"subject_media_ids": ["pet"], "prompt": "Dance"},
    )
    assert response.status_code == 503


def test_generation_limit_releases_when_a_job_finishes(monkeypatch):
    monkeypatch.setattr(server, "GENERATION_ACCESS_CODE", "test-code")
    media = SimpleNamespace(find_one=AsyncMock(return_value={"id": "pet"}))
    jobs = SimpleNamespace(insert_one=AsyncMock())
    monkeypatch.setattr(server, "db", SimpleNamespace(media_uploads=media, video_generations=jobs))
    monkeypatch.setattr(server, "HF_TOKEN", "configured-token")
    monkeypatch.setattr(server, "active_generation", None)

    async def check():
        ready = asyncio.Event()

        async def generate(_):
            await ready.wait()

        monkeypatch.setattr(server, "generate_video_background", generate)
        request = server.GenerateVideoRequest(subject_media_ids=["pet"], prompt="Dance")
        results = await asyncio.gather(
            server.generate_video(request, "Bearer test-code"), server.generate_video(request, "Bearer test-code"), return_exceptions=True
        )
        try:
            assert sum(isinstance(result, server.VideoGeneration) for result in results) == 1
            rejected = next(result for result in results if isinstance(result, server.HTTPException))
            assert rejected.status_code == 429
            assert jobs.insert_one.await_count == 1
        finally:
            ready.set()
            await server.active_generation

        await server.generate_video(request, "Bearer test-code")
        await server.active_generation
        assert jobs.insert_one.await_count == 2

    asyncio.run(check())


def test_wan_stream_has_a_total_deadline(monkeypatch):
    async def never_finish(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(server, "WAN_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(server, "_request_wan_video", never_finish)
    with pytest.raises(RuntimeError, match="timed out"):
        asyncio.run(server.generate_wan_video("https://media.example/pet.png", "Dance", 10))


def test_database_failures_are_reported_without_the_password():
    problem = RuntimeError(
        "Timed out: mongodb+srv://dotsond873:sup3rsecret@cluster0.ab12c.mongodb.net/dogs"
    )
    message = server.safe_database_error(problem)

    assert "sup3rsecret" not in message
    assert "cluster0.ab12c.mongodb.net" not in message
    assert message.startswith("RuntimeError:")


def test_health_explains_why_the_database_is_down(monkeypatch):
    async def failing_ping(*args, **kwargs):
        raise RuntimeError(
            "connection refused: mongodb+srv://user:secret@cluster0.ab12c.mongodb.net/dogs"
        )

    monkeypatch.setattr(server, "db", SimpleNamespace(command=failing_ping))

    body = _request("get", "/api/health").json()

    assert body["status"] == "degraded"
    assert body["database"] == "unavailable"
    assert "<redacted>" in body["database_error"]
    assert "secret" not in body["database_error"]
    assert "ab12c" not in body["database_error"]


def test_database_outage_returns_503_not_500(monkeypatch):
    collection = SimpleNamespace(
        find_one=AsyncMock(side_effect=server.PyMongoError("no route to host"))
    )
    monkeypatch.setattr(server, "db", SimpleNamespace(media_uploads=collection))

    response = _request("get", "/api/files/anything")

    assert response.status_code == 503
    assert "database" in response.json()["detail"].lower()


def test_one_min_uses_uploaded_image_and_returns_video(monkeypatch):
    from io import BytesIO
    from PIL import Image

    photo = BytesIO()
    Image.new("RGB", (250, 250)).save(photo, format="PNG")
    monkeypatch.setattr(server, "download_bytes", AsyncMock(return_value=photo.getvalue()))
    monkeypatch.setattr(server, "ONE_MIN_AI_API_KEY", "unit-test")
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.headers["API-KEY"] == "unit-test"
        if request.url.path == "/api/assets":
            assert b'name="asset"' in request.content
            return httpx.Response(200, json={"asset": {"key": "images/test.jpg"}})
        prompt = json.loads(request.content)["promptObject"]
        assert (prompt["imageUrl"], prompt["prompt"], prompt["duration"]) == ("images/test.jpg", "Dance", 10)
        return httpx.Response(200, json={"aiRecord": {"status": "SUCCESS", "temporaryUrl": "https://example.org/test.mp4"}})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    assert asyncio.run(server.generate_wan_video("https://example.org/pet.png", "Dance", 10)) == "https://example.org/test.mp4"
    assert calls == ["/api/assets", "/api/features"]

@pytest.mark.parametrize(("configured", "header", "status"), [
    ("", "Bearer test-code", 503),
    ("test-code", "", 401),
    ("test-code", "Bearer wrong", 401),
    ("test-code", "Basic test-code", 401),
])
def test_generation_access_checked_before_job_creation(monkeypatch, configured, header, status):
    monkeypatch.setattr(server, "GENERATION_ACCESS_CODE", configured)
    monkeypatch.setattr(server, "db", None)
    result = _request("post", "/api/generate-video",
                      headers={"Authorization": header} if header else {},
                      json={"subject_media_ids": ["pet"], "prompt": "Dance"})
    assert result.status_code == status
