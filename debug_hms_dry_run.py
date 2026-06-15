"""
Debug dry run: Simulate HMS _poll_once logic to find why sync isn't happening.
Uses cached data (same as the real sync does).
"""
import json
import os

cache_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_cache")

# Load cached data (same source as hms_sync uses)
live_data = json.load(open(os.path.join(cache_dir, "Live_Staging.json"), "r"))
area_data = json.load(open(os.path.join(cache_dir, "Area_Registry.json"), "r"))

# Column indices from hms_sync.py
COL_BAG_ID        = 3
COL_GRID          = 7
COL_GRID_BARCODE  = 9
COL_GRID_PUT      = 12
COL_HMS_SYNCED    = 14
COL_HMS_SYNCED_TS = 15

print("=" * 70)
print("HMS SYNC DRY RUN — Diagnosing why sync isn't working")
print("=" * 70)

# Print headers
print(f"\nLive_Staging headers ({len(live_data[0])} columns):")
for idx, h in enumerate(live_data[0]):
    marker = ""
    if idx == COL_BAG_ID: marker = " <-- COL_BAG_ID"
    if idx == COL_GRID: marker = " <-- COL_GRID"
    if idx == COL_GRID_BARCODE: marker = " <-- COL_GRID_BARCODE"
    if idx == COL_GRID_PUT: marker = " <-- COL_GRID_PUT"
    if idx == COL_HMS_SYNCED: marker = " <-- COL_HMS_SYNCED"
    if idx == COL_HMS_SYNCED_TS: marker = " <-- COL_HMS_SYNCED_TS"
    print(f"  [{idx}] {h!r}{marker}")

print(f"\nTotal data rows: {len(live_data) - 1}")

# Simulate _poll_once logic
candidates = []
skipped = []

for i in range(1, len(live_data)):
    row = live_data[i]
    row_num = i + 1  # 1-based sheet row
    
    print(f"\n--- Row {row_num} (len={len(row)}) ---")
    
    # Check 1: row length
    if len(row) <= COL_GRID_PUT:
        print(f"  SKIP: row too short ({len(row)} <= {COL_GRID_PUT})")
        skipped.append((row_num, "row too short"))
        continue
    
    bag_id       = str(row[COL_BAG_ID]).strip()
    grid_barcode = str(row[COL_GRID_BARCODE]).strip()
    grid_name    = str(row[COL_GRID]).strip()
    grid_put     = str(row[COL_GRID_PUT]).strip()
    hms_synced   = str(row[COL_HMS_SYNCED]).strip() if len(row) > COL_HMS_SYNCED else ""
    
    print(f"  bag_id       = {bag_id!r}")
    print(f"  grid_name    = {grid_name!r}")
    print(f"  grid_barcode = {grid_barcode!r}")
    print(f"  grid_put     = {grid_put!r}")
    print(f"  hms_synced   = {hms_synced!r}")
    print(f"  len(row)={len(row)}, COL_HMS_SYNCED={COL_HMS_SYNCED}, len(row)>COL_HMS_SYNCED = {len(row) > COL_HMS_SYNCED}")
    
    # Check 2: Grid_Put must be "Done" and HMS_Synced must be empty
    if grid_put != "Done":
        print(f"  SKIP: grid_put is {grid_put!r}, not 'Done'")
        skipped.append((row_num, f"grid_put={grid_put!r}"))
        continue
    
    if hms_synced:
        print(f"  SKIP: already synced ({hms_synced!r})")
        skipped.append((row_num, f"already synced"))
        continue
    
    if not bag_id:
        print(f"  SKIP: empty bag_id")
        skipped.append((row_num, "empty bag_id"))
        continue
    
    # Check 3: Grid barcode lookup
    if not grid_barcode and grid_name:
        print(f"  Looking up barcode for grid {grid_name!r} in Area_Registry...")
        for ar in area_data[1:]:
            if len(ar) > 2 and str(ar[2]).strip() == grid_name:
                grid_barcode = str(ar[0]).strip()
                print(f"  FOUND: {grid_barcode}")
                break
        else:
            print(f"  NOT FOUND in Area_Registry!")
    
    if not grid_barcode:
        print(f"  SKIP: no barcode for {bag_id}/{grid_name}")
        skipped.append((row_num, f"no barcode"))
        continue
    
    print(f"  *** CANDIDATE FOR SYNC: {bag_id} -> barcode={grid_barcode[:30]}...")
    candidates.append({
        "row": row_num,
        "bag_id": bag_id,
        "grid": grid_name,
        "barcode": grid_barcode,
    })

print("\n" + "=" * 70)
print("SUMMARY")
print("=" * 70)
print(f"Total rows: {len(live_data) - 1}")
print(f"Candidates for sync: {len(candidates)}")
print(f"Skipped: {len(skipped)}")

if candidates:
    print("\nRows that SHOULD be synced:")
    for c in candidates:
        print(f"  Row {c['row']}: {c['bag_id']} -> Grid {c['grid']} -> Barcode {c['barcode'][:30]}...")
else:
    print("\n*** NO CANDIDATES FOUND — This is why HMS sync isn't working! ***")

if skipped:
    print("\nSkip reasons:")
    for row_num, reason in skipped:
        print(f"  Row {row_num}: {reason}")

# Additional: Test with user's bag IDs
print("\n" + "=" * 70)
print("TESTING USER'S BAG IDs: EBBICAP-661410006, EAMDADI-2273434")
print("=" * 70)
test_bags = ["EBBICAP-661410006", "EAMDADI-2273434"]
for bag in test_bags:
    found = False
    for i, row in enumerate(live_data):
        if i == 0: continue
        if len(row) > COL_BAG_ID and str(row[COL_BAG_ID]).strip() == bag:
            found = True
            print(f"\n  {bag}: FOUND in row {i+1}")
            grid_put = str(row[COL_GRID_PUT]).strip() if len(row) > COL_GRID_PUT else "N/A"
            hms_synced = str(row[COL_HMS_SYNCED]).strip() if len(row) > COL_HMS_SYNCED else "N/A"
            print(f"    Grid_Put={grid_put!r}, HMS_Synced={hms_synced!r}")
            break
    if not found:
        print(f"\n  {bag}: NOT FOUND in Live_Staging cache!")
        print(f"    -> These bags are NOT in the sheet yet (not grid-put)")
        print(f"    -> HMS sync only syncs rows that exist with Grid_Put='Done'")

# Check .env for credentials
print("\n" + "=" * 70)
print("CREDENTIAL CHECK")
print("=" * 70)
from dotenv import load_dotenv
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_SCRIPT_DIR, ".env"))
cred_raw = os.getenv("HMS_CREDENTIALS", "")
if cred_raw:
    slots = [p.strip().split(",") for p in cred_raw.split("|")]
    print(f"  HMS_CREDENTIALS: {len(slots)} slots configured")
    from datetime import datetime
    hour = datetime.now().hour
    shifted = (hour - 6) % 24
    slot_idx = shifted // 6
    print(f"  Current hour: {hour}, Active slot: {slot_idx}")
    if slot_idx < len(slots) and len(slots[slot_idx]) == 2:
        print(f"  Active user: {slots[slot_idx][0]}")
else:
    u = os.getenv("HMS_USERNAME", "")
    p = os.getenv("HMS_PASSWORD", "")
    if u:
        print(f"  HMS_USERNAME: {u}")
    else:
        print("  *** NO HMS CREDENTIALS SET — sync won't start! ***")

print(f"  HMS_URL: {os.getenv('HMS_URL', 'NOT SET')}")
print(f"  HMS_FACILITY: {os.getenv('HMS_FACILITY', 'NOT SET')}")
print(f"  HMS_HEADLESS: {os.getenv('HMS_HEADLESS', 'NOT SET')}")
