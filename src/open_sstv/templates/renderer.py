# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-function template renderer for the v0.3 compositor.

Entry point
───────────
``render_template(template, qso_state, app_config, tx_context) → PIL.Image``

The function is intentionally side-effect-free:

- No Qt imports.
- No filesystem reads (fonts are resolved via the ``fonts`` module before
  entering the render loop; image data arrives via TXContext).
- No clock access (now_utc defaults to ``datetime.datetime.now(utc)`` but
  callers may inject a fixed time for deterministic tests).

Layer compositing
─────────────────
Layers are rendered bottom→top onto an RGBA canvas at the target mode's
frame size.  Each layer is blended with ``Image.alpha_composite`` so
per-layer opacity is honoured correctly without special-casing.

Anchor / positioning
────────────────────
See ``model.py`` docstring for the full anchor semantics.  Summary:

    offset_x/y always inward from the anchor edge:
    - Left anchors (TL/CL/BL): positive x → right
    - Right anchors (TR/CR/BR): positive x → left
    - Center anchors (TC/C/BC): positive x → right
    - Top anchors (TL/TC/TR): positive y → down
    - Bottom anchors (BL/BC/BR): positive y → up
    - Center anchors (CL/C/CR): positive y → down
"""
from __future__ import annotations

import colorsys
import contextvars
import datetime
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING

import PIL.Image
import PIL.ImageDraw
import PIL.ImageFilter
import PIL.ImageFont

_log = logging.getLogger(__name__)

from open_sstv.image_io import upright
from open_sstv.templates.fonts import is_font_available, resolve_font_path
from open_sstv.templates.model import (
    GradientLayer,
    LayerBase,
    PatternLayer,
    PhotoLayer,
    QSOState,
    RectLayer,
    RxImageLayer,
    StationImageLayer,
    Template,
    TextLayer,
    TXContext,
)
from open_sstv.templates.tokens import resolve_text

if TYPE_CHECKING:
    from open_sstv.config.schema import AppConfig

# ---------------------------------------------------------------------------
# Allocation guard (v0.6.14 audit S-M5)
# ---------------------------------------------------------------------------

#: Largest intermediate image, as a multiple of the canvas area, that one
#: layer may allocate.  Legitimate layers stay well inside the canvas (a
#: bleed layout might reach 2–4×); a hostile or fat-fingered template
#: (shadow offset 4000, a 1×10000 photo cover-fitted into a wide box) asked
#: for gigabytes and got the whole app OOM-killed mid-TX.
MAX_INTERMEDIATE_CANVAS_MULT: float = 4.0

#: Pixel budget for the render in progress (set by ``render_template``).
#: A ContextVar, not a global, because remote compose renders on server
#: threads concurrently with the GUI.
_pixel_budget: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_pixel_budget", default=None
)


class OversizeLayerError(ValueError):
    """A layer asked for an intermediate image beyond the pixel budget."""


def _check_alloc(w: int, h: int, what: str) -> None:
    """Raise ``OversizeLayerError`` if a *w*×*h* image exceeds the budget."""
    budget = _pixel_budget.get()
    if budget is not None and w * h > budget:
        raise OversizeLayerError(
            f"{what} would be {w}×{h} px — over the "
            f"{MAX_INTERMEDIATE_CANVAS_MULT:g}× canvas limit"
        )


# ---------------------------------------------------------------------------
# Anchor geometry helpers
# ---------------------------------------------------------------------------


def _anchor_top_left(
    anchor: str,
    offset_x_pct: float,
    offset_y_pct: float,
    bbox_w: int,
    bbox_h: int,
    canvas_w: int,
    canvas_h: int,
) -> tuple[int, int]:
    """Compute the top-left pixel where a layer should be pasted.

    Returns
    -------
    tuple[int, int]
        (x, y) top-left corner of the layer bounding box on the canvas.
    """
    if anchor == "FILL":
        return (0, 0)

    ox = offset_x_pct / 100.0 * canvas_w
    oy = offset_y_pct / 100.0 * canvas_h

    if anchor in ("TL", "CL", "BL"):
        x = ox
    elif anchor in ("TC", "C", "BC"):
        x = canvas_w / 2.0 + ox - bbox_w / 2.0
    else:  # TR, CR, BR
        x = canvas_w - ox - bbox_w

    if anchor in ("TL", "TC", "TR"):
        y = oy
    elif anchor in ("CL", "C", "CR"):
        y = canvas_h / 2.0 + oy - bbox_h / 2.0
    else:  # BL, BC, BR
        y = canvas_h - oy - bbox_h

    return int(round(x)), int(round(y))


def _layer_bbox(
    layer: LayerBase, canvas_w: int, canvas_h: int
) -> tuple[int, int]:
    """Return (width, height) in pixels for a layer, respecting width/height_pct."""
    w = int((layer.width_pct / 100.0) * canvas_w) if layer.width_pct is not None else canvas_w
    h = int((layer.height_pct / 100.0) * canvas_h) if layer.height_pct is not None else canvas_h
    return max(1, w), max(1, h)


# ---------------------------------------------------------------------------
# Image fit helpers
# ---------------------------------------------------------------------------


def _fit_image(
    img: PIL.Image.Image,
    bbox_w: int,
    bbox_h: int,
    fit: str,
) -> PIL.Image.Image:
    """Scale/crop *img* to fit *bbox* according to *fit* mode.

    Returns an RGBA image exactly (bbox_w × bbox_h).
    """
    if img.mode != "RGBA":
        img = img.convert("RGBA")

    _check_alloc(bbox_w, bbox_h, "image layer box")
    if fit == "stretch":
        return img.resize((bbox_w, bbox_h), PIL.Image.LANCZOS)

    iw, ih = img.size
    if fit == "cover":
        # Crop the *source* to the box aspect, then resize straight to the
        # box.  Resizing first and cropping after built an intermediate as
        # wide as the photo's aspect demanded — a phone panorama in a
        # non-full-frame cover layer tripped the allocation guard and the
        # photo vanished from the transmitted image.
        box_aspect = bbox_w / bbox_h
        if iw / ih > box_aspect:
            cw = max(1, min(iw, int(round(ih * box_aspect))))
            cx = (iw - cw) // 2
            src = img.crop((cx, 0, cx + cw, ih))
        else:
            ch = max(1, min(ih, int(round(iw / box_aspect))))
            cy = (ih - ch) // 2
            src = img.crop((0, cy, iw, cy + ch))
        return src.resize((bbox_w, bbox_h), PIL.Image.LANCZOS)

    ratio = min(bbox_w / iw, bbox_h / ih)  # contain
    new_w = max(1, int(round(iw * ratio)))
    new_h = max(1, int(round(ih * ratio)))
    _check_alloc(new_w, new_h, "fitted image")
    resized = img.resize((new_w, new_h), PIL.Image.LANCZOS)

    # contain: letterbox / pillarbox with transparency
    out = PIL.Image.new("RGBA", (bbox_w, bbox_h), (0, 0, 0, 0))
    px = (bbox_w - new_w) // 2
    py = (bbox_h - new_h) // 2
    out.paste(resized, (px, py), resized)
    return out


# ---------------------------------------------------------------------------
# Pattern generation
# ---------------------------------------------------------------------------


def _make_pattern_tile(pattern_id: str, cell_px: int) -> PIL.Image.Image:
    """Return a small tileable RGBA image for the given pattern id."""
    size = max(2, cell_px)
    tile = PIL.Image.new("RGBA", (size * 2, size * 2), (0, 0, 0, 0))
    draw = PIL.ImageDraw.Draw(tile)

    if pattern_id == "checkered":
        draw.rectangle([0, 0, size - 1, size - 1], fill=(255, 255, 255, 255))
        draw.rectangle([size, size, size * 2 - 1, size * 2 - 1], fill=(255, 255, 255, 255))
    elif pattern_id == "diagonal_stripes":
        for i in range(size * 4):
            if (i // size) % 2 == 0:
                draw.line([(i - size * 2, 0), (i, size * 2)], fill=(255, 255, 255, 255))
    elif pattern_id == "dots":
        r = max(1, size // 3)
        cx, cy = size // 2, size // 2
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255, 255))
        cx2, cy2 = size + size // 2, size + size // 2
        draw.ellipse([cx2 - r, cy2 - r, cx2 + r, cy2 + r], fill=(255, 255, 255, 255))

    return tile


def _tile_pattern(tile: PIL.Image.Image, bbox_w: int, bbox_h: int) -> PIL.Image.Image:
    """Tile *tile* to cover a (bbox_w × bbox_h) region."""
    _check_alloc(bbox_w, bbox_h, "pattern layer box")
    out = PIL.Image.new("RGBA", (bbox_w, bbox_h), (0, 0, 0, 0))
    tw, th = tile.size
    for y in range(0, bbox_h, th):
        for x in range(0, bbox_w, tw):
            out.paste(tile, (x, y), tile)
    return out


# ---------------------------------------------------------------------------
# Gradient generation
# ---------------------------------------------------------------------------


def _make_gradient(
    bbox_w: int,
    bbox_h: int,
    from_color: tuple[int, int, int, int],
    to_color: tuple[int, int, int, int],
    angle_deg: float,
) -> PIL.Image.Image:
    """Generate a two-stop linear gradient image."""
    import numpy as np

    angle_rad = math.radians(angle_deg % 360)
    cos_a = math.cos(angle_rad)
    sin_a = math.sin(angle_rad)

    # Normalised gradient coordinate for each pixel [0, 1]
    xs = np.linspace(0, 1, bbox_w, dtype=np.float32)
    ys = np.linspace(0, 1, bbox_h, dtype=np.float32)
    xv, yv = np.meshgrid(xs, ys)
    # Project onto gradient direction; shift so range is [0, 1]
    t = cos_a * xv + sin_a * yv
    t_min, t_max = t.min(), t.max()
    if t_max > t_min:
        t = (t - t_min) / (t_max - t_min)
    else:
        t = np.zeros_like(t)

    # Interpolate RGBA channels
    arr = np.zeros((bbox_h, bbox_w, 4), dtype=np.uint8)
    for ch in range(4):
        arr[:, :, ch] = (from_color[ch] * (1 - t) + to_color[ch] * t).astype(np.uint8)

    return PIL.Image.fromarray(arr)


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------


def _load_font(
    font_family: str,
    font_size_px: int,
    user_fonts_dir: Path | None = None,
    *,
    bold: bool = False,
) -> PIL.ImageFont.FreeTypeFont:
    """Load *font_family* at *font_size_px*, falling back on bad files.

    ``bold`` (``TextLayer.weight``) picks the family's bold cut: a separate
    "<family> Bold" font if there is one, or the Bold instance of a variable
    font.  A family with neither keeps its only weight.

    H-6 (audit 4.7/v0.2.9): ``resolve_font_path`` only checks that the
    user-imported font *exists* on disk, not that it's a valid TTF/OTF.
    A user who drops a corrupted file (truncated download, accidentally
    named ``.ttf``) into ``{user_config_dir}/open_sstv/fonts/`` would
    previously crash the entire render path with an unhandled ``OSError``
    from ``PIL.ImageFont.truetype``.  Wrap the load and fall back to the
    bundled DejaVu Sans Bold when that happens; the user gets a warning
    in the log but the transmission still renders (with the wrong font,
    which is recoverable, rather than no image, which is not).
    """
    if bold and "bold" not in font_family.lower():
        bold_family = f"{font_family} Bold"
        if is_font_available(bold_family, user_fonts_dir=user_fonts_dir):
            font_family = bold_family
    path = resolve_font_path(font_family, user_fonts_dir=user_fonts_dir)
    try:
        font = PIL.ImageFont.truetype(str(path), font_size_px)
    except OSError as exc:
        # Corrupted user font or, very rarely, a Pillow build that can't
        # read the bundled TTF on this platform.  Fall back to DejaVu
        # Sans Bold — always present in the shipped assets/fonts dir —
        # by resolving the well-known fallback family name (which
        # bypasses the user-fonts search).
        _log.warning(
            "Font load failed for %r at %s: %s — falling back to DejaVu Sans Bold",
            font_family, path, exc,
        )
        fallback_path = resolve_font_path(
            "DejaVu Sans Bold", user_fonts_dir=user_fonts_dir
        )
        try:
            font = PIL.ImageFont.truetype(str(fallback_path), font_size_px)
        except OSError as exc2:
            # M4 (v0.3 audit): if the bundled fallback is itself missing
            # or unreadable (broken PyInstaller build), this used to
            # propagate and kill the whole render — TX failed with a
            # traceback in the log instead of an image.  Pillow's
            # built-in bitmap default always exists; ugly text beats
            # no transmission.
            _log.error(
                "Fallback font also failed (%s): %s — using Pillow's "
                "built-in default font.  This indicates a broken install; "
                "reinstall to restore bundled fonts.",
                fallback_path, exc2,
            )
            try:
                return PIL.ImageFont.load_default(size=font_size_px)
            except TypeError:
                # Pillow < 10.1 has no size parameter.
                return PIL.ImageFont.load_default()  # type: ignore[return-value]
    # Variable fonts (e.g. shipped Orbitron[wght].ttf) load at their default
    # axis position — Regular for every Tier-1 we ship.  When the family
    # name carries Bold intent, snap to the Bold named instance.  No-ops on
    # static fonts since OSError is swallowed.
    if bold or "bold" in font_family.lower():
        try:
            font.set_variation_by_name(b"Bold")
        except OSError:
            pass
    return font


def _text_bbox(
    font: PIL.ImageFont.FreeTypeFont, text: str
) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) bounding box for *text*."""
    # Pillow ≥9.2 uses getbbox; older uses getsize.
    if hasattr(font, "getbbox"):
        return font.getbbox(text)
    w, h = font.getsize(text)  # type: ignore[attr-defined]
    return (0, 0, w, h)


def _build_rainbow_gradient(
    width: int, height: int, alpha: int, *, vertical: bool = False
) -> PIL.Image.Image:
    """Return an RGBA image of a smooth HSV rainbow gradient.

    Hue sweeps 0 → 360° at full saturation/value along the long axis
    (horizontal by default; vertical if *vertical* is True).  Every
    pixel carries *alpha* in its alpha channel so transparent rainbow
    text remains possible.

    The strip is built one pixel wide along the gradient axis and then
    NEAREST-resized to the requested rectangle, which keeps the colour
    bands sharp on the orthogonal axis.
    """
    w = max(1, width)
    h = max(1, height)
    if vertical:
        strip = PIL.Image.new("RGBA", (1, h))
        for i in range(h):
            r, g, b = colorsys.hsv_to_rgb(i / h, 1.0, 1.0)
            strip.putpixel(
                (0, i),
                (
                    int(r * 255 + 0.5),
                    int(g * 255 + 0.5),
                    int(b * 255 + 0.5),
                    alpha,
                ),
            )
    else:
        strip = PIL.Image.new("RGBA", (w, 1))
        for i in range(w):
            r, g, b = colorsys.hsv_to_rgb(i / w, 1.0, 1.0)
            strip.putpixel(
                (i, 0),
                (
                    int(r * 255 + 0.5),
                    int(g * 255 + 0.5),
                    int(b * 255 + 0.5),
                    alpha,
                ),
            )
    return strip.resize((w, h), PIL.Image.Resampling.NEAREST)


def _composite_rainbow_through_mask(
    img: PIL.Image.Image,
    mask: PIL.Image.Image,
    alpha: int,
    *,
    vertical: bool = False,
) -> None:
    """Overlay an HSV rainbow gradient onto *img* through an L-mode *mask*.

    The gradient is sized to the mask's inked bounding box so the colour
    sweep spans exactly the glyph extent, then pasted with the cropped
    mask as alpha.  No-op when the mask has no inked pixels (e.g. a
    space character with no ink).
    """
    bbox = mask.getbbox()
    if bbox is None:
        return
    gx0, gy0, gx1, gy1 = bbox
    gradient = _build_rainbow_gradient(
        gx1 - gx0, gy1 - gy0, alpha, vertical=vertical
    )
    img.paste(gradient, (gx0, gy0), mask.crop(bbox))


def _render_horizontal_text(
    layer: TextLayer,
    resolved: str,
    canvas_w: int,
    canvas_h: int,
    font: PIL.ImageFont.FreeTypeFont,
) -> tuple[PIL.Image.Image, int, int]:
    """Render resolved text horizontally, returning (image, x, y) on canvas."""
    stroke_w = layer.stroke.width_px if layer.stroke else 0
    shadow = layer.shadow

    # Measure bounding box (single or multi-line)
    lines = resolved.split("\n")
    line_bboxes = [_text_bbox(font, ln) for ln in lines]
    line_widths = [bb[2] - bb[0] for bb in line_bboxes]

    # Use the font's full vertical metric (ascent + descent) for line height,
    # not the ink bbox height. PIL's draw.text() places the ascender line at y,
    # so ink can extend down to y + (ascent + descent) for glyphs with descenders.
    # Sizing the image to the ink-only height (bb[3]-bb[1]) drops the bb[1]
    # offset below the image bottom and clips the lower part of glyphs.
    ascent, descent = font.getmetrics()
    font_h_px = ascent + descent
    # Guard against rare fonts whose ink bbox exceeds the reported metrics.
    last_line_extent = max((bb[3] for bb in line_bboxes), default=font_h_px)
    line_h_px = max(font_h_px, last_line_extent)

    spacing = int(font_h_px * layer.line_height_mult)
    total_h = spacing * (len(lines) - 1) + line_h_px + stroke_w * 2
    total_w = max(line_widths) if line_widths else 1

    # Add shadow padding
    shadow_pad_x = int(abs(shadow.offset_x)) + int(shadow.blur_px) if shadow else 0
    shadow_pad_y = int(abs(shadow.offset_y)) + int(shadow.blur_px) if shadow else 0
    pad_left = max(0, -int(shadow.offset_x if shadow else 0)) + shadow_pad_x
    pad_top = max(0, -int(shadow.offset_y if shadow else 0)) + shadow_pad_y
    pad_right = max(0, int(shadow.offset_x if shadow else 0)) + shadow_pad_x
    pad_bottom = max(0, int(shadow.offset_y if shadow else 0)) + shadow_pad_y

    img_w = total_w + stroke_w * 2 + pad_left + pad_right
    img_h = total_h + pad_top + pad_bottom
    _check_alloc(img_w, img_h, "text layer")
    img = PIL.Image.new("RGBA", (max(1, img_w), max(1, img_h)), (0, 0, 0, 0))
    draw = PIL.ImageDraw.Draw(img)

    text_x0 = pad_left + stroke_w
    text_y0 = pad_top + stroke_w

    # strict=True: ``line_widths`` is derived 1:1 from ``lines`` via
    # ``_text_bbox`` so the lengths cannot legitimately diverge — a future
    # bug that changes that should fail loudly here.
    for i, (line, lw) in enumerate(zip(lines, line_widths, strict=True)):
        y = text_y0 + i * spacing
        if layer.align == "left":
            x = text_x0
        elif layer.align == "center":
            x = text_x0 + (total_w - lw) // 2
        else:  # right
            x = text_x0 + total_w - lw

        # Shadow pass
        if shadow:
            sx = x + shadow.offset_x
            sy = y + shadow.offset_y
            s_img = PIL.Image.new("RGBA", img.size, (0, 0, 0, 0))
            s_draw = PIL.ImageDraw.Draw(s_img)
            s_draw.text((sx, sy), line, font=font, fill=shadow.color)
            if shadow.blur_px > 0:
                s_img = s_img.filter(
                    PIL.ImageFilter.GaussianBlur(radius=shadow.blur_px)
                )
            img = PIL.Image.alpha_composite(img, s_img)
            draw = PIL.ImageDraw.Draw(img)

        # Main text with optional stroke
        stroke_fill = layer.stroke.color if layer.stroke else None
        if layer.color_mode == "rainbow":
            # Two-pass rainbow: paint the full silhouette in stroke colour
            # first (so the outer ring keeps its uniform colour), then
            # overlay the gradient through a glyph-only mask.
            if stroke_w > 0 and stroke_fill is not None:
                draw.text(
                    (x, y),
                    line,
                    font=font,
                    fill=stroke_fill,
                    stroke_width=stroke_w,
                    stroke_fill=stroke_fill,
                )
            mask = PIL.Image.new("L", img.size, 0)
            PIL.ImageDraw.Draw(mask).text((x, y), line, font=font, fill=255)
            _composite_rainbow_through_mask(img, mask, layer.fill[3])
            draw = PIL.ImageDraw.Draw(img)
        else:
            draw.text(
                (x, y),
                line,
                font=font,
                fill=layer.fill,
                stroke_width=stroke_w,
                stroke_fill=stroke_fill,
            )

    # Anchor text image onto canvas
    bbox_w, bbox_h = _layer_bbox(layer, canvas_w, canvas_h)
    cx, cy = _anchor_top_left(
        layer.anchor,
        layer.offset_x_pct,
        layer.offset_y_pct,
        img_w,
        img_h,
        canvas_w,
        canvas_h,
    )
    return img, cx, cy


def _render_stacked_text(
    layer: TextLayer,
    resolved: str,
    canvas_w: int,
    canvas_h: int,
    font: PIL.ImageFont.FreeTypeFont,
) -> tuple[PIL.Image.Image, int, int]:
    """Render stacked (letter-over-letter) vertical text."""
    stroke_w = layer.stroke.width_px if layer.stroke else 0
    chars = list(resolved)
    if not chars:
        chars = [" "]

    char_bboxes = [_text_bbox(font, c) for c in chars]
    char_w = max(bb[2] - bb[0] for bb in char_bboxes)

    # See note in _render_horizontal_text: PIL anchors text at the ascender,
    # so the per-line vertical box must reserve the full font metric range
    # (ascent + descent) to avoid clipping the bottom of each glyph.
    ascent, descent = font.getmetrics()
    font_h_px = ascent + descent
    max_ink_bottom = max((bb[3] for bb in char_bboxes), default=font_h_px)
    char_h = max(font_h_px, max_ink_bottom)

    spacing = int(font_h_px * layer.line_height_mult)
    total_h = spacing * (len(chars) - 1) + char_h + stroke_w * 2
    total_w = char_w + stroke_w * 2
    _check_alloc(total_w, total_h, "stacked text layer")

    img = PIL.Image.new("RGBA", (max(1, total_w), max(1, total_h)), (0, 0, 0, 0))
    draw = PIL.ImageDraw.Draw(img)

    stroke_fill = layer.stroke.color if layer.stroke else None
    if layer.color_mode == "rainbow":
        # Two-pass rainbow with a vertical gradient: stroke pass first
        # (uniform colour), then composite the rainbow through a single
        # mask covering every stacked glyph.
        if stroke_w > 0 and stroke_fill is not None:
            for i, ch in enumerate(chars):
                draw.text(
                    (stroke_w, stroke_w + i * spacing),
                    ch,
                    font=font,
                    fill=stroke_fill,
                    stroke_width=stroke_w,
                    stroke_fill=stroke_fill,
                )
        mask = PIL.Image.new("L", img.size, 0)
        mask_draw = PIL.ImageDraw.Draw(mask)
        for i, ch in enumerate(chars):
            mask_draw.text(
                (stroke_w, stroke_w + i * spacing), ch, font=font, fill=255
            )
        _composite_rainbow_through_mask(img, mask, layer.fill[3], vertical=True)
    else:
        for i, ch in enumerate(chars):
            draw.text(
                (stroke_w, stroke_w + i * spacing),
                ch,
                font=font,
                fill=layer.fill,
                stroke_width=stroke_w,
                stroke_fill=stroke_fill,
            )

    cx, cy = _anchor_top_left(
        layer.anchor,
        layer.offset_x_pct,
        layer.offset_y_pct,
        total_w,
        total_h,
        canvas_w,
        canvas_h,
    )
    return img, cx, cy


# ---------------------------------------------------------------------------
# Per-layer rasterizers
# ---------------------------------------------------------------------------


def _rasterize_photo(
    layer: PhotoLayer,
    canvas_w: int,
    canvas_h: int,
    photo: PIL.Image.Image | None,
) -> PIL.Image.Image | None:
    if photo is None:
        return None
    if layer.anchor == "FILL":
        bbox_w, bbox_h = canvas_w, canvas_h
    else:
        bbox_w, bbox_h = _layer_bbox(layer, canvas_w, canvas_h)
    fitted = _fit_image(photo, bbox_w, bbox_h, layer.fit)
    cell = PIL.Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    if layer.anchor == "FILL":
        x, y = 0, 0
    else:
        x, y = _anchor_top_left(
            layer.anchor, layer.offset_x_pct, layer.offset_y_pct,
            bbox_w, bbox_h, canvas_w, canvas_h,
        )
    cell.paste(fitted, (x, y), fitted)
    return _apply_opacity(cell, layer.opacity)


def _rasterize_image_layer(
    layer: RxImageLayer | StationImageLayer,
    canvas_w: int,
    canvas_h: int,
    img: PIL.Image.Image | None,
) -> PIL.Image.Image | None:
    if img is None:
        return None
    if layer.anchor == "FILL":
        bbox_w, bbox_h = canvas_w, canvas_h
    else:
        bbox_w, bbox_h = _layer_bbox(layer, canvas_w, canvas_h)
    fit = getattr(layer, "fit", "contain")
    fitted = _fit_image(img, bbox_w, bbox_h, fit)
    cell = PIL.Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    if layer.anchor == "FILL":
        x, y = 0, 0
    else:
        x, y = _anchor_top_left(
            layer.anchor, layer.offset_x_pct, layer.offset_y_pct,
            bbox_w, bbox_h, canvas_w, canvas_h,
        )
    cell.paste(fitted, (x, y), fitted)
    return _apply_opacity(cell, layer.opacity)


def _rasterize_rx_image(
    layer: RxImageLayer,
    canvas_w: int,
    canvas_h: int,
    img: PIL.Image.Image | None,
) -> PIL.Image.Image:
    """Render an RxImageLayer slot.

    Two visual contracts:

    * **Image present** — paste the fitted image with no border or fill.
      The slot looks identical to a PhotoLayer holding the same picture.
    * **Image absent** — show a white-bordered placeholder box with an
      "RX" label.  Lets template authors see the slot's position and
      size in the editor preview before any RX image has been received.

    StationImage and Photo layers continue to use ``_rasterize_image_layer`` —
    keeping the placeholder behaviour confined to RxImage avoids surprise
    borders on station-image overlays that intentionally render blank when
    their asset file is missing.
    """
    if layer.anchor == "FILL":
        bbox_w, bbox_h = canvas_w, canvas_h
        x, y = 0, 0
    else:
        bbox_w, bbox_h = _layer_bbox(layer, canvas_w, canvas_h)
        x, y = _anchor_top_left(
            layer.anchor, layer.offset_x_pct, layer.offset_y_pct,
            bbox_w, bbox_h, canvas_w, canvas_h,
        )

    cell = PIL.Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))

    if img is not None:
        # Spec: when an RX image is present, render it cleanly — no border,
        # no fill.  The user sees a real picture, not a framed placeholder.
        fitted = _fit_image(img, bbox_w, bbox_h, layer.fit)
        cell.paste(fitted, (x, y), fitted)
        return _apply_opacity(cell, layer.opacity)

    # Spec: empty slot is a visible white-ish box so the editor preview
    # shows where the RX image will land.  Semi-transparent fill so any
    # photo layer composited below still reads through; "RX" label makes
    # the intent unambiguous.
    _check_alloc(bbox_w, bbox_h, "RX image placeholder")
    placeholder = PIL.Image.new("RGBA", (bbox_w, bbox_h), (255, 255, 255, 80))
    cell.paste(placeholder, (x, y), placeholder)

    draw = PIL.ImageDraw.Draw(cell)
    draw.rectangle(
        [x, y, x + bbox_w - 1, y + bbox_h - 1],
        outline=(255, 255, 255, 220), width=2,
    )

    label = "RX"
    label_size_px = max(8, int(min(bbox_w, bbox_h) * 0.30))
    try:
        label_font = _load_font("DejaVu Sans Bold", label_size_px)
        lb = _text_bbox(label_font, label)
        lw = lb[2] - lb[0]
        lh = lb[3] - lb[1]
        # Subtract the bbox origin so the *ink* centres in the cell, not the
        # bbox top-left (which sits above the ascender for many fonts).
        lx = x + (bbox_w - lw) // 2 - lb[0]
        ly = y + (bbox_h - lh) // 2 - lb[1]
        draw.text((lx, ly), label, font=label_font, fill=(120, 120, 120, 220))
    except OSError:
        # Font resolution failed (CI without DejaVu, etc.) — silently skip
        # the label; the bordered box alone is still a clear placeholder.
        pass

    return _apply_opacity(cell, layer.opacity)


def _rasterize_rect(
    layer: RectLayer, canvas_w: int, canvas_h: int
) -> PIL.Image.Image:
    if layer.anchor == "FILL":
        bbox_w, bbox_h = canvas_w, canvas_h
        x, y = 0, 0
    else:
        bbox_w, bbox_h = _layer_bbox(layer, canvas_w, canvas_h)
        x, y = _anchor_top_left(
            layer.anchor, layer.offset_x_pct, layer.offset_y_pct,
            bbox_w, bbox_h, canvas_w, canvas_h,
        )
    cell = PIL.Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    draw = PIL.ImageDraw.Draw(cell)
    draw.rectangle([x, y, x + bbox_w - 1, y + bbox_h - 1], fill=layer.fill)
    return _apply_opacity(cell, layer.opacity)


def _rasterize_gradient(
    layer: GradientLayer, canvas_w: int, canvas_h: int
) -> PIL.Image.Image:
    if layer.anchor == "FILL":
        bbox_w, bbox_h = canvas_w, canvas_h
        x, y = 0, 0
    else:
        bbox_w, bbox_h = _layer_bbox(layer, canvas_w, canvas_h)
        x, y = _anchor_top_left(
            layer.anchor, layer.offset_x_pct, layer.offset_y_pct,
            bbox_w, bbox_h, canvas_w, canvas_h,
        )
    _check_alloc(bbox_w, bbox_h, "gradient layer box")
    grad_img = _make_gradient(bbox_w, bbox_h, layer.from_color, layer.to_color, layer.angle_deg)
    cell = PIL.Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    cell.paste(grad_img, (x, y), grad_img)
    return _apply_opacity(cell, layer.opacity)


def _rasterize_pattern(
    layer: PatternLayer, canvas_w: int, canvas_h: int
) -> PIL.Image.Image:
    cell_px = max(2, int(layer.cell_size_pct / 100.0 * min(canvas_w, canvas_h)))
    tile = _make_pattern_tile(layer.pattern_id, cell_px)

    if layer.anchor == "FILL":
        bbox_w, bbox_h = canvas_w, canvas_h
        x, y = 0, 0
    else:
        bbox_w, bbox_h = _layer_bbox(layer, canvas_w, canvas_h)
        x, y = _anchor_top_left(
            layer.anchor, layer.offset_x_pct, layer.offset_y_pct,
            bbox_w, bbox_h, canvas_w, canvas_h,
        )

    tiled = _tile_pattern(tile, bbox_w, bbox_h)

    # Apply tint: multiply each channel by the matching tint channel.
    # Cast to uint16 first so the 255×255 = 65025 product doesn't wrap
    # the uint8 buffer underneath the PIL image.
    import numpy as np
    arr = np.array(tiled, dtype=np.uint16)
    tint = np.array(layer.tint, dtype=np.uint16)
    arr = arr * tint // 255
    tinted = PIL.Image.fromarray(arr.astype(np.uint8))

    cell = PIL.Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    cell.paste(tinted, (x, y), tinted)
    return _apply_opacity(cell, layer.opacity)


def _wrap_text(
    font: PIL.ImageFont.FreeTypeFont, text: str, max_w: int
) -> str:
    """Break *text* at word boundaries so every line fits within *max_w* px."""
    if max_w <= 0:
        return text
    out_lines: list[str] = []
    for para in text.split("\n"):
        words = para.split()
        if not words:
            out_lines.append("")
            continue
        cur: list[str] = []
        for word in words:
            candidate = " ".join(cur + [word])
            bbox = _text_bbox(font, candidate)
            w = bbox[2] - bbox[0]
            if w > max_w and cur:
                out_lines.append(" ".join(cur))
                cur = [word]
            else:
                cur.append(word)
        out_lines.append(" ".join(cur))
    return "\n".join(out_lines)


def _fit_text(
    layer: TextLayer,
    text: str,
    font: PIL.ImageFont.FreeTypeFont,
    font_size_px: int,
    canvas_w: int,
) -> tuple[str, PIL.ImageFont.FreeTypeFont]:
    """Return (text, font) adjusted so the text fits within *canvas_w*.

    Strategy (in order):
    1. If the text already fits, return unchanged.
    2. Shrink the font proportionally down to 50 % of the original size.
    3. If it still doesn't fit at the floor size, word-wrap.
    """
    stroke_w = layer.stroke.width_px if layer.stroke else 0
    avail_w = max(1, canvas_w - stroke_w * 2)
    min_size = max(1, font_size_px // 2)

    def _max_line_w(f: PIL.ImageFont.FreeTypeFont, t: str) -> int:
        return max(
            (_text_bbox(f, ln)[2] - _text_bbox(f, ln)[0]) for ln in t.split("\n")
        )

    mlw = _max_line_w(font, text)
    if mlw <= avail_w:
        return text, font

    # Proportional shrink — one font load.
    shrunk_size = max(min_size, int(font_size_px * avail_w / mlw))
    if shrunk_size < font_size_px:
        font = _load_font(layer.font_family, shrunk_size, bold=layer.weight == "bold")
        mlw = _max_line_w(font, text)

    # Word-wrap fallback if still overflowing.
    if mlw > avail_w:
        text = _wrap_text(font, text, avail_w)

    return text, font


#: Characters with a plain-ASCII stand-in, used when the layer's font has
#: no glyph for them.  Ø comes from the slashed-zero callsign transform.
_GLYPH_FALLBACKS: dict[str, str] = {"\u00d8": "0"}

#: A codepoint no font maps — its rendering *is* the font's .notdef box.
_UNMAPPED_CODEPOINT = "\U0010fffd"


def _font_has_glyph(font: PIL.ImageFont.FreeTypeFont, ch: str) -> bool:
    """True when *font* draws *ch* as something other than its .notdef box."""
    try:
        mask = font.getmask(ch)
        notdef = font.getmask(_UNMAPPED_CODEPOINT)
    except Exception:  # noqa: BLE001 — bitmap fallback fonts, odd builds
        return True
    return not (mask.size == notdef.size and bytes(mask) == bytes(notdef))


def _substitute_missing_glyphs(font: PIL.ImageFont.FreeTypeFont, text: str) -> str:
    """Replace characters the font can't draw with their ASCII stand-ins.

    v0.6.14 audit: Orbitron (a starter-template font) has no Ø, so the
    default slashed-zero transform put a tofu box in W0AEZ on the air.
    A plain 0 beats a box.
    """
    for ch, stand_in in _GLYPH_FALLBACKS.items():
        if ch in text and not _font_has_glyph(font, ch):
            text = text.replace(ch, stand_in)
    return text


def _rasterize_text(
    layer: TextLayer,
    resolved_text: str,
    canvas_w: int,
    canvas_h: int,
) -> PIL.Image.Image:
    font_size_px = max(1, int(layer.font_size_pct / 100.0 * canvas_h))
    font = _load_font(layer.font_family, font_size_px, bold=layer.weight == "bold")
    resolved_text = _substitute_missing_glyphs(font, resolved_text)

    if layer.orientation == "stacked":
        text_img, x, y = _render_stacked_text(layer, resolved_text, canvas_w, canvas_h, font)
    else:
        resolved_text, font = _fit_text(layer, resolved_text, font, font_size_px, canvas_w)
        text_img, x, y = _render_horizontal_text(layer, resolved_text, canvas_w, canvas_h, font)

    if layer.italic:
        upright_w = text_img.width
        text_img = _slant(text_img)
        x -= (text_img.width - upright_w) // 2

    cell = PIL.Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    cell.paste(text_img, (x, y), text_img)
    return _apply_opacity(cell, layer.opacity)


#: Horizontal shear for ``TextLayer.italic``, about 12 degrees.  None of the
#: shipped fonts has an italic cut, so the slant is drawn.
_ITALIC_SHEAR: float = 0.21


def _slant(img: PIL.Image.Image) -> PIL.Image.Image:
    """Shear *img* so its top leans right, widening it to fit."""
    extra = math.ceil(img.height * _ITALIC_SHEAR)
    _check_alloc(img.width + extra, img.height, "italic text")
    return img.transform(
        (img.width + extra, img.height),
        PIL.Image.Transform.AFFINE,
        (1, _ITALIC_SHEAR, -extra, 0, 1, 0),
        resample=PIL.Image.Resampling.BICUBIC,
    )


def _rotate_cell(cell: PIL.Image.Image, degrees: float) -> PIL.Image.Image:
    """Rotate a layer clockwise about the centre of what it drew.

    *cell* is the full-canvas raster, so the canvas size doesn't change and
    a corner that swings off the frame is clipped.
    """
    box = cell.getchannel("A").getbbox()
    if box is None:
        return cell
    centre = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
    return cell.rotate(
        -degrees, resample=PIL.Image.Resampling.BICUBIC, center=centre
    )


def _apply_opacity(img: PIL.Image.Image, opacity: float) -> PIL.Image.Image:
    """Scale alpha channel by *opacity* (0.0–1.0)."""
    if opacity >= 1.0:
        return img
    r, g, b, a = img.split()
    a = a.point(lambda v: int(v * max(0.0, min(1.0, opacity))))
    return PIL.Image.merge("RGBA", (r, g, b, a))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _resolve_station_image_path(rel_path: str, assets_dir: Path) -> Path | None:
    """Resolve *rel_path* against *assets_dir* and confirm containment.

    Returns the resolved ``Path`` if the result is inside ``assets_dir``,
    otherwise ``None`` (the layer renders blank).  This is a defense-in-depth
    check — the TOML loader already rejects absolute paths and ``..`` parts,
    but a symlink inside the assets dir could still escape, so we re-verify
    after symlink resolution here.
    """
    if not rel_path:
        return None
    try:
        base = assets_dir.resolve()
        resolved = (assets_dir / rel_path).resolve()
    except OSError as exc:
        _log.warning("Could not resolve station image path %r: %s", rel_path, exc)
        return None
    if not resolved.is_relative_to(base):
        _log.warning(
            "Refusing to load station image outside assets dir: %r resolved to %s",
            rel_path, resolved,
        )
        return None
    return resolved


def render_template(
    template: Template,
    qso_state: QSOState,
    app_config: AppConfig,
    tx_context: TXContext,
    *,
    now_utc: datetime.datetime | None = None,
    assets_dir: Path | None = None,
) -> PIL.Image.Image:
    """Render *template* to a PIL RGB image at the mode's frame size.

    Parameters
    ----------
    template:
        The template data model (layers, name, role, …).
    qso_state:
        Per-QSO dynamic fields (ToCall, RST, etc.).
    app_config:
        User configuration (own callsign, grid, name, …).
    tx_context:
        TX-time context: frame size, mode name, rig frequency, photo/rx images.
    now_utc:
        Clock override for date/time tokens; defaults to ``datetime.now(utc)``.
    assets_dir:
        Directory used to resolve ``StationImageLayer.path`` values.  Defaults
        to ``default_station_assets_dir()`` (``user_config_dir/assets``).
        Resolved paths that escape this directory are refused.

    Returns
    -------
    PIL.Image.Image
        RGB image at ``tx_context.frame_size``.
    """
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.UTC)

    if assets_dir is None:
        from open_sstv.templates.manager import default_station_assets_dir
        assets_dir = default_station_assets_dir()

    W, H = tx_context.frame_size
    canvas = PIL.Image.new("RGBA", (W, H), (0, 0, 0, 255))
    budget_token = _pixel_budget.set(int(MAX_INTERMEDIATE_CANVAS_MULT * W * H))
    try:
        return _render_layers(
            template, qso_state, app_config, tx_context, canvas,
            now_utc=now_utc, assets_dir=assets_dir,
        )
    finally:
        _pixel_budget.reset(budget_token)


def _render_layers(
    template: Template,
    qso_state: QSOState,
    app_config: AppConfig,
    tx_context: TXContext,
    canvas: PIL.Image.Image,
    *,
    now_utc: datetime.datetime,
    assets_dir: Path,
) -> PIL.Image.Image:
    """Composite every visible layer onto *canvas* (see ``render_template``).

    A layer that trips the allocation guard is skipped with a warning
    instead of aborting the render — the rest of the template still goes
    out (v0.6.14 audit S-M5).
    """
    W, H = canvas.size

    # Load station image once if any StationImageLayer references it
    _station_img_cache: dict[str, PIL.Image.Image | None] = {}

    for layer in template.layers:
        if not layer.visible:
            continue

        try:
            cell = _rasterize_layer(
                layer, W, H, qso_state, app_config, tx_context,
                _station_img_cache, now_utc=now_utc, assets_dir=assets_dir,
            )
        except OversizeLayerError as exc:
            _log.warning(
                "Template %r: skipping layer %r — %s", template.name, layer.id, exc
            )
            continue

        if cell is not None:
            if layer.rotation_deg % 360:
                cell = _rotate_cell(cell, layer.rotation_deg)
            canvas = PIL.Image.alpha_composite(canvas, cell)

    return canvas.convert("RGB")


def _rasterize_layer(
    layer: LayerBase,
    W: int,
    H: int,
    qso_state: QSOState,
    app_config: AppConfig,
    tx_context: TXContext,
    _station_img_cache: dict[str, PIL.Image.Image | None],
    *,
    now_utc: datetime.datetime,
    assets_dir: Path,
) -> PIL.Image.Image | None:
    """Rasterise one layer to a full-canvas RGBA cell (or ``None``)."""
    cell: PIL.Image.Image | None = None
    if isinstance(layer, PhotoLayer):
        cell = _rasterize_photo(layer, W, H, tx_context.photo_image)

    elif isinstance(layer, RxImageLayer):
        cell = _rasterize_rx_image(layer, W, H, tx_context.rx_image)

    elif isinstance(layer, StationImageLayer):
        if layer.path and layer.path not in _station_img_cache:
            resolved = _resolve_station_image_path(layer.path, assets_dir)
            if resolved is None:
                # M4 (v0.3 audit): WARNING, not debug — a moved or
                # deleted station image means the transmitted picture
                # is silently missing its QSL graphic, and a debug
                # line was the only trace.  The cache keeps this to
                # one log entry per path per session.
                _log.warning(
                    "Station image %r not found (template layer %r) — "
                    "the layer will render blank",
                    layer.path, layer.id,
                )
                _station_img_cache[layer.path] = None
            else:
                try:
                    _station_img_cache[layer.path] = upright(PIL.Image.open(resolved))
                except (OSError, PIL.Image.DecompressionBombError) as exc:
                    _log.warning("Could not open station image %s: %s", resolved, exc)
                    _station_img_cache[layer.path] = None
        station_img = _station_img_cache.get(layer.path) if layer.path else None
        cell = _rasterize_image_layer(layer, W, H, station_img)

    elif isinstance(layer, TextLayer):
        resolved = resolve_text(
            layer.text_raw,
            qso_state,
            app_config,
            tx_context,
            slashed_zero=layer.slashed_zero,
            date_format=layer.date_format,
            time_format=layer.time_format,
            now_utc=now_utc,
        )
        if resolved:
            cell = _rasterize_text(layer, resolved, W, H)
        else:
            # An empty resolved string (e.g. ``%r`` before any RST is
            # entered) used to skip rasterization entirely.  That's
            # invisible until the *next* layer below paints into the
            # would-have-been text bbox, which then "moves" because the
            # layer above isn't reserving its cell.  A transparent
            # full-canvas cell keeps the layer present in the composite
            # pipeline so layout decisions and debug overlays remain
            # stable across token-resolution edge cases.
            cell = PIL.Image.new("RGBA", (W, H), (0, 0, 0, 0))

    elif isinstance(layer, RectLayer):
        cell = _rasterize_rect(layer, W, H)

    elif isinstance(layer, GradientLayer):
        cell = _rasterize_gradient(layer, W, H)

    elif isinstance(layer, PatternLayer):
        cell = _rasterize_pattern(layer, W, H)

    return cell


__all__ = ["render_template", "_fit_text", "_wrap_text"]
