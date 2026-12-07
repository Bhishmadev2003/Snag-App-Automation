# Snag Website Migration Script

This tool copies snag records and photos from an old snag website into a new snag web app.

It is intentionally config-driven because the exact field selectors depend on your two websites.
Use Chrome Inspect or the built-in `--inspect` command to find the selectors, then update
`snag_config.example.json`.

## Files

- `snag_migration.py`: main automation script
- `snag_config.json`: configured for your old Orchard app and new Google Apps Script app
- `snag_config.example.json`: copy this to your real config and edit selectors/URLs
- `flat_ids.example.csv`: optional flat list template with tower/floor/flat columns
- `requirements.txt`: Python dependency list

## 1. Install

From the `outputs` folder:

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
```

The script tries to open your installed Chrome first. If that fails, it falls back to Playwright Chromium.

## 2. Check Your Config

I created `snag_config.json` with your app URLs:

- old app: `https://orchard-amritaya.netlify.app/`
- new app: `https://script.google.com/a/macros/oswalgroup.net/s/AKfycbyqQuAeud16FfETr8qfyXU-d3pUeQe3WsIavdIrcFHJzhceXQTO9x--Z7thQj1FoL_G/exec`

The config is now set to auto-detect flats from the old app:

```json
"auto_detect_flat_ids": true,
"flat_ids": [],
"flat_ids_file": ""
```

After you log in, the script reads old app flat chips like `1A · Prayag`, then uses:

- `tower`: `Prayag`
- `floor`: `1`
- `flat`: `1A`
- `flat_id`: `1A`

If you ever want manual control instead, set `auto_detect_flat_ids` to `false` and use CSV:

```json
"flat_ids_file": "flat_ids.csv"
```

The CSV columns are `tower,floor,flat,flat_id`. The new app uses `tower`, `floor`, and
`flat` to select the dropdowns. The old app uses `flat_id` to click the matching flat chip.

Current row matching and field mapping:

- Match old and new rows by `Location` + `Snag Point`
- Old `Remarks 1` -> new `R1 Snag Remarks`
- Photos are uploaded into the matching new row's `Photos` column
- Blank old `Location` cells inherit the last non-empty location above them
- Existing new remarks/photos are skipped to avoid duplicate photo uploads on reruns

## 3. Save Login Session

Run:

```powershell
python .\snag_migration.py --login
```

Chrome opens both websites. Log in manually in both tabs. When both are ready, return to the
terminal and press Enter. The session is saved in `work/snag_migration/chrome-profile`.

This avoids storing passwords in code and is usually better for OTP/MFA.

You can also log in and immediately continue the migration in one run:

```powershell
python .\snag_migration.py --login --migrate --limit 1
```

The script opens both sites, waits while you log in, then starts migration after you press Enter.

## 4. Find Selectors

You can use normal Chrome Inspect, or run:

```powershell
python .\snag_migration.py --inspect old
python .\snag_migration.py --inspect new
```

Navigate to the exact old snag details page or new snag form, then press Enter in the terminal.
The script writes selector candidates to:

```text
work/snag_migration/old-selector-candidates.json
work/snag_migration/new-selector-candidates.json
```

Use those selectors in `snag_config.json`.

For this specific pair of apps, the most important values to confirm after login are:

- `old_app.selectors.table_header_cells`
- `old_app.selectors.table_row_selector`
- `new_app.selectors.grid_header_cells`
- `new_app.selectors.grid_row_selector`
- `new_app.selectors.grid_columns`

## 5. Test One Flat First

Dry run downloads old data/photos only. It does not write to the new app:

```powershell
python .\snag_migration.py --login --dry-run --limit 1
```

With auto-detection, `--limit 1` means it tests only the first detected flat.

If the new app tab is blank, do this in the Chrome window opened by the script:

- reload the new app tab once
- make sure you are logged into the correct Google / Oswal account in that same Chrome window
- if Google shows any permission or account page, complete it manually
- when the new app is visible, return to PowerShell and press Enter

If it still stays blank, copy the new app URL from your normal Chrome and paste it into the blank automated Chrome tab.


Check:

```text
work/snag_migration/photos/
work/snag_migration/migration-results.json
```

## 6. Migrate

After the dry run looks correct, migrate one detected flat:

```powershell
python .\snag_migration.py --login --migrate --limit 1
```

Then migrate all detected flats:

```powershell
python .\snag_migration.py --login --migrate
```

If you already saved the login session and both apps open correctly:

```powershell
python .\snag_migration.py --migrate
```

## Notes

- If the old site has multiple snag cards per flat, set `old_app.selectors.record_container`.
- If the new app needs one form per snag, set `new_app.selectors.add_record_button` and
  `new_app.selectors.record_container`.
- If photos are visible as images, use `old_app.selectors.photo_images`.
- If photos have download links, use `old_app.selectors.photo_links`.
- If photos only download after clicking buttons, use `old_app.selectors.photo_download_buttons`.
- For custom dropdowns that are not normal `<select>` elements, the selector may need site-specific
  handling. Share the selector candidates and I can adjust the script for that UI.
