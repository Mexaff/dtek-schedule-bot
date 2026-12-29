"""Графік відключень картинкою-таблицею: рядки — дні (сьогодні, завтра), стовпці — години, як на сайті ДТЕК.
Потрібні Pillow і шрифт з кирилицею (на Linux: apt python3-pil fonts-dejavu-core). Без них render() → None,
і бот надсилає графік текстом."""

import io
import os
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

S = 2  # масштаб: малюємо вдвічі більше, щоб текст лишався чітким після стиснення Telegram
FONTS = [os.environ.get("DTEK_BOT_FONT", ""),
         "/usr/share/fonts/truetype/dejavu/DejaVuSans{}.ttf", "C:/Windows/Fonts/arial{}.ttf"]
LABEL_W, CELL_W, HEAD_H, ROW_H, PAD = 150, 34, 70, 44, 12
BORDER, OFF, MAYBE, TEXT, ICON, YELLOW = "#c9c9c9", "#d4d4d4", "#ffe2b8", "#1d1d1d", "#2b2b2b", "#f6c700"
# стан години: (ліва половина, права половина), кожна — "on" / "off" / "maybe"
HALVES = {"no": ("off", "off"), "first": ("off", "on"), "second": ("on", "off"),
          "maybe": ("maybe", "maybe"), "mfirst": ("maybe", "on"), "msecond": ("on", "maybe")}


def _font(size, bold=False):
    for pattern in FONTS:
        if not pattern:
            continue
        path = pattern.format("-Bold" if bold and "DejaVu" in pattern else "bd" if bold else "") \
            if "{}" in pattern else pattern
        try:
            return ImageFont.truetype(path, size * S)
        except OSError:
            continue
    return ImageFont.load_default(size * S)


def _bolt(draw, x, y, w, h, color, crossed=False):
    """Блискавка в клітинці (x, y, w, h); crossed — перекреслена («світла немає»)."""
    pts = [(0.58, 0.08), (0.28, 0.55), (0.48, 0.55), (0.40, 0.92), (0.74, 0.42), (0.54, 0.42), (0.66, 0.08)]
    draw.polygon([(x + px * w, y + py * h) for px, py in pts], fill=color, outline=ICON)
    if crossed:
        draw.line([(x + 0.25 * w, y + 0.2 * h), (x + 0.78 * w, y + 0.8 * h)], fill=ICON, width=2 * S)


def _days(r):
    """[(«Сьогодні 14.12», {"1": "yes", …})] — дні, для черги яких є погодинний графік."""
    schedule, group, out = r.get("schedule") or {}, r.get("group"), []
    for key, title in (("today", "Сьогодні"), ("tomorrow", "Завтра")):
        day = schedule.get(key)
        g = ((day or {}).get("groups") or {}).get(group) or {}
        if day and g.get("available") and g.get("slots"):
            out.append((f"{title} {datetime.fromisoformat(day['date']):%d.%m}", g["slots"]))
    return out


def render(r):
    """Відповідь /api/lookup → PNG (bytes) або None, якщо малювати нічого."""
    days = _days(r)
    if not days:
        return None
    used = {v for _, slots in days for v in slots.values()}
    legend = [("on", "Світло є"), ("no", "Світла немає"), ("first", "Світла не буде\nперші 30 хв."),
              ("second", "Світла не буде\nдругі 30 хв.")]
    if used & {"maybe", "mfirst", "msecond"}:
        legend.append(("maybe", "Можливе\nвимкнення"))
    width = PAD * 2 + LABEL_W + 24 * CELL_W
    table_h = HEAD_H + ROW_H * len(days)
    height = PAD + table_h + 20 + 46 + PAD
    img = Image.new("RGB", (width * S, height * S), "white")
    d = ImageDraw.Draw(img)
    f_small, f_bold, f_legend = _font(11, True), _font(13, True), _font(13)
    x0, y0 = PAD, PAD

    def box(x, y, w, h, fill=None):
        d.rectangle([x * S, y * S, (x + w) * S, (y + h) * S], fill=fill, outline=BORDER, width=S)

    box(x0, y0, LABEL_W, HEAD_H)
    d.multiline_text(((x0 + 8) * S, (y0 + HEAD_H / 2) * S), "Часові\nпроміжки", font=f_bold, fill=TEXT, anchor="lm")
    for h in range(24):
        x = x0 + LABEL_W + h * CELL_W
        box(x, y0, CELL_W, HEAD_H)
        label = Image.new("RGBA", (HEAD_H * S, CELL_W * S), (255, 255, 255, 0))
        ImageDraw.Draw(label).text((HEAD_H * S / 2, CELL_W * S / 2), f"{h:02d}-{h + 1:02d}", font=f_small,
                                   fill=TEXT, anchor="mm")
        img.paste(label.rotate(90, expand=True), (x * S, y0 * S), label.rotate(90, expand=True))
    for row, (title, slots) in enumerate(days):
        y = y0 + HEAD_H + row * ROW_H
        box(x0, y, LABEL_W, ROW_H)
        d.text(((x0 + 8) * S, (y + ROW_H / 2) * S), title, font=f_bold, fill=TEXT, anchor="lm")
        for h in range(24):
            x = x0 + LABEL_W + h * CELL_W
            v = slots.get(str(h + 1), "yes")
            _cell(d, x, y, CELL_W, ROW_H, v)
            box(x, y, CELL_W, ROW_H)
    # легенда
    ly, lx = y0 + table_h + 20, x0
    for value, text in legend:
        _cell(d, lx, ly, 40, 40, value)
        box(lx, ly, 40, 40)
        d.multiline_text(((lx + 50) * S, (ly + 20) * S), text, font=f_legend, fill="#444444", anchor="lm")
        lx += 50 + max(d.textlength(line, font=f_legend) for line in text.split("\n")) / S + 30
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def blank():
    """Картинка без графіка: замінити чужу, поки графіка нової адреси немає (фото на текст Telegram не міняє)."""
    w, h = PAD * 2 + LABEL_W + 24 * CELL_W, 160
    img = Image.new("RGB", (w * S, h * S), "white")
    ImageDraw.Draw(img).text((w * S / 2, h * S / 2), "Графіка поки немає", font=_font(24, True), fill=TEXT, anchor="mm")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def _cell(d, x, y, w, h, v):
    """Заливка й значок однієї години: повна, перша чи друга половина; «можливо» — помаранчева."""
    left, right = HALVES.get(v, ("on", "on"))
    for i, half in enumerate((left, right)):
        if half != "on":
            hx = x + i * w / 2
            d.rectangle([hx * S, y * S, (hx + w / 2) * S, (y + h) * S], fill=OFF if half == "off" else MAYBE)
    s = min(w, h) * 0.62
    bx, by = (x + (w - s) / 2) * S, (y + (h - s) / 2) * S
    if left == right == "off":
        _bolt(d, bx, by, s * S, s * S, ICON, crossed=True)
    elif "off" in (left, right):
        _bolt(d, bx, by, s * S, s * S, YELLOW)
    elif "maybe" in (left, right):
        _bolt(d, bx, by, s * S, s * S, "#ff9800")
