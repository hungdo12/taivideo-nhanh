import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

try:
    from curl_cffi import requests as cfreq
except Exception:
    cfreq = None

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMP_ROOT = Path(tempfile.gettempdir()) / "multi_video_dl_cache"
TEMP_ROOT.mkdir(parents=True, exist_ok=True)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

app = FastAPI(title="AISmartDownload", version="1.2.0")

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
    match = re.search(r"https?://[^\s]+", url)
    if match:
        url = match.group(0).rstrip(".,;!)")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Link không hợp lệ. Vui lòng dán link đầy đủ (bắt đầu bằng https://).")
    return url


def is_tiktok_url(url: str) -> bool:
    host = (urlparse(url).netloc or "").lower()
    return "tiktok.com" in host or "tiktokv.com" in host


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


def format_friendly_error(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "private video" in low or "sign in" in low or "login" in low or "10216" in msg or "10222" in msg:
        return "Video này đang ở chế độ riêng tư hoặc yêu cầu đăng nhập nên không thể tải."
    if "10240" in msg or "not available" in low or "removed" in low or "deleted" in low:
        return "Video này đã bị xóa, ẩn hoặc bị hạn chế khu vực nên không lấy được."
    if "10204" in msg or "blocked" in low:
        return "Nền tảng nguồn đang tạm chặn truy cập từ máy chủ đối với video này."
    if "unsupported url" in low:
        return "Link này chưa được hỗ trợ hoặc không phải link video công khai."
    if "slide ảnh" in low or "luồng video" in low:
        return msg
    return f"Không thể xử lý link này ({msg[:120]})."


def _probe_streams(file_path: Path | str) -> tuple[str | None, str | None, float]:
    """Return (video_codec, audio_codec, duration_seconds) using ffprobe."""
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name:format=duration",
                "-of",
                "json",
                str(file_path),
            ],
            text=True,
            timeout=15,
        )
        data = json.loads(out)
        vcodec = None
        acodec = None
        for stream in data.get("streams", []):
            stype = stream.get("codec_type")
            sname = (stream.get("codec_name") or "").lower()
            if stype == "video" and not vcodec:
                vcodec = sname
            elif stype == "audio" and not acodec:
                acodec = sname
        dur = float((data.get("format") or {}).get("duration") or 0)
        return vcodec, acodec, dur
    except Exception:
        return None, None, 0.0


def _ensure_compatible_mp4(src_path: Path, job_dir: Path) -> Path:
    """Ensure the downloaded video has a real video stream encoded in universal H.264 + AAC."""
    vcodec, acodec, _ = _probe_streams(src_path)
    if not vcodec:
        raise RuntimeError(
            "Link này không có luồng video (thường là bài đăng ảnh + nhạc nền)."
        )

    need_v_transcode = vcodec != "h264"
    need_a_transcode = bool(acodec) and acodec not in ("aac", "mp3")
    if not need_v_transcode and not need_a_transcode and src_path.suffix.lower() == ".mp4":
        return src_path

    out_path = job_dir / "compatible.mp4"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
    ]
    if need_v_transcode:
        cmd.extend(["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p"])
    else:
        cmd.extend(["-c:v", "copy"])

    if need_a_transcode:
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.extend(["-c:a", "copy"])

    cmd.extend(["-movflags", "+faststart", str(out_path)])
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("Lỗi xử lý định dạng video sang MP4 chuẩn.")
    return out_path


def _http_post_json(endpoint: str, form_data: dict, timeout: int = 15) -> dict | None:
    if cfreq is not None:
        resp = cfreq.post(endpoint, data=form_data, impersonate="chrome", timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
        return None
    body = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={"User-Agent": BROWSER_UA, "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_binary(url: str, dest: Path, timeout: int = 60) -> None:
    if cfreq is not None:
        resp = cfreq.get(url, impersonate="chrome", timeout=timeout)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
        return
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as f:
        shutil.copyfileobj(resp, f)


def _fetch_tikwm(url: str) -> dict | None:
    # TikWM free tier limits 1 req/s per IP; retry once on rate-limit response
    for attempt in range(2):
        try:
            payload = _http_post_json("https://www.tikwm.com/api/", {"url": url, "hd": "1"}, timeout=15)
            if payload and payload.get("code") == 0 and payload.get("data"):
                return payload["data"]
            msg = str((payload or {}).get("msg") or "").lower()
            if "limit" in msg and attempt == 0:
                time.sleep(1.2)
                continue
            break
        except Exception:
            if attempt == 0:
                time.sleep(1.0)
    return None


def _fetch_tikmate(url: str) -> dict | None:
    try:
        payload = _http_post_json("https://api.tikmate.app/api/lookup", {"url": url}, timeout=15)
        if payload and payload.get("success") and payload.get("token") and payload.get("id"):
            dl_url = f"https://tikmate.app/download/{payload['token']}/{payload['id']}.mp4?hd=1"
            return {
                "title": f"TikTok {payload['id']}",
                "thumbnail": "",
                "duration": "",
                "uploader": payload.get("author_name") or payload.get("author_id") or "",
                "download_url": dl_url,
            }
    except Exception:
        pass
    return None


def _download_tiktok_api(url: str, mode: str, job_dir: Path) -> tuple[Path, str] | None:
    data = _fetch_tikwm(url)
    if data:
        if data.get("images"):
            raise RuntimeError("Bài đăng TikTok này là dạng slide ảnh + nhạc nền, không phải video.")

        play_url = data.get("play")
        hdplay_url = data.get("hdplay")
        wmplay_url = data.get("wmplay")
        chosen_url = None

        if mode == "best":
            chosen_url = hdplay_url or play_url or wmplay_url
        elif mode == "720p":
            chosen_url = play_url or hdplay_url or wmplay_url
        else:
            if hdplay_url:
                vcodec, _, dur = _probe_streams(hdplay_url)
                if vcodec == "h264" or (vcodec and dur and dur <= 25):
                    chosen_url = hdplay_url
            if not chosen_url:
                chosen_url = play_url or hdplay_url or wmplay_url

        if chosen_url:
            out_path = job_dir / "tikwm.mp4"
            _download_binary(chosen_url, out_path, timeout=60)
            if out_path.exists() and out_path.stat().st_size > 1024:
                title = sanitize_filename(data.get("title") or "tiktok_video")
                return out_path, title

    mate = _fetch_tikmate(url)
    if mate:
        out_path = job_dir / "tikmate.mp4"
        _download_binary(mate["download_url"], out_path, timeout=60)
        if out_path.exists() and out_path.stat().st_size > 1024:
            title = sanitize_filename(mate.get("title") or "tiktok_video")
            return out_path, title

    return None


def _common_ydl_opts(use_yt_fallback: bool = False) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "http_headers": {"User-Agent": BROWSER_UA},
    }
    if use_yt_fallback:
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["tv", "mweb", "android_vr"],
            }
        }
    return opts


def _extract_info_sync(url: str) -> dict:
    if is_tiktok_url(url):
        tikwm = _fetch_tikwm(url)
        if tikwm:
            author = tikwm.get("author") or {}
            return {
                "title": tikwm.get("title") or "Video TikTok",
                "thumbnail": tikwm.get("cover") or tikwm.get("origin_cover") or "",
                "duration": format_duration(tikwm.get("duration")),
                "uploader": author.get("nickname") or author.get("unique_id") or "",
                "platform": "TikTok",
                "webpage_url": url,
            }
        mate = _fetch_tikmate(url)
        if mate:
            return {
                "title": mate["title"],
                "thumbnail": mate["thumbnail"],
                "duration": mate["duration"],
                "uploader": mate["uploader"],
                "platform": "TikTok",
                "webpage_url": url,
            }

    ydl_opts = _common_ydl_opts()
    ydl_opts["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception:
        ydl_fb = _common_ydl_opts(use_yt_fallback=True)
        ydl_fb["skip_download"] = True
        with yt_dlp.YoutubeDL(ydl_fb) as ydl:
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


def _build_video_format(mode: str) -> tuple[str, list[str]]:
    if mode == "720p":
        fmt = (
            "bestvideo[vcodec!=none][height<=720][vcodec~='^(avc|h264)']+bestaudio[acodec!=none][acodec~='^(mp4a|aac)']/"
            "bestvideo[vcodec!=none][width<=720][vcodec~='^(avc|h264)']+bestaudio[acodec!=none]/"
            "best[vcodec!=none][acodec!=none][height<=720][vcodec~='^(avc|h264)']/"
            "best[vcodec!=none][acodec!=none][width<=720][vcodec~='^(avc|h264)']/"
            "best[ext=mp4][height>0][height<=720][acodec!=none]/"
            "best[ext=mp4][height>0][width<=720][acodec!=none]/"
            "bestvideo[vcodec!=none][height<=720]+bestaudio/"
            "best[height>0][height<=720]/"
            "best[height>0][width<=720]/"
            "bestvideo+bestaudio/best[height>0]/best"
        )
        sort_list = ["res:720", "vcodec:h264", "ext:mp4:m4a"]
    elif mode == "best":
        fmt = (
            "bestvideo[vcodec!=none][vcodec~='^(avc|h264)']+bestaudio[acodec!=none]/"
            "best[vcodec!=none][acodec!=none][vcodec~='^(avc|h264)']/"
            "bestvideo[vcodec!=none]+bestaudio/"
            "best[ext=mp4][height>0][acodec!=none]/"
            "bestvideo+bestaudio/best[height>0]/best"
        )
        sort_list = ["res", "vcodec:h264", "ext:mp4:m4a"]
    else:
        fmt = (
            "bestvideo[vcodec!=none][height<=1080][vcodec~='^(avc|h264)']+bestaudio[acodec!=none][acodec~='^(mp4a|aac)']/"
            "bestvideo[vcodec!=none][width<=1080][vcodec~='^(avc|h264)']+bestaudio[acodec!=none]/"
            "best[vcodec!=none][acodec!=none][height<=1080][vcodec~='^(avc|h264)']/"
            "best[vcodec!=none][acodec!=none][width<=1080][vcodec~='^(avc|h264)']/"
            "best[ext=mp4][height>0][height<=1080][acodec!=none]/"
            "best[ext=mp4][height>0][width<=1080][acodec!=none]/"
            "bestvideo[vcodec!=none][height<=1080]+bestaudio/"
            "bestvideo[vcodec!=none][width<=1080]+bestaudio/"
            "best[height>0][height<=1080]/"
            "best[height>0][width<=1080]/"
            "bestvideo+bestaudio/best[height>0]/best"
        )
        sort_list = ["res:1080", "vcodec:h264", "ext:mp4:m4a"]
    return fmt, sort_list


def _download_media_sync(url: str, mode: str, job_dir: Path) -> tuple[Path, str]:
    outtmpl = str(job_dir / "media.%(ext)s")
    base_opts = _common_ydl_opts()
    base_opts.update({"outtmpl": outtmpl, "retries": 3})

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
        with yt_dlp.YoutubeDL(base_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            title = sanitize_filename(info.get("title") or "audio")
        files = [p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
        if not files:
            raise RuntimeError("Tải thất bại, không tìm thấy file âm thanh.")
        files.sort(key=lambda p: p.stat().st_size, reverse=True)
        return files[0], f"{title}.mp3"

    if is_tiktok_url(url):
        tt_res = _download_tiktok_api(url, mode, job_dir)
        if tt_res:
            raw_file, title = tt_res
            final_file = _ensure_compatible_mp4(raw_file, job_dir)
            return final_file, f"{title}.mp4"

    fmt, sort_list = _build_video_format(mode)
    base_opts.update(
        {
            "format": fmt,
            "format_sort": sort_list,
            "merge_output_format": "mp4",
        }
    )

    try:
        with yt_dlp.YoutubeDL(base_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception:
        fallback_opts = _common_ydl_opts(use_yt_fallback=True)
        fallback_opts.update(
            {
                "outtmpl": outtmpl,
                "retries": 3,
                "format": fmt,
                "format_sort": sort_list,
                "merge_output_format": "mp4",
            }
        )
        with yt_dlp.YoutubeDL(fallback_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    if "entries" in info and info["entries"]:
        info = info["entries"][0]
    title = sanitize_filename(info.get("title") or "video")

    files = [p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        raise RuntimeError("Tải thất bại, không tìm thấy file video đầu ra.")
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    raw_file = files[0]
    final_file = _ensure_compatible_mp4(raw_file, job_dir)
    return final_file, f"{title}.mp4"


def cleanup_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = STATIC_DIR / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/api/health")
async def health():
    return {"status": "ok", "version": "1.2.0"}


@app.post("/api/info")
async def get_video_info(payload: InfoRequest):
    url = validate_url(payload.url)
    try:
        data = await asyncio.to_thread(_extract_info_sync, url)
        return {"ok": True, "data": data}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=format_friendly_error(exc))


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
        raise HTTPException(status_code=400, detail=format_friendly_error(exc))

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
