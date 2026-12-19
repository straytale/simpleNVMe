#!/usr/bin/env python3
"""Simple NVMe 2.x Controller Registers tool.

Subcommands:
  dump      decode and print Controller Registers (default; the
            legacy ``-s BDF`` invocation without a subcommand)
  snapshot  write registers + decoded fields as a JSON snapshot
  diff      compare two snapshot JSON files field by field
  decode    decode registers offline from a snapshot JSON file or a
            raw BAR0 binary image (no hardware needed)
  info      one-screen summary of capabilities and queue state
  doorbell  compute SQ/CQ doorbell offsets for queue IDs
  watch     poll registers and print only changes
  list      list NVMe PCI devices visible in sysfs
  cc        show CC, or edit CC fields by name (read-modify-write)
  write     write one register by name (guarded; see --help)
  reset     controller reset (CC.EN cycle, admin queues restored)
            or NVM subsystem reset (NSSR write, requires CAP.NSSRS=1)
  shutdown  CC.SHN shutdown, or NVM subsystem shutdown via NSSD

Reads BAR0 through the Linux sysfs PCI resource file
(/sys/bus/pci/devices/<BDF>/resource0). Read paths map it
read-only; write paths (reset/shutdown/cc/write) map it read/write
and require confirmation unless --yes is given. Registers are
decoded field-by-field according to the NVMe Base Specification
2.0c/2.1 controller register tables below (offsets 0x00-0x68 and
0xE00-0xE18). Write-only registers (INTMC, NSSR) are skipped on
reads because their read values are not meaningful.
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

# NVMe Base Specification 2.0c/2.1 Controller Registers.
# offset -> (name, size_in_bytes, [(lo, hi, field_name, access), ...])
# Bit ranges follow the NVMe Base Specification register figures
# (CAP Figure 36, CMBLOC Figure 52, CMBSZ Figure 53, BPINFO
# Figure 54, ..., PMRMSCU Figure 69 in revision 2.0c).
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
        (46, 47, "CPS", "RO"),
        (48, 51, "MPSMIN", "RO"),
        (52, 55, "MPSMAX", "RO"),
        (56, 56, "PMRS", "RO"),
        (57, 57, "CMBS", "RO"),
        (58, 58, "NSSS", "RO"),
        (59, 59, "CRWMS", "RO"),
        (60, 60, "CRIMS", "RO"),
        (61, 63, "RESERVED", "RO"),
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
        (1, 3, "RESERVED", "RO"),
        (4, 6, "CSS", "RW"),
        (7, 10, "MPS", "RW"),
        (11, 13, "AMS", "RW"),
        (14, 15, "SHN", "RW"),
        (16, 19, "IOSQES", "RW"),
        (20, 23, "IOCQES", "RW"),
        (24, 24, "CRIME", "RW"),
        (25, 31, "RESERVED", "RO"),
    ]),
    0x1C: ("CSTS", 4, [
        (0, 0, "RDY", "RO"),
        (1, 1, "CFS", "RO"),
        (2, 3, "SHST", "RO"),
        (4, 4, "NSSRO", "RWC"),
        (5, 5, "PP", "RO"),
        (6, 6, "ST", "RO"),
        (7, 31, "RESERVED", "RO"),
    ]),
    0x20: ("NSSR", 4, [
        (0, 31, "NSSRC", "WO"),
    ]),
    0x24: ("AQA", 4, [
        (0, 11, "ASQS", "RW"),
        (12, 15, "RESERVED", "RO"),
        (16, 27, "ACQS", "RW"),
        (28, 31, "RESERVED", "RO"),
    ]),
    0x28: ("ASQ", 8, [
        (0, 11, "RESERVED", "RO"),
        (12, 63, "ASQB", "RW"),
    ]),
    0x30: ("ACQ", 8, [
        (0, 11, "RESERVED", "RO"),
        (12, 63, "ACQB", "RW"),
    ]),
    0x38: ("CMBLOC", 4, [
        (0, 2, "BIR", "RO"),
        (3, 3, "CQMMS", "RO"),
        (4, 4, "CQPDS", "RO"),
        (5, 5, "CDPMLS", "RO"),
        (6, 6, "CDPCILS", "RO"),
        (7, 7, "CDMMMS", "RO"),
        (8, 8, "CQDA", "RO"),
        (9, 11, "RESERVED", "RO"),
        (12, 31, "OFST", "RO"),
    ]),
    0x3C: ("CMBSZ", 4, [
        (0, 0, "SQS", "RO"),
        (1, 1, "CQS", "RO"),
        (2, 2, "LISTS", "RO"),
        (3, 3, "RDS", "RO"),
        (4, 4, "WDS", "RO"),
        (5, 7, "RESERVED", "RO"),
        (8, 11, "SZU", "RO"),
        (12, 31, "SZ", "RO"),
    ]),
    0x40: ("BPINFO", 4, [
        (0, 14, "BPSZ", "RO"),
        (15, 23, "RESERVED", "RO"),
        (24, 25, "BRS", "RO"),
        (26, 30, "RESERVED", "RO"),
        (31, 31, "ABPID", "RO"),
    ]),
    0x44: ("BPRSEL", 4, [
        (0, 9, "BPRSZ", "RW"),
        (10, 29, "BPROF", "RW"),
        (30, 30, "RESERVED", "RO"),
        (31, 31, "BPID", "RW"),
    ]),
    0x48: ("BPMBL", 8, [
        (0, 11, "RESERVED", "RO"),
        (12, 63, "BMBBA", "RW"),
    ]),
    0x50: ("CMBMSC", 8, [
        (0, 0, "CRE", "RW"),
        (1, 1, "CMSE", "RW"),
        (2, 11, "RESERVED", "RO"),
        (12, 63, "CBA", "RW"),
    ]),
    0x58: ("CMBSTS", 4, [
        (0, 0, "CBAI", "RO"),
        (1, 31, "RESERVED", "RO"),
    ]),
    0x5C: ("CMBEBS", 4, [
        (0, 3, "CMBSZU", "RO"),
        (4, 4, "RBB", "RO"),
        (5, 7, "RESERVED", "RO"),
        (8, 31, "CMBWBZ", "RO"),
    ]),
    0x60: ("CMBSWTP", 4, [
        (0, 3, "CMBSWTU", "RO"),
        (4, 7, "RESERVED", "RO"),
        (8, 31, "CMBSWTV", "RO"),
    ]),
    0x64: ("NSSD", 4, [
        (0, 31, "NSSC", "RW"),
    ]),
    0x68: ("CRTO", 4, [
        (0, 15, "CRWMT", "RO"),
        (16, 31, "CRIMT", "RO"),
    ]),
    0xE00: ("PMRCAP", 4, [
        (0, 2, "RESERVED", "RO"),
        (3, 3, "RDS", "RO"),
        (4, 4, "WDS", "RO"),
        (5, 7, "BIR", "RO"),
        (8, 9, "PMRTU", "RO"),
        (10, 13, "PMRWBM", "RO"),
        (14, 15, "RESERVED", "RO"),
        (16, 23, "PMRTO", "RO"),
        (24, 24, "CMSS", "RO"),
        (25, 31, "RESERVED", "RO"),
    ]),
    0xE04: ("PMRCTL", 4, [
        (0, 0, "EN", "RW"),
        (1, 31, "RESERVED", "RO"),
    ]),
    0xE08: ("PMRSTS", 4, [
        (0, 7, "ERR", "RO"),
        (8, 8, "NRDY", "RO"),
        (9, 11, "HSTS", "RO"),
        (12, 12, "CBAI", "RO"),
        (13, 31, "RESERVED", "RO"),
    ]),
    0xE0C: ("PMREBS", 4, [
        (0, 3, "PMRSZU", "RO"),
        (4, 4, "RBB", "RO"),
        (5, 7, "RESERVED", "RO"),
        (8, 31, "PMRWBZ", "RO"),
    ]),
    0xE10: ("PMRSWTP", 4, [
        (0, 3, "PMRSWTU", "RO"),
        (4, 7, "RESERVED", "RO"),
        (8, 31, "PMRSWTV", "RO"),
    ]),
    0xE14: ("PMRMSCL", 4, [
        (0, 0, "RESERVED", "RO"),
        (1, 1, "CMSE", "RW"),
        (2, 11, "RESERVED", "RO"),
        (12, 31, "CBA", "RW"),
    ]),
    0xE18: ("PMRMSCU", 4, [
        (0, 31, "CBA", "RW"),
    ]),
}

# Registers that are write-only: reading them back is not meaningful.
WRITE_ONLY_REGS = {"INTMC", "NSSR"}

# Registers whose writes can disrupt device operation or persistent
# state. The guarded write path refuses these without an explicit
# confirmation (interactive prompt or --yes).
DANGEROUS_REGS = {
    "CC", "CSTS", "NSSR", "NSSD", "INTMS", "INTMC", "BPRSEL",
    "BPMBL", "CMBMSC", "PMRCTL", "PMRMSCL", "PMRMSCU",
}

# NVM Subsystem Reset: writing this magic value (0x4E564D65, the
# ASCII string "NVMe" read MSB-first) to NSSR.NSSRC triggers a
# subsystem reset when CAP.NSSRS=1. See NVMe Base Specification,
# NSSR register.
NSSR_MAGIC = 0x4E564D65

# NVM Subsystem Shutdown (NSSD.NSSC) magic values: "Nrml" for a
# normal shutdown, "Abpt" for an abrupt shutdown (MSB-first ASCII).
NSSD_NORMAL_MAGIC = 0x4E726D6C
NSSD_ABRUPT_MAGIC = 0x41627074

# Doorbell registers start at BAR0 offset 0x1000; SQyTDBL is at
# 0x1000 + 2y * stride, CQyHDBL at 0x1000 + (2y+1) * stride, where
# stride = 2^(2+CAP.DSTRD) bytes.
DOORBELL_BASE = 0x1000

# Smallest BAR0 mapping this tool can fully decode (through PMRMSCU
# at 0xE18). Real BAR0s are far larger; anything smaller is a
# configuration error and is reported as such.
MIN_BAR0_SIZE = 0xE1C

SNAPSHOT_SCHEMA = "simpleNVMe-snapshot/1"
DIFF_SCHEMA = "simpleNVMe-diff/1"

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

BRS_TEXT = {
    0: "No Boot Partition read operation requested",
    1: "Boot Partition read in progress",
    2: "Boot Partition read completed successfully",
    3: "Error completing Boot Partition read",
}

PMR_HSTS_TEXT = {
    0: "Normal operation",
    1: "Restore error (contents may not have been restored correctly)",
    2: "Read only",
    3: "Unreliable",
}

# CC fields editable by name through the `cc` subcommand
# (lowercase name -> canonical field name).
CC_EDITABLE_FIELDS = {
    "en": "EN", "css": "CSS", "mps": "MPS", "ams": "AMS",
    "shn": "SHN", "iosqes": "IOSQES", "iocqes": "IOCQES",
    "crime": "CRIME",
}

_BDF_RE = re.compile(
    r"^(?:(?P<domain>[0-9a-fA-F]{4}):)?"
    r"(?P<bus>[0-9a-fA-F]{2}):(?P<dev>[0-9a-fA-F]{2})\.(?P<func>[0-9a-fA-F])$"
)


# ---------------------------------------------------------------------------
# Field tables, decoding helpers
# ---------------------------------------------------------------------------

def validate_field_tables(regs=None):
    """Check field tables for overlaps / out-of-range bits.

    Returns a list of problem strings (empty when the tables are
    well-formed). Pure; used by the unit tests as a self-check so a
    future table edit cannot silently break decoding.
    """
    if regs is None:
        regs = NVME_REGS
    problems = []
    seen_names = set()
    for off, (name, size, fields) in sorted(regs.items()):
        if name in seen_names:
            problems.append(f"duplicate register name {name}")
        seen_names.add(name)
        if size not in (4, 8):
            problems.append(f"{name}: unsupported size {size}")
        prev_hi = -1
        for (lo, hi, fname, acc) in fields:
            if lo < 0 or hi < lo or hi >= size * 8:
                problems.append(
                    f"{name}.{fname}: bits {hi}:{lo} outside "
                    f"{size * 8}-bit register")
            if lo <= prev_hi:
                problems.append(
                    f"{name}.{fname}: bits {hi}:{lo} overlap or are "
                    f"out of order (previous field ended at {prev_hi})")
            if acc not in ("RO", "RW", "WO", "RWC"):
                problems.append(f"{name}.{fname}: bad access {acc!r}")
            prev_hi = hi
    return problems


def _reg_entry(name):
    """Return (offset, size, fields) for a register name."""
    for off, (reg_name, size, fields) in NVME_REGS.items():
        if reg_name == name:
            return off, size, fields
    raise KeyError(name)


def reg_is_read_only(name):
    """True when every field of the register is RO."""
    _off, _size, fields = _reg_entry(name)
    return all(acc == "RO" for (_lo, _hi, _fname, acc) in fields)


def reg_is_dangerous(name):
    """True for registers guarded by the dangerous-write policy."""
    return name in DANGEROUS_REGS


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
    """Controller Memory Buffer size in bytes from a CMBSZ value.

    NVMe 2.x layout: SZU is bits 11:8 (0=4KiB ... 6=64GiB, x16 per
    step; 7-15 reserved), SZ is bits 31:12.
    """
    szu = (cmbsz_val >> 8) & 0xF
    sz = (cmbsz_val >> 12) & 0xFFFFF
    if szu > 6:
        raise ValueError(f"CMBSZ.SZU={szu} is a reserved size unit")
    return sz << (12 + 4 * szu)


def _cmb_unit_bytes(cmbsz_val):
    szu = (cmbsz_val >> 8) & 0xF
    if szu > 6:
        return None
    return 1 << (12 + 4 * szu)


def elasticity_size_bytes(base, units):
    """Elasticity buffer size (CMBEBS/PMREBS): base x unit.

    Units: 0=bytes, 1=KiB, 2=MiB, 3=GiB; 4-15 are reserved and
    raise ValueError.
    """
    if units > 3:
        raise ValueError(f"elasticity size unit {units} is reserved")
    return base << (10 * units)


def throughput_bytes_per_sec(value, units):
    """Sustained write throughput (CMBSWTP/PMRSWTP) in bytes/second."""
    if units > 3:
        raise ValueError(f"throughput unit {units} is reserved")
    return value << (10 * units)


def _reg_note(name, val, decoded):
    """Optional human-readable annotation line for a register."""
    if name == "CAP":
        mqes = field_value(decoded, "MQES")
        timeout_ms = field_value(decoded, "TO") * 500
        stride = doorbell_stride(field_value(decoded, "DSTRD"))
        return (f"MQES+1 = {mqes + 1} entries, TO = {timeout_ms} ms, "
                f"doorbell stride = {stride} bytes")
    if name == "VS":
        return f"Version {format_version(val)}"
    if name == "CC":
        sq_entry = 1 << field_value(decoded, "IOSQES")
        cq_entry = 1 << field_value(decoded, "IOCQES")
        mps_bytes = 1 << (12 + field_value(decoded, "MPS"))
        return (f"SQ entry = {sq_entry} bytes, CQ entry = {cq_entry} "
                f"bytes, MPS = {mps_bytes} bytes")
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
        return f"BAR{bir}, OFST = {ofst} (x CMBSZ size unit)"
    if name == "CMBSZ":
        try:
            return f"CMB size = {cmb_size_bytes(val)} bytes"
        except ValueError as exc:
            return f"CMB size: {exc}"
    if name == "BPINFO":
        bpsz = field_value(decoded, "BPSZ")
        brs = field_value(decoded, "BRS")
        return (f"Boot Partition size = {bpsz * 128} KiB, "
                f"BRS: {BRS_TEXT.get(brs, 'Reserved')}")
    if name == "BPRSEL":
        return (f"Read offset = {field_value(decoded, 'BPROF') * 4} KiB, "
                f"read size = {field_value(decoded, 'BPRSZ') * 4} KiB")
    if name == "BPMBL":
        return f"Base address 0x{val & ~0xFFF:016X}"
    if name == "CMBMSC":
        return (f"CBA = 0x{val & ~0xFFF:016X}, "
                f"CRE = {field_value(decoded, 'CRE')}, "
                f"CMSE = {field_value(decoded, 'CMSE')}")
    if name == "CMBSTS":
        cbai = field_value(decoded, "CBAI")
        return ("Controller Base Address Invalid" if cbai
                else "Controller Base Address valid")
    if name == "CMBEBS":
        try:
            size = elasticity_size_bytes(
                field_value(decoded, "CMBWBZ"),
                field_value(decoded, "CMBSZU"))
            return f"CMB elasticity buffer = {size} bytes"
        except ValueError as exc:
            return f"CMB elasticity buffer: {exc}"
    if name == "CMBSWTP":
        try:
            rate = throughput_bytes_per_sec(
                field_value(decoded, "CMBSWTV"),
                field_value(decoded, "CMBSWTU"))
            return f"CMB sustained write throughput = {rate} bytes/s"
        except ValueError as exc:
            return f"CMB sustained write throughput: {exc}"
    if name == "NSSD":
        return ("Write 0x4E726D6C (\"Nrml\") for normal or "
                "0x41627074 (\"Abpt\") for abrupt subsystem shutdown; "
                "reads return 0")
    if name == "CRTO":
        crwmt = field_value(decoded, "CRWMT") * 0.5
        crimt = field_value(decoded, "CRIMT") * 0.5
        return f"CRWMT = {crwmt:g} s, CRIMT = {crimt:g} s"
    if name == "PMRCAP":
        tu = field_value(decoded, "PMRTU")
        tu_text = {0: "500 ms", 1: "minutes"}.get(tu, "reserved")
        return (f"BAR{field_value(decoded, 'BIR')}, PMRTO = "
                f"{field_value(decoded, 'PMRTO')} x {tu_text}")
    if name == "PMRSTS":
        hsts = field_value(decoded, "HSTS")
        return f"HSTS: {PMR_HSTS_TEXT.get(hsts, 'Reserved')}"
    if name == "PMREBS":
        try:
            size = elasticity_size_bytes(
                field_value(decoded, "PMRWBZ"),
                field_value(decoded, "PMRSZU"))
            return f"PMR elasticity buffer = {size} bytes"
        except ValueError as exc:
            return f"PMR elasticity buffer: {exc}"
    if name == "PMRSWTP":
        try:
            rate = throughput_bytes_per_sec(
                field_value(decoded, "PMRSWTV"),
                field_value(decoded, "PMRSWTU"))
            return f"PMR sustained write throughput = {rate} bytes/s"
        except ValueError as exc:
            return f"PMR sustained write throughput: {exc}"
    if name in ("PMRMSCL", "PMRMSCU"):
        return "PMR controller base address is split across PMRMSCL/PMRMSCU"
    return None


def _apply_cross_notes(registers):
    """Fill notes that need more than one register (CMBLOC offset)."""
    cmbloc = registers.get("CMBLOC")
    cmbsz = registers.get("CMBSZ")
    if cmbloc and cmbsz and cmbloc.get("raw") is not None \
            and cmbsz.get("raw") is not None:
        unit = _cmb_unit_bytes(cmbsz["raw"])
        if unit is not None:
            fields = {f["name"]: f["value"] for f in cmbloc["fields"]}
            offset = fields.get("OFST", 0) * unit
            cmbloc["note"] = (f"BAR{fields.get('BIR', 0)} "
                              f"offset 0x{offset:X}")


# ---------------------------------------------------------------------------
# Doorbells
# ---------------------------------------------------------------------------

def doorbell_stride(dstrd):
    """Doorbell stride in bytes for a CAP.DSTRD value (0-15)."""
    if not isinstance(dstrd, int) or not 0 <= dstrd <= 15:
        raise ValueError(f"DSTRD must be an integer in 0..15, got {dstrd!r}")
    return 1 << (2 + dstrd)


def _check_qid(qid):
    if not isinstance(qid, int) or not 0 <= qid <= 0xFFFF:
        raise ValueError(f"queue ID must be an integer in 0..65535, "
                         f"got {qid!r}")


def sq_doorbell_offset(qid, dstrd):
    """BAR0 offset of SQyTDBL (submission queue y tail doorbell)."""
    _check_qid(qid)
    return DOORBELL_BASE + (2 * qid) * doorbell_stride(dstrd)


def cq_doorbell_offset(qid, dstrd):
    """BAR0 offset of CQyHDBL (completion queue y head doorbell)."""
    _check_qid(qid)
    return DOORBELL_BASE + (2 * qid + 1) * doorbell_stride(dstrd)


def doorbell_offsets(qid, dstrd):
    """Return {'qid', 'dstrd', 'stride', 'sq_offset', 'cq_offset'}."""
    return {
        "qid": qid,
        "dstrd": dstrd,
        "stride": doorbell_stride(dstrd),
        "sq_offset": sq_doorbell_offset(qid, dstrd),
        "cq_offset": cq_doorbell_offset(qid, dstrd),
    }


def decode_doorbell_offset(offset, dstrd):
    """Decode a BAR0 offset into (kind, qid) or None.

    kind is "SQ" (SQyTDBL) or "CQ" (CQyHDBL). Returns None when the
    offset is below the doorbell region, not stride-aligned, or
    names a queue ID above 65535.
    """
    stride = doorbell_stride(dstrd)
    if not isinstance(offset, int) or offset < DOORBELL_BASE:
        return None
    rel = offset - DOORBELL_BASE
    if rel % stride != 0:
        return None
    index = rel // stride
    qid = index // 2
    if qid > 0xFFFF:
        return None
    return ("SQ" if index % 2 == 0 else "CQ", qid)


def decode_sq_doorbell_value(value):
    """Decode an SQyTDBL value: SQT is bits 15:0, rest reserved."""
    if not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"doorbell value 0x{value:X} does not fit in 32 bits")
    return {"SQT": value & 0xFFFF, "RESERVED": (value >> 16) & 0xFFFF}


def decode_cq_doorbell_value(value):
    """Decode a CQyHDBL value: CQH is bits 15:0, rest reserved."""
    if not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"doorbell value 0x{value:X} does not fit in 32 bits")
    return {"CQH": value & 0xFFFF, "RESERVED": (value >> 16) & 0xFFFF}


# ---------------------------------------------------------------------------
# Register access primitives
# ---------------------------------------------------------------------------

def read_reg(mem, offset, size):
    """Read one little-endian register from the mapped BAR0."""
    if offset < 0 or offset + size > len(mem):
        raise ValueError(
            f"register at 0x{offset:X} ({size} bytes) outside mapped BAR0 "
            f"(mapped size 0x{len(mem):X} bytes)")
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

    ``mem`` must be a writable mapping (write paths only; the dump
    and snapshot paths open BAR0 read-only). The value is
    range-checked against the register width before anything is
    written.

    The store goes through struct.pack_into on the mapping's
    buffer when available: pack_into's standard-format ("<I"/"<Q")
    packing stores byte-by-byte, which PCIe byte enables make
    safe on real controllers and which lands correctly on QEMU
    8.2's NVMe MMIO emulation. Wide single stores (memcpy-style
    mmap.write / slice assignment) are mishandled there: a
    4-byte AQA write loses its high half and 8-byte ASQ/ACQ
    writes come back masked (QEMU guest-verified 2026-12-19).
    Objects without a writable buffer (test doubles, offline
    images) fall back to seek/write.
    """
    if offset < 0 or offset + size > len(mem):
        raise ValueError(
            f"register at 0x{offset:X} ({size} bytes) outside mapped BAR0 "
            f"(mapped size 0x{len(mem):X} bytes)")
    if size == 4:
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError(f"value 0x{value:X} does not fit in 32 bits")
        fmt = "<I"
    elif size == 8:
        if not 0 <= value <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError(f"value 0x{value:X} does not fit in 64 bits")
        fmt = "<Q"
    else:
        raise ValueError("Unsupported size")
    try:
        view = memoryview(mem)
    except TypeError:
        view = None
    if view is not None:
        if view.readonly:
            raise IOError(f"BAR0 mapping at 0x{offset:X} is read-only")
        struct.pack_into(fmt, view, offset, value)
        return
    data = struct.pack(fmt, value)
    mem.seek(offset)
    written = mem.write(data)
    if written is not None and written != size:
        raise IOError(
            f"short write at 0x{offset:X}: wrote {written} of {size} bytes")


def read_named_reg(mem, name):
    """Read one register by name (e.g. 'CC')."""
    off, size, _fields = _reg_entry(name)
    return read_reg(mem, off, size)


def write_named_reg(mem, name, value):
    """Write one register by name (e.g. 'CC'). Low-level: no policy."""
    off, size, _fields = _reg_entry(name)
    write_reg(mem, off, size, value)


class RegisterWriteError(PermissionError):
    """A guarded register write was refused by policy."""


def write_register_checked(mem, name, value, confirm=False, verify=True):
    """Write a register under the safety policy.

    Refuses read-only registers outright, and refuses dangerous
    registers unless ``confirm`` is True (the CLI sets it only after
    an interactive confirmation or --yes). The value is
    range-checked against the register width. For readable
    registers the write is verified by reading back (masked to the
    writable fields, since controllers may clear reserved bits);
    a mismatch raises RegisterWriteError. Returns the read-back
    value, or None for write-only registers.
    """
    name = name.upper()
    off, size, fields = _reg_entry(name)
    if reg_is_read_only(name):
        raise RegisterWriteError(
            f"{name} is read-only; refusing to write it")
    if reg_is_dangerous(name) and not confirm:
        raise RegisterWriteError(
            f"{name} is a dangerous register; explicit confirmation "
            f"is required (interactive prompt or --yes)")
    write_reg(mem, off, size, value)
    if name in WRITE_ONLY_REGS or not verify:
        return None
    readback = read_reg(mem, off, size)
    writable_mask = 0
    for (lo, hi, _fname, acc) in fields:
        if acc in ("RW", "WO"):
            writable_mask |= ((1 << (hi - lo + 1)) - 1) << lo
    if (readback & writable_mask) != (value & writable_mask):
        raise RegisterWriteError(
            f"{name} write verification failed: wrote 0x{value:X}, "
            f"read back 0x{readback:X} (writable-field mask "
            f"0x{writable_mask:X})")
    return readback


class MemoryImage:
    """Bytes-backed BAR0 image for offline decoding.

    Supports the len/seek/read surface collect_registers uses.
    Writes raise PermissionError: an offline image is never a
    substitute for hardware on write paths.
    """

    def __init__(self, data):
        self._data = bytes(data)
        self._pos = 0

    def __len__(self):
        return len(self._data)

    def seek(self, offset):
        if offset < 0:
            raise ValueError("negative seek offset")
        self._pos = offset

    def read(self, size):
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def write(self, data):
        raise PermissionError("offline BAR0 image is read-only")


def collect_registers(mem, allow_partial=False):
    """Read and decode every Controller Register from ``mem``.

    Returns an ordered dict name -> register record with keys
    offset, size, raw (None for write-only/missing registers),
    skipped, missing, fields (list of decoded field dicts) and
    note. With allow_partial=False (live hardware) a mapping too
    small to cover every register raises ValueError with a clear
    message; with allow_partial=True (offline images) registers
    outside the image are marked missing instead.
    """
    needed = max(off + size for off, (_n, size, _f) in NVME_REGS.items())
    if len(mem) < needed and not allow_partial:
        raise ValueError(
            f"BAR0 mapping too small: {len(mem)} bytes mapped, need at "
            f"least {needed} bytes (0x{needed:X}) to decode all "
            f"controller registers; BAR0 may be misconfigured")
    registers = {}
    for off, (name, size, fields) in NVME_REGS.items():
        if name in WRITE_ONLY_REGS:
            registers[name] = {
                "offset": off, "size": size, "raw": None,
                "skipped": True, "missing": False, "fields": [],
                "note": None,
            }
            continue
        if off + size > len(mem):
            registers[name] = {
                "offset": off, "size": size, "raw": None,
                "skipped": False, "missing": True, "fields": [],
                "note": "outside image (truncated)",
            }
            continue
        val = read_reg(mem, off, size)
        decoded = decode_reg(val, fields)
        registers[name] = {
            "offset": off, "size": size, "raw": val, "skipped": False,
            "missing": False,
            "fields": [
                {"name": fname, "lo": lo, "hi": hi,
                 "access": acc, "value": fval}
                for (lo, hi, fname, acc, fval) in decoded
            ],
            "note": _reg_note(name, val, decoded),
        }
    _apply_cross_notes(registers)
    return registers


def format_dump(registers):
    """Format collected registers as the human-readable dump text."""
    lines = []
    for name, rec in registers.items():
        off = rec["offset"]
        if rec.get("missing"):
            lines.append(
                f"[0x{off:02X}] [{name}] : "
                f"(missing - {rec.get('note') or 'not available'})")
            continue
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
# Snapshot / diff / offline decode
# ---------------------------------------------------------------------------

def build_snapshot(bdf, registers, timestamp=None):
    """Build a JSON-serializable snapshot dict from collected registers.

    Schema "simpleNVMe-snapshot/1":
      bdf        canonical PCI BDF string
      timestamp  ISO 8601 UTC timestamp of the capture
      registers  name -> {offset, size, raw, raw_hex, skipped,
                          missing, note,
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
            "missing": rec.get("missing", False),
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


def _validate_snapshot_data(data, path):
    """Validate snapshot structure; raise ValueError with specifics."""
    if not isinstance(data, dict):
        raise ValueError(f"{path}: snapshot top level is not a JSON object")
    schema = data.get("schema")
    if schema is not None and not (
            isinstance(schema, str)
            and schema.startswith("simpleNVMe-snapshot/")):
        raise ValueError(
            f"{path}: unexpected snapshot schema {schema!r} "
            f"(expected {SNAPSHOT_SCHEMA!r})")
    regs = data.get("registers")
    if not isinstance(regs, dict):
        raise ValueError(
            f"{path}: not a simpleNVMe snapshot "
            f"(missing 'registers' object)")
    for name, rec in regs.items():
        if not isinstance(rec, dict):
            raise ValueError(
                f"{path}: register {name!r} record is not an object")
        size = rec.get("size", 4)
        if size not in (4, 8):
            raise ValueError(
                f"{path}: register {name!r} has invalid size {size!r}")
        offset = rec.get("offset")
        if offset is not None and (not isinstance(offset, int)
                                   or offset < 0):
            raise ValueError(
                f"{path}: register {name!r} has invalid offset "
                f"{offset!r}")
        raw = rec.get("raw")
        if raw is not None:
            if not isinstance(raw, int) or isinstance(raw, bool):
                raise ValueError(
                    f"{path}: register {name!r} raw value {raw!r} "
                    f"is not an integer")
            if not 0 <= raw < (1 << (size * 8)):
                raise ValueError(
                    f"{path}: register {name!r} raw value 0x{raw:X} "
                    f"does not fit in {size} bytes")
        fields = rec.get("fields", [])
        if not isinstance(fields, list):
            raise ValueError(
                f"{path}: register {name!r} fields is not a list")
        for field in fields:
            if not isinstance(field, dict) \
                    or not isinstance(field.get("name"), str) \
                    or not isinstance(field.get("lo"), int) \
                    or not isinstance(field.get("hi"), int) \
                    or not isinstance(field.get("value"), int):
                raise ValueError(
                    f"{path}: register {name!r} has a malformed "
                    f"field record: {field!r}")
    return data


def load_snapshot(path):
    """Load and validate a snapshot JSON file.

    Truncated or malformed files raise ValueError with a specific
    message (JSON line/column for syntax errors) instead of a raw
    traceback.
    """
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{path}: invalid JSON at line {exc.lineno} column "
            f"{exc.colno}: {exc.msg} (file may be truncated)") from exc
    return _validate_snapshot_data(data, path)


def registers_from_snapshot(snapshot):
    """Rebuild register records from a snapshot's raw values.

    Fields are re-decoded from the raw values with the current
    field tables, so a snapshot written by an older version (or
    with tampered field records) still decodes correctly.
    Registers absent from the snapshot are marked missing.
    Returns (registers, warnings).
    """
    snap_regs = snapshot.get("registers", {})
    registers = {}
    warnings = []
    known = {name for (_off, (name, _s, _f)) in NVME_REGS.items()}
    for name in snap_regs:
        if name not in known:
            warnings.append(f"unknown register {name!r} in snapshot ignored")
    for off, (name, size, fields) in NVME_REGS.items():
        rec = snap_regs.get(name)
        if name in WRITE_ONLY_REGS:
            registers[name] = {
                "offset": off, "size": size, "raw": None,
                "skipped": True, "missing": False, "fields": [],
                "note": None,
            }
            continue
        if rec is None or rec.get("raw") is None:
            registers[name] = {
                "offset": off, "size": size, "raw": None,
                "skipped": False, "missing": True, "fields": [],
                "note": "not present in snapshot",
            }
            warnings.append(f"register {name} not present in snapshot")
            continue
        val = rec["raw"]
        decoded = decode_reg(val, fields)
        registers[name] = {
            "offset": off, "size": size, "raw": val, "skipped": False,
            "missing": False,
            "fields": [
                {"name": fname, "lo": lo, "hi": hi,
                 "access": acc, "value": fval}
                for (lo, hi, fname, acc, fval) in decoded
            ],
            "note": _reg_note(name, val, decoded),
        }
    _apply_cross_notes(registers)
    return registers, warnings


def diff_snapshots(old, new):
    """Compare two snapshot dicts; return a list of change records.

    Each record: {register, offset, size, old_raw, new_raw,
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
                "size": present.get("size", 4),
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
            "size": new_rec.get("size", old_rec.get("size", 4)),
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
        size_hint = change.get("size", 4)
        if change.get("missing"):
            side = change["missing"]
            lines.append(
                f"[{off_text}] {change['register']}: present only in "
                f"{'new' if side == 'old' else 'old'} snapshot "
                f"(old={_fmt_raw(change['old_raw'], size_hint)}, "
                f"new={_fmt_raw(change['new_raw'], size_hint)})")
            continue
        lines.append(
            f"[{off_text}] {change['register']}: "
            f"{_fmt_raw(change['old_raw'], size_hint)} -> "
            f"{_fmt_raw(change['new_raw'], size_hint)}")
        for field in change["fields"]:
            old_v = field["old"]
            new_v = field["new"]
            old_text = f"0x{old_v:X}" if isinstance(old_v, int) else "(none)"
            new_text = f"0x{new_v:X}" if isinstance(new_v, int) else "(none)"
            lines.append(
                f"         -- [{field['hi']}:{field['lo']}] "
                f"{field['name']} : {old_text} -> {new_text}")
    return "\n".join(lines) + "\n"


def diff_to_json(changes, old_label="old", new_label="new"):
    """Serialize diff changes as a stable JSON document."""
    return json.dumps({
        "schema": DIFF_SCHEMA,
        "old": old_label,
        "new": new_label,
        "change_count": len(changes),
        "changes": changes,
    }, indent=2, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# Info summary
# ---------------------------------------------------------------------------

def _raw_of(registers, name):
    rec = registers.get(name)
    if rec is None or rec.get("missing") or rec.get("skipped"):
        return None
    return rec.get("raw")


def _fields_of(registers, name):
    rec = registers.get(name)
    if rec is None:
        return {}
    return {f["name"]: f["value"] for f in rec.get("fields", [])}


def build_info(registers):
    """Build a summary dict from collected registers (pure)."""
    cap = _fields_of(registers, "CAP")
    cc = _fields_of(registers, "CC")
    csts = _fields_of(registers, "CSTS")
    aqa = _fields_of(registers, "AQA")
    vs_raw = _raw_of(registers, "VS")
    info = {
        "version": format_version(vs_raw) if vs_raw is not None else None,
        "mqes_entries": (cap["MQES"] + 1) if "MQES" in cap else None,
        "cap_timeout_ms": cap["TO"] * 500 if "TO" in cap else None,
        "doorbell_stride_bytes": (
            doorbell_stride(cap["DSTRD"]) if "DSTRD" in cap else None),
        "mps_min_bytes": (1 << (12 + cap["MPSMIN"])
                          if "MPSMIN" in cap else None),
        "mps_max_bytes": (1 << (12 + cap["MPSMAX"])
                          if "MPSMAX" in cap else None),
        "css": cap.get("CSS"),
        "nssrs": cap.get("NSSRS"),
        "nsss": cap.get("NSSS"),
        "cmbs": cap.get("CMBS"),
        "pmrs": cap.get("PMRS"),
        "bps": cap.get("BPS"),
        "crto": None,
        "cc": None,
        "csts": None,
        "admin_queues": None,
        "cmb": None,
        "pmr": None,
        "doorbells_q0": None,
    }
    crto = _fields_of(registers, "CRTO")
    if crto:
        info["crto"] = {
            "crwmt_s": crto.get("CRWMT", 0) * 0.5,
            "crimt_s": crto.get("CRIMT", 0) * 0.5,
        }
    if cc:
        info["cc"] = {
            "en": cc.get("EN"), "css": cc.get("CSS"),
            "mps_bytes": 1 << (12 + cc.get("MPS", 0)),
            "ams": cc.get("AMS"), "shn": cc.get("SHN"),
            "iosqes": cc.get("IOSQES"), "iocqes": cc.get("IOCQES"),
            "crime": cc.get("CRIME"),
        }
    if csts:
        info["csts"] = {
            "rdy": csts.get("RDY"), "cfs": csts.get("CFS"),
            "shst": csts.get("SHST"),
            "shst_text": shst_text(csts.get("SHST", 0)),
            "nssro": csts.get("NSSRO"), "pp": csts.get("PP"),
            "st": csts.get("ST"),
        }
    asq_raw = _raw_of(registers, "ASQ")
    acq_raw = _raw_of(registers, "ACQ")
    if aqa or asq_raw is not None:
        info["admin_queues"] = {
            "asq_entries": aqa.get("ASQS", 0) + 1 if aqa else None,
            "acq_entries": aqa.get("ACQS", 0) + 1 if aqa else None,
            "asq_base": (asq_raw & ~0xFFF) if asq_raw is not None else None,
            "acq_base": (acq_raw & ~0xFFF) if acq_raw is not None else None,
        }
    cmbsz_raw = _raw_of(registers, "CMBSZ")
    cmbloc = _fields_of(registers, "CMBLOC")
    if cap.get("CMBS") is not None:
        cmb = {"supported": bool(cap.get("CMBS")), "size_bytes": None,
               "bar": cmbloc.get("BIR"), "offset_bytes": None}
        if cmbsz_raw is not None:
            try:
                cmb["size_bytes"] = cmb_size_bytes(cmbsz_raw)
            except ValueError:
                cmb["size_bytes"] = None
            unit = _cmb_unit_bytes(cmbsz_raw)
            if unit is not None and "OFST" in cmbloc:
                cmb["offset_bytes"] = cmbloc["OFST"] * unit
        info["cmb"] = cmb
    pmrcap = _fields_of(registers, "PMRCAP")
    if cap.get("PMRS") is not None:
        info["pmr"] = {
            "supported": bool(cap.get("PMRS")),
            "bar": pmrcap.get("BIR"),
            "cmss": pmrcap.get("CMSS"),
        }
    if "DSTRD" in cap:
        info["doorbells_q0"] = doorbell_offsets(0, cap["DSTRD"])
    return info


def format_info(info, bdf=None):
    """Format build_info() output as human-readable text."""
    lines = []
    if bdf:
        lines.append(f"NVMe controller {bdf}")
    lines.append(f"Version: {info['version']}")
    lines.append(f"MQES: {info['mqes_entries']} entries max per queue")
    lines.append(f"CAP.TO: {info['cap_timeout_ms']} ms")
    if info["crto"]:
        lines.append(f"CRTO: CRWMT {info['crto']['crwmt_s']:g} s, "
                     f"CRIMT {info['crto']['crimt_s']:g} s")
    lines.append(f"Doorbell stride: {info['doorbell_stride_bytes']} bytes")
    lines.append(f"MPS range: {info['mps_min_bytes']}.."
                 f"{info['mps_max_bytes']} bytes")
    lines.append(f"Features: NSSRS={info['nssrs']} NSSS={info['nsss']} "
                 f"CMBS={info['cmbs']} PMRS={info['pmrs']} "
                 f"BPS={info['bps']}")
    if info["cc"]:
        cc = info["cc"]
        lines.append(f"CC: EN={cc['en']} CSS={cc['css']} "
                     f"MPS={cc['mps_bytes']} AMS={cc['ams']} "
                     f"SHN={cc['shn']} IOSQES={cc['iosqes']} "
                     f"IOCQES={cc['iocqes']} CRIME={cc['crime']}")
    if info["csts"]:
        c = info["csts"]
        lines.append(f"CSTS: RDY={c['rdy']} CFS={c['cfs']} "
                     f"SHST={c['shst']} ({c['shst_text']}) "
                     f"NSSRO={c['nssro']}")
    if info["admin_queues"]:
        q = info["admin_queues"]
        asq = (f"0x{q['asq_base']:X}" if q["asq_base"] is not None
               else "?")
        acq = (f"0x{q['acq_base']:X}" if q["acq_base"] is not None
               else "?")
        lines.append(f"Admin queues: ASQ {q['asq_entries']} entries @ "
                     f"{asq}, ACQ {q['acq_entries']} entries @ {acq}")
    if info["cmb"]:
        cmb = info["cmb"]
        lines.append(f"CMB: supported={cmb['supported']} "
                     f"size={cmb['size_bytes']} BAR{cmb['bar']} "
                     f"offset={cmb['offset_bytes']}")
    if info["pmr"]:
        pmr = info["pmr"]
        lines.append(f"PMR: supported={pmr['supported']} "
                     f"BAR{pmr['bar']} CMSS={pmr['cmss']}")
    if info["doorbells_q0"]:
        d = info["doorbells_q0"]
        lines.append(f"Doorbell Q0: SQ0TDBL @ 0x{d['sq_offset']:X}, "
                     f"CQ0HDBL @ 0x{d['cq_offset']:X}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CC field editing and validation
# ---------------------------------------------------------------------------

def parse_int_value(text):
    """Parse an integer written as decimal or 0x-prefixed hex."""
    if isinstance(text, int):
        return text
    s = str(text).strip()
    if not s:
        raise ValueError("empty integer value")
    try:
        value = int(s, 0)
    except ValueError:
        raise ValueError(
            f"invalid integer {text!r} (expected decimal or 0x hex)"
        ) from None
    if value < 0:
        raise ValueError(f"integer value must not be negative: {text!r}")
    return value


def parse_field_assignments(text):
    """Parse 'css=0,iosqes=6' into {canonical_field: int_value}."""
    updates = {}
    if text is None or not str(text).strip():
        raise ValueError("no field assignments given")
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(
                f"invalid field assignment {part!r} (expected name=value)")
        name, _eq, raw = part.partition("=")
        key = name.strip().lower()
        if key not in CC_EDITABLE_FIELDS:
            raise ValueError(
                f"unknown CC field {name.strip()!r} (editable: "
                f"{', '.join(sorted(CC_EDITABLE_FIELDS))})")
        updates[CC_EDITABLE_FIELDS[key]] = parse_int_value(raw)
    if not updates:
        raise ValueError("no field assignments given")
    return updates


def cc_with_fields(cc_val, updates):
    """Return cc_val with named fields replaced (pure RMW helper).

    ``updates`` maps canonical CC field names (EN, CSS, ...) to
    values. Reserved fields and out-of-width values raise
    ValueError.
    """
    _off, _size, fields = _reg_entry("CC")
    by_name = {fname: (lo, hi, acc)
               for (lo, hi, fname, acc) in fields}
    result = cc_val
    for name, value in updates.items():
        canon = CC_EDITABLE_FIELDS.get(str(name).lower(), name)
        if canon not in by_name or canon == "RESERVED":
            raise ValueError(f"CC field {name!r} is not editable")
        lo, hi, _acc = by_name[canon]
        width = hi - lo + 1
        if not isinstance(value, int) or not 0 <= value < (1 << width):
            raise ValueError(
                f"CC.{canon} value {value!r} does not fit in "
                f"{width} bits (0..{(1 << width) - 1})")
        mask = ((1 << width) - 1) << lo
        result = (result & ~mask) | (value << lo)
    return result


def validate_cc(cc_val, cap_val):
    """Validate a CC value against CAP. Returns {problems, warnings}.

    Problems are configurations a spec-compliant controller must
    reject or that cannot work (MPS outside the CAP range, SHN=3,
    entry sizes below the required 64/16 bytes, unsupported CSS /
    AMS selections). Warnings are legal but noteworthy settings.
    """
    _o, _s, cc_fields = _reg_entry("CC")
    _o, _s, cap_fields = _reg_entry("CAP")
    cc = {fname: fval for (_l, _h, fname, _a, fval)
          in decode_reg(cc_val, cc_fields)}
    cap = {fname: fval for (_l, _h, fname, _a, fval)
           in decode_reg(cap_val, cap_fields)}
    problems = []
    warnings = []
    if not cap["MPSMIN"] <= cc["MPS"] <= cap["MPSMAX"]:
        problems.append(
            f"CC.MPS={cc['MPS']} outside CAP range "
            f"MPSMIN={cap['MPSMIN']}..MPSMAX={cap['MPSMAX']}")
    if cc["SHN"] == 3:
        problems.append("CC.SHN=3 is reserved")
    if cc["IOSQES"] < 6:
        problems.append(
            f"CC.IOSQES={cc['IOSQES']} below the required minimum 6 "
            f"(64-byte SQ entries)")
    if cc["IOCQES"] < 4:
        problems.append(
            f"CC.IOCQES={cc['IOCQES']} below the required minimum 4 "
            f"(16-byte CQ entries)")
    css = cc["CSS"]
    if css == 0 and not (cap["CSS"] & 0x1):
        problems.append(
            "CC.CSS=0 (NVM Command Set) but CAP.CSS bit 0 is clear")
    elif css == 6 and not (cap["CSS"] & (1 << 6)):
        problems.append(
            "CC.CSS=6 (I/O Command Set profile) but CAP.CSS bit 6 "
            "is clear")
    elif css not in (0, 6):
        warnings.append(
            f"CC.CSS={css} is a reserved command-set selection")
    ams = cc["AMS"]
    if ams == 1 and not (cap["AMS"] & 0x1):
        problems.append(
            "CC.AMS=1 (Weighted Round Robin) not supported by CAP.AMS")
    elif ams == 2 and not (cap["AMS"] & 0x2):
        problems.append(
            "CC.AMS=2 (Vendor Specific) not supported by CAP.AMS")
    elif ams > 2:
        problems.append(f"CC.AMS={ams} is reserved")
    if cc["CRIME"] and not cap["CRIMS"]:
        problems.append(
            "CC.CRIME=1 but CAP.CRIMS=0 (Controller Ready Independent "
            "of Media not supported)")
    if cc["EN"] == 0:
        warnings.append("CC.EN=0: controller is disabled")
    return {"problems": problems, "warnings": warnings}


def set_cc_fields(mem, updates, force=False):
    """Read-modify-write CC fields; returns (old_cc, new_cc).

    Validates the resulting CC against CAP first; problems abort
    without writing unless force=True. The write goes through the
    guarded path (CC is dangerous, so callers must have confirmed)
    and is verified by read-back.
    """
    cap = read_named_reg(mem, "CAP")
    old_cc = read_named_reg(mem, "CC")
    new_cc = cc_with_fields(old_cc, updates)
    result = validate_cc(new_cc, cap)
    if result["problems"] and not force:
        raise ValueError(
            "refusing to write invalid CC: "
            + "; ".join(result["problems"]))
    write_register_checked(mem, "CC", new_cc, confirm=True)
    return old_cc, new_cc


# ---------------------------------------------------------------------------
# Admin queues (capture / validate / restore for reset)
# ---------------------------------------------------------------------------

def capture_admin_queues(mem):
    """Read AQA/ASQ/ACQ into a dict (raw values)."""
    return {
        "AQA": read_named_reg(mem, "AQA"),
        "ASQ": read_named_reg(mem, "ASQ"),
        "ACQ": read_named_reg(mem, "ACQ"),
    }


def _masked_admin_queues(aq):
    """Admin queue values with reserved bits cleared."""
    _o, _s, aqa_fields = _reg_entry("AQA")
    decoded = decode_reg(aq["AQA"], aqa_fields)
    aqa = (field_value(decoded, "ASQS")
           | (field_value(decoded, "ACQS") << 16))
    return {
        "AQA": aqa,
        "ASQ": aq["ASQ"] & ~0xFFF,
        "ACQ": aq["ACQ"] & ~0xFFF,
    }


def validate_admin_queues(aq, cap_val, cc_val):
    """Validate captured admin queue registers.

    Returns {"problems": [...], "warnings": [...]}. Problems mean
    re-enabling the controller with these values cannot produce a
    working admin queue (zero base address, queue size beyond
    CAP.MQES, bases not aligned to CC.MPS page size, ASQ==ACQ).
    Warnings are reserved-bit noise that restore masks away.
    """
    _o, _s, aqa_fields = _reg_entry("AQA")
    _o, _s, cap_fields = _reg_entry("CAP")
    _o, _s, cc_fields = _reg_entry("CC")
    aqa = decode_reg(aq["AQA"], aqa_fields)
    cap = decode_reg(cap_val, cap_fields)
    cc = decode_reg(cc_val, cc_fields)
    problems = []
    warnings = []
    asqs = field_value(aqa, "ASQS")
    acqs = field_value(aqa, "ACQS")
    mqes = field_value(cap, "MQES")
    page = 1 << (12 + field_value(cc, "MPS"))
    if asqs < 1:
        problems.append(
            "AQA.ASQS=0 (1 entry); admin queues need at least 2 entries")
    if acqs < 1:
        problems.append(
            "AQA.ACQS=0 (1 entry); admin queues need at least 2 entries")
    if asqs > mqes:
        problems.append(
            f"AQA.ASQS={asqs} exceeds CAP.MQES={mqes}")
    if acqs > mqes:
        problems.append(
            f"AQA.ACQS={acqs} exceeds CAP.MQES={mqes}")
    if aq["AQA"] & 0xF000F000:
        warnings.append("AQA reserved bits are set; they will be masked")
    for name in ("ASQ", "ACQ"):
        base = aq[name] & ~0xFFF
        if base == 0:
            problems.append(
                f"{name} base address is 0; admin queues are not "
                f"configured (initialize them via the host driver "
                f"first, or pass --allow-invalid-admin-queues)")
        if aq[name] & 0xFFF:
            warnings.append(
                f"{name} reserved low bits are set; they will be masked")
        if base and (base & (page - 1)):
            problems.append(
                f"{name} base 0x{base:X} is not aligned to the "
                f"{page}-byte page size selected by CC.MPS")
    if (aq["ASQ"] & ~0xFFF) == (aq["ACQ"] & ~0xFFF) \
            and (aq["ASQ"] & ~0xFFF) != 0:
        problems.append("ASQ and ACQ base addresses are identical")
    return {"problems": problems, "warnings": warnings}


def _verify_admin_queues(mem, expected_masked):
    actual = _masked_admin_queues(capture_admin_queues(mem))
    mismatches = []
    for name in ("AQA", "ASQ", "ACQ"):
        if actual[name] != expected_masked[name]:
            mismatches.append(
                f"{name}: expected 0x{expected_masked[name]:X}, "
                f"read 0x{actual[name]:X}")
    return mismatches


def restore_admin_queues(mem, aq, log=None):
    """Write AQA/ASQ/ACQ back (masked) and verify by read-back.

    Must be called while CC.EN=0, before re-enabling: a controller
    reset may clear these registers, and the NVMe initialization
    sequence requires them to be programmed before CC.EN=1.
    Raises ResetError when the read-back does not match.
    """
    def _log(msg):
        if log is not None:
            log(msg)

    masked = _masked_admin_queues(aq)
    _log(f"restoring admin queues: AQA=0x{masked['AQA']:08X} "
         f"ASQ=0x{masked['ASQ']:016X} ACQ=0x{masked['ACQ']:016X}")
    write_named_reg(mem, "AQA", masked["AQA"])
    write_named_reg(mem, "ASQ", masked["ASQ"])
    write_named_reg(mem, "ACQ", masked["ACQ"])
    mismatches = _verify_admin_queues(mem, masked)
    if mismatches:
        raise ResetError(
            "admin queue restore verification failed: "
            + "; ".join(mismatches))
    return masked


# ---------------------------------------------------------------------------
# Reset / shutdown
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


def ready_timeout_s(cap_val, crto_val, cc_val):
    """Timeout for CSTS.RDY 0->1 after CC.EN 0->1.

    NVMe 2.x hosts should use CRTO (CRWMT, or CRIMT when
    CC.CRIME=1) when it is non-zero; CAP.TO is the fallback (and
    the budget for the RDY 1->0 direction).
    """
    if crto_val:
        _o, _s, crto_fields = _reg_entry("CRTO")
        _o, _s, cc_fields = _reg_entry("CC")
        crto = decode_reg(crto_val, crto_fields)
        crime = field_value(decode_reg(cc_val, cc_fields), "CRIME")
        units = field_value(crto, "CRIMT" if crime else "CRWMT")
        if units > 0:
            return units * 0.5
    return cap_timeout_s(cap_val)


def _reset_timeouts(mem, timeout_s):
    """Return (disable_budget_s, enable_budget_s) for a reset."""
    if timeout_s is not None:
        if timeout_s < 0:
            raise ValueError("timeout_s must be non-negative")
        return timeout_s, timeout_s
    cap = read_named_reg(mem, "CAP")
    disable_s = cap_timeout_s(cap)
    enable_s = disable_s
    try:
        crto = read_named_reg(mem, "CRTO")
        cc = read_named_reg(mem, "CC")
        enable_s = ready_timeout_s(cap, crto, cc)
    except (ValueError, IOError):
        pass
    return disable_s, enable_s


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


def _prepare_admin_queues(mem, cap, cc, strict, log):
    """Capture + validate admin queues before a reset writes anything."""
    aq = capture_admin_queues(mem)
    result = validate_admin_queues(aq, cap, cc)
    for warning in result["warnings"]:
        log(f"WARNING: {warning}")
    if result["problems"]:
        message = ("admin queue configuration is not usable: "
                   + "; ".join(result["problems"]))
        if strict:
            raise ResetError(
                message + " (no registers were written; fix the "
                "admin queue setup or pass "
                "--allow-invalid-admin-queues to proceed anyway)")
        log(f"WARNING: {message}; proceeding because "
            f"--allow-invalid-admin-queues was given")
    return aq


def _reenable_controller(mem, cc, aq, enable_timeout_s,
                         poll_interval_s, sleep_fn, monotonic_fn, log):
    """Restore admin queues, set CC.EN=1, wait RDY=1, verify."""
    masked = restore_admin_queues(mem, aq, log=log)
    log("setting CC.EN")
    # SHN is a transient shutdown notification, not configuration:
    # clear it on re-enable (as host drivers do) so a stale
    # notification does not linger into the new enable cycle.
    write_named_reg(mem, "CC", cc_with_fields(cc, {"SHN": 0}) | 0x1)
    log("waiting for CSTS.RDY=1")
    csts = wait_for_csts(mem, "RDY", 1, enable_timeout_s,
                         poll_interval_s, sleep_fn, monotonic_fn)
    _check_cfs(mem)
    mismatches = _verify_admin_queues(mem, masked)
    if mismatches:
        raise ResetError(
            "admin queue registers changed after CC.EN=1: "
            + "; ".join(mismatches))
    return csts


def controller_reset(mem, timeout_s=None,
                     poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                     sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                     log=None, strict_admin_queues=True):
    """Controller reset: CC.EN 1->0, wait RDY=0, restore admin
    queues, CC.EN 0->1, wait RDY=1.

    AQA/ASQ/ACQ are captured before disabling and written back
    (with read-back verification) after RDY=0 and before EN=1:
    a controller reset may clear them, and the NVMe initialization
    sequence requires them programmed before the controller is
    enabled. If the captured values are unusable (e.g. a zero base
    address) the reset aborts before writing anything unless
    strict_admin_queues=False. Other CC bits are preserved. The
    wait budgets default to CAP.TO (disable) and CRTO/CAP.TO
    (enable). Returns the final CSTS raw value.
    """
    def _log(msg):
        if log is not None:
            log(msg)

    cap = read_named_reg(mem, "CAP")
    cc = read_named_reg(mem, "CC")
    aq = _prepare_admin_queues(mem, cap, cc, strict_admin_queues, _log)
    disable_s, enable_s = _reset_timeouts(mem, timeout_s)
    _log(f"CC=0x{cc:08X}; clearing CC.EN")
    write_named_reg(mem, "CC", cc & ~0x1)
    _log("waiting for CSTS.RDY=0")
    wait_for_csts(mem, "RDY", 0, disable_s, poll_interval_s,
                  sleep_fn, monotonic_fn)
    return _reenable_controller(mem, cc, aq, enable_s,
                                poll_interval_s, sleep_fn,
                                monotonic_fn, _log)


def subsystem_reset(mem, timeout_s=None,
                    poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                    sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                    log=None, strict_admin_queues=True):
    """NVM Subsystem Reset via the NSSR register.

    Requires CAP.NSSRS=1; raises UnsupportedResetError (without
    writing anything) when the subsystem does not support it.
    Writes the magic value 0x4E564D65 ("NVMe") to NSSR, waits for
    CSTS.NSSRO=1, restores AQA/ASQ/ACQ (a subsystem reset clears
    them), re-enables the controller and waits for RDY=1.
    Returns the final CSTS raw value.

    NSSRO is a write-1-to-clear status bit: a stale NSSRO=1 left
    over from an earlier subsystem reset would make the wait below
    return before this reset has even started, so it is cleared
    (and verified clear) before NSSR is written. If NSSRO cannot
    be cleared, the reset is aborted with nothing written to NSSR.
    The NSSRO set by *this* reset is left set as evidence; clear
    it explicitly (write CSTS with bit 4 set) when no longer
    needed.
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
    cc = read_named_reg(mem, "CC")
    aq = _prepare_admin_queues(mem, cap, cc, strict_admin_queues, _log)
    disable_s, enable_s = _reset_timeouts(mem, timeout_s)
    if _csts_field(mem, "NSSRO"):
        _off, _size, csts_fields = _reg_entry("CSTS")
        nssro_mask = 0
        for (lo, hi, fname, _acc) in csts_fields:
            if fname == "NSSRO":
                nssro_mask = ((1 << (hi - lo + 1)) - 1) << lo
        _log("CSTS.NSSRO already set; clearing it (write-1-to-clear) "
             "so this reset's completion can be detected")
        write_named_reg(mem, "CSTS", nssro_mask)
        wait_for_csts(mem, "NSSRO", 0, disable_s, poll_interval_s,
                      sleep_fn, monotonic_fn)
    _log(f"CAP.NSSRS=1; writing NSSR=0x{NSSR_MAGIC:08X} (\"NVMe\")")
    write_named_reg(mem, "NSSR", NSSR_MAGIC)
    _log("waiting for CSTS.NSSRO=1")
    wait_for_csts(mem, "NSSRO", 1, disable_s, poll_interval_s,
                  sleep_fn, monotonic_fn)
    _log("re-enabling controller (CC.EN=1)")
    return _reenable_controller(mem, cc, aq, enable_s,
                                poll_interval_s, sleep_fn,
                                monotonic_fn, _log)


def shutdown_controller(mem, abrupt=False, timeout_s=None,
                        poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                        sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                        log=None):
    """Controller shutdown: set CC.SHN, wait SHST=2, clear EN.

    SHN=01b is a normal shutdown, SHN=10b an abrupt shutdown.
    After CSTS.SHST reports completion (2), CC.EN is cleared and
    CSTS.RDY=0 is awaited. Returns the final CSTS raw value.
    Raises ResetError if the controller is already disabled.
    """
    def _log(msg):
        if log is not None:
            log(msg)

    cap = read_named_reg(mem, "CAP")
    cc = read_named_reg(mem, "CC")
    if not (cc & 0x1):
        raise ResetError(
            "CC.EN=0: controller is already disabled; nothing to "
            "shut down")
    budget = timeout_s if timeout_s is not None else cap_timeout_s(cap)
    if budget < 0:
        raise ValueError("timeout_s must be non-negative")
    shn = 2 if abrupt else 1
    new_cc = cc_with_fields(cc, {"SHN": shn})
    _log(f"CC=0x{cc:08X}; setting CC.SHN={shn} "
         f"({'abrupt' if abrupt else 'normal'} shutdown)")
    if new_cc == cc:
        # SHN already holds the target value (e.g. a stale
        # notification preserved across a reset, with SHST back
        # at 0): rewriting the same value does not retrigger
        # shutdown processing on all controllers (QEMU
        # guest-verified), so clear SHN first and then notify.
        _log("CC.SHN already set; clearing it first so the "
             "notification retriggers")
        write_named_reg(mem, "CC", cc_with_fields(cc, {"SHN": 0}))
    write_named_reg(mem, "CC", new_cc)
    _log("waiting for CSTS.SHST=2 (shutdown complete)")
    try:
        wait_for_csts(mem, "SHST", 2, budget, poll_interval_s,
                      sleep_fn, monotonic_fn)
    except ResetTimeoutError:
        # Some controllers (QEMU 8.2 guest-verified) only report
        # SHST=2 once EN is cleared after the notification.
        # Like host drivers, do not leave the controller enabled
        # on this timeout: clear EN and let the RDY wait below
        # decide success.
        _log("CSTS.SHST did not complete while enabled; "
             "clearing CC.EN anyway")
    _log("clearing CC.EN")
    write_named_reg(mem, "CC", new_cc & ~0x1)
    _log("waiting for CSTS.RDY=0")
    return wait_for_csts(mem, "RDY", 0, budget, poll_interval_s,
                         sleep_fn, monotonic_fn)


def subsystem_shutdown(mem, abrupt=False, timeout_s=None,
                       poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                       sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                       log=None):
    """NVM Subsystem Shutdown via NSSD (requires CAP.NSSS=1).

    Writes "Nrml" (normal) or "Abpt" (abrupt) to NSSD.NSSC and
    waits for CSTS.SHST=2. Raises UnsupportedResetError without
    writing when CAP.NSSS=0. Returns the final CSTS raw value.
    """
    def _log(msg):
        if log is not None:
            log(msg)

    cap = read_named_reg(mem, "CAP")
    _o, _s, cap_fields = _reg_entry("CAP")
    if field_value(decode_reg(cap, cap_fields), "NSSS") == 0:
        raise UnsupportedResetError(
            "CAP.NSSS=0: this NVM subsystem does not support "
            "subsystem shutdown via NSSD")
    budget = timeout_s if timeout_s is not None else cap_timeout_s(cap)
    if budget < 0:
        raise ValueError("timeout_s must be non-negative")
    magic = NSSD_ABRUPT_MAGIC if abrupt else NSSD_NORMAL_MAGIC
    label = "Abpt" if abrupt else "Nrml"
    _log(f"CAP.NSSS=1; writing NSSD=0x{magic:08X} (\"{label}\")")
    write_named_reg(mem, "NSSD", magic)
    _log("waiting for CSTS.SHST=2 (shutdown complete)")
    return wait_for_csts(mem, "SHST", 2, budget, poll_interval_s,
                         sleep_fn, monotonic_fn)


RESET_STEPS = {
    "controller": [
        "Read CAP (timeout budget = CAP.TO x 500 ms unless --timeout; "
        "CRTO is used for the enable wait when non-zero)",
        "Capture AQA/ASQ/ACQ and validate them (zero base, size vs "
        "CAP.MQES, page alignment); abort before writing if unusable",
        "Read CC, write CC with EN cleared (other CC bits preserved)",
        "Poll CSTS.RDY until 0 (timeout applies)",
        "Write AQA/ASQ/ACQ back and verify by read-back (a controller "
        "reset may clear them; they must be set before EN=1)",
        "Write CC with EN set",
        "Poll CSTS.RDY until 1 (timeout applies); check CSTS.CFS and "
        "re-verify AQA/ASQ/ACQ",
        "Dump all registers to verify the post-reset state",
    ],
    "subsystem": [
        "Read CAP; abort without writing if CAP.NSSRS=0",
        "Capture AQA/ASQ/ACQ and validate them; abort before writing "
        "if unusable",
        "Read CC (saved for re-enable)",
        "Write NSSR = 0x4E564D65 (\"NVMe\") to trigger subsystem reset",
        "Poll CSTS.NSSRO until 1 (timeout applies)",
        "Write AQA/ASQ/ACQ back and verify by read-back (subsystem "
        "reset clears them)",
        "Write CC with EN set (other CC bits preserved)",
        "Poll CSTS.RDY until 1 (timeout applies); check CSTS.CFS and "
        "re-verify AQA/ASQ/ACQ",
        "Dump all registers to verify the post-reset state",
        "Note: I/O queues are gone after a subsystem reset; the host "
        "driver must recreate them before I/O resumes",
    ],
}

SHUTDOWN_STEPS = {
    "normal": [
        "Read CC; abort if CC.EN=0 (already disabled)",
        "Write CC with SHN=01b (normal shutdown notification)",
        "Poll CSTS.SHST until 2 (shutdown processing complete)",
        "Write CC with EN cleared; poll CSTS.RDY until 0",
    ],
    "abrupt": [
        "Read CC; abort if CC.EN=0 (already disabled)",
        "Write CC with SHN=10b (abrupt shutdown notification)",
        "Poll CSTS.SHST until 2 (shutdown processing complete)",
        "Write CC with EN cleared; poll CSTS.RDY until 0",
    ],
    "subsystem-normal": [
        "Read CAP; abort without writing if CAP.NSSS=0",
        "Write NSSD = 0x4E726D6C (\"Nrml\")",
        "Poll CSTS.SHST until 2 (shutdown processing complete)",
    ],
    "subsystem-abrupt": [
        "Read CAP; abort without writing if CAP.NSSS=0",
        "Write NSSD = 0x41627074 (\"Abpt\")",
        "Poll CSTS.SHST until 2 (shutdown processing complete)",
    ],
}


# ---------------------------------------------------------------------------
# Watch (poll for changes)
# ---------------------------------------------------------------------------

def _changed_fields(name, old_raw, new_raw):
    _o, _s, fields = _reg_entry(name)
    old = {f["name"] + f"[{f['hi']}:{f['lo']}]": f
           for f in _decoded_field_dicts(old_raw, fields)}
    changes = []
    for f in _decoded_field_dicts(new_raw, fields):
        key = f["name"] + f"[{f['hi']}:{f['lo']}]"
        old_v = old[key]["value"] if key in old else None
        if old_v != f["value"]:
            changes.append({"name": f["name"], "lo": f["lo"],
                            "hi": f["hi"], "old": old_v,
                            "new": f["value"]})
    return changes


def _decoded_field_dicts(raw, fields):
    return [{"name": fname, "lo": lo, "hi": hi, "access": acc,
             "value": fval}
            for (lo, hi, fname, acc, fval) in decode_reg(raw, fields)]


def watch_registers(read_fn, reg_names, interval_s=1.0, count=0,
                    sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                    emit=None, timestamp_fn=None):
    """Poll registers via read_fn(name)->raw and emit change events.

    The first poll emits an "initial" event per register; later
    polls emit "change" events only for registers whose raw value
    changed, with the field-level differences. ``count`` is the
    number of polls (0 = until KeyboardInterrupt, which is caught
    and ends the watch cleanly). Returns the number of polls done.
    sleep_fn/monotonic_fn/timestamp_fn are injectable for tests.
    """
    if interval_s <= 0:
        raise ValueError("interval_s must be positive")
    if count < 0:
        raise ValueError("count must be non-negative (0 = forever)")
    names = [str(n).upper() for n in reg_names]
    if not names:
        raise ValueError("at least one register name is required")
    for name in names:
        _reg_entry(name)  # raises KeyError for unknown names
        if name in WRITE_ONLY_REGS:
            raise ValueError(
                f"{name} is write-only; its read value is not "
                f"meaningful to watch")
    if emit is None:
        emit = lambda event: print(format_watch_event(event))
    if timestamp_fn is None:
        timestamp_fn = lambda: datetime.now(timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z")
    previous = {}
    polls = 0
    try:
        while True:
            for name in names:
                raw = read_fn(name)
                if name not in previous:
                    emit({"type": "initial", "poll": polls,
                          "timestamp": timestamp_fn(),
                          "register": name, "old": None, "new": raw,
                          "fields": []})
                elif raw != previous[name]:
                    emit({"type": "change", "poll": polls,
                          "timestamp": timestamp_fn(),
                          "register": name,
                          "old": previous[name], "new": raw,
                          "fields": _changed_fields(
                              name, previous[name], raw)})
                previous[name] = raw
            polls += 1
            if count and polls >= count:
                break
            sleep_fn(interval_s)
    except KeyboardInterrupt:
        pass
    return polls


def format_watch_event(event):
    """Format one watch event as a single human-readable line."""
    name = event["register"]
    _o, size, _f = _reg_entry(name)
    if event["type"] == "initial":
        return (f"[poll {event['poll']}] {name}: "
                f"{_fmt_raw(event['new'], size)} (initial)")
    parts = [f"{f['name']} 0x{f['old']:X}->0x{f['new']:X}"
             for f in event["fields"]]
    suffix = f" ({', '.join(parts)})" if parts else ""
    return (f"[poll {event['poll']}] {name}: "
            f"{_fmt_raw(event['old'], size)} -> "
            f"{_fmt_raw(event['new'], size)}{suffix}")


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


def list_nvme_devices(sysfs_root="/sys/bus/pci/devices"):
    """List NVMe PCI devices under a sysfs root (pure-ish, testable).

    Returns a list of {"bdf", "driver"} dicts sorted by BDF.
    Entries whose class file cannot be read are skipped.
    """
    devices = []
    try:
        entries = sorted(os.listdir(sysfs_root))
    except OSError:
        return devices
    for entry in entries:
        class_path = os.path.join(sysfs_root, entry, "class")
        try:
            with open(class_path, "r", encoding="ascii") as f:
                val = int(f.read().strip(), 16)
        except (OSError, ValueError):
            continue
        if ((val >> 16) & 0xFF) == 0x01 and ((val >> 8) & 0xFF) == 0x08:
            driver = None
            try:
                driver = os.path.basename(
                    os.readlink(os.path.join(sysfs_root, entry, "driver")))
            except OSError:
                driver = None
            devices.append({"bdf": entry, "driver": driver})
    return devices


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

    Read-only by default (O_RDONLY + PROT_READ); write paths pass
    writable=True (O_RDWR + PROT_READ|PROT_WRITE). A BAR0 smaller
    than MIN_BAR0_SIZE is rejected with a clear error instead of
    faulting on access.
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
        try:
            bar_size = os.fstat(fd).st_size
        except OSError:
            bar_size = 0
        if bar_size and bar_size < MIN_BAR0_SIZE:
            raise ValueError(
                f"BAR0 of {bdf} is only {bar_size} bytes; need at "
                f"least {MIN_BAR0_SIZE} bytes (0x{MIN_BAR0_SIZE:X}) "
                f"for the controller registers - BAR0 may be "
                f"misconfigured")
        with mmap.mmap(fd, _map_len(), mmap.MAP_SHARED, prot,
                       offset=0) as mem:
            yield mem
    except OSError as exc:
        raise _with_unbind_hint(bdf, exc) from exc
    finally:
        os.close(fd)


SUBCOMMANDS = ("dump", "snapshot", "diff", "reset", "decode", "info",
               "doorbell", "watch", "list", "cc", "write", "shutdown")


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


def _add_device_args(parser, required=True):
    parser.add_argument("-s", "--show", type=str, required=required,
                        help="PCI BDF (e.g. 0000:04:00.0)")


def _add_write_guard_args(parser):
    parser.add_argument(
        "--yes", action="store_true",
        help="skip the interactive confirmation prompt")
    parser.add_argument(
        "--force", action="store_true",
        help="proceed even if a kernel driver is bound to the device")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Simple NVMe 2.x Controller Registers tool "
                    "(dump / snapshot / diff / decode / info / "
                    "doorbell / watch / list / cc / write / reset / "
                    "shutdown)")
    sub = parser.add_subparsers(dest="command")

    p_dump = sub.add_parser(
        "dump", help="dump and decode Controller Registers (default)")
    _add_device_args(p_dump, required=False)
    p_dump.add_argument("--from-file", type=str, default=None,
                        help="decode a snapshot JSON file instead of "
                             "live hardware")
    p_dump.add_argument("--reg", type=str, default=None,
                        help="comma-separated register names to show "
                             "(default: all)")
    p_dump.add_argument("--json", action="store_true",
                        help="emit JSON (snapshot schema) instead of text")

    p_snap = sub.add_parser(
        "snapshot", help="write a JSON snapshot of registers")
    _add_device_args(p_snap)
    p_snap.add_argument("-o", "--output", type=str, default=None,
                        help="output file (default: stdout)")

    p_diff = sub.add_parser(
        "diff", help="compare two snapshot JSON files")
    p_diff.add_argument("old", help="older snapshot JSON file")
    p_diff.add_argument("new", help="newer snapshot JSON file")
    p_diff.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")

    p_decode = sub.add_parser(
        "decode", help="decode a snapshot JSON or raw BAR0 image offline")
    p_decode.add_argument("file", help="snapshot JSON file (or raw "
                                       "BAR0 image with --binary)")
    p_decode.add_argument("--binary", action="store_true",
                          help="treat FILE as a raw BAR0 binary image")
    p_decode.add_argument("--reg", type=str, default=None,
                          help="comma-separated register names to show "
                               "(default: all)")
    p_decode.add_argument("--json", action="store_true",
                          help="emit JSON (snapshot schema) instead of text")

    p_info = sub.add_parser(
        "info", help="one-screen capability / queue state summary")
    _add_device_args(p_info, required=False)
    p_info.add_argument("--from-file", type=str, default=None,
                        help="summarize a snapshot JSON file instead "
                             "of live hardware")
    p_info.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")

    p_db = sub.add_parser(
        "doorbell", help="compute SQ/CQ doorbell offsets")
    p_db.add_argument("--qid", type=int, default=0,
                      help="first queue ID (default: 0)")
    p_db.add_argument("--count", type=int, default=1,
                      help="number of queue IDs to list (default: 1)")
    p_db.add_argument("--dstrd", type=int, default=None,
                      help="CAP.DSTRD value (0-15); overrides -s/"
                           "--from-file")
    _add_device_args(p_db, required=False)
    p_db.add_argument("--from-file", type=str, default=None,
                      help="read CAP.DSTRD from a snapshot JSON file")
    p_db.add_argument("--value", type=str, default=None,
                      help="also decode this doorbell register value")
    p_db.add_argument("--kind", choices=("sq", "cq"), default="sq",
                      help="doorbell kind for --value (default: sq)")
    p_db.add_argument("--json", action="store_true",
                      help="emit JSON instead of text")

    p_watch = sub.add_parser(
        "watch", help="poll registers and print only changes")
    _add_device_args(p_watch)
    p_watch.add_argument("--interval", type=float, default=1.0,
                         help="poll interval in seconds (default: 1.0)")
    p_watch.add_argument("--count", type=int, default=0,
                         help="number of polls (default: 0 = until "
                              "Ctrl-C)")
    p_watch.add_argument("--regs", type=str, default="CSTS,CC",
                         help="comma-separated registers to watch "
                              "(default: CSTS,CC)")
    p_watch.add_argument("--json", action="store_true",
                         help="emit one JSON object per event (JSONL)")

    p_list = sub.add_parser(
        "list", help="list NVMe PCI devices visible in sysfs")
    p_list.add_argument("--sysfs-root", type=str,
                        default="/sys/bus/pci/devices",
                        help="sysfs PCI devices root (default: "
                             "/sys/bus/pci/devices)")
    p_list.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")

    p_cc = sub.add_parser(
        "cc", help="show CC, or edit CC fields by name")
    _add_device_args(p_cc)
    p_cc.add_argument("--set", type=str, default=None, dest="set_fields",
                      help="field assignments, e.g. css=0,iosqes=6,"
                           "iocqes=4 (read-modify-write)")
    p_cc.add_argument("--force-invalid", action="store_true",
                      help="write even if CC validation reports problems")
    p_cc.add_argument("--json", action="store_true",
                      help="emit JSON instead of text")
    _add_write_guard_args(p_cc)

    p_write = sub.add_parser(
        "write", help="write one register by name (guarded)")
    _add_device_args(p_write)
    p_write.add_argument("register", help="register name (e.g. INTMS)")
    p_write.add_argument("value", help="value (decimal or 0x hex)")
    p_write.add_argument("--json", action="store_true",
                         help="emit JSON instead of text")
    _add_write_guard_args(p_write)

    p_reset = sub.add_parser(
        "reset", help="reset the controller (CC.EN) or subsystem (NSSR)")
    _add_device_args(p_reset)
    p_reset.add_argument(
        "--method", choices=("controller", "subsystem"),
        default="controller",
        help="controller: CC.EN 0->1 cycle (default); "
             "subsystem: NSSR write (requires CAP.NSSRS=1)")
    p_reset.add_argument(
        "--allow-invalid-admin-queues", action="store_true",
        help="proceed even if AQA/ASQ/ACQ look unusable (default: "
             "abort before writing anything)")
    p_reset.add_argument(
        "--timeout", type=float, default=None,
        help="per-wait timeout in seconds "
             "(default: CAP.TO x 500 ms; CRTO for the enable wait)")
    p_reset.add_argument(
        "--poll-interval", type=float,
        default=DEFAULT_POLL_INTERVAL_S,
        help="CSTS polling interval in seconds (default: %(default)s)")
    p_reset.add_argument("--json", action="store_true",
                         help="emit a JSON result (logs go to stderr)")
    _add_write_guard_args(p_reset)

    p_shut = sub.add_parser(
        "shutdown", help="shut down the controller (CC.SHN) or the "
                         "NVM subsystem (NSSD)")
    _add_device_args(p_shut)
    p_shut.add_argument(
        "--method",
        choices=("normal", "abrupt", "subsystem-normal",
                 "subsystem-abrupt"),
        default="normal",
        help="normal/abrupt: CC.SHN; subsystem-*: NSSD write "
             "(requires CAP.NSSS=1)")
    p_shut.add_argument("--timeout", type=float, default=None,
                        help="per-wait timeout in seconds "
                             "(default: CAP.TO x 500 ms)")
    p_shut.add_argument("--poll-interval", type=float,
                        default=DEFAULT_POLL_INTERVAL_S,
                        help="CSTS polling interval in seconds "
                             "(default: %(default)s)")
    p_shut.add_argument("--json", action="store_true",
                        help="emit a JSON result (logs go to stderr)")
    _add_write_guard_args(p_shut)
    return parser


def parse_args(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    args = parser.parse_args(normalize_argv(argv))
    if args.command is None:
        parser.print_usage(sys.stderr)
        print("error: a subcommand is required "
              f"({', '.join(SUBCOMMANDS)})", file=sys.stderr)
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


def _select_registers(registers, reg_arg):
    """Filter registers by a comma-separated name list.

    Returns (filtered, error_code). Unknown names are a usage
    error (exit 2), reported on stderr.
    """
    if not reg_arg:
        return registers, None
    names = [n.strip().upper() for n in reg_arg.split(",") if n.strip()]
    unknown = [n for n in names if n not in registers]
    if unknown:
        print(f"Error: unknown register(s): {', '.join(unknown)} "
              f"(known: {', '.join(registers)})", file=sys.stderr)
        return None, 2
    return {n: registers[n] for n in names}, None


def _registers_from_source(args, mem_factory, allow_binary=False):
    """Collect registers from --from-file or live hardware.

    Returns (registers, bdf_label, exit_code). Exactly one of
    args.show / args.from_file must be set.
    """
    from_file = getattr(args, "from_file", None)
    show = getattr(args, "show", None)
    if from_file and show:
        print("Error: pass either -s BDF or --from-file, not both",
              file=sys.stderr)
        return None, None, 2
    if from_file:
        try:
            snap = load_snapshot(from_file)
        except FileNotFoundError:
            print(f"Error: {from_file}: no such file", file=sys.stderr)
            return None, None, 2
        except (OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return None, None, 2
        registers, warnings = registers_from_snapshot(snap)
        for warning in warnings:
            print(f"Warning: {warning}", file=sys.stderr)
        return registers, snap.get("bdf") or from_file, None
    if not show:
        print("Error: -s BDF is required (or use --from-file)",
              file=sys.stderr)
        return None, None, 2
    bdf, err = _resolve_bdf(show)
    if err is not None:
        return None, None, err
    try:
        with mem_factory(bdf, writable=False) as mem:
            registers = collect_registers(mem)
    except (OSError, ValueError) as exc:
        return None, None, _device_error_exit(bdf, exc)
    return registers, bdf, None


def _emit_registers(registers, bdf_label, json_mode):
    if json_mode:
        sys.stdout.write(snapshot_to_json(
            build_snapshot(bdf_label, registers)))
    else:
        cap = registers.get("CAP", {})
        if cap.get("raw") == 0xFFFFFFFFFFFFFFFF:
            print("Warning: CAP reads all ones; BAR0 may not be "
                  "configured or the device is not responding.",
                  file=sys.stderr)
        sys.stdout.write(format_dump(registers))


def _cmd_dump(args, mem_factory):
    registers, bdf_label, err = _registers_from_source(args, mem_factory)
    if err is not None:
        return err
    registers, err = _select_registers(registers, args.reg)
    if err is not None:
        return err
    _emit_registers(registers, bdf_label, args.json)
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
    if args.json:
        sys.stdout.write(diff_to_json(changes, args.old, args.new))
    else:
        sys.stdout.write(format_diff(changes, args.old, args.new))
    # Exit codes: 0 = no differences, 1 = differences found,
    # 2 = usage / file error (handled above).
    return 1 if changes else 0


def _cmd_decode(args):
    if args.binary:
        try:
            with open(args.file, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            print(f"Error: {args.file}: no such file", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"Error: cannot read {args.file}: {exc}",
                  file=sys.stderr)
            return 2
        if len(data) < 8:
            print(f"Error: {args.file}: image is only {len(data)} "
                  f"bytes; need at least 8 bytes (CAP) to decode",
                  file=sys.stderr)
            return 2
        registers = collect_registers(MemoryImage(data),
                                      allow_partial=True)
        missing = [n for n, r in registers.items() if r.get("missing")]
        if missing:
            print(f"Warning: image truncated; {len(missing)} "
                  f"register(s) outside the image: "
                  f"{', '.join(missing)}", file=sys.stderr)
        bdf_label = args.file
    else:
        try:
            snap = load_snapshot(args.file)
        except FileNotFoundError:
            print(f"Error: {args.file}: no such file", file=sys.stderr)
            return 2
        except (OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        registers, warnings = registers_from_snapshot(snap)
        for warning in warnings:
            print(f"Warning: {warning}", file=sys.stderr)
        bdf_label = snap.get("bdf") or args.file
    decoded = [n for n, r in registers.items()
               if not r.get("missing") and not r.get("skipped")]
    if not decoded:
        print(f"Error: {args.file}: no registers could be decoded",
              file=sys.stderr)
        return 2
    registers, err = _select_registers(registers, args.reg)
    if err is not None:
        return err
    _emit_registers(registers, bdf_label, args.json)
    return 0


def _cmd_info(args, mem_factory):
    registers, bdf_label, err = _registers_from_source(args, mem_factory)
    if err is not None:
        return err
    info = build_info(registers)
    if args.json:
        sys.stdout.write(json.dumps(
            {"bdf": bdf_label, "info": info}, indent=2,
            ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(format_info(info, bdf_label))
    return 0


def _cmd_doorbell(args, mem_factory):
    if args.count < 1:
        print("Error: --count must be at least 1", file=sys.stderr)
        return 2
    dstrd = args.dstrd
    if dstrd is None and args.from_file:
        try:
            snap = load_snapshot(args.from_file)
        except FileNotFoundError:
            print(f"Error: {args.from_file}: no such file",
                  file=sys.stderr)
            return 2
        except (OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        registers, _warnings = registers_from_snapshot(snap)
        cap = _fields_of(registers, "CAP")
        if "DSTRD" not in cap:
            print(f"Error: {args.from_file}: CAP not available",
                  file=sys.stderr)
            return 2
        dstrd = cap["DSTRD"]
    bar_size = None
    if dstrd is None and args.show:
        bdf, err = _resolve_bdf(args.show)
        if err is not None:
            return err
        try:
            with mem_factory(bdf, writable=False) as mem:
                cap_val = read_named_reg(mem, "CAP")
                bar_size = len(mem)
        except (OSError, ValueError) as exc:
            return _device_error_exit(bdf, exc)
        _o, _s, cap_fields = _reg_entry("CAP")
        dstrd = field_value(decode_reg(cap_val, cap_fields), "DSTRD")
    if dstrd is None:
        print("Error: provide --dstrd, -s BDF, or --from-file so "
              "CAP.DSTRD is known", file=sys.stderr)
        return 2
    try:
        rows = [doorbell_offsets(args.qid + i, dstrd)
                for i in range(args.count)]
        decoded_value = None
        if args.value is not None:
            value = parse_int_value(args.value)
            decoded_value = (
                decode_sq_doorbell_value(value) if args.kind == "sq"
                else decode_cq_doorbell_value(value))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    warnings = []
    if bar_size is not None:
        for row in rows:
            for kind in ("sq_offset", "cq_offset"):
                if row[kind] >= bar_size:
                    warnings.append(
                        f"Q{row['qid']} {kind} 0x{row[kind]:X} is "
                        f"beyond the mapped BAR0 size "
                        f"0x{bar_size:X}; this queue's doorbell "
                        f"cannot be reached through this mapping")
    if args.json:
        payload = {"dstrd": dstrd, "stride": doorbell_stride(dstrd),
                   "doorbells": rows}
        if warnings:
            payload["warnings"] = warnings
        if decoded_value is not None:
            payload["value_decode"] = {"kind": args.kind,
                                       "fields": decoded_value}
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        return 0
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    for row in rows:
        print(f"Q{row['qid']}: SQ{row['qid']}TDBL @ "
              f"0x{row['sq_offset']:X}, CQ{row['qid']}HDBL @ "
              f"0x{row['cq_offset']:X} (stride {row['stride']} bytes, "
              f"DSTRD={dstrd})")
    if decoded_value is not None:
        fields = ", ".join(f"{k}=0x{v:X}"
                           for k, v in decoded_value.items())
        print(f"{args.kind.upper()} doorbell value decode: {fields}")
    return 0


def _cmd_watch(args, mem_factory):
    if args.interval <= 0:
        print("Error: --interval must be positive", file=sys.stderr)
        return 2
    if args.count < 0:
        print("Error: --count must be non-negative", file=sys.stderr)
        return 2
    bdf, err = _resolve_bdf(args.show)
    if err is not None:
        return err
    names = [n.strip().upper() for n in args.regs.split(",") if n.strip()]
    try:
        for name in names:
            _reg_entry(name)
            if name in WRITE_ONLY_REGS:
                raise ValueError(
                    f"{name} is write-only; its read value is not "
                    f"meaningful to watch")
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if not names:
        print("Error: --regs must name at least one register",
              file=sys.stderr)
        return 2

    def emit(event):
        if args.json:
            sys.stdout.write(json.dumps(event) + "\n")
        else:
            sys.stdout.write(format_watch_event(event) + "\n")
        sys.stdout.flush()

    try:
        with mem_factory(bdf, writable=False) as mem:
            polls = watch_registers(
                lambda name: read_named_reg(mem, name), names,
                interval_s=args.interval, count=args.count, emit=emit)
    except (OSError, ValueError) as exc:
        return _device_error_exit(bdf, exc)
    print(f"Watch ended after {polls} poll(s).", file=sys.stderr)
    return 0


def _cmd_list(args):
    devices = list_nvme_devices(args.sysfs_root)
    if args.json:
        sys.stdout.write(json.dumps({"devices": devices}, indent=2)
                         + "\n")
        return 0
    if not devices:
        print(f"No NVMe devices found under {args.sysfs_root}.")
        return 0
    for dev in devices:
        driver = dev["driver"] or "(unbound)"
        print(f"{dev['bdf']}  driver: {driver}")
    return 0


def _driver_blocked(bdf, args, mem_factory, action):
    """Return exit code 1 when a driver is bound and --force absent."""
    if mem_factory is open_bar0:
        driver = check_driver_bound(bdf)
        if driver and not args.force:
            print(f"Error: driver '{driver}' is bound to {bdf}; "
                  f"unbind it first or pass --force to {action}.",
                  file=sys.stderr)
            return 1
    return None


def _confirm(args, input_fn, prompt):
    """True when --yes or the user answers y/yes."""
    if args.yes:
        return True
    try:
        answer = input_fn(prompt)
    except EOFError:
        answer = ""
    return answer.strip().lower() in ("y", "yes")


def _cmd_cc(args, mem_factory, input_fn):
    bdf, err = _resolve_bdf(args.show)
    if err is not None:
        return err
    if args.set_fields is None:
        try:
            with mem_factory(bdf, writable=False) as mem:
                cap = read_named_reg(mem, "CAP")
                cc = read_named_reg(mem, "CC")
        except (OSError, ValueError) as exc:
            return _device_error_exit(bdf, exc)
        result = validate_cc(cc, cap)
        if args.json:
            _o, _s, fields = _reg_entry("CC")
            sys.stdout.write(json.dumps({
                "bdf": bdf, "cc": cc, "cc_hex": f"0x{cc:08X}",
                "fields": {f["name"]: f["value"]
                           for f in _decoded_field_dicts(cc, fields)},
                "validation": result,
            }, indent=2) + "\n")
            return 0
        _o, _s, fields = _reg_entry("CC")
        print(f"[0x14] [CC] : 0x{cc:08X}")
        for f in _decoded_field_dicts(cc, fields):
            print(f"         -- [{f['hi']}:{f['lo']}] [{f['access']}] "
                  f"{f['name']} : 0x{f['value']:X}")
        for problem in result["problems"]:
            print(f"Problem: {problem}")
        for warning in result["warnings"]:
            print(f"Warning: {warning}")
        return 0

    try:
        updates = parse_field_assignments(args.set_fields)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    blocked = _driver_blocked(bdf, args, mem_factory, "edit CC")
    if blocked is not None:
        return blocked
    print(f"CC edit plan for {bdf}: set "
          f"{', '.join(f'{k}={v}' for k, v in updates.items())} "
          f"(read-modify-write; other CC bits preserved).")
    print("WARNING: changing CC can disable the controller or "
          "change queue entry sizes; make sure no I/O is in flight.")
    if not _confirm(args, input_fn, "Proceed with CC edit? [y/N] "):
        print("Aborted; no registers were written.", file=sys.stderr)
        return 1
    try:
        with mem_factory(bdf, writable=True) as mem:
            old_cc, new_cc = set_cc_fields(
                mem, updates, force=args.force_invalid)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except RegisterWriteError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (OSError, IOError) as exc:
        return _device_error_exit(bdf, exc)
    if args.json:
        sys.stdout.write(json.dumps({
            "bdf": bdf, "old_cc": old_cc, "new_cc": new_cc,
            "old_cc_hex": f"0x{old_cc:08X}",
            "new_cc_hex": f"0x{new_cc:08X}",
            "updates": updates,
        }, indent=2) + "\n")
    else:
        print(f"CC updated: 0x{old_cc:08X} -> 0x{new_cc:08X} "
              f"(read-back verified).")
    return 0


def _cmd_write(args, mem_factory, input_fn):
    bdf, err = _resolve_bdf(args.show)
    if err is not None:
        return err
    name = args.register.upper()
    try:
        _off, size, _fields = _reg_entry(name)
    except KeyError:
        known = ", ".join(n for _o, (n, _s, _f) in NVME_REGS.items())
        print(f"Error: unknown register {args.register!r} "
              f"(known: {known})", file=sys.stderr)
        return 2
    if reg_is_read_only(name):
        print(f"Error: {name} is read-only; refusing to write it",
              file=sys.stderr)
        return 2
    try:
        value = parse_int_value(args.value)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    max_value = (1 << (size * 8)) - 1
    if value > max_value:
        print(f"Error: value 0x{value:X} does not fit in {size} "
              f"bytes for {name}", file=sys.stderr)
        return 2
    blocked = _driver_blocked(bdf, args, mem_factory, "write registers")
    if blocked is not None:
        return blocked
    danger = " (dangerous register)" if reg_is_dangerous(name) else ""
    print(f"Write plan for {bdf}: {name} = 0x{value:X}{danger}.")
    print("WARNING: register writes can disrupt device operation; "
          "make sure no I/O is in flight.")
    if not _confirm(args, input_fn, "Proceed with write? [y/N] "):
        print("Aborted; no registers were written.", file=sys.stderr)
        return 1
    try:
        with mem_factory(bdf, writable=True) as mem:
            readback = write_register_checked(
                mem, name, value, confirm=True)
    except RegisterWriteError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, IOError) as exc:
        return _device_error_exit(bdf, exc)
    if args.json:
        sys.stdout.write(json.dumps({
            "bdf": bdf, "register": name, "value": value,
            "value_hex": f"0x{value:X}", "readback": readback,
            "readback_hex": (f"0x{readback:X}"
                             if readback is not None else None),
        }, indent=2) + "\n")
    else:
        if readback is None:
            print(f"{name} written (write-only register; no read-back).")
        else:
            print(f"{name} written and verified: read back "
                  f"0x{readback:X}.")
    return 0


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

    log_out = sys.stderr if args.json else sys.stdout
    print(f"Reset plan for {bdf} (method: {args.method}):", file=log_out)
    for idx, step in enumerate(RESET_STEPS[args.method], start=1):
        print(f"  {idx}. {step}", file=log_out)
    print("WARNING: reset interrupts device operation. Make sure no "
          "filesystem is mounted from this device and no I/O is in "
          "flight; unbind the kernel nvme driver first "
          "(echo <BDF> > /sys/bus/pci/drivers/nvme/unbind) unless "
          "you know what you are doing.", file=log_out)

    blocked = _driver_blocked(bdf, args, mem_factory, "reset")
    if blocked is not None:
        return blocked

    if not _confirm(args, input_fn, "Proceed with reset? [y/N] "):
        print("Aborted; no registers were written.", file=sys.stderr)
        return 1

    reset_fn = (controller_reset if args.method == "controller"
                else subsystem_reset)
    try:
        with mem_factory(bdf, writable=True) as mem:
            csts = reset_fn(
                mem, timeout_s=args.timeout,
                poll_interval_s=args.poll_interval,
                log=lambda msg: print(f"  {msg}", file=log_out),
                strict_admin_queues=not args.allow_invalid_admin_queues)
            if args.json:
                registers = collect_registers(mem)
                sys.stdout.write(json.dumps({
                    "bdf": bdf, "method": args.method, "csts": csts,
                    "csts_hex": f"0x{csts:08X}", "rdy": csts & 0x1,
                    "snapshot": build_snapshot(bdf, registers),
                }, indent=2, ensure_ascii=False) + "\n")
            else:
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


def _cmd_shutdown(args, mem_factory, input_fn):
    bdf, err = _resolve_bdf(args.show)
    if err is not None:
        return err
    if args.timeout is not None and args.timeout < 0:
        print("Error: --timeout must be non-negative", file=sys.stderr)
        return 2
    if args.poll_interval <= 0:
        print("Error: --poll-interval must be positive", file=sys.stderr)
        return 2

    log_out = sys.stderr if args.json else sys.stdout
    print(f"Shutdown plan for {bdf} (method: {args.method}):",
          file=log_out)
    for idx, step in enumerate(SHUTDOWN_STEPS[args.method], start=1):
        print(f"  {idx}. {step}", file=log_out)
    print("WARNING: shutdown stops device operation; the controller "
          "will need a reset / re-enable (or driver rebind) before "
          "I/O can resume.", file=log_out)

    blocked = _driver_blocked(bdf, args, mem_factory, "shut down")
    if blocked is not None:
        return blocked
    if not _confirm(args, input_fn, "Proceed with shutdown? [y/N] "):
        print("Aborted; no registers were written.", file=sys.stderr)
        return 1

    abrupt = args.method.endswith("abrupt")
    try:
        with mem_factory(bdf, writable=True) as mem:
            log = lambda msg: print(f"  {msg}", file=log_out)
            if args.method.startswith("subsystem"):
                csts = subsystem_shutdown(
                    mem, abrupt=abrupt, timeout_s=args.timeout,
                    poll_interval_s=args.poll_interval, log=log)
            else:
                csts = shutdown_controller(
                    mem, abrupt=abrupt, timeout_s=args.timeout,
                    poll_interval_s=args.poll_interval, log=log)
    except UnsupportedResetError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except ResetTimeoutError as exc:
        print(f"Error: shutdown timed out: {exc}", file=sys.stderr)
        return 1
    except ResetError as exc:
        print(f"Error: shutdown failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        return _device_error_exit(bdf, exc)
    if args.json:
        sys.stdout.write(json.dumps({
            "bdf": bdf, "method": args.method, "csts": csts,
            "csts_hex": f"0x{csts:08X}",
            "shst": (csts >> 2) & 0x3, "rdy": csts & 0x1,
        }, indent=2) + "\n")
    else:
        print(f"Shutdown complete; CSTS=0x{csts:08X} "
              f"(SHST=2, RDY={csts & 0x1}).")
    return 0


def main(argv=None, mem_factory=None, input_fn=input):
    """CLI entry point.

    Exit codes: 0 success (for diff: no differences);
    1 device/reset/write failure, user abort, or (diff)
    differences found; 2 argument or snapshot-file errors.
    mem_factory/input_fn are injectable for offline tests.
    """
    if mem_factory is None:
        mem_factory = open_bar0
    args = parse_args(argv)
    try:
        if args.command == "dump":
            return _cmd_dump(args, mem_factory)
        if args.command == "snapshot":
            return _cmd_snapshot(args, mem_factory)
        if args.command == "diff":
            return _cmd_diff(args)
        if args.command == "decode":
            return _cmd_decode(args)
        if args.command == "info":
            return _cmd_info(args, mem_factory)
        if args.command == "doorbell":
            return _cmd_doorbell(args, mem_factory)
        if args.command == "watch":
            return _cmd_watch(args, mem_factory)
        if args.command == "list":
            return _cmd_list(args)
        if args.command == "cc":
            return _cmd_cc(args, mem_factory, input_fn)
        if args.command == "write":
            return _cmd_write(args, mem_factory, input_fn)
        if args.command == "reset":
            return _cmd_reset(args, mem_factory, input_fn)
        if args.command == "shutdown":
            return _cmd_shutdown(args, mem_factory, input_fn)
    except BrokenPipeError:
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
