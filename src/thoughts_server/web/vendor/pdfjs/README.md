# PDF.js (vendored)

`pdf.mjs` and `pdf.worker.mjs` are the unmodified prebuilt ES-module files of
**Mozilla PDF.js 4.10.38** (https://github.com/mozilla/pdf.js).

PDF.js is Copyright Mozilla Foundation and licensed under the **Apache License,
Version 2.0** (https://www.apache.org/licenses/LICENSE-2.0, full text in
`LICENSES/Apache-2.0.txt` at the repository root); the license notice is kept at the top of both files.

SHA-256:

- `pdf.mjs` 081d3b6f426d38a8029766f8839f505e9cbf2c81a71d62c26eada142e6c21ae4
- `pdf.worker.mjs` 5e9f76bd5e65fbd1602b29fc50e50490aeeacd34a715b2282b73f7e8029242e0

Thoughts Web loads them from this folder only (no CDN), with `isEvalSupported: false`
so nothing needs `eval` under the page's Content-Security-Policy.
