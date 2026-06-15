"""
app.py — Flask server for Staging Hub.

COLUMN LAYOUT (18 columns):
  A Conveyer_ID(0) B Conveyer_Timestamp(1) C Cnv_Bag_Scan_TS(2)
  D Spiral_Bag_Scan_TS(3) E Bag_ID(4) F Casper_ID(5) G Grid(6)
  H Trolley_ID(7) I Grid_Barcode(8) J Area_Put(9) K Area_Put_Timestamp(10)
  L Trolley_Put(11) M Trolley_Put_Timestamp(12) N Grid_Put(13)
  O Grid_Put_Timestamp(14) P HMS_Synced(15) Q HMS_Synced_TS(16) R reserved(17)

──────────────────────────────────────────────────────────────────────────
PRODUCTION HARDENING (waitress + NSSM, 2026-06-01)
──────────────────────────────────────────────────────────────────────────
  (#5) IMPORT-TIME BOOTSTRAP. Under waitress the `if __name__ == "__main__"`
       block NEVER runs, so cache init / HMS sync / backup scheduler must
       start at import time. _ensure_bootstrap() does that exactly once.

  (#1) PER-BAG LOCKING. waitress runs request handlers concurrently across
       its thread pool. The scan handlers do read (snapshot) → decide →
       write, with the lock released in between. To stop two concurrent
       scans of the SAME bag from racing, every per-bag handler runs under
       a per-bag lock. Different bags still run fully in parallel.

  (BAG INDEX) The hot-path bag lookups now use cache.find_live_row() +
       cache.get_row() (O(1) + single-row copy) instead of copying and
       scanning the entire Live_Staging on every scan.

  (DASHBOARD CACHE) /api/dashboard-data is computed at most once every
       DASHBOARD_TTL seconds and served from a small in-RAM blob, so
       multiple open dashboards don't tax the live scan path.

  (atexit) A clean NSSM stop flushes pending cache writes to disk + Sheets.

  (TOKEN MINT) Running `python app.py` DIRECTLY enables the interactive
       Google OAuth flow (see top-of-file block) so token.json can be
       minted/refreshed on a machine with a browser before an NSSM deploy.
"""

import atexit
import os
import re
import threading
import time as _time

# ── Interactive Google auth for DIRECT runs (token minting) ──────────────────
# When app.py is launched directly (`python app.py`) — e.g. to mint or refresh
# token.json on a machine that has a browser, BEFORE deploying under NSSM —
# enable the interactive Google OAuth consent flow.
#
# WHY HERE (top of module, before `from sheets import ...`):
#   _ensure_bootstrap() runs at IMPORT time (bottom of this file). It calls
#   cache.initialize(), which authenticates with Google via
#   sheets.get_credentials(). That function only opens a browser when
#   STAGING_ALLOW_INTERACTIVE_AUTH == "true"; otherwise it raises
#   "interactive auth is disabled". Setting the flag in the __main__ block
#   would be too late — auth already happened during import. So we set it now.
#
# WHY IT'S SAFE FOR NSSM:
#   Under waitress/NSSM the module is IMPORTED by serve.py, so __name__ is
#   "app" (not "__main__") and this block is skipped. The non-interactive
#   service can therefore never hang on a consent screen.
#
# setdefault() means an explicit STAGING_ALLOW_INTERACTIVE_AUTH=false in your
# shell still wins if you ever want to suppress it on a direct run.
if __name__ == "__main__":
    os.environ.setdefault("STAGING_ALLOW_INTERACTIVE_AUTH", "true")
    print("🔓 Direct run detected — interactive Google auth ENABLED "
          "(will open a browser to mint/refresh token.json if needed).",
          flush=True)

from flask import Flask, render_template, request, jsonify
from sheets import (
    get_sheet,
    lookup_area,
    lookup_destination,
    lookup_destination_legacy,
    is_trolley,
    is_conveyer,
    ts,
    get_cache,
    _GRIDWISE_CACHE_KEY,
)

app = Flask(__name__)


# ─── Live_Staging column layout (0-based, 18 columns) ─────────────
COL_CONVEYER_ID        = 0   # A
COL_CONVEYER_TS        = 1   # B
COL_CNV_BAG_SCAN_TS    = 2   # C
COL_SPIRAL_BAG_SCAN_TS = 3   # D
COL_BAG_ID             = 4   # E
COL_CASPER_ID          = 5   # F
COL_GRID               = 6   # G
COL_TROLLEY_ID         = 7   # H
COL_GRID_BARCODE       = 8   # I
COL_AREA_PUT           = 9   # J
COL_AREA_PUT_TS        = 10  # K
COL_TROLLEY_PUT        = 11  # L
COL_TROLLEY_PUT_TS     = 12  # M
COL_GRID_PUT           = 13  # N
COL_GRID_PUT_TS        = 14  # O
COL_HMS_SYNCED         = 15  # P
COL_HMS_SYNCED_TS      = 16  # Q
TOTAL_COLS             = 18  # A..R (R reserved)


# ══════════════════════════════════════════════════════════════
#  PER-BAG LOCKING  (#1 — concurrent-scan safety under waitress)
# ══════════════════════════════════════════════════════════════
_bag_locks = {}
_bag_locks_guard = threading.Lock()


def _bag_lock(bag_id):
    """Return a process-wide lock unique to this bag_id.

    Serializes all mutations for one bag (so read-modify-write sequences
    are atomic per bag) while different bags run in parallel.
    """
    key = str(bag_id).strip().upper()
    with _bag_locks_guard:
        lk = _bag_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _bag_locks[key] = lk
        return lk


def prune_bag_locks():
    """Drop the per-bag lock table. Safe to call at the daily midnight
    backup — the dict otherwise grows by one tiny lock per unique bag."""
    with _bag_locks_guard:
        _bag_locks.clear()


# ── Barcode sanitizer ────────────────────────────────────────
def sanitize_barcode(raw):
    if not raw:
        return ""
    cleaned = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', str(raw))
    cleaned = cleaned.strip()
    return cleaned


def _empty_row():
    """Return a list of TOTAL_COLS empty strings for a fresh Live_Staging row."""
    return [""] * TOTAL_COLS


# ── Belt 2 dummy barcode mapping ─────────────────────────────
BELT2_AREA_MAP = {
    "L-A": ["L-A"],
    "L-B": ["L-B"],
    "L-C": ["L-C"],
    "L-D": ["L-D"],
    "L-E": ["L-E"],
    "L-F": ["L-F"],
    "NSG": ["NS-G"],
    "STH": ["ST-H"],
    "ODS": ["OD-", "ODS"],
    "NAT-A": ["NAT-A"],
    "NAT-B": ["NAT-B"],
    "NAT-C": ["NAT-C"],
    "NAT-D": ["NAT-D"],
}

BELT2_NAT_AREA_MAP = {
    "NAT-A": ["N-N1", "N-N2", "N-N3", "N-N4", "N-N5", "N-N6"],
    "NAT-B": ["N-N7", "N-N8", "N-N9", "N-N10", "N-N11", "N-N12", "N-N13"],
    "NAT-C": ["N-N14", "N-N15", "N-N16", "N-N17"],
    "NAT-D": ["N-N18", "N-N19", "N-N20", "N-N21", "N-N22", "N-N23", "N-N24", "N-N25", "N-N26", "N-N27"],
}

_NAT_GRID_TO_AREA = {}
for _nat_area, _nat_grids in BELT2_NAT_AREA_MAP.items():
    for _g in _nat_grids:
        _NAT_GRID_TO_AREA[_g] = _nat_area


def _is_belt2_dummy(barcode):
    return str(barcode).strip().upper() in BELT2_AREA_MAP


def _belt2_area_matches_grid(area_barcode, bag_grid):
    area_key = str(area_barcode).strip().upper()
    bag_grid_upper = str(bag_grid).strip().upper()

    if area_key in BELT2_NAT_AREA_MAP:
        return bag_grid_upper in BELT2_NAT_AREA_MAP[area_key]

    prefixes = BELT2_AREA_MAP.get(area_key)
    if not prefixes:
        return False
    return any(bag_grid_upper.startswith(p) for p in prefixes)


def _belt2_correct_area_for_grid(bag_grid):
    bag_grid_upper = str(bag_grid).strip().upper()

    if bag_grid_upper in _NAT_GRID_TO_AREA:
        return _NAT_GRID_TO_AREA[bag_grid_upper]

    for area_name, prefixes in BELT2_AREA_MAP.items():
        if area_name in BELT2_NAT_AREA_MAP:
            continue
        if any(bag_grid_upper.startswith(p) for p in prefixes):
            return area_name
    return ""


def get_grid_group(grid, area_barcode=""):
    g = str(grid).strip().upper()
    ab = str(area_barcode).strip().upper()

    if ab in BELT2_NAT_AREA_MAP:
        return ab

    if re.match(r'^L-[A-F]\d', g):
        return g[:3]
    if g.startswith("NS-G"):
        return "NS-G"
    if g.startswith("ST-H"):
        return "ST-H"
    if g.startswith("OD-") or g.startswith("ODS"):
        return "ODS"
    return g


# ============================================================
#  PAGE ROUTES
# ============================================================

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html")


@app.route("/generate-barcodes")
def generate_barcodes():
    return render_template("barcode_generator.html")


# ============================================================
#  API: PROCESS SCAN  (Bag Scan Spiral page)
# ============================================================

@app.route("/api/process-scan", methods=["POST"])
def api_process_scan():
    data = request.get_json(force=True)
    casper_id = sanitize_barcode(data.get("Casper_ID", ""))
    barcode = sanitize_barcode(data.get("barcode", ""))
    context = {
        "lastBagId": sanitize_barcode(data.get("lastBagId", "")),
        "lastGrid": data.get("lastGrid", ""),
    }
    if not barcode:
        return jsonify({"action": "ERROR", "message": "No barcode received."})
    try:
        if context["lastBagId"]:
            return jsonify(handle_area_put_after_bag(
                context["lastBagId"], barcode, casper_id))
        return jsonify(handle_bag_scan_at_spiral(barcode, casper_id))
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Server error: {e}"})


# ============================================================
#  API: CONVEYER SCAN (G1/G2 floor)
# ============================================================

@app.route("/api/conveyer-scan", methods=["POST"])
def api_conveyer_scan():
    data = request.get_json(force=True)
    conveyer_barcode = sanitize_barcode(data.get("conveyer_barcode", ""))
    bag_id = sanitize_barcode(data.get("bag_id", ""))
    casper_id = sanitize_barcode(data.get("Casper_ID", ""))
    if not conveyer_barcode or not bag_id:
        return jsonify({"action": "ERROR",
                        "message": "Both conveyer barcode and bag ID are required."})
    if not is_conveyer(conveyer_barcode):
        return jsonify({"action": "ERROR",
                        "message": "❌ Invalid conveyer barcode. Must start with CNV-, G1_BL, or G2_BL."})
    try:
        return jsonify(handle_conveyer_scan(conveyer_barcode, bag_id, casper_id))
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Server error: {e}"})


# ============================================================
#  API: TROLLEY SCAN PAGE
# ============================================================

@app.route("/api/trolley-scan", methods=["POST"])
def api_trolley_scan():
    data = request.get_json(force=True)
    casper_id = sanitize_barcode(data.get("Casper_ID", ""))
    bag_id = sanitize_barcode(data.get("bagId", ""))
    trolley_id = sanitize_barcode(data.get("trolleyId", ""))
    locked_grid = sanitize_barcode(data.get("lockedGrid", "")).upper()
    try:
        return jsonify(handle_trolley_scan_page(
            bag_id, trolley_id, locked_grid, casper_id))
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Server error: {e}"})


# ============================================================
#  API: TROLLEY GRID LOOKUP
# ============================================================

@app.route("/api/trolley-grid", methods=["POST"])
def api_trolley_grid():
    data = request.get_json(force=True)
    trolley_id = sanitize_barcode(data.get("trolleyId", ""))
    if not trolley_id:
        return jsonify({"grid": ""})
    try:
        cache = get_cache()
        t_data = cache.get_all_values("Trolley_Registry")
        for j in range(1, len(t_data)):
            row = t_data[j]
            if str(row[0]).strip() == trolley_id and str(row[2]).strip() == "Active":
                return jsonify({"grid": str(row[1]).strip()})
        return jsonify({"grid": ""})
    except Exception:
        return jsonify({"grid": ""})


# ============================================================
#  API: GRID PUT — bulk
# ============================================================

# Grids that MUST use LT_Grid Put (Trans / Local)
# Note: National (N-N*) grids are conditionally LT based on area barcode
_LT_ONLY_PREFIXES = ["ST-H", "STH", "OD-S", "ODS", "NS-G", "NSG",
                     "L-A", "L-B", "L-C", "L-D", "L-E", "L-F"]


def _is_lt_only_grid(grid_name):
    """Return True if grid must ALWAYS use LT_Grid Put (Trans / Local).
    National grids (N-N*) are NOT included here — they are conditionally
    routed based on their area barcode (NAT-A/B/C/D = LT, else normal)."""
    upper = str(grid_name).strip().upper()
    for prefix in _LT_ONLY_PREFIXES:
        if upper.startswith(prefix.upper()):
            return True
    return False


@app.route("/api/grid-put", methods=["POST"])
def api_grid_put():
    data = request.get_json(force=True)
    barcode = sanitize_barcode(data.get("barcode", ""))
    casper_id = sanitize_barcode(data.get("Casper_ID", ""))
    trolley_id = sanitize_barcode(data.get("trolleyId", ""))
    try:
        cache = get_cache()
        area_data = cache.get_all_values("Area_Registry")
        grid_obj = lookup_area(barcode, area_data)
        if not grid_obj or not grid_obj.get("grid"):
            return jsonify({"action": "ERROR", "message": "❌ Unknown grid barcode."})
        grid_name = grid_obj["grid"]
        if _is_lt_only_grid(grid_name):
            return jsonify({"action": "ERROR",
                            "message": f"❌ Grid [{grid_name}] is Trans/Local/NAT area. "
                                       f"Please use LT_Grid Put page for this grid."})
        return jsonify(handle_grid_scan(
            grid_name, barcode, casper_id, trolley_id))
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Server error: {e}"})


# ============================================================
#  API: LT GRID PUT — one-by-one (Belt 2)
# ============================================================

@app.route("/api/lt-grid-put", methods=["POST"])
def api_lt_grid_put():
    data = request.get_json(force=True)
    bag_id = sanitize_barcode(data.get("bagId", ""))
    grid_barcode = sanitize_barcode(data.get("gridBarcode", ""))
    casper_id = sanitize_barcode(data.get("Casper_ID", ""))
    if not bag_id:
        return jsonify({"action": "ERROR", "message": "Bag barcode required."})
    if not grid_barcode:
        return jsonify({"action": "ERROR", "message": "Grid barcode required."})
    try:
        return jsonify(handle_lt_grid_put(bag_id, grid_barcode, casper_id))
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Server error: {e}"})


# ============================================================
#  API: LT BAG LOOKUP — returns grid for a bag (used by LT_Grid Put step 1)
# ============================================================

@app.route("/api/lt-bag-lookup", methods=["POST"])
def api_lt_bag_lookup():
    data = request.get_json(force=True)
    bag_id = sanitize_barcode(data.get("bagId", ""))
    if not bag_id:
        return jsonify({"grid": "", "found": False})
    try:
        cache = get_cache()
        # First check Live_Staging cache (fastest — O(1))
        idx0 = cache.find_live_row(bag_id)
        if idx0 >= 1:
            row = cache.get_row("Live_Staging", idx0)
            if (row is not None and len(row) > COL_BAG_ID and
                    str(row[COL_BAG_ID]).strip() == str(bag_id).strip()):
                grid = (str(row[COL_GRID]).strip()
                        if len(row) > COL_GRID else "")
                if grid:
                    return jsonify({"grid": grid, "found": True,
                                    "source": "live"})

        # Fallback: check local grid cache (prefetched from HMS)
        from local_store_grid import lookup_grid
        cached = lookup_grid(bag_id)
        if cached and cached.get("grid"):
            return jsonify({"grid": cached["grid"].strip().upper(),
                            "found": True, "source": "prefetch"})

        # Fallback: check Gridwise sheet data
        gridwise_data = cache.get_all_values(_GRIDWISE_CACHE_KEY)
        mapped = lookup_destination(bag_id, gridwise_data)
        if mapped and mapped.get("grid"):
            return jsonify({"grid": str(mapped["grid"]).strip().upper(),
                            "found": True, "source": "sheet"})

        # Fallback: Stagging_Mapping
        mapping_data = cache.get_all_values("Stagging_Mapping")
        mapped = lookup_destination_legacy(bag_id, mapping_data)
        if mapped and mapped.get("grid"):
            return jsonify({"grid": str(mapped["grid"]).strip().upper(),
                            "found": True, "source": "sheet"})

        return jsonify({"grid": "", "found": False})
    except Exception as e:
        return jsonify({"grid": "", "found": False, "error": str(e)})


# ============================================================
#  API: DASHBOARD DATA  (cached for DASHBOARD_TTL seconds)
# ============================================================

DASHBOARD_TTL = 5.0
_dashboard_cache = {"blob": None, "at": 0.0}
_dashboard_lock = threading.Lock()


def _compute_dashboard_data():
    cache = get_cache()
    l_data = cache.get_all_values("Live_Staging")
    t_data = cache.get_all_values("Trolley_Registry")

    trolley_map = {}
    for j in range(1, len(t_data)):
        loc = str(t_data[j][1]).strip() if len(t_data[j]) > 1 else ""
        trl_st = str(t_data[j][2]) if len(t_data[j]) > 2 else ""
        if loc and (loc not in trolley_map or trl_st == "Active"):
            trolley_map[loc] = {"id": str(t_data[j][0]), "status": trl_st}

    grid_stats = {}
    cnv_only = 0
    spiral_scan_total = 0

    for i in range(1, len(l_data)):
        row = l_data[i]
        grid = str(row[COL_GRID]).strip() if len(row) > COL_GRID else ""
        bag_id = str(row[COL_BAG_ID]).strip() if len(row) > COL_BAG_ID else ""
        cnv_ts = (str(row[COL_CNV_BAG_SCAN_TS]).strip()
                  if len(row) > COL_CNV_BAG_SCAN_TS else "")
        spiral_ts = (str(row[COL_SPIRAL_BAG_SCAN_TS]).strip()
                     if len(row) > COL_SPIRAL_BAG_SCAN_TS else "")

        if cnv_ts and not spiral_ts and bag_id:
            cnv_only += 1

        if spiral_ts and bag_id:
            spiral_scan_total += 1

        if not grid or not bag_id:
            continue
        area_put = (row[COL_AREA_PUT] if len(row) > COL_AREA_PUT else "")
        trolley_put = (row[COL_TROLLEY_PUT] if len(row) > COL_TROLLEY_PUT else "")
        grid_put = (row[COL_GRID_PUT] if len(row) > COL_GRID_PUT else "")

        if grid not in grid_stats:
            grid_stats[grid] = {"total": 0, "scanned": 0, "areaPut": 0,
                                "trolleyPut": 0, "gridDone": 0}

        grid_stats[grid]["total"] += 1
        if not trolley_put and not grid_put:
            grid_stats[grid]["scanned"] += 1
        if area_put == "Done":
            grid_stats[grid]["areaPut"] += 1
        if trolley_put == "Done":
            grid_stats[grid]["trolleyPut"] += 1
        if grid_put == "Done":
            grid_stats[grid]["gridDone"] += 1

    all_areas = []
    try:
        a_data = cache.get_all_values("Area_Registry")
        for k in range(1, len(a_data)):
            row = a_data[k]
            if len(row) > 2 and row[2]:
                all_areas.append({
                    "barcode": str(row[0]),
                    "areaName": str(row[1]),
                    "gridName": str(row[2]),
                    "areaType": str(row[3]) if len(row) > 3 else "",
                })
    except Exception:
        pass

    for grid in grid_stats:
        if grid in trolley_map:
            grid_stats[grid]["trolleyId"] = trolley_map[grid]["id"]
            grid_stats[grid]["trolleyStatus"] = trolley_map[grid]["status"]
        else:
            grid_stats[grid]["trolleyId"] = ""
            grid_stats[grid]["trolleyStatus"] = ""

    return {
        "areas": grid_stats,
        "allAreas": all_areas,
        "conveyerOnly": cnv_only,
        "spiralScanTotal": spiral_scan_total,
        "timestamp": ts(),
    }


@app.route("/api/dashboard-data", methods=["GET"])
def api_dashboard_data():
    try:
        now = _time.time()
        with _dashboard_lock:
            blob = _dashboard_cache["blob"]
            fresh = blob is not None and (now - _dashboard_cache["at"] < DASHBOARD_TTL)
        if fresh:
            return jsonify(blob)

        blob = _compute_dashboard_data()
        with _dashboard_lock:
            _dashboard_cache["blob"] = blob
            _dashboard_cache["at"] = now
        return jsonify(blob)
    except Exception as e:
        return jsonify({"areas": {}, "allAreas": [], "conveyerOnly": 0,
                        "spiralScanTotal": 0, "timestamp": ts(), "error": str(e)})


# ============================================================
#  API: GRID DETAIL
# ============================================================

@app.route("/api/grid-detail", methods=["GET"])
def api_grid_detail():
    grid_name = request.args.get("grid", "").strip()
    if not grid_name:
        return jsonify({"bags": [], "error": "No grid name provided."})
    try:
        cache = get_cache()
        l_data = cache.get_all_values("Live_Staging")
        bags = []
        for i in range(1, len(l_data)):
            row = l_data[i]
            row_grid = str(row[COL_GRID]).strip() if len(row) > COL_GRID else ""
            row_bag = str(row[COL_BAG_ID]).strip() if len(row) > COL_BAG_ID else ""
            if row_grid != grid_name or not row_bag:
                continue
            bags.append(_row_to_bag_dict(row))
        return jsonify({"bags": bags, "grid": grid_name, "count": len(bags)})
    except Exception as e:
        return jsonify({"bags": [], "error": str(e)})


# ── Prefix mapping for grouped grid areas (Trans / Local) ────
_GROUP_PREFIXES = {
    "STH": ["ST-H", "STH"],
    "ODS": ["OD-S", "ODS"],
    "NSG": ["NS-G", "NSG"],
    "L-A": ["L-A"],
    "L-B": ["L-B"],
    "L-C": ["L-C"],
    "L-D": ["L-D"],
    "L-E": ["L-E"],
    "L-F": ["L-F"],
}


def _grid_matches_group(grid_name, group_key):
    """Check if a grid name belongs to a group (prefix match)."""
    prefixes = _GROUP_PREFIXES.get(group_key, [group_key])
    upper = grid_name.strip().upper()
    return any(upper.startswith(p.upper()) for p in prefixes)


@app.route("/api/group-detail", methods=["GET"])
def api_group_detail():
    """Return all bags whose grid matches the given group prefix."""
    group = request.args.get("group", "").strip()
    if not group:
        return jsonify({"bags": [], "error": "No group provided."})
    try:
        cache = get_cache()
        l_data = cache.get_all_values("Live_Staging")
        bags = []
        for i in range(1, len(l_data)):
            row = l_data[i]
            row_grid = str(row[COL_GRID]).strip() if len(row) > COL_GRID else ""
            row_bag = str(row[COL_BAG_ID]).strip() if len(row) > COL_BAG_ID else ""
            if not row_bag or not row_grid:
                continue
            if _grid_matches_group(row_grid, group):
                bags.append(_row_to_bag_dict(row))
        return jsonify({"bags": bags, "group": group, "count": len(bags)})
    except Exception as e:
        return jsonify({"bags": [], "error": str(e)})


@app.route("/api/filtered-bags", methods=["GET"])
def api_filtered_bags():
    filter_type = request.args.get("filter", "total").strip()
    if not filter_type:
        return jsonify({"bags": [], "filter": filter_type, "count": 0,
                        "error": "No filter provided."})
    try:
        cache = get_cache()
        l_data = cache.get_all_values("Live_Staging")
        bags = []
        for i in range(1, len(l_data)):
            row = l_data[i]
            bag_id = str(row[COL_BAG_ID]).strip() if len(row) > COL_BAG_ID else ""
            if not bag_id:
                continue
            area_put = (str(row[COL_AREA_PUT]).strip()
                        if len(row) > COL_AREA_PUT else "")
            trolley_put = (str(row[COL_TROLLEY_PUT]).strip()
                           if len(row) > COL_TROLLEY_PUT else "")
            grid_put = (str(row[COL_GRID_PUT]).strip()
                        if len(row) > COL_GRID_PUT else "")

            include = False
            if filter_type == "total":
                include = True
            elif filter_type == "area-done":
                include = area_put == "Done"
            elif filter_type == "area-pending":
                include = area_put != "Done"
            elif filter_type == "trolley-done":
                include = trolley_put == "Done"
            elif filter_type == "trolley-pending":
                include = trolley_put != "Done"
            elif filter_type == "grid-done":
                include = grid_put == "Done"
            elif filter_type == "grid-pending":
                include = grid_put != "Done"
            elif filter_type == "spiral-scan":
                spiral_ts = (str(row[COL_SPIRAL_BAG_SCAN_TS]).strip()
                             if len(row) > COL_SPIRAL_BAG_SCAN_TS else "")
                include = bool(spiral_ts)

            if include:
                bags.append(_row_to_bag_dict(row))
        return jsonify({"bags": bags, "filter": filter_type, "count": len(bags)})
    except Exception as e:
        return jsonify({"bags": [], "filter": filter_type,
                        "count": 0, "error": str(e)})


@app.route("/api/belt-detail", methods=["GET"])
def api_belt_detail():
    try:
        cache = get_cache()
        l_data = cache.get_all_values("Live_Staging")
        bags = []
        for i in range(1, len(l_data)):
            row = l_data[i]
            cnv_ts = (str(row[COL_CNV_BAG_SCAN_TS]).strip()
                      if len(row) > COL_CNV_BAG_SCAN_TS else "")
            spiral_ts = (str(row[COL_SPIRAL_BAG_SCAN_TS]).strip()
                         if len(row) > COL_SPIRAL_BAG_SCAN_TS else "")
            bag_id = str(row[COL_BAG_ID]).strip() if len(row) > COL_BAG_ID else ""
            if cnv_ts and not spiral_ts and bag_id:
                bags.append(_row_to_bag_dict(row))
        return jsonify({"bags": bags, "count": len(bags)})
    except Exception as e:
        return jsonify({"bags": [], "count": 0, "error": str(e)})


# ============================================================
#  API: HMS STATUS / STATS
# ============================================================

@app.route("/api/hms-stats", methods=["GET"])
def api_hms_stats():
    try:
        from hms_sync import get_hms_manager
        m = get_hms_manager()
        return jsonify(m.get_status())
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/api/hms-pending", methods=["GET"])
def api_hms_pending():
    try:
        from local_store_hms import get_all_pending, get_all_abandoned
        return jsonify({
            "pending": get_all_pending(),
            "abandoned": get_all_abandoned(),
        })
    except Exception as e:
        return jsonify({"error": str(e)})


# ============================================================
#  API: FIX FORMATTING / MANUAL BACKUP
# ============================================================

@app.route("/api/fix-formatting", methods=["POST"])
def api_fix_formatting():
    try:
        live_sheet = get_sheet("Live_Staging")
        row_count = live_sheet.row_count
        format_to = max(row_count, 500)
        if row_count < format_to:
            live_sheet.resize(rows=format_to)
        live_sheet.format(f"A2:R{format_to}", {
            "backgroundColor": {"red": 1, "green": 1, "blue": 1},
            "textFormat": {"bold": False},
        })
        return jsonify({"action": "OK",
                        "message": f"✅ Reset rows 2-{format_to} to white"})
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Failed: {e}"})


@app.route("/api/manual-backup", methods=["POST"])
def api_manual_backup():
    try:
        from daily_backup import run_backup
        run_backup(force=True)
        return jsonify({"action": "OK",
                        "message": "✅ Backup done. Live_Staging + Trolley_Registry cleared."})
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Backup failed: {e}"})


# ============================================================
#  API: ADMIN — RELOAD LIVE_STAGING FROM SHEETS
# ============================================================

@app.route("/api/reload-live-from-sheets", methods=["POST"])
def api_reload_live_from_sheets():
    try:
        cache = get_cache()
        result = cache.reload_live_from_sheets()
        if result.get("ok"):
            return jsonify({
                "action": "OK",
                "message": f"✅ Reloaded {result['rows']} rows from sheet",
            })
        return jsonify({
            "action": "ERROR",
            "message": f"❌ Reload rejected: {result.get('reason')}",
            "details": result,
        })
    except Exception as e:
        return jsonify({"action": "ERROR", "message": f"Server error: {e}"})


# ============================================================
#  INTERNAL LOGIC
# ============================================================

def _row_to_bag_dict(row):
    def safe(idx):
        return str(row[idx]) if len(row) > idx else ""
    return {
        "conveyerId":      safe(COL_CONVEYER_ID),
        "conveyerTs":      safe(COL_CONVEYER_TS),
        "cnvBagScanTs":    safe(COL_CNV_BAG_SCAN_TS),
        "spiralBagScanTs": safe(COL_SPIRAL_BAG_SCAN_TS),
        "bagId":           safe(COL_BAG_ID),
        "casperId":        safe(COL_CASPER_ID),
        "grid":            safe(COL_GRID),
        "trolleyId":       safe(COL_TROLLEY_ID),
        "gridBarcode":     safe(COL_GRID_BARCODE),
        "areaPut":         safe(COL_AREA_PUT),
        "areaPutTs":       safe(COL_AREA_PUT_TS),
        "trolleyPut":      safe(COL_TROLLEY_PUT),
        "trolleyPutTs":    safe(COL_TROLLEY_PUT_TS),
        "gridPut":         safe(COL_GRID_PUT),
        "gridPutTs":       safe(COL_GRID_PUT_TS),
        "hmsSynced":       safe(COL_HMS_SYNCED),
        "hmsSyncedTs":     safe(COL_HMS_SYNCED_TS),
    }


# ── CONVEYER SCAN ────────────────────────────────────────────

def handle_conveyer_scan(conveyer_barcode, bag_id, casper_id):
    with _bag_lock(bag_id):
        return _impl_conveyer_scan(conveyer_barcode, bag_id, casper_id)


def _impl_conveyer_scan(conveyer_barcode, bag_id, casper_id):
    """Worker on G1/G2 floor places bag on belt."""
    _t0 = _time.time()
    from local_store_grid import enqueue_for_prefetch, store_grid, lookup_grid
    from hms_sync import get_hms_manager

    cache = get_cache()
    now = ts()

    # ── Immediate sheet-based grid lookup (pre-populate cache) ──
    # This ensures the grid is in cache BEFORE the bag reaches the spiral,
    # whether the scanned barcode is a bag ID or a seal ID.
    _grid_from_sheet = ""
    try:
        cached_entry = lookup_grid(bag_id)
        if not (cached_entry and cached_entry.get("grid")):
            # Not in cache yet — try Gridwise sheet
            gridwise_data = cache.get_all_values(_GRIDWISE_CACHE_KEY)
            mapped = lookup_destination(bag_id, gridwise_data)
            if mapped and mapped.get("grid"):
                _grid_from_sheet = str(mapped["grid"]).strip().upper()
                store_grid(bag_id, _grid_from_sheet,
                           already_staged=False,
                           source="conveyer_sheet_lookup")
                print(f"[CONVEYER] ⚡ Sheet HIT for {bag_id} → {_grid_from_sheet} "
                      f"(cached immediately)", flush=True)
    except Exception as e:
        print(f"[CONVEYER] sheet pre-lookup failed for {bag_id}: {e}", flush=True)

    idx0 = cache.find_live_row(bag_id)
    if idx0 >= 1:
        row = cache.get_row("Live_Staging", idx0)
        if (row is not None and len(row) > COL_BAG_ID and
                str(row[COL_BAG_ID]).strip() == str(bag_id).strip()):
            row_num = idx0 + 1
            grid_put = (str(row[COL_GRID_PUT]).strip()
                        if len(row) > COL_GRID_PUT else "")
            cache.update_cell("Live_Staging", row_num,
                              COL_CONVEYER_ID + 1, conveyer_barcode)
            cache.update_cell("Live_Staging", row_num,
                              COL_CONVEYER_TS + 1, now)
            cache.update_cell("Live_Staging", row_num,
                              COL_CNV_BAG_SCAN_TS + 1, now)
            if casper_id:
                cache.update_cell("Live_Staging", row_num,
                                  COL_CASPER_ID + 1, casper_id)
            # Write grid to Live_Staging immediately if found from sheets
            if _grid_from_sheet:
                existing_grid = (str(row[COL_GRID]).strip()
                                 if len(row) > COL_GRID else "")
                if not existing_grid:
                    cache.update_cell("Live_Staging", row_num,
                                      COL_GRID + 1, _grid_from_sheet)
            try:
                enqueue_for_prefetch(bag_id)
            except Exception as e:
                print(f"[CONVEYER] prefetch enqueue failed for {bag_id}: {e}",
                      flush=True)
            try:
                get_hms_manager().fire_prefetch_immediate(bag_id)
            except Exception as e:
                print(f"[CONVEYER] immediate prefetch failed for {bag_id}: {e}",
                      flush=True)
            _elapsed = int((_time.time() - _t0) * 1000)
            if grid_put == "Done":
                return {
                    "action": "ALREADY_STAGED",
                    "bagId": bag_id,
                    "conveyerId": conveyer_barcode,
                    "elapsed_ms": _elapsed,
                    "message": f"⚠️ Bag already staged previously — belt scan logged anyway. ({_elapsed}ms)",
                }
            return {
                "action": "CONVEYER_LOGGED",
                "bagId": bag_id,
                "conveyerId": conveyer_barcode,
                "elapsed_ms": _elapsed,
                "message": f"✅ Bag on {conveyer_barcode} ({_elapsed}ms)",
            }

    new_row = _empty_row()
    new_row[COL_CONVEYER_ID]      = conveyer_barcode
    new_row[COL_CONVEYER_TS]      = now
    new_row[COL_CNV_BAG_SCAN_TS]  = now
    new_row[COL_BAG_ID]           = bag_id
    new_row[COL_CASPER_ID]        = casper_id
    if _grid_from_sheet:
        new_row[COL_GRID]         = _grid_from_sheet
    cache.append_row_if_unique(
        "Live_Staging", COL_BAG_ID, bag_id, new_row)
    try:
        enqueue_for_prefetch(bag_id)
    except Exception as e:
        print(f"[CONVEYER] prefetch enqueue failed for {bag_id}: {e}", flush=True)
    try:
        get_hms_manager().fire_prefetch_immediate(bag_id)
    except Exception as e:
        print(f"[CONVEYER] immediate prefetch failed for {bag_id}: {e}", flush=True)
    _elapsed = int((_time.time() - _t0) * 1000)
    return {
        "action": "CONVEYER_LOGGED",
        "bagId": bag_id,
        "conveyerId": conveyer_barcode,
        "elapsed_ms": _elapsed,
        "message": f"✅ Bag on {conveyer_barcode} ({_elapsed}ms)",
    }


# ── BAG SCAN AT SPIRAL ───────────────────────────────────────

def handle_bag_scan_at_spiral(bag_id, casper_id):
    with _bag_lock(bag_id):
        return _impl_bag_scan_at_spiral(bag_id, casper_id)


def _impl_bag_scan_at_spiral(bag_id, casper_id):
    """Worker scans bag at bottom of spiral.

    Lookup order:
      TIER 1 — Sheet (Gridwise_Data → Stagging_Mapping fallback)
      TIER 2 — Pre-fetched cache
      TIER 3 — Live HMS browser (2 attempts)
    """
    _t0 = _time.time()
    from hms_sync import get_hms_manager
    from local_store_grid import lookup_grid, store_grid, mark_consumed

    cache = get_cache()
    now = ts()

    existing_row_num = -1
    existing_row = None
    idx0 = cache.find_live_row(bag_id)
    if idx0 >= 1:
        row = cache.get_row("Live_Staging", idx0)
        if (row is not None and len(row) > COL_BAG_ID and
                str(row[COL_BAG_ID]).strip() == str(bag_id).strip()):
            existing_row_num = idx0 + 1
            existing_row = row

    locally_staged = False
    if existing_row is not None:
        grid_put = (str(existing_row[COL_GRID_PUT]).strip()
                    if len(existing_row) > COL_GRID_PUT else "")
        if grid_put == "Done":
            locally_staged = True

    grid = ""
    already_staged_in_hms = False
    cache_hit = False
    grid_source = ""

    # ── TIER 1: Sheet lookup (Gridwise_Data / Stagging_Mapping) ──
    try:
        gridwise_data = cache.get_all_values(_GRIDWISE_CACHE_KEY)
        mapped = lookup_destination(bag_id, gridwise_data)
    except Exception as e:
        print(f"[SPIRAL] ⚠ Gridwise_Data lookup error for "
              f"{bag_id}: {e}", flush=True)
        mapped = None

    if not mapped or not mapped.get("grid"):
        try:
            mapping_data = cache.get_all_values("Stagging_Mapping")
            mapped = lookup_destination_legacy(bag_id, mapping_data)
            if mapped and mapped.get("grid"):
                print(f"[SPIRAL] ℹ️ Gridwise miss — fell back to "
                      f"Stagging_Mapping for {bag_id}", flush=True)
        except Exception as e:
            print(f"[SPIRAL] ⚠ Stagging_Mapping fallback error for "
                  f"{bag_id}: {e}", flush=True)
            mapped = None

    if mapped and mapped.get("grid"):
        grid = str(mapped["grid"]).strip().upper()
        already_staged_in_hms = False
        grid_source = "sheet"
        _tier1_ms = int((_time.time() - _t0) * 1000)
        print(f"[SPIRAL] ⚡ TIER 1 (sheet) HIT for {bag_id} → {grid} "
              f"(prefix: {str(bag_id)[:7].upper()}, {_tier1_ms}ms)", flush=True)

        try:
            store_grid(bag_id, grid,
                       already_staged=False,
                       source="sheet_lookup")
            mark_consumed(bag_id)
        except Exception as e:
            print(f"[SPIRAL] sheet cache-write failed for "
                  f"{bag_id}: {e}", flush=True)

        try:
            from local_store_grid import (
                _queue_lock, _load_queue, _atomic_write, QUEUE_FILE,
            )
            with _queue_lock:
                queue = _load_queue()
                bag_upper = str(bag_id).strip().upper()
                if bag_upper in queue:
                    queue.remove(bag_upper)
                    _atomic_write(QUEUE_FILE, queue)
        except Exception:
            pass

    # ── TIER 2: pre-fetched cache lookup ─────────────────────
    if not grid:
        cached = lookup_grid(bag_id)
        if cached and cached.get("grid"):
            grid = cached["grid"].strip().upper()
            already_staged_in_hms = bool(cached.get("already_staged"))
            cache_hit = True
            grid_source = "cache"
            try:
                mark_consumed(bag_id)
            except Exception:
                pass
            _tier2_ms = int((_time.time() - _t0) * 1000)
            print(f"[SPIRAL] ⚡ TIER 2 (cache) HIT for {bag_id} → {grid} "
                  f"(staged: {already_staged_in_hms}, "
                  f"source: {cached.get('source')}, {_tier2_ms}ms)", flush=True)

    # ── TIER 3: live HMS browser query (2 attempts) ──────────
    if not grid:
        print(f"[SPIRAL] ⌛ TIER 3 (live HMS) for {bag_id} — "
              f"sheet + cache both missed (likely a seal ID)", flush=True)

        try:
            from local_store_grid import (
                _queue_lock, _load_queue, _atomic_write, QUEUE_FILE,
            )
            with _queue_lock:
                queue = _load_queue()
                bag_upper = str(bag_id).strip().upper()
                if bag_upper in queue:
                    queue.remove(bag_upper)
                    _atomic_write(QUEUE_FILE, queue)
        except Exception:
            pass

        hms = get_hms_manager()
        suggestion = None
        _deadline = _t0 + 3.0            # never block the spiral > 3s total
        for _attempt in range(1, 3):
            _remaining = _deadline - _time.time()
            if _remaining < 0.3:
                print(f"[SPIRAL] ⚠ HMS attempt {_attempt}/2 skipped — "
                      f"deadline exhausted", flush=True)
                break
            suggestion = hms.get_grid_suggestion(bag_id,
                                                 timeout=min(2.0, _remaining))
            if suggestion.get("ok") and suggestion.get("grid", "").strip():
                print(f"[SPIRAL] ✓ HMS attempt {_attempt}/2 succeeded for "
                      f"{bag_id}", flush=True)
                break
            print(f"[SPIRAL] ⚠ HMS attempt {_attempt}/2 failed for {bag_id}: "
                  f"{suggestion.get('reason', 'no grid')}", flush=True)

        if not suggestion or not suggestion.get("ok"):
            return {
                "action": "ERROR",
                "message": (f"❌ HMS suggestion failed after 2 attempts: "
                            f"{suggestion.get('reason', 'unknown') if suggestion else 'unknown'}"),
            }

        grid = suggestion.get("grid", "").strip()
        already_staged_in_hms = suggestion.get("already_staged", False)
        grid_source = "hms"

        if grid:
            try:
                store_grid(bag_id, grid, already_staged_in_hms,
                           source="on_demand")
                mark_consumed(bag_id)
            except Exception:
                pass

    already_staged = already_staged_in_hms or locally_staged

    if not grid:
        if locally_staged and existing_row is not None:
            grid = (str(existing_row[COL_GRID]).strip()
                    if len(existing_row) > COL_GRID else "")
        if not grid:
            return {
                "action": "ERROR",
                "message": "❌ HMS returned empty grid",
            }

    if existing_row_num > 0:
        row_num = existing_row_num
        cache.update_cell("Live_Staging", row_num,
                          COL_SPIRAL_BAG_SCAN_TS + 1, now)
        cache.update_cell("Live_Staging", row_num, COL_GRID + 1, grid)
        if casper_id:
            cache.update_cell("Live_Staging", row_num,
                              COL_CASPER_ID + 1, casper_id)
        if already_staged:
            for col in (COL_TROLLEY_ID, COL_GRID_BARCODE,
                        COL_AREA_PUT, COL_AREA_PUT_TS,
                        COL_TROLLEY_PUT, COL_TROLLEY_PUT_TS,
                        COL_GRID_PUT, COL_GRID_PUT_TS,
                        COL_HMS_SYNCED, COL_HMS_SYNCED_TS):
                cache.update_cell("Live_Staging", row_num, col + 1, "")
    else:
        new_row = _empty_row()
        new_row[COL_SPIRAL_BAG_SCAN_TS] = now
        new_row[COL_BAG_ID]             = bag_id
        new_row[COL_CASPER_ID]          = casper_id
        new_row[COL_GRID]               = grid
        cache.append_row_if_unique(
            "Live_Staging", COL_BAG_ID, bag_id, new_row)

    _elapsed = int((_time.time() - _t0) * 1000)
    return {
        "action": "SUGGESTION",
        "bagId": bag_id,
        "grid": grid,
        "alreadyStaged": already_staged,
        "cacheHit": cache_hit,
        "gridSource": grid_source,
        "elapsed_ms": _elapsed,
        "message": (
            f"⚠️ Already staged — re-verify Area Put in [{grid}] ({_elapsed}ms)"
            if already_staged
            else f"🎯 Target: {grid} ({_elapsed}ms)"
        ),
    }


# ── AREA PUT (after bag) ─────────────────────────────────────

def handle_area_put_after_bag(bag_id, area_barcode, casper_id):
    with _bag_lock(bag_id):
        return _impl_area_put_after_bag(bag_id, area_barcode, casper_id)


def _impl_area_put_after_bag(bag_id, area_barcode, casper_id):
    """Step 2 on Bag Scan (Spiral) page: worker scans the AREA barcode."""
    _t0 = _time.time()
    if not bag_id:
        return {"action": "ERROR", "message": "Please scan a bag barcode first."}

    cache = get_cache()

    is_belt2 = _is_belt2_dummy(area_barcode)

    if not is_belt2:
        area_data = cache.get_all_values("Area_Registry")
        area_obj = lookup_area(area_barcode, area_data)
        if not area_obj or not area_obj.get("grid"):
            return {"action": "ERROR", "message": "❌ Unknown area barcode."}
        scanned_grid = area_obj["grid"].strip().upper()
    else:
        scanned_grid = str(area_barcode).strip().upper()

    bag_row_index = -1
    bag_grid = ""
    idx0 = cache.find_live_row(bag_id)
    if idx0 >= 1:
        row = cache.get_row("Live_Staging", idx0)
        if (row is not None and len(row) > COL_BAG_ID and
                str(row[COL_BAG_ID]).strip() == str(bag_id).strip() and
                (len(row) <= COL_AREA_PUT or not row[COL_AREA_PUT])):
            bag_row_index = idx0 + 1
            bag_grid = (str(row[COL_GRID]).strip().upper()
                        if len(row) > COL_GRID else "")

    if bag_row_index == -1:
        return {"action": "ERROR",
                "message": "Bag not found or area already scanned."}
    if not bag_grid:
        return {"action": "ERROR",
                "message": "Bag has no grid assigned (HMS suggestion missing)."}

    if is_belt2:
        valid = _belt2_area_matches_grid(area_barcode, bag_grid)
        if not valid:
            correct_area = _belt2_correct_area_for_grid(bag_grid)
            return {
                "action": "WRONG_AREA",
                "message": (f"❌ Wrong area! This bag belongs to [{bag_grid}] "
                            f"(area: {correct_area}), not [{scanned_grid}]. "
                            f"Scan the {correct_area} area barcode."),
                "correctGrid": bag_grid,
                "correctArea": correct_area,
                "scannedGrid": scanned_grid,
                "bagId": bag_id,
            }
    else:
        if scanned_grid != bag_grid:
            return {
                "action": "WRONG_AREA",
                "message": (f"❌ Wrong area! This bag belongs to [{bag_grid}], "
                            f"not [{scanned_grid}]. Scan the {bag_grid} area barcode."),
                "correctGrid": bag_grid,
                "scannedGrid": scanned_grid,
                "bagId": bag_id,
            }

    now = ts()
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_AREA_PUT + 1, "Done")
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_AREA_PUT_TS + 1, now)
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_GRID_BARCODE + 1, area_barcode)

    _elapsed = int((_time.time() - _t0) * 1000)
    return {
        "action": "AREA_PUT_DONE",
        "bagId": bag_id,
        "grid": bag_grid,
        "areaBarcode": area_barcode,
        "elapsed_ms": _elapsed,
        "message": f"✅ Area Put → [{bag_grid}] ({_elapsed}ms)",
    }


# ── TROLLEY SCAN PAGE ────────────────────────────────────────

def handle_trolley_scan_page(bag_id, trolley_id, locked_grid, casper_id):
    with _bag_lock(bag_id):
        return _impl_trolley_scan_page(bag_id, trolley_id, locked_grid, casper_id)


def _impl_trolley_scan_page(bag_id, trolley_id, locked_grid, casper_id):
    """Trolley Scan page handler."""
    _t0 = _time.time()
    if not bag_id:
        return {"action": "ERROR", "message": "Bag barcode required."}
    if not trolley_id:
        return {"action": "ERROR", "message": "Trolley barcode required."}

    cache = get_cache()

    bag_row_index = -1
    bag_grid = ""
    bag_area_barcode = ""
    idx0 = cache.find_live_row(bag_id)
    if idx0 >= 1:
        row = cache.get_row("Live_Staging", idx0)
        if (row is not None and len(row) > COL_BAG_ID and
                str(row[COL_BAG_ID]).strip() == str(bag_id).strip() and
                (len(row) <= COL_TROLLEY_PUT or not row[COL_TROLLEY_PUT])):
            bag_row_index = idx0 + 1
            bag_grid = (str(row[COL_GRID]).strip().upper()
                        if len(row) > COL_GRID else "")
            bag_area_barcode = (str(row[COL_GRID_BARCODE]).strip().upper()
                                if len(row) > COL_GRID_BARCODE else "")

    if bag_row_index == -1:
        return {"action": "ERROR",
                "message": "Bag not found or already on a trolley."}
    if not bag_grid:
        return {"action": "ERROR",
                "message": "Bag has no grid assigned."}

    bag_group = get_grid_group(bag_grid, bag_area_barcode)

    if locked_grid and bag_group != locked_grid:
        return {
            "action": "WRONG_GRID",
            "message": (f"❌ Wrong bag! Trolley [{trolley_id}] is locked to "
                        f"[{locked_grid}], but this bag belongs to [{bag_grid}] "
                        f"(group: {bag_group}). "
                        f"Put it on a different trolley."),
            "correctGrid": bag_group,
            "lockedGrid": locked_grid,
            "bagId": bag_id,
        }

    now = ts()
    t_data = cache.get_all_values("Trolley_Registry")
    trolley_row_index = -1
    for j in range(1, len(t_data)):
        row = t_data[j]
        if str(row[0]) == str(trolley_id):
            trolley_row_index = j + 1
            if row[2] == "Active" and str(row[1]).strip() != bag_group:
                return {
                    "action": "ERROR",
                    "message": (f"❌ Trolley {trolley_id} is Active at "
                                f"[{row[1]}], not [{bag_group}]!"),
                }
            break

    if trolley_row_index > -1:
        cache.update_cell("Trolley_Registry", trolley_row_index, 2, bag_group)
        cache.update_cell("Trolley_Registry", trolley_row_index, 3, "Active")
        cache.update_cell("Trolley_Registry", trolley_row_index, 4, now)
    else:
        cache.append_row("Trolley_Registry",
                         [trolley_id, bag_group, "Active", now])

    cache.update_cell("Live_Staging", bag_row_index,
                      COL_TROLLEY_ID + 1, trolley_id)
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_TROLLEY_PUT + 1, "Done")
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_TROLLEY_PUT_TS + 1, now)

    _elapsed = int((_time.time() - _t0) * 1000)
    return {
        "action": "TROLLEY_PUT_DONE",
        "trolleyId": trolley_id,
        "grid": bag_grid,
        "bagId": bag_id,
        "lockedGrid": bag_group,
        "elapsed_ms": _elapsed,
        "message": f"✅ Bag → Trolley [{trolley_id}] at [{bag_group}] ({_elapsed}ms)",
    }


# ── GRID PUT (bulk) ──────────────────────────────────────────

def handle_grid_scan(grid_name, grid_barcode, casper_id, scanned_trolley_id):
    """Grid Put: mark bags Grid_Put=Done AND queue them for HMS sync."""
    _t0 = _time.time()
    from local_store_hms import add_pending_bag

    cache = get_cache()
    t_data = cache.get_all_values("Trolley_Registry")
    target_trolley_id = ""
    trolley_row_index = -1
    for j in range(1, len(t_data)):
        row = t_data[j]
        if str(row[1]).strip() == grid_name and row[2] == "Active":
            target_trolley_id = str(row[0])
            trolley_row_index = j + 1
            break
    if not target_trolley_id:
        return {"action": "ERROR",
                "message": f"❌ No Active trolley found at Grid [{grid_name}]."}
    if scanned_trolley_id and scanned_trolley_id != target_trolley_id:
        return {"action": "ERROR",
                "message": f"❌ Trolley mismatch! Scanned [{scanned_trolley_id}] "
                           f"but Grid [{grid_name}] has [{target_trolley_id}]."}

    l_data = cache.get_all_values("Live_Staging")
    count = 0
    queued = 0
    now = ts()

    # For National grids (N-N*), check if bags have Belt-2 area barcode
    # (NAT-A/NAT-B/NAT-C/NAT-D). If so, they must use LT_Grid Put.
    if str(grid_name).strip().upper().startswith("N-N"):
        for i in range(1, len(l_data)):
            row = l_data[i]
            if (len(row) > COL_GRID_PUT and
                    str(row[COL_TROLLEY_ID]) == target_trolley_id and
                    row[COL_TROLLEY_PUT] == "Done" and
                    not row[COL_GRID_PUT]):
                area_barcode = (str(row[COL_GRID_BARCODE]).strip().upper()
                                if len(row) > COL_GRID_BARCODE else "")
                if area_barcode in BELT2_NAT_AREA_MAP:
                    return {"action": "ERROR",
                            "message": f"❌ Grid [{grid_name}] has Belt-2 bags "
                                       f"(area barcode: {area_barcode}). "
                                       f"Please use LT_Grid Put page for this grid."}

    for i in range(1, len(l_data)):
        row = l_data[i]
        if (len(row) > COL_GRID_PUT and
                str(row[COL_TROLLEY_ID]) == target_trolley_id and
                row[COL_TROLLEY_PUT] == "Done" and
                not row[COL_GRID_PUT]):
            row_num = i + 1
            bag_id = str(row[COL_BAG_ID]).strip() if len(row) > COL_BAG_ID else ""
            cache.update_cell("Live_Staging", row_num,
                              COL_GRID_BARCODE + 1, grid_barcode)
            cache.update_cell("Live_Staging", row_num,
                              COL_GRID_PUT + 1, "Done")
            cache.update_cell("Live_Staging", row_num,
                              COL_GRID_PUT_TS + 1, now)
            count += 1

            already_synced = (str(row[COL_HMS_SYNCED]).strip() == "Done"
                              if len(row) > COL_HMS_SYNCED else False)
            if not already_synced and bag_id:
                ok = add_pending_bag(
                    bag_id=bag_id,
                    area_barcode=grid_barcode,
                    grid=grid_name,
                    trolley_id=target_trolley_id,
                    sheet_row=row_num,
                )
                if ok:
                    queued += 1

    if count == 0:
        return {"action": "ERROR",
                "message": f"Trolley [{target_trolley_id}] is empty or bags already Grid Put."}

    _elapsed = int((_time.time() - _t0) * 1000)
    return {
        "action": "GRID_DONE",
        "count": count,
        "queued": queued,
        "gridName": grid_name,
        "trolleyId": target_trolley_id,
        "elapsed_ms": _elapsed,
        "message": f"✅ Grid Put: {count} bag(s), {queued} queued for HMS sync. ({_elapsed}ms)",
    }


# ── LT GRID PUT (one-by-one, Belt 2) ─────────────────────────

def handle_lt_grid_put(bag_id, grid_barcode, casper_id):
    with _bag_lock(bag_id):
        return _impl_lt_grid_put(bag_id, grid_barcode, casper_id)


def _impl_lt_grid_put(bag_id, grid_barcode, casper_id):
    """LT Grid Put: one-by-one grid put for Belt 2."""
    _t0 = _time.time()
    from local_store_hms import add_pending_bag

    cache = get_cache()

    area_data = cache.get_all_values("Area_Registry")
    grid_obj = lookup_area(grid_barcode, area_data)
    if not grid_obj or not grid_obj.get("grid"):
        return {"action": "ERROR",
                "message": f"❌ Unknown grid barcode: {grid_barcode}"}
    scanned_grid = grid_obj["grid"].strip().upper()

    bag_row_index = -1
    bag_grid = ""
    bag_trolley = ""
    bag_row = None
    idx0 = cache.find_live_row(bag_id)
    if idx0 >= 1:
        row = cache.get_row("Live_Staging", idx0)
        if (row is not None and len(row) > COL_BAG_ID and
                str(row[COL_BAG_ID]).strip() == str(bag_id).strip()):
            grid_put_val = (str(row[COL_GRID_PUT]).strip()
                            if len(row) > COL_GRID_PUT else "")
            if grid_put_val == "Done":
                return {"action": "ERROR",
                        "message": f"⚠️ Bag {bag_id} already Grid Put."}
            bag_row_index = idx0 + 1
            bag_row = row
            bag_grid = (str(row[COL_GRID]).strip().upper()
                        if len(row) > COL_GRID else "")
            bag_trolley = (str(row[COL_TROLLEY_ID]).strip()
                           if len(row) > COL_TROLLEY_ID else "")

    if bag_row_index == -1:
        return {"action": "ERROR",
                "message": f"❌ Bag {bag_id} not found in system."}
    if not bag_grid:
        return {"action": "ERROR",
                "message": f"❌ Bag {bag_id} has no grid assigned."}

    # Block Belt 1/3/4 bags — they must use normal Grid Put, not LT_Grid Put
    # Trans/Local grids → always LT
    # National grids (N-N*) → LT only if area barcode is NAT-A/B/C/D
    # Everything else → normal Grid Put (Belt 1/3/4)
    bag_area_barcode = (str(bag_row[COL_GRID_BARCODE]).strip().upper()
                        if bag_row is not None and len(bag_row) > COL_GRID_BARCODE else "")
    is_nat_grid = str(bag_grid).startswith("N-N")
    is_nat_belt2 = is_nat_grid and bag_area_barcode in BELT2_NAT_AREA_MAP

    if not _is_lt_only_grid(bag_grid) and not is_nat_belt2:
        return {
            "action": "ERROR",
            "message": (f"❌ Bag [{bag_id}] belongs to grid [{bag_grid}] "
                        f"(Belt 1/3/4). Please use the normal Grid Put page."),
        }

    if scanned_grid != bag_grid:
        return {
            "action": "WRONG_GRID",
            "bagId": bag_id,
            "scannedGrid": scanned_grid,
            "correctGrid": bag_grid,
            "message": (f"❌ Wrong grid! Bag [{bag_id}] belongs to "
                        f"[{bag_grid}], not [{scanned_grid}]. "
                        f"Scan the {bag_grid} grid barcode."),
        }

    now = ts()
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_GRID_BARCODE + 1, grid_barcode)
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_GRID_PUT + 1, "Done")
    cache.update_cell("Live_Staging", bag_row_index,
                      COL_GRID_PUT_TS + 1, now)

    queued = False
    already_synced = False
    if bag_row is not None and len(bag_row) > COL_HMS_SYNCED:
        already_synced = str(bag_row[COL_HMS_SYNCED]).strip() == "Done"

    if not already_synced:
        ok = add_pending_bag(
            bag_id=bag_id,
            area_barcode=grid_barcode,
            grid=bag_grid,
            trolley_id=bag_trolley,
            sheet_row=bag_row_index,
        )
        queued = ok

    _elapsed = int((_time.time() - _t0) * 1000)
    return {
        "action": "LT_GRID_DONE",
        "bagId": bag_id,
        "grid": bag_grid,
        "gridBarcode": grid_barcode,
        "queued": queued,
        "elapsed_ms": _elapsed,
        "message": f"✅ Grid Put [{bag_grid}] → HMS queued ({_elapsed}ms)",
    }


# ============================================================
#  BOOTSTRAP  (#5 — runs at IMPORT time so it works under waitress)
# ============================================================

_bootstrap_done = False
_bootstrap_guard = threading.Lock()


def _bootstrap():
    """Initialise cache, HMS sync browsers, and the backup scheduler.

    Under waitress the __main__ block never runs, so this MUST happen at
    import. Verify in the logs that 'Cache READY' and 'HMS Sync ENABLED'
    print after the first deploy — if they don't, nothing downstream works.
    """
    print("\n" + "=" * 55, flush=True)
    print("  🏭 STAGING HUB — bootstrap (import-time)", flush=True)
    print("=" * 55, flush=True)

    # Echo key .env values so we can confirm the new config loaded
    _hms_headless = os.environ.get("HMS_HEADLESS", "(not set)")
    _hms_creds_raw = os.environ.get("HMS_CREDENTIALS", "")
    _hms_cred_slots = len(_hms_creds_raw.split("|")) if _hms_creds_raw else 0
    _hms_facility = os.environ.get("HMS_FACILITY", "(not set)")
    print(f"  .env loaded   : HMS_HEADLESS={_hms_headless}, "
          f"credential_slots={_hms_cred_slots}, "
          f"HMS_FACILITY={_hms_facility}", flush=True)

    cache = get_cache()
    cache.initialize()
    print("  Cache         : ✅ READY (instant scans enabled)", flush=True)

    # One-shot sheet formatting (best-effort, background)
    try:
        def _fix_formatting_bg():
            _time.sleep(8)
            try:
                live_sheet = get_sheet("Live_Staging")
                row_count = live_sheet.row_count
                format_to = max(row_count, 500)
                if row_count < format_to:
                    live_sheet.resize(rows=format_to)
                live_sheet.format(f"A2:R{format_to}", {
                    "backgroundColor": {"red": 1, "green": 1, "blue": 1},
                    "textFormat": {"bold": False},
                })
                print("  Formatting    : ✅ rows reset to white", flush=True)
            except Exception as e:
                print(f"  Formatting    : ⚠️ {e}", flush=True)
        threading.Thread(target=_fix_formatting_bg,
                         name="fix-formatting", daemon=True).start()
    except Exception as e:
        print(f"  Formatting    : FAILED — {e}", flush=True)

    # HMS sync browsers
    try:
        from hms_sync import start_hms_sync
        start_hms_sync()
        print("  HMS Sync      : ENABLED (SugA + SugB + Committer)", flush=True)
    except Exception as e:
        print(f"  HMS Sync      : FAILED — {e}", flush=True)

    # Daily backup scheduler + missed-backup auto-detect
    try:
        from daily_backup import check_and_run_backup, start_backup_scheduler
        start_backup_scheduler()
        print("  Backup Sched  : ✅ Daily backup scheduler started", flush=True)

        def _startup_backup():
            _time.sleep(5)
            try:
                check_and_run_backup()
            except Exception as e:
                print(f"  Missed Backup : ⚠️ {e}", flush=True)
        threading.Thread(target=_startup_backup,
                         name="startup-backup", daemon=True).start()
        print("  Missed Backup : auto-detect ENABLED", flush=True)
    except Exception as e:
        print(f"  Daily Backup  : FAILED — {e}", flush=True)

    print("=" * 55 + "\n", flush=True)


def _ensure_bootstrap():
    global _bootstrap_done
    with _bootstrap_guard:
        if _bootstrap_done:
            return
        _bootstrap_done = True
    _bootstrap()


def _flush_cache_on_exit():
    """Drain pending writes on a clean NSSM stop (atexit won't run on a
    hard kill — configure NSSM to use a graceful console-event stop)."""
    try:
        get_cache().stop()
        print("  Shutdown      : cache flushed", flush=True)
    except Exception as e:
        print(f"  Shutdown      : flush failed — {e}", flush=True)


atexit.register(_flush_cache_on_exit)

# Run startup at import time. Importing `app` (via serve.py under waitress,
# or via `python app.py`) triggers this exactly once.
_ensure_bootstrap()


# ============================================================
#  LOCAL DEBUG SERVER  (production uses serve.py + waitress)
# ============================================================

if __name__ == "__main__":
    import socket
    import logging
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    def _get_local_ip():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            pass
        try:
            hostname = socket.gethostname()
            ip = socket.gethostbyname(hostname)
            if ip and not ip.startswith("127."):
                return ip
        except Exception:
            pass
        return "127.0.0.1"

    LOCAL_IP = _get_local_ip()
    HOSTNAME = socket.gethostname()

    debug_mode = ("--debug" in sys.argv or
                  os.environ.get("STAGING_DEBUG", "").lower() == "true")

    print("\n" + "=" * 55)
    print("  🏭 STAGING HUB — Flask dev server")
    print("=" * 55)
    print(f"  Host          : {HOSTNAME}")
    print(f"  Mode          : {'DEBUG' if debug_mode else 'LOCAL'}")
    print(f"  Worker Portal : http://DESKTOP-B44VJP7:5000")
    print(f"  Dashboard     : http://DESKTOP-B44VJP7:5000/dashboard")
    print("  NOTE          : production must run via serve.py + waitress")
    print("=" * 55 + "\n")

    # use_reloader=False is REQUIRED: the reloader would import app twice
    # and double-run the import-time bootstrap (two HMS committers, etc.).
    app.run(host="0.0.0.0", port=5000, debug=debug_mode, use_reloader=False)