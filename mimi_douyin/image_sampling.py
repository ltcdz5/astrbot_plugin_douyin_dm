from __future__ import annotations

from io import BytesIO
from math import ceil

from PIL import Image, ImageOps


ANIMATED_SAMPLE_FRAMES = 6
SAMPLE_CELL_EDGE = 512


def _frame_indexes(frame_count, limit):
    if frame_count <= limit:
        return list(range(frame_count))
    if limit <= 1:
        return [frame_count // 2]
    return sorted({round(index * (frame_count - 1) / (limit - 1))
                   for index in range(limit)})


def _flatten(frame):
    rgba = frame.convert("RGBA")
    background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    return Image.alpha_composite(background, rgba).convert("RGB")


def sampled_image(raw_bytes, *, max_frames=ANIMATED_SAMPLE_FRAMES,
                  cell_edge=SAMPLE_CELL_EDGE):
    with Image.open(BytesIO(raw_bytes)) as opened:
        animated = bool(getattr(opened, "is_animated", False)
                        and getattr(opened, "n_frames", 1) > 1)
        if not animated:
            return ImageOps.exif_transpose(opened).convert("RGB"), 1, False
        frames = []
        for index in _frame_indexes(opened.n_frames, max_frames):
            opened.seek(index)
            frame = _flatten(opened)
            frame.thumbnail((cell_edge, cell_edge), Image.Resampling.LANCZOS)
            frames.append(frame)
    columns = 2
    rows = ceil(len(frames) / columns)
    sheet = Image.new("RGB", (cell_edge * columns, cell_edge * rows),
                      (255, 255, 255))
    for index, frame in enumerate(frames):
        x = (index % columns) * cell_edge + (cell_edge - frame.width) // 2
        y = (index // columns) * cell_edge + (cell_edge - frame.height) // 2
        sheet.paste(frame, (x, y))
    return sheet, len(frames), True
