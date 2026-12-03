# Task 5: record the address entry on the Magento checkout (QWFV extension)

`capture_address_video.py` walks the `companies` table, and for every company **without a video** it records
the postal-address entry on that shop's checkout form while the QWFV Chrome extension autocompletes /
autofills. The mouse cursor and clicks are highlighted.

## Files

| File | Purpose |
| --- | --- |
| `capture_address_video.py` | main tool: companies loop, Impressum fallback, cart -> checkout, recording, upload, DB update, results JSON |
| `address_entry.py` | the address-entry scenario + suggestion-list detector (pure parts are unit-tested) |
| `tests/test_address_entry.py` | pytest tests (no browser, no DB) |
| `magento_cart_agent.py` | Task 4 agent, reused for cart -> checkout |
| `enrich_companies.py` / `impressum.py` | Task 3 Impressum extraction, called as the address fallback (`enrich_companies.main`) |
| `db.py` | Task 1/3 connection settings (`DB_*` variables), `wait_for_db`, `init_schema` |
| `video_client.py` | Task 1 `UploadVideo` (POST /upload) |

## Setup

1. Install and get the browser:
   ```powershell
   pip install -r requirements.txt
   python -m playwright install chromium
   ```
   Playwright must be **>= 1.59** (`page.screencast`). Use the bundled Chromium: Chrome and Edge
   no longer side-load unpacked extensions, so `--channel chrome/msedge` does not work for this task.
2. Download and unzip the extension so that `manifest.json` lies in the folder:
   `https://download.qaddress.com/test/qwfv-integration-chromeextension-1.0.0.zip` ->
   `extensions/qwfv-integration-chrome-extension-1.0.0/` (a single nested folder is found automatically).
3. Copy `.env.example` to `.env` (`Copy-Item .env.example .env` in PowerShell) and fill in `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, and `DEEPSEEK_API_KEY`.
4. The Task 1 stack must be running (`docker compose up -d`). The tool talks to PostgreSQL from the host, so
   the `db` service must publish its port (`ports: ["5432:5432"]`) and `DB_HOST=127.0.0.1`.

## Run

```powershell
python capture_address_video.py --dry-run                 # who would be processed, which address fields are missing
python capture_address_video.py --company "ACME GmbH"     # one company
python capture_address_video.py --limit 3 --stop-on-first
python capture_address_video.py --fresh-profile           # delete the Chrome profile first (clean state)
python capture_address_video.py --skip-upload             # record only
```

## How the extension is loaded (Chrome profile)

`launch_persistent_context(user_data_dir=<.chrome-profile>, headless=False, args=[--disable-extensions-except=..,
--load-extension=..])` — a persistent profile is the only way Chromium loads an extension. The whole session
(cart, checkout, recording) runs inside this context. After the launch the tool checks that a
`chrome-extension://<id>/` service worker exists and logs the id; if there is none it stops with a clear error.
The same browser is exposed over CDP so the Task 4 Browser-Use agent drives it. If the extension is not detected
with a reused profile, run once with `--fresh-profile`.

## What happens per company

1. **Select**: companies with no `videos` row (or an empty `video_url`); the rest are skipped.
2. **Address**: if postcode / city / street / house_no is empty, the address is taken from the stored Task 3
   `raw_json`, else the Task 3 program runs for this one company (`enrich_companies.main(["--company", name])`). Only **empty** columns are filled, non-empty ones
   are never overwritten. If the address stays incomplete: `status = 3` and the company is skipped.
3. **Cart -> checkout**: the Task 4 agent adds a product and opens the address form; the cart is re-read
   independently (`mage-cache-storage`). Cloudflare / non-Magento / cart failures are recorded and skipped.
4. **Recording** starts when the postcode field is visible: `page.screencast.show_actions(cursor="pointer")`
   + `screencast.start(...)`.
5. **Scenario**: country = Deutschland (confirmed) -> click + type the postcode -> check the city autofill (poll
   about 3 s) -> if not autofilled, type the city letter by letter (500-700 ms after every letter, the suggestion
   list is checked each time, the match is clicked with the mouse) -> the same for the street -> house number
   appended after the street (`Main Street 12`) or typed into a separate house-number field. The order is never
   placed and unrelated fields stay empty.
6. **Stop, upload, DB**: `video_client.UploadVideo` (POST /upload, Task 1) upserts the `videos` row; `companies.updated_at` is set and
   `status` 3 -> 0 when the address is now complete.

A video is uploaded only when the scenario really showed the extension working (city autofilled or selected,
street suggested). Otherwise the run status is `scenario_incomplete`, the file stays in `address_videos/` and
the company is retried next time (use `--upload-incomplete` to upload anyway).

## Suggestion list selectors

The suggestion DOM belongs to the extension. Inspect it once in DevTools and, if needed, set
`QWFV_SUGGESTION_SELECTOR` (several selectors separated by `||`), e.g.
`QWFV_SUGGESTION_SELECTOR=.qwfv-item||ul.qwfv-list li`. Without it the tool tries `[role="option"]`, `listbox`
items, jQuery UI / autocomplete / dropdown lists, and then any visible text near the input that equals the target
exactly. Form fields are found by Magento's standard names (`postcode`, `city`, `street[0]`, `country_id`) and,
as a fallback, by placeholder / label (Postleitzahl, Stadt, Straße, Hausnummer).

## Tuning the suggestion detector (`--debug-dir`)

If the extension works but no suggestion is recognised (`scenario_incomplete`), run with
`--debug-dir debug`: after the postcode and after several letters of the city / street the tool saves a
screenshot and a JSON with the candidate DOM near the input (class names, text, frames, shadow roots).
Use that to set `QWFV_SUGGESTION_SELECTOR`.

## Results JSON (`address_results.json`)

One entry per company: `company_name`, `url`, `status` (DB code), `run_status`, `address_source`
(`db` / `impressum` / `db+impressum`), `country`, `video_path`, `video_url`, `city_autofilled`,
`street_suggested`, `scenario` (all details), `error`.

`run_status`: `ok`, `scenario_incomplete`, `address_incomplete`, `no_website`, `blocked_cloudflare`,
`platform_mismatch`, `cart_not_verified`, `checkout_not_reached`, `address_form_not_visible`, `unreachable`,
`video_missing`, `error`.

## Tests

```powershell
python -m pytest tests/test_address_entry.py -v
```
