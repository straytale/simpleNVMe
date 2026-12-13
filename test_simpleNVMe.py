#!/usr/bin/env python3
"""Known-vector unit tests for simpleNVMe register decoding.

Run with:  python3 -m unittest test_simpleNVMe -v
All vectors are hand-computed from the NVMe 2.1 field tables;
no hardware is required. Any failure exits non-zero.
"""

import unittest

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


if __name__ == "__main__":
    unittest.main()
