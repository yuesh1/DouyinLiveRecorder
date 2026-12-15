from __future__ import annotations

import re
import sqlite3
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.nas_archive import NasArchive


def finalize_native_recording(
    archive: NasArchive,
    output: str,
    platform: str,
    anchor: str,
    *,
    ip: str | None = None,
    to_mp4: bool,
    to_h264: bool,
    delete_original: bool,
    logger,
) -> None:
    """Hand closed FFmpeg outputs to the archive, after any required conversion."""
    template = Path(output)
    if template.stem.endswith("_%03d"):
        prefix = template.stem.removesuffix("%03d")
        segment = re.compile(rf"{re.escape(prefix)}\d{{3,}}{re.escape(template.suffix)}")
        sources = sorted(path for path in template.parent.iterdir() if segment.fullmatch(path.name))
    else:
        sources = [template]

    for source in sources:
        try:
            finished = source
            if to_mp4 and source.suffix.lower() in {".ts", ".flv", ".mkv"}:
                finished = source.with_suffix(".mp4")
                temporary = source.with_suffix(".converting.mp4")
                video_options = ["-c:v", "copy"]
                if to_h264:
                    video_options = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
                subprocess.run(
                    ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source),
                     *video_options, "-c:a", "copy", "-movflags", "+faststart", str(temporary)],
                    check=True,
                )
                temporary.replace(finished)
            archive.publish(finished, platform, anchor, ip=ip)
            if delete_original and finished != source:
                source.unlink()
        except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
            logger.error(f"NAS 成品交接失败，保留工作文件 {source}: {exc}")
