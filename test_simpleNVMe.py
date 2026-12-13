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
        # NSSRS=1, MPSMIN=2, MPSMAX=3, PMRS=1, CMBS=1
        val = (1 << 36) | (2 << 48) | (3 << 52) | (1 << 56) | (1 << 58)
        fields = decoded_dict("CAP", val)
        self.assertEqual(fields["NSSRS"], 1)
        self.assertEqual(fields["MPSMIN"], 2)
        self.assertEqual(fields["MPSMAX"], 3)
        self.assertEqual(fields["PMRS"], 1)
        self.assertEqual(fields["CMBS"], 1)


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
        # BIR=2, OFST=0x10 -> BAR2 + 0x10000
        fields = decoded_dict("CMBLOC", 0x00010002)
        self.assertEqual(fields["BIR"], 2)        # bits 2:0
        self.assertEqual(fields["OFST"], 0x10)    # bits 31:12

    def test_cmbsz(self):
        # SZU=0 (4KiB units), CQS=1, SZ=0x100 -> 1 MiB
        fields = decoded_dict("CMBSZ", 0x00100010)
        self.assertEqual(fields["SZU"], 0)        # bits 3:0
        self.assertEqual(fields["CQS"], 1)        # bit 4
        self.assertEqual(fields["CDPCILS"], 0)    # bit 5
        self.assertEqual(fields["SZ"], 0x100)     # bits 31:12
        self.assertEqual(nvme.cmb_size_bytes(0x00100010), 1024 * 1024)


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
    behaviour: CC.EN drives CSTS.RDY, and writing the NSSR magic
    sets CSTS.NSSRO, drops RDY and clears CC.EN. Set
    ``stuck_rdy=True`` to model a controller that never becomes
    ready (timeout path).
    """

    def __init__(self, cap=0x00000021040101FF, cc=0x00460001,
                 csts=0x00000001):
        self.buf = bytearray(0x1000)
        self.pos = 0
        self.write_log = []
        self.stuck_rdy = False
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
        self.buf[offset:offset + len(data)] = data
        self.pos += len(data)
        value = int.from_bytes(data, "little")
        self.write_log.append((offset, value))
        self._side_effects(offset, value)
        return len(data)

    def _side_effects(self, offset, value):
        if offset == 0x14:  # CC
            if not self.stuck_rdy:
                csts = self.get_reg(0x1C, 4)
                csts = (csts | 0x1) if (value & 0x1) else (csts & ~0x1)
                self.set_reg(0x1C, 4, csts)
        elif offset == 0x20:  # NSSR
            if value == nvme.NSSR_MAGIC:
                csts = self.get_reg(0x1C, 4)
                self.set_reg(0x1C, 4, (csts | (1 << 4)) & ~0x1)
                self.set_reg(0x14, 4, self.get_reg(0x14, 4) & ~0x1)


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
        # EN cleared first (other CC bits preserved), then set.
        self.assertEqual(mem.write_log,
                         [(0x14, 0x00460000), (0x14, 0x00460001)])
        self.assertEqual(csts & 0x1, 1)  # RDY=1
        self.assertEqual(mem.get_reg(0x14, 4), 0x00460001)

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
        self.assertEqual(mem.write_log,
                         [(0x20, 0x4E564D65), (0x14, 0x00460001)])
        self.assertEqual(csts & 0x1, 1)          # RDY back to 1
        self.assertEqual((csts >> 4) & 0x1, 1)   # NSSRO set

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
        self.assertEqual(mem.write_log,
                         [(0x14, 0x00460000), (0x14, 0x00460001)])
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


if __name__ == "__main__":
    unittest.main()
