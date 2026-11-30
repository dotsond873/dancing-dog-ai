# Naughty Dawgs

Turn one photo into a 10-second dance video. Choose the vibe, clothing, dance
style, video format and the starting point of a song from your device.

## How a generation runs

1. The subject image and the music are uploaded to Cloudinary and recorded in
   MongoDB. A video container is accepted as music — `ffmpeg` uses its audio
   track — which is how phone ringtone downloads arrive.
2. With `ONE_MIN_AI_API_KEY`, the backend uploads the first frame to 1min.AI
   and requests a 720p Wan 2.7 clip. Otherwise it uses the Hugging Face Wan Space.
3. The clip is downloaded, your track is muxed on with `ffmpeg` (`-ss` for the
   chosen start point, `-af apad -shortest` so a short song still fills the
   clip), and the result is stored on Cloudinary.
4. The UI polls `GET /api/videos/{id}` and plays the result from
   `GET /api/video-file/{id}`.

## Requirements

- A 1min.AI key with generation credits or a Hugging Face token.
- MongoDB (local or an Atlas free tier) and Cloudinary.
- `ffmpeg` on the host — the Dockerfile installs it.
- Python 3.11 for the backend, Node for the frontend build.

## Environment

Copy `backend/.env.example` to `backend/.env` and fill it in.

| Variable | Purpose |
| --- | --- |
| `GENERATION_ACCESS_CODE` | Required to generate. Set a separate random password in Render and enter it in the app. |
| `ONE_MIN_AI_API_KEY` | Preferred. Uses 1min.AI credits per generated second. |
| `HF_TOKEN` | Alternative. Hugging Face token for the Wan space (read access is enough). |
| `MONGO_URL`, `DB_NAME` | Where uploads, generations and the welcome video are stored. |
| `CLOUDINARY_URL` | Cloudinary credentials, or the three separate `CLOUDINARY_CLOUD_NAME` / `CLOUDINARY_API_KEY` / `CLOUDINARY_API_SECRET` values. |
| `CORS_ORIGINS` | Comma-separated origins if the frontend is hosted separately; `*` otherwise. |
| `PORT` | Port to listen on (default `8000`). |
| `LOG_LEVEL` | `INFO` (default) or `DEBUG`. |

`GET /api/health` reports `video_provider_configured` and `storage_configured`,
so you can see which pieces are actually configured.

## Duration

Clips are **10 seconds** by default and the API accepts 3–15. Longer clips take
noticeably longer to render on the shared GPU, and the space's own default is
3.5 seconds — if a long clip keeps failing, ask for fewer seconds.

## Run

```bash
# backend
cd backend
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn server:app --reload --port 8000

# frontend (separate terminal)
cd frontend
npm ci --legacy-peer-deps
REACT_APP_BACKEND_URL=http://localhost:8000 npm start
```

## Deploy

The Dockerfile builds the React frontend and serves it through FastAPI, so the
whole app is one container.

1. Create a web service from this repository; the host picks up the `Dockerfile`.
2. Set the environment variables above as secrets.
3. Health check path: `/api/health`.
4. Deploy. The container runs on `${PORT:-8000}`.

Set the service's root directory to the repository root, not `backend/`, so the
frontend build is included.

## Verify

- Backend: `python -m pytest backend/test_generation.py -q` — covers duration
  validation, the Wan request payload, music-in-a-video-container, the health
  report, both playback routes and the music merge (that last one skips when
  `ffmpeg` is missing).
- Frontend: `cd frontend && npm ci --legacy-peer-deps && npm run build`.

Offline tests do not verify animation quality, choreography, or a live
generation — those need configured services and the space's GPU quota.

## Keeping the app free

Use a Free Render instance, a free Atlas cluster, Cloudinary’s free plan, and
a Hugging Face token from a free account. Generation uses the public Space’s
shared ZeroGPU quota, which can run out. The app runs one generation at a time
per instance to limit demand on that quota and the Render instance.

## Limits worth knowing

- Starting a video requires the shared generation access code for either provider. Upload and playback routes remain public.
- History is shared across everyone who opens the app.
- The Wan space is a free public Space: it can be busy, asleep, or out of daily
  GPU quota, and it will then fail with a readable message. Generation runs as
  an in-process task, so use one server worker and expect a restart to drop a
  running job.
- Direct YouTube import is not implemented. Upload a file from your device;
  streaming-app offline downloads may not be available as files.
