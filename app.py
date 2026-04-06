from __future__ import annotations

import argparse
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning, message=".*'cgi' is deprecated.*")
import cgi
import io
import json
import mimetypes
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Iterable
from urllib.parse import quote, urlparse, unquote
from uuid import uuid4
import zipfile

from PIL import Image, ImageOps, UnidentifiedImageError


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
OUTPUTS_DIR = APP_DIR / "outputs"
RUNTIME_DIR = APP_DIR / "runtime"
UPLOADS_DIR = RUNTIME_DIR / "uploads"
TEMP_DIR = RUNTIME_DIR / "temp"

MAX_IMAGE_BYTES = 400 * 1024

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}

VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".avi",
    ".mkv",
    ".webm",
}

PAGE_ROUTES = {
    "/": "index.html",
    "/image-watermark": "image-watermark.html",
    "/image-resize": "image-resize.html",
    "/nine-grid": "nine-grid.html",
    "/video-watermark": "video-watermark.html",
}

POSITION_CHOICES = [
    ("左上", "top-left"),
    ("上中", "top-center"),
    ("右上", "top-right"),
    ("左中", "center-left"),
    ("正中", "center"),
    ("右中", "center-right"),
    ("左下", "bottom-left"),
    ("下中", "bottom-center"),
    ("右下", "bottom-right"),
]
POSITION_VALUES = {value for _, value in POSITION_CHOICES}
GRID_NAME_BY_INDEX = {
    1: "top-left",
    2: "top-center",
    3: "top-right",
    4: "center-left",
    5: "center",
    6: "center-right",
    7: "bottom-left",
    8: "bottom-center",
    9: "bottom-right",
}


@dataclass(slots=True)
class BatchReport:
    total: int = 0
    processed: int = 0
    failed: int = 0
    skipped: int = 0
    logs: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def log(self, message: str) -> None:
        self.logs.append(message)


@dataclass(slots=True)
class ImageWatermarkOptions:
    position: str
    scale_percent: int
    opacity_percent: int
    margin: int


@dataclass(slots=True)
class VideoWatermarkOptions:
    position: str
    scale_percent: int
    opacity_percent: int
    margin: int


def ensure_runtime_dirs() -> None:
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)


def timestamp_token() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6]


def create_job_paths(kind: str) -> tuple[str, Path, Path]:
    job_id = f"{timestamp_token()}-{kind}"
    upload_dir = UPLOADS_DIR / job_id
    output_dir = OUTPUTS_DIR / job_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    return job_id, upload_dir, output_dir


def sanitize_relative_upload_name(raw_name: str | None, fallback: str) -> Path:
    name = raw_name or fallback
    normalized = name.replace("\\", "/")
    pure_path = PurePosixPath(normalized)
    safe_parts = [part for part in pure_path.parts if part not in {"", ".", ".."}]
    if not safe_parts:
        return Path(fallback)
    return Path(*safe_parts)


def make_unique_path(path: Path) -> Path:
    if not path.exists():
        return path

    candidate_index = 2
    while True:
        candidate = path.with_name(f"{path.stem}_{candidate_index}{path.suffix}")
        if not candidate.exists():
            return candidate
        candidate_index += 1


def get_field_items(form: cgi.FieldStorage, name: str) -> list[cgi.FieldStorage]:
    if name not in form:
        return []
    item = form[name]
    if isinstance(item, list):
        return item
    return [item]


def get_text_value(form: cgi.FieldStorage, name: str, default: str = "") -> str:
    items = get_field_items(form, name)
    if not items:
        return default
    value = items[0].value
    return str(value).strip()


def save_uploaded_files(
    form: cgi.FieldStorage,
    field_name: str,
    upload_dir: Path,
    allowed_extensions: set[str],
) -> list[Path]:
    saved_files: list[Path] = []
    for index, item in enumerate(get_field_items(form, field_name), start=1):
        if not getattr(item, "filename", None):
            continue

        relative_name = sanitize_relative_upload_name(item.filename, f"upload_{index}")
        if relative_name.suffix.lower() not in allowed_extensions:
            continue

        destination = make_unique_path(upload_dir / relative_name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as file_handle:
            shutil.copyfileobj(item.file, file_handle)
        saved_files.append(destination)

    return sorted(saved_files)


def save_single_uploaded_file(
    form: cgi.FieldStorage,
    field_name: str,
    upload_dir: Path,
    allowed_extensions: set[str],
) -> Path:
    files = save_uploaded_files(form, field_name, upload_dir, allowed_extensions)
    if not files:
        raise ValueError("缺少必需文件上传。")
    return files[0]


def build_source_metadata(image: Image.Image) -> dict[str, bytes]:
    save_kwargs: dict[str, bytes] = {}
    exif = image.getexif()
    if 274 in exif:
        del exif[274]
    if exif:
        save_kwargs["exif"] = exif.tobytes()

    icc_profile = image.info.get("icc_profile")
    if icc_profile:
        save_kwargs["icc_profile"] = icc_profile
    return save_kwargs


def flatten_to_rgb(image: Image.Image) -> Image.Image:
    if image.mode == "RGB":
        return image
    rgba = image.convert("RGBA")
    background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    return Image.alpha_composite(background, rgba).convert("RGB")


def encode_jpeg_bytes(image: Image.Image, quality: int, subsampling: int) -> bytes:
    buffer = io.BytesIO()
    image.save(
        buffer,
        format="JPEG",
        quality=quality,
        optimize=True,
        progressive=True,
        subsampling=subsampling,
    )
    return buffer.getvalue()


def choose_best_jpeg_bytes(image: Image.Image, max_bytes: int = MAX_IMAGE_BYTES) -> tuple[bytes, int, int]:
    rgb_image = flatten_to_rgb(image)
    best_payload: tuple[bytes, int, int] | None = None

    for subsampling in (0, 1, 2):
        low = 35
        high = 100
        best_for_subsampling: tuple[bytes, int, int] | None = None

        while low <= high:
            quality = (low + high) // 2
            payload = encode_jpeg_bytes(rgb_image, quality, subsampling)
            if len(payload) <= max_bytes:
                best_for_subsampling = (payload, quality, subsampling)
                low = quality + 1
            else:
                high = quality - 1

        if best_for_subsampling:
            return best_for_subsampling

    smallest_payload = None
    for quality in range(34, 9, -2):
        payload = encode_jpeg_bytes(rgb_image, quality, 2)
        if len(payload) <= max_bytes:
            return payload, quality, 2
        if smallest_payload is None or len(payload) < len(smallest_payload[0]):
            smallest_payload = (payload, quality, 2)

    assert smallest_payload is not None
    return smallest_payload


def save_best_jpeg(image: Image.Image, output_path: Path, max_bytes: int = MAX_IMAGE_BYTES) -> tuple[int, int]:
    payload, quality, _ = choose_best_jpeg_bytes(image, max_bytes=max_bytes)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return len(payload), quality


def classify_ratio(width: int, height: int) -> tuple[str, tuple[int, int]] | None:
    ratio = width / height
    if abs(ratio - 1.0) <= 0.03:
        return "1:1", (800, 800)
    if abs(ratio - (16 / 9)) <= 0.03:
        return "16:9", (1920, 1080)
    return None


def scale_watermark(
    base_size: tuple[int, int],
    watermark_image: Image.Image,
    scale_percent: int,
    margin: int,
) -> Image.Image:
    base_width, base_height = base_size
    max_width = max(1, base_width - margin * 2)
    max_height = max(1, base_height - margin * 2)
    target_width = max(1, min(max_width, int(base_width * scale_percent / 100)))
    ratio = target_width / watermark_image.width
    target_height = max(1, int(watermark_image.height * ratio))

    if target_height > max_height:
        ratio = max_height / watermark_image.height
        target_width = max(1, int(watermark_image.width * ratio))
        target_height = max_height

    return watermark_image.resize((target_width, target_height), Image.Resampling.LANCZOS)


def apply_opacity(watermark_image: Image.Image, opacity_percent: int) -> Image.Image:
    watermark_copy = watermark_image.copy()
    if opacity_percent >= 100:
        return watermark_copy

    factor = max(0.0, min(1.0, opacity_percent / 100))
    alpha_channel = watermark_copy.getchannel("A")
    alpha_channel = alpha_channel.point(lambda pixel: int(pixel * factor))
    watermark_copy.putalpha(alpha_channel)
    return watermark_copy


def calculate_position(
    base_size: tuple[int, int],
    overlay_size: tuple[int, int],
    position: str,
    margin: int,
) -> tuple[int, int]:
    base_width, base_height = base_size
    overlay_width, overlay_height = overlay_size

    x_map = {
        "left": margin,
        "center": max(0, (base_width - overlay_width) // 2),
        "right": max(0, base_width - overlay_width - margin),
    }
    y_map = {
        "top": margin,
        "center": max(0, (base_height - overlay_height) // 2),
        "bottom": max(0, base_height - overlay_height - margin),
    }

    if position == "center":
        return x_map["center"], y_map["center"]

    vertical, horizontal = position.split("-")
    return x_map[horizontal], y_map[vertical]


def save_watermarked_image(
    source_path: Path,
    source_root: Path,
    output_root: Path,
    watermark_image: Image.Image,
    options: ImageWatermarkOptions,
) -> Path:
    destination = output_root / source_path.relative_to(source_root)
    destination.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(source_path) as source:
        transposed = ImageOps.exif_transpose(source)
        base_image = transposed.convert("RGBA")
        save_kwargs = build_source_metadata(source)

    prepared_watermark = scale_watermark(base_image.size, watermark_image, options.scale_percent, options.margin)
    prepared_watermark = apply_opacity(prepared_watermark, options.opacity_percent)
    paste_position = calculate_position(
        base_image.size,
        prepared_watermark.size,
        options.position,
        options.margin,
    )

    result_image = base_image.copy()
    result_image.alpha_composite(prepared_watermark, dest=paste_position)
    suffix = destination.suffix.lower()

    if suffix in {".jpg", ".jpeg"}:
        flatten_to_rgb(result_image).save(destination, quality=95, subsampling=0, **save_kwargs)
    elif suffix == ".png":
        result_image.save(destination, compress_level=6, **save_kwargs)
    elif suffix == ".webp":
        result_image.save(destination, quality=95, method=6, **save_kwargs)
    elif suffix == ".bmp":
        flatten_to_rgb(result_image).save(destination)
    else:
        result_image.save(destination, **save_kwargs)

    return destination


def batch_image_watermark(
    image_paths: Iterable[Path],
    source_root: Path,
    output_root: Path,
    watermark_path: Path,
    options: ImageWatermarkOptions,
) -> BatchReport:
    image_list = sorted(image_paths)
    report = BatchReport(total=len(image_list))

    with Image.open(watermark_path) as watermark_source:
        watermark_image = ImageOps.exif_transpose(watermark_source).convert("RGBA")

    for index, source_path in enumerate(image_list, start=1):
        try:
            destination = save_watermarked_image(source_path, source_root, output_root, watermark_image, options)
            report.processed += 1
            report.log(f"[{index}/{report.total}] 已生成 {destination.relative_to(output_root)}")
        except UnidentifiedImageError:
            report.failed += 1
            report.failures.append(f"{source_path.name}: 不是可识别的图片")
        except Exception as exc:  # noqa: BLE001
            report.failed += 1
            report.failures.append(f"{source_path.name}: {exc}")

    if report.failed:
        for failure in report.failures:
            report.log(f"失败: {failure}")
    report.log(f"处理完成，成功 {report.processed} 张，失败 {report.failed} 张。")
    return report


def batch_resize_images(
    image_paths: Iterable[Path],
    source_root: Path,
    output_root: Path,
) -> BatchReport:
    image_list = sorted(image_paths)
    report = BatchReport(total=len(image_list))

    for index, source_path in enumerate(image_list, start=1):
        try:
            with Image.open(source_path) as source:
                transposed = ImageOps.exif_transpose(source)
                classification = classify_ratio(transposed.width, transposed.height)
                if classification is None:
                    report.skipped += 1
                    report.log(f"[{index}/{report.total}] 跳过 {source_path.name}，不是 1:1 或 16:9。")
                    continue

                ratio_name, target_size = classification
                fitted = ImageOps.fit(transposed, target_size, method=Image.Resampling.LANCZOS)
                destination = (output_root / source_path.relative_to(source_root)).with_suffix(".jpg")
                size_bytes, quality = save_best_jpeg(fitted, destination)
                report.processed += 1
                report.log(
                    f"[{index}/{report.total}] {source_path.name} -> {destination.relative_to(output_root)} "
                    f"({ratio_name}, {target_size[0]}x{target_size[1]}, {size_bytes // 1024}KB, Q{quality})"
                )
        except UnidentifiedImageError:
            report.failed += 1
            report.failures.append(f"{source_path.name}: 不是可识别的图片")
        except Exception as exc:  # noqa: BLE001
            report.failed += 1
            report.failures.append(f"{source_path.name}: {exc}")

    if report.failed:
        for failure in report.failures:
            report.log(f"失败: {failure}")
    report.log(
        f"处理完成，成功 {report.processed} 张，跳过 {report.skipped} 张，失败 {report.failed} 张。"
    )
    return report


def build_nine_grid(image_path: Path, output_root: Path) -> tuple[BatchReport, Path]:
    report = BatchReport(total=1)
    with Image.open(image_path) as source:
        transposed = ImageOps.exif_transpose(source)
        base_square = ImageOps.fit(transposed, (2400, 2400), method=Image.Resampling.LANCZOS)

    manifest_lines = [
        "九宫格顺序：",
        "01 02 03",
        "04 05 06",
        "07 08 09",
    ]

    preview_tile_size = 320
    preview_gap = 18
    preview_padding = 20
    preview_canvas_size = preview_tile_size * 3 + preview_gap * 2 + preview_padding * 2
    preview_canvas = Image.new("RGB", (preview_canvas_size, preview_canvas_size), (251, 248, 243))

    tile_index = 1
    for row in range(3):
        for column in range(3):
            left = column * 800
            top = row * 800
            tile = base_square.crop((left, top, left + 800, top + 800))
            tile_name = f"{tile_index:02d}_{GRID_NAME_BY_INDEX[tile_index]}.jpg"
            destination = output_root / tile_name
            size_bytes, quality = save_best_jpeg(tile, destination)
            report.log(f"{tile_name} 已生成 ({size_bytes // 1024}KB, Q{quality})")

            # 结果预览展示一张完整九宫格合成图，而不是把 9 张切图逐张列出来。
            preview_tile = tile.resize((preview_tile_size, preview_tile_size), Image.Resampling.LANCZOS)
            preview_x = preview_padding + column * (preview_tile_size + preview_gap)
            preview_y = preview_padding + row * (preview_tile_size + preview_gap)
            preview_canvas.paste(flatten_to_rgb(preview_tile), (preview_x, preview_y))
            tile_index += 1

    manifest_path = output_root / "README.txt"
    manifest_path.write_text("\n".join(manifest_lines), encoding="utf-8")
    preview_path = output_root / "nine-grid-preview.jpg"
    preview_canvas.save(preview_path, format="JPEG", quality=95, optimize=True, progressive=True)
    report.processed = 9
    report.log("九宫格拆分完成，9 张图片都为 800x800 JPG，并尽量保持在 400KB 以内。")
    return report, preview_path


def ffprobe_video_size(video_path: Path) -> tuple[int, int]:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "json",
        str(video_path),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, check=True)
    payload = json.loads(completed.stdout)
    streams = payload.get("streams") or []
    if not streams:
        raise ValueError("无法读取视频尺寸。")
    width = int(streams[0]["width"])
    height = int(streams[0]["height"])
    return width, height


def render_video_watermark(
    source_video: Path,
    source_root: Path,
    output_root: Path,
    watermark_path: Path,
    options: VideoWatermarkOptions,
) -> tuple[Path, str]:
    width, height = ffprobe_video_size(source_video)
    with Image.open(watermark_path) as watermark_source:
        watermark_image = ImageOps.exif_transpose(watermark_source).convert("RGBA")

    prepared_watermark = scale_watermark((width, height), watermark_image, options.scale_percent, options.margin)
    prepared_watermark = apply_opacity(prepared_watermark, options.opacity_percent)
    position = calculate_position((width, height), prepared_watermark.size, options.position, options.margin)

    temp_watermark_path = TEMP_DIR / f"{uuid4().hex}.png"
    prepared_watermark.save(temp_watermark_path)

    relative_output = source_video.relative_to(source_root).with_suffix(".mp4")
    destination = output_root / relative_output
    destination.parent.mkdir(parents=True, exist_ok=True)

    filter_complex = f"[0:v][1:v]overlay={position[0]}:{position[1]}:format=auto[v]"
    base_command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source_video),
        "-i",
        str(temp_watermark_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-crf",
        "18",
        "-preset",
        "medium",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
    ]

    audio_note = "音频流已原样复制。"
    try:
        subprocess.run(base_command + ["-c:a", "copy", str(destination)], check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError:
        subprocess.run(
            base_command + ["-c:a", "aac", "-b:a", "320k", str(destination)],
            check=True,
            capture_output=True,
            text=True,
        )
        audio_note = "音频已保留，因封装兼容性使用 AAC 重新封装。"
    finally:
        temp_watermark_path.unlink(missing_ok=True)

    return destination, audio_note


def batch_video_watermark(
    video_paths: Iterable[Path],
    source_root: Path,
    output_root: Path,
    watermark_path: Path,
    options: VideoWatermarkOptions,
) -> BatchReport:
    video_list = sorted(video_paths)
    report = BatchReport(total=len(video_list))

    for index, source_path in enumerate(video_list, start=1):
        try:
            destination, audio_note = render_video_watermark(
                source_path,
                source_root,
                output_root,
                watermark_path,
                options,
            )
            report.processed += 1
            report.log(
                f"[{index}/{report.total}] 已生成 {destination.relative_to(output_root)}，{audio_note}"
            )
        except Exception as exc:  # noqa: BLE001
            report.failed += 1
            report.failures.append(f"{source_path.name}: {exc}")

    if report.failed:
        for failure in report.failures:
            report.log(f"失败: {failure}")
    report.log(f"处理完成，成功 {report.processed} 个视频，失败 {report.failed} 个。")
    return report


def make_zip_archive(output_dir: Path) -> str:
    archive_path = output_dir.with_suffix(".zip")
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file_path in sorted(output_dir.rglob("*")):
            if file_path.is_file():
                relative_path = file_path.relative_to(output_dir)
                archive.write(file_path, relative_path)
    return f"/outputs/{archive_path.name}"


def build_output_url(file_path: Path) -> str:
    relative_path = file_path.relative_to(OUTPUTS_DIR).as_posix()
    return f"/outputs/{quote(relative_path, safe='/')}"


def collect_preview_items(
    output_dir: Path,
    *,
    allowed_extensions: set[str],
    item_type: str,
    max_items: int,
) -> tuple[list[dict[str, str]], int]:
    previewable_files = sorted(
        file_path
        for file_path in output_dir.rglob("*")
        if file_path.is_file() and file_path.suffix.lower() in allowed_extensions
    )
    items = [
        {
            "name": file_path.relative_to(output_dir).as_posix(),
            "type": item_type,
            "url": build_output_url(file_path),
        }
        for file_path in previewable_files[:max_items]
    ]
    return items, len(previewable_files)


def build_api_response(
    *,
    job_id: str,
    output_dir: Path,
    report: BatchReport,
    zip_url: str | None,
    message: str,
    previews: list[dict[str, str]] | None = None,
    preview_total: int = 0,
) -> dict[str, object]:
    return {
        "ok": True,
        "jobId": job_id,
        "outputDir": str(output_dir),
        "zipUrl": zip_url,
        "message": message,
        "summary": {
            "total": report.total,
            "processed": report.processed,
            "skipped": report.skipped,
            "failed": report.failed,
        },
        "logs": report.logs,
        "failures": report.failures,
        "previews": previews or [],
        "previewTotal": preview_total,
    }


def parse_image_watermark_options(form: cgi.FieldStorage) -> ImageWatermarkOptions:
    position = get_text_value(form, "position", "bottom-right")
    scale_percent = int(get_text_value(form, "scale_percent", "20"))
    opacity_percent = int(get_text_value(form, "opacity_percent", "60"))
    margin = int(get_text_value(form, "margin", "24"))
    validate_position_and_numbers(position, scale_percent, opacity_percent, margin)
    return ImageWatermarkOptions(
        position=position,
        scale_percent=scale_percent,
        opacity_percent=opacity_percent,
        margin=margin,
    )


def parse_video_watermark_options(form: cgi.FieldStorage) -> VideoWatermarkOptions:
    position = get_text_value(form, "position", "bottom-right")
    scale_percent = int(get_text_value(form, "scale_percent", "14"))
    opacity_percent = int(get_text_value(form, "opacity_percent", "68"))
    margin = int(get_text_value(form, "margin", "24"))
    validate_position_and_numbers(position, scale_percent, opacity_percent, margin)
    return VideoWatermarkOptions(
        position=position,
        scale_percent=scale_percent,
        opacity_percent=opacity_percent,
        margin=margin,
    )


def validate_position_and_numbers(position: str, scale_percent: int, opacity_percent: int, margin: int) -> None:
    if position not in POSITION_VALUES:
        raise ValueError("位置参数无效。")
    if not 1 <= scale_percent <= 100:
        raise ValueError("水印比例必须在 1 到 100 之间。")
    if not 0 <= opacity_percent <= 100:
        raise ValueError("透明度必须在 0 到 100 之间。")
    if margin < 0:
        raise ValueError("边距不能小于 0。")


def remove_path_quietly(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


class ToolboxRequestHandler(BaseHTTPRequestHandler):
    server_version = "MediaToolbox/1.0"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        request_path = unquote(parsed.path)

        if request_path.startswith("/outputs/"):
            relative_path = request_path.removeprefix("/outputs/")
            safe_path = sanitize_relative_upload_name(relative_path, "invalid")
            target = OUTPUTS_DIR / safe_path
            self.serve_file(target)
            return

        if request_path.startswith("/static/"):
            relative_path = request_path.removeprefix("/static/")
            safe_path = sanitize_relative_upload_name(relative_path, "invalid")
            target = STATIC_DIR / safe_path
            self.serve_file(target)
            return

        page_name = PAGE_ROUTES.get(request_path)
        if page_name:
            self.serve_file(STATIC_DIR / page_name)
            return

        self.send_json({"ok": False, "error": "页面不存在。"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/image-watermark":
            self.handle_image_watermark()
            return
        if parsed.path == "/api/image-resize":
            self.handle_image_resize()
            return
        if parsed.path == "/api/nine-grid":
            self.handle_nine_grid()
            return
        if parsed.path == "/api/video-watermark":
            self.handle_video_watermark()
            return
        if parsed.path == "/api/open-output":
            self.handle_open_output()
            return

        self.send_json({"ok": False, "error": "接口不存在。"}, status=HTTPStatus.NOT_FOUND)

    def parse_form_data(self) -> cgi.FieldStorage:
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            raise ValueError("请求必须使用 multipart/form-data。")

        environ = {
            "REQUEST_METHOD": "POST",
            "CONTENT_TYPE": content_type,
            "CONTENT_LENGTH": self.headers.get("Content-Length", "0"),
        }
        return cgi.FieldStorage(
            fp=self.rfile,
            headers=self.headers,
            environ=environ,
            keep_blank_values=True,
        )

    def read_json_body(self) -> dict[str, object]:
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length) if content_length else b"{}"
        return json.loads(raw_body.decode("utf-8"))

    def serve_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self.send_json({"ok": False, "error": "文件不存在。"}, status=HTTPStatus.NOT_FOUND)
            return

        payload = path.read_bytes()
        content_type, _ = mimetypes.guess_type(path.name)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, payload: dict[str, object], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_image_watermark(self) -> None:
        try:
            form = self.parse_form_data()
            options = parse_image_watermark_options(form)
            job_id, upload_dir, output_dir = create_job_paths("image-watermark")
            try:
                image_paths = save_uploaded_files(form, "images", upload_dir / "images", IMAGE_EXTENSIONS)
                if not image_paths:
                    raise ValueError("请先选择至少一张图片。")
                watermark_path = save_single_uploaded_file(
                    form,
                    "watermark",
                    upload_dir / "watermark",
                    IMAGE_EXTENSIONS,
                )
                report = batch_image_watermark(
                    image_paths=image_paths,
                    source_root=upload_dir / "images",
                    output_root=output_dir,
                    watermark_path=watermark_path,
                    options=options,
                )
                zip_url = make_zip_archive(output_dir)
                previews, preview_total = collect_preview_items(
                    output_dir,
                    allowed_extensions=IMAGE_EXTENSIONS,
                    item_type="image",
                    max_items=8,
                )
                self.send_json(
                    build_api_response(
                        job_id=job_id,
                        output_dir=output_dir,
                        report=report,
                        zip_url=zip_url,
                        message="图片批量加水印已完成。",
                        previews=previews,
                        preview_total=preview_total,
                    )
                )
            finally:
                remove_path_quietly(upload_dir)
        except Exception as exc:  # noqa: BLE001
            self.send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def handle_image_resize(self) -> None:
        try:
            form = self.parse_form_data()
            job_id, upload_dir, output_dir = create_job_paths("image-resize")
            try:
                image_paths = save_uploaded_files(form, "images", upload_dir / "images", IMAGE_EXTENSIONS)
                if not image_paths:
                    raise ValueError("请先选择至少一张图片。")
                report = batch_resize_images(
                    image_paths=image_paths,
                    source_root=upload_dir / "images",
                    output_root=output_dir,
                )
                zip_url = make_zip_archive(output_dir)
                previews, preview_total = collect_preview_items(
                    output_dir,
                    allowed_extensions={".jpg", ".jpeg"},
                    item_type="image",
                    max_items=8,
                )
                self.send_json(
                    build_api_response(
                        job_id=job_id,
                        output_dir=output_dir,
                        report=report,
                        zip_url=zip_url,
                        message="图片尺寸与大小批处理已完成。",
                        previews=previews,
                        preview_total=preview_total,
                    )
                )
            finally:
                remove_path_quietly(upload_dir)
        except Exception as exc:  # noqa: BLE001
            self.send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def handle_nine_grid(self) -> None:
        try:
            form = self.parse_form_data()
            job_id, upload_dir, output_dir = create_job_paths("nine-grid")
            try:
                image_path = save_single_uploaded_file(form, "image", upload_dir / "image", IMAGE_EXTENSIONS)
                report, preview_path = build_nine_grid(image_path=image_path, output_root=output_dir)
                zip_url = make_zip_archive(output_dir)
                previews = [
                    {
                        "name": "完整九宫格预览",
                        "type": "image",
                        "url": build_output_url(preview_path),
                    }
                ]
                preview_total = 1
                self.send_json(
                    build_api_response(
                        job_id=job_id,
                        output_dir=output_dir,
                        report=report,
                        zip_url=zip_url,
                        message="九宫格拆分已完成。",
                        previews=previews,
                        preview_total=preview_total,
                    )
                )
            finally:
                remove_path_quietly(upload_dir)
        except Exception as exc:  # noqa: BLE001
            self.send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def handle_video_watermark(self) -> None:
        try:
            form = self.parse_form_data()
            options = parse_video_watermark_options(form)
            job_id, upload_dir, output_dir = create_job_paths("video-watermark")
            try:
                video_paths = save_uploaded_files(form, "videos", upload_dir / "videos", VIDEO_EXTENSIONS)
                if not video_paths:
                    raise ValueError("请先选择至少一个视频文件。")
                watermark_path = save_single_uploaded_file(
                    form,
                    "watermark",
                    upload_dir / "watermark",
                    IMAGE_EXTENSIONS,
                )
                report = batch_video_watermark(
                    video_paths=video_paths,
                    source_root=upload_dir / "videos",
                    output_root=output_dir,
                    watermark_path=watermark_path,
                    options=options,
                )
                previews, preview_total = collect_preview_items(
                    output_dir,
                    allowed_extensions={".mp4", ".mov", ".m4v", ".webm"},
                    item_type="video",
                    max_items=4,
                )
                self.send_json(
                    build_api_response(
                        job_id=job_id,
                        output_dir=output_dir,
                        report=report,
                        zip_url=None,
                        message="视频批量加水印已完成，原视频未改动。",
                        previews=previews,
                        preview_total=preview_total,
                    )
                )
            finally:
                remove_path_quietly(upload_dir)
        except Exception as exc:  # noqa: BLE001
            self.send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def handle_open_output(self) -> None:
        try:
            payload = self.read_json_body()
            job_id = str(payload.get("jobId", "")).strip()
            if not job_id:
                raise ValueError("缺少 jobId。")
            target_dir = OUTPUTS_DIR / sanitize_relative_upload_name(job_id, "invalid")
            if not target_dir.exists():
                raise ValueError("输出目录不存在。")
            subprocess.Popen(["open", str(target_dir)])
            self.send_json({"ok": True, "message": "输出目录已打开。"})
        except Exception as exc:  # noqa: BLE001
            self.send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)


def find_free_port(preferred_port: int | None = None) -> int:
    if preferred_port:
        return preferred_port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本地媒体工具箱")
    parser.add_argument("--port", type=int, default=0, help="指定端口，默认自动选择")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    return parser


def main() -> int:
    ensure_runtime_dirs()
    args = build_arg_parser().parse_args()
    port = find_free_port(args.port or None)
    server = ThreadingHTTPServer(("127.0.0.1", port), ToolboxRequestHandler)
    url = f"http://127.0.0.1:{port}"

    print(f"媒体工具箱已启动: {url}")
    print("按 Ctrl+C 可停止服务。")

    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
    finally:
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
