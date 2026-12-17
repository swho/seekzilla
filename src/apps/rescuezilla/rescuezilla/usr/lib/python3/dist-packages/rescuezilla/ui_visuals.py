# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-07 (Community Fork, SeekZilla v2.4): Cairo + Pango vector
#   step progress bars, step illustration diagrams, status badges, and inline
#   card/recovery-point icons. GPL-3.0-or-later.
# ----------------------------------------------------------------------
#   This program is free software: you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation, either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.
# ----------------------------------------------------------------------
"""Visual wizard headers, step flow diagrams, and crisp vector icons."""

import math
from typing import Dict, List, Optional, Tuple

try:
    import gi

    if hasattr(gi, "require_version"):
        gi.require_version("Gtk", "3.0")
except Exception:
    pass

from gi.repository import Gtk

from utility import _

try:
    import cairo
    from gi.repository import Gdk, Pango

    try:
        if hasattr(gi, "require_version"):
            gi.require_version("PangoCairo", "1.0")
    except Exception:
        pass
    from gi.repository import PangoCairo
except Exception:  # pragma: no cover - headless mock GTK or missing pycairo
    cairo = None
    Gdk = None
    Pango = None
    PangoCairo = None


# Palette harmonized with SeekZilla banner (dark navy + cyan + emerald)
_NAVY = (0.06, 0.11, 0.20)
_SLATE = (0.28, 0.36, 0.48)
_MUTED = (0.62, 0.68, 0.76)
_MUTED_LINE = (0.82, 0.86, 0.91)
_BG_CARD = (0.95, 0.97, 0.99)
_CYAN = (0.01, 0.52, 0.78)
_CYAN_BRIGHT = (0.22, 0.74, 0.97)
_EMERALD = (0.06, 0.65, 0.45)
_AMBER = (0.85, 0.47, 0.02)
_RED = (0.82, 0.18, 0.20)
_WHITE = (1.0, 1.0, 1.0)


_BASE_DPI = 100.0  # Xft.dpi of the live desktop the fixed pixel sizes were drawn for


def ui_scale() -> float:
    """Scale for Cairo-drawn widgets so that they grow with the desktop text size.

    GTK scales its own text with Xft.dpi; the step header, badges and icons are
    drawn in pixels and would stay tiny on a dense laptop panel (v2.4.2).
    """
    try:
        dpi = float(Gdk.Screen.get_default().get_resolution())
    except Exception:
        return 1.0
    scale = dpi / _BASE_DPI
    return min(scale, 2.5) if scale >= 1.1 else 1.0


def _rounded_rect(ctx, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    ctx.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    ctx.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    ctx.close_path()


def _draw_pango_text(
    ctx,
    text: str,
    cx: float,
    cy: float,
    size_pt: float,
    bold: bool,
    rgb: Tuple[float, float, float],
    max_x: Optional[float] = None,
) -> None:
    """Draw UTF-8 text centered at (cx, cy) using PangoCairo for CJK fallback."""
    ctx.save()
    try:
        if Pango is not None and PangoCairo is not None:
            layout = PangoCairo.create_layout(ctx)
            weight = "Bold " if bold else ""
            desc = Pango.FontDescription(f"Sans {weight}{size_pt:.1f}")
            layout.set_font_description(desc)
            layout.set_text(text, -1)
            tw, th = layout.get_pixel_size()
            x = cx - tw / 2.0
            if max_x is not None:
                x = max(4.0, min(max_x - tw - 4.0, x))
            y = cy - th / 2.0
            ctx.set_source_rgb(*rgb)
            ctx.move_to(x, y)
            PangoCairo.show_layout(ctx, layout)
            ctx.new_path()
            return
        # Headless Cairo fallback (ASCII-only when GI PangoCairo is absent)
        ctx.select_font_face(
            "Sans",
            cairo.FONT_SLANT_NORMAL,
            cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL,
        )
        ctx.set_font_size(size_pt * 1.25)
        ext = ctx.text_extents(text)
        x = cx - ext.width / 2.0 - ext.x_bearing
        if max_x is not None:
            x = max(4.0, min(max_x - ext.width - 4.0, x))
        y = cy - ext.height / 2.0 - ext.y_bearing
        ctx.set_source_rgb(*rgb)
        ctx.move_to(x, y)
        ctx.show_text(text)
        ctx.new_path()
    finally:
        ctx.restore()


def get_mode_steps(mode: str) -> List[str]:
    """Ordered short step labels for each wizard mode."""
    if mode == "backup":
        return [
            _("Drive"),
            _("Partitions"),
            _("Dest"),
            _("Folder"),
            _("Name"),
            _("Compress"),
            _("Confirm"),
            _("Backup"),
            _("Summary"),
        ]
    if mode == "restore":
        return [
            _("Source"),
            _("Image"),
            _("Target"),
            _("Partitions"),
            _("Confirm"),
            _("Restore"),
            _("Summary"),
        ]
    if mode == "verify":
        return [
            _("Source"),
            _("Images"),
            _("Verify"),
            _("Summary"),
        ]
    if mode == "clone":
        return [
            _("Intro"),
            _("Source"),
            _("Target"),
            _("Partitions"),
            _("Confirm"),
            _("Clone"),
            _("Summary"),
        ]
    return []


def _diagram_nodes_for(mode: str, step_index: int) -> Tuple[str, str, str]:
    """Return (left_kind, action_kind, right_kind) for the compact step diagram."""
    if mode == "backup":
        if step_index <= 1:
            return ("drive", "select", "part")
        if step_index in (2, 3, 4):
            return ("drive", "arrow", "folder")
        if step_index in (5, 6, 7):
            return ("drive", "pack", "archive")
        return ("archive", "check", "shield")
    if mode == "restore":
        if step_index <= 1:
            return ("archive", "select", "point")
        if step_index in (2, 3):
            return ("archive", "arrow", "drive")
        if step_index in (4, 5):
            return ("archive", "unpack", "drive")
        return ("drive", "check", "shield")
    if mode == "verify":
        if step_index <= 1:
            return ("archive", "select", "point")
        if step_index == 2:
            return ("archive", "scan", "shield")
        return ("archive", "check", "shield")
    if mode == "clone":
        if step_index <= 1:
            return ("drive", "select", "drive")
        if step_index in (2, 3):
            return ("drive", "arrow", "drive")
        if step_index in (4, 5):
            return ("drive", "copy", "drive")
        return ("drive", "check", "shield")
    return ("drive", "arrow", "archive")


def _draw_mini_glyph(ctx, kind: str, cx: float, cy: float, active: bool = True) -> None:
    stroke = _NAVY if active else _SLATE
    accent = _CYAN_BRIGHT if active else _MUTED
    if kind == "drive":
        _rounded_rect(ctx, cx - 11, cy - 10, 22, 20, 3.0)
        ctx.set_source_rgb(0.89, 0.93, 0.97)
        ctx.fill_preserve()
        ctx.set_source_rgb(*stroke)
        ctx.set_line_width(1.5)
        ctx.stroke()
        _rounded_rect(ctx, cx - 9, cy + 2.5, 18, 5.5, 1.8)
        ctx.set_source_rgb(*_NAVY)
        ctx.fill()
        ctx.new_path()
        ctx.arc(cx + 5.5, cy + 5.2, 1.4, 0, 2 * math.pi)
        ctx.set_source_rgb(*_EMERALD)
        ctx.fill()
    elif kind == "part":
        _rounded_rect(ctx, cx - 11, cy - 9, 22, 18, 2.8)
        ctx.set_source_rgb(*_WHITE)
        ctx.fill_preserve()
        ctx.set_source_rgb(*stroke)
        ctx.set_line_width(1.5)
        ctx.stroke()
        for ox, w, col in ((-8, 7, _CYAN), (0, 8, _EMERALD)):
            _rounded_rect(ctx, cx + ox, cy - 5.5, w, 11, 1.4)
            ctx.set_source_rgb(*col)
            ctx.fill()
    elif kind in ("archive", "point"):
        _rounded_rect(ctx, cx - 10, cy - 9, 20, 18, 2.8)
        ctx.set_source_rgb(*_NAVY)
        ctx.fill_preserve()
        ctx.set_source_rgb(*_CYAN)
        ctx.set_line_width(1.5)
        ctx.stroke()
        _rounded_rect(ctx, cx - 12, cy - 11, 24, 5.5, 1.8)
        ctx.set_source_rgb(*(_EMERALD if kind == "point" else _CYAN))
        ctx.fill()
        ctx.set_line_width(1.6)
        ctx.set_source_rgb(*accent)
        ctx.move_to(cx - 5.5, cy + 1)
        ctx.line_to(cx + 5.5, cy + 1)
        ctx.move_to(cx - 5.5, cy + 4.5)
        ctx.line_to(cx + 3.5, cy + 4.5)
        ctx.stroke()
    elif kind == "folder":
        _rounded_rect(ctx, cx - 11, cy - 10, 10, 4.5, 1.5)
        ctx.set_source_rgb(*_CYAN)
        ctx.fill()
        _rounded_rect(ctx, cx - 11, cy - 7, 22, 16, 2.8)
        ctx.set_source_rgb(0.90, 0.96, 1.0)
        ctx.fill_preserve()
        ctx.set_source_rgb(*_CYAN)
        ctx.set_line_width(1.5)
        ctx.stroke()
        ctx.set_source_rgb(*_EMERALD)
        ctx.set_line_width(1.8)
        ctx.move_to(cx - 4.5, cy + 1)
        ctx.line_to(cx + 4.5, cy + 1)
        ctx.move_to(cx, cy - 3.5)
        ctx.line_to(cx, cy + 5.5)
        ctx.stroke()
    elif kind == "shield":
        ctx.new_path()
        ctx.move_to(cx, cy - 11)
        ctx.line_to(cx + 10, cy - 7)
        ctx.curve_to(cx + 10, cy + 2, cx + 6.5, cy + 7.5, cx, cy + 11)
        ctx.curve_to(cx - 6.5, cy + 7.5, cx - 10, cy + 2, cx - 10, cy - 7)
        ctx.close_path()
        ctx.set_source_rgb(*_NAVY)
        ctx.fill_preserve()
        ctx.set_source_rgb(*_CYAN_BRIGHT)
        ctx.set_line_width(1.5)
        ctx.stroke()
        ctx.new_path()
        ctx.move_to(cx - 4.5, cy)
        ctx.line_to(cx - 1.0, cy + 3.8)
        ctx.line_to(cx + 5.5, cy - 3.8)
        ctx.set_source_rgb(*_EMERALD)
        ctx.set_line_width(2.0)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.stroke()


def _draw_action_arrow(ctx, action: str, x1: float, x2: float, cy: float) -> None:
    col = _EMERALD if action in ("check", "unpack") else _CYAN
    ctx.set_source_rgb(*col)
    ctx.set_line_width(2.0)
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.move_to(x1, cy)
    ctx.line_to(x2 - 4, cy)
    ctx.stroke()
    ctx.new_path()
    ctx.move_to(x2, cy)
    ctx.line_to(x2 - 6.5, cy - 4.0)
    ctx.line_to(x2 - 6.5, cy + 4.0)
    ctx.close_path()
    ctx.fill()
    mx = (x1 + x2 - 4) / 2.0
    if action in ("pack", "unpack", "scan", "copy", "select"):
        ctx.new_path()
        ctx.arc(mx, cy - 8.5, 5.0, 0, 2 * math.pi)
        ctx.set_source_rgb(*(_AMBER if action == "scan" else col))
        ctx.fill()
        ctx.set_source_rgb(*_WHITE)
        ctx.set_line_width(1.3)
        ctx.new_path()
        if action in ("pack", "unpack"):
            ctx.move_to(mx, cy - 11.2)
            ctx.line_to(mx, cy - 5.8)
            ctx.move_to(mx - 2.3, cy - 8.5)
            ctx.line_to(mx + 2.3, cy - 8.5)
        elif action == "scan":
            ctx.new_path()
            ctx.arc(mx - 0.4, cy - 8.8, 2.0, 0, 2 * math.pi)
        elif action == "copy":
            ctx.move_to(mx - 2.3, cy - 8.5)
            ctx.line_to(mx + 2.3, cy - 8.5)
        else:
            ctx.move_to(mx - 2.0, cy - 8.5)
            ctx.line_to(mx - 0.3, cy - 6.8)
            ctx.line_to(mx + 2.5, cy - 10.3)
        ctx.stroke()


def _draw_stepper_and_diagram(ctx, width: float, height: float, mode: str, step_index: int) -> None:
    steps = get_mode_steps(mode)
    if not steps or width < 40 or height < 20:
        return

    _rounded_rect(ctx, 1, 1, width - 2, height - 2, 6)
    ctx.set_source_rgb(*_BG_CARD)
    ctx.fill_preserve()
    ctx.set_source_rgb(*_MUTED_LINE)
    ctx.set_line_width(1.0)
    ctx.stroke()

    diag_w = 144.0 if width >= 540 else 0.0
    stepper_w = width - diag_w - (12.0 if diag_w else 6.0)

    n = len(steps)
    pad_x = 28.0
    usable_w = max(40.0, stepper_w - 2 * pad_x)
    cy = 18.0
    r = 9.0

    xs = [
        pad_x + (usable_w * i / max(1, n - 1)) if n > 1 else pad_x + usable_w / 2.0
        for i in range(n)
    ]

    for i in range(n - 1):
        ctx.new_path()
        ctx.set_line_width(2.2)
        ctx.set_source_rgb(*(_EMERALD if i < step_index else _MUTED_LINE))
        ctx.move_to(xs[i] + r + 1, cy)
        ctx.line_to(xs[i + 1] - r - 1, cy)
        ctx.stroke()

    for i, label in enumerate(steps):
        x = xs[i]
        done = i < step_index
        active = i == step_index

        if active:
            ctx.new_path()
            ctx.arc(x, cy, r + 3.2, 0, 2 * math.pi)
            ctx.set_source_rgba(0.01, 0.52, 0.78, 0.22)
            ctx.fill()

        ctx.new_path()
        ctx.arc(x, cy, r, 0, 2 * math.pi)
        if done:
            ctx.set_source_rgb(*_EMERALD)
            ctx.fill()
        elif active:
            ctx.set_source_rgb(*_CYAN)
            ctx.fill()
        else:
            ctx.set_source_rgb(*_WHITE)
            ctx.fill_preserve()
            ctx.set_source_rgb(*_MUTED_LINE)
            ctx.set_line_width(1.4)
            ctx.stroke()

        if done:
            ctx.new_path()
            ctx.move_to(x - 3.8, cy + 0.3)
            ctx.line_to(x - 1.0, cy + 3.2)
            ctx.line_to(x + 4.0, cy - 2.9)
            ctx.set_source_rgb(*_WHITE)
            ctx.set_line_width(1.9)
            ctx.set_line_cap(cairo.LINE_CAP_ROUND)
            ctx.set_line_join(cairo.LINE_JOIN_ROUND)
            ctx.stroke()
        else:
            _draw_pango_text(
                ctx,
                str(i + 1),
                x,
                cy,
                8.5,
                True,
                _WHITE if active else _SLATE,
            )

        _draw_pango_text(
            ctx,
            label,
            x,
            height - 11.0,
            8.5,
            active,
            _CYAN if active else (_NAVY if done else _SLATE),
            max_x=stepper_w,
        )

    if diag_w > 0:
        dx = width - diag_w - 6.0
        ctx.new_path()
        ctx.set_source_rgb(*_MUTED_LINE)
        ctx.set_line_width(1.0)
        ctx.move_to(dx - 4, 7)
        ctx.line_to(dx - 4, height - 7)
        ctx.stroke()

        left_kind, action_kind, right_kind = _diagram_nodes_for(mode, step_index)
        dcy = height / 2.0 + 1.0
        _draw_mini_glyph(ctx, left_kind, dx + 25, dcy, active=True)
        _draw_action_arrow(ctx, action_kind, dx + 44, dx + 96, dcy)
        _draw_mini_glyph(ctx, right_kind, dx + 118, dcy, active=True)


def create_wizard_step_header(mode: str, step_index: int) -> Optional[object]:
    """Create a compact Gtk.DrawingArea header (stepper + vector flow diagram)."""
    if cairo is None or not hasattr(Gtk, "DrawingArea"):
        return None
    area = Gtk.DrawingArea()
    scale = ui_scale()
    area.set_size_request(-1, int(math.ceil(50 * scale)))
    area.set_hexpand(True)

    def _on_draw(_widget, ctx):
        alloc = area.get_allocation()
        ctx.scale(scale, scale)
        _draw_stepper_and_diagram(
            ctx, alloc.width / scale, alloc.height / scale, mode, step_index
        )
        return False

    area.connect("draw", _on_draw)
    area.set_visible(True)
    return area


def _draw_status_badge(ctx, size: float, status: str) -> None:
    cx, cy = size / 2.0, size / 2.0
    r = size * 0.42
    if status == "success":
        ctx.new_path()
        ctx.arc(cx, cy, r, 0, 2 * math.pi)
        ctx.set_source_rgb(*_EMERALD)
        ctx.fill()
        ctx.new_path()
        ctx.move_to(cx - r * 0.42, cy + r * 0.04)
        ctx.line_to(cx - r * 0.10, cy + r * 0.36)
        ctx.line_to(cx + r * 0.46, cy - r * 0.32)
        ctx.set_source_rgb(*_WHITE)
        ctx.set_line_width(max(2.4, size * 0.11))
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.stroke()
    elif status == "partial":
        ctx.new_path()
        ctx.move_to(cx, cy - r * 0.95)
        ctx.line_to(cx + r * 0.95, cy + r * 0.80)
        ctx.line_to(cx - r * 0.95, cy + r * 0.80)
        ctx.close_path()
        ctx.set_source_rgb(*_AMBER)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.fill()
        ctx.set_source_rgb(*_WHITE)
        ctx.set_line_width(max(2.2, size * 0.10))
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.move_to(cx, cy - r * 0.32)
        ctx.line_to(cx, cy + r * 0.24)
        ctx.stroke()
        ctx.arc(cx, cy + r * 0.50, max(1.4, size * 0.06), 0, 2 * math.pi)
        ctx.fill()
    else:
        ctx.new_path()
        ctx.arc(cx, cy, r, 0, 2 * math.pi)
        ctx.set_source_rgb(*_RED)
        ctx.fill()
        ctx.set_source_rgb(*_WHITE)
        ctx.set_line_width(max(2.4, size * 0.11))
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        off = r * 0.36
        ctx.move_to(cx - off, cy - off)
        ctx.line_to(cx + off, cy + off)
        ctx.move_to(cx + off, cy - off)
        ctx.line_to(cx - off, cy + off)
        ctx.stroke()


class StatusIconWidget:
    """Compact summary status badge (success / partial / failure)."""

    def __init__(self, size: int = 34) -> None:
        self.status = "success"
        self.widget = None
        if cairo is None or not hasattr(Gtk, "DrawingArea"):
            return
        area = Gtk.DrawingArea()
        size = int(round(size * ui_scale()))
        area.set_size_request(size, size)

        def _on_draw(_w, ctx):
            alloc = area.get_allocation()
            _draw_status_badge(ctx, float(min(alloc.width, alloc.height)), self.status)
            return False

        area.connect("draw", _on_draw)
        area.set_visible(True)
        self.widget = area

    def set_status(self, status: str) -> None:
        self.status = status
        if self.widget is not None:
            self.widget.queue_draw()


def render_inline_surface(kind: str, size: int = 18, pixels: Optional[int] = None):
    """Render an inline icon onto a Cairo ImageSurface (usable without GTK display).

    `size` is the drawing grid; `pixels` (default `size`) the real surface size.
    """
    if cairo is None:
        return None
    pixels = int(pixels or size)
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, pixels, pixels)
    ctx = cairo.Context(surf)
    ctx.scale(pixels / float(size), pixels / float(size))
    ctx.set_antialias(cairo.ANTIALIAS_BEST)
    s = float(size)
    cx, cy = s / 2.0, s / 2.0

    if kind == "drive":
        _rounded_rect(ctx, 2, 2, s - 4, s - 4, 2.5)
        ctx.set_source_rgb(0.88, 0.92, 0.96)
        ctx.fill_preserve()
        ctx.set_source_rgb(*_NAVY)
        ctx.set_line_width(1.3)
        ctx.stroke()
        _rounded_rect(ctx, 3.5, s - 6.5, s - 7, 3.5, 1.0)
        ctx.set_source_rgb(*_NAVY)
        ctx.fill()
        ctx.arc(s - 5.5, s - 4.8, 1.1, 0, 2 * math.pi)
        ctx.set_source_rgb(*_CYAN_BRIGHT)
        ctx.fill()
    elif kind == "new_full":
        _rounded_rect(ctx, 1.5, 3.5, s - 3, s - 5.5, 2.5)
        ctx.set_source_rgb(*_CYAN)
        ctx.fill()
        ctx.set_source_rgb(*_WHITE)
        ctx.set_line_width(1.8)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.move_to(cx - 3.5, cy + 0.5)
        ctx.line_to(cx + 3.5, cy + 0.5)
        ctx.move_to(cx, cy - 3.0)
        ctx.line_to(cx, cy + 4.0)
        ctx.stroke()
    elif kind in ("diff", "point_diff"):
        ctx.arc(cx, cy, s * 0.40, 0, 2 * math.pi)
        ctx.set_source_rgb(*_CYAN)
        ctx.fill()
        ctx.new_path()
        ctx.move_to(cx, cy - 3.8)
        ctx.line_to(cx + 3.8, cy + 3.2)
        ctx.line_to(cx - 3.8, cy + 3.2)
        ctx.close_path()
        ctx.set_source_rgb(*_WHITE)
        ctx.set_line_width(1.4)
        ctx.stroke()
    elif kind in ("full_in_set", "point_full", "point_initial"):
        ctx.arc(cx, cy, s * 0.40, 0, 2 * math.pi)
        ctx.set_source_rgb(*(_EMERALD if kind == "point_initial" else _NAVY))
        ctx.fill()
        _rounded_rect(ctx, cx - 3.8, cy - 3.2, 7.6, 6.4, 1.2)
        ctx.set_source_rgb(*_WHITE)
        ctx.fill()
    elif kind == "warning":
        ctx.new_path()
        ctx.move_to(cx, 2.0)
        ctx.line_to(s - 2.0, s - 2.2)
        ctx.line_to(2.0, s - 2.2)
        ctx.close_path()
        ctx.set_source_rgb(*_AMBER)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.fill()
        ctx.set_source_rgb(*_WHITE)
        ctx.set_line_width(1.6)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.move_to(cx, 6.0)
        ctx.line_to(cx, s - 6.8)
        ctx.stroke()
        ctx.new_path()
        ctx.arc(cx, s - 4.3, 1.0, 0, 2 * math.pi)
        ctx.fill()
    return surf


def make_inline_icon(kind: str, size: int = 18) -> Optional[object]:
    """Return a Gtk.Image rendered from Cairo, or None if GTK/Cairo unavailable."""
    if cairo is None or Gdk is None or not hasattr(Gtk, "Image"):
        return None
    if not hasattr(Gdk, "pixbuf_get_from_surface"):
        return None
    pixels = int(round(size * ui_scale()))
    surf = render_inline_surface(kind, size=size, pixels=pixels)
    if surf is None:
        return None
    pixbuf = Gdk.pixbuf_get_from_surface(surf, 0, 0, pixels, pixels)
    if pixbuf is None:
        return None
    img = Gtk.Image.new_from_pixbuf(pixbuf)
    img.set_visible(True)
    return img


WIZARD_STEP_HEADERS: Dict[str, Tuple[str, int]] = {
    "backup_step1_mode_title": ("backup", 0),
    "backup_step2_mode_title": ("backup", 1),
    "backup_step3_mode_title": ("backup", 2),
    "backup_step4_mode_title": ("backup", 3),
    "backup_step5_mode_title2": ("backup", 4),
    "backup_step6_mode_title": ("backup", 5),
    "backup_step7_mode_title": ("backup", 6),
    "backup_step8_mode_title": ("backup", 7),
    "backup_step9_mode_title": ("backup", 8),
    "restore_step1_mode_title": ("restore", 0),
    "restore_step2_mode_title": ("restore", 1),
    "restore_step3_mode_title": ("restore", 2),
    "restore_step4_mode_title": ("restore", 3),
    "restore_step5_mode_title": ("restore", 4),
    "restore_step6_mode_title": ("restore", 5),
    "restore_step7_mode_title": ("restore", 6),
    "verify_step1_mode_title": ("verify", 0),
    "verify_step2_mode_title": ("verify", 1),
    "verify_step3_mode_title": ("verify", 2),
    "verify_step4_mode_title": ("verify", 3),
    "clone_step1_mode_title": ("clone", 0),
    "clone_step2_mode_title": ("clone", 1),
    "clone_step3_mode_title": ("clone", 2),
    "clone_step4_mode_title": ("clone", 3),
    "clone_step5_mode_title": ("clone", 4),
    "clone_step6_mode_title": ("clone", 5),
    "clone_step7_mode_title": ("clone", 6),
}


def install_wizard_step_headers(builder) -> List[object]:
    """Insert compact stepper + flow-diagram headers under each wizard step title."""
    installed = []
    if cairo is None or not hasattr(Gtk, "DrawingArea"):
        return installed
    for title_id, (mode, step_idx) in WIZARD_STEP_HEADERS.items():
        title_widget = builder.get_object(title_id)
        if title_widget is None or not hasattr(title_widget, "get_parent"):
            continue
        parent = title_widget.get_parent()
        if parent is None or not hasattr(parent, "pack_start"):
            continue
        header = create_wizard_step_header(mode, step_idx)
        if header is None:
            continue
        header.set_margin_top(2)
        header.set_margin_bottom(10)
        parent.pack_start(header, False, False, 0)
        if hasattr(parent, "reorder_child"):
            try:
                children = list(parent.get_children())
                title_pos = children.index(title_widget)
                parent.reorder_child(header, title_pos + 1)
            except (ValueError, Exception):
                pass
        installed.append(header)
    return installed


SUMMARY_STATUS_CONTAINERS: Dict[str, str] = {
    "backup": "backup_step9_content_vbox",
    "restore": "restore_step7_content_vbox",
    "verify": "verify_step4_content_vbox",
    "clone": "clone_step7_content_vbox",
}


def install_summary_status_icons(builder) -> Dict[str, StatusIconWidget]:
    """Attach a StatusIconWidget at the top of each mode's summary page."""
    badges: Dict[str, StatusIconWidget] = {}
    if cairo is None or not hasattr(Gtk, "DrawingArea") or not hasattr(Gtk, "Box"):
        return badges
    for mode_key, vbox_id in SUMMARY_STATUS_CONTAINERS.items():
        vbox = builder.get_object(vbox_id)
        if vbox is None or not hasattr(vbox, "pack_start"):
            continue
        badge = StatusIconWidget(size=34)
        if badge.widget is None:
            continue
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_halign(Gtk.Align.CENTER)
        row.set_margin_top(6)
        row.pack_start(badge.widget, False, False, 0)
        row.show_all()
        vbox.pack_start(row, False, False, 0)
        if hasattr(vbox, "reorder_child"):
            try:
                vbox.reorder_child(row, 0)
            except Exception:
                pass
        badges[mode_key] = badge
    return badges


def _draw_branch_bus(
    ctx,
    width: float,
    height: float,
    full_x: float,
    child_xs: List[float],
    active_index: Optional[int] = None,
    active_color: Tuple[float, float, float] = (0.02, 0.59, 0.41),
) -> None:
    """Draw orthogonal 1-hop bus lines from top Full card to Diff cards below (no Diff->Diff)."""
    if not child_xs or width <= 2 or height <= 4:
        return
    h = float(height)
    bus_y = max(4.0, min(8.5, h * 0.42))
    tip_y = h - 1.0
    head_y = max(bus_y + 2.0, h - 5.5)

    def _draw_arrowhead(cx: float, rgb: Tuple[float, float, float]) -> None:
        ctx.new_path()
        ctx.move_to(cx - 3.6, head_y)
        ctx.line_to(cx + 3.6, head_y)
        ctx.line_to(cx, tip_y)
        ctx.close_path()
        ctx.set_source_rgb(*rgb)
        ctx.fill()

    xs = [float(full_x)] + [float(c) for c in child_xs]
    min_x, max_x = min(xs), max(xs)
    gray = (0.58, 0.64, 0.72)

    ctx.save()
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    ctx.set_source_rgb(*gray)
    ctx.set_line_width(1.5)

    ctx.new_path()
    ctx.move_to(full_x, 0.0)
    ctx.line_to(full_x, bus_y)
    ctx.stroke()

    if max_x - min_x > 0.5:
        ctx.new_path()
        ctx.move_to(min_x, bus_y)
        ctx.line_to(max_x, bus_y)
        ctx.stroke()

    for cx in child_xs:
        ctx.new_path()
        ctx.move_to(cx, bus_y)
        ctx.line_to(cx, head_y)
        ctx.stroke()
        _draw_arrowhead(cx, gray)

    if isinstance(active_index, int) and 0 <= active_index < len(child_xs):
        acx = float(child_xs[active_index])
        cmin, cmax = min(full_x, acx), max(full_x, acx)
        ctx.set_source_rgb(*active_color)
        ctx.set_line_width(2.2)

        ctx.new_path()
        ctx.move_to(full_x, 0.0)
        ctx.line_to(full_x, bus_y)
        ctx.stroke()

        if cmax - cmin > 0.5:
            ctx.new_path()
            ctx.move_to(cmin, bus_y)
            ctx.line_to(cmax, bus_y)
            ctx.stroke()

        ctx.new_path()
        ctx.move_to(acx, bus_y)
        ctx.line_to(acx, head_y)
        ctx.stroke()
        _draw_arrowhead(acx, active_color)

    ctx.restore()


def make_branch_bus_widget(
    full_widget,
    child_widgets: List[object],
    active_index: Optional[int] = None,
    active_color: Tuple[float, float, float] = (0.02, 0.59, 0.41),
):
    """Create a Gtk.DrawingArea rendering orthogonal Full->Diff connectors and state."""
    state = {
        "active_index": active_index,
        "active_color": active_color,
        "full_widget": full_widget,
        "child_widgets": list(child_widgets or ()),
    }
    if (
        cairo is None
        or not hasattr(Gtk, "DrawingArea")
        or full_widget is None
        or not state["child_widgets"]
        or not hasattr(full_widget, "translate_coordinates")
    ):
        return None, state

    da = Gtk.DrawingArea()
    da.set_size_request(-1, 18)
    if hasattr(da, "set_halign") and hasattr(Gtk, "Align"):
        da.set_halign(Gtk.Align.FILL)

    def _center_x(widget, fallback_x: float) -> float:
        try:
            w_alloc = widget.get_allocated_width()
            if w_alloc > 1 and widget.get_mapped() and da.get_mapped():
                coords = widget.translate_coordinates(da, w_alloc / 2.0, 0)
                if coords is not None:
                    return float(coords[0])
        except Exception:
            pass
        return fallback_x

    def _on_draw(widget, ctx):
        alloc = widget.get_allocation()
        w = max(2.0, float(alloc.width))
        h = max(6.0, float(alloc.height))
        fx = _center_x(state["full_widget"], w / 2.0)
        n = len(state["child_widgets"])
        cxs = [
            _center_x(cw, w * (idx + 0.5) / max(1, n))
            for idx, cw in enumerate(state["child_widgets"])
        ]
        _draw_branch_bus(
            ctx,
            w,
            h,
            fx,
            cxs,
            active_index=state.get("active_index"),
            active_color=state.get("active_color") or (0.02, 0.59, 0.41),
        )
        return False

    da.connect("draw", _on_draw)
    return da, state
