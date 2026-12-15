"""Small Telegram-native rich cards, with a matching readable fallback."""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
from pathlib import Path


@dataclass(frozen=True)
class Card:
    plain: str
    html: str
    photo: Path | None = None
    short_caption: str | None = None
    short_keyboard: list[list[dict]] | None = None


def _html(value: str) -> str:
    return escape(value).replace("\n", "<br>")


_BOARD_IMAGE = '<img src="tg://photo?id=board"/>'
_CLASSIC_LABELS = ("Бюджет:", "Вручение:", "Жеребьёвка:", "Хочу получить:",
                   "Лучше не дарить:", "Что хочет получить:", "Что не хочет получить:")


def with_art(html: str, artwork: str) -> str:
    """Expose utility headings first; invitation and result retain their covers."""
    head, end, body = html.partition("</h3>")
    if artwork in {"plan", "wish"} and head.startswith("<h3>") and end:
        return head + end + _BOARD_IMAGE + "\n" + body
    return _BOARD_IMAGE + "\n" + html


def classic_caption(value: str) -> str:
    """Only our headline and standalone labels get markup; notes remain text."""
    title, newline, body = value.partition("\n")
    lines = []
    for line in body.split("\n"):
        label = next((x for x in _CLASSIC_LABELS if line == x or line.startswith(x + " ")), None)
        if label:
            lines.append("<b>" + escape(label, quote=False) + "</b>" + escape(line[len(label):], quote=False))
        else:
            lines.append(escape(line, quote=False))
    return "<b>" + escape(title, quote=False) + "</b>" + newline + "\n".join(lines)


def card(title: str, *, lead: str = "", lines: tuple[str, ...] = (),
         note: str = "", sample: str = "", sections: tuple[tuple[str, str], ...] = (),
         ticket: str = "", bullets: tuple[str, ...] = (),
         help: tuple[str, str] | None = None, checklist: tuple[tuple[str, bool], ...] = (), artwork: str = "",
         divide: bool = False, short_caption: str | None = None,
         short_keyboard: list[list[dict]] | None = None,
         moments: tuple[tuple[str, int, str], ...] = ()) -> Card:
    """All inputs are text; only this module chooses tags."""
    plain = [title]
    rich = [f"<h3>{_html(title)}</h3>"]
    if lead:
        plain.append(lead)
        rich.append(f"<p>{_html(lead)}</p>")
    if sample:
        plain.append(f"Пример: {sample}")
        rich.append(f"<p>Пример: <code>{_html(sample)}</code></p>")
    if ticket:
        plain.append(ticket)
        rich.append(f"<blockquote><b>{_html(ticket)}</b></blockquote>")
    if lines:
        plain.append("\n".join(lines))
        formatted = []
        for line in lines:
            label, sep, body = line.partition(": ")
            formatted.append(f"<b>{_html(label)}:</b> {_html(body)}" if sep else _html(line))
        rich.append("<p>" + "<br>".join(formatted) + "</p>")
    for label, unix, fallback in moments:
        plain.append(f"{label}: {fallback}")
        if type(unix) is not int or unix <= 0:
            raise ValueError("invalid card timestamp")
        rich.append(f'<p><b>{_html(label)}:</b> <tg-time unix="{unix}" format="wDT">{_html(fallback)}</tg-time></p>')
    if bullets:
        plain.append("\n".join("• " + line for line in bullets))
        rich.append("<ul>" + "".join(f"<li>{_html(line)}</li>" for line in bullets) + "</ul>")
    if divide and sections:
        rich.append("<hr>")
    for label, value in sections:
        plain.append(f"{label}:\n{value}")
        rich.append(f"<p><b>{_html(label)}</b><br>{_html(value)}</p>")
    if note:
        plain.append(note)
        rich.append(f"<p><i>{_html(note)}</i></p>")
    if checklist:
        items = "".join(
            f'<li><input type="checkbox"{" checked" if done else ""}>{_html(label)}</li>'
            for label, done in checklist)
        task_list = "<ul>" + items + "</ul>"
        fallback = []
        for state, title_text in ((True, "Заполнили"), (False, "Пока нет")):
            names = ", ".join(label for label, done in checklist if done == state)
            if names:
                fallback.append(f"{title_text}: {names}")
        if help:
            label, footer = help
            plain.append("\n".join(filter(None, (label, *fallback, footer))))
            extra = f"<p>{_html(footer)}</p>" if footer else ""
            rich.append(f"<details><summary>{_html(label)}</summary>{task_list}{extra}</details>")
        else:
            plain.append("\n".join(fallback))
            rich.append(task_list)
    elif help:
        label, body = help
        plain.append(f"{label}\n{body}")
        rich.append(f"<details><summary>{_html(label)}</summary><p>{_html(body)}</p></details>")
    photo = Path(__file__).with_name("art") / f"{artwork}.jpg" if artwork in ("invite", "plan", "wish", "letter") else None
    return Card("\n\n".join(plain), "".join(rich), photo, short_caption, short_keyboard)
