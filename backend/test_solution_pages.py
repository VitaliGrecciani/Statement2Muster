"""The specialized entry pages must offer the same working converter as the home page."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright, expect

from test_browser_smoke import _serve_dir

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("amex-datev", "wise-datev", "paypal-datev", "bmd-konverter")


def test_all_public_pages_load_bundled_fonts():
    site = ROOT / "landing"
    for page in [*site.glob("*.html"), *site.glob("*.css")]:
        text = page.read_text(encoding="utf-8")
        assert "fonts.googleapis.com" not in text and "fonts.gstatic.com" not in text, page
        if "<!doctype html>" in text.lower():
            assert 'href="/fonts/fonts.css' in text, page

    fonts = site / "fonts"
    rules = (fonts / "fonts.css").read_text(encoding="utf-8")
    files = set(re.findall(r'url\("([a-z0-9.-]+\.woff2)"\)', rules))
    assert files and files == {file.name for file in fonts.glob("*.woff2")}
    for name in files:
        data = (fonts / name).read_bytes()
        assert data.startswith(b"wOF2")
        assert name.split(".")[-2] == hashlib.sha256(data).hexdigest()[:10]
    for family in ("ibm-plex", "source-serif-4", "fraunces"):
        assert "SIL OPEN FONT LICENSE" in (fonts / f"{family}-OFL.txt").read_text(encoding="utf-8")


def test_generated_guides_are_current():
    subprocess.run(
        [sys.executable, "scripts/build_solution_pages.py", "--check"],
        cwd=ROOT, check=True,
    )


@pytest.mark.asyncio
async def test_entry_points_login_sample_and_export():
    server, port = _serve_dir(ROOT / "landing")
    origin = f"http://127.0.0.1:{port}"
    requests = []
    errors = []

    async def local_only(route):
        if route.request.url.startswith(origin + "/"):
            return await route.continue_()
        if route.request.method == "POST":
            requests.append(urlsplit(route.request.url).path)
        if route.request.url.endswith("/auth/oauth/providers"):
            return await route.fulfill(json={"providers": []}, headers={"Access-Control-Allow-Origin": origin})
        await route.abort()

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                for slug in GUIDES:
                    page = await browser.new_page(viewport={"width": 320, "height": 780})
                    page.set_default_timeout(8000)
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    await page.route("**/*", local_only)
                    await page.goto(f"{origin}/{slug}.html")
                    assert await page.locator('link[rel="canonical"]').get_attribute("href") == (
                        f"https://www.statement2muster.com/{slug}"
                    )
                    assert await page.evaluate("""() => [...document.querySelectorAll('a[href^="#"]')]
                        .every(a => document.getElementById(a.hash.slice(1)))""")
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    schema = json.loads(await page.locator('script[type="application/ld+json"]').text_content())
                    faq = next(node for node in schema["@graph"] if node["@type"] == "FAQPage")
                    assert [q["name"] for q in faq["mainEntity"]] == await page.locator(".faq-question span:first-child").all_text_contents()
                    assert [q["acceptedAnswer"]["text"] for q in faq["mainEntity"]] == await page.locator(".faq-answer p").all_text_contents()
                    await page.locator(".faq-question").first.click()
                    await expect(page.locator(".faq-answer").first).to_be_visible()
                    await expect(page.locator(".faq-question").first).to_have_attribute("aria-expanded", "true")

                    await page.set_input_files("#landing-file-input", {
                        "name": "example.csv", "mimeType": "text/csv", "buffer": b"Date;Amount\n01.01.2026;12,00\n",
                    })
                    await expect(page.locator("#auth-modal")).to_be_visible()
                    await page.click("#btn-close-modal")
                    await page.click("#cancel-upload")
                    await expect(page.locator("#pending-upload")).to_be_hidden()
                    await page.click("#btn-load-sample")
                    await expect(page.locator("#demo-count")).to_have_text("14")
                    await expect(page.locator("#demo-recon-text")).to_have_text("Kein Saldenabgleich")
                    selected = page.locator("#demo-result-format-select")
                    default = "bmd_bankauszug" if slug == "bmd-konverter" else "datev"
                    await expect(selected).to_have_value(default)
                    for fmt, expected in (("datev", b'"EXTF"'), ("bmd_bankauszug", b"\xef\xbb\xbfTransaction Booking Date;"),
                                          ("bmd_ntcs", b'"Satzart";"Belegdatum";')):
                        await selected.select_option(fmt)
                        async with page.expect_download() as downloaded:
                            await page.click("#btn-download-demo-csv")
                        path = await (await downloaded.value).path()
                        assert path.read_bytes().startswith(expected)
                    await page.reload()
                    await expect(page.locator('input[name="landing-export-format"]:checked')).to_have_value("bmd_ntcs")
                    await page.close()
                assert not requests, "Selecting a file while signed out or viewing a sample sent a POST"
                assert not errors

                page = await browser.new_page()
                await page.route("**/*", local_only)
                await page.goto(origin)
                await page.evaluate("document.fonts.ready.then(() => true)")
                # Cards can be narrow both on phones and at the start of a new grid column.
                for width in (320, 641, 1001, 1366):
                    await page.set_viewport_size({"width": width, "height": 780})
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    assert await page.evaluate("""() => [...document.querySelectorAll(
                        '.s2m-float, .s2m-chip, .s2m-float__title, .s2m-row'
                    )].every(el => el.scrollWidth <= el.clientWidth + 2)"""), width

                # The initial example uses 19.5 minutes at 80 EUR/hour, just like the slider.
                await page.focus("#calc-slider")
                await page.keyboard.press("ArrowRight")
                await expect(page.locator("#money-saved")).to_have_text("546 €")
                await page.keyboard.press("ArrowLeft")
                await expect(page.locator("#hours-saved")).to_have_text("6,5 Std.")
                await expect(page.locator("#money-saved")).to_have_text("520 €")

                await page.set_viewport_size({"width": 320, "height": 780})
                for slug in ("impressum", "datenschutz", "avv", "agb", "widerruf"):
                    await page.goto(f"{origin}/{slug}.html")
                    await page.evaluate("document.fonts.ready.then(() => true)")
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), slug
                    await expect(page.locator(".btn-return-home")).to_have_attribute("href", "/")
                assert not errors
            finally:
                await browser.close()
    finally:
        server.shutdown()
        server.server_close()
