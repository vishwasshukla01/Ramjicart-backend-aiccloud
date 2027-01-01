"""Validate campaign uploads before staging them in the configured media storage."""
import re
import secrets
import subprocess
import tempfile
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from PIL import Image

from .image_utils import compress_upload


def video(upload):
    import imageio_ffmpeg
    if not 0 < upload.size <= 10 * 1024**2:
        raise ValueError
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "clip.mp4"
        target = Path(directory) / "clean.mp4"
        with source.open("wb") as output:
            for part in upload.chunks():
                output.write(part)
        # Remux only the video and optional audio; drop chapters and private metadata.
        try:
            result = subprocess.run([
                imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-nostats",
                "-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0",
                "-i", str(source), "-map", "0:V:0", "-map", "0:a:0?",
                "-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy",
                "-t", "30", "-fs", "11000000", "-movflags", "+faststart", str(target)
            ], capture_output=True, timeout=12, check=True)
        except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
            raise ValueError from exc
        info = result.stderr.decode(errors="replace").split("Output #")[0]
        duration = re.search(r"Duration: 00:00:(\d+\.\d+)", info)
        if (not duration or not 0 < float(duration[1]) <= 30
                or "Video: h264" not in info or ("Audio:" in info and "Audio: aac" not in info)
                or not re.search(rb"frame=\s*[1-9]", result.stderr)):
            raise ValueError
        return ContentFile(target.read_bytes(), name=secrets.token_hex(16) + ".mp4")


def prepare(kind, uploads):
    if kind == "legacy" and not uploads:
        return []
    if kind == "video" and len(uploads) == 1:
        return [video(uploads[0])]
    if not ((kind in ("photo", "link") and len(uploads) == 1)
            or (kind == "carousel" and 2 <= len(uploads) <= 5)):
        raise ValueError
    files = []
    for upload in uploads:
        if upload.size > 2 * 1024**2:
            raise ValueError
        try:
            with Image.open(upload, formats=["JPEG", "PNG", "WEBP"]) as image:
                if image.width * image.height > 16000000 or image.is_animated:
                    raise ValueError
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError from exc
        file = compress_upload(upload, max_dimension=1920)
        if not file:
            raise ValueError
        files.append(file)
    return files


def create(rows, files, **fields):
    paths = []
    try:
        for file in files:
            paths.append(default_storage.save("campaigns/" + file.name, file))
        return rows.create(media_files=paths, **fields)
    except Exception:
        for path in paths:
            default_storage.delete(path)
        raise


def urls(request, ad):
    return [request.build_absolute_uri(default_storage.url(path)) for path in ad.media_files]
