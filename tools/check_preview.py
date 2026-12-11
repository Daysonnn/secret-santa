#!/usr/bin/env python3
"""Check all shipped chat previews without opening Telegram or using real data."""
import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright
from render_preview import document


def run(fixture: Path, chromium: str) -> None:
    screens = json.loads(fixture.read_text(encoding="utf-8"))
    count = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium)
        for width in (320, 360, 430):
            page = browser.new_page(viewport={"width": width, "height": 800}, offline=True)
            for theme in ("dark", "light"):
                for mode in ("native", "classic"):
                    for screen in screens:
                        page.set_content(document(screen, theme=theme, mode=mode))
                        assert page.locator("main").count() == 1
                        art_count = 1 if screen.get("photo") else 0
                        assert page.locator(".bot-photo").count() == art_count
                        if art_count:
                            page.locator(".bot-photo").evaluate("(image) => image.decode()")
                        violations = page.evaluate("""() => {
                            const bad = [];
                            for (const el of document.querySelectorAll('.bubble,.key,.bot-photo')) {
                                const r = el.getBoundingClientRect();
                                if (r.right > innerWidth || r.left < 0 || el.scrollWidth > el.clientWidth + 1)
                                    bad.push('overflow: ' + el.className);
                            }
                            for (const el of document.querySelectorAll('.key')) {
                                const r = el.getBoundingClientRect();
                                if (r.height < 44 || r.height > 55) bad.push('button: ' + el.textContent);
                            }
                            return bad;
                        }""")
                        assert not violations, (width, theme, mode, screen["slug"], violations)
                        count += 1
            page.close()
        browser.close()
    print(f"{count} previews pass: readable button rows, no overflow, all art decoded")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("fixture", type=Path)
    p.add_argument("--browser", required=True)
    opt = p.parse_args()
    run(opt.fixture, opt.browser)
