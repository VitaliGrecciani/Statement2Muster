"""Synthetic release tests. Never use a real statement, payment or SMTP delivery here."""
import csv
import datetime as dt
import io
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.security import create_access_token
from app.db.models import Entitlement, Tenant
from app.db.session import async_session_maker
from app.exporters.bmd_bankauszug import BMD_BANKAUSZUG_HEADERS, export_to_bmd_bankauszug_csv
from app.main import app
from app.parsers.csv_parser import StructuredCsvParser
from app.services.email_service import EmailDeliveryService
from test_bmd_bankauszug_erste import (
    build_synthetic_erste_bank_6page_pdf, build_vector_pdf, make_valid_at_iban,
)


def parse(text):
    return StructuredCsvParser().parse_to_canonical(text.encode("utf-8-sig"), "upload.csv", "test")


@pytest.mark.parametrize("value,cents", [
    ("1.234,56 EUR", 123456), ("1,234.56-", -123456), ("1'234.05 S", -123405),
    ("0,01 DR", -1), ("0,00", 0), ("+25,7", 2570), ("1 234,50 H", 123450),
])
def test_exact_cents(value, cents):
    rows, _ = parse(f"Datum;Betrag\n01.02.2026;{value}\n")
    assert rows[0].validation_status == "VALID"
    assert rows[0].amount_cents == cents


@pytest.mark.parametrize("value", [
    "1.234", "11,001", "0,12.5", "1x00", "1,23,4", "1e2", "EUR -2,50+",
    "EUR 1 USD", "-1,00 S", "--4,5", "01 23 45", "12,34oops", "NaN", "",
])
def test_reject_partial_or_ambiguous_values(value):
    rows, _ = parse(f"Datum;Betrag\n01.02.2026;{value}\n")
    assert rows[0].validation_status == "ERROR"


@pytest.mark.parametrize("body", [
    "Datum;Betrag;BETRAG\n01.01.2026;42;0", 'Datum;Betrag\n01.01.2026;"12',
    "Datum;Betrag\n01.01.2026;11;2", "Datum;Betrag\n01.01.2026",
    "Datum;Betrag;IBAN\n01.01.2026;11;AT0001\n02.01.2026;12;",
])
def test_fail_closed_on_damaged_or_ambiguous_columns(body):
    with pytest.raises(HTTPException) as exc:
        parse(body)
    assert exc.value.status_code == 422


def test_booking_column_priority_literal_na_and_real_partner():
    rows, _ = parse(
        "Valutadatum;Buchungstext;Buchungstag;Betrag;IBAN Auftragskonto;Kontonummer/IBAN;Name Zahlungsbeteiligter;Verwendungszweck\n"
        '01.09.2026;Beschreibung;2026-09-02T10:15:00Z;-20,01;AT00 001;AT00 002;NA;"Shop; Checkout\nBestellung"\n'
    )
    row = rows[0]
    assert row.booking_date == dt.date(2026, 9, 2)
    assert row.value_date == dt.date(2026, 9, 1)
    assert (row.account_id, row.partner_iban, row.partner) == ("AT00001", "AT00002", "NA")
    assert row.validation_status == "VALID"
    assert row.description == "NA - Shop; Checkout\nBestellung"


def test_foreign_amount_and_partner_round_trip():
    original = ["02.09.2026", "Café", "Kartenzahlung", "AT0000123", "USD", "-7,25",
                "EUR", "-6,54", "-6,54"] + [""] * 13
    content = ";".join(BMD_BANKAUSZUG_HEADERS) + "\r\n" + ";".join(original) + "\r\n"
    rows, _ = parse(content)
    assert rows[0].validation_status == "VALID"
    assert export_to_bmd_bankauszug_csv(rows) == content.encode("utf-8-sig")
    conflict, _ = parse(content.replace("-6,54;-6,54", "-6,54;6,54"))
    assert conflict[0].validation_status == "ERROR"


@pytest.mark.parametrize("value", ["31.02.2026", "01.02.2026-02.02.2026", "2026-01-02bla", "01.02.2026 99:00"])
def test_bad_dates_are_not_truncated(value):
    rows, _ = parse(f"Datum;Betrag\n{value};1,00\n")
    assert rows[0].validation_status == "ERROR"


def test_running_balance_order_and_intermediate_discrepancies():
    header = "Datum;Betrag;Saldo\n"
    rows = ["01.06.2026;-1;99", "02.06.2026;5;104", "03.06.2026;-2;102"]
    for ordered in [rows, rows[::-1]]:
        txs, summary = parse(header + "\n".join(ordered))
        assert all(tx.validation_status == "VALID" for tx in txs)
        assert (summary.opening_balance_cents, summary.closing_balance_cents) == (10000, 10200)
    bad, _ = parse(header + "\n".join(rows).replace(";104", ";100"))
    assert any(tx.validation_status == "ERROR" for tx in bad)


async def create_starter():
    tid = str(uuid.uuid4())
    email = f"synthetic-{uuid.uuid4().hex[:12]}@example.com"
    now = dt.datetime.now(dt.timezone.utc)
    async with async_session_maker() as db:
        db.add(Tenant(id=tid, email=email))
        await db.flush()
        db.add(Entitlement(tenant_id=tid, plan_code="starter", source_type="subscription",
                           source_id="fixture_" + tid, has_authoritative_period=1,
                           current_period_start=now - dt.timedelta(days=1),
                           valid_until=now + dt.timedelta(days=29)))
        await db.commit()
    return tid, email


@pytest.mark.asyncio
async def test_protected_errors_no_charge_on_rejections_and_one_charge_for_all_exports():
    tid, email = await create_starter()
    token = create_access_token(user_id=email, tenant_id=tid)
    auth = {"Authorization": f"Bearer {token}"}
    url = "/api/v1/convert?format=json&target_format=bmd_bankauszug"
    statement = build_synthetic_erste_bank_6page_pdf(iban=make_valid_at_iban())
    invoice = build_vector_pdf([[(40, 100, "Rechnung Nr. 1001"), (40, 140, "01.09.2026 Artikel  20,00"),
                                 (40, 200, "Rechnungsnummer 1001 Bitte bis zum angegebenen Datum zahlen")]])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for response, code in [
            (await client.post(url), 401),
            (await client.post(url, headers={"Content-Length": str(settings.MAX_BATCH_SIZE_BYTES + 1)}), 413),
            (await client.get("/api/v1/operations/op_test/export?format=datev"), 401),
        ]:
            assert response.status_code == code
            assert "no-store" in response.headers["cache-control"]

        async def quota():
            result = await client.get("/api/v1/me/entitlements", headers=auth)
            assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
            body = result.json()
            assert body["plan"] == "starter" and body["quota_limit"] == 20
            return body["remaining_units"]

        assert await quota() == 20
        for name, payload, mime in [
            ("invoice.pdf", invoice, "application/pdf"),
            ("bad.csv", b"Datum;Betrag\n01.01.2026;1,20\n02.01.2026;2,40oops\n", "text/csv"),
            ("statement.pdf", statement, "application/pdf"),
        ]:
            rejected = await client.post(url, headers=auth, files={"files": (name, payload, mime)})
            assert rejected.status_code == 422
            assert "no-store" in rejected.headers["cache-control"]
            if name == "invoice.pdf":
                assert "rechnung" in rejected.text.lower()
            assert await quota() == 20

        request_headers = {**auth, "X-Idempotency-Key": str(uuid.uuid4())}
        response = await client.post(url + "&use_valuta_as_booking_date=true", headers=request_headers,
                                     files={"files": ("statement.pdf", statement, "application/pdf")})
        assert response.status_code == 200
        assert response.json()["overall_reconciliation"] == "BALANCED"
        operation = response.json()["operation_id"]
        replay = await client.post(url + "&use_valuta_as_booking_date=true", headers=request_headers,
                                   files={"files": ("statement.pdf", statement, "application/pdf")})
        assert replay.status_code == 200 and replay.json()["operation_id"] == operation
        repeated = None
        for fmt in ["bmd_bankauszug", "bmd", "datev", "bmd_bankauszug"]:
            result = await client.get(f"/api/v1/operations/{operation}/export?format={fmt}", headers=auth)
            assert result.status_code == 200
            assert "no-store" in result.headers["cache-control"]
            if fmt == "bmd_bankauszug":
                assert result.content.startswith(b"\xef\xbb\xbf")
                assert not result.content.replace(b"\r\n", b"").count(b"\n")
                rows = list(csv.reader(io.StringIO(result.content.decode("utf-8-sig")), delimiter=";"))
                assert len(rows) == 14 and all(len(row) == 22 for row in rows)
                assert rows[0] == BMD_BANKAUSZUG_HEADERS
                if repeated:
                    assert repeated == result.content
                repeated = result.content
        assert await quota() == 19


async def sign_in(page, email, extension):
    if extension:
        trigger, email_box, send, pin, verify = (
            "#btn-open-auth", "#ext-auth-email", "#btn-request-otp", "#ext-auth-code", "#btn-verify-otp"
        )
    else:
        trigger, email_box, send, pin, verify = (
            "#account-action", "#auth-email", "#auth-submit", "#auth-code", "#auth-submit"
        )
    if not await page.is_visible(email_box):
        await page.click(trigger)
    await page.fill(email_box, email)
    await page.click(send)
    await page.wait_for_selector(pin)
    message = next(m for m in reversed(EmailDeliveryService.get_test_inbox()) if m["recipient"] == email)
    await page.fill(pin, message["code"])
    await page.click(verify)
    await page.wait_for_selector(pin, state="hidden")


@pytest.mark.asyncio
async def test_chromium_real_extension_otp_retry_preview_history_and_second_account(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright, expect
    from test_browser_smoke import _attach_asgi_api_bridge

    monkeypatch.setattr(settings, "EMAIL_BACKEND", "memory")
    tid, email = await create_starter()
    extension = Path(__file__).resolve().parents[1] / "extension"
    origin = "https://api.statement2muster.com"
    statement = build_synthetic_erste_bank_6page_pdf(iban=make_valid_at_iban())
    async with AsyncClient(transport=ASGITransport(app=app), base_url=origin) as client, async_playwright() as pw:
        browser = await pw.chromium.launch_persistent_context(
            str(tmp_path / "profile"), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"],
        )
        try:
            browser.set_default_timeout(12000)
            worker = browser.service_workers[0] if browser.service_workers else await browser.wait_for_event("serviceworker")
            ext_url = worker.url.rsplit("/", 1)[0]
            await _attach_asgi_api_bridge(browser, client, origin)
            page = await browser.new_page()
            await page.set_viewport_size({"width": 350, "height": 780})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.goto(ext_url + "/sidepanel.html")
            await expect(page.locator("#server-status-text")).to_have_text("Server Engine aktiv")
            await sign_in(page, email, True)
            plan = page.locator("#limit-main-label")
            await expect(plan).to_contain_text("Starter · 20 von 20")
            await page.set_input_files("#file-input", {"name": "synthetic.pdf", "mimeType": "application/pdf",
                                                       "buffer": statement})
            await page.click("#upload-fmt-bmd-bankauszug")
            await expect(page.locator("#convert-btn")).to_be_disabled()
            await expect(page.locator("#keep-history")).not_to_be_checked()
            await page.check("#keep-history")
            await page.check("#consent")
            await page.click("#convert-btn")
            await expect(page.locator("#retry-valuta")).to_be_visible(timeout=20000)
            await expect(page.locator("#btn-download-csv")).to_be_disabled()
            await expect(plan).to_contain_text("20 von 20")
            await page.click("#retry-valuta")
            await expect(page.locator("#btn-download-csv")).to_be_enabled(timeout=20000)
            await expect(page.locator("#preview-count")).to_have_text("13")
            await expect(plan).to_contain_text("19 von 20")
            await page.click("#tab-history")
            await expect(page.locator(".history-item")).to_have_count(1)
            await page.click("#tab-convert")
            await expect(page.locator("#preview-view")).to_be_visible()
            async with browser.expect_page() as new_tab:
                await page.click("#btn-expand-preview")
            preview = await new_tab.value
            await expect(preview.locator("#preview-count")).to_have_text("13")
            assert not await worker.evaluate("async () => !!(await chrome.storage.session.get('previewTransfer')).previewTransfer")
            await preview.click("#fmt-bmd")
            await expect(preview.locator("#btn-download-csv")).to_be_enabled()
            local_keys = await worker.evaluate("async () => Object.keys(await chrome.storage.local.get())")
            assert "statementHistory:" + tid in local_keys
            assert not set(local_keys).intersection({"authToken", "userSession", "lastConvertedCsv", "statementHistory"})
            page.on("dialog", lambda dialog: dialog.accept())
            await page.click("#btn-open-auth")
            await expect(page.locator("#auth-btn-label")).to_have_text("Anmelden")
            await expect(preview.locator("#preview-view")).to_be_hidden()
            await expect(preview.locator("#btn-download-csv")).to_be_disabled()
            await expect(page.locator("#consent")).not_to_be_checked()
            await sign_in(page, "trial-" + uuid.uuid4().hex[:12] + "@example.com", True)
            await expect(plan).to_contain_text("3 von 3")
            await page.click("#tab-history")
            await expect(page.locator(".empty-history")).to_be_visible()
            await expect(page.locator(".history-item")).to_have_count(0)
            assert not errors, errors
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["", "bmd-konverter.html"])
async def test_mobile_web_otp_valuta_retry_without_reselect_and_logout(monkeypatch, route):
    from playwright.async_api import async_playwright, expect
    from test_browser_smoke import _attach_asgi_api_bridge, _serve_dir

    monkeypatch.setattr(settings, "EMAIL_BACKEND", "memory")
    _, email = await create_starter()
    origin = "http://127.0.0.1:8000"
    statement = build_synthetic_erste_bank_6page_pdf(iban=make_valid_at_iban())
    server, port = _serve_dir(Path(__file__).resolve().parents[1] / "landing")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=origin) as client, async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(viewport={"width": 320, "height": 720})
                page.set_default_timeout(12000)
                await _attach_asgi_api_bridge(page, client, origin)
                await page.goto(f"http://127.0.0.1:{port}/{route}#demo")
                await page.check('input[name="landing-export-format"][value="bmd_bankauszug"]')
                await page.set_input_files("#landing-file-input", {
                    "name": "synthetic.pdf", "mimeType": "application/pdf", "buffer": statement,
                })
                await expect(page.locator("#auth-modal")).to_be_visible()
                await sign_in(page, email, False)
                plan = page.locator("#account-plan")
                await expect(plan).to_contain_text("Starter · 20 von 20")
                await expect(page.locator("#pending-upload")).to_be_visible()
                await page.click("#resume-upload")
                await expect(page.locator("#retry-valuta")).to_be_visible(timeout=20000)
                await expect(page.locator("#btn-download-demo-csv")).to_be_disabled()
                await page.click("#retry-valuta")
                await expect(page.locator("#btn-download-demo-csv")).to_be_enabled(timeout=20000)
                await expect(page.locator("#demo-count")).to_have_text("13")
                await expect(plan).to_contain_text("19 von 20")
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                async with page.expect_download() as downloaded:
                    await page.click("#btn-download-demo-csv")
                output = await (await downloaded.value).path()
                assert output.read_bytes().decode("utf-8-sig").startswith("Transaction Booking Date;")
                await page.click("#account-logout")
                await expect(page.locator("#demo-result")).to_be_hidden()
                await expect(page.locator("#account-action")).to_have_text("Anmelden")
                assert not await page.evaluate("sessionStorage.getItem('s2m_access_token')")
            finally:
                await browser.close()
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_exact_batch_size_includes_files_not_browser_boundaries(monkeypatch):
    tid, email = await create_starter()
    token = create_access_token(user_id=email, tenant_id=tid)
    auth = {"Authorization": f"Bearer {token}"}
    data = b"Datum;Text;Betrag\n01.01.2026;A;12,34\n"
    monkeypatch.setattr(settings, "MAX_BATCH_SIZE_BYTES", len(data))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for content, expected in [(data, 200), (data + b"\n", 413), (b"", 422)]:
            result = await client.post("/api/v1/convert?format=bmd_bankauszug", headers=auth,
                                       files={"files": ("test.csv", content, "text/csv")})
            assert result.status_code == expected
        plan = await client.get("/api/v1/me/entitlements", headers=auth)
        assert plan.json()["remaining_units"] == 19


@pytest.mark.asyncio
@pytest.mark.parametrize("port", [465, 587])
async def test_otp_smtp_requires_verified_tls_without_logging_recipient(monkeypatch, caplog, port):
    import logging
    import smtplib
    import ssl

    monkeypatch.setattr(settings, "EMAIL_BACKEND", "smtp")
    monkeypatch.setattr(settings, "SMTP_HOST", "test.invalid")
    monkeypatch.setattr(settings, "SMTP_PORT", port)
    monkeypatch.setattr(settings, "SMTP_USER", "fixture")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "test")
    delivered = []

    class MailTransport:
        def __init__(self, host, port, timeout, context=None):
            self.context = context

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def starttls(self, context):
            self.context = context

        def login(self, username, password):
            assert self.context.check_hostname and self.context.verify_mode == ssl.CERT_REQUIRED

        def send_message(self, message):
            delivered.append(message)

    monkeypatch.setattr(smtplib, "SMTP", MailTransport)
    monkeypatch.setattr(smtplib, "SMTP_SSL", MailTransport)
    caplog.set_level(logging.INFO)
    email = "fixture@example.com"
    ok = await EmailDeliveryService.send_verification_email(email, "123456", dt.datetime.now(dt.timezone.utc))
    assert ok and len(delivered) == 1
    assert "123456" in delivered[0].get_content() and "10 Minuten" in delivered[0].get_content()
    assert email not in caplog.text and "123456" not in caplog.text
