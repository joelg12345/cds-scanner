# CDS Scanner

A Home Assistant add-on for tracking 10c Container Deposit Scheme drink containers. Scan barcodes, see what your bag is worth and keep a history of cash-outs.

## Install
1. In Home Assistant, open the add-on store.
2. Open the menu, choose **Repositories** and add `https://github.com/joelg12345/cds-scanner`.
3. Install **CDS Scanner**, start it and turn on **Show in sidebar**.

## Configuration
| Option | Default | Meaning |
|---|---|---|
| `refund_cents` | 10 | Refund per eligible container, in cents |
| `bag_goal` | 100 | Eligible containers you aim for before cashing out |
| `people` | empty | Names for household totals |
| `backup_keep` | 7 | Daily automatic backups to keep; 0 turns them off |
| `open_food_facts_lookup` | true | Look up unknown barcodes on Open Food Facts |

## Scanning
- **USB scanner:** plug it in and scan on the Scan screen.
- **Typing:** enter a barcode and press **Lookup & Count**.
- **Live camera:** press **Start Camera**. This needs Home Assistant opened over HTTPS, including in the companion app on your home network.
- **Photo:** works without HTTPS. Take a photo of the barcode with the file button.

The barcode library is downloaded when the add-on is built.

## Backup and restore
In **Settings**, download a backup file, or restore one. Restoring replaces all current data.

## Screens
- **Scan:** bag value, container counts, undo and redo, torch.
- **Add / Bulk:** add one drink by hand, or import many, one per line: `barcode,name,type,eligible,size`.
- **Removing several:** press **Select**, tap the rows, then remove them together.
- **Cash-out check:** enter the amount paid in the Cash Out Log to see any difference.
- **Import CSV:** export the Library, edit it and import it. Drinks are added or updated, never removed. Keep barcodes formatted as text.
- **Sorting:** tap a column heading in Library or History; tap again to reverse.
- **Library:** search, edit, remove and export your drinks.
- **History:** review scans, see a chart by day, week or month, cash out the bag and export CSV. Product photos come from Open Food Facts when available. **Clear Cash Out Log** removes payout receipts but keeps scan history.
- **Settings:** dark mode, sound, vibration, camera auto-pause and advanced timings. These are saved on each device.

## Advanced settings
| Setting | Default | Change it when |
|---|---|---|
| Wait between camera scans | 1800 ms | Raise if items count twice; lower to scan faster |
| How often the camera looks | 350 ms | Lower for quicker reads; raise if the phone lags or gets warm |
| USB longest gap between digits | 320 ms | Raise if barcodes arrive cut short |
| USB wait before counting | 450 ms | Raise if partial barcodes are counted |

## Home Assistant sensors
| Entity | Shows |
|---|---|
| `sensor.cds_eligible_count` | Eligible containers in the bag |
| `sensor.cds_ineligible_count` | Ineligible containers |
| `sensor.cds_refund_aud` | Current bag refund |
| `sensor.cds_lifetime_refund_aud` | Total cashed out |
| `sensor.cds_bag_progress` | Progress to your bag goal (%) |
| `sensor.cds_last_scan` | Last item scanned |
| `sensor.cds_cans_count` | Cans |
| `sensor.cds_plastic_count` | Plastic bottles |
| `sensor.cds_glass_count` | Glass bottles |
| `sensor.cds_cartons_count` | Cartons |

## Who is scanning
Type names under `people` in Configuration, or tick Home Assistant people in the app's Settings. Choosing is optional, starts as Not specified, and can be turned off in Settings on each device.

## Updating
Upload the new files to the repository, then check for updates in the add-on store. See `cds_scanner/CHANGELOG.md` for changes.
