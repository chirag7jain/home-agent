"""Remote control from your phone, for steps only a person should do (CAPTCHAs, "verify you're human").

You get a screenshot with a lettered/numbered grid and reply with what to do; the code does exactly that on the
page and sends a fresh screenshot. Claude isn't involved: it doesn't see your replies and doesn't solve anything.

    click C4 D4 E5      click cells (C4/7: finer spot inside C4, phone-keypad numbering 1-9)
    click 412,300       click a pixel position
    type xk7p2          type text
    key enter           press a key (enter, tab, esc, backspace, space, up, down, left, right)
    hold D6 5           press and hold D6 for 5 seconds
    drag B7 G7          drag (e.g. a slider)
    shot                fresh screenshot
    done / skip         finish
"""

from __future__ import annotations

import asyncio
import io
import math
import re
import string

COLS = string.ascii_uppercase
CELL = 100  # CSS pixels per grid cell
KEYS = {"enter": "Enter", "return": "Enter", "tab": "Tab", "esc": "Escape", "escape": "Escape",
        "backspace": "Backspace", "space": " ", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft",
        "right": "ArrowRight", "delete": "Delete"}

HELP = ("Reply with: click C4 D4 · click C4/7 · click 412,300 · type abc · key enter · hold D6 5 · "
        "drag B7 G7 · shot · done · skip")


class RemoteError(ValueError):
    pass


class RemoteControl:
    def __init__(self, page, cell: int = CELL):
        self.page, self.cell = page, cell
        self.size = (1280, 800)

    async def _viewport(self) -> tuple[int, int]:
        vp = self.page.viewport_size
        if vp:
            return vp["width"], vp["height"]
        w, h = await self.page.evaluate("[innerWidth, innerHeight]")
        return int(w), int(h)

    async def shot(self) -> bytes:
        """Screenshot (CSS pixels, so cells map to clicks) with the grid drawn on top."""
        from PIL import Image, ImageDraw, ImageFont

        png = await self.page.screenshot(type="png", scale="css")
        img = Image.open(io.BytesIO(png)).convert("RGB")
        self.size = img.size
        draw = ImageDraw.Draw(img, "RGBA")
        try:
            font = ImageFont.load_default(size=16)
        except TypeError:  # older Pillow
            font = ImageFont.load_default()
        w, h = img.size
        cols, rows = math.ceil(w / self.cell), math.ceil(h / self.cell)
        for c in range(1, cols):
            draw.line([(c * self.cell, 0), (c * self.cell, h)], fill=(255, 0, 80, 110), width=1)
        for r in range(1, rows):
            draw.line([(0, r * self.cell), (w, r * self.cell)], fill=(255, 0, 80, 110), width=1)
        for c in range(cols):
            for r in range(rows):
                label = f"{COLS[c]}{r + 1}"
                x, y = c * self.cell + 3, r * self.cell + 2
                draw.rectangle([x - 1, y - 1, x + 8 * len(label) + 4, y + 17], fill=(0, 0, 0, 120))
                draw.text((x + 1, y), label, fill=(255, 255, 255, 230), font=font)
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()

    def point(self, token: str) -> tuple[float, float]:
        token = token.strip().upper()
        m = re.fullmatch(r"(\d{1,4}),(\d{1,4})", token)
        if m:
            x, y = int(m.group(1)), int(m.group(2))
        else:
            m = re.fullmatch(r"([A-Z])(\d{1,2})(?:/([1-9]))?", token)
            if not m:
                raise RemoteError(f"“{token}” isn't a cell like C4 or C4/7, or a position like 412,300")
            col, row, sub = COLS.index(m.group(1)), int(m.group(2)) - 1, m.group(3)
            x, y = col * self.cell + self.cell / 2, row * self.cell + self.cell / 2
            if sub:  # 3x3 inside the cell, numbered like a phone keypad
                i = int(sub) - 1
                x = col * self.cell + (i % 3 + 0.5) * self.cell / 3
                y = row * self.cell + (i // 3 + 0.5) * self.cell / 3
        w, h = self.size
        if not (0 <= x < w and 0 <= y < h):
            raise RemoteError(f"{token} is outside the screenshot")
        return x, y

    async def run(self, command: str) -> str:
        """Do one command; returns a short line describing what was done."""
        parts = command.strip().split()
        if not parts:
            raise RemoteError("Empty command. " + HELP)
        verb, args = parts[0].lower(), parts[1:]
        mouse, kb = self.page.mouse, self.page.keyboard
        if verb == "click":
            if not args:
                raise RemoteError("click what? e.g. click C4 D4")
            points = [self.point(a) for a in args]
            for x, y in points:
                await mouse.click(x, y, delay=60)
                await asyncio.sleep(0.25)
            return f"Clicked {' '.join(a.upper() for a in args)}"
        if verb == "type":
            text = command.strip()[len(parts[0]):].strip()
            if not text:
                raise RemoteError("type what? e.g. type xk7p2")
            await kb.type(text, delay=60)
            return "Typed it"
        if verb == "key":
            name = (args[0] if args else "").lower()
            if name not in KEYS:
                raise RemoteError(f"key must be one of: {', '.join(KEYS)}")
            await kb.press(KEYS[name])
            return f"Pressed {name}"
        if verb == "hold":
            if not args:
                raise RemoteError("hold what? e.g. hold D6 5")
            x, y = self.point(args[0])
            secs = min(float(args[1]) if len(args) > 1 else 3.0, 20.0)
            await mouse.move(x, y)
            await mouse.down()
            await asyncio.sleep(secs)
            await mouse.up()
            return f"Held {args[0].upper()} for {secs:g}s"
        if verb == "drag":
            if len(args) != 2:
                raise RemoteError("drag from to, e.g. drag B7 G7")
            (x1, y1), (x2, y2) = self.point(args[0]), self.point(args[1])
            await mouse.move(x1, y1)
            await mouse.down()
            await mouse.move(x2, y2, steps=25)
            await mouse.up()
            return f"Dragged {args[0].upper()} → {args[1].upper()}"
        if verb in ("shot", "screenshot", "refresh"):
            return "Fresh screenshot"
        raise RemoteError(f"Don't know “{verb}”. " + HELP)
