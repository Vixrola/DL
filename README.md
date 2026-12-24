# DL — Facebook and Instagram video API

Private Render-ready FastAPI service for single public video links. Downloads are disabled unless `VIX_ENABLE_DOWNLOADS=1` is deliberately set after security and authorized-media testing.

## API
- `GET /api/health`: status and enabled flag.
- `POST /api/prepare`: JSON `{"url":"https://www.instagram.com/reel/…/","platform":"instagram","permission":true}` (or `facebook`); returns a temporary `download_path`.
- `GET /api/file/{token}`: returns the MP4 once, expires after 10 minutes.

Only save media you own or have permission to download. Public video URLs only; no credentials, cookies, DRM bypass or bulk downloads. Size <= 50 MiB, duration <= 600 s, extraction timeout 65 s. The temporary file and token live in one instance's memory/filesystem. Keep one instance and one worker until shared storage/state are implemented.

## Local
Install Python 3.12, ffmpeg and `pip install -r requirements.txt`. Start with `uvicorn app:app --host 0.0.0.0 --port 8080`. Run `python tests.py` with `httpx` installed.

## Render
Docker web service from `Vixrola/DL`; health check `/api/health`. Keep `VIX_ENABLE_DOWNLOADS` unset initially. Configure restricted outbound networking that blocks loopback/private/link-local/metadata IPs and DNS rebinding, server-side rate/abuse limits, and monitoring before enabling public extraction. Test one authorized public video from each platform and check applicable platform permissions. Render service runs on demand according to its plan; review plan and billing before creation.
