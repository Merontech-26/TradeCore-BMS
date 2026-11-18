# POS-5820 local TSPL print bridge

The POS-5820 name is used for multiple printer variants. The inspected 2-inch
variant advertises TSPL, USB, Bluetooth, and media up to 50 mm wide. Confirm
that the label on the actual printer or its manual says **TSPL** before using
this bridge. It sends raw TSPL to a local CUPS queue; it does not claim to
support an ESC/POS-only variant.

## Requirements

- Python 3.10 or newer.
- macOS or Linux with CUPS and the `lp` command.
- A CUPS queue for the printer that accepts raw TSPL. USB must be installed as
  a printer queue. For Bluetooth, pair the printer in the operating system and
  add a usable CUPS queue; pairing alone does not create a print path.
- Run the browser and bridge on the same computer. The browser talks to
  `127.0.0.1`, so a phone cannot use a bridge running on another computer.

## Setup

1. Connect the printer by USB or pair it in the operating system's Bluetooth
   settings. Add it in **Printers & Scanners** (macOS) or the system printer
   settings (Linux). Configure the queue for raw TSPL passthrough.
2. Find the queue name with `lpstat -p`. Confirm that a known-good TSPL label
   can be sent through that queue before using TradeCore.
3. From the project root, start the bridge with the exact TradeCore web origin
   and queue name. For example:

   ```sh
   python3 tools/pos5820_print_bridge.py \
     --printer POS5820 \
     --allow-origin https://tradecore.merontech.co.tz
   ```

   For a local development site, add its exact origin as another argument,
   such as `--allow-origin http://localhost:8000`.
4. Keep the terminal window open. The bridge binds only to `127.0.0.1` and
   prints a temporary bearer token at startup.
5. In Barcode Print Studio, select a label no wider than 50 mm and choose
   **Direct Print · TSPL Bridge**. Paste the token once in that page session.
   Each successful click sends exactly one label. Choose copies in the Print
   Label phone app.

The system settings panel can use the same temporary token to list installed
CUPS queues and save a default queue in the current browser. Its **Test Print**
button sends one 40 × 20 mm TSPL test label to the selected queue. The setting
is local to that browser; the bridge still runs on the computer attached to
the printer. Browser USB/Serial pairing records device information and does
not by itself make a printer protocol compatible. Use the queue test only for
a printer configured for raw TSPL.

The bridge validates the allowed web origin, token, label bounds, and barcode
input before submitting raw bytes with `lp -o raw`. It does not store the token
or barcode. Stop it with Ctrl+C. Use PDF, PNG, or SVG on a phone or where the
printer variant does not use TSPL.

The bridge supports EAN-13 and Code 128 label commands. It refuses dimensions
above 50 mm, invalid data, and barcodes that cannot fit the selected label at
the printer's 203 DPI resolution. It does not send a copy count; TSPL always
requests one label per bridge call.
