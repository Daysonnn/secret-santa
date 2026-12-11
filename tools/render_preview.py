#!/usr/bin/env python3
"""Render Telegram-like, explicitly labelled offline conversation previews.

Usage: python tools/render_preview.py screens.json output_dir [--browser /path/to/chromium]
Optional design-tool dependency: Playwright (not imported by the bot).
Each input screen: {slug, text, keyboard}; or {slug, messages: [{text, keyboard}, ...]}.
Messages may include rich_html, rich_message.html, parse_mode=HTML, and message_id.
A repeated message_id replaces the message rather than adding a chat bubble.
Allowed photo keys: "invite", "plan", "wish", "letter". These are shipped local JPEGs.
Keyboard may be Telegram's {inline_keyboard: [[{text, ...}]]} or the rows alone.
The script does not use any Telegram API, make network requests, or fabricate chat copy.
Use fictional fixtures only: the resulting PNG preserves all visible text of those fixtures.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import sys
from html import escape
from html.parser import HTMLParser
from pathlib import Path


SCREENS = {
    'group': 'Приглашение в игру',
    'welcome': 'Первое сообщение в группе',
    'setup-hint': 'Видно только нажавшему',
    'draft': 'Черновик в личке',
    'organizer': 'Панель организатора',
    'recipient': 'Личный конверт',
    'wishes': 'Лист пожеланий',
    'create': 'Создание игры',
    'wish-entry': 'Ввод пожеланий',
    'draw-time': 'Настройка жеребьёвки',
}

# Fixture strings are never used as paths. These are the only presentation assets.
_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO))
from santa_bot.cards import classic_caption
_PHOTOS = {
    'invite': (_REPO / 'santa_bot/art/invite.jpg', 'Иллюстрация к приглашению'),
    'letter': (_REPO / 'santa_bot/art/letter.jpg', 'Иллюстрация к личному конверту'),
    'plan': (_REPO / 'santa_bot/art/plan.jpg', 'Иллюстрация к панели организатора'),
    'wish': (_REPO / 'santa_bot/art/wish.jpg', 'Иллюстрация к списку пожеланий'),
}


def photo_html(key: object) -> str:
    if key is None:
        return ''
    if not isinstance(key, str) or key not in _PHOTOS:
        raise ValueError('photo must be a shipped artwork key: invite, plan, wish, or letter')
    path, alt = _PHOTOS[key]
    # Even a repository symlink must not turn a fixed asset into a wider file read.
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError(f'packaged artwork missing, linked, or oversized: {key}')
    raw = path.read_bytes()
    if not raw.startswith(b'\xff\xd8\xff') or not raw.endswith(b'\xff\xd9'):
        raise ValueError(f'packaged artwork is not a JPEG: {key}')
    data = base64.b64encode(raw).decode('ascii')
    return f'<img class="bot-photo" src="data:image/jpeg;base64,{data}" alt="{alt}">'


# Editorial framing is deliberately outside the chat. The preview has no invented
# clock, progress, animated reactions, Telegram avatar, inline image, or button state.
# Source: core.telegram.org/bots/api#rich-message-formatting-options
STYLE = """
*{box-sizing:border-box}
html,body{margin:0;color:#e9eaec;background:#13241e;font-family:Arial,"DejaVu Sans",sans-serif}
main{width:100%;max-width:430px;padding:22px 16px 16px;background:#13241e}
.masthead,.foot,.meta{display:flex;align-items:center}
.masthead{justify-content:space-between;margin:0 6px 6px;padding:0 0 11px;border-bottom:1px solid #546056;font-size:10px;font-weight:650;letter-spacing:1.55px;color:#d4d6c6}
.series{font-variant-numeric:tabular-nums;letter-spacing:.6px}
.folio{margin:15px 6px 17px}
.folio h1{font:normal 27px/1.12 Georgia,"DejaVu Serif",serif;letter-spacing:-.7px;margin:0;color:#fff4d8}
.chat{overflow:hidden;border:1px solid #45524d;border-radius:12px;background:#142028}
.meta{gap:10px;padding:11px 13px;background:#202e39;border-bottom:1px solid #334249}
.avatar{display:grid;place-items:center;width:34px;height:34px;flex-shrink:0;border-radius:50%;font-weight:550;font-size:13px;color:#dee7e1;background:#45675b}
.group .avatar{background:#61574b;color:#f5e1be}
.contact{font-size:15px;line-height:18px;font-weight:650}.status{margin-top:2px;color:#b1c2cd;font-size:12px}
.wall{padding:16px 12px 19px;background:#142029}
.msgset+.msgset{margin-top:12px}
.reply{width:fit-content;max-width:100%;min-width:100px}
.bubble{width:100%;padding:11px 13px 12px;background:#273a47;color:#f2f5f8;border-radius:13px 13px 13px 4px;font-size:15px;line-height:1.4;overflow-wrap:anywhere;letter-spacing:0;font-variant-ligatures:none}
.sender{display:block;color:#83c9e6;font-weight:650;font-size:13px;margin:0 0 5px}
.plain,.regular,.rich p,.rich li,.rich blockquote,.rich footer{white-space:pre-line}
.rich>*{margin:0}.rich>*+*{margin-top:7px}.rich h3{font-size:20px;line-height:1.18;letter-spacing:-.35px}.rich h4{font-size:17px;line-height:1.28}.rich blockquote,.regular blockquote{margin:7px 0;padding:6px 10px;border-left:3px solid #7fbce0;border-radius:3px;background:#314958}.rich blockquote p{margin:0}.rich blockquote p+p{margin-top:4px}
.rich hr{border:0;border-top:1px solid #50616a;margin:11px 0}.rich ul,.rich ol{padding-inline-start:20px}.rich li+li{margin-top:2px}.rich footer{font-size:13px;color:#c0cbd3}
.rich details{padding:2px 0}.rich summary{cursor:default;color:#a8d1e8;font-weight:600}.rich details[open]>*+*{margin:5px 0 0}.rich li p{margin:0}
.bot-photo{display:block;width:100%;height:auto;border-radius:7px;object-fit:contain}
.bot-photo+*,.rich .bot-photo+*{margin-top:10px}.rich .bot-photo:not(:first-child){margin-top:10px}
.reply.illustrated{width:100%}
.rich a,.regular a{color:#8ac7f2}.rich code,.regular code{font-family:monospace}.spoiler{color:transparent;border-radius:3px;background:#8b9ba8}
.keyboard{display:flex;flex-direction:column;gap:3px;margin-top:3px}
.kbrow{display:flex;gap:3px}.key{flex:1;min-width:0;white-space:normal;overflow-wrap:anywhere;text-align:center;border-radius:5px;background:#344a58;line-height:1.23;padding:10px 6px;color:#f3f6f7;font-size:14px;font-weight:550}
.key.primary{background:#286b9c}.key.success{background:#2c6e56}.key.danger{background:#954757}
.key{min-height:44px;display:grid;place-items:center}
.light main{background:#f2eee5}
.light .masthead{color:#3d4c43;border-color:#96a49a}.light .folio h1{color:#18362a}.light .foot{color:#485d51}
.light .chat{border-color:#b9c9c4}.light .meta{background:#fff;border-color:#c5d5d0}
.light .contact{color:#1e2d38}.light .status{color:#4b606d}.light .wall{background:#e2ece9}
.light .bubble{background:#fff;color:#15232c}.light .sender,.light .rich summary{color:#195175}
.light .rich blockquote,.light .regular blockquote{background:#e5f1f6}
.light .rich hr{border-color:#a6bbc3}.light .rich a,.light .regular a{color:#135276}
.light .key{background:#dce7ee;color:#192f3e}.light .key.primary{background:#245d87;color:#fff}
.light .key.success{background:#24604c;color:#fff}.light .key.danger{background:#8c3d4c;color:#fff}
.foot{margin:12px 6px 0;color:#bdc6b8;font-size:10.5px;line-height:1.4}
"""
def text_html(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} must be a nonempty string')
    return escape(value)


class SafeMarkup(HTMLParser):
    """Serialize a small allowlist from scratch. Never copy a URL or arbitrary attribute."""
    tags = {"h3","h4","p","b","strong","i","em","blockquote","hr","ul","ol","li",
            "br","footer","details","summary","code","u","s","a"}
    blocked = {"script","style","iframe","object","svg","math","template","textarea","noscript"}
    voids = {"br","hr"}
    def __init__(self, photo: str = ''):
        super().__init__(convert_charrefs=True)
        self.photo = photo
        self.photo_placed = False
        self.parts = []
        self.stack = []
        self.suppressed = []

    def handle_starttag(self, tag, attrs):
        if tag in self.blocked:
            self.suppressed.append(tag)
            return
        if self.suppressed:
            return
        if tag == 'img' and self.photo and not self.photo_placed:
            # Recognise only the Telegram-native placeholder; never load the provided src.
            src = next((v for a,v in attrs if a == 'src'), None)
            if isinstance(src, str) and re.fullmatch(r'tg://photo\?id=[A-Za-z0-9_-]{1,64}', src):
                self.parts.append(self.photo)
                self.photo_placed = True
        elif tag == 'tg-spoiler':
            self.parts.append('<span class="spoiler">')
            self.stack.append((tag, 'span'))
        elif tag in self.tags:
            attr = ' open' if tag == 'details' and any(a == 'open' for a,_ in attrs) else ''
            self.parts.append(f'<{tag}{attr}>')
            if tag not in self.voids:
                self.stack.append((tag, tag))

    def handle_endtag(self, tag):
        if self.suppressed:
            if tag == self.suppressed[-1]:
                self.suppressed.pop()
            return
        if any(source == tag for source,_ in self.stack):
            while self.stack:
                source, rendered = self.stack.pop()
                self.parts.append(f'</{rendered}>')
                if source == tag:
                    return

    def handle_data(self, data):
        if not self.suppressed:
            self.parts.append(escape(data))

    def finish(self):
        self.close()
        while self.stack:
            self.parts.append('</'+self.stack.pop()[1]+'>')
        return ('' if self.photo_placed else self.photo) + ''.join(self.parts)


def message_body(message: dict) -> str:
    photo = photo_html(message.get('photo'))
    rich = message.get('rich_html')
    if rich is None and isinstance(message.get('rich_message'), dict):
        rich = message['rich_message'].get('html')
    standard = message.get('parse_mode', '') == 'HTML'
    if rich is None and not standard:
        return photo+'<div class="plain">'+text_html(message['text'], field='message')+'</div>'
    source = rich if rich is not None else message['text']
    if not isinstance(source, str) or not source.strip():
        raise ValueError('message markup must be a nonempty string')
    parser = SafeMarkup(photo)
    parser.feed(source)
    mode = 'rich' if rich is not None else 'regular'
    return f'<div class="{mode}">{parser.finish()}</div>'


def keyboard_html(keys: object) -> str:
    if isinstance(keys, dict):
        keys = keys.get('inline_keyboard', [])
    if not keys:
        return ''
    if not isinstance(keys, list):
        raise ValueError('keyboard must contain rows')
    rows = []
    for row in keys:
        if not isinstance(row, list) or not row:
            raise ValueError('keyboard row must contain buttons')
        buttons = []
        for item in row:
            label = item.get('text') if isinstance(item, dict) else item
            style = item.get('style') if isinstance(item, dict) else None
            css = ' '+style if style in ('primary','success','danger') else ''
            buttons.append(f'<div class="key{css}">{text_html(label,field="button")}</div>')
        rows.append('<div class="kbrow">'+''.join(buttons)+'</div>')
    return '<div class="keyboard">'+''.join(rows)+'</div>'


def current_messages(messages: list) -> list:
    """Return one current version per message, preserving original conversation order."""
    current, index = [], {}
    for message in messages:
        mid = message.get('message_id')
        if mid is not None and mid in index:
            current[index[mid]] = message
        else:
            if mid is not None:
                index[mid] = len(current)
            current.append(message)
    return current


def document(screen: dict, number: int | None = None, total: int | None = None, *,
             theme: str = "dark", mode: str = "native") -> str:
    if theme not in ("light", "dark") or mode not in ("native", "classic"):
        raise ValueError("invalid design preview variant")
    title = SCREENS[screen['slug']]
    n = number or list(SCREENS).index(screen['slug']) + 1
    total = total or len(SCREENS)
    group = screen['slug'] in {'group', 'welcome', 'setup-hint'}
    contact = text_html(screen.get('chat_title', 'Группа обмена' if group else 'Тайный Санта'), field='chat_title')
    avatar = 'Г' if group else 'ТС'
    status = 'групповой чат' if group else 'бот'
    sender = '<span class="sender">Тайный Санта</span>' if group else ''
    chat_class = 'chat group' if group else 'chat'
    content = []
    for message in current_messages(screen.get('messages', [screen])):
        if mode == "classic" and message.get("photo"):
            if len(message["text"].encode("utf-16-le")) > 2048:
                raise ValueError("classic preview requires a fixture that fits the real photo caption")
            body = message_body({"text": classic_caption(message["text"]), "parse_mode": "HTML",
                                 "photo": message["photo"]})
        else:
            body = message_body(message)
        keyboard = keyboard_html(message.get('keyboard', message.get('reply_markup', [])))
        art_class = " illustrated" if message.get('photo') else ""
        content.append(f'<section class="msgset"><div class="reply{art_class}"><div class="bubble">{sender}{body}</div>{keyboard}</div></section>')
    if not content:
        raise ValueError('each screen needs at least one message')
    return f'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><style>{STYLE}</style></head><body class="{theme}"><main><header class="masthead"><span>ТАЙНЫЙ САНТА</span><span class="series">{n:02d} / {total:02d}</span></header><div class="folio"><h1>{title}</h1></div><article class="{chat_class}"><div class="meta"><span class="avatar">{avatar}</span><div><div class="contact">{contact}</div><div class="status">{status}</div></div></div><div class="wall">{''.join(content)}</div></article><footer class="foot">Локальное демо · {"фото с подписью" if mode == "classic" else "Rich Messages"}. Не скриншот Telegram.</footer></main></body></html>'''


def render(infile: Path, outdir: Path, browser_path: str | None = None, *,
           width: int = 430, theme: str = "dark", mode: str = "native") -> None:
    from playwright.sync_api import sync_playwright
    screens = json.loads(infile.read_text(encoding='utf-8'))
    if not isinstance(screens, list) or not all(isinstance(x, dict) for x in screens):
        raise ValueError('supply a list of screens')
    slugs = {x.get('slug') for x in screens}
    if len(slugs) != len(screens) or not {'group', 'organizer', 'recipient'} <= slugs <= set(SCREENS):
        raise ValueError('supply group, organizer, recipient, and optionally other known cards')
    outdir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        # Prefer managed browser, where installed, then system Chromium.
        executable = browser_path or os.environ.get('PREVIEW_CHROMIUM')
        if not executable and not Path(pw.chromium.executable_path).exists():
            executable = shutil.which('chromium') or shutil.which('google-chrome')
        browser = pw.chromium.launch(executable_path=executable, headless=True)
        ctx = browser.new_context(viewport={'width':width,'height':800},device_scale_factor=2,offline=True,java_script_enabled=False)
        page = ctx.new_page()
        try:
            for number, screen in enumerate(screens, 1):
                page.set_content(document(screen, number, len(screens), theme=theme, mode=mode))
                for img in page.locator('.bot-photo').all():
                    img.evaluate("(image) => image.decode()")
                page.locator('main').screenshot(path=str(outdir / f'{screen["slug"]}.png'), animations='disabled')
        finally:
            ctx.close()
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixture', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--browser', metavar='PATH', help='Chromium executable path')
    parser.add_argument('--width', type=int, choices=(320, 360, 430), default=430)
    parser.add_argument('--theme', choices=("dark", "light"), default="dark")
    parser.add_argument('--mode', choices=("native", "classic"), default="native")
    args = parser.parse_args()
    render(args.fixture,args.output,args.browser, width=args.width, theme=args.theme, mode=args.mode)
