#!/usr/bin/env python3
"""Known-vector unit tests for simpleNVMe register decoding.

Run with:  python3 -m unittest test_simpleNVMe -v
All vectors are hand-computed from the NVMe 2.1 field tables;
no hardware is required. Any failure exits non-zero.
"""

import io
import json
import struct
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from unittest import mock
from pathlib import Path

import simpleNVMe as nvme


def decoded_dict(reg_name, val):
    """Decode val with reg_name's field table into {field: value}."""
    for _off, (name, _size, fields) in nvme.NVME_REGS.items():
        if name == reg_name:
            return {fname: fval
                    for (_lo, _hi, fname, _acc, fval)
                    in nvme.decode_reg(val, fields)}
    raise KeyError(reg_name)


class TestVS(unittest.TestCase):
    def test_vs_1_2_1(self):
        # 0x00010201 must decode as version 1.2.1:
        # MJR = bits 31:16 = 1, MNR = bits 15:8 = 2, TER = bits 7:0 = 1.
        fields = decoded_dict("VS", 0x00010201)
        self.assertEqual(fields["MJR"], 1)
        self.assertEqual(fields["MNR"], 2)
        self.assertEqual(fields["TER"], 1)
        self.assertEqual(nvme.format_version(0x00010201), "1.2.1")

    def test_vs_2_0_0(self):
        self.assertEqual(nvme.format_version(0x00020000), "2.0.0")
        fields = decoded_dict("VS", 0x00020000)
        self.assertEqual(fields["MJR"], 2)
        self.assertEqual(fields["MNR"], 0)
        self.assertEqual(fields["TER"], 0)


class TestCAP(unittest.TestCase):
    # MQES=0x1FF, CQR=1, AMS=0, TO=4, DSTRD=1, NSSRS=0, CSS=1,
    # MPSMIN=0, MPSMAX=0, PMRS=0, CMBS=0
    CAP_EXAMPLE = 0x00000021040101FF

    def test_cap_fields(self):
        fields = decoded_dict("CAP", self.CAP_EXAMPLE)
        self.assertEqual(fields["MQES"], 0x1FF)   # bits 15:0
        self.assertEqual(fields["CQR"], 1)        # bit 16
        self.assertEqual(fields["AMS"], 0)        # bits 18:17
        self.assertEqual(fields["TO"], 4)         # bits 31:24
        self.assertEqual(fields["DSTRD"], 1)      # bits 35:32
        self.assertEqual(fields["NSSRS"], 0)      # bit 36
        self.assertEqual(fields["CSS"], 1)        # bits 44:37
        self.assertEqual(fields["BPS"], 0)        # bit 45
        self.assertEqual(fields["MPSMIN"], 0)     # bits 51:48
        self.assertEqual(fields["MPSMAX"], 0)     # bits 55:52

    def test_cap_high_fields(self):
        # NVMe 2.x layout: NSSRS=1, BPS=1, CPS=2, MPSMIN=2, MPSMAX=3,
        # PMRS=1 (bit 56), CMBS=1 (bit 57), NSSS=1 (bit 58),
        # CRWMS=1 (bit 59), CRIMS=1 (bit 60)
        val = ((1 << 36) | (1 << 45) | (2 << 46) | (2 << 48)
               | (3 << 52) | (1 << 56) | (1 << 57) | (1 << 58)
               | (1 << 59) | (1 << 60))
        fields = decoded_dict("CAP", val)
        self.assertEqual(fields["NSSRS"], 1)
        self.assertEqual(fields["BPS"], 1)
        self.assertEqual(fields["CPS"], 2)
        self.assertEqual(fields["MPSMIN"], 2)
        self.assertEqual(fields["MPSMAX"], 3)
        self.assertEqual(fields["PMRS"], 1)
        self.assertEqual(fields["CMBS"], 1)
        self.assertEqual(fields["NSSS"], 1)
        self.assertEqual(fields["CRWMS"], 1)
        self.assertEqual(fields["CRIMS"], 1)


class TestCC(unittest.TestCase):
    def test_cc_example(self):
        # EN=1, IOSQES=6 (64-byte SQ entries), IOCQES=4 (16-byte CQ entries)
        fields = decoded_dict("CC", 0x00460001)
        self.assertEqual(fields["EN"], 1)         # bit 0
        self.assertEqual(fields["CSS"], 0)        # bits 6:4
        self.assertEqual(fields["MPS"], 0)        # bits 10:7
        self.assertEqual(fields["AMS"], 0)        # bits 13:11
        self.assertEqual(fields["SHN"], 0)        # bits 15:14
        self.assertEqual(fields["IOSQES"], 6)     # bits 19:16
        self.assertEqual(fields["IOCQES"], 4)     # bits 23:20
        self.assertEqual(fields["CRIME"], 0)      # bit 24

    def test_cc_all_fields(self):
        val = (1 | (2 << 4) | (3 << 7) | (1 << 11) | (2 << 14)
               | (7 << 16) | (5 << 20) | (1 << 24))
        fields = decoded_dict("CC", val)
        self.assertEqual(fields["CSS"], 2)
        self.assertEqual(fields["MPS"], 3)
        self.assertEqual(fields["AMS"], 1)
        self.assertEqual(fields["SHN"], 2)
        self.assertEqual(fields["IOSQES"], 7)
        self.assertEqual(fields["IOCQES"], 5)
        self.assertEqual(fields["CRIME"], 1)


class TestCSTS(unittest.TestCase):
    def test_csts_ready(self):
        fields = decoded_dict("CSTS", 0x00000001)
        self.assertEqual(fields["RDY"], 1)        # bit 0
        self.assertEqual(fields["CFS"], 0)        # bit 1
        self.assertEqual(fields["SHST"], 0)       # bits 3:2
        self.assertEqual(fields["NSSRO"], 0)      # bit 4
        self.assertEqual(fields["PP"], 0)         # bit 5
        self.assertEqual(fields["ST"], 0)         # bit 6

    def test_csts_shutdown_complete(self):
        # RDY=1, SHST=2 (shutdown complete), NSSRO=1, PP=1, ST=1
        val = 1 | (2 << 2) | (1 << 4) | (1 << 5) | (1 << 6)
        fields = decoded_dict("CSTS", val)
        self.assertEqual(fields["SHST"], 2)
        self.assertEqual(fields["NSSRO"], 1)
        self.assertEqual(fields["PP"], 1)
        self.assertEqual(fields["ST"], 1)
        self.assertEqual(nvme.shst_text(2), "Shutdown processing complete")
        self.assertEqual(nvme.shst_text(0),
                         "Normal operation (no shutdown in progress)")


class TestQueues(unittest.TestCase):
    def test_aqa(self):
        fields = decoded_dict("AQA", 0x003F003F)
        self.assertEqual(fields["ASQS"], 0x3F)    # bits 11:0 -> 64 entries
        self.assertEqual(fields["ACQS"], 0x3F)    # bits 27:16 -> 64 entries

    def test_asq_acq_base(self):
        asq = decoded_dict("ASQ", 0x0000000020000000)
        self.assertEqual(asq["ASQB"], 0x20000)    # bits 63:12
        acq = decoded_dict("ACQ", 0x0000000020010000)
        self.assertEqual(acq["ACQB"], 0x20010)


class TestCMB(unittest.TestCase):
    def test_cmbloc(self):
        # NVMe 2.x: BIR=2, CQMMS=1, CDPCILS=1, CQDA=1, OFST=0x10
        val = 2 | (1 << 3) | (1 << 6) | (1 << 8) | (0x10 << 12)
        fields = decoded_dict("CMBLOC", val)
        self.assertEqual(fields["BIR"], 2)        # bits 2:0
        self.assertEqual(fields["CQMMS"], 1)      # bit 3
        self.assertEqual(fields["CQPDS"], 0)      # bit 4
        self.assertEqual(fields["CDPMLS"], 0)     # bit 5
        self.assertEqual(fields["CDPCILS"], 1)    # bit 6
        self.assertEqual(fields["CDMMMS"], 0)     # bit 7
        self.assertEqual(fields["CQDA"], 1)       # bit 8
        self.assertEqual(fields["OFST"], 0x10)    # bits 31:12

    def test_cmbsz(self):
        # NVMe 2.x: SQS=1, CQS=1, LISTS=1, RDS=1, WDS=1, SZU=1
        # (64KiB units), SZ=0x10 -> 1 MiB
        val = 0x1F | (1 << 8) | (0x10 << 12)
        fields = decoded_dict("CMBSZ", val)
        self.assertEqual(fields["SQS"], 1)        # bit 0
        self.assertEqual(fields["CQS"], 1)        # bit 1
        self.assertEqual(fields["LISTS"], 1)      # bit 2
        self.assertEqual(fields["RDS"], 1)        # bit 3
        self.assertEqual(fields["WDS"], 1)        # bit 4
        self.assertEqual(fields["SZU"], 1)        # bits 11:8
        self.assertEqual(fields["SZ"], 0x10)      # bits 31:12
        self.assertEqual(nvme.cmb_size_bytes(val), 1024 * 1024)

    def test_cmbsz_reserved_szu_rejected(self):
        with self.assertRaises(ValueError):
            nvme.cmb_size_bytes(7 << 8)


class TestDecodeReg(unittest.TestCase):
    def test_masking(self):
        decoded = nvme.decode_reg(0xFF, [(4, 7, "HIGH", "RO")])
        self.assertEqual(decoded[0][4], 0xF)

    def test_write_only_regs_marked(self):
        self.assertIn("NSSR", nvme.WRITE_ONLY_REGS)
        self.assertIn("INTMC", nvme.WRITE_ONLY_REGS)


class TestNormalizeBdf(unittest.TestCase):
    def test_short_form(self):
        self.assertEqual(nvme.normalize_bdf("04:00.0"), "0000:04:00.0")

    def test_full_form_lowercased(self):
        self.assertEqual(nvme.normalize_bdf("0000:0A:1F.7"), "0000:0a:1f.7")

    def test_invalid(self):
        for bad in ("", "hello", "04:00", "04:00.00", "zz:00.0", "4:0.0"):
            with self.assertRaises(ValueError, msg=bad):
                nvme.normalize_bdf(bad)


# ---------------------------------------------------------------------------
# Batch 3: snapshot / diff / reset (all against a fake register space;
# no test in this file ever touches real hardware)
# ---------------------------------------------------------------------------

class FakeMem:
    """Bytearray-backed fake BAR0 with NVMe reset side effects.

    Supports the len/seek/read/write surface the tool uses. Writes
    are logged as (offset, value) and trigger hardware-like
    behaviour modelled on a strict NVMe 2.x controller: clearing
    CC.EN drops CSTS.RDY and clears AQA/ASQ/ACQ (so a reset that
    re-enables without restoring admin queues fails); setting
    CC.EN with a zero ASQ/ACQ base sets CSTS.CFS and never becomes
    ready; CC.SHN!=0 and the NSSD magics set CSTS.SHST=2; writing
    the NSSR magic sets CSTS.NSSRO, drops RDY, clears CC.EN and
    clears AQA/ASQ/ACQ; writing CSTS with NSSRO=1 clears NSSRO
    (write-1-to-clear) and leaves the RO bits untouched. Set
    ``stuck_rdy=True`` to model a controller whose RDY never
    follows EN (timeout path), or ``stuck_nssro=True`` for one
    whose NSSRO never clears.
    """

    def __init__(self, cap=0x00000021040101FF, cc=0x00460001,
                 csts=0x00000001):
        self.buf = bytearray(0x1000)
        self.pos = 0
        self.write_log = []
        self.stuck_rdy = False
        self.stuck_nssro = False
        # QEMU 8.2 behaviour: SHST only completes once EN is
        # cleared after a shutdown notification.
        self.shst_on_disable_only = False
        self.set_reg(0x00, 8, cap)
        self.set_reg(0x08, 4, 0x00010201)   # VS 1.2.1
        self.set_reg(0x14, 4, cc)
        self.set_reg(0x1C, 4, csts)
        self.set_reg(0x24, 4, 0x003F003F)   # AQA
        self.set_reg(0x28, 8, 0x0000000020000000)
        self.set_reg(0x30, 8, 0x0000000020010000)

    def set_reg(self, offset, size, value):
        """Directly set a register without logging or side effects."""
        fmt = "<I" if size == 4 else "<Q"
        self.buf[offset:offset + size] = struct.pack(fmt, value)

    def get_reg(self, offset, size):
        fmt = "<I" if size == 4 else "<Q"
        return struct.unpack(fmt, self.buf[offset:offset + size])[0]

    def __len__(self):
        return len(self.buf)

    def seek(self, offset):
        self.pos = offset

    def read(self, size):
        data = bytes(self.buf[self.pos:self.pos + size])
        self.pos += len(data)
        return data

    def write(self, data):
        offset = self.pos
        old_value = int.from_bytes(
            self.buf[offset:offset + len(data)], "little")
        self.buf[offset:offset + len(data)] = data
        self.pos += len(data)
        value = int.from_bytes(data, "little")
        self.write_log.append((offset, value))
        self._side_effects(offset, value, old_value)
        return len(data)

    def _clear_admin_queues(self):
        self.set_reg(0x24, 4, 0)
        self.set_reg(0x28, 8, 0)
        self.set_reg(0x30, 8, 0)

    def _side_effects(self, offset, value, old_value=0):
        if offset == 0x1C:  # CSTS: NSSRO is write-1-to-clear
            csts = old_value
            if (value >> 4) & 0x1 and not self.stuck_nssro:
                csts &= ~(1 << 4)
            self.set_reg(0x1C, 4, csts)
        elif offset == 0x14:  # CC
            csts = self.get_reg(0x1C, 4)
            new_shn = (value >> 14) & 0x3
            old_shn = (old_value >> 14) & 0x3
            if new_shn == 0:
                csts &= ~(0x3 << 2)  # SHST back to normal operation
            elif new_shn != old_shn and not self.shst_on_disable_only:
                # Shutdown processing triggers on a fresh SHN
                # notification; rewriting the same SHN value does
                # not retrigger it (QEMU guest-verified).
                csts |= (2 << 2)
            if value & 0x1:  # EN=1
                if not self.stuck_rdy:
                    if self.get_reg(0x28, 8) == 0 \
                            or self.get_reg(0x30, 8) == 0:
                        # Strict controller: enabling with no admin
                        # queues is a fatal error, never ready.
                        csts = (csts | 0x2) & ~0x1
                    else:
                        csts |= 0x1
            else:  # EN=0: controller reset clears admin queues
                self._clear_admin_queues()
                if self.shst_on_disable_only and new_shn:
                    csts |= (2 << 2)
                if not self.stuck_rdy:
                    csts &= ~0x1
            self.set_reg(0x1C, 4, csts)
        elif offset == 0x20:  # NSSR
            if value == nvme.NSSR_MAGIC:
                csts = self.get_reg(0x1C, 4)
                self.set_reg(0x1C, 4, (csts | (1 << 4)) & ~0x1)
                self.set_reg(0x14, 4, self.get_reg(0x14, 4) & ~0x1)
                self._clear_admin_queues()
        elif offset == 0x64:  # NSSD
            if value in (nvme.NSSD_NORMAL_MAGIC,
                         nvme.NSSD_ABRUPT_MAGIC):
                csts = self.get_reg(0x1C, 4)
                self.set_reg(0x1C, 4, csts | (2 << 2))


class FakeClock:
    """Deterministic clock: sleep() advances monotonic time."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def fake_factory(mem):
    """Build a mem_factory yielding ``mem`` (records writable flag)."""
    calls = []

    @contextmanager
    def factory(bdf, writable=False):
        calls.append((bdf, writable))
        yield mem

    factory.calls = calls
    return factory


class TestWriteReg(unittest.TestCase):
    def test_write_and_read_back(self):
        mem = FakeMem()
        nvme.write_reg(mem, 0x14, 4, 0x00460000)
        self.assertEqual(nvme.read_reg(mem, 0x14, 4), 0x00460000)
        self.assertEqual(mem.write_log, [(0x14, 0x00460000)])

    def test_write_out_of_range_value_rejected(self):
        mem = FakeMem()
        with self.assertRaises(ValueError):
            nvme.write_reg(mem, 0x14, 4, 0x1_0000_0000)
        self.assertEqual(mem.write_log, [])

    def test_write_out_of_bounds_rejected(self):
        mem = FakeMem()
        with self.assertRaises(ValueError):
            nvme.write_reg(mem, 0x1000, 4, 1)

    def test_write_via_buffer_mapping_lands_exact_bytes(self):
        # Real mappings take the pack_into path (byte stores);
        # QEMU 8.2's NVMe MMIO mangles wide memcpy-style stores
        # (AQA high half lost, ASQ/ACQ masked), so the exact
        # bytes must land through the buffer path.
        import mmap as mmap_mod
        import os
        with tempfile.TemporaryFile() as fh:
            fh.write(b"\x00" * 0x1000)
            fh.flush()
            with mmap_mod.mmap(fh.fileno(), 0x1000,
                               mmap_mod.MAP_SHARED,
                               mmap_mod.PROT_READ | mmap_mod.PROT_WRITE) as mem:
                nvme.write_reg(mem, 0x24, 4, 0x001F001F)
                nvme.write_reg(mem, 0x28, 8, 0x0000000002BC5000)
                nvme.write_reg(mem, 0x30, 8, 0x0000000002BC4000)
                self.assertEqual(nvme.read_reg(mem, 0x24, 4), 0x001F001F)
                self.assertEqual(nvme.read_reg(mem, 0x28, 8), 0x2BC5000)
                self.assertEqual(nvme.read_reg(mem, 0x30, 8), 0x2BC4000)
                self.assertEqual(bytes(mem[0x24:0x28]),
                                 struct.pack("<I", 0x001F001F))


class TestCollectAndDump(unittest.TestCase):
    def test_collect_registers(self):
        regs = nvme.collect_registers(FakeMem())
        self.assertEqual(regs["CAP"]["raw"], 0x00000021040101FF)
        self.assertEqual(regs["CC"]["raw"], 0x00460001)
        self.assertTrue(regs["NSSR"]["skipped"])
        self.assertIsNone(regs["NSSR"]["raw"])
        cc_fields = {f["name"]: f["value"] for f in regs["CC"]["fields"]}
        self.assertEqual(cc_fields["EN"], 1)
        self.assertEqual(cc_fields["IOSQES"], 6)

    def test_format_dump_matches_legacy_lines(self):
        text = nvme.format_dump(nvme.collect_registers(FakeMem()))
        self.assertIn("[0x00] [CAP] : 0x00000021040101FF", text)
        self.assertIn("-- [0:0] [RW] EN : 0x1", text)
        self.assertIn("(WO, skipped", text)


class TestSnapshot(unittest.TestCase):
    def test_snapshot_schema_and_json_round_trip(self):
        snap = nvme.build_snapshot(
            "0000:04:00.0", nvme.collect_registers(FakeMem()),
            timestamp="2026-12-13T12:00:00Z")
        self.assertEqual(snap["schema"], "simpleNVMe-snapshot/1")
        self.assertEqual(snap["bdf"], "0000:04:00.0")
        self.assertEqual(snap["timestamp"], "2026-12-13T12:00:00Z")
        cap = snap["registers"]["CAP"]
        self.assertEqual(cap["raw"], 0x00000021040101FF)
        self.assertEqual(cap["raw_hex"], "0x00000021040101FF")
        self.assertIsNone(snap["registers"]["NSSR"]["raw"])
        parsed = json.loads(nvme.snapshot_to_json(snap))
        self.assertEqual(parsed, snap)

    def test_snapshot_default_timestamp_is_iso8601_z(self):
        snap = nvme.build_snapshot("0000:04:00.0",
                                   nvme.collect_registers(FakeMem()))
        self.assertTrue(snap["timestamp"].endswith("Z"))
        self.assertIn("T", snap["timestamp"])


class TestDiff(unittest.TestCase):
    def _snap(self, mem):
        return nvme.build_snapshot("0000:04:00.0",
                                   nvme.collect_registers(mem),
                                   timestamp="2026-12-13T12:00:00Z")

    def test_no_differences(self):
        changes = nvme.diff_snapshots(self._snap(FakeMem()),
                                      self._snap(FakeMem()))
        self.assertEqual(changes, [])
        self.assertIn("No differences", nvme.format_diff(changes))

    def test_field_level_changes(self):
        old = self._snap(FakeMem())
        mem = FakeMem()
        mem.set_reg(0x14, 4, 0x00460000)        # CC.EN 1 -> 0
        mem.set_reg(0x1C, 4, 0x00000000)        # CSTS.RDY 1 -> 0
        mem.set_reg(0x24, 4, 0x007F003F)        # AQA.ACQS 0x3F -> 0x7F
        changes = nvme.diff_snapshots(old, self._snap(mem))
        by_reg = {c["register"]: c for c in changes}
        self.assertEqual(set(by_reg), {"CC", "CSTS", "AQA"})
        cc_fields = {f["name"]: f for f in by_reg["CC"]["fields"]}
        self.assertEqual(cc_fields["EN"]["old"], 1)
        self.assertEqual(cc_fields["EN"]["new"], 0)
        aqa_fields = {f["name"]: f for f in by_reg["AQA"]["fields"]}
        self.assertEqual(aqa_fields["ACQS"]["old"], 0x3F)
        self.assertEqual(aqa_fields["ACQS"]["new"], 0x7F)
        text = nvme.format_diff(changes, "a.json", "b.json")
        self.assertIn("3 register(s) differ", text)
        self.assertIn("EN : 0x1 -> 0x0", text)

    def test_missing_register_reported(self):
        old = self._snap(FakeMem())
        new = self._snap(FakeMem())
        del new["registers"]["CMBSZ"]
        changes = nvme.diff_snapshots(old, new)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["register"], "CMBSZ")
        self.assertEqual(changes[0]["missing"], "new")


class TestControllerReset(unittest.TestCase):
    def test_write_order_and_final_state(self):
        mem = FakeMem()
        clock = FakeClock()
        csts = nvme.controller_reset(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        # EN cleared first (other CC bits preserved); the fake
        # controller clears AQA/ASQ/ACQ on EN=0, so the reset must
        # restore them (in AQA, ASQ, ACQ order) before EN is set.
        self.assertEqual(mem.write_log, [
            (0x14, 0x00460000),
            (0x24, 0x003F003F),
            (0x28, 0x0000000020000000),
            (0x30, 0x0000000020010000),
            (0x14, 0x00460001),
        ])
        self.assertEqual(csts & 0x1, 1)  # RDY=1
        self.assertEqual(mem.get_reg(0x14, 4), 0x00460001)
        self.assertEqual(mem.get_reg(0x28, 8), 0x0000000020000000)

    def test_reset_clears_stale_shn_on_reenable(self):
        # A stale SHN=01 notification must not linger into the
        # new enable cycle: the re-enable CC write clears SHN.
        mem = FakeMem(cc=0x00464001, csts=0x00000009)
        clock = FakeClock()
        csts = nvme.controller_reset(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log[-1], (0x14, 0x00460001))
        self.assertEqual(mem.get_reg(0x14, 4), 0x00460001)
        self.assertEqual(csts & 0x1, 1)

    def test_timeout_when_never_ready(self):
        mem = FakeMem()
        mem.stuck_rdy = True
        mem.set_reg(0x1C, 4, 0x00000001)  # RDY stuck at 1
        clock = FakeClock()
        with self.assertRaises(nvme.ResetTimeoutError):
            nvme.controller_reset(
                mem, timeout_s=0.05, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        # Only the EN-clear write happened; EN was never re-set.
        self.assertEqual(mem.write_log, [(0x14, 0x00460000)])
        self.assertGreaterEqual(clock.now, 0.05)

    def test_default_timeout_from_cap_to(self):
        # CAP.TO=4 -> 2000 ms.
        self.assertEqual(nvme.cap_timeout_s(0x00000021040101FF), 2.0)
        self.assertEqual(nvme.cap_timeout_s(0), nvme.DEFAULT_TIMEOUT_S)

    def test_cfs_after_reset_is_an_error(self):
        mem = FakeMem()
        orig_write = mem.write

        def write_with_cfs(data):
            result = orig_write(data)
            if mem.write_log[-1] == (0x14, 0x00460001):
                mem.set_reg(0x1C, 4, mem.get_reg(0x1C, 4) | 0x2)
            return result

        mem.write = write_with_cfs
        clock = FakeClock()
        with self.assertRaises(nvme.ResetError):
            nvme.controller_reset(
                mem, timeout_s=1.0, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)


class TestSubsystemReset(unittest.TestCase):
    CAP_NSSRS = 0x00000021040101FF | (1 << 36)

    def test_nssr_sequence(self):
        mem = FakeMem(cap=self.CAP_NSSRS)
        clock = FakeClock()
        csts = nvme.subsystem_reset(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        # NSSR first; the fake subsystem reset clears AQA/ASQ/ACQ,
        # so they are restored before CC.EN is set again.
        self.assertEqual(mem.write_log, [
            (0x20, 0x4E564D65),
            (0x24, 0x003F003F),
            (0x28, 0x0000000020000000),
            (0x30, 0x0000000020010000),
            (0x14, 0x00460001),
        ])
        self.assertEqual(csts & 0x1, 1)          # RDY back to 1
        self.assertEqual((csts >> 4) & 0x1, 1)   # NSSRO set

    def test_stale_nssro_cleared_before_nssr(self):
        # NSSRO left set by an earlier subsystem reset: it must be
        # cleared (write-1-to-clear) before NSSR is written, or
        # the NSSRO=1 wait would pass before this reset starts.
        mem = FakeMem(cap=self.CAP_NSSRS, csts=0x00000011)
        clock = FakeClock()
        csts = nvme.subsystem_reset(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log[0], (0x1C, 1 << 4))
        self.assertEqual(mem.write_log[1], (0x20, 0x4E564D65))
        self.assertEqual((csts >> 4) & 0x1, 1)   # set by this reset
        self.assertEqual(csts & 0x1, 1)          # RDY back to 1

    def test_stuck_nssro_aborts_before_nssr(self):
        mem = FakeMem(cap=self.CAP_NSSRS, csts=0x00000011)
        mem.stuck_nssro = True
        clock = FakeClock()
        with self.assertRaises(nvme.ResetTimeoutError):
            nvme.subsystem_reset(
                mem, timeout_s=0.05, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        # Only the NSSRO clear was attempted; NSSR never written.
        self.assertEqual(mem.write_log, [(0x1C, 1 << 4)])

    def test_unsupported_when_nssrs_clear(self):
        mem = FakeMem()  # CAP.NSSRS=0
        clock = FakeClock()
        with self.assertRaises(nvme.UnsupportedResetError):
            nvme.subsystem_reset(
                mem, timeout_s=1.0, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log, [])  # nothing was written

    def test_nssr_magic_value(self):
        self.assertEqual(nvme.NSSR_MAGIC, 0x4E564D65)
        # 0x4E564D65 spells "NVMe" MSB-first; in little-endian
        # memory order the bytes are e, M, V, N.
        self.assertEqual(nvme.NSSR_MAGIC.to_bytes(4, "little"), b"eMVN")


class TestWaitForCsts(unittest.TestCase):
    def test_immediate_success_no_sleep(self):
        mem = FakeMem()
        clock = FakeClock()
        csts = nvme.wait_for_csts(mem, "RDY", 1, 1.0, 0.01,
                                  clock.sleep, clock.monotonic)
        self.assertEqual(csts, 1)
        self.assertEqual(clock.now, 0.0)

    def test_invalid_arguments(self):
        mem = FakeMem()
        with self.assertRaises(ValueError):
            nvme.wait_for_csts(mem, "RDY", 1, -1, 0.01)
        with self.assertRaises(ValueError):
            nvme.wait_for_csts(mem, "RDY", 1, 1.0, 0)


class TestCliCompat(unittest.TestCase):
    def test_legacy_invocation_is_dump(self):
        args = nvme.parse_args(["-s", "04:00.0"])
        self.assertEqual(args.command, "dump")
        self.assertEqual(args.show, "04:00.0")

    def test_subcommand_first_and_last(self):
        self.assertEqual(
            nvme.parse_args(["dump", "-s", "04:00.0"]).command, "dump")
        self.assertEqual(
            nvme.parse_args(["-s", "04:00.0", "dump"]).command, "dump")
        args = nvme.parse_args(["snapshot", "-s", "04:00.0", "-o", "x.json"])
        self.assertEqual(args.command, "snapshot")
        self.assertEqual(args.output, "x.json")
        args = nvme.parse_args(["reset", "-s", "04:00.0", "--yes"])
        self.assertEqual(args.method, "controller")
        self.assertTrue(args.yes)


class TestCliEndToEnd(unittest.TestCase):
    def run_main(self, argv, mem, input_fn=None):
        out, err = io.StringIO(), io.StringIO()
        factory = fake_factory(mem)
        with redirect_stdout(out), redirect_stderr(err):
            code = nvme.main(argv, mem_factory=factory,
                             input_fn=input_fn or (lambda prompt: "n"))
        return code, out.getvalue(), err.getvalue(), factory

    def test_legacy_dump_via_main(self):
        code, out, _err, factory = self.run_main(["-s", "04:00.0"],
                                                 FakeMem())
        self.assertEqual(code, 0)
        self.assertIn("[CAP]", out)
        self.assertEqual(factory.calls, [("0000:04:00.0", False)])

    def test_snapshot_diff_end_to_end(self):
        mem = FakeMem()
        with tempfile.TemporaryDirectory() as tmp:
            before = str(Path(tmp) / "before.json")
            after = str(Path(tmp) / "after.json")
            code, _o, _e, _f = self.run_main(
                ["snapshot", "-s", "04:00.0", "-o", before], mem)
            self.assertEqual(code, 0)
            mem.set_reg(0x24, 4, 0x007F003F)  # AQA.ACQS changes
            code, _o, _e, _f = self.run_main(
                ["snapshot", "-s", "04:00.0", "-o", after], mem)
            self.assertEqual(code, 0)

            code, out, _e, _f = self.run_main(["diff", before, after], mem)
            self.assertEqual(code, 1)  # differences found
            self.assertIn("AQA", out)
            self.assertIn("ACQS : 0x3F -> 0x7F", out)

            code, out, _e, _f = self.run_main(["diff", before, before], mem)
            self.assertEqual(code, 0)  # no differences
            self.assertIn("No differences", out)

            code, _o, err, _f = self.run_main(
                ["diff", before, str(Path(tmp) / "nope.json")], mem)
            self.assertEqual(code, 2)  # file error
            self.assertIn("no such file", err)

    def test_snapshot_to_stdout_is_pure_json(self):
        code, out, _e, _f = self.run_main(["snapshot", "-s", "04:00.0"],
                                          FakeMem())
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["registers"]["VS"]["raw"], 0x00010201)

    def test_reset_requires_confirmation(self):
        mem = FakeMem()
        code, out, err, _f = self.run_main(
            ["reset", "-s", "04:00.0"], mem,
            input_fn=lambda prompt: "n")
        self.assertEqual(code, 1)
        self.assertIn("Reset plan", out)
        self.assertIn("Aborted", err)
        self.assertEqual(mem.write_log, [])

    def test_reset_yes_writes_and_dumps(self):
        mem = FakeMem()
        code, out, _e, factory = self.run_main(
            ["reset", "-s", "04:00.0", "--yes"], mem)
        self.assertEqual(code, 0)
        self.assertEqual(factory.calls, [("0000:04:00.0", True)])
        self.assertEqual(mem.write_log, [
            (0x14, 0x00460000),
            (0x24, 0x003F003F),
            (0x28, 0x0000000020000000),
            (0x30, 0x0000000020010000),
            (0x14, 0x00460001),
        ])
        self.assertIn("Post-reset dump", out)
        self.assertIn("RDY=1", out)

    def test_reset_subsystem_unsupported_via_cli(self):
        mem = FakeMem()  # NSSRS=0
        code, _o, err, _f = self.run_main(
            ["reset", "-s", "04:00.0", "--method", "subsystem", "--yes"],
            mem)
        self.assertEqual(code, 1)
        self.assertIn("NSSRS=0", err)
        self.assertEqual(mem.write_log, [])


class TestDriverBoundHint(unittest.TestCase):
    """EINVAL/EIO from resource0 access must hint at unbinding.

    QEMU testing showed Linux rejects sysfs resource0 mmap with
    EINVAL (22) and read with EIO (5) while the kernel nvme driver
    is bound; dump/snapshot must say so (with the unbind command
    for the actual BDF) instead of a bare "[Errno 22] ...".
    Other errnos keep their original message.
    """

    UNBIND_CMD = ("echo 0000:04:00.0 > "
                  "/sys/bus/pci/drivers/nvme/unbind")

    def run_main_raising(self, argv, exc):
        @contextmanager
        def factory(bdf, writable=False):
            raise exc
            yield  # pragma: no cover - unreachable, keeps generator

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = nvme.main(argv, mem_factory=factory)
        return code, out.getvalue(), err.getvalue()

    def test_dump_einval_hints_unbind(self):
        code, _out, err = self.run_main_raising(
            ["dump", "-s", "04:00.0"],
            OSError(22, "Invalid argument"))
        self.assertEqual(code, 1)
        self.assertIn("unbind", err)
        self.assertIn(self.UNBIND_CMD, err)

    def test_snapshot_eio_hints_unbind(self):
        code, _out, err = self.run_main_raising(
            ["snapshot", "-s", "04:00.0"],
            OSError(5, "Input/output error"))
        self.assertEqual(code, 1)
        self.assertIn("unbind", err)
        self.assertIn(self.UNBIND_CMD, err)

    def test_dump_eacces_has_no_unbind_hint(self):
        code, _out, err = self.run_main_raising(
            ["dump", "-s", "04:00.0"],
            OSError(13, "Permission denied"))
        self.assertEqual(code, 1)
        self.assertNotIn("unbind", err)
        self.assertIn("permission denied", err)
        self.assertIn("sudo", err)

    def test_open_bar0_mmap_einval_hints_unbind(self):
        with mock.patch.object(nvme, "check_nvme_device",
                               lambda bdf: None), \
                mock.patch.object(nvme.os, "open", return_value=999), \
                mock.patch.object(nvme.os, "close"), \
                mock.patch.object(
                    nvme.mmap, "mmap",
                    side_effect=OSError(22, "Invalid argument")):
            with self.assertRaises(OSError) as ctx:
                with nvme.open_bar0("0000:04:00.0"):
                    pass
        self.assertEqual(ctx.exception.errno, 22)
        self.assertIn("unbind", str(ctx.exception))
        self.assertIn(self.UNBIND_CMD, str(ctx.exception))

    def test_open_bar0_mmap_other_errno_unchanged(self):
        with mock.patch.object(nvme, "check_nvme_device",
                               lambda bdf: None), \
                mock.patch.object(nvme.os, "open", return_value=999), \
                mock.patch.object(nvme.os, "close"), \
                mock.patch.object(
                    nvme.mmap, "mmap",
                    side_effect=OSError(13, "Permission denied")):
            with self.assertRaises(OSError) as ctx:
                with nvme.open_bar0("0000:04:00.0"):
                    pass
        self.assertEqual(ctx.exception.errno, 13)
        self.assertNotIn("unbind", str(ctx.exception))

    def test_dump_from_fd_mmap_eio_hints_unbind(self):
        with mock.patch.object(
                nvme.mmap, "mmap",
                side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(OSError) as ctx:
                nvme.dump_registers_from_fd(999)
        self.assertEqual(ctx.exception.errno, 5)
        self.assertIn("unbind", str(ctx.exception))
        self.assertIn("/sys/bus/pci/drivers/nvme/unbind",
                      str(ctx.exception))


# ---------------------------------------------------------------------------
# NVMe 2.x register coverage, doorbells, offline decode, watch, JSON,
# write guards, CC field editing, shutdown, list, info
# ---------------------------------------------------------------------------

class TestFieldTables(unittest.TestCase):
    def test_tables_well_formed(self):
        self.assertEqual(nvme.validate_field_tables(), [])

    def test_all_spec_registers_present(self):
        names = {name for (_o, (name, _s, _f)) in nvme.NVME_REGS.items()}
        expected = {
            "CAP", "VS", "INTMS", "INTMC", "CC", "CSTS", "NSSR",
            "AQA", "ASQ", "ACQ", "CMBLOC", "CMBSZ", "BPINFO",
            "BPRSEL", "BPMBL", "CMBMSC", "CMBSTS", "CMBEBS",
            "CMBSWTP", "NSSD", "CRTO", "PMRCAP", "PMRCTL",
            "PMRSTS", "PMREBS", "PMRSWTP", "PMRMSCL", "PMRMSCU",
        }
        self.assertEqual(names, expected)

    def test_offsets(self):
        offsets = {name: off
                   for off, (name, _s, _f) in nvme.NVME_REGS.items()}
        self.assertEqual(offsets["BPINFO"], 0x40)
        self.assertEqual(offsets["BPMBL"], 0x48)
        self.assertEqual(offsets["CMBMSC"], 0x50)
        self.assertEqual(offsets["CRTO"], 0x68)
        self.assertEqual(offsets["PMRCAP"], 0xE00)
        self.assertEqual(offsets["PMRMSCU"], 0xE18)


class TestNewRegisters(unittest.TestCase):
    def test_bpinfo(self):
        # BPSZ=0x40 (8 MiB), BRS=2, ABPID=1
        val = 0x40 | (2 << 24) | (1 << 31)
        fields = decoded_dict("BPINFO", val)
        self.assertEqual(fields["BPSZ"], 0x40)
        self.assertEqual(fields["BRS"], 2)
        self.assertEqual(fields["ABPID"], 1)

    def test_bprsel(self):
        # BPRSZ=4, BPROF=0x20, BPID=1
        val = 4 | (0x20 << 10) | (1 << 31)
        fields = decoded_dict("BPRSEL", val)
        self.assertEqual(fields["BPRSZ"], 4)
        self.assertEqual(fields["BPROF"], 0x20)
        self.assertEqual(fields["BPID"], 1)

    def test_bpmbl(self):
        fields = decoded_dict("BPMBL", 0x00000000ABCD0000)
        self.assertEqual(fields["BMBBA"], 0xABCD0)

    def test_cmbmsc(self):
        val = 1 | (1 << 1) | (0x12345 << 12)
        fields = decoded_dict("CMBMSC", val)
        self.assertEqual(fields["CRE"], 1)
        self.assertEqual(fields["CMSE"], 1)
        self.assertEqual(fields["CBA"], 0x12345)

    def test_cmbsts(self):
        self.assertEqual(decoded_dict("CMBSTS", 1)["CBAI"], 1)
        self.assertEqual(decoded_dict("CMBSTS", 0)["CBAI"], 0)

    def test_cmbebs_and_cmbswtp(self):
        # CMBWBZ=8, RBB=1, CMBSZU=2 (MiB) -> 8 MiB
        val = (8 << 8) | (1 << 4) | 2
        fields = decoded_dict("CMBEBS", val)
        self.assertEqual(fields["CMBWBZ"], 8)
        self.assertEqual(fields["RBB"], 1)
        self.assertEqual(fields["CMBSZU"], 2)
        self.assertEqual(
            nvme.elasticity_size_bytes(8, 2), 8 * 1024 * 1024)
        # CMBSWTV=3, CMBSWTU=3 (GiB/s)
        val = (3 << 8) | 3
        fields = decoded_dict("CMBSWTP", val)
        self.assertEqual(fields["CMBSWTV"], 3)
        self.assertEqual(fields["CMBSWTU"], 3)
        self.assertEqual(
            nvme.throughput_bytes_per_sec(3, 3), 3 * 1024 ** 3)

    def test_crto(self):
        val = 20 | (10 << 16)  # CRWMT=20 (10s), CRIMT=10 (5s)
        fields = decoded_dict("CRTO", val)
        self.assertEqual(fields["CRWMT"], 20)
        self.assertEqual(fields["CRIMT"], 10)

    def test_pmrcap(self):
        # RDS=1, WDS=1, BIR=4, PMRTU=1, PMRWBM=0b0011, PMRTO=5, CMSS=1
        val = ((1 << 3) | (1 << 4) | (4 << 5) | (1 << 8)
               | (0b0011 << 10) | (5 << 16) | (1 << 24))
        fields = decoded_dict("PMRCAP", val)
        self.assertEqual(fields["RDS"], 1)
        self.assertEqual(fields["WDS"], 1)
        self.assertEqual(fields["BIR"], 4)
        self.assertEqual(fields["PMRTU"], 1)
        self.assertEqual(fields["PMRWBM"], 0b0011)
        self.assertEqual(fields["PMRTO"], 5)
        self.assertEqual(fields["CMSS"], 1)

    def test_pmrctl_pmrsts(self):
        self.assertEqual(decoded_dict("PMRCTL", 1)["EN"], 1)
        # ERR=0x12, NRDY=1, HSTS=2, CBAI=1
        val = 0x12 | (1 << 8) | (2 << 9) | (1 << 12)
        fields = decoded_dict("PMRSTS", val)
        self.assertEqual(fields["ERR"], 0x12)
        self.assertEqual(fields["NRDY"], 1)
        self.assertEqual(fields["HSTS"], 2)
        self.assertEqual(fields["CBAI"], 1)

    def test_pmrebs_pmrswtp_pmrmsc(self):
        val = (4 << 8) | 1  # PMRWBZ=4, PMRSZU=1 (KiB)
        fields = decoded_dict("PMREBS", val)
        self.assertEqual(fields["PMRWBZ"], 4)
        self.assertEqual(fields["PMRSZU"], 1)
        val = (2 << 8) | 2  # PMRSWTV=2, PMRSWTU=2 (MiB/s)
        fields = decoded_dict("PMRSWTP", val)
        self.assertEqual(fields["PMRSWTV"], 2)
        self.assertEqual(fields["PMRSWTU"], 2)
        val = (1 << 1) | (0xABCDE << 12)
        fields = decoded_dict("PMRMSCL", val)
        self.assertEqual(fields["CMSE"], 1)
        self.assertEqual(fields["CBA"], 0xABCDE)
        self.assertEqual(
            decoded_dict("PMRMSCU", 0x12345678)["CBA"], 0x12345678)

    def test_nssd(self):
        fields = decoded_dict("NSSD", nvme.NSSD_NORMAL_MAGIC)
        self.assertEqual(fields["NSSC"], 0x4E726D6C)
        self.assertEqual(nvme.NSSD_NORMAL_MAGIC.to_bytes(4, "big"),
                         b"Nrml")
        self.assertEqual(nvme.NSSD_ABRUPT_MAGIC.to_bytes(4, "big"),
                         b"Abpt")

    def test_read_only_classification(self):
        for name in ("CAP", "VS", "CMBLOC", "PMRCAP", "CRTO"):
            self.assertTrue(nvme.reg_is_read_only(name), name)
        # CSTS is not read-only: NSSRO is write-1-to-clear (RWC),
        # so the register is writable but dangerous-guarded.
        for name in ("CC", "AQA", "INTMS", "PMRCTL", "NSSR", "CSTS"):
            self.assertFalse(nvme.reg_is_read_only(name), name)
        self.assertTrue(nvme.reg_is_dangerous("CC"))
        self.assertTrue(nvme.reg_is_dangerous("NSSR"))
        self.assertTrue(nvme.reg_is_dangerous("CSTS"))
        self.assertFalse(nvme.reg_is_dangerous("AQA"))
        _off, _size, fields = nvme._reg_entry("CSTS")
        access = {fname: acc for (_lo, _hi, fname, acc) in fields}
        self.assertEqual(access["NSSRO"], "RWC")


class TestDoorbells(unittest.TestCase):
    def test_stride(self):
        self.assertEqual(nvme.doorbell_stride(0), 4)
        self.assertEqual(nvme.doorbell_stride(1), 8)
        self.assertEqual(nvme.doorbell_stride(3), 32)
        with self.assertRaises(ValueError):
            nvme.doorbell_stride(16)

    def test_offsets(self):
        self.assertEqual(nvme.sq_doorbell_offset(0, 0), 0x1000)
        self.assertEqual(nvme.cq_doorbell_offset(0, 0), 0x1004)
        self.assertEqual(nvme.sq_doorbell_offset(1, 0), 0x1008)
        self.assertEqual(nvme.cq_doorbell_offset(1, 0), 0x100C)
        # DSTRD=2 -> stride 16
        self.assertEqual(nvme.sq_doorbell_offset(3, 2), 0x1000 + 6 * 16)
        self.assertEqual(nvme.cq_doorbell_offset(3, 2), 0x1000 + 7 * 16)
        with self.assertRaises(ValueError):
            nvme.sq_doorbell_offset(-1, 0)
        with self.assertRaises(ValueError):
            nvme.cq_doorbell_offset(0x10000, 0)

    def test_decode_offset_round_trip(self):
        for qid in (0, 1, 5, 100):
            for dstrd in (0, 1, 4):
                self.assertEqual(
                    nvme.decode_doorbell_offset(
                        nvme.sq_doorbell_offset(qid, dstrd), dstrd),
                    ("SQ", qid))
                self.assertEqual(
                    nvme.decode_doorbell_offset(
                        nvme.cq_doorbell_offset(qid, dstrd), dstrd),
                    ("CQ", qid))
        self.assertIsNone(nvme.decode_doorbell_offset(0x0FFC, 0))
        self.assertIsNone(nvme.decode_doorbell_offset(0x1002, 0))

    def test_decode_values(self):
        self.assertEqual(nvme.decode_sq_doorbell_value(0x0000002A),
                         {"SQT": 0x2A, "RESERVED": 0})
        self.assertEqual(nvme.decode_cq_doorbell_value(0x00010007),
                         {"CQH": 7, "RESERVED": 1})
        with self.assertRaises(ValueError):
            nvme.decode_sq_doorbell_value(0x1_0000_0000)


class TestAdminQueueValidation(unittest.TestCase):
    CAP = 0x00000021040101FF  # MQES=0x1FF, TO=4, DSTRD=1
    CC = 0x00460001           # MPS=0 (4 KiB pages)

    def good_aq(self):
        return {"AQA": 0x003F003F, "ASQ": 0x20000000,
                "ACQ": 0x20010000}

    def test_good_queues_pass(self):
        result = nvme.validate_admin_queues(
            self.good_aq(), self.CAP, self.CC)
        self.assertEqual(result["problems"], [])

    def test_zero_base_is_a_problem(self):
        aq = self.good_aq()
        aq["ASQ"] = 0
        result = nvme.validate_admin_queues(aq, self.CAP, self.CC)
        self.assertTrue(any("ASQ" in p for p in result["problems"]))

    def test_oversized_and_misaligned(self):
        aq = {"AQA": 0x02000200, "ASQ": 0x20001000, "ACQ": 0x20010000}
        cc_mps1 = self.CC | (1 << 7)  # MPS=1 -> 8 KiB pages
        result = nvme.validate_admin_queues(aq, self.CAP, cc_mps1)
        text = "; ".join(result["problems"])
        self.assertIn("MQES", text)
        self.assertIn("aligned", text)

    def test_reserved_bits_are_warnings(self):
        aq = self.good_aq()
        aq["ASQ"] |= 0x40
        result = nvme.validate_admin_queues(aq, self.CAP, self.CC)
        self.assertEqual(result["problems"], [])
        self.assertTrue(result["warnings"])


class TestResetAdminQueueRestore(unittest.TestCase):
    def test_reset_aborts_on_zero_asq_without_writing(self):
        mem = FakeMem()
        mem.set_reg(0x28, 8, 0)
        clock = FakeClock()
        with self.assertRaises(nvme.ResetError) as ctx:
            nvme.controller_reset(
                mem, timeout_s=1.0, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertIn("ASQ", str(ctx.exception))
        self.assertEqual(mem.write_log, [])

    def test_reset_non_strict_proceeds_but_never_fakes_success(self):
        mem = FakeMem()
        mem.set_reg(0x28, 8, 0)
        mem.set_reg(0x30, 8, 0)
        clock = FakeClock()
        logs = []
        with self.assertRaises(nvme.ResetTimeoutError):
            nvme.controller_reset(
                mem, timeout_s=0.05, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic,
                log=logs.append, strict_admin_queues=False)
        self.assertTrue(any("WARNING" in m for m in logs))

    def test_restore_verifies_readback(self):
        mem = FakeMem()
        orig_write = mem.write

        def corrupting_write(data):
            result = orig_write(data)
            if mem.write_log[-1][0] == 0x28:
                mem.set_reg(0x28, 8, 0x99990000)
            return result

        mem.write = corrupting_write
        with self.assertRaises(nvme.ResetError):
            nvme.restore_admin_queues(
                mem, {"AQA": 0x003F003F, "ASQ": 0x20000000,
                      "ACQ": 0x20010000})

    def test_crto_preferred_for_enable_timeout(self):
        cap = 0x00000021040101FF  # TO=4 -> 2.0 s
        crto = 40 | (10 << 16)    # CRWMT=40 -> 20 s, CRIMT=10 -> 5 s
        self.assertEqual(nvme.ready_timeout_s(cap, crto, 0x00460001),
                         20.0)
        cc_crime = 0x00460001 | (1 << 24)
        self.assertEqual(nvme.ready_timeout_s(cap, crto, cc_crime), 5.0)
        self.assertEqual(nvme.ready_timeout_s(cap, 0, 0x00460001), 2.0)


class TestShutdown(unittest.TestCase):
    def test_normal_shutdown_sequence(self):
        mem = FakeMem()
        clock = FakeClock()
        csts = nvme.shutdown_controller(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log, [
            (0x14, 0x00464001),  # SHN=01, EN still 1
            (0x14, 0x00464000),  # EN cleared
        ])
        self.assertEqual((csts >> 2) & 0x3, 2)  # SHST=2
        self.assertEqual(csts & 0x1, 0)         # RDY=0

    def test_abrupt_shutdown_shn(self):
        mem = FakeMem()
        clock = FakeClock()
        nvme.shutdown_controller(
            mem, abrupt=True, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log[0], (0x14, 0x00468001))

    def test_shutdown_with_stale_shn_retriggers(self):
        # CC.SHN already 01 (stale notification preserved across
        # a reset) with SHST back at 0: rewriting the same CC
        # value does not retrigger shutdown processing, so the
        # tool must clear SHN first and then notify again.
        mem = FakeMem(cc=0x00464001, csts=0x00000001)
        clock = FakeClock()
        csts = nvme.shutdown_controller(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log, [
            (0x14, 0x00460001),  # SHN cleared first
            (0x14, 0x00464001),  # fresh SHN=01 notification
            (0x14, 0x00464000),  # EN cleared
        ])
        self.assertEqual((csts >> 2) & 0x3, 2)
        self.assertEqual(csts & 0x1, 0)

    def test_shutdown_shst_completes_only_after_disable(self):
        # QEMU 8.2: SHST stays 0 while EN=1 even after a fresh
        # SHN notification, and completes when EN is cleared.
        # Shutdown must not error out leaving the controller
        # enabled; it clears EN and succeeds on RDY=0.
        mem = FakeMem()
        mem.shst_on_disable_only = True
        clock = FakeClock()
        logs = []
        csts = nvme.shutdown_controller(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic,
            log=logs.append)
        self.assertEqual(mem.write_log, [
            (0x14, 0x00464001),  # SHN=01
            (0x14, 0x00464000),  # EN cleared after SHST timeout
        ])
        self.assertTrue(any("clearing CC.EN anyway" in m
                            for m in logs))
        self.assertEqual((csts >> 2) & 0x3, 2)
        self.assertEqual(csts & 0x1, 0)

    def test_shutdown_when_disabled_is_error(self):
        mem = FakeMem(cc=0x00460000, csts=0)
        clock = FakeClock()
        with self.assertRaises(nvme.ResetError):
            nvme.shutdown_controller(
                mem, timeout_s=1.0, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log, [])

    def test_subsystem_shutdown(self):
        cap = 0x00000021040101FF | (1 << 58)  # NSSS=1
        mem = FakeMem(cap=cap)
        clock = FakeClock()
        csts = nvme.subsystem_shutdown(
            mem, timeout_s=1.0, poll_interval_s=0.01,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log, [(0x64, 0x4E726D6C)])
        self.assertEqual((csts >> 2) & 0x3, 2)

    def test_subsystem_shutdown_unsupported(self):
        mem = FakeMem()  # NSSS=0
        clock = FakeClock()
        with self.assertRaises(nvme.UnsupportedResetError):
            nvme.subsystem_shutdown(
                mem, timeout_s=1.0, poll_interval_s=0.01,
                sleep_fn=clock.sleep, monotonic_fn=clock.monotonic)
        self.assertEqual(mem.write_log, [])


class TestWriteGuards(unittest.TestCase):
    def test_read_only_register_refused(self):
        mem = FakeMem()
        with self.assertRaises(nvme.RegisterWriteError):
            nvme.write_register_checked(mem, "CAP", 0, confirm=True)
        self.assertEqual(mem.write_log, [])

    def test_dangerous_register_needs_confirm(self):
        mem = FakeMem()
        with self.assertRaises(nvme.RegisterWriteError):
            nvme.write_register_checked(mem, "CC", 0x00460001)
        self.assertEqual(mem.write_log, [])
        readback = nvme.write_register_checked(
            mem, "CC", 0x00460001, confirm=True)
        self.assertEqual(readback, 0x00460001)

    def test_plain_rw_register_and_readback(self):
        mem = FakeMem()
        readback = nvme.write_register_checked(mem, "AQA", 0x003F003F)
        self.assertEqual(readback, 0x003F003F)
        self.assertEqual(mem.get_reg(0x24, 4), 0x003F003F)

    def test_write_only_register_no_readback(self):
        mem = FakeMem()
        self.assertIsNone(nvme.write_register_checked(
            mem, "INTMC", 0x1, confirm=True))

    def test_value_out_of_range(self):
        mem = FakeMem()
        with self.assertRaises(ValueError):
            nvme.write_register_checked(mem, "AQA", 0x1_0000_0000)


class TestCcEditing(unittest.TestCase):
    def test_cc_with_fields(self):
        new = nvme.cc_with_fields(0x00460001, {"IOSQES": 7, "SHN": 1})
        fields = decoded_dict("CC", new)
        self.assertEqual(fields["IOSQES"], 7)
        self.assertEqual(fields["SHN"], 1)
        self.assertEqual(fields["EN"], 1)
        self.assertEqual(fields["IOCQES"], 4)

    def test_cc_with_fields_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            nvme.cc_with_fields(0, {"IOSQES": 16})
        with self.assertRaises(ValueError):
            nvme.cc_with_fields(0, {"NOPE": 1})
        with self.assertRaises(ValueError):
            nvme.cc_with_fields(0, {"RESERVED": 1})

    def test_parse_field_assignments(self):
        self.assertEqual(
            nvme.parse_field_assignments("css=0,iosqes=6"),
            {"CSS": 0, "IOSQES": 6})
        self.assertEqual(
            nvme.parse_field_assignments("shn=0x2"), {"SHN": 2})
        with self.assertRaises(ValueError):
            nvme.parse_field_assignments("bogus=1")
        with self.assertRaises(ValueError):
            nvme.parse_field_assignments("css")

    def test_validate_cc(self):
        cap = 0x00000021040101FF  # CSS bit0, MPSMIN=MAX=0, AMS=0
        ok = nvme.validate_cc(0x00460001, cap)
        self.assertEqual(ok["problems"], [])
        bad = nvme.validate_cc(0x00460001 | (1 << 7), cap)  # MPS=1
        self.assertTrue(any("MPS" in p for p in bad["problems"]))
        bad = nvme.validate_cc(0x00460001 | (3 << 14), cap)  # SHN=3
        self.assertTrue(any("SHN" in p for p in bad["problems"]))
        bad = nvme.validate_cc(0x00450001, cap)  # IOSQES=5
        self.assertTrue(any("IOSQES" in p for p in bad["problems"]))

    def test_set_cc_fields_rmw(self):
        mem = FakeMem()
        old, new = nvme.set_cc_fields(mem, {"IOSQES": 7})
        self.assertEqual(old, 0x00460001)
        self.assertEqual(new, 0x00470001)
        self.assertEqual(mem.get_reg(0x14, 4), 0x00470001)

    def test_set_cc_fields_refuses_invalid(self):
        mem = FakeMem()
        with self.assertRaises(ValueError):
            nvme.set_cc_fields(mem, {"MPS": 3})
        self.assertEqual(mem.write_log, [])
        old, new = nvme.set_cc_fields(mem, {"MPS": 3}, force=True)
        self.assertEqual(mem.get_reg(0x14, 4), new)


class TestOfflineDecode(unittest.TestCase):
    def _snapshot_file(self, tmp, mem=None):
        path = str(Path(tmp) / "snap.json")
        snap = nvme.build_snapshot(
            "0000:04:00.0", nvme.collect_registers(mem or FakeMem()),
            timestamp="2026-12-19T00:00:00Z")
        Path(path).write_text(nvme.snapshot_to_json(snap),
                              encoding="utf-8")
        return path, snap

    def test_registers_from_snapshot_redecodes_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, snap = self._snapshot_file(tmp)
            # Tamper with stored fields; decode must use raw values.
            snap["registers"]["CC"]["fields"] = []
            registers, warnings = nvme.registers_from_snapshot(snap)
            cc = {f["name"]: f["value"]
                  for f in registers["CC"]["fields"]}
            self.assertEqual(cc["EN"], 1)
            self.assertEqual(cc["IOSQES"], 6)
            self.assertEqual(warnings, [])

    def test_registers_from_snapshot_missing_register(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, snap = self._snapshot_file(tmp)
            del snap["registers"]["PMRSTS"]
            registers, warnings = nvme.registers_from_snapshot(snap)
            self.assertTrue(registers["PMRSTS"]["missing"])
            self.assertTrue(any("PMRSTS" in w for w in warnings))

    def test_load_snapshot_truncated_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text('{"registers": {"CAP":', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                nvme.load_snapshot(str(path))
            self.assertIn("invalid JSON", str(ctx.exception))

    def test_load_snapshot_wrong_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad2.json"
            path.write_text(json.dumps(
                {"registers": {"CAP": {"size": 8, "raw": "oops"}}}),
                encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                nvme.load_snapshot(str(path))
            self.assertIn("CAP", str(ctx.exception))
            path.write_text(json.dumps(
                {"registers": {"VS": {"size": 4, "raw": 0x1_0000_0000}}}),
                encoding="utf-8")
            with self.assertRaises(ValueError):
                nvme.load_snapshot(str(path))

    def test_binary_image_partial_decode(self):
        mem = FakeMem()
        image = bytes(mem.buf[:0x40])  # truncated before BPINFO
        registers = nvme.collect_registers(
            nvme.MemoryImage(image), allow_partial=True)
        self.assertEqual(registers["CAP"]["raw"], 0x00000021040101FF)
        self.assertTrue(registers["BPINFO"]["missing"])
        self.assertTrue(registers["PMRCAP"]["missing"])
        with self.assertRaises(ValueError):
            nvme.collect_registers(nvme.MemoryImage(image))

    def test_memory_image_is_read_only(self):
        image = nvme.MemoryImage(b"\x00" * 16)
        with self.assertRaises(PermissionError):
            image.write(b"\x01")


class TestWatch(unittest.TestCase):
    def test_watch_emits_initial_and_changes_only(self):
        script = {
            "CSTS": [1, 1, 0, 0, 3],
            "CC": [0x00460001] * 5,
        }
        calls = {"CSTS": 0, "CC": 0}

        def read_fn(name):
            idx = calls[name]
            calls[name] += 1
            return script[name][min(idx, len(script[name]) - 1)]

        events = []
        clock = FakeClock()
        polls = nvme.watch_registers(
            read_fn, ["CSTS", "CC"], interval_s=0.5, count=5,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic,
            emit=events.append,
            timestamp_fn=lambda: "2026-12-19T00:00:00Z")
        self.assertEqual(polls, 5)
        kinds = [(e["type"], e["register"]) for e in events]
        self.assertEqual(kinds, [
            ("initial", "CSTS"), ("initial", "CC"),
            ("change", "CSTS"), ("change", "CSTS"),
        ])
        change = events[2]
        self.assertEqual(change["old"], 1)
        self.assertEqual(change["new"], 0)
        self.assertEqual(change["fields"][0]["name"], "RDY")
        self.assertIn("RDY 0x1->0x0", nvme.format_watch_event(change))

    def test_watch_ctrl_c_ends_cleanly(self):
        calls = [0]

        def read_fn(name):
            calls[0] += 1
            if calls[0] > 2:
                raise KeyboardInterrupt
            return 1

        clock = FakeClock()
        polls = nvme.watch_registers(
            read_fn, ["CSTS"], interval_s=0.1, count=0,
            sleep_fn=clock.sleep, monotonic_fn=clock.monotonic,
            emit=lambda e: None)
        self.assertEqual(polls, 2)

    def test_watch_rejects_write_only_and_bad_args(self):
        with self.assertRaises(ValueError):
            nvme.watch_registers(lambda n: 0, ["NSSR"])
        with self.assertRaises(ValueError):
            nvme.watch_registers(lambda n: 0, ["CSTS"], interval_s=0)
        with self.assertRaises(KeyError):
            nvme.watch_registers(lambda n: 0, ["NOPE"])


class TestInfoAndList(unittest.TestCase):
    def test_build_info(self):
        info = nvme.build_info(nvme.collect_registers(FakeMem()))
        self.assertEqual(info["version"], "1.2.1")
        self.assertEqual(info["mqes_entries"], 512)
        self.assertEqual(info["doorbell_stride_bytes"], 8)
        self.assertEqual(info["cc"]["en"], 1)
        self.assertEqual(info["csts"]["rdy"], 1)
        self.assertEqual(info["admin_queues"]["asq_entries"], 64)
        self.assertEqual(info["admin_queues"]["asq_base"], 0x20000000)
        self.assertEqual(info["doorbells_q0"]["sq_offset"], 0x1000)
        self.assertEqual(info["doorbells_q0"]["cq_offset"], 0x1008)
        text = nvme.format_info(info, "0000:04:00.0")
        self.assertIn("Version: 1.2.1", text)
        self.assertIn("Admin queues", text)

    def test_list_nvme_devices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bdf, cls in (("0000:04:00.0", "0x010802"),
                             ("0000:05:00.0", "0x020000"),
                             ("0000:06:00.0", "0x010802")):
                dev = root / bdf
                dev.mkdir()
                (dev / "class").write_text(cls + "\n", encoding="ascii")
            driver_dir = root / "drivers"
            driver_dir.mkdir()
            (root / "0000:04:00.0" / "driver").symlink_to(
                driver_dir / "nvme")
            devices = nvme.list_nvme_devices(str(root))
            self.assertEqual([d["bdf"] for d in devices],
                             ["0000:04:00.0", "0000:06:00.0"])
            self.assertEqual(devices[0]["driver"], "nvme")
            self.assertIsNone(devices[1]["driver"])


class TestCliNewCommands(unittest.TestCase):
    def run_main(self, argv, mem, input_fn=None):
        out, err = io.StringIO(), io.StringIO()
        factory = fake_factory(mem)
        with redirect_stdout(out), redirect_stderr(err):
            code = nvme.main(argv, mem_factory=factory,
                             input_fn=input_fn or (lambda prompt: "n"))
        return code, out.getvalue(), err.getvalue(), factory

    def test_dump_json(self):
        code, out, _e, _f = self.run_main(
            ["dump", "-s", "04:00.0", "--json"], FakeMem())
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["schema"], "simpleNVMe-snapshot/1")
        self.assertIn("PMRCAP", parsed["registers"])
        self.assertIn("CRTO", parsed["registers"])

    def test_dump_reg_filter_and_unknown_reg(self):
        code, out, _e, _f = self.run_main(
            ["dump", "-s", "04:00.0", "--reg", "CC,CSTS"], FakeMem())
        self.assertEqual(code, 0)
        self.assertIn("[CC]", out)
        self.assertNotIn("[CAP]", out)
        code, _o, err, _f = self.run_main(
            ["dump", "-s", "04:00.0", "--reg", "NOPE"], FakeMem())
        self.assertEqual(code, 2)
        self.assertIn("unknown register", err)

    def test_dump_from_file_and_conflict(self):
        mem = FakeMem()
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = str(Path(tmp) / "s.json")
            code, _o, _e, _f = self.run_main(
                ["snapshot", "-s", "04:00.0", "-o", snap_path], mem)
            self.assertEqual(code, 0)
            code, out, _e, _f = self.run_main(
                ["dump", "--from-file", snap_path], mem)
            self.assertEqual(code, 0)
            self.assertIn("[CAP]", out)
            code, _o, err, _f = self.run_main(
                ["dump", "-s", "04:00.0", "--from-file", snap_path], mem)
            self.assertEqual(code, 2)

    def test_decode_snapshot_and_binary(self):
        mem = FakeMem()
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = str(Path(tmp) / "s.json")
            self.run_main(["snapshot", "-s", "04:00.0", "-o", snap_path],
                          mem)
            code, out, _e, _f = self.run_main(["decode", snap_path], mem)
            self.assertEqual(code, 0)
            self.assertIn("[PMRCAP]", out)
            code, out, _e, _f = self.run_main(
                ["decode", snap_path, "--json"], mem)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["bdf"], "0000:04:00.0")

            bin_path = Path(tmp) / "bar0.bin"
            bin_path.write_bytes(bytes(mem.buf))
            code, out, _e, _f = self.run_main(
                ["decode", str(bin_path), "--binary"], mem)
            self.assertEqual(code, 0)
            self.assertIn("[CAP]", out)

            trunc_path = Path(tmp) / "trunc.bin"
            trunc_path.write_bytes(bytes(mem.buf[:0x20]))
            code, out, err, _f = self.run_main(
                ["decode", str(trunc_path), "--binary"], mem)
            self.assertEqual(code, 0)
            self.assertIn("truncated", err)
            self.assertIn("(missing", out)

            code, _o, err, _f = self.run_main(
                ["decode", str(Path(tmp) / "nope.json")], mem)
            self.assertEqual(code, 2)
            self.assertIn("no such file", err)

    def test_diff_json(self):
        mem = FakeMem()
        with tempfile.TemporaryDirectory() as tmp:
            before = str(Path(tmp) / "b.json")
            after = str(Path(tmp) / "a.json")
            self.run_main(["snapshot", "-s", "04:00.0", "-o", before], mem)
            mem.set_reg(0x1C, 4, 0)
            self.run_main(["snapshot", "-s", "04:00.0", "-o", after], mem)
            code, out, _e, _f = self.run_main(
                ["diff", before, after, "--json"], mem)
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["schema"], "simpleNVMe-diff/1")
            self.assertEqual(payload["change_count"], 1)
            self.assertEqual(payload["changes"][0]["register"], "CSTS")

    def test_doorbell_cli(self):
        code, out, _e, _f = self.run_main(
            ["doorbell", "--qid", "1", "--dstrd", "1"], FakeMem())
        self.assertEqual(code, 0)
        self.assertIn("SQ1TDBL @ 0x1010", out)
        self.assertIn("CQ1HDBL @ 0x1018", out)
        code, out, _e, _f = self.run_main(
            ["doorbell", "--qid", "0", "--dstrd", "0", "--json",
             "--value", "0x2A", "--kind", "sq"], FakeMem())
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["doorbells"][0]["cq_offset"], 0x1004)
        self.assertEqual(payload["value_decode"]["fields"]["SQT"], 0x2A)
        code, _o, err, _f = self.run_main(["doorbell"], FakeMem())
        self.assertEqual(code, 2)
        code, out, _e, _f = self.run_main(
            ["doorbell", "-s", "04:00.0"], FakeMem())
        self.assertEqual(code, 0)
        self.assertIn("DSTRD=1", out)

    def test_doorbell_cli_warns_beyond_bar0(self):
        # FakeMem maps 0x1000 bytes; Q1 doorbells at DSTRD=1 sit
        # at 0x1010/0x1018, beyond the mapping.
        code, _out, err, _f = self.run_main(
            ["doorbell", "-s", "04:00.0", "--qid", "1"], FakeMem())
        self.assertEqual(code, 0)
        self.assertIn("beyond the mapped BAR0 size", err)
        code, out, _e, _f = self.run_main(
            ["doorbell", "-s", "04:00.0", "--qid", "1", "--json"],
            FakeMem())
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(any("beyond the mapped BAR0 size" in w
                            for w in payload["warnings"]))

    def test_watch_cli(self):
        mem = FakeMem()
        code, out, err, _f = self.run_main(
            ["watch", "-s", "04:00.0", "--interval", "0.01",
             "--count", "2"], mem)
        self.assertEqual(code, 0)
        self.assertIn("[poll 0] CSTS:", out)
        self.assertIn("Watch ended after 2 poll(s)", err)
        code, out, _e, _f = self.run_main(
            ["watch", "-s", "04:00.0", "--interval", "0.01",
             "--count", "1", "--json"], mem)
        self.assertEqual(code, 0)
        first = json.loads(out.strip().splitlines()[0])
        self.assertEqual(first["type"], "initial")
        code, _o, err, _f = self.run_main(
            ["watch", "-s", "04:00.0", "--regs", "NSSR"], mem)
        self.assertEqual(code, 2)
        self.assertIn("write-only", err)

    def test_cc_cli_show_and_set(self):
        mem = FakeMem()
        code, out, _e, _f = self.run_main(["cc", "-s", "04:00.0"], mem)
        self.assertEqual(code, 0)
        self.assertIn("IOSQES : 0x6", out)
        code, out, _e, _f = self.run_main(
            ["cc", "-s", "04:00.0", "--set", "iosqes=7", "--yes"], mem)
        self.assertEqual(code, 0)
        self.assertIn("CC updated: 0x00460001 -> 0x00470001", out)
        self.assertEqual(mem.get_reg(0x14, 4), 0x00470001)
        code, _o, err, _f = self.run_main(
            ["cc", "-s", "04:00.0", "--set", "mps=3", "--yes"], mem)
        self.assertEqual(code, 2)
        self.assertIn("invalid CC", err)

    def test_cc_cli_requires_confirmation(self):
        mem = FakeMem()
        code, _o, err, _f = self.run_main(
            ["cc", "-s", "04:00.0", "--set", "iosqes=7"], mem,
            input_fn=lambda prompt: "n")
        self.assertEqual(code, 1)
        self.assertIn("Aborted", err)
        self.assertEqual(mem.write_log, [])

    def test_write_cli(self):
        mem = FakeMem()
        code, out, _e, _f = self.run_main(
            ["write", "-s", "04:00.0", "INTMS", "0x5", "--yes"], mem)
        self.assertEqual(code, 0)
        self.assertIn("written and verified", out)
        self.assertEqual(mem.get_reg(0x0C, 4), 0x5)
        code, _o, err, _f = self.run_main(
            ["write", "-s", "04:00.0", "CAP", "0x0", "--yes"], mem)
        self.assertEqual(code, 2)
        self.assertIn("read-only", err)
        code, _o, err, _f = self.run_main(
            ["write", "-s", "04:00.0", "INTMS", "0x100000000", "--yes"],
            mem)
        self.assertEqual(code, 2)
        code, _o, err, _f = self.run_main(
            ["write", "-s", "04:00.0", "INTMS", "0x5"], mem,
            input_fn=lambda prompt: "n")
        self.assertEqual(code, 1)
        self.assertIn("Aborted", err)

    def test_reset_json_and_invalid_admin_queues(self):
        mem = FakeMem()
        code, out, err, _f = self.run_main(
            ["reset", "-s", "04:00.0", "--yes", "--json"], mem)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["rdy"], 1)
        self.assertIn("Reset plan", err)

        mem = FakeMem()
        mem.set_reg(0x28, 8, 0)
        code, _o, err, _f = self.run_main(
            ["reset", "-s", "04:00.0", "--yes"], mem)
        self.assertEqual(code, 1)
        self.assertIn("admin queue", err)
        self.assertEqual(mem.write_log, [])

    def test_shutdown_cli(self):
        mem = FakeMem()
        code, out, _e, _f = self.run_main(
            ["shutdown", "-s", "04:00.0", "--yes"], mem)
        self.assertEqual(code, 0)
        self.assertIn("Shutdown complete", out)
        self.assertIn("SHST=2", out)
        mem = FakeMem()
        code, _o, err, _f = self.run_main(
            ["shutdown", "-s", "04:00.0", "--method",
             "subsystem-normal", "--yes"], mem)
        self.assertEqual(code, 1)
        self.assertIn("NSSS=0", err)

    def test_info_and_list_cli(self):
        mem = FakeMem()
        code, out, _e, _f = self.run_main(
            ["info", "-s", "04:00.0", "--json"], mem)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["info"]["version"], "1.2.1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev = root / "0000:04:00.0"
            dev.mkdir()
            (dev / "class").write_text("0x010802\n", encoding="ascii")
            code, out, _e, _f = self.run_main(
                ["list", "--sysfs-root", str(root)], mem)
            self.assertEqual(code, 0)
            self.assertIn("0000:04:00.0", out)

    def test_bad_bdf_is_clean_error(self):
        code, _o, err, _f = self.run_main(
            ["dump", "-s", "not-a-bdf"], FakeMem())
        self.assertEqual(code, 2)
        self.assertIn("invalid BDF", err)
        self.assertNotIn("Traceback", err)

    def test_small_bar_is_clean_error(self):
        small = nvme.MemoryImage(b"\x00" * 0x40)

        @contextmanager
        def factory(bdf, writable=False):
            yield small

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = nvme.main(["dump", "-s", "04:00.0"],
                             mem_factory=factory)
        self.assertEqual(code, 1)
        self.assertIn("too small", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
