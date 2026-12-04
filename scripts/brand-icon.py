"""Reproduce el icono web y el launcher Android desde el isotipo oficial."""

import base64
from pathlib import Path

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def main():
    symbol = (ROOT / "dashboard/qunbit-symbol.svg").read_text(encoding="utf-8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge")
        try:
            page = browser.new_page()
            png = page.evaluate(
                """async svg=>{
                const image=new Image();
                image.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svg);
                await image.decode();
                const canvas=document.createElement('canvas');
                canvas.width=canvas.height=192;
                const ctx=canvas.getContext('2d');
                ctx.fillStyle='#161b1a';ctx.fillRect(0,0,192,192);
                ctx.drawImage(image,16,24,152,152);
                return canvas.toDataURL('image/png').split(',')[1];
            }""",
                symbol,
            )
        finally:
            browser.close()
    data = base64.b64decode(png, validate=True)
    for path in ("dashboard/qunbit-icon.png", "android/res/drawable-nodpi/qunbit.png"):
        (ROOT / path).write_bytes(data)


if __name__ == "__main__":
    main()
