#!/usr/bin/env python3
"""Simple NVMe 2.1 Controller Registers tool.

Subcommands:
  dump      decode and print Controller Registers (default; the
            legacy ``-s BDF`` invocation without a subcommand)
  snapshot  write registers + decoded fields as a JSON snapshot
  diff      compare two snapshot JSON files field by field
  reset     controller reset (CC.EN cycle) or NVM subsystem reset
            (NSSR write, requires CAP.NSSRS=1)

Reads BAR0 through the Linux sysfs PCI resource file
(/sys/bus/pci/devices/<BDF>/resource0). dump/snapshot map it
read-only; reset maps it read/write. Registers are decoded
field-by-field according to the NVMe 2.1 field tables below.
Write-only registers (INTMC, NSSR) are skipped on reads because
their read values are not meaningful.
"""

import argparse
import errno
import json
import mmap
import os
import re
import struct
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone

# NVMe 2.1 Controller Registers.
# offset -> (name, size_in_bytes, [(lo, hi, field_name, access), ...])
# Bit ranges follow the NVMe Base Specification 2.1 register figures.
NVME_REGS = {
    0x00: ("CAP", 8, [
        (0, 15, "MQES", "RO"),
        (16, 16, "CQR", "RO"),
        (17, 18, "AMS", "RO"),
        (19, 23, "RESERVED", "RO"),
        (24, 31, "TO", "RO"),
        (32, 35, "DSTRD", "RO"),
        (36, 36, "NSSRS", "RO"),
        (37, 44, "CSS", "RO"),
        (45, 45, "BPS", "RO"),
        (46, 46, "CRWMS", "RO"),
        (47, 47, "CRIMS", "RO"),
        (48, 51, "MPSMIN", "RO"),
        (52, 55, "MPSMAX", "RO"),
        (56, 57, "PMRS", "RO"),
        (58, 58, "CMBS", "RO"),
        (59, 63, "RESERVED", "RO"),
    ]),
    0x08: ("VS", 4, [
        (0, 7, "TER", "RO"),
        (8, 15, "MNR", "RO"),
        (16, 31, "MJR", "RO"),
    ]),
    0x0C: ("INTMS", 4, [
        (0, 31, "IVMS", "RW"),
    ]),
    0x10: ("INTMC", 4, [
        (0, 31, "IVMC", "WO"),
    ]),
    0x14: ("CC", 4, [
        (0, 0, "EN", "RW"),
        (1, 3, "RESERVED", "RW"),
        (4, 6, "CSS", "RW"),
        (7, 10, "MPS", "RW"),
        (11, 13, "AMS", "RW"),
        (14, 15, "SHN", "RW"),
        (16, 19, "IOSQES", "RW"),
        (20, 23, "IOCQES", "RW"),
        (24, 24, "CRIME", "RW"),
        (25, 31, "RESERVED", "RW"),
    ]),
    0x1C: ("CSTS", 4, [
        (0, 0, "RDY", "RO"),
        (1, 1, "CFS", "RO"),
        (2, 3, "SHST", "RO"),
        (4, 4, "NSSRO", "RO"),
        (5, 5, "PP", "RO"),
        (6, 6, "ST", "RO"),
        (7, 31, "RESERVED", "RO"),
    ]),
    0x20: ("NSSR", 4, [
        (0, 31, "NSSRC", "WO"),
    ]),
    0x24: ("AQA", 4, [
        (0, 11, "ASQS", "RW"),
        (12, 15, "RESERVED", "RW"),
        (16, 27, "ACQS", "RW"),
        (28, 31, "RESERVED", "RW"),
    ]),
    0x28: ("ASQ", 8, [
        (0, 11, "RESERVED", "RW"),
        (12, 63, "ASQB", "RW"),
    ]),
    0x30: ("ACQ", 8, [
        (0, 11, "RESERVED", "RW"),
        (12, 63, "ACQB", "RW"),
    ]),
    0x38: ("CMBLOC", 4, [
        (0, 2, "BIR", "RO"),
        (3, 11, "RESERVED", "RO"),
        (12, 31, "OFST", "RO"),
    ]),
    0x3C: ("CMBSZ", 4, [
        (0, 3, "SZU", "RO"),
        (4, 4, "CQS", "RO"),
        (5, 5, "CDPCILS", "RO"),
        (6, 6, "CDPLMS", "RO"),
        (7, 7, "CDMMMS", "RO"),
        (8, 8, "WDS", "RO"),
        (9, 9, "RDS", "RO"),
        (10, 10, "CMSE", "RO"),
        (11, 11, "RESERVED", "RO"),
        (12, 31, "SZ", "RO"),
    ]),
}

# Registers that are write-only: reading them back is not meaningful.
WRITE_ONLY_REGS = {"INTMC", "NSSR"}

# NVM Subsystem Reset: writing this magic value (0x4E564D65, the
# ASCII string "NVMe" read MSB-first) to NSSR.NSSRC triggers a
# subsystem reset when
# CAP.NSSRS=1. See NVMe Base Specification, NSSR register.
NSSR_MAGIC = 0x4E564D65

SNAPSHOT_SCHEMA = "simpleNVMe-snapshot/1"

# Fallback reset wait budget when CAP.TO is 0, and the default
# CSTS polling interval.
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_POLL_INTERVAL_S = 0.01

SHST_TEXT = {
    0: "Normal operation (no shutdown in progress)",
    1: "Shutdown processing occurring",
    2: "Shutdown processing complete",
    3: "Reserved",
}

_BDF_RE = re.compile(
    r"^(?:(?P<domain>[0-9a-fA-F]{4}):)?"
    r"(?P<bus>[0-9a-fA-F]{2}):(?P<dev>[0-9a-fA-F]{2})\.(?P<func>[0-9a-fA-F])$"
)


def decode_reg(val, fields):
    """Decode one register value against a field table.

    Pure function (no I/O) so it can be unit-tested offline.
    Returns a list of (lo, hi, field_name, access, field_value).
    """
    decoded = []
    for (lo, hi, fname, acc) in fields:
        mask = (1 << (hi - lo + 1)) - 1
        fval = (val >> lo) & mask
        decoded.append((lo, hi, fname, acc, fval))
    return decoded


def field_value(decoded, name):
    """Return the decoded value of the first field called name."""
    for (_lo, _hi, fname, _acc, fval) in decoded:
        if fname == name:
            return fval
    raise KeyError(name)


def format_version(vs_val):
    """Format a VS register value as 'MJR.MNR.TER', e.g. 1.2.1."""
    mjr = (vs_val >> 16) & 0xFFFF
    mnr = (vs_val >> 8) & 0xFF
    ter = vs_val & 0xFF
    return f"{mjr}.{mnr}.{ter}"


def shst_text(shst_val):
    """Human-readable text for CSTS.SHST."""
    return SHST_TEXT.get(shst_val, "Reserved")


def cmb_size_bytes(cmbsz_val):
    """Controller Memory Buffer size in bytes from a CMBSZ value."""
    szu = cmbsz_val & 0xF
    sz = (cmbsz_val >> 12) & 0xFFFFF
    # SZU unit: 0=4KiB, 1=64KiB, 2=1MiB, 3=16MiB, ... (x16 per step)
    return sz << (12 + 4 * szu)


def _reg_note(name, val, decoded):
    """Optional human-readable annotation line for a register."""
    if name == "CAP":
        mqes = field_value(decoded, "MQES")
        timeout_ms = field_value(decoded, "TO") * 500
        stride = 1 << (2 + field_value(decoded, "DSTRD"))
        return (f"MQES+1 = {mqes + 1} entries, TO = {timeout_ms} ms, "
                f"doorbell stride = {stride} bytes")
    if name == "VS":
        return f"Version {format_version(val)}"
    if name == "CC":
        sq_entry = 1 << field_value(decoded, "IOSQES")
        cq_entry = 1 << field_value(decoded, "IOCQES")
        return f"SQ entry = {sq_entry} bytes, CQ entry = {cq_entry} bytes"
    if name == "CSTS":
        return f"SHST: {shst_text(field_value(decoded, 'SHST'))}"
    if name == "AQA":
        asq_entries = field_value(decoded, "ASQS") + 1
        acq_entries = field_value(decoded, "ACQS") + 1
        return f"ASQ entries = {asq_entries}, ACQ entries = {acq_entries}"
    if name in ("ASQ", "ACQ"):
        return f"Base address 0x{val & ~0xFFF:016X}"
    if name == "CMBLOC":
        bir = field_value(decoded, "BIR")
        ofst = field_value(decoded, "OFST")
        return f"BAR{bir} offset 0x{ofst << 12:X}"
    if name == "CMBSZ":
        return f"CMB size = {cmb_size_bytes(val)} bytes"
    return None


def read_reg(mem, offset, size):
    """Read one little-endian register from the mapped BAR0."""
    if offset < 0 or offset + size > len(mem):
        raise ValueError(
            f"register at 0x{offset:X} ({size} bytes) outside mapped BAR0")
    mem.seek(offset)
    data = mem.read(size)
    if len(data) != size:
        raise IOError(
            f"short read at 0x{offset:X}: got {len(data)} of {size} bytes")
    if size == 4:
        return struct.unpack("<I", data)[0]
    if size == 8:
        return struct.unpack("<Q", data)[0]
    raise ValueError("Unsupported size")


def write_reg(mem, offset, size, value):
    """Write one little-endian register to the mapped BAR0.

    ``mem`` must be a writable mapping (reset path only; the dump and
    snapshot paths open BAR0 read-only). The value is range-checked
    against the register width before anything is written.
    """
    if offset < 0 or offset + size > len(mem):
        raise ValueError(
            f"register at 0x{offset:X} ({size} bytes) outside mapped BAR0")
    if size == 4:
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError(f"value 0x{value:X} does not fit in 32 bits")
        data = struct.pack("<I", value)
    elif size == 8:
        if not 0 <= value <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError(f"value 0x{value:X} does not fit in 64 bits")
        data = struct.pack("<Q", value)
    else:
        raise ValueError("Unsupported size")
    mem.seek(offset)
    written = mem.write(data)
    if written is not None and written != size:
        raise IOError(
            f"short write at 0x{offset:X}: wrote {written} of {size} bytes")


def _reg_entry(name):
    """Return (offset, size, fields) for a register name."""
    for off, (reg_name, size, fields) in NVME_REGS.items():
        if reg_name == name:
            return off, size, fields
    raise KeyError(name)


def read_named_reg(mem, name):
    """Read one register by name (e.g. 'CC')."""
    off, size, _fields = _reg_entry(name)
    return read_reg(mem, off, size)


def write_named_reg(mem, name, value):
    """Write one register by name (e.g. 'CC')."""
    off, size, _fields = _reg_entry(name)
    write_reg(mem, off, size, value)


def collect_registers(mem):
    """Read and decode every Controller Register from ``mem``.

    Returns an ordered dict name -> register record with keys
    offset, size, raw (None for write-only registers), skipped and
    fields (list of decoded field dicts). Pure with respect to the
    mapping object: any object with len/seek/read works, which is
    what lets the unit tests drive this with a fake register space.
    """
    registers = {}
    for off, (name, size, fields) in NVME_REGS.items():
        if name in WRITE_ONLY_REGS:
            registers[name] = {
                "offset": off, "size": size, "raw": None,
                "skipped": True, "fields": [], "note": None,
            }
            continue
        val = read_reg(mem, off, size)
        decoded = decode_reg(val, fields)
        registers[name] = {
            "offset": off, "size": size, "raw": val, "skipped": False,
            "fields": [
                {"name": fname, "lo": lo, "hi": hi,
                 "access": acc, "value": fval}
                for (lo, hi, fname, acc, fval) in decoded
            ],
            "note": _reg_note(name, val, decoded),
        }
    return registers


def format_dump(registers):
    """Format collected registers as the human-readable dump text."""
    lines = []
    for name, rec in registers.items():
        off = rec["offset"]
        if rec["skipped"]:
            lines.append(
                f"[0x{off:02X}] [{name}] : "
                f"(WO, skipped - write-only, read value not meaningful)")
            continue
        val = rec["raw"]
        width = 16 if rec["size"] == 8 else 8
        lines.append(f"[0x{off:02X}] [{name}] : 0x{val:0{width}X}")
        for field in rec["fields"]:
            lines.append(
                f"         -- [{field['hi']}:{field['lo']}] "
                f"[{field['access']}] {field['name']} : "
                f"0x{field['value']:X}")
        if rec["note"]:
            lines.append(f"         -> {rec['note']}")
    return "\n".join(lines) + "\n"


def dump_registers(mem, out=None):
    """Dump and decode all readable Controller Registers from mem."""
    if out is None:
        out = sys.stdout
    registers = collect_registers(mem)
    cap = registers.get("CAP", {})
    if cap.get("raw") == 0xFFFFFFFFFFFFFFFF:
        print("Warning: CAP reads all ones; BAR0 may not be "
              "configured or the device is not responding.",
              file=sys.stderr)
    out.write(format_dump(registers))
    return registers


def _map_len():
    page_size = mmap.PAGESIZE
    return ((0x1000 + page_size - 1) // page_size) * page_size


def _unbind_hint(bdf):
    """Hint shown when BAR0 access fails because a driver is bound.

    Wording matches the reset path's unbind guidance. ``bdf`` is the
    canonical device address (or the literal "<BDF>" placeholder
    when the caller does not know it).
    """
    return ("the kernel nvme driver may be bound to the device "
            "(Linux rejects sysfs resource0 access while the driver "
            f"is bound); unbind it first: echo {bdf} > "
            f"/sys/bus/pci/drivers/nvme/unbind")


def _is_driver_bound_error(exc):
    """True for the OSError errnos seen while the nvme driver is bound.

    Linux refuses sysfs resource0 mmap with EINVAL and read with
    EIO while the kernel nvme driver is bound to the device.
    """
    return isinstance(exc, OSError) and exc.errno in (
        errno.EINVAL, errno.EIO)


def _with_unbind_hint(bdf, exc):
    """Return exc, enriched with the unbind hint when applicable."""
    if not _is_driver_bound_error(exc) or "unbind" in str(exc):
        return exc
    detail = exc.strerror or str(exc)
    return OSError(exc.errno, f"{detail}; {_unbind_hint(bdf)}")


def dump_registers_from_fd(fd):
    """Dump and decode all readable Controller Registers from fd."""
    try:
        with mmap.mmap(fd, _map_len(), mmap.MAP_SHARED, mmap.PROT_READ,
                       offset=0) as mem:
            return dump_registers(mem)
    except OSError as exc:
        raise _with_unbind_hint("<BDF>", exc) from exc


# ---------------------------------------------------------------------------
# Snapshot / diff
# ---------------------------------------------------------------------------

def build_snapshot(bdf, registers, timestamp=None):
    """Build a JSON-serializable snapshot dict from collected registers.

    Schema "simpleNVMe-snapshot/1":
      bdf        canonical PCI BDF string
      timestamp  ISO 8601 UTC timestamp of the capture
      registers  name -> {offset, size, raw, raw_hex, skipped, note,
                          fields: [{name, lo, hi, access, value}]}
    Write-only registers carry raw=None and skipped=True because
    their read values are not meaningful.
    """
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z")
    snap_regs = {}
    for name, rec in registers.items():
        raw = rec["raw"]
        width = 16 if rec["size"] == 8 else 8
        snap_regs[name] = {
            "offset": rec["offset"],
            "size": rec["size"],
            "raw": raw,
            "raw_hex": (f"0x{raw:0{width}X}" if raw is not None else None),
            "skipped": rec["skipped"],
            "note": rec["note"],
            "fields": rec["fields"],
        }
    return {
        "schema": SNAPSHOT_SCHEMA,
        "bdf": bdf,
        "timestamp": timestamp,
        "registers": snap_regs,
    }


def snapshot_to_json(snapshot):
    """Serialize a snapshot dict to indented JSON text."""
    return json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n"


def load_snapshot(path):
    """Load and minimally validate a snapshot JSON file."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(
            data.get("registers"), dict):
        raise ValueError(
            f"{path}: not a simpleNVMe snapshot "
            f"(missing 'registers' object)")
    return data


def diff_snapshots(old, new):
    """Compare two snapshot dicts; return a list of change records.

    Each record: {register, offset, old_raw, new_raw,
    fields: [{name, lo, hi, old, new}]}. Registers present on only
    one side are reported with the missing side's raw as None and a
    "missing" marker ("old"/"new"). Field comparison matches on
    (name, lo, hi) so repeated RESERVED fields stay distinct.
    """
    old_regs = old.get("registers", {})
    new_regs = new.get("registers", {})
    changes = []
    for name in sorted(set(old_regs) | set(new_regs),
                       key=lambda n: (old_regs.get(n) or new_regs.get(n)
                                      ).get("offset", 0)):
        old_rec = old_regs.get(name)
        new_rec = new_regs.get(name)
        if old_rec is None or new_rec is None:
            present = old_rec or new_rec
            changes.append({
                "register": name,
                "offset": present.get("offset"),
                "old_raw": old_rec.get("raw") if old_rec else None,
                "new_raw": new_rec.get("raw") if new_rec else None,
                "missing": "old" if old_rec is None else "new",
                "fields": [],
            })
            continue
        if old_rec.get("raw") == new_rec.get("raw"):
            continue
        old_fields = {(f["name"], f["lo"], f["hi"]): f["value"]
                      for f in old_rec.get("fields", [])}
        new_fields = {(f["name"], f["lo"], f["hi"]): f["value"]
                      for f in new_rec.get("fields", [])}
        field_changes = []
        for key in sorted(set(old_fields) | set(new_fields),
                          key=lambda k: (k[1], k[2], k[0])):
            if old_fields.get(key) != new_fields.get(key):
                field_changes.append({
                    "name": key[0], "lo": key[1], "hi": key[2],
                    "old": old_fields.get(key), "new": new_fields.get(key),
                })
        changes.append({
            "register": name,
            "offset": new_rec.get("offset", old_rec.get("offset")),
            "old_raw": old_rec.get("raw"),
            "new_raw": new_rec.get("raw"),
            "fields": field_changes,
        })
    return changes


def _fmt_raw(raw, size_hint=4):
    if raw is None:
        return "(none)"
    width = 16 if raw > 0xFFFFFFFF or size_hint == 8 else 8
    return f"0x{raw:0{width}X}"


def format_diff(changes, old_label="old", new_label="new"):
    """Format diff_snapshots() output as human-readable text."""
    if not changes:
        return "No differences: all registers match.\n"
    lines = [f"{len(changes)} register(s) differ "
             f"({old_label} -> {new_label}):"]
    for change in changes:
        off = change["offset"]
        off_text = f"0x{off:02X}" if isinstance(off, int) else "?"
        if change.get("missing"):
            side = change["missing"]
            lines.append(
                f"[{off_text}] {change['register']}: present only in "
                f"{'new' if side == 'old' else 'old'} snapshot "
                f"(old={_fmt_raw(change['old_raw'])}, "
                f"new={_fmt_raw(change['new_raw'])})")
            continue
        lines.append(
            f"[{off_text}] {change['register']}: "
            f"{_fmt_raw(change['old_raw'])} -> "
            f"{_fmt_raw(change['new_raw'])}")
        for field in change["fields"]:
            old_v = field["old"]
            new_v = field["new"]
            old_text = f"0x{old_v:X}" if isinstance(old_v, int) else "(none)"
            new_text = f"0x{new_v:X}" if isinstance(new_v, int) else "(none)"
            lines.append(
                f"         -- [{field['hi']}:{field['lo']}] "
                f"{field['name']} : {old_text} -> {new_text}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Reset (controller reset via CC.EN, subsystem reset via NSSR)
# ---------------------------------------------------------------------------

class ResetError(Exception):
    """A reset sequence failed (other than by timing out)."""


class ResetTimeoutError(TimeoutError):
    """CSTS did not reach the expected state within the timeout."""


class UnsupportedResetError(ValueError):
    """The controller does not support the requested reset type."""


def cap_timeout_s(cap_val):
    """Reset wait timeout in seconds from a CAP value.

    CAP.TO is expressed in 500 ms units. TO == 0 would mean "no
    time", which cannot be a usable wait budget, so fall back to
    DEFAULT_TIMEOUT_S in that case.
    """
    _off, _size, fields = _reg_entry("CAP")
    timeout_units = field_value(decode_reg(cap_val, fields), "TO")
    if timeout_units == 0:
        return DEFAULT_TIMEOUT_S
    return timeout_units * 0.5


def _csts_field(mem, name):
    _off, _size, fields = _reg_entry("CSTS")
    return field_value(decode_reg(read_named_reg(mem, "CSTS"), fields), name)


def wait_for_csts(mem, field_name, expected, timeout_s,
                  poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                  sleep_fn=time.sleep, monotonic_fn=time.monotonic):
    """Poll CSTS.<field_name> until it equals ``expected``.

    Returns the final CSTS raw value. Raises ResetTimeoutError if
    the field does not reach the expected value within timeout_s.
    sleep_fn/monotonic_fn are injectable so unit tests can run the
    polling logic against a fake clock without real waiting.
    """
    if timeout_s is None or timeout_s < 0:
        raise ValueError("timeout_s must be a non-negative number")
    if poll_interval_s <= 0:
        raise ValueError("poll_interval_s must be positive")
    deadline = monotonic_fn() + timeout_s
    while True:
        csts = read_named_reg(mem, "CSTS")
        _off, _size, fields = _reg_entry("CSTS")
        value = field_value(decode_reg(csts, fields), field_name)
        if value == expected:
            return csts
        if monotonic_fn() >= deadline:
            raise ResetTimeoutError(
                f"CSTS.{field_name} did not become {expected} within "
                f"{timeout_s:.3f}s (last CSTS=0x{csts:08X})")
        sleep_fn(poll_interval_s)


def _check_cfs(mem):
    if _csts_field(mem, "CFS"):
        csts = read_named_reg(mem, "CSTS")
        raise ResetError(
            f"controller fatal status (CSTS.CFS=1, CSTS=0x{csts:08X}) "
            f"after reset")


def controller_reset(mem, timeout_s=None,
                     poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                     sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                     log=None):
    """Controller reset: CC.EN 1->0, wait RDY=0, CC.EN 0->1, wait RDY=1.

    Other CC bits are preserved. The wait budget defaults to
    CAP.TO (500 ms units) when timeout_s is None. Returns the final
    CSTS raw value. Raises ResetTimeoutError / ResetError on failure;
    on a timeout while re-enabling, the controller is left with
    EN=1 written but RDY not observed -- the caller must not assume
    the device is usable.
    """
    def _log(msg):
        if log is not None:
            log(msg)

    cap = read_named_reg(mem, "CAP")
    if timeout_s is None:
        timeout_s = cap_timeout_s(cap)
    cc = read_named_reg(mem, "CC")
    _log(f"CC=0x{cc:08X}; clearing CC.EN")
    write_named_reg(mem, "CC", cc & ~0x1)
    _log("waiting for CSTS.RDY=0")
    wait_for_csts(mem, "RDY", 0, timeout_s, poll_interval_s,
                  sleep_fn, monotonic_fn)
    _log("setting CC.EN")
    write_named_reg(mem, "CC", cc | 0x1)
    _log("waiting for CSTS.RDY=1")
    csts = wait_for_csts(mem, "RDY", 1, timeout_s, poll_interval_s,
                         sleep_fn, monotonic_fn)
    _check_cfs(mem)
    return csts


def subsystem_reset(mem, timeout_s=None,
                    poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                    sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                    log=None):
    """NVM Subsystem Reset via the NSSR register.

    Requires CAP.NSSRS=1; raises UnsupportedResetError (without
    writing anything) when the subsystem does not support it.
    Writes the magic value 0x4E564D65 ("NVMe") to NSSR, waits for
    CSTS.NSSRO=1, then re-enables the controller (CC.EN=1, other CC
    bits preserved from before the reset) and waits for RDY=1.

    Note: a subsystem reset also clears AQA/ASQ/ACQ, so admin queues
    must be reconfigured by the host driver before I/O can resume;
    this tool only performs the reset and the EN handshake.
    Returns the final CSTS raw value.
    """
    def _log(msg):
        if log is not None:
            log(msg)

    cap = read_named_reg(mem, "CAP")
    _off, _size, cap_fields = _reg_entry("CAP")
    nssrs = field_value(decode_reg(cap, cap_fields), "NSSRS")
    if nssrs == 0:
        raise UnsupportedResetError(
            "CAP.NSSRS=0: this NVM subsystem does not support "
            "subsystem reset via NSSR")
    if timeout_s is None:
        timeout_s = cap_timeout_s(cap)
    cc = read_named_reg(mem, "CC")
    _log(f"CAP.NSSRS=1; writing NSSR=0x{NSSR_MAGIC:08X} (\"NVMe\")")
    write_named_reg(mem, "NSSR", NSSR_MAGIC)
    _log("waiting for CSTS.NSSRO=1")
    wait_for_csts(mem, "NSSRO", 1, timeout_s, poll_interval_s,
                  sleep_fn, monotonic_fn)
    _log("re-enabling controller (CC.EN=1)")
    write_named_reg(mem, "CC", cc | 0x1)
    _log("waiting for CSTS.RDY=1")
    csts = wait_for_csts(mem, "RDY", 1, timeout_s, poll_interval_s,
                         sleep_fn, monotonic_fn)
    _check_cfs(mem)
    return csts


RESET_STEPS = {
    "controller": [
        "Read CAP (timeout budget = CAP.TO x 500 ms unless --timeout)",
        "Read CC, write CC with EN cleared (other CC bits preserved)",
        "Poll CSTS.RDY until 0 (timeout applies)",
        "Write CC with EN set",
        "Poll CSTS.RDY until 1 (timeout applies); check CSTS.CFS",
        "Dump all registers to verify the post-reset state",
    ],
    "subsystem": [
        "Read CAP; abort without writing if CAP.NSSRS=0",
        "Read CC (saved for re-enable)",
        "Write NSSR = 0x4E564D65 (\"NVMe\") to trigger subsystem reset",
        "Poll CSTS.NSSRO until 1 (timeout applies)",
        "Write CC with EN set (other CC bits preserved)",
        "Poll CSTS.RDY until 1 (timeout applies); check CSTS.CFS",
        "Dump all registers to verify the post-reset state",
        "Note: AQA/ASQ/ACQ are cleared by subsystem reset; the host "
        "driver must reconfigure admin queues before I/O resumes",
    ],
}


# ---------------------------------------------------------------------------
# Device access (sysfs) and CLI
# ---------------------------------------------------------------------------

def check_nvme_device(bdf):
    """Verify that bdf exists and is an NVMe device.

    Raises FileNotFoundError, PermissionError or ValueError with a
    specific message so the caller can tell the user what went wrong.
    """
    class_path = f"/sys/bus/pci/devices/{bdf}/class"
    with open(class_path, "r", encoding="ascii") as f:
        val = int(f.read().strip(), 16)
    base_class = (val >> 16) & 0xFF
    sub_class = (val >> 8) & 0xFF
    # NVMe = Class 0x01 (Mass Storage), Subclass 0x08 (NVM)
    if not (base_class == 0x01 and sub_class == 0x08):
        raise ValueError(
            f"{bdf} is not an NVMe device "
            f"(PCI class 0x{base_class:02X}{sub_class:02X}, expected 0x0108)")


def check_driver_bound(bdf):
    """Return the bound driver name for bdf, or None if unbound."""
    driver_path = f"/sys/bus/pci/devices/{bdf}/driver"
    try:
        target = os.readlink(driver_path)
    except OSError:
        return None
    return os.path.basename(target)


def normalize_bdf(bdf):
    """Validate a PCI BDF and return canonical 'dddd:bb:dd.f' form.

    Accepts the short form without domain (e.g. '04:00.0').
    Raises ValueError on malformed input.
    """
    match = _BDF_RE.match(bdf.strip())
    if not match:
        raise ValueError(
            f"invalid BDF {bdf!r} (expected e.g. 04:00.0 or 0000:04:00.0)")
    domain = (match.group("domain") or "0000").lower()
    bus = match.group("bus").lower()
    dev = match.group("dev").lower()
    func = match.group("func").lower()
    return f"{domain}:{bus}:{dev}.{func}"


@contextmanager
def open_bar0(bdf, writable=False):
    """Open BAR0 of an NVMe device via sysfs resource0 as an mmap.

    Read-only by default (O_RDONLY + PROT_READ); the reset path
    passes writable=True (O_RDWR + PROT_READ|PROT_WRITE).
    """
    check_nvme_device(bdf)
    path = f"/sys/bus/pci/devices/{bdf}/resource0"
    flags = os.O_RDWR if writable else os.O_RDONLY
    prot = (mmap.PROT_READ | mmap.PROT_WRITE) if writable else mmap.PROT_READ
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _with_unbind_hint(bdf, exc) from exc
    try:
        with mmap.mmap(fd, _map_len(), mmap.MAP_SHARED, prot,
                       offset=0) as mem:
            yield mem
    except OSError as exc:
        raise _with_unbind_hint(bdf, exc) from exc
    finally:
        os.close(fd)


SUBCOMMANDS = ("dump", "snapshot", "diff", "reset")


def normalize_argv(argv):
    """Insert the default subcommand for backward compatibility.

    The pre-subcommand CLI was ``simpleNVMe.py -s BDF``. If no
    subcommand token is present, behave as ``dump``. A subcommand
    token anywhere (e.g. ``-s BDF dump``) is moved to the front so
    both argument orders work.
    """
    argv = list(argv)
    if not argv or argv[0] in ("-h", "--help"):
        return argv
    for idx, token in enumerate(argv):
        if token in SUBCOMMANDS:
            return [token] + argv[:idx] + argv[idx + 1:]
    return ["dump"] + argv


def build_parser():
    parser = argparse.ArgumentParser(
        description="Simple NVMe 2.1 Controller Registers tool "
                    "(dump / snapshot / diff / reset)")
    sub = parser.add_subparsers(dest="command")

    p_dump = sub.add_parser(
        "dump", help="dump and decode Controller Registers (default)")
    p_dump.add_argument("-s", "--show", type=str, required=True,
                        help="PCI BDF (e.g. 0000:04:00.0)")

    p_snap = sub.add_parser(
        "snapshot", help="write a JSON snapshot of registers")
    p_snap.add_argument("-s", "--show", type=str, required=True,
                        help="PCI BDF (e.g. 0000:04:00.0)")
    p_snap.add_argument("-o", "--output", type=str, default=None,
                        help="output file (default: stdout)")

    p_diff = sub.add_parser(
        "diff", help="compare two snapshot JSON files")
    p_diff.add_argument("old", help="older snapshot JSON file")
    p_diff.add_argument("new", help="newer snapshot JSON file")

    p_reset = sub.add_parser(
        "reset", help="reset the controller (CC.EN) or subsystem (NSSR)")
    p_reset.add_argument("-s", "--show", type=str, required=True,
                         help="PCI BDF (e.g. 0000:04:00.0)")
    p_reset.add_argument(
        "--method", choices=("controller", "subsystem"),
        default="controller",
        help="controller: CC.EN 0->1 cycle (default); "
             "subsystem: NSSR write (requires CAP.NSSRS=1)")
    p_reset.add_argument(
        "--yes", action="store_true",
        help="skip the interactive confirmation prompt")
    p_reset.add_argument(
        "--force", action="store_true",
        help="proceed even if a kernel driver is bound to the device")
    p_reset.add_argument(
        "--timeout", type=float, default=None,
        help="per-wait timeout in seconds "
             "(default: CAP.TO x 500 ms)")
    p_reset.add_argument(
        "--poll-interval", type=float,
        default=DEFAULT_POLL_INTERVAL_S,
        help="CSTS polling interval in seconds (default: %(default)s)")
    return parser


def parse_args(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    args = parser.parse_args(normalize_argv(argv))
    if args.command is None:
        parser.print_usage(sys.stderr)
        print("error: a subcommand is required "
              "(dump, snapshot, diff, reset)", file=sys.stderr)
        raise SystemExit(2)
    return args


def _resolve_bdf(raw_bdf):
    """normalize_bdf with CLI error reporting; returns (bdf, exit_code)."""
    try:
        return normalize_bdf(raw_bdf), None
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None, 2


def _device_error_exit(bdf, exc):
    """Map sysfs access exceptions to a message + exit code 1."""
    if isinstance(exc, FileNotFoundError):
        print(f"Error: PCI device {bdf} not found "
              f"(check the BDF, e.g. with 'lspci').", file=sys.stderr)
    elif isinstance(exc, PermissionError):
        print(f"Error: permission denied accessing {bdf}; "
              f"try running with sudo.", file=sys.stderr)
    elif _is_driver_bound_error(exc):
        # EINVAL (mmap) / EIO (read) on sysfs resource0 while the
        # kernel nvme driver is bound: point at the unbind remedy
        # instead of leaving a bare "[Errno 22] Invalid argument".
        if "unbind" in str(exc):
            print(f"Error: failed to access {bdf}: {exc}",
                  file=sys.stderr)
        else:
            print(f"Error: failed to access {bdf}: {exc}; "
                  f"{_unbind_hint(bdf)}", file=sys.stderr)
    elif isinstance(exc, ValueError):
        print(f"Error: {exc}", file=sys.stderr)
    else:
        print(f"Error: failed to access {bdf}: {exc}", file=sys.stderr)
    return 1


def _cmd_dump(args, mem_factory):
    bdf, err = _resolve_bdf(args.show)
    if err is not None:
        return err
    try:
        with mem_factory(bdf, writable=False) as mem:
            dump_registers(mem)
    except (OSError, ValueError) as exc:
        return _device_error_exit(bdf, exc)
    return 0


def _cmd_snapshot(args, mem_factory):
    bdf, err = _resolve_bdf(args.show)
    if err is not None:
        return err
    try:
        with mem_factory(bdf, writable=False) as mem:
            registers = collect_registers(mem)
    except (OSError, ValueError) as exc:
        return _device_error_exit(bdf, exc)
    text = snapshot_to_json(build_snapshot(bdf, registers))
    if args.output:
        try:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as exc:
            print(f"Error: cannot write {args.output}: {exc}",
                  file=sys.stderr)
            return 1
        print(f"Snapshot written to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def _cmd_diff(args):
    try:
        old = load_snapshot(args.old)
        new = load_snapshot(args.new)
    except FileNotFoundError as exc:
        print(f"Error: {exc.filename}: no such file", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    changes = diff_snapshots(old, new)
    sys.stdout.write(format_diff(changes, args.old, args.new))
    # Exit codes: 0 = no differences, 1 = differences found,
    # 2 = usage / file error (handled above).
    return 1 if changes else 0


def _cmd_reset(args, mem_factory, input_fn):
    bdf, err = _resolve_bdf(args.show)
    if err is not None:
        return err
    if args.timeout is not None and args.timeout < 0:
        print("Error: --timeout must be non-negative", file=sys.stderr)
        return 2
    if args.poll_interval <= 0:
        print("Error: --poll-interval must be positive", file=sys.stderr)
        return 2

    print(f"Reset plan for {bdf} (method: {args.method}):")
    for idx, step in enumerate(RESET_STEPS[args.method], start=1):
        print(f"  {idx}. {step}")
    print("WARNING: reset interrupts device operation. Make sure no "
          "filesystem is mounted from this device and no I/O is in "
          "flight; unbind the kernel nvme driver first "
          "(echo <BDF> > /sys/bus/pci/drivers/nvme/unbind) unless "
          "you know what you are doing.")

    if mem_factory is open_bar0:
        driver = check_driver_bound(bdf)
        if driver and not args.force:
            print(f"Error: driver '{driver}' is bound to {bdf}; "
                  f"unbind it first or pass --force.",
                  file=sys.stderr)
            return 1

    if not args.yes:
        try:
            answer = input_fn("Proceed with reset? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted; no registers were written.", file=sys.stderr)
            return 1

    reset_fn = (controller_reset if args.method == "controller"
                else subsystem_reset)
    try:
        with mem_factory(bdf, writable=True) as mem:
            csts = reset_fn(
                mem, timeout_s=args.timeout,
                poll_interval_s=args.poll_interval,
                log=lambda msg: print(f"  {msg}"))
            print(f"Reset complete; CSTS=0x{csts:08X} (RDY=1). "
                  f"Post-reset dump:")
            dump_registers(mem)
    except UnsupportedResetError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except ResetTimeoutError as exc:
        print(f"Error: reset timed out: {exc}", file=sys.stderr)
        return 1
    except ResetError as exc:
        print(f"Error: reset failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        return _device_error_exit(bdf, exc)
    return 0


def main(argv=None, mem_factory=None, input_fn=input):
    """CLI entry point.

    Exit codes: 0 success (for diff: no differences);
    1 device/reset failure, user abort, or (diff) differences found;
    2 argument or snapshot-file errors.
    mem_factory/input_fn are injectable for offline tests.
    """
    if mem_factory is None:
        mem_factory = open_bar0
    args = parse_args(argv)
    if args.command == "dump":
        return _cmd_dump(args, mem_factory)
    if args.command == "snapshot":
        return _cmd_snapshot(args, mem_factory)
    if args.command == "diff":
        return _cmd_diff(args)
    if args.command == "reset":
        return _cmd_reset(args, mem_factory, input_fn)
    return 2


if __name__ == "__main__":
    sys.exit(main())
