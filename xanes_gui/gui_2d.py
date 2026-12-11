#!/usr/bin/env python3
"""
2D XANES / ZP focus-calibration GUI for APS Beamline 32-ID TXM.

Same visual style as the 1-D xanes_gui, extended to drive a full scan loop:

  For each energy in [E_start, E_end, step]:
    1. Set mono energy (write E, press EnergySet, wait on RBV).
    2. Compute experimental ZP motor position (finite-conjugate formula,
       L = camera_distance + f(E)) and move the ZP.
    3. Move sample to DATA position (topx, topz[, rot]); acquire a frame.
    4. Move sample to REFERENCE position (topx_ref, topz_ref[, rot_ref]);
       acquire a frame.
    5. Append frames to a master HDF5 file:
         /exchange/data         (N, H, W)   — sample frames
         /exchange/data_flat    (N, H, W)   — reference / flat frames
         /exchange/energy       (N,)        — eV
         /exchange/zp_position  (N,)        — mm
         /exchange/theta_data   (N,)        — deg
         /exchange/theta_flat   (N,)        — deg

Usable for ZP focus-vs-energy calibration (track a resolution pattern
across the plane perpendicular to the beam) and for 2-D XANES imaging.
"""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

import h5py
import numpy as np
import epics
import pvaccess as pva
from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                             QFileDialog, QFrame, QGroupBox, QHBoxLayout,
                             QLabel, QLineEdit, QMainWindow, QMessageBox,
                             QProgressBar, QPushButton, QRadioButton,
                             QScrollArea, QTabWidget, QTextEdit,
                             QVBoxLayout, QWidget)

# Scan status for the shared beamline registry (Agents panel, Slack bot).
# This file runs both as a script (launcher) and as xanes_gui.gui_2d
# (headless, pystream DataMap) — try both import forms; never fail.
try:
    from .scan_status import ScanStatus
except ImportError:
    try:
        from scan_status import ScanStatus
    except ImportError:
        ScanStatus = None


class _NoScanStatus:
    """Stand-in when status publishing is off or unavailable."""
    def __getattr__(self, _name):
        return lambda *a, **k: None


HC_EV_NM = 1239.84198  # eV·nm

# Settings file shared with the 1D GUI — we read it for the calibration-curve
# directories so the two tools stay in sync.
SHARED_1D_SETTINGS = os.path.expanduser("~/.xanes_gui_settings.json")


# K-edges (6–16 keV) — kept in sync with gui.py's K_EDGES_6_16_KEV.
K_EDGES_6_16_KEV = [
    ("Mn",  6.539), ("Fe",  7.112), ("Co",  7.709), ("Ni",  8.333),
    ("Cu",  8.979), ("Zn",  9.659), ("Ga", 10.367), ("Ge", 11.103),
    ("Pt", 11.564), ("As", 11.867), ("Se", 12.658), ("Br", 13.474),
    ("Kr", 14.327), ("Rb", 15.200), ("Sr", 16.105),
]
ELEMENT_TO_EDGE = {el: E for el, E in K_EDGES_6_16_KEV}


def load_shared_curve_settings():
    """Return (curve_dir_calibrated, curve_dir_simulated, curve_ext) from the
    1D GUI settings file if present, else (None, None, None)."""
    try:
        with open(SHARED_1D_SETTINGS) as fh:
            d = json.load(fh)
        return (d.get("curve_dir_calibrated") or None,
                d.get("curve_dir_simulated") or None,
                d.get("curve_ext") or ".npy")
    except Exception:
        return None, None, ".npy"


def load_curve_file(path):
    """Load (E, Y) from .npy or .csv (matches gui.py)."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".npy":
        try:
            arr = np.load(path, allow_pickle=False)
            if arr.ndim != 2:
                raise ValueError("NPY must be 2D")
            if arr.shape[0] == 2:
                return arr[0], arr[1]
            if arr.shape[1] == 2:
                return arr[:, 0], arr[:, 1]
            raise ValueError("NPY shape must be 2xN or Nx2")
        except (ValueError, OSError):
            data = np.loadtxt(path)
            return data[:, 0], data[:, 1]
    try:
        data = np.loadtxt(path, delimiter=",")
    except Exception:
        data = np.loadtxt(path)
    return data[:, 0], data[:, 1]


# Default PVs / paths — edited at runtime via the "PVs" tab
DEFAULTS = {
    # Imaging chain
    "detector_pv":         "32idbSP1:Pva1:Image",
    "cam_acquire_pv":      "32idbSP1:cam1:Acquire",
    "cam_acquire_rbv_pv":  "32idbSP1:cam1:Acquire_RBV",
    "cam_acquire_time_pv": "32idbSP1:cam1:AcquireTime",
    "cam_image_mode_pv":   "32idbSP1:cam1:ImageMode",
    "cam_num_images_pv":   "32idbSP1:cam1:NumImages",

    # Mono energy
    "energy_pv":     "32id:TXMOptics:Energy",      # target value (keV)
    "energy_set_pv": "32id:TXMOptics:EnergySet",   # "press to move"
    "energy_rb_pv":  "32id:TXMOptics:Energy_RBV",  # readback (keV)
    "energy_units":  "keV",                        # "keV" or "eV" on this beamline
    "energy_tol":    0.001,                        # tolerance in the above units

    # Motors
    "zp_motor_pv": "32id:m1",
    "topx_pv":     "32id:m2",
    "topz_pv":     "32id:m3",
    "rot_pv":      "32id:m4",

    # Fast shutter — closed during the wait between repeat iterations only.
    # Blank = feature disabled (shutter left untouched).
    "fast_shutter_pv": "32idbTXM:uniblitz:control",

    # B-station shutter (same PVs as bl_gui). Closed during the wait between
    # repeat iterations when that wait is at least B_SHUTTER_MIN_WAIT_S, and
    # opened (waiting for the status) before each iteration. Status record
    # reads 1 = closed. Blank open/close PV = feature disabled.
    "b_shutter_open_pv":   "32idb:rshtrB:Open.PROC",
    "b_shutter_close_pv":  "32idb:rshtrB:Close.PROC",
    "b_shutter_status_pv": "PB:32ID:STA_B_SBS_CLSD_PL",

    # Timing
    "motor_settle_s":       0.5,
    "post_energy_settle_s": 2.0,

    # Output
    "save_dir":        os.path.expanduser("~/scans"),
    "master_h5_name":  "xanes2d_scan.h5",
    "hdf5_compression": None,    # uncompressed: fastest writes, fully portable
    "hdf5_gzip_level": 1,
}


# B-station shutter: only cycled for waits at least this long, and an open
# must be confirmed by the status PV within the timeout.
ENERGY_CHANGE_TIMEOUT_S = 120.0   # max wait for TXMOptics EnergySet → 0

B_SHUTTER_MIN_WAIT_S = 60.0
B_SHUTTER_TIMEOUT_S  = 30.0

BL_GUI_CAL_FILE = os.path.expanduser("~/.bl_gui/bl32id_zp_calibration.json")


def load_bl_gui_zp_cal_points():
    """Return the ZP focal-axis calibration from bl_gui's table, as a list of
    [E_eV, Z_mm] pairs. Returns None if the file doesn't exist or has <2 usable
    rows. bl_gui stores rows as [E_eV, X, Y, Z] — only Z is relevant here since
    XANES2D drives one motor (the focal axis)."""
    try:
        with open(BL_GUI_CAL_FILE) as fh:
            cfg = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    pts = []
    for row in cfg.get("points", []) or []:
        try:
            if len(row) < 4 or row[3] is None:
                continue
            pts.append([float(row[0]), float(row[3])])
        except (TypeError, ValueError):
            continue
    return pts if len(pts) >= 2 else None


def next_indexed_path(save_dir, base_name):
    """Return `<save_dir>/<stem>_<NNN><ext>` with NNN = (highest existing
    index in `save_dir` matching `<stem>_(\\d+)<ext>`) + 1, or 001 if none.

    Mirrors AreaDetector / tomoscan auto-incrementing so repeated scans don't
    clobber prior master files."""
    stem, ext = os.path.splitext(base_name)
    pat = re.compile(r"^" + re.escape(stem) + r"_(\d+)" + re.escape(ext) + r"$")
    max_idx = 0
    try:
        for fn in os.listdir(save_dir):
            m = pat.match(fn)
            if m:
                try:
                    max_idx = max(max_idx, int(m.group(1)))
                except ValueError:
                    pass
    except OSError:
        pass
    return os.path.join(save_dir, f"{stem}_{max_idx + 1:03d}{ext}")


def zp_motor_from_cal(energy_eV, cal_points):
    """Interpolate ZP motor position directly from calibration measurements.

    `cal_points` is a list of [E_eV, motor_mm] pairs (e.g. captured by the
    TXM Optics Calculator's calibration dialog). Uses cubic interpolation
    when ≥4 points are available and scipy is present, else linear. Returns
    None if there are fewer than 2 points."""
    if not cal_points or len(cal_points) < 2:
        return None
    pts = sorted(((float(E), float(m)) for E, m in cal_points), key=lambda p: p[0])
    Es = np.array([p[0] for p in pts])
    Ms = np.array([p[1] for p in pts])
    if len(pts) >= 4:
        try:
            from scipy.interpolate import CubicSpline
            return float(CubicSpline(Es, Ms, extrapolate=True)(energy_eV))
        except Exception:
            pass
    return float(np.interp(energy_eV, Es, Ms))


# ── EPICS helpers (pyepics) ───────────────────────────────────────────────

def epics_put(pv, value, wait=True, timeout=15.0):
    if not pv:
        return
    ok = epics.caput(pv, value, wait=wait, timeout=timeout)
    if ok is None or ok == 0:
        # caput returns 1 on success for pyepics >= 3.5; None on failure.
        # Some builds return 0; treat non-exception as OK but log via caller if needed.
        return


def epics_get_float(pv, timeout=3.0):
    v = epics.caget(pv, timeout=timeout)
    if v is None:
        raise RuntimeError(f"caget failed: {pv}")
    return float(v)


def epics_get(pv, as_string=True, timeout=3.0):
    v = epics.caget(pv, as_string=as_string, timeout=timeout)
    if v is None:
        raise RuntimeError(f"caget failed: {pv}")
    return v


# ── PVA image grab (copied from gui.py, trimmed) ──────────────────────────

_PVA_CH_CACHE = {}

def _pva_channel(det_pv):
    ch = _PVA_CH_CACHE.get(det_pv)
    if ch is None:
        ch = pva.Channel(det_pv)
        _PVA_CH_CACHE[det_pv] = ch
    return ch


def _pva_unique_id(st):
    """Best-effort NTNDArray uniqueId extraction across pvaccess versions."""
    # 1) PvObject.toDict() is the most portable — returns plain numerics.
    try:
        d = st.toDict()
        if 'uniqueId' in d:
            return int(d['uniqueId'])
    except Exception:
        pass
    # 2) Item access — works on most pvaccess builds.
    try:
        return int(st['uniqueId'])
    except Exception:
        pass
    # 3) getInt fallback — some pvaccess versions expose typed accessors.
    for m in ('getInt', 'getLong', 'getULong'):
        try:
            return int(getattr(st, m)('uniqueId'))
        except Exception:
            pass
    return None


def _ndarray_from_struct(st):
    """Decode an NTNDArray pvaccess struct into a 2-D ndarray (same logic as
    the previous pva_get_ndarray, factored out so callers can inspect uniqueId
    before extracting the pixels)."""
    val = st['value'][0]
    flat = None
    for key in ('ushortValue', 'shortValue', 'intValue', 'floatValue',
                'doubleValue', 'ubyteValue', 'byteValue'):
        if key in val:
            flat = np.asarray(val[key])
            break
    if flat is None:
        raise RuntimeError("Unsupported NTNDArray numeric type")

    dims = []
    try:
        dims = st['dimension']
    except Exception:
        pass
    if len(dims) >= 2:
        h = int(dims[0]['size'])
        w = int(dims[1]['size'])
        if h * w == flat.size:
            return flat.reshape(h, w)

    try:
        attrs = st['attribute']
        width, height = None, None
        for attr in attrs:
            name = attr['name']
            if name in ('ArraySize0_Y', 'ArraySizeY', 'dimY'):
                height = int(attr['value'])
            elif name in ('ArraySize1_X', 'ArraySizeX', 'dimX'):
                width = int(attr['value'])
        if width and height and width * height == flat.size:
            return flat.reshape(height, width)
    except Exception:
        pass

    n = flat.size
    for h in range(int(np.sqrt(n)), 0, -1):
        if n % h == 0:
            return flat.reshape(h, n // h)
    side = int(np.sqrt(flat.size))
    return flat.reshape(side, flat.size // side)


def pva_current_unique_id(det_pv):
    try:
        return _pva_unique_id(_pva_channel(det_pv).get())
    except Exception:
        return None


def pva_wait_for_new(det_pv, prev_uid, timeout, min_elapsed=0.0):
    """Block until the PVA server publishes a *new* frame.

    Guarantees at least `min_elapsed` seconds pass before a frame is returned —
    this is the "floor" we need to avoid grabbing a stale cached frame on
    detectors whose NTNDArray doesn't expose a usable `uniqueId`. If uniqueId
    *is* exposed, also waits for it to differ from `prev_uid`.
    Returns (ndarray, new_uid_or_None) on success, (None, None) on timeout."""
    ch = _pva_channel(det_pv)
    t0 = time.time()
    deadline = t0 + timeout
    while time.time() < deadline:
        try:
            st = ch.get()
            uid = _pva_unique_id(st)
        except Exception:
            time.sleep(0.01)
            continue
        elapsed = time.time() - t0
        if elapsed < min_elapsed:
            time.sleep(0.005)
            continue
        if uid is None:
            # No uniqueId available; floor already elapsed, accept.
            return _ndarray_from_struct(st), None
        if uid != prev_uid:
            return _ndarray_from_struct(st), uid
        time.sleep(0.005)
    return None, None


def pva_get_ndarray(det_pv):
    return _ndarray_from_struct(_pva_channel(det_pv).get())


# ── master HDF5 writer ────────────────────────────────────────────────────

class MasterH5:
    """HDF5 master file with full scan + instrument metadata.

    Layout:
      /exchange/
        data              (N, H, W)  — sample frames
        data_flat         (M, H, W)  — reference frames (M = N unless a
                                       reference is taken every k-th energy)
        flat_index        (N,)  — for each data frame, the data_flat index
                                  of its reference (the most recent one)
        energy_flat       (M,)  [eV] — energy of each reference frame
        energy            (N,)  [eV]
        zp_position       (N,)  [mm]
        theta_data        (N,)  [deg]
        theta_flat        (N,)  [deg]
      /measurement/instrument/...   — static attributes captured at scan start
      /measurement/per_step/...     — per-acquisition growable datasets
          timestamp_epoch
          energy_rbv
          zp_rbv, topx_data_rbv, topz_data_rbv, rot_data_rbv,
          topx_ref_rbv,  topz_ref_rbv,  rot_ref_rbv
          step_time_s
    """

    PER_STEP_FIELDS = [
        ("timestamp_epoch", "s (epoch)"),
        ("energy_rbv",      "eV"),
        ("zp_rbv",          "mm"),
        ("topx_data_rbv",   "mm"),
        ("topz_data_rbv",   "mm"),
        ("rot_data_rbv",    "deg"),
        ("topx_ref_rbv",    "mm"),
        ("topz_ref_rbv",    "mm"),
        ("rot_ref_rbv",     "deg"),
        ("step_time_s",     "s"),
    ]

    def __init__(self, path, scan_meta):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.f = h5py.File(path, "w")
        self.f.attrs["created"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.f.attrs["format"] = "xanes_gui.gui_2d v1"
        self.f.attrs["scan_config"] = json.dumps(scan_meta, indent=2, default=str)

        self._compress_kwargs = {}
        comp = scan_meta.get("hdf5_compression", "gzip")
        if comp:
            self._compress_kwargs["compression"] = comp
            if comp == "gzip":
                self._compress_kwargs["compression_opts"] = int(
                    scan_meta.get("hdf5_gzip_level", 3))

        # /exchange — images + primary axes
        self.exchange = self.f.create_group("exchange")
        self._data_ds = None
        self._flat_ds = None
        self._e_ds = self.exchange.create_dataset(
            "energy", shape=(0,), maxshape=(None,), dtype="f8")
        self._e_ds.attrs["units"] = "eV"
        self._zp_ds = self.exchange.create_dataset(
            "zp_position", shape=(0,), maxshape=(None,), dtype="f8")
        self._zp_ds.attrs["units"] = "mm"
        self._theta_d_ds = self.exchange.create_dataset(
            "theta_data", shape=(0,), maxshape=(None,), dtype="f8")
        self._theta_d_ds.attrs["units"] = "deg"
        self._theta_f_ds = self.exchange.create_dataset(
            "theta_flat", shape=(0,), maxshape=(None,), dtype="f8")
        self._theta_f_ds.attrs["units"] = "deg"
        self._flat_idx_ds = self.exchange.create_dataset(
            "flat_index", shape=(0,), maxshape=(None,), dtype="i4")
        self._flat_idx_ds.attrs["description"] = (
            "data_flat index of the reference used for each data frame")
        self._e_flat_ds = self.exchange.create_dataset(
            "energy_flat", shape=(0,), maxshape=(None,), dtype="f8")
        self._e_flat_ds.attrs["units"] = "eV"
        self.exchange.attrs["ref_every_n"] = int(scan_meta.get("ref_every_n", 1) or 1)

        # /measurement/instrument — static
        self.measurement = self.f.create_group("measurement")
        self.instrument = self.measurement.create_group("instrument")

        # /measurement/per_step — growable readbacks
        self.per_step = self.measurement.create_group("per_step")
        self._step_ds = {}
        for name, units in self.PER_STEP_FIELDS:
            ds = self.per_step.create_dataset(
                name, shape=(0,), maxshape=(None,), dtype="f8")
            ds.attrs["units"] = units
            self._step_ds[name] = ds

    # ── static instrument snapshot ─────────────────────────────────────
    def write_instrument_snapshot(self, snapshot: dict):
        """`snapshot` is a nested dict of (group_name -> {attr: value}).
        Written to /measurement/instrument/<group>.attrs[<attr>] = value.
        """
        for group_name, attrs in snapshot.items():
            grp = self.instrument.require_group(group_name)
            for k, v in attrs.items():
                if v is None:
                    continue
                try:
                    grp.attrs[k] = v
                except TypeError:
                    grp.attrs[k] = str(v)

    # ── image stacks ───────────────────────────────────────────────────
    def _ensure(self, name, sample):
        if name in self.exchange:
            return self.exchange[name]
        h, w = sample.shape[-2:]
        ds = self.exchange.create_dataset(
            name, shape=(0, h, w),
            maxshape=(None, h, w),
            chunks=(1, h, w),
            dtype=sample.dtype,
            **self._compress_kwargs,
        )
        return ds

    def append_data(self, arr):
        if self._data_ds is None:
            self._data_ds = self._ensure("data", arr)
        n = self._data_ds.shape[0]
        self._data_ds.resize(n + 1, axis=0)
        self._data_ds[n] = arr

    def append_flat(self, arr, energy_eV=float("nan")):
        """Append a reference frame; returns its index in data_flat."""
        if self._flat_ds is None:
            self._flat_ds = self._ensure("data_flat", arr)
        n = self._flat_ds.shape[0]
        self._flat_ds.resize(n + 1, axis=0)
        self._flat_ds[n] = arr
        m = self._e_flat_ds.shape[0]
        self._e_flat_ds.resize(m + 1, axis=0)
        self._e_flat_ds[m] = energy_eV
        return n

    def append_flat_index(self, idx):
        n = self._flat_idx_ds.shape[0]
        self._flat_idx_ds.resize(n + 1, axis=0)
        self._flat_idx_ds[n] = int(idx)

    # ── per-step bookkeeping ───────────────────────────────────────────
    def append_meta(self, energy_eV, zp_mm, theta_d, theta_f):
        for ds, val in [(self._e_ds, energy_eV),
                        (self._zp_ds, zp_mm),
                        (self._theta_d_ds, float("nan") if theta_d is None else theta_d),
                        (self._theta_f_ds, float("nan") if theta_f is None else theta_f)]:
            n = ds.shape[0]
            ds.resize(n + 1, axis=0)
            ds[n] = val

    def append_step_readbacks(self, readbacks: dict):
        """Append one row to each /measurement/per_step/<field> dataset.
        Missing fields are stored as NaN.
        """
        for name, _ in self.PER_STEP_FIELDS:
            ds = self._step_ds[name]
            n = ds.shape[0]
            ds.resize(n + 1, axis=0)
            val = readbacks.get(name)
            try:
                ds[n] = float(val) if val is not None else float("nan")
            except (TypeError, ValueError):
                ds[n] = float("nan")

    def set_end_time(self):
        self.f.attrs["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    def flush(self):
        self.f.flush()

    def close(self):
        try:
            self.f.flush()
        finally:
            self.f.close()


# ── scan worker thread ────────────────────────────────────────────────────

class ScanWorker(QThread):
    progress = pyqtSignal(int, int)         # (global step index 1-based, total across all iterations)
    repeat_progress = pyqtSignal(int, int)  # (iteration 1-based, repeat_count)
    log = pyqtSignal(str)
    error = pyqtSignal(str)
    done = pyqtSignal(str)                  # last master file path

    def __init__(self, pvs, scan, params):
        super().__init__()
        self.pvs = pvs                    # dict of PV names
        self.scan = scan                  # dict with positions, energies, etc.
        self.params = params              # dict with ZP, geometry, output
        self._stop = False
        self._pv_cache = {}               # cached epics.PV objects
        self._status = _NoScanStatus()    # real one made in run()

    def stop(self):
        self._stop = True

    # EPICS helpers
    def _pv(self, pvname):
        """Return a connected, cached epics.PV. Fresh connects are slow;
        reusing PV objects makes subsequent .get/.put ~instant."""
        if not pvname:
            return None
        pv = self._pv_cache.get(pvname)
        if pv is None:
            pv = epics.PV(pvname, auto_monitor=True)
            pv.wait_for_connection(timeout=3.0)
            self._pv_cache[pvname] = pv
        return pv

    def _put(self, pv, val, wait=True, timeout=15.0):
        """Write via plain caput. Using cached PVs here can race with the
        auto_monitor subscription and let ca_put_callback (=motor DMOV) fire
        before motion actually completes — caput avoids that."""
        if not pv:
            return
        epics.caput(pv, val, wait=wait, timeout=timeout)

    def _get_float(self, pv, default=None):
        if not pv:
            return default
        try:
            p = self._pv(pv)
            v = p.get(timeout=1.0, use_monitor=True) if p else None
            return default if v is None else float(v)
        except Exception:
            return default

    def _get_str(self, pv, default=None):
        if not pv:
            return default
        try:
            p = self._pv(pv)
            v = p.get(as_string=True, timeout=1.0, use_monitor=True) if p else None
            return default if v is None else str(v)
        except Exception:
            return default

    def _wait_for(self, pvname, predicate, timeout):
        """Event-driven wait: return True once predicate(value) holds.
        Uses PV monitor callbacks instead of caget polling."""
        pv = self._pv(pvname)
        if pv is None:
            return False
        ev = threading.Event()
        hit = [False]

        def _cb(value=None, **_):
            try:
                if predicate(value):
                    hit[0] = True
                    ev.set()
            except Exception:
                pass

        cid = pv.add_callback(_cb)
        try:
            # Fresh CA read (use_monitor=False) — otherwise we may accept a
            # stale cached value from before the most recent put. For an
            # energy step of exactly `tol` this was the reason we'd return
            # immediately and proceed while the mono was still moving.
            v = pv.get(timeout=1.0, use_monitor=False)
            if v is not None and predicate(v):
                return True
            deadline = time.time() + timeout
            while time.time() < deadline:
                if self._stop:
                    return False
                if ev.wait(0.1):
                    return hit[0]
            return False
        finally:
            try:
                pv.remove_callback(cid)
            except Exception:
                pass

    def _rbv(self, motor_pv):
        """Read `.RBV` field of a motor PV, falling back to the plain PV."""
        if not motor_pv:
            return None
        v = self._get_float(f"{motor_pv}.RBV")
        if v is None:
            v = self._get_float(motor_pv)
        return v

    def _collect_instrument_snapshot(self, first_frame_shape):
        """Snapshot all static instrument/geometry info for the master file."""
        pvs = self.pvs
        p = self.params
        s = self.scan

        H, W = first_frame_shape[-2], first_frame_shape[-1]

        # Detector + file plugin + binning/crop (best effort — missing PVs OK)
        cam_prefix = pvs.get("cam_acquire_pv", "").split(":Acquire")[0] or ""

        det = {
            "exposure_time_s": float(s.get("exposure_s", float("nan"))),
            "num_images_per_point": 1,
            "trigger_mode": self._get_str(f"{cam_prefix}:TriggerMode"),
            "manufacturer": self._get_str(f"{cam_prefix}:Manufacturer_RBV"),
            "model": self._get_str(f"{cam_prefix}:Model_RBV"),
            "data_type": self._get_str(f"{cam_prefix}:DataType_RBV"),
            "image_height_px": int(H),
            "image_width_px": int(W),
            "size_x_rbv": self._get_float(f"{cam_prefix}:SizeX_RBV"),
            "size_y_rbv": self._get_float(f"{cam_prefix}:SizeY_RBV"),
            "binx": self._get_float(f"{cam_prefix}:BinX"),
            "biny": self._get_float(f"{cam_prefix}:BinY"),
            "min_x": self._get_float(f"{cam_prefix}:MinX"),
            "min_y": self._get_float(f"{cam_prefix}:MinY"),
            "temperature_c": self._get_float(f"{cam_prefix}:Temperature_RBV"),
            "detector_pv": pvs.get("detector_pv"),
            "cam_prefix": cam_prefix,
        }

        optics_prefix = "32id:TXMOptics"
        zp = {
            "zp_motor_pv": pvs.get("zp_motor_pv"),
            "zp_cal_source": p.get("zp_cal_source"),
            "zp_cal_n_points": len(p.get("zp_cal_points") or []),
            "image_pixel_size_nm": self._get_float(f"{optics_prefix}:ImagePixelSize"),
            "crop_left": self._get_float(f"{optics_prefix}:CropLeft"),
            "crop_right": self._get_float(f"{optics_prefix}:CropRight"),
            "crop_top": self._get_float(f"{optics_prefix}:CropTop"),
            "crop_bottom": self._get_float(f"{optics_prefix}:CropBottom"),
        }

        mono = {
            "energy_pv": pvs.get("energy_pv"),
            "energy_set_pv": pvs.get("energy_set_pv"),
            "energy_rb_pv": pvs.get("energy_rb_pv"),
            "energy_units": pvs.get("energy_units"),
            "energy_tol": float(pvs.get("energy_tol", 0.0)),
            "post_energy_settle_s": float(p.get("post_energy_settle_s", 0.0)),
        }

        sample = {
            "topx_pv": pvs.get("topx_pv"),
            "topz_pv": pvs.get("topz_pv"),
            "rot_pv": pvs.get("rot_pv"),
            "motor_settle_s": float(p.get("motor_settle_s", 0.0)),
            "topx_data_mm": s.get("topx_data_mm"),
            "topz_data_mm": s.get("topz_data_mm"),
            "rot_data_deg": s.get("rot_data_deg"),
            "topx_ref_mm": s.get("topx_ref_mm"),
            "topz_ref_mm": s.get("topz_ref_mm"),
            "rot_ref_deg": s.get("rot_ref_deg"),
            "topx_initial_rbv": self._rbv(pvs.get("topx_pv")),
            "topz_initial_rbv": self._rbv(pvs.get("topz_pv")),
            "rot_initial_rbv": self._rbv(pvs.get("rot_pv")),
        }

        scan_plan = {
            "energy_first_eV": self.scan["energies_eV"][0] if self.scan["energies_eV"] else None,
            "energy_last_eV":  self.scan["energies_eV"][-1] if self.scan["energies_eV"] else None,
            "energy_step_eV":  (self.scan["energies_eV"][1] - self.scan["energies_eV"][0])
                               if len(self.scan["energies_eV"]) > 1 else None,
            "n_energies": len(self.scan["energies_eV"]),
            "scan_start_epoch": time.time(),
        }

        return {
            "detector": det,
            "zone_plate_and_optics": zp,
            "monochromator": mono,
            "sample_stage": sample,
            "scan_plan": scan_plan,
        }

    def _move_motor(self, pv, target, settle):
        if not pv:
            return
        self._put(pv, float(target), wait=True, timeout=60.0)
        if settle > 0:
            time.sleep(settle)

    def _wait_energy_change_done(self, timeout=ENERGY_CHANGE_TIMEOUT_S):
        """Wait for TXMOptics to finish the energy change it runs when
        EnergySet goes to 1 (mono, undulator gap, and — with
        EnergyUseCalibration = Yes — zone plate / Queensgate / detector
        from its calibration files). EnergySet is a busy record that the
        server puts back to 0 when it is done.

        Without this wait, small steps (e.g. 1 eV with a 1 eV readback
        tolerance) pass the readback check immediately and the data image is
        taken while the optics are still moving — dark data frames."""
        pv = self.pvs.get("energy_set_pv")
        if not pv:
            return True
        t0 = time.time()
        # Make sure we see the busy state first, so we don't read a stale 0
        # from before our own put.
        self._wait_for(pv, lambda v: v is not None and int(v) == 1, timeout=2.0)
        done = self._wait_for(pv, lambda v: v is not None and int(v) == 0,
                              timeout=timeout)
        if not done and not self._stop:
            self.log.emit(f"    WARNING: energy change still busy after "
                          f"{time.time() - t0:.0f}s ({pv} = 1) — continuing")
        return done

    def _set_energy(self, e_value):
        units = self.pvs.get("energy_units", "keV")
        e_for_pv = e_value / 1000.0 if units == "keV" else e_value
        # wait=False: this IOC does not fire put-completion on energy_pv, so
        # wait=True would always time out (30 s per step). RBV is the real
        # completion signal.
        self._put(self.pvs["energy_pv"], e_for_pv, wait=False)
        if self.pvs.get("energy_set_pv"):
            # EnergySet is rising-edge triggered: if it's still 1 from the
            # previous step, writing 1 again is a no-op and the mono doesn't
            # move. Force 0 first to guarantee a clean 0→1 edge.
            self._put(self.pvs["energy_set_pv"], 0, wait=False)
            self._put(self.pvs["energy_set_pv"], 1, wait=False)
            self._wait_energy_change_done()
        rb_pv = self.pvs.get("energy_rb_pv")
        if rb_pv:
            tol = float(self.pvs.get("energy_tol", 0.001))
            t_wait = time.time()
            matched = self._wait_for(
                rb_pv,
                lambda v: v is not None and abs(float(v) - e_for_pv) <= tol,
                timeout=30.0,
            )
            if not matched and not self._stop:
                final = self._get_float(rb_pv)
                waited = time.time() - t_wait
                self.log.emit(
                    f"    energy wait timed out after {waited:.1f}s: "
                    f"target={e_for_pv:g} RBV={final!r} tol={tol:g} "
                    f"(Δ={abs(float(final) - e_for_pv):g} if readable). "
                    f"Raise 'energy_tol' in the PVs tab if the mono settles "
                    f"slightly off-target."
                )
        time.sleep(float(self.params.get("post_energy_settle_s", 2.0)))

    def _wait_mono_reach(self, e_value_eV, timeout=180.0):
        """Drive the mono to `e_value_eV` and *verify* the RBV actually lands
        within tolerance. Raises RuntimeError if the mono doesn't get there.

        Used for the pre-scan warmup — we don't want the scan loop to start
        acquiring while the mono is still traveling, which is what happens
        when `_set_energy`'s internal 30 s wait times out silently."""
        units = self.pvs.get("energy_units", "keV")
        target_pv = e_value_eV / 1000.0 if units == "keV" else e_value_eV
        rb_pv = self.pvs.get("energy_rb_pv")
        tol = float(self.pvs.get("energy_tol", 0.001))

        # Issue the move (non-blocking; this IOC doesn't fire put-completion
        # on energy_pv — RBV is the real completion signal).
        self._put(self.pvs["energy_pv"], target_pv, wait=False)
        if self.pvs.get("energy_set_pv"):
            self._put(self.pvs["energy_set_pv"], 0, wait=False)
            self._put(self.pvs["energy_set_pv"], 1, wait=False)
            self._wait_energy_change_done()

        if not rb_pv:
            time.sleep(float(self.params.get("post_energy_settle_s", 2.0)))
            return

        matched = self._wait_for(
            rb_pv,
            lambda v: v is not None and abs(float(v) - target_pv) <= tol,
            timeout=timeout,
        )
        final = self._get_float(rb_pv)
        if not matched:
            raise RuntimeError(
                f"Mono did not reach {e_value_eV:.2f} eV within {timeout:.0f}s "
                f"(RBV = {final!r}, target = {target_pv:g} {units}, "
                f"tol = {tol:g}). Check the mono, then restart the scan."
            )
        time.sleep(float(self.params.get("post_energy_settle_s", 2.0)))
        self.log.emit(f"    mono RBV = {final:g} {units}")

    def _set_zp_for_energy(self, energy_eV):
        cal = self.params.get("zp_cal_points")
        s = zp_motor_from_cal(energy_eV, cal) if cal else None
        if s is None:
            raise ValueError(
                f"No ZP calibration available at {energy_eV:.2f} eV. "
                f"Populate the table in bl_gui (ZP Energy Calibration) first."
            )
        self._move_motor(self.pvs["zp_motor_pv"], s,
                         self.params.get("motor_settle_s", 0.5))
        return s

    def _run_qgmax(self):
        """Trigger QGMax (running inside pystream) and block until it finishes.

        Two files, no overwriting each other's state:
          ~/.pystream/qgmax_request.json   — written by XANES2D, read by QGMax
          ~/.pystream/qgmax_response.json  — written by QGMax,   read by XANES2D

        QGMax writes an early ack (started_ts = req_ts) when it picks up the
        request, then updates last_completed_ts when the cycle finishes. The
        ack check lets us detect "QGMax isn't listening" in seconds instead
        of the full timeout."""
        timeout = float(self.params.get("qgmax_timeout_s", 300.0))
        ack_timeout = 5.0  # QGMax polls every 500 ms; ack should be fast
        pystream_home = os.path.expanduser("~/.pystream")
        req_path  = os.path.join(pystream_home, "qgmax_request.json")
        resp_path = os.path.join(pystream_home, "qgmax_response.json")
        req_ts = time.time()
        try:
            with open(req_path, "w") as fh:
                json.dump({"ts": req_ts}, fh)
        except Exception as ex:
            self.log.emit(f"QGMax request file write failed: {ex}")
            return
        self.log.emit(f"    QGMax: request written (ts={req_ts:.3f}), waiting…")

        def _read_resp():
            try:
                with open(resp_path) as fh:
                    return json.load(fh)
            except Exception:
                return {}

        t0 = time.time()
        acknowledged = False
        while time.time() - t0 < timeout:
            if self._stop:
                return
            state = _read_resp()
            if float(state.get("last_completed_ts", 0) or 0) >= req_ts:
                self.log.emit(f"    QGMax: DONE ({time.time()-t0:.1f}s)")
                return
            if not acknowledged:
                if float(state.get("started_ts", 0) or 0) >= req_ts:
                    acknowledged = True
                    self.log.emit("    QGMax: ack received, optimizing…")
                elif time.time() - t0 >= ack_timeout:
                    self.log.emit(
                        f"    QGMax: no ack within {ack_timeout:.0f}s — the "
                        f"QGMax dialog in pystream is probably not open, or "
                        f"pystream is running an older build. "
                        f"Skipping optimization for this step."
                    )
                    return
            time.sleep(0.5)
        self.log.emit(f"    QGMax: timed out after {timeout:.0f}s")

    _CAM_RESTORE = ("cam_image_mode_pv", "cam_num_images_pv", "cam_acquire_time_pv")

    def _snapshot_camera(self):
        """Camera settings before the scan (image mode, number of images,
        exposure, acquiring?) so they can be put back at the end."""
        snap = {}
        for key in self._CAM_RESTORE + ("cam_acquire_pv",):
            pv = (self.pvs.get(key) or "").strip()
            if pv:
                v = epics.caget(pv, timeout=2.0, use_monitor=False)
                if v is not None:
                    snap[key] = v
        return snap

    def _restore_camera(self, snap):
        """Put the camera back as it was before the scan: image mode, number
        of images, exposure, and acquisition restarted if it was running.
        Without a snapshot: Continuous mode."""
        try:
            if "cam_image_mode_pv" not in snap:
                snap = dict(snap, cam_image_mode_pv=2)        # Continuous
            for key in self._CAM_RESTORE:
                if key in snap:
                    self._put(self.pvs[key], snap[key], wait=True, timeout=5.0)
            mode = {0: "Single", 1: "Multiple", 2: "Continuous"}.get(
                int(snap["cam_image_mode_pv"]), snap["cam_image_mode_pv"])
            msg = f"Camera restored: {mode} mode"
            if int(snap.get("cam_acquire_pv", 0) or 0):
                self._put(self.pvs["cam_acquire_pv"], 1, wait=False)
                msg += ", acquiring"
            if "cam_acquire_time_pv" in snap:
                msg += f", exposure {float(snap['cam_acquire_time_pv']):g} s"
            self.log.emit(msg)
        except Exception as ex:
            self.log.emit(f"WARNING: could not restore the camera settings: {ex}")

    def _configure_camera_once(self):
        """Set NumImages/ImageMode/AcquireTime a single time at scan start
        instead of on every frame."""
        self._put(self.pvs["cam_num_images_pv"], 1)
        self._put(self.pvs["cam_image_mode_pv"], 0)  # Single
        self._put(self.pvs["cam_acquire_time_pv"], float(self.scan["exposure_s"]))

    def _acquire_one(self):
        # Snapshot the current PVA uniqueId BEFORE triggering, then block until
        # the server publishes a frame with a different uniqueId *and* at least
        # exposure time has passed. The elapsed-floor guarantees we don't grab
        # the stale cached frame on detectors whose uniqueId isn't usable —
        # which was the cause of data_flat == data.
        det = self.pvs["detector_pv"]
        prev_uid = pva_current_unique_id(det)
        self._put(self.pvs["cam_acquire_pv"], 1, wait=False)
        exposure = float(self.scan["exposure_s"])
        img, _ = pva_wait_for_new(
            det, prev_uid,
            timeout=max(5.0, exposure * 3 + 5),
            min_elapsed=exposure + 0.2,
        )
        if img is None and self._stop:
            return None
        if img is None:
            # Last-resort fallback: return current frame even if uid didn't
            # advance, so the scan doesn't hang on a misconfigured detector.
            return pva_get_ndarray(det)
        return img

    def _set_shutter(self, open_state):
        """Best-effort fast-shutter write. Silently no-ops if the PV field is
        blank; logs a warning on caput failure but never aborts the scan."""
        pv = (self.pvs.get("fast_shutter_pv") or "").strip()
        if not pv or not self.params.get("use_fast_shutter", True):
            return
        val = 1 if open_state else 0
        try:
            epics.caput(pv, val, wait=False, timeout=3.0)
            self.log.emit(f"Fast shutter {'OPEN' if open_state else 'CLOSED'} ({pv}={val})")
        except Exception as ex:
            self.log.emit(f"WARNING: shutter write failed ({pv}={val}): {ex}")

    def _b_shutter_closed(self):
        """True/False from the B-shutter status record (1 = closed), None
        if no status PV is configured or it can't be read."""
        st = (self.pvs.get("b_shutter_status_pv") or "").strip()
        if not st:
            return None
        v = epics.caget(st, timeout=2.0, use_monitor=False)
        return None if v is None else bool(int(v))

    def _set_b_shutter(self, open_state, timeout=B_SHUTTER_TIMEOUT_S):
        """Open/close the B-station shutter and wait for its status. A failed
        OPEN raises (images would be dark); a failed close only warns."""
        pv = (self.pvs.get("b_shutter_open_pv" if open_state
                           else "b_shutter_close_pv") or "").strip()
        if not pv or not self.params.get("use_b_shutter", True):
            return
        word = "open" if open_state else "closed"
        if self._b_shutter_closed() is (not open_state):
            self.log.emit(f"B shutter already {word}")
            return
        self.log.emit(f"B shutter {'opening' if open_state else 'closing'} ({pv})")
        epics.caput(pv, 1, wait=False, timeout=3.0)
        if not (self.pvs.get("b_shutter_status_pv") or "").strip():
            time.sleep(3.0)          # no status PV: give it the usual stroke time
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._b_shutter_closed() is (not open_state):
                self.log.emit(f"B shutter {word}")
                return
            if self._stop:
                return
            time.sleep(0.2)
        msg = f"B shutter not {word} after {timeout:.0f}s"
        if open_state:
            raise RuntimeError(msg + " — check the PSS / hutch search")
        self.log.emit("WARNING: " + msg)

    def _wait_until_next_iter(self, deadline):
        """Sleep until `deadline` (wall-clock), in small chunks so Stop is
        responsive. Returns immediately if the deadline is already past
        (interval_s <= 0)."""
        now = time.time()
        if now >= deadline:
            overrun = now - deadline
            if overrun > 0.5:
                self.log.emit(
                    f"WARNING: scan overran the repeat interval by "
                    f"{overrun:.1f}s — starting next iteration immediately."
                )
            return
        remaining = deadline - now
        self.log.emit(f"Waiting {remaining:.1f}s until next iteration…")
        while not self._stop and time.time() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.time())))

    def _make_status(self, repeat_count):
        """ScanStatus for this run. params["scan_status"] = False turns it
        off (a caller that publishes its own record)."""
        if ScanStatus is None or self.params.get("scan_status", True) is False:
            return _NoScanStatus()
        try:
            energies = list(self.scan.get("energies_eV") or [])
            return ScanStatus(
                "XANES 2D",
                total=len(energies) * repeat_count,
                file=self.params.get("master_path"),
                n_energies=len(energies),
                energy_start_eV=energies[0] if energies else None,
                energy_end_eV=energies[-1] if energies else None,
                exposure_s=self.scan.get("exposure_s"),
                ref_every_n=int(self.params.get("ref_every_n", 1) or 1),
                repeat_count=repeat_count,
            )
        except Exception:
            return _NoScanStatus()

    def run(self):
        self._status = _NoScanStatus()
        try:
            cam_before = self._snapshot_camera()
        except Exception as ex:
            cam_before = {}
            self.log.emit(f"WARNING: could not read the camera settings: {ex}")
        try:
            self._run_iterations()
        finally:
            self._restore_camera(cam_before)

    def _run_iterations(self):
        last_path = ""
        try:
            repeat_count = max(1, int(self.params.get("repeat_count", 1) or 1))
            interval_s = float(self.params.get("repeat_interval_s", 0.0) or 0.0)
            self._status = self._make_status(repeat_count)

            save_dir = os.path.dirname(self.params["master_path"])
            base_name = os.path.basename(self.params["master_path"])
            os.makedirs(save_dir, exist_ok=True)

            for iter_idx in range(1, repeat_count + 1):
                if self._stop:
                    self.log.emit("Stopped by user.")
                    break
                master_path = next_indexed_path(save_dir, base_name)
                last_path = master_path
                self.repeat_progress.emit(iter_idx, repeat_count)
                self.log.emit(
                    f"=== Iteration {iter_idx}/{repeat_count} → {master_path} ==="
                )
                # Shutter is opened at the top of _run_one_scan and closed in
                # its finally, so each series is bracketed open-then-close.
                self._run_one_scan(master_path, iter_idx, repeat_count)
                if self._stop or iter_idx == repeat_count:
                    break
                # Interval is a gap: wait `interval_s` after the scan ends
                # before starting the next one. Long waits: close the
                # B-station shutter too (reopened at the next iteration).
                if interval_s >= B_SHUTTER_MIN_WAIT_S:
                    self._set_b_shutter(False)
                deadline = time.time() + interval_s
                self._status.activity(
                    f"waiting {interval_s:.0f} s before iteration "
                    f"{iter_idx + 1}/{repeat_count}")
                self._wait_until_next_iter(deadline)

            if self._stop:
                self._status.aborted(f"stopped by user — last file {last_path}")
            else:
                self._status.finish(f"{repeat_count} iteration(s), last file "
                                    f"{last_path}" if repeat_count > 1
                                    else f"done → {last_path}")
            self.done.emit(last_path)

        except Exception as ex:
            self._status.error(f"Scan error: {ex}")
            self.error.emit(f"Scan error: {ex}")
        except BaseException as ex:      # KeyboardInterrupt in headless use
            self._status.error(f"{type(ex).__name__}: {ex}")
            raise

    def _run_one_scan(self, master_path, iter_idx, total_iters):
        energies_eV = list(self.scan["energies_eV"])
        total = len(energies_eV)
        global_total = total * total_iters
        global_offset = (iter_idx - 1) * total

        scan_meta = {**self.pvs, **self.scan, **self.params,
                     "energies_eV": energies_eV,
                     "iteration": iter_idx,
                     "repeat_count": total_iters,
                     "hdf5_compression": DEFAULTS.get("hdf5_compression", "gzip"),
                     "hdf5_gzip_level": DEFAULTS.get("hdf5_gzip_level", 3)}
        master = MasterH5(master_path, scan_meta)
        self._status.info(file=master_path, iteration=iter_idx)

        try:
            self.log.emit(f"Master file: {master_path}")
            self.log.emit(f"Scanning {total} energies "
                          f"({energies_eV[0]:.2f} → {energies_eV[-1]:.2f} eV)")
            cal = self.params.get("zp_cal_points")
            if cal and len(cal) >= 2:
                self.log.emit(f"ZP calibration: {len(cal)} points from bl_gui")
            else:
                raise RuntimeError(
                    "No ZP calibration from bl_gui. Open bl_gui → ZP Energy "
                    "Calibration and add ≥2 points before running a scan.")
            qg_every = int(self.params.get("qgmax_every_n", 0) or 0)
            if qg_every > 0:
                self.log.emit(f"QGMax: will trigger every {qg_every} point(s); "
                              f"open the QGMax dialog in pystream now.")
            else:
                self.log.emit("QGMax: disabled (Run every N = 0)")

            self._configure_camera_once()

            # Make sure the B-station and fast shutters are open before we
            # start acquiring — they may be closed from the previous
            # iteration's wait or a previous run.
            self._set_b_shutter(True)
            self._set_shutter(True)

            # Warmup: move the mono to the starting energy before the timed
            # loop. First real move of the session can be slow (hardware
            # cold-start), so give it a generous deadline and halt the scan
            # if the mono can't actually reach the starting energy.
            if energies_eV:
                start_e = energies_eV[0]
                self.log.emit(f"Warming mono to {start_e:.2f} eV…")
                self._status.activity(f"moving mono to start energy "
                                      f"{start_e:.2f} eV")
                t_warm = time.time()
                self._wait_mono_reach(start_e, timeout=180.0)
                self.log.emit(f"Warmup done in {time.time() - t_warm:.1f}s")

            instrument_snapshot_written = False

            # A REF rotation with a blank DATA rotation used to leave the
            # sample at the REF angle for every data image after the first
            # (nothing turned it back). Blank DATA rotation now means "the
            # angle the scan started at".
            if (self.scan.get("rot_ref_deg") is not None
                    and self.scan.get("rot_data_deg") is None):
                start_rot = self._rbv(self.pvs.get("rot_pv"))
                if start_rot is not None:
                    self.scan["rot_data_deg"] = float(start_rot)
                    self.log.emit(f"DATA rotation blank, REF rotation "
                                  f"{self.scan['rot_ref_deg']:g}° — data images at "
                                  f"the start angle {start_rot:.3f}°")
            ref_every = max(1, int(self.params.get("ref_every_n", 1) or 1))
            last_flat_idx = -1
            if ref_every > 1:
                n_refs = len({j for j in range(1, total + 1)
                              if (j - 1) % ref_every == 0 or j == total})
                self.log.emit(f"Reference every {ref_every} energies "
                              f"(+ the last): {n_refs} of {total}")
            for i, e_eV in enumerate(energies_eV, start=1):
                if self._stop:
                    self.log.emit("Stopped by user.")
                    break

                t0 = time.time()
                self.log.emit(f"[{i}/{total}] E = {e_eV:.2f} eV")
                iter_txt = (f", iteration {iter_idx}/{total_iters}"
                            if total_iters > 1 else "")
                self._status.step(global_offset + i - 1, global_total,
                                  f"{e_eV / 1000.0:.4f} keV ({i}/{total}"
                                  f"{iter_txt})")

                tE = time.time()
                self._set_energy(e_eV)
                if self._stop:
                    break
                energy_rbv = self._get_float(self.pvs.get("energy_rb_pv"))
                if energy_rbv is not None and self.pvs.get("energy_units") == "keV":
                    energy_rbv *= 1000.0  # store readback in eV
                t_energy = time.time() - tE

                tZ = time.time()
                zp = self._set_zp_for_energy(e_eV)
                zp_rbv = self._rbv(self.pvs.get("zp_motor_pv")) or zp
                t_zp = time.time() - tZ

                # DATA
                tM = time.time()
                if self.scan.get("rot_data_deg") is not None:
                    self._move_motor(self.pvs["rot_pv"],
                                     self.scan["rot_data_deg"],
                                     self.params["motor_settle_s"])
                self._move_motor(self.pvs["topx_pv"], self.scan["topx_data_mm"],
                                 self.params["motor_settle_s"])
                self._move_motor(self.pvs["topz_pv"], self.scan["topz_data_mm"],
                                 self.params["motor_settle_s"])
                if self._stop:
                    break

                data_topx_rbv = self._rbv(self.pvs.get("topx_pv"))
                data_topz_rbv = self._rbv(self.pvs.get("topz_pv"))
                data_rot_rbv = self._rbv(self.pvs.get("rot_pv"))
                t_move_data = time.time() - tM

                tA = time.time()
                data_img = self._acquire_one()
                if data_img is None:
                    break
                t_acq_data = time.time() - tA

                tS = time.time()
                master.append_data(data_img)
                t_save_data = time.time() - tS

                if not instrument_snapshot_written:
                    snap = self._collect_instrument_snapshot(data_img.shape)
                    master.write_instrument_snapshot(snap)
                    instrument_snapshot_written = True

                # REF / FLAT — on the first energy, every ref_every-th one
                # after it, and always on the last, so both ends of the
                # range have their own reference.
                take_ref = ((i - 1) % ref_every == 0) or (i == total)
                ref_topx_rbv = ref_topz_rbv = ref_rot_rbv = None
                t_move_ref = t_acq_flat = 0.0
                tM2 = time.time()
                if take_ref:
                    self._move_motor(self.pvs["topx_pv"], self.scan["topx_ref_mm"],
                                     self.params["motor_settle_s"])
                    self._move_motor(self.pvs["topz_pv"], self.scan["topz_ref_mm"],
                                     self.params["motor_settle_s"])
                    if self.scan.get("rot_ref_deg") is not None:
                        self._move_motor(self.pvs["rot_pv"],
                                         self.scan["rot_ref_deg"],
                                         self.params["motor_settle_s"])
                    if self._stop:
                        break

                    ref_topx_rbv = self._rbv(self.pvs.get("topx_pv"))
                    ref_topz_rbv = self._rbv(self.pvs.get("topz_pv"))
                    ref_rot_rbv = self._rbv(self.pvs.get("rot_pv"))
                    t_move_ref = time.time() - tM2

                    tA2 = time.time()
                    flat_img = self._acquire_one()
                    if flat_img is None:
                        break
                    t_acq_flat = time.time() - tA2

                tS2 = time.time()
                if take_ref:
                    last_flat_idx = master.append_flat(flat_img, e_eV)
                master.append_flat_index(last_flat_idx)
                master.append_meta(
                    e_eV, zp,
                    self.scan.get("rot_data_deg"),
                    self.scan.get("rot_ref_deg"),
                )
                master.append_step_readbacks({
                    "timestamp_epoch": time.time(),
                    "energy_rbv": energy_rbv,
                    "zp_rbv": zp_rbv,
                    "topx_data_rbv": data_topx_rbv,
                    "topz_data_rbv": data_topz_rbv,
                    "rot_data_rbv": data_rot_rbv,
                    "topx_ref_rbv": ref_topx_rbv,
                    "topz_ref_rbv": ref_topz_rbv,
                    "rot_ref_rbv": ref_rot_rbv,
                    "step_time_s": time.time() - t0,
                })
                master.flush()
                t_save_flat = time.time() - tS2

                # Return to data rotation for next step if we rotated for ref
                if (take_ref and self.scan.get("rot_ref_deg") is not None
                        and self.scan.get("rot_data_deg") is not None):
                    self._move_motor(self.pvs["rot_pv"],
                                     self.scan["rot_data_deg"],
                                     self.params["motor_settle_s"])

                self.progress.emit(global_offset + i, global_total)
                self._status.step(global_offset + i, global_total,
                                  f"{e_eV / 1000.0:.4f} keV done ({i}/{total}"
                                  f"{iter_txt})")
                step_total = time.time() - t0
                self.log.emit(
                    f"    step {step_total:.2f}s  "
                    f"[E {t_energy:.2f} | ZP {t_zp:.2f} | "
                    f"mv {t_move_data:.2f}/{t_move_ref:.2f} | "
                    f"acq {t_acq_data:.2f}/{t_acq_flat:.2f} | "
                    f"save {t_save_data:.2f}/{t_save_flat:.2f}]"
                )

                # QGMax optimization every N points (skip on the last step —
                # pointless to optimize after the scan is done).
                every = int(self.params.get("qgmax_every_n", 0) or 0)
                if every > 0 and i % every == 0 and i < total:
                    self.log.emit(f"    QGMax trigger: step {i} (every {every})")
                    self._status.activity(f"QGMax optimisation after "
                                          f"energy {i}/{total}")
                    self._run_qgmax()
                elif every > 0:
                    # Help diagnose "no trigger" complaints.
                    next_trigger = ((i // every) + 1) * every
                    if next_trigger <= total:
                        self.log.emit(f"    (next QGMax at step {next_trigger})")

            master.set_end_time()
        finally:
            master.close()
            # Close the fast shutter at the end of this scan series.
            # run() will reopen it at the start of the next iteration.
            self._set_shutter(False)


# ── GUI ──────────────────────────────────────────────────────────────────

class Xanes2DGui(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("XANES 2D / ZP focus calibration")
        self.resize(1500, 1100)

        self.settings_file = os.path.expanduser("~/.xanes_gui_2d_settings.json")
        self._worker = None

        self._apply_dark_theme()

        main = QWidget()
        self.setCentralWidget(main)
        lay = QVBoxLayout(main)
        lay.setContentsMargins(0, 0, 0, 0)

        self.tabs = QTabWidget()
        lay.addWidget(self.tabs)

        self._build_scan_tab()
        self._build_pv_tab()

        self._load_settings()

        # Pull ZP params from the TXM Optics Calculator's config file.
        self._refresh_bl_gui_cal_status()

        # Pick up shared calibration curve directory from the 1-D GUI.
        self._refresh_shared_curve_settings()

        # Save the settings by themselves, 1 s after the last edit. DataMap
        # and 2D Time Series (pystream) read this file, so it must always
        # hold what this window shows — not what was last saved by hand.
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(1000)
        self._autosave_timer.timeout.connect(lambda: self._save_settings(quiet=True))
        for edit in self.tabs.findChildren(QLineEdit):
            edit.textChanged.connect(self._autosave_timer.start)
        for box in self.tabs.findChildren(QCheckBox):
            box.toggled.connect(self._autosave_timer.start)

        self.log("XANES 2D GUI ready.")

    # ── visuals ────────────────────────────────────────────────────────
    def _apply_dark_theme(self):
        pal = QPalette()
        pal.setColor(QPalette.Window, QColor(43, 43, 43))
        pal.setColor(QPalette.WindowText, Qt.white)
        pal.setColor(QPalette.Base, QColor(30, 30, 30))
        pal.setColor(QPalette.AlternateBase, QColor(43, 43, 43))
        pal.setColor(QPalette.ToolTipBase, Qt.white)
        pal.setColor(QPalette.ToolTipText, Qt.white)
        pal.setColor(QPalette.Text, Qt.white)
        pal.setColor(QPalette.Button, QColor(43, 43, 43))
        pal.setColor(QPalette.ButtonText, Qt.white)
        pal.setColor(QPalette.BrightText, Qt.red)
        pal.setColor(QPalette.Highlight, QColor(42, 130, 218))
        pal.setColor(QPalette.HighlightedText, Qt.black)
        self.setPalette(pal)

    # ── scan tab ───────────────────────────────────────────────────────
    def _build_scan_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)

        # scan-config side panel
        side = QWidget()
        sl = QVBoxLayout(side)
        sl.setContentsMargins(10, 10, 10, 10)

        # Energy range
        energy_box = QGroupBox("Energy range (eV)")
        elay = QVBoxLayout()
        mrow = QHBoxLayout()
        self.method_manual = QRadioButton("Manual (Start/End/Step)")
        self.method_custom = QRadioButton("Custom energy array")
        self.method_manual.setChecked(True)
        mrow.addWidget(self.method_manual)
        mrow.addWidget(self.method_custom)
        mrow.addStretch()
        elay.addLayout(mrow)
        self._custom_energies_eV = None
        self.manual_frame = QWidget()
        row = QHBoxLayout(self.manual_frame)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("Start:"))
        self.e_start = QLineEdit("8000")
        row.addWidget(self.e_start)
        row.addWidget(QLabel("End:"))
        self.e_end = QLineEdit("8100")
        row.addWidget(self.e_end)
        row.addWidget(QLabel("Step:"))
        self.e_step = QLineEdit("10")
        row.addWidget(self.e_step)
        elay.addWidget(self.manual_frame)
        self.custom_frame = QWidget()
        crow = QHBoxLayout(self.custom_frame)
        crow.setContentsMargins(0, 0, 0, 0)
        self.btn_load_custom = QPushButton("Load from CSV/TXT")
        self.btn_load_custom.setToolTip(
            "One energy per row (first column used). Values < 100 are "
            "taken as keV, otherwise eV.")
        self.btn_load_custom.clicked.connect(self._load_custom_energies)
        crow.addWidget(self.btn_load_custom)
        self.btn_edit_table = QPushButton("Edit Table")
        self.btn_edit_table.clicked.connect(self._edit_energy_table)
        crow.addWidget(self.btn_edit_table)
        crow.addStretch()
        self.custom_frame.hide()
        elay.addWidget(self.custom_frame)
        self.method_manual.toggled.connect(self._on_energy_method_change)
        self.energy_info = QLabel("")
        self.energy_info.setStyleSheet("color: cyan;")
        elay.addWidget(self.energy_info)
        for w_edit in (self.e_start, self.e_end, self.e_step):
            w_edit.textChanged.connect(self._update_energy_info)
        energy_box.setLayout(elay)
        sl.addWidget(energy_box)
        self._update_energy_info()

        # Edge / XANES element — reads the same calibration-curve dir as the
        # 1-D xanes GUI so both tools share the same catalogue.
        edge_box = QGroupBox("Edge (K-edges 6–16 keV)")
        edl = QVBoxLayout()
        hpicker = QHBoxLayout()
        hpicker.addWidget(QLabel("Element:"))
        self.edge_combo = QComboBox()
        for el, E in K_EDGES_6_16_KEV:
            self.edge_combo.addItem(f"{el}   {E:.3f} keV", userData=(el, E))
        hpicker.addWidget(self.edge_combo)
        hpicker.addWidget(QLabel("± window (eV):"))
        self.edge_window = QLineEdit("100")
        self.edge_window.setMaximumWidth(80)
        hpicker.addWidget(self.edge_window)
        hpicker.addWidget(QLabel("Step (eV):"))
        self.edge_step = QLineEdit("2")
        self.edge_step.setMaximumWidth(60)
        hpicker.addWidget(self.edge_step)
        edl.addLayout(hpicker)

        btnrow = QHBoxLayout()
        self.btn_apply_edge = QPushButton("Apply to scan range")
        self.btn_apply_edge.clicked.connect(self._apply_edge_to_range)
        btnrow.addWidget(self.btn_apply_edge)
        self.btn_load_curve = QPushButton("Load calibrated curve")
        self.btn_load_curve.clicked.connect(self._load_calibrated_curve_for_element)
        btnrow.addWidget(self.btn_load_curve)
        edl.addLayout(btnrow)

        self.curve_dir_label = QLabel("curve dir: (shared from 1-D GUI)")
        self.curve_dir_label.setStyleSheet("color: #9ecae1; font-size: 9pt;")
        self.curve_dir_label.setWordWrap(True)
        edl.addWidget(self.curve_dir_label)

        edge_box.setLayout(edl)
        sl.addWidget(edge_box)

        # ZP calibration — consumed from bl_gui's table (no UI here).
        zp_box = QGroupBox("Zone-plate calibration")
        zl = QVBoxLayout()
        msg = QLabel(
            f"ZP motor position is interpolated from bl_gui's ZP Energy "
            f"Calibration table.\nFile: {BL_GUI_CAL_FILE}"
        )
        msg.setStyleSheet("color: #9ecae1; font-size: 9pt;")
        msg.setWordWrap(True)
        zl.addWidget(msg)
        self.zp_cal_status = QLabel("")
        self.zp_cal_status.setStyleSheet("color: #888; font-size: 9pt;")
        self.zp_cal_status.setWordWrap(True)
        zl.addWidget(self.zp_cal_status)
        btn_refresh = QPushButton("Refresh bl_gui calibration")
        btn_refresh.clicked.connect(self._refresh_bl_gui_cal_status)
        zl.addWidget(btn_refresh)
        zp_box.setLayout(zl)
        sl.addWidget(zp_box)

        # Sample positions
        pos_box = QGroupBox("Sample positions (mm, deg)")
        pl = QVBoxLayout()
        h1 = QHBoxLayout()
        h1.addWidget(QLabel("DATA topx:"))
        self.topx_data = QLineEdit("0.0")
        h1.addWidget(self.topx_data)
        h1.addWidget(QLabel("topz:"))
        self.topz_data = QLineEdit("0.0")
        h1.addWidget(self.topz_data)
        h1.addWidget(QLabel("rot:"))
        self.rot_data = QLineEdit("")
        self.rot_data.setPlaceholderText("blank = leave rot")
        h1.addWidget(self.rot_data)
        pl.addLayout(h1)
        h2 = QHBoxLayout()
        h2.addWidget(QLabel("REF  topx:"))
        self.topx_ref = QLineEdit("2.0")
        h2.addWidget(self.topx_ref)
        h2.addWidget(QLabel("topz:"))
        self.topz_ref = QLineEdit("0.0")
        h2.addWidget(self.topz_ref)
        h2.addWidget(QLabel("rot:"))
        self.rot_ref = QLineEdit("")
        self.rot_ref.setPlaceholderText("blank = leave rot")
        h2.addWidget(self.rot_ref)
        pl.addLayout(h2)
        pos_box.setLayout(pl)
        sl.addWidget(pos_box)

        # Acquisition
        acq_box = QGroupBox("Acquisition")
        al = QVBoxLayout()
        h = QHBoxLayout()
        h.addWidget(QLabel("Exposure (s):"))
        self.exposure = QLineEdit("1.0")
        h.addWidget(self.exposure)
        h.addWidget(QLabel("Motor settle (s):"))
        self.motor_settle = QLineEdit(str(DEFAULTS["motor_settle_s"]))
        h.addWidget(self.motor_settle)
        h.addWidget(QLabel("Post-E settle (s):"))
        self.post_energy_settle = QLineEdit(str(DEFAULTS["post_energy_settle_s"]))
        h.addWidget(self.post_energy_settle)
        al.addLayout(h)
        h2 = QHBoxLayout()
        h2.addWidget(QLabel("Reference every"))
        self.ref_every = QLineEdit("1")
        self.ref_every.setFixedWidth(50)
        self.ref_every.setToolTip(
            "Take the reference (flat) image only every N energies instead of at "
            "every one. The first and the last energy always get one; the other "
            "energies use the most recent reference (see /exchange/flat_index).")
        h2.addWidget(self.ref_every)
        h2.addWidget(QLabel("energies (1 = every energy; first and last always)"))
        h2.addStretch()
        al.addLayout(h2)
        acq_box.setLayout(al)
        sl.addWidget(acq_box)

        # Repeat scan — run the same full scan N times every X minutes
        rep_box = QGroupBox("Repeat scan")
        rl = QVBoxLayout()
        rrow = QHBoxLayout()
        rrow.addWidget(QLabel("Number of repeats:"))
        self.repeats = QLineEdit("1")
        self.repeats.setFixedWidth(60)
        rrow.addWidget(self.repeats)
        rrow.addWidget(QLabel("Interval (min):"))
        self.repeat_interval_min = QLineEdit("0")
        self.repeat_interval_min.setFixedWidth(60)
        rrow.addWidget(self.repeat_interval_min)
        rrow.addStretch()
        rl.addLayout(rrow)
        self.repeat_info = QLabel("")
        self.repeat_info.setStyleSheet("color: cyan;")
        rl.addWidget(self.repeat_info)
        self.repeat_status = QLabel("")
        self.repeat_status.setStyleSheet("color: #9ecae1; font-size: 9pt;")
        rl.addWidget(self.repeat_status)
        for w_edit in (self.repeats, self.repeat_interval_min):
            w_edit.textChanged.connect(self._update_repeat_info)
        srow = QHBoxLayout()
        self.use_fast_shutter = QCheckBox("Use fast shutter")
        self.use_fast_shutter.setToolTip(
            "Open the fast shutter at the start of each scan and close it at "
            "the end. Untick to leave it untouched.")
        self.use_b_shutter = QCheckBox("Close B-station shutter between repeats")
        self.use_b_shutter.setToolTip(
            "For waits of 60 s or more, close the B-station shutter and open it "
            "(checking its status) before the next repeat. Untick to leave it "
            "untouched.")
        for cb in (self.use_fast_shutter, self.use_b_shutter):
            cb.setChecked(True)
            srow.addWidget(cb)
        srow.addStretch()
        rl.addLayout(srow)
        rep_box.setLayout(rl)
        sl.addWidget(rep_box)
        self._update_repeat_info()

        # QGMax trigger (use QGMax's own settings inside pystream)
        qg_box = QGroupBox("QGMax optimization")
        qgl = QHBoxLayout()
        qgl.addWidget(QLabel("Run every"))
        self.qgmax_every = QLineEdit("0")
        self.qgmax_every.setFixedWidth(50)
        qgl.addWidget(self.qgmax_every)
        qgl.addWidget(QLabel("points (0 = off)"))
        qgl.addStretch()
        qgl.addWidget(QLabel("Status PV:"))
        self.qgmax_pv = QLineEdit("32id:pystream:qgmax")
        qgl.addWidget(self.qgmax_pv)
        qgl.addWidget(QLabel("Timeout (s):"))
        self.qgmax_timeout = QLineEdit("300")
        self.qgmax_timeout.setFixedWidth(60)
        qgl.addWidget(self.qgmax_timeout)
        qg_box.setLayout(qgl)
        sl.addWidget(qg_box)

        # Output
        out_box = QGroupBox("Output master HDF5")
        ol = QVBoxLayout()
        hrow = QHBoxLayout()
        self.save_dir = QLineEdit(DEFAULTS["save_dir"])
        hrow.addWidget(self.save_dir)
        btn_browse = QPushButton("Browse…")
        btn_browse.clicked.connect(self._browse_save_dir)
        hrow.addWidget(btn_browse)
        ol.addLayout(hrow)
        hrow2 = QHBoxLayout()
        hrow2.addWidget(QLabel("File name:"))
        self.master_name = QLineEdit(DEFAULTS["master_h5_name"])
        hrow2.addWidget(self.master_name)
        ol.addLayout(hrow2)
        out_box.setLayout(ol)
        sl.addWidget(out_box)

        sl.addStretch()
        lay.addWidget(side, stretch=1)

        # Progress + buttons
        self.progress = QProgressBar()
        lay.addWidget(self.progress)

        btnrow = QHBoxLayout()
        self.btn_dry = QPushButton("Dry Run (plan)")
        self.btn_dry.setStyleSheet(
            "background-color: #6a6a6a; color: white; font-weight: bold; min-height: 40px;")
        self.btn_dry.clicked.connect(self._on_dry_run)
        btnrow.addWidget(self.btn_dry)

        self.btn_start = QPushButton("Start 2D scan")
        self.btn_start.setStyleSheet(
            "background-color: #32CD32; color: black; font-weight: bold; min-height: 40px;")
        self.btn_start.clicked.connect(self._on_start)
        btnrow.addWidget(self.btn_start)

        self.btn_stop = QPushButton("Stop")
        self.btn_stop.setStyleSheet(
            "background-color: #FF3B30; color: white; font-weight: bold; min-height: 40px;")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._on_stop)
        btnrow.addWidget(self.btn_stop)

        lay.addLayout(btnrow)

        # Terminal
        trow = QHBoxLayout()
        trow.addWidget(QLabel("Terminal:"))
        trow.addStretch()
        btn_clear = QPushButton("Clear")
        btn_clear.setMaximumWidth(80)
        btn_clear.clicked.connect(lambda: self.log_text.clear())
        trow.addWidget(btn_clear)
        lay.addLayout(trow)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumHeight(220)
        self.log_text.setStyleSheet("""
            QTextEdit {
                background-color: #000000; color: #00ff00;
                font-family: 'Courier New', monospace; font-size: 10pt; padding: 5px;
            }
        """)
        lay.addWidget(self.log_text)

        self.tabs.addTab(w, "2D scan")

    # ── PV tab ─────────────────────────────────────────────────────────
    def _build_pv_tab(self):
        w = QWidget()
        outer = QVBoxLayout(w)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)

        self.pv_edits = {}
        pv_group = QGroupBox("EPICS / PVA configuration")
        gl = QVBoxLayout()
        for key, default in [
            ("detector_pv",         "Detector PVA PV"),
            ("cam_acquire_pv",      "cam:Acquire"),
            ("cam_acquire_rbv_pv",  "cam:Acquire_RBV"),
            ("cam_acquire_time_pv", "cam:AcquireTime"),
            ("cam_image_mode_pv",   "cam:ImageMode"),
            ("cam_num_images_pv",   "cam:NumImages"),
            ("energy_pv",           "Energy setpoint"),
            ("energy_set_pv",       "EnergySet button"),
            ("energy_rb_pv",        "Energy readback"),
            ("energy_units",        "Energy units (keV/eV)"),
            ("energy_tol",          "Energy readback tolerance"),
            ("zp_motor_pv",         "ZP motor (along beam)"),
            ("topx_pv",             "Sample topx motor"),
            ("topz_pv",             "Sample topz motor"),
            ("rot_pv",              "Sample rotation motor"),
            ("fast_shutter_pv",     "Fast shutter (0=close, 1=open; blank=disable)"),
            ("b_shutter_open_pv",   "B shutter open PV (blank=disable)"),
            ("b_shutter_close_pv",  "B shutter close PV"),
            ("b_shutter_status_pv", "B shutter status (1=closed)"),
        ]:
            row = QHBoxLayout()
            lbl = QLabel(default + ":")
            lbl.setMinimumWidth(220)
            row.addWidget(lbl)
            le = QLineEdit(str(DEFAULTS[key]))
            row.addWidget(le)
            gl.addLayout(row)
            self.pv_edits[key] = le
        pv_group.setLayout(gl)
        layout.addWidget(pv_group)

        # Save/Load buttons
        btnrow = QHBoxLayout()
        b_save = QPushButton("Save settings")
        b_save.clicked.connect(self._save_settings_clicked)
        btnrow.addWidget(b_save)
        b_reload = QPushButton("Reload defaults")
        b_reload.clicked.connect(self._reload_defaults)
        btnrow.addWidget(b_reload)
        btnrow.addStretch()
        layout.addLayout(btnrow)
        layout.addStretch()

        scroll.setWidget(content)
        outer.addWidget(scroll)
        self.tabs.addTab(w, "PVs")

    # ── helpers ────────────────────────────────────────────────────────
    def log(self, msg):
        t = time.strftime("%H:%M:%S")
        self.log_text.append(f"[{t}] {msg}")

    def _browse_save_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Select output folder",
                                             self.save_dir.text() or os.path.expanduser("~"))
        if d:
            self.save_dir.setText(d)

    def _on_energy_method_change(self):
        custom = self.method_custom.isChecked()
        self.manual_frame.setVisible(not custom)
        self.custom_frame.setVisible(custom)
        self._update_energy_info()

    @staticmethod
    def _to_eV(values):
        """Energies in eV; a table whose values are all < 100 is keV."""
        arr = np.asarray(values, dtype=float).flatten()
        if arr.size and np.all(np.abs(arr) < 100):
            arr = arr * 1000.0
        return arr

    def _set_custom_energies(self, values):
        arr = self._to_eV(values)
        if arr.size == 0:
            raise ValueError("No energy values found")
        if not np.all(np.isfinite(arr)) or np.any(arr <= 0):
            raise ValueError("Energies must be finite and > 0")
        self._custom_energies_eV = [round(float(x), 4) for x in arr]
        self._update_energy_info()

    def _load_custom_energies(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select energy file (one value per line)", "",
            "Text files (*.txt *.csv *.dat);;All files (*.*)")
        if not path:
            return
        try:
            data = np.loadtxt(path, delimiter=",") if path.lower().endswith(".csv") \
                else np.loadtxt(path)
            data = np.atleast_1d(data)
            if data.ndim == 2:
                data = data[:, 0]
            self._set_custom_energies(data)
            self.log(f"Loaded {len(self._custom_energies_eV)} custom energy "
                     f"points from {os.path.basename(path)}")
        except Exception as ex:
            QMessageBox.critical(self, "Load error",
                                 f"Failed to load energy file:\n{ex}")
            self.log(f"Error loading custom energies: {ex}")

    def _edit_energy_table(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Edit Energy Table")
        dialog.resize(400, 500)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(
            "Enter energy values (one per line, in eV; "
            "values < 100 are taken as keV):"))
        text_edit = QTextEdit()
        if self._custom_energies_eV:
            text_edit.setPlainText(
                "\n".join(f"{e:.4f}" for e in self._custom_energies_eV))
        layout.addWidget(text_edit)
        btns = QHBoxLayout()
        save_btn = QPushButton("Save")
        cancel_btn = QPushButton("Cancel")

        def save_and_close():
            try:
                vals = []
                for i, line in enumerate(
                        text_edit.toPlainText().splitlines(), 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        vals.append(float(line))
                    except ValueError:
                        raise ValueError(
                            f"Line {i}: '{line}' is not a valid number")
                self._set_custom_energies(vals)
                self.log(f"Set {len(self._custom_energies_eV)} custom energy points")
                dialog.accept()
            except Exception as ex:
                QMessageBox.critical(dialog, "Parse error", str(ex))

        save_btn.clicked.connect(save_and_close)
        cancel_btn.clicked.connect(dialog.reject)
        btns.addWidget(save_btn)
        btns.addWidget(cancel_btn)
        layout.addLayout(btns)
        dialog.exec_()

    def _energies_eV(self):
        if self.method_custom.isChecked():
            return list(self._custom_energies_eV or [])
        try:
            s = float(self.e_start.text())
            e = float(self.e_end.text())
            d = float(self.e_step.text())
        except ValueError:
            return []
        if d <= 0:
            return []
        out = []
        x = s
        while x <= e + 1e-6:
            out.append(round(x, 4))
            x += d
        return out

    def _update_energy_info(self):
        energies = self._energies_eV()
        if not energies:
            self.energy_info.setText(
                "No custom energies loaded" if self.method_custom.isChecked()
                else "—")
            return
        self.energy_info.setText(
            f"{len(energies)} points, {energies[0]:.2f} → {energies[-1]:.2f} eV")

    def _repeat_params(self):
        try:
            n = max(1, int(float(self.repeats.text() or "1")))
        except ValueError:
            n = 1
        try:
            mins = max(0.0, float(self.repeat_interval_min.text() or "0"))
        except ValueError:
            mins = 0.0
        return n, mins

    def _update_repeat_info(self):
        n, mins = self._repeat_params()
        if n <= 1:
            self.repeat_info.setText("single scan")
        else:
            total_min = (n - 1) * mins
            self.repeat_info.setText(
                f"{n} repeats every {mins:g} min → first→last start ≈ {total_min:g} min"
            )

    def _read_opt_float(self, edit, fallback=None):
        t = edit.text().strip()
        if t == "":
            return fallback
        try:
            return float(t)
        except ValueError:
            return fallback

    def _gather_config(self):
        pvs = {k: self.pv_edits[k].text().strip() for k in self.pv_edits}
        pvs["energy_tol"] = float(pvs.get("energy_tol") or DEFAULTS["energy_tol"])
        scan = {
            "energies_eV": self._energies_eV(),
            "exposure_s": float(self.exposure.text()),
            "topx_data_mm": float(self.topx_data.text()),
            "topz_data_mm": float(self.topz_data.text()),
            "rot_data_deg": self._read_opt_float(self.rot_data, None),
            "topx_ref_mm": float(self.topx_ref.text()),
            "topz_ref_mm": float(self.topz_ref.text()),
            "rot_ref_deg": self._read_opt_float(self.rot_ref, None),
        }
        rep_n, rep_mins = self._repeat_params()
        params = {
            "zp_cal_points":  load_bl_gui_zp_cal_points(),
            "zp_cal_source":  BL_GUI_CAL_FILE,
            "motor_settle_s": float(self.motor_settle.text()),
            "post_energy_settle_s": float(self.post_energy_settle.text()),
            "ref_every_n": max(1, int(float(self.ref_every.text() or "1"))),
            "master_path": os.path.join(self.save_dir.text().strip(),
                                        self.master_name.text().strip()),
            "qgmax_every_n": int(self._read_opt_float(self.qgmax_every, 0) or 0),
            "use_fast_shutter": self.use_fast_shutter.isChecked(),
            "use_b_shutter":    self.use_b_shutter.isChecked(),
            "qgmax_pv": self.qgmax_pv.text().strip(),
            "qgmax_timeout_s": float(self._read_opt_float(self.qgmax_timeout, 300.0) or 300.0),
            "repeat_count": rep_n,
            "repeat_interval_s": rep_mins * 60.0,
        }
        return pvs, scan, params

    # ── dry run ────────────────────────────────────────────────────────
    def _on_dry_run(self):
        try:
            pvs, scan, params = self._gather_config()
        except ValueError as ex:
            QMessageBox.warning(self, "Input error", f"Invalid field: {ex}")
            return

        energies = scan["energies_eV"]
        if not energies:
            self.log("No energies to scan.")
            return
        self.log("---- DRY RUN ----")
        save_dir = os.path.dirname(params["master_path"]) or "."
        base = os.path.basename(params["master_path"])
        first_path = next_indexed_path(save_dir, base)
        self.log(f"Master file (first iteration): {first_path}")
        rep_n = int(params.get("repeat_count", 1) or 1)
        rep_s = float(params.get("repeat_interval_s", 0.0) or 0.0)
        if rep_n > 1:
            total_min = (rep_n - 1) * rep_s / 60.0
            self.log(
                f"Will run {rep_n} iterations every {rep_s / 60.0:g} min "
                f"(first→last start ≈ {total_min:g} min). "
                f"Files auto-numbered _NNN."
            )
        self.log(f"{len(energies)} energies, "
                 f"{energies[0]:.2f} → {energies[-1]:.2f} eV "
                 f"(first step {scan['energies_eV'][1] - scan['energies_eV'][0] if len(energies) > 1 else 0:.2f} eV)")
        k = params.get("ref_every_n", 1)
        refs = [j for j in range(1, len(energies) + 1)
                if (j - 1) % k == 0 or j == len(energies)]
        self.log(f"References: {len(refs)} of {len(energies)} energies"
                 + (f" (every {k}, + the last): points {refs}" if k > 1 else " (every energy)"))
        self.log(f"DATA pos: topx={scan['topx_data_mm']}, topz={scan['topz_data_mm']}, "
                 f"rot={scan['rot_data_deg']}")
        self.log(f"REF  pos: topx={scan['topx_ref_mm']}, topz={scan['topz_ref_mm']}, "
                 f"rot={scan['rot_ref_deg']}")
        cal = params.get("zp_cal_points")
        if not cal:
            self.log("No ZP calibration from bl_gui — scan would abort. "
                     "Open bl_gui's ZP Energy Calibration and add ≥2 points.")
            return
        self.log(f"ZP calibration: {len(cal)} points from bl_gui")
        for i, e in enumerate(energies, 1):
            s = zp_motor_from_cal(e, cal)
            if s is None:
                self.log(f"  [{i}] E={e:.2f} eV  (invalid)")
            else:
                self.log(f"  [{i}] E={e:.2f} eV  ZP={s:.4f} mm")

    # ── start / stop ───────────────────────────────────────────────────
    def _on_start(self):
        self._autosave_timer.stop()
        self._save_settings(quiet=True)
        try:
            pvs, scan, params = self._gather_config()
        except ValueError as ex:
            QMessageBox.warning(self, "Input error", f"Invalid field: {ex}")
            return
        if not scan["energies_eV"]:
            QMessageBox.warning(self, "Empty scan", "No energy points.")
            return
        os.makedirs(self.save_dir.text().strip(), exist_ok=True)

        rep_n = int(params.get("repeat_count", 1) or 1)
        self.progress.setMaximum(len(scan["energies_eV"]) * rep_n)
        self.progress.setValue(0)
        self.progress.setFormat("%v/%m energies")
        self.repeat_status.setText("")
        self.btn_start.setEnabled(False)
        self.btn_dry.setEnabled(False)
        self.btn_stop.setEnabled(True)

        self._worker = ScanWorker(pvs, scan, params)
        self._worker.progress.connect(self._on_progress)
        self._worker.repeat_progress.connect(self._on_repeat_progress)
        self._worker.log.connect(self.log)
        self._worker.error.connect(self._on_error)
        self._worker.done.connect(self._on_done)
        self._worker.start()

    def _on_stop(self):
        if self._worker and self._worker.isRunning():
            self._worker.stop()
            self.log("Stop requested…")

    def _on_progress(self, i, total):
        self.progress.setValue(i)

    def _on_repeat_progress(self, iter_idx, total_iters):
        if total_iters > 1:
            self.repeat_status.setText(f"Iteration {iter_idx} / {total_iters}")
        else:
            self.repeat_status.setText("")

    def _on_error(self, msg):
        self.log(msg)
        self.progress.setFormat(f"Error {time.strftime('%H:%M')} — %v/%m energies")
        QMessageBox.critical(self, "Scan error", msg)
        self._reset_buttons()

    def _on_done(self, master_path):
        now = time.strftime("%H:%M")
        if self._worker is not None and self._worker._stop:
            self.progress.setFormat(f"Stopped {now} — %v/%m energies")
            self.log(f"Scan stopped: {master_path}")
        else:
            self.progress.setValue(self.progress.maximum())
            self.progress.setFormat(f"Finished {now} — %v/%m energies")
            self.log("=" * 60)
            self.log(f"XANES 2D scan FINISHED at {time.strftime('%H:%M:%S')}: {master_path}")
            self.log("=" * 60)
        self._reset_buttons()

    def _reset_buttons(self):
        self.btn_start.setEnabled(True)
        self.btn_dry.setEnabled(True)
        self.btn_stop.setEnabled(False)

    # ── settings ───────────────────────────────────────────────────────
    def _save_settings_clicked(self):
        self._save_settings(popup=True)

    def _save_settings(self, popup=False, quiet=False):
        data = {
            "pvs": {k: self.pv_edits[k].text() for k in self.pv_edits},
            "scan": {
                "e_start": self.e_start.text(),
                "e_end": self.e_end.text(),
                "e_step": self.e_step.text(),
                "energy_method": "custom" if self.method_custom.isChecked() else "manual",
                "custom_energies_eV": self._custom_energies_eV,
                "exposure": self.exposure.text(),
                "motor_settle": self.motor_settle.text(),
                "post_energy_settle": self.post_energy_settle.text(),
                "ref_every": self.ref_every.text(),
                "topx_data": self.topx_data.text(),
                "topz_data": self.topz_data.text(),
                "rot_data": self.rot_data.text(),
                "topx_ref": self.topx_ref.text(),
                "topz_ref": self.topz_ref.text(),
                "rot_ref": self.rot_ref.text(),
                "save_dir": self.save_dir.text(),
                "master_name": self.master_name.text(),
                "qgmax_every": self.qgmax_every.text(),
                "qgmax_pv": self.qgmax_pv.text(),
                "qgmax_timeout": self.qgmax_timeout.text(),
                "repeats": self.repeats.text(),
                "repeat_interval_min": self.repeat_interval_min.text(),
                "use_fast_shutter": self.use_fast_shutter.isChecked(),
                "use_b_shutter": self.use_b_shutter.isChecked(),
            },
        }
        try:
            # Write-then-rename so a reader never sees a half-written file.
            tmp = f"{self.settings_file}.tmp.{os.getpid()}"
            with open(tmp, "w") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, self.settings_file)
            if not quiet:
                self.log(f"Settings saved to {self.settings_file}")
            if popup:
                QMessageBox.information(self, "Saved",
                                        f"Settings saved to:\n{self.settings_file}")
        except Exception as ex:
            self.log(f"Error saving settings: {ex}")

    def _load_settings(self):
        if not os.path.exists(self.settings_file):
            return
        try:
            with open(self.settings_file) as fh:
                d = json.load(fh)
        except Exception as ex:
            self.log(f"Settings load failed: {ex}")
            return

        for k, edit in self.pv_edits.items():
            edit.setText(str(d.get("pvs", {}).get(k, DEFAULTS[k])))
        sc = d.get("scan", {})
        self.e_start.setText(sc.get("e_start", self.e_start.text()))
        self.e_end.setText(sc.get("e_end", self.e_end.text()))
        self.e_step.setText(sc.get("e_step", self.e_step.text()))
        try:
            if sc.get("custom_energies_eV"):
                self._set_custom_energies(sc["custom_energies_eV"])
        except Exception as ex:
            self.log(f"Ignoring saved custom energies: {ex}")
        self.method_custom.setChecked(
            sc.get("energy_method") == "custom" and bool(self._custom_energies_eV))
        self.exposure.setText(sc.get("exposure", self.exposure.text()))
        self.motor_settle.setText(sc.get("motor_settle", self.motor_settle.text()))
        self.post_energy_settle.setText(sc.get("post_energy_settle", self.post_energy_settle.text()))
        self.ref_every.setText(str(sc.get("ref_every", "1")))
        self.topx_data.setText(sc.get("topx_data", self.topx_data.text()))
        self.topz_data.setText(sc.get("topz_data", self.topz_data.text()))
        self.rot_data.setText(sc.get("rot_data", self.rot_data.text()))
        self.topx_ref.setText(sc.get("topx_ref", self.topx_ref.text()))
        self.topz_ref.setText(sc.get("topz_ref", self.topz_ref.text()))
        self.rot_ref.setText(sc.get("rot_ref", self.rot_ref.text()))
        self.save_dir.setText(sc.get("save_dir", self.save_dir.text()))
        self.master_name.setText(sc.get("master_name", self.master_name.text()))
        self.qgmax_every.setText(sc.get("qgmax_every", self.qgmax_every.text()))
        self.qgmax_pv.setText(sc.get("qgmax_pv", self.qgmax_pv.text()))
        self.qgmax_timeout.setText(sc.get("qgmax_timeout", self.qgmax_timeout.text()))
        self.repeats.setText(sc.get("repeats", self.repeats.text()))
        self.repeat_interval_min.setText(
            sc.get("repeat_interval_min", self.repeat_interval_min.text()))
        self.use_fast_shutter.setChecked(bool(sc.get("use_fast_shutter", True)))
        self.use_b_shutter.setChecked(bool(sc.get("use_b_shutter", True)))
        self._update_repeat_info()
        self.log(f"Settings loaded from {self.settings_file}")

    def _refresh_bl_gui_cal_status(self):
        cal = load_bl_gui_zp_cal_points()
        if cal is None:
            self.zp_cal_status.setText(
                "no calibration found (create it in bl_gui → ZP Energy Calibration)"
            )
        else:
            es = [p[0] for p in cal]
            self.zp_cal_status.setText(
                f"{len(cal)} points, {min(es):.1f} → {max(es):.1f} eV"
            )

    # ── shared calibration curve ───────────────────────────────────────
    def _refresh_shared_curve_settings(self):
        cal_dir, sim_dir, ext = load_shared_curve_settings()
        self._curve_dir_calibrated = cal_dir
        self._curve_dir_simulated = sim_dir
        self._curve_ext = ext or ".npy"
        txt = []
        if cal_dir:
            txt.append(f"calibrated: {cal_dir}")
        if sim_dir:
            txt.append(f"simulated: {sim_dir}")
        if not txt:
            txt.append("no shared curve dir set in 1-D GUI")
        self.curve_dir_label.setText("  |  ".join(txt))

    def _current_element_edge_keV(self):
        data = self.edge_combo.currentData()
        if data is None:
            return None, None
        return data  # (element, edge_keV)

    def _apply_edge_to_range(self):
        el, e_keV = self._current_element_edge_keV()
        if e_keV is None:
            return
        try:
            window = float(self.edge_window.text())
            step = float(self.edge_step.text())
        except ValueError:
            QMessageBox.warning(self, "Input error", "Window / step must be numeric.")
            return
        edge_eV = e_keV * 1000.0
        self.method_manual.setChecked(True)
        self.e_start.setText(f"{edge_eV - window:.2f}")
        self.e_end.setText(f"{edge_eV + window:.2f}")
        self.e_step.setText(f"{step:g}")
        self.log(f"Applied {el} K-edge ({edge_eV:.2f} eV) ± {window:g} eV, step {step:g} eV")

    def _load_calibrated_curve_for_element(self):
        el, _ = self._current_element_edge_keV()
        if el is None:
            return
        self._refresh_shared_curve_settings()
        if not self._curve_dir_calibrated:
            QMessageBox.information(
                self, "No shared curve dir",
                "Calibrated-curve directory is not set in the 1-D XANES GUI.\n"
                "Open the 1-D GUI and set 'curve_dir_calibrated' in its PV tab, "
                "then come back."
            )
            return
        ext = self._curve_ext or ".npy"
        candidate = os.path.join(self._curve_dir_calibrated, f"{el}{ext}")
        if not os.path.exists(candidate):
            QMessageBox.warning(self, "Curve not found",
                                f"No calibrated curve for {el} at:\n{candidate}")
            return
        try:
            E, Y = load_curve_file(candidate)
        except Exception as ex:
            QMessageBox.warning(self, "Load failed", f"Could not load {candidate}:\n{ex}")
            return
        self.log(f"Loaded {el} calibrated curve: {candidate} ({len(E)} points, "
                 f"{E.min():.3f}–{E.max():.3f} keV)")

    def _reload_defaults(self):
        for k, edit in self.pv_edits.items():
            edit.setText(str(DEFAULTS[k]))
        self.log("PV fields reset to defaults.")

    # ── close ──────────────────────────────────────────────────────────
    def closeEvent(self, event):
        try:
            self._save_settings(popup=False)
        except Exception:
            pass
        if self._worker and self._worker.isRunning():
            self._worker.stop()
            self._worker.wait(2000)
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName("XANES 2D GUI")
    window = Xanes2DGui()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
