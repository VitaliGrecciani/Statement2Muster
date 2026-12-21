# Statement2Muster 1.0.18 and desktop extensions 1.0.3

## Release scope

- The web converter and both extensions show the server-issued plan and remaining units. A rejected export does not consume quota. A different format can be exported from the same operation during its ten-minute in-memory lifetime.
- Existing checkout URLs are unchanged. The site, extensions and responses that offer paid plans warn about delayed activation. The release does not change Stripe mode or grant paid access.
- Select BMD Bankauszug for a 22-column bank statement import. The independent 8-column BMD NTCS profile and DATEV EXTF remain available. The selected format is saved locally. Using Valuta as the booking date requires a separate confirmation.
- The extension transmits selected files to the API after sign-in and affirmative consent. It keeps credentials in browser session storage. Saving complete CSV history is opt-in per conversion. Older local history is available in the signed-out view and can be cleared there.
- The server parses CSV with the standard library. The parser rejects broken columns, ambiguous amounts, invalid calendar dates, contradictory transfer amounts and invoices that resemble postings. It retains partner and foreign currency fields when present and verifies running balances in both row orders.

## Verification

Run the backend tests with Python 3.11 in an isolated environment, the dependencies in `backend/requirements.txt`, Playwright plus Chromium, and Node.js. Use a disposable SQLite database, `ENVIRONMENT=development` and `EMAIL_BACKEND=memory`. Run the following from the repository root.

```sh
python scripts/build_firefox_extension.py
python scripts/build_firefox_extension.py --check
python scripts/package_extensions.py
python -m pytest backend -q
```

The packager selects runtime files explicitly, normalizes application text to LF and checks every ZIP entry. The generated packages are in `dist/`. The Firefox ID stays `statement2master@banksync-dach.com` for updates. The ZIPs target desktop side panels. Neither requires executable code downloaded at runtime.

The synthetic browser tests cover email-code sign-in, a Starter quota changing from 20 to 19, a rejected preview followed by a Valuta retry, logout across extension views, account separation, format changes, and narrow-screen operation. The tests do not certify accounting imports. Validate representative output in an isolated accounting client before booking. On Erste Visa the source of the date is the PDF column labelled Buchung, which can differ from online banking exports.

## PDF.js provenance

The text extractor loads locally packaged Mozilla PDF.js modules only when opening a PDF offline. Source distribution [pdfjs-dist 6.5.438](https://www.npmjs.com/package/pdfjs-dist/v/6.5.438) from [Mozilla PDF.js](https://github.com/mozilla/pdf.js/releases/tag/v6.5.438) uses Apache-2.0. The npm files are byte-for-byte copies, with only their local filenames changed.

| npm path | Extension path | SHA-256 |
| --- | --- | --- |
| `legacy/build/pdf.min.mjs` | `lib/pdf.min.js` | `522ad2c83bc8a0010e7f0cc60d0892b77c8d2bf2c9702dc12288311d94270f42` |
| `legacy/build/pdf.worker.min.mjs` | `lib/pdf.worker.min.js` | `b4c8353ded0d88d2e2009574a29eb4e0c3ff7e942ecdf51ef5f71566a9667f31` |
| `LICENSE` | `lib/LICENSE-pdfjs.txt` | `0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594` |

Mozilla's linter flags function constructors and dynamic imports in the two upstream legacy modules. Application scripts are readable source. Manifest CSP restricts scripts and workers to packaged assets, does not permit unsafe-eval, and allows network connections only to the same origin and the Statement2Muster API. Local PDF extraction was exercised under the extension CSP with networking unavailable.

## Server checklist

Keep the existing production environment and database volume. The reverse proxy must pass uploads and responses through without disk buffering. Allow up to 50 MiB of file contents plus 64 KiB of multipart overhead on the upload path. The API separately enforces a 10 MiB limit per file, 12 files per batch, and an aggregate file limit of 50 MiB. Verify the public health endpoint, authenticated conversion, rejected uploads, quota replay and all three output formats. Do not copy production keys, customer data or database files into release archives.
