"""Create a review copy with an opening title, keeping the original audio and timeline."""
from hashlib import file_digest
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock

from PIL import Image, ImageDraw

from .shorts_renderer import SANS_FONT_CANDIDATES, ShortsRenderError, _find_font, _wrap_by_pixel_width

_RENDER_LOCK = Lock()
MAX_TITLE = 22


def _title_image(title, width):
    image = Image.new("RGBA", (width, width // 2))
    draw = ImageDraw.Draw(image)
    for percent in range(11, 5, -1):
        font = _find_font(SANS_FONT_CANDIDATES, max(12, width * percent // 100))
        lines = _wrap_by_pixel_width(draw, title, font, width * 76 // 100)
        if len(lines) <= 2:
            break
    else:
        raise ValueError("첫 화면 제목을 더 짧게 입력해 주세요.")
    text = "\n".join(lines)
    spacing = width // 45
    left, top, right, bottom = draw.multiline_textbbox((0, 0), text, font=font, spacing=spacing, align="center")
    x, y = width * 46 // 100, image.height // 2
    w, h = (right - left) // 2 + width // 20, (bottom - top) // 2 + width // 20
    draw.rounded_rectangle((x - w, y - h, x + w, y + h), radius=width // 30, fill=(15, 26, 46, 235))
    draw.multiline_text((x - w + width // 20 - left, y - h + width // 20 - top), text,
                        font=font, spacing=spacing, align="center", fill="white")
    return image


def _render(source, title, output):
    from imageio_ffmpeg import get_ffmpeg_exe

    ffmpeg = [get_ffmpeg_exe(), "-nostdin", "-loglevel", "error", "-threads", "2",
              "-protocol_whitelist", "file", "-i", str(source)]
    frame = output.with_name("frame.png")
    overlay = output.with_name("title.png")
    scale = "scale=w='min(iw,1080)':h='min(ih,1920)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    subprocess.run([*ffmpeg, "-vf", scale, "-frames:v", "1", str(frame)],
                   check=True, timeout=15, capture_output=True)
    with Image.open(frame) as first:
        _title_image(title, first.width).save(overlay)
    filters = f"[0:v:0]{scale}[base];[base][1:v]overlay=0:(H-h)*0.42:enable='lt(t,1.8)'[out]"
    subprocess.run([*ffmpeg, "-i", str(overlay), "-filter_complex_threads", "1",
                    "-filter_complex", filters, "-map", "[out]", "-map", "0:a:0?",
                    "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "21",
                    "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(output)],
                   check=True, timeout=85, capture_output=True)


def opening_copy(store, asset, source_hash, title):
    title = " ".join(title.split())
    if not title or len(title) > MAX_TITLE or not title.isprintable() or any(c in title for c in "<>"):
        raise ValueError("첫 화면 제목은 1~22자로 입력해 주세요.")
    if not _RENDER_LOCK.acquire(blocking=False):
        raise ValueError("다른 쇼츠를 준비 중입니다. 잠시 후 다시 시도해 주세요.")
    try:
        for item in store.list_assets():
            if item.source_sha256 == source_hash and item.opening_title == title:
                with item.path.open("rb") as cached:
                    if file_digest(cached, "sha256").hexdigest() == item.sha256:
                        return item
        with TemporaryDirectory(prefix="tak-opening-") as directory:
            output = Path(directory) / "review.mp4"
            _render(asset.path, title, output)
            with output.open("rb") as video:
                return store.save_stream(video, output.stat().st_size, asset.filename,
                                         source_sha256=source_hash, opening_title=title)
    except (ImportError, OSError, RuntimeError, ShortsRenderError, subprocess.SubprocessError) as error:
        raise ValueError("첫 화면 제목을 넣지 못했습니다. MP4를 확인하거나 제목을 비우고 다시 검토하세요.") from error
    finally:
        _RENDER_LOCK.release()
