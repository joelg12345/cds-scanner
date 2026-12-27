# Changelog

## 1.26.0
- Record what the refund point paid, and import an edited library CSV.

## 1.24.0
- Scan result card updates with edits, and a new bag goal bar.

## 1.23.2
- Needs details and people now update on all devices, with a catch-up after sleep or reconnection.

## 1.23.1
- Vibration through the Home Assistant app, and a test button.

## 1.23.0
- Layouts for phones, tablets and computers. Configurable automatic backups with instructions.

## 1.22.0
- Remove button for drinks in Needs details, and a new chart with Day, Week and Month views.

## 1.21.4
- Adding many of one drink is now fast. Bulk adds and removals undo in one step.

## 1.21.3
- Removing many items at once is now much faster.

## 1.21.2
- Select button moved beside the filters and search, and added Deselect all.

## 1.21.1
- Fixed tapping rows to select them.

## 1.21.0
- Select and remove several items at once in History and Library.

## 1.20.1
- Quantity stepper moved into the scan result card.

## 1.20.0
- Removed rapid scan. New card layouts for quantity and Needs details.

## 1.19.1
- Replaced the 6 and 24 buttons with a quantity stepper.

## 1.19.0
- Rapid scan mode, 6 and 24 quantity buttons, and daily automatic backups.

## 1.18.0
- Removed the UPCitemdb lookup and state setting added in 1.17.0.

## 1.16.0
- Size field for new drinks, matching container type lists, and camera scanning at any angle.

## 1.15.0
- Live History and Library, sortable columns, scanner pictures in History and tinted notifications.

## 1.14.1
- Compact scanner picker, fixed notification colours and the hide switch.

## 1.14.0
- Profile pictures for people, a switch to turn off "Who is scanning?", and removed container icons.

## 1.13.0
- Material Design Icons for container types.
- Pick Home Assistant people in Settings, alongside names typed in Configuration.

## 1.12.0
- Household totals. Add names in Configuration. Existing data is unchanged and copied before the upgrade.

## 1.11.0
- Monthly chart on History, container icons, product photos and a large tick or cross after each scan.

## 1.10.0
- New drinks now open a quick form for name, type and eligibility.
- Added a bag goal (set in Configuration), progress bar and sensor.cds_bag_progress.

## 1.9.0
- Barcode library is now stored in the add-on, so scanning no longer needs unpkg.com.
- Added backup and restore in Settings.

## 1.8.2
- Added info and documentation pages, and fixed the project page link.

## 1.8.1
- Clearer explanations for Advanced settings.

## 1.8.0
- Added Dark mode switch in Settings.

## 1.7.1
- New light colour scheme.

## 1.7.0
- Moved preferences and Advanced settings to a new Settings tab.
- Refreshed, tidier design.

## 1.6.4
- Added Advanced settings for scan timing (saved per device).
- Added photo barcode scanning for when the live camera is unavailable over HTTP.

## 1.6.3
- Added `/api/suggest` to combine local SQLite drink matches and Open Food Facts search results in the Manual Drink Entry dropdown.
- Fixed slow manual digit typing in Drink Name from triggering automatic barcode scans (only fast scanner bursts or pastes auto-scan).

## 1.6.2
- Added suggestive drink dropdown in Manual Drink Entry using `/api/products` search.
- Kept automatic barcode scanning when a barcode is entered into the drink name field.

## 1.6.1
- Added `CHANGELOG.md` for Home Assistant update notes.
- Added `cashout_id` column on `scans` (with automatic migration) to link cashed-out scans to their payout batch.
- Added `Uncashed` / `All` filter toggle in the **History** tab.
- Clarified **Clear Cash Out Log** to reset payout receipts without deleting scan history.

## 1.6.0
- Added live multi-device sync via Server-Sent Events (`/api/events`).
- Added iPad/tablet and desktop webcam camera support with automatic fallback and camera picker.
- Added Torch / Flashlight toggle for supported mobile devices.

## 1.5.0
- Added inline drink name and size editing in the Library tab.
- Added full Undo/Redo support for Cash Out Bag.
- Improved Symbol/Zebra USB HID scanner auto-capture and auto-lookup.
- Added battery-friendly Auto-Pause Camera mode and iOS visual flash fallback.

## 1.4.0
- Redesigned responsive UI for desktop, tablet, and phone.
- Added CSV export for Library and History, Library item removal, and optional audio/vibration feedback.

## 1.3.0
- Added Manual Drink Entry, Bulk Import, Undo/Redo stack, and Clear Cash Out Log.
- Switched camera scanner to ZXing omnidirectional multi-format decoding.
