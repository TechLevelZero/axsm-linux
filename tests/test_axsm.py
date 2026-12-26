# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests (no hardware). Run:  python3 -m unittest discover -s tests -v

Tests that need the Sony data (see README) or fsck.exfat skip when it is absent.
"""
import calendar
import ctypes
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import axsm  # noqa: E402
import axsm_extract  # noqa: E402

try:
    import axsm_tray
except (ImportError, ValueError):      # no PyGObject / GTK 3
    axsm_tray = None

CARD_CAP = 0x37A80000          # AXSM-A512S48, hardware-confirmed
DATA = axsm.find_data_dir()


def synthetic_templates():
    """Stand-ins with the right sizes/markers, so layout tests need no Sony data."""
    mbr = bytearray(512)
    mbr[0x1C2] = 0x07
    mbr[0x1FE:] = b"\x55\xaa"
    mbs = bytearray(512)
    mbs[0:3] = b"\xeb\x76\x90"
    mbs[3:11] = b"EXFAT   "
    mbs[0x6C:0x6F] = bytes([9, 11, 1])
    mbs[0x1FE:] = b"\x55\xaa"
    embs = bytearray(512)
    embs[0x1FE:] = b"\x55\xaa"
    root = bytearray(512)
    root[0x00] = 0x03
    root[0x20] = 0x81
    struct.pack_into("<IQ", root, 0x34, 2, 0)
    root[0x40] = 0x82
    struct.pack_into("<IQ", root, 0x54, 3, 5836)
    return {"mbr": bytes(mbr), "mbs": bytes(mbs), "embs": bytes(embs),
            "fat": b"\xf8\xff\xff\xff" + bytes(508), "bitmap": b"\x07" + bytes(511),
            "uct": bytes(range(256)) * 24, "root": bytes(root)}


def ident(cap=CARD_CAP, pB=9, pC=14, wp=False, seed=0):
    idn = bytearray(512)
    rnd = random.Random(seed)
    for i in range(0x130, 0x140):
        idn[i] = rnd.randrange(256)
    struct.pack_into("<Q", idn, 0xC8, cap)
    idn[0x10A], idn[0x112] = pB, pC
    idn[0x102] = 1 if wp else 0
    return bytes(idn)


class FakeReader:
    v = False

    def __init__(self, ack=0x42, pages=None, fail_write_at=None):
        self.writes, self.vs_writes, self.vs_reads = [], [], []
        self.ack, self.pages, self.fail_write_at = ack, pages, fail_write_at
        self.mem = {}

    def log(self, *a):
        pass

    def identify(self):
        return ident()

    def write_sector(self, lba, data):
        self.writes.append((lba, bytes(data)))
        if self.fail_write_at is not None and len(self.writes) > self.fail_write_at:
            return False
        self.mem[lba] = bytes(data)
        return True

    def read_sector(self, lba, nbytes=512):
        return True, self.mem.get(lba, bytes([lba & 0xFF]) * nbytes)

    def vs_write(self, lba, data):
        self.vs_writes.append((lba, bytes(data)))
        return True

    def vs_read(self, lba):
        self.vs_reads.append(lba)
        if 0xA8 <= lba <= 0xAB and self.pages:
            return True, self.pages[lba - 0xA8]
        buf = bytearray(512)
        struct.pack_into("<H", buf, 6, self.ack)
        return True, bytes(buf)

    def prevent_allow(self, p):
        return True

    def load_eject(self, load=0):
        return True


class TestCDB(unittest.TestCase):
    def test_vendor_cdbs(self):
        self.assertEqual(axsm.cdb_identify().hex(), "a1080d010000000000ec0000")
        self.assertEqual(axsm.cdb_write_sector(0x31000, 1).hex(), "a10a06000100100340300000")
        self.assertEqual(axsm.cdb_write_sector(0x0ABCDEF1, 0x80).hex(), "a10a060080f1debc4a300000")
        self.assertEqual(axsm.cdb_read_sector(0x800, 1).hex(), "a1080e000100080040200000")
        self.assertEqual(axsm.cdb_vs_write(0xA8).hex(), "a10a06d601a84fc200b00000")
        self.assertEqual(axsm.cdb_vs_read(0xA4).hex(), "a1080ed501a44fc200b00000")

    def test_scsi_cdbs(self):
        self.assertEqual(axsm.cdb_prevent_allow(True).hex(), "1e0000000100000000000000")
        self.assertEqual(axsm.cdb_start_stop(0).hex(), "1b0000000200000000000000")
        self.assertEqual(axsm.cdb_mode_sense10().hex(), "5a083f00000000800000")

    def test_lba_range(self):
        with self.assertRaises(ValueError):
            axsm.cdb_read_sector(1 << 28, 1)

    def test_sg_io_hdr_layout(self):
        h = axsm.SgIoHdr
        self.assertEqual(ctypes.sizeof(h), 88)
        self.assertEqual((h.dxferp.offset, h.timeout.offset, h.status.offset, h.resid.offset),
                         (16, 40, 64, 72))


class TestIdentify(unittest.TestCase):
    def test_ata_string(self):
        b = bytearray(512)
        b[54:54 + 8] = b"OSYNXAMS"
        self.assertEqual(axsm.ata_string(b, 27, 31), "SONYAXSM")

    def test_wp_bit(self):
        self.assertFalse(axsm.card_write_protected(ident()))
        self.assertTrue(axsm.card_write_protected(ident(wp=True)))


class TestGeometry(unittest.TestCase):
    def test_real_card(self):
        g = axsm.exfat_geometry(CARD_CAP, 9, 14)
        self.assertEqual(axsm.check_geometry(g), [])
        self.assertEqual((g["part_off"], g["vol_len"], g["fat_offset"], g["fat_length"],
                          g["clu_offset"], g["clu_count"], g["bitmap_len"]),
                         (0x800, CARD_CAP - 0x800, 0xF800, 0x10000, 0x2F800, 0x6F4A0, 0xDE94))

    def test_bitmap_rounding(self):
        g = axsm.exfat_geometry(0x37A7F880, 9, 14)
        self.assertEqual(g["clu_count"], 0x6F49F)
        self.assertEqual(axsm.bitmap_len_for(g), 0xDE93)          # Sony: floor
        self.assertEqual(axsm.bitmap_len_for(g, True), 0xDE94)    # exFAT: ceil

    def test_1tb_ok_and_bad_pc_refused(self):
        self.assertEqual(axsm.check_geometry(axsm.exfat_geometry(0x77400000, 9, 14)), [])
        self.assertNotEqual(axsm.check_geometry(axsm.exfat_geometry(CARD_CAP, 9, 11)), [])


class TestExfat(unittest.TestCase):
    def test_checksum_known_values(self):
        # worked out by hand: each later byte rotates the sum right by one bit
        def chk(**at):
            buf = bytearray(0x1600)
            for off, val in at.items():
                buf[int(off[1:], 16)] = val
            return axsm.exfat_checksum(buf)
        self.assertEqual(chk(), 0)
        self.assertEqual(chk(x15FF=0x01), 0x00000001)
        self.assertEqual(chk(x15FE=0x01), 0x80000000)
        self.assertEqual(chk(x15FD=0x01), 0x40000000)
        self.assertEqual(chk(x15FE=0x03, x15FF=0xFF), 0x80000100)
        # VolumeFlags and PercentInUse are skipped, their neighbours are not
        self.assertEqual(chk(x6A=0xFF, x6B=0xFF, x70=0xFF), 0)
        for off in ("x69", "x6C", "x6F", "x71"):
            self.assertNotEqual(chk(**{off: 0xFF}), 0)

    def test_vol_serial_hardware_vector(self):
        # card formatted 2026-11-26 22:41:02 UTC came back as volume ID EC35-6521
        t = calendar.timegm((2026, 11, 26, 22, 41, 2, 0, 0, 0))
        self.assertEqual(axsm.vol_serial_now(t), 0xEC356521)

    def test_format_layout(self):
        t = synthetic_templates()
        r = FakeReader()
        axsm.format_exfat(r, ident(), "MYCARD", t)
        lbas = [l for l, _ in r.writes]
        self.assertEqual(len(lbas), 549)
        self.assertEqual(lbas[:4], [0, 0x800, 0x80C, 0x10000])
        self.assertEqual(lbas[4], 0x10001)
        self.assertEqual(lbas[515], 0x1FF81)
        self.assertEqual(lbas[516:532], [0x30000 + 0x80 * k for k in range(16)])
        self.assertEqual(lbas[532], 0x30800)
        self.assertEqual(lbas[533:], [0x31000 + 0x80 * k for k in range(16)])
        mbr = r.writes[0][1]
        self.assertEqual(struct.unpack_from("<II", mbr, 0x1C6), (0x800, CARD_CAP - 0x800))
        boot = r.writes[1][1]
        self.assertEqual(boot, r.writes[2][1])
        self.assertEqual(struct.unpack_from("<QQIIII", boot, 0x40),
                         (0x800, CARD_CAP - 0x800, 0xF800, 0x10000, 0x2F800, 0x6F4A0))
        chk = axsm.exfat_checksum(boot)
        self.assertEqual(boot[0x1600:0x1800], struct.pack("<I", chk) * 128)
        root = r.writes[533][1]
        self.assertEqual(root[0], 0x83)
        self.assertEqual(root[2:2 + 2 * root[1]].decode("utf-16-le"), "MYCARD")
        self.assertEqual(struct.unpack_from("<I", root, 0x38)[0], 0xDE94)
        self.assertTrue(all(d == bytes(0x10000) for _, d in r.writes[4:516]))

    def test_format_refuses_bad_geometry_and_stops_on_write_error(self):
        with self.assertRaises(RuntimeError):
            axsm.format_exfat(FakeReader(), ident(pC=11), None, synthetic_templates())
        r = FakeReader(fail_write_at=3)
        with self.assertRaises(RuntimeError):
            axsm.format_exfat(r, ident(), None, synthetic_templates())
        self.assertEqual(len(r.writes), 4)


def password_simd(idx, idn, seed):
    """Literal emulation of Sony's SSE loop (lanes, pmovzx masks, pslld/pand/por/paddd)."""
    t = struct.unpack_from("<I", idn, 0x130 + idx * 4)[0]
    out = bytearray(seed)
    m_w = 0x0000FC00
    m_b = 0x00FC0000
    lanes = [0, 4, 8, 12]
    for j in range(32):
        for l in range(4):
            x1 = lanes[l]
            x7 = (((x1 << 16) & 0xFFFFFFFF) & m_b) | (((x1 << 8) & 0xFFFFFFFF) & m_w)
            x6 = ((((x1 << 24) & 0xFFFFFFFF) | x7) + x1) & 0xFFFFFFFF | 0x03020100
            o = (j * 4 + l) * 4
            struct.pack_into("<I", out, o, struct.unpack_from("<I", out, o)[0] ^ t ^ x6)
        lanes = [x + 0x10 for x in lanes]
    return bytes(out)


class TestPassword(unittest.TestCase):
    def setUp(self):
        self.seed = bytes(random.Random(7).randrange(256) for _ in range(512))

    def test_matches_simd_emulation(self):
        for idx in range(4):
            self.assertEqual(axsm.password_block(idx, ident(seed=3), self.seed),
                             password_simd(idx, ident(seed=3), self.seed))

    def test_key_spot_values(self):
        self.assertEqual(axsm.password_key(0x40), 0x43424140)
        self.assertEqual(axsm.password_key(0), 0x03020100)

    def test_depends_on_challenge_and_index(self):
        self.assertEqual(len({axsm.password_block(i, ident(), self.seed) for i in range(4)}), 4)
        self.assertNotEqual(axsm.password_block(0, ident(seed=1), self.seed),
                            axsm.password_block(0, ident(seed=2), self.seed))


class TestLevels(unittest.TestCase):
    seed = bytes(512)

    def test_change_level_sequence(self):
        r = FakeReader()
        axsm.change_level(r, ident(), 1, self.seed)
        self.assertEqual([l for l, _ in r.vs_writes], [0xA0, 0xA8, 0xA1, 0xA9, 0xA2, 0xAA, 0xA3, 0xAB])
        self.assertEqual(r.vs_reads, [0xA4, 0xA5, 0xA6, 0xA7])
        cmd = r.vs_writes[0][1]
        self.assertEqual(struct.unpack_from("<HHHHHHHHH", cmd), (0x46, 0, 0, 0x80, 1, 0, 0, 0, 1))
        self.assertEqual(r.vs_writes[1][1], axsm.password_block(0, ident(), self.seed))

    def test_bad_ack_raises(self):
        with self.assertRaises(RuntimeError):
            axsm.change_level(FakeReader(ack=0x100), ident(), 1, self.seed)

    def test_logical_format_cmd(self):
        r = FakeReader()
        axsm.logical_format_real(r, ident(), self.seed)
        cmd = r.vs_writes[8][1]
        self.assertEqual(struct.unpack_from("<HHHHH", cmd, 0), (0x46, 0, 0, 0x88, 0))


class TestHealth(unittest.TestCase):
    @staticmethod
    def pages(vals, bad=None):
        out = []
        for ch, (a, b) in enumerate(vals):
            p = bytearray(512)
            p[0x16F], p[0x17B] = a, b
            p[0x1FF] = (-sum(p)) & 0xFF
            if ch == bad:
                p[0x1FF] ^= 1
            out.append(bytes(p))
        return out

    def test_remaining(self):
        h = axsm.media_health(FakeReader(pages=self.pages([(0, 1), (0, 1), (12, 0), (0, 1)])))
        self.assertEqual((h["used"], h["remaining"], h["flags"]), (12, 88, 0))

    def test_flags(self):
        self.assertEqual(axsm.media_health(FakeReader(pages=self.pages([(25, 0)] * 4)))["flags"], 0x08)
        self.assertEqual(axsm.media_health(FakeReader(pages=self.pages([(100, 0)] * 4)))["flags"], 0x04)
        self.assertEqual(axsm.media_health(
            FakeReader(pages=self.pages([(1, 1)] * 4, bad=2)))["flags"], 0x02 | 0x40)

    def test_query_blocks(self):
        r = FakeReader(pages=self.pages([(0, 0)] * 4))
        axsm.media_health(r)
        self.assertEqual([l for l, _ in r.vs_writes], [0xA0, 0xA1, 0xA2, 0xA3])
        self.assertEqual(struct.unpack_from("<HHHH", r.vs_writes[0][1]), (0x46, 0, 0, 0xF0))


class TestWriteTest(unittest.TestCase):
    def test_same_bytes(self):
        r = FakeReader()
        ok, _ = axsm.passthrough_write_test(r)
        self.assertTrue(ok)
        self.assertEqual(r.writes, [(0x400, bytes(512))])

    def test_refuses_partition(self):
        with self.assertRaises(ValueError):
            axsm.passthrough_write_test(FakeReader(), lba=0x800)


class TestExtractor(unittest.TestCase):
    def test_cpio_odc(self):
        def member(name, data):
            n = name.encode() + b"\0"
            hdr = b"070707" + b"0" * 53 + b"%06o" % len(n) + b"%011o" % len(data)
            return hdr + n + data
        blob = member("./a/libAxsMemContorlLib.dylib", b"XYZ") + member("./b", b"no") + \
            member("TRAILER!!!", b"")
        self.assertEqual(list(axsm_extract.cpio_odc_members(blob, {"libAxsMemContorlLib.dylib"})),
                         [("libAxsMemContorlLib.dylib", b"XYZ")])

    def test_structural_check_on_synthetic(self):
        t = synthetic_templates()
        t["seed"] = bytes(512)
        probs = axsm_extract.structural_problems(t)
        self.assertIn("key is all zeros", probs)
        self.assertIn("upcase table checksum", probs)


class TestDataDir(unittest.TestCase):
    def candidates(self, euid, env):
        user = mock.Mock(pw_dir="/home/alice")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("os.geteuid", return_value=euid), \
                mock.patch("pwd.getpwnam", return_value=user):
            return axsm.data_dir_candidates()

    def test_sudo_finds_the_calling_users_data(self):
        env = {"HOME": "/root", "SUDO_USER": "alice"}
        self.assertIn("/home/alice/.local/share/axsm", self.candidates(0, env))
        self.assertNotIn("/home/alice/.local/share/axsm", self.candidates(1000, env))
        self.assertNotIn("/home/alice/.local/share/axsm", self.candidates(0, {"HOME": "/root"}))


@unittest.skipUnless(axsm_tray, "PyGObject / GTK 3 not installed")
class TestDumpRecord(unittest.TestCase):
    def test_added_footage_invalidates_the_dump(self):
        with tempfile.TemporaryDirectory() as card:
            os.mkdir(os.path.join(card, "CLIP"))
            with open(os.path.join(card, "CLIP", "a.mxf"), "wb") as f:
                f.write(b"one")
            fp = axsm_tray.card_fingerprint(card)
            dumps = {"EC35-6521": {"fingerprint": fp}}
            self.assertTrue(axsm_tray.matching_dump(dumps, "EC35-6521",
                                                    axsm_tray.card_fingerprint(card)))
            with open(os.path.join(card, "CLIP", "b.mxf"), "wb") as f:
                f.write(b"two")
            self.assertIsNone(axsm_tray.matching_dump(dumps, "EC35-6521",
                                                      axsm_tray.card_fingerprint(card)))

    def test_unknown_is_never_dumped(self):
        self.assertIsNone(axsm_tray.card_fingerprint("/nonexistent"))
        self.assertIsNone(axsm_tray.matching_dump({"A": {"when": "old record"}}, "A", "abc"))
        self.assertIsNone(axsm_tray.matching_dump({"A": {"fingerprint": None}}, "A", None))


@unittest.skipUnless(DATA, "Sony data not installed (see README)")
class TestWithSonyData(unittest.TestCase):
    def test_data_verified(self):
        self.assertTrue(all(v == "ok" for v in axsm.verify_data(DATA).values()))
        self.assertEqual(axsm_extract.structural_problems(
            dict(axsm.load_templates(), seed=axsm.load_seed())), [])

    def test_template_checksum_vector(self):
        t = axsm.load_templates()
        region = t["mbs"] + t["embs"] * 8 + bytes(0x400)
        self.assertEqual(axsm.exfat_checksum(region), 0x3C80A2E0)

    def test_cli_dry_run(self):
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(HERE), "axsm.py"),
                            "format", "--dry-run", "--label", "T"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr.count("[dry] write"), 549)

    @unittest.skipUnless(shutil.which("fsck.exfat"), "fsck.exfat not installed")
    def test_images_pass_fsck(self):
        t = axsm.load_templates()
        for cap, fix in ((CARD_CAP, False), (0x37A7F880, True), (0x200000, False),
                         (0x77400000, False)):
            with tempfile.NamedTemporaryFile(suffix=".img") as f:
                f.truncate((cap - 0x800) * 512)

                class Img(FakeReader):
                    def write_sector(self, lba, data):
                        if lba >= 0x800:
                            f.seek((lba - 0x800) * 512)
                            f.write(data)
                        return True
                axsm.format_exfat(Img(), ident(cap), "TEST", t, linux_fix=fix)
                f.flush()
                r = subprocess.run(["fsck.exfat", "-n", f.name], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, "cap=%x: %s" % (cap, r.stdout + r.stderr))


if __name__ == "__main__":
    unittest.main()
