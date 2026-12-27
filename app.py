import asyncio
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMP_ROOT = Path(tempfile.gettempdir()) / "multi_video_dl_cache"
TEMP_ROOT.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Tai Video Da Nen Tang", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class InfoRequest(BaseModel):
    url: str


def validate_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Vui lòng dán đường link video.")
    # Extract first URL if user pasted share text from TikTok/Facebook
    match = re.search(r"https?://[^\s]+", url)
    if match:
        url = match.group(0).rstrip(".,;!)")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Link không hợp lệ. Vui lòng dán link đầy đủ (bắt đầu bằng https://).")
    return url


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "video").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = "video"
    return cleaned[:max_len].strip()


def format_duration(seconds) -> str:
    if not seconds or not isinstance(seconds, (int, float)):
        return ""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def detect_platform(extractor: str, url: str) -> str:
    ext = (extractor or "").lower()
    host = (urlparse(url).netloc or "").lower()
    if "tiktok" in ext or "tiktok" in host:
        return "TikTok"
    if "youtube" in ext or "youtu.be" in host or "youtube" in host:
        return "YouTube"
    if "facebook" in ext or "fb.watch" in host or "facebook" in host:
        return "Facebook"
    if "instagram" in ext or "instagram" in host:
        return "Instagram"
    if "twitter" in ext or "x.com" in host or "twitter" in host:
        return "X / Twitter"
    if "douyin" in ext or "douyin" in host:
        return "Douyin"
    if "threads" in ext or "threads" in host:
        return "Threads"
    return extractor or "Video"


def _extract_info_sync(url: str) -> dict:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("Không lấy được thông tin video.")
        if "entries" in info and info["entries"]:
            info = info["entries"][0]
        return {
            "title": info.get("title") or "Video",
            "thumbnail": info.get("thumbnail") or "",
            "duration": format_duration(info.get("duration")),
            "uploader": info.get("uploader") or info.get("channel") or "",
            "platform": detect_platform(info.get("extractor_key") or info.get("extractor") or "", url),
            "webpage_url": info.get("webpage_url") or url,
        }


def _download_media_sync(url: str, mode: str, job_dir: Path) -> tuple[Path, str]:
    outtmpl = str(job_dir / "media.%(ext)s")
    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "outtmpl": outtmpl,
        "socket_timeout": 30,
        "retries": 3,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }

    if mode == "mp3":
        base_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
            }
        )
    elif mode == "720p":
        base_opts.update(
            {
                "format": (
                    "bestvideo[height<=720][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                    "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
                    "best[height<=720][ext=mp4]/best[height<=720]/best"
                ),
                "merge_output_format": "mp4",
            }
        )
    elif mode == "best":
        base_opts.update(
            {
                "format": (
                    "bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                    "bestvideo+bestaudio/best"
                ),
                "merge_output_format": "mp4",
            }
        )
    else:  # hd (default 1080p mp4)
        base_opts.update(
            {
                "format": (
                    "bestvideo[height<=1080][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                    "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
                    "best[height<=1080][ext=mp4]/best[height<=1080]/best"
                ),
                "merge_output_format": "mp4",
            }
        )

    with yt_dlp.YoutubeDL(base_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if "entries" in info and info["entries"]:
            info = info["entries"][0]
        title = sanitize_filename(info.get("title") or "video")

    files = [p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        raise RuntimeError("Tải thất bại, không tìm thấy file đầu ra.")
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    target = files[0]
    ext = target.suffix.lstrip(".") or ("mp3" if mode == "mp3" else "mp4")
    return target, f"{title}.{ext}"


def cleanup_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = STATIC_DIR / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.post("/api/info")
async def get_video_info(payload: InfoRequest):
    url = validate_url(payload.url)
    try:
        data = await asyncio.to_thread(_extract_info_sync, url)
        return {"ok": True, "data": data}
    except HTTPException:
        raise
    except Exception as exc:
        msg = str(exc)
        if "Private video" in msg or "Sign in" in msg or "login" in msg.lower():
            detail = "Video này đang ở chế độ riêng tư hoặc yêu cầu đăng nhập nên không thể tải."
        elif "Unsupported URL" in msg:
            detail = "Link này chưa được hỗ trợ hoặc không phải link video công khai."
        else:
            detail = f"Không lấy được video. Hãy kiểm tra lại link ({msg[:140]})."
        raise HTTPException(status_code=400, detail=detail)


@app.get("/api/download")
async def download_video(
    url: str = Query(..., description="Video URL"),
    mode: str = Query("hd", pattern="^(hd|720p|best|mp3)$"),
):
    clean_url = validate_url(url)
    job_dir = TEMP_ROOT / uuid.uuid4().hex
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        file_path, download_name = await asyncio.to_thread(_download_media_sync, clean_url, mode, job_dir)
    except Exception as exc:
        cleanup_dir(job_dir)
        raise HTTPException(status_code=400, detail=f"Không thể tải video: {str(exc)[:160]}")

    media_type = "audio/mpeg" if file_path.suffix.lower() == ".mp3" else "video/mp4"
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", download_name).strip("_") or f"video{file_path.suffix}"
    encoded_utf8 = quote(download_name)
    headers = {
        "Content-Disposition": f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'
    }
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        headers=headers,
        background=BackgroundTask(cleanup_dir, job_dir),
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8799"))
    uvicorn.run(app, host="0.0.0.0", port=port)
