#!/usr/bin/env python3
"""Simple NVMe 2.1 Controller Registers dumper.

Reads BAR0 through the Linux sysfs PCI resource file
(/sys/bus/pci/devices/<BDF>/resource0) with a read-only mmap and
decodes each register field-by-field according to the NVMe 2.1
field tables below. Write-only registers (INTMC, NSSR) are skipped
because their read values are not meaningful.
"""

import argparse
import mmap
import os
import re
import struct
import sys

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


def dump_registers_from_fd(fd):
    """Dump and decode all readable Controller Registers from fd."""
    page_size = mmap.PAGESIZE
    map_len = ((0x1000 + page_size - 1) // page_size) * page_size
    with mmap.mmap(fd, map_len, mmap.MAP_SHARED, mmap.PROT_READ,
                   offset=0) as mem:
        for off, (name, size, fields) in NVME_REGS.items():
            if name in WRITE_ONLY_REGS:
                print(f"[0x{off:02X}] [{name}] : "
                      f"(WO, skipped - write-only, read value not meaningful)")
                continue
            val = read_reg(mem, off, size)
            if name == "CAP" and val == 0xFFFFFFFFFFFFFFFF:
                print("Warning: CAP reads all ones; BAR0 may not be "
                      "configured or the device is not responding.",
                      file=sys.stderr)
            print(f"[0x{off:02X}] [{name}] : 0x{val:0{16 if size == 8 else 8}X}")
            decoded = decode_reg(val, fields)
            for (lo, hi, fname, acc, fval) in decoded:
                print(f"         -- [{hi}:{lo}] [{acc}] {fname} : 0x{fval:X}")
            note = _reg_note(name, val, decoded)
            if note:
                print(f"         -> {note}")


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


def main(argv=None):
    parser = argparse.ArgumentParser(description="Simple NVMe 2.1 register dumper")
    parser.add_argument("-s", "--show", type=str,
                        help="PCI BDF (e.g. 0000:04:00.0)")
    args = parser.parse_args(argv)

    if not args.show:
        parser.print_usage(sys.stderr)
        print("error: -s/--show is required", file=sys.stderr)
        return 2

    try:
        bdf = normalize_bdf(args.show)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        check_nvme_device(bdf)
    except FileNotFoundError:
        print(f"Error: PCI device {bdf} not found "
              f"(check the BDF, e.g. with 'lspci').", file=sys.stderr)
        return 1
    except PermissionError:
        print(f"Error: permission denied reading {bdf}; "
              f"try running with sudo.", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    path = f"/sys/bus/pci/devices/{bdf}/resource0"
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        print(f"Error: {path} not found; BAR0 may not be exposed.",
              file=sys.stderr)
        return 1
    except PermissionError:
        print(f"Error: permission denied opening {path}; "
              f"try running with sudo.", file=sys.stderr)
        return 1

    try:
        dump_registers_from_fd(fd)
    except (OSError, ValueError) as exc:
        print(f"Error: failed to dump registers: {exc}", file=sys.stderr)
        return 1
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
