#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""axsm.py - Linux tool for Sony AXS-M memory cards in the AXS-CR1 USB reader.

Health, identify, quick format and eject, by speaking the same vendor protocol as
Sony's "AXSM Drive Software" (see docs/PROTOCOL.md). Python 3 standard library only.

Reading/dumping a card needs nothing from this tool: the card mounts as plain exFAT
(read-only). Formatting needs data from Sony's own driver download; run
`axsm_extract.py` once (see README).

Device commands need root (or the polkit health helper, see README).
"""

import argparse
import ctypes
import fcntl
import hashlib
import json
import os
import pwd
import struct
import sys
import time

__version__ = "0.1.0"

SG_IO = 0x2285


# =============================================================== Sony data ====
# Format templates and the 512-byte key are extracted from the user's own copy of
# Sony's AXSM Drive Software (axsm_extract.py). They are NOT distributed with this
# project. Known-good SHA-256 values (AXSM Drive Software 3.5.0):

DATA_FILES = {
    "mbr": ("19ebf3f8e99e20f644d5c43f33ca695ac85d2da1bbdee47e2ab46e0abb5be169", 512),
    "mbs": ("6a42ad8adfd62610a67638147ef34fa22eeb9e02cadb287dfead617c60e7d23a", 512),
    "embs": ("b140168e270a194660d4ecb93bbd23892cfa96a2ccd38cfb9959fd0f0da91db6", 512),
    "fat": ("3f882bc552e8eddfc38710b9bbb5a882d76c9d591b227cacbdb07b7dc258a7d8", 512),
    "bitmap": ("15f3481db2188afe834726f33a475732b38510c3048eb3f36ae7392f5f2da539", 512),
    "uct": ("0caa87f612d2fe949df8b09437661b859a9c191944ff78f77d14a99cb3169a5d", 6144),
    "root": ("3e2d2a2d637d5ecff11888f08b02f19c614ca994168adcce64b22a5818e5bb02", 512),
    "seed": ("6f78c594341d1b2bf7286518b481ecbdeed65aa2736739815c297241bd33260b", 512),
}
TEMPLATE_NAMES = ("mbr", "mbs", "embs", "fat", "bitmap", "uct", "root")


def read_file(path):
    with open(path, "rb") as f:
        return f.read()


class DataMissing(RuntimeError):
    pass


def default_data_dir():
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "axsm")


def sudo_user_data_dir():
    """Under sudo, ~ is root's home; find the data the calling user extracted."""
    user = os.environ.get("SUDO_USER")
    if os.geteuid() != 0 or not user:
        return None
    try:
        return os.path.join(pwd.getpwnam(user).pw_dir, ".local", "share", "axsm")
    except KeyError:
        return None


def data_dir_candidates(explicit=None):
    if explicit:
        return [explicit]
    c = []
    if os.environ.get("AXSM_DATA"):
        c.append(os.environ["AXSM_DATA"])
    c.append(default_data_dir())
    if sudo_user_data_dir():
        c.append(sudo_user_data_dir())
    c += ["/usr/local/share/axsm", "/usr/share/axsm",
          os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")]
    return c


def find_data_dir(explicit=None):
    """First directory that contains every Sony data file, or None."""
    for d in data_dir_candidates(explicit):
        if all(os.path.isfile(os.path.join(d, n + ".bin")) for n in DATA_FILES):
            return d
    return None


def verify_data(d):
    """Return {name: 'ok' | 'size' | 'hash' | 'missing'}."""
    res = {}
    for n, (sha, size) in DATA_FILES.items():
        p = os.path.join(d, n + ".bin")
        try:
            b = read_file(p)
        except OSError:
            res[n] = "missing"
            continue
        res[n] = ("size" if len(b) != size else
                  "ok" if hashlib.sha256(b).hexdigest() == sha else "hash")
    return res


def _load(name, data_dir):
    d = find_data_dir(data_dir)
    if d is None:
        raise DataMissing(
            "formatting needs the format templates and 512-byte key from Sony's AXSM Drive "
            "Software download; run:  python3 axsm_extract.py <AXSMDriveSoftware_*_mac.dmg>")
    with open(os.path.join(d, name + ".bin"), "rb") as f:
        b = f.read()
    if len(b) != DATA_FILES[name][1]:
        raise DataMissing("%s/%s.bin has the wrong size; re-run axsm_extract.py" % (d, name))
    return b


def load_templates(data_dir=None):
    return {n: _load(n, data_dir) for n in TEMPLATE_NAMES}


def load_seed(data_dir=None):
    return _load("seed", data_dir)


# =============================================================== transport ====

class SgIoHdr(ctypes.Structure):
    """struct sg_io_hdr from <scsi/sg.h> (LP64)."""
    _fields_ = [
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    ]


SG_DXFER_NONE, SG_DXFER_TO_DEV, SG_DXFER_FROM_DEV = -1, -2, -3
_SG_DIR = {0: SG_DXFER_NONE, 1: SG_DXFER_FROM_DEV, 2: SG_DXFER_TO_DEV}


def sg_cmd(fd, cdb, data=None, direction=0, timeout_ms=30000):
    """Issue a SCSI command via SG_IO. direction: 0 none, 1 from device, 2 to device.
    Returns (good, data_in, sense, masked_status, host_status, driver_status)."""
    data = bytes(data or b"")
    data_buf = ctypes.create_string_buffer(data, len(data)) if data else None
    sense = ctypes.create_string_buffer(32)
    cdb_buf = ctypes.create_string_buffer(bytes(cdb), len(cdb))
    p = SgIoHdr()
    p.interface_id = ord("S")
    p.dxfer_direction = _SG_DIR[direction] if data_buf is not None else SG_DXFER_NONE
    p.cmd_len = len(cdb)
    p.mx_sb_len = len(sense)
    p.dxfer_len = len(data)
    p.dxferp = ctypes.addressof(data_buf) if data_buf is not None else None
    p.cmdp = ctypes.addressof(cdb_buf)
    p.sbp = ctypes.addressof(sense)
    p.timeout = timeout_ms
    fcntl.ioctl(fd, SG_IO, p)
    good = p.status == 0 and p.host_status == 0 and (p.driver_status & 0xF) == 0
    out = data_buf.raw[:len(data) - p.resid] if data_buf is not None else b""
    return good, out, sense.raw[:p.sb_len_wr], p.masked_status, p.host_status, p.driver_status


# ---- CDB builders ----
# Vendor operations are standard ATA PASS-THROUGH(12) (opcode A1) CDBs, as built by
# libAxsMemContorlLib (USB path). byte1 0x08 = PIO data-in, 0x0A = PIO data-out;
# byte2 0x0E = from device, 0x06 = to device. LBA is plain ATA 28-bit.

def cdb_identify():
    return bytes([0xA1, 0x08, 0x0D, 0x01, 0, 0, 0, 0, 0, 0xEC, 0, 0])


def _lba_bytes(lba):
    if not 0 <= lba < (1 << 28):
        raise ValueError("LBA 0x%x out of 28-bit range" % lba)
    return [lba & 0xFF, (lba >> 8) & 0xFF, (lba >> 16) & 0xFF, ((lba >> 24) & 0xFF) | 0x40]


def cdb_write_sector(lba, nsect):          # ATA WRITE SECTORS (0x30)
    return bytes([0xA1, 0x0A, 0x06, 0, nsect & 0xFF] + _lba_bytes(lba) + [0x30, 0, 0])


def cdb_read_sector(lba, nsect):           # ATA READ SECTORS (0x20)
    return bytes([0xA1, 0x08, 0x0E, 0, nsect & 0xFF] + _lba_bytes(lba) + [0x20, 0, 0])


def cdb_vs_write(lba):                     # SMART WRITE LOG (B0/D6), vendor log page lba
    return bytes([0xA1, 0x0A, 0x06, 0xD6, 1, lba & 0xFF, 0x4F, 0xC2, 0, 0xB0, 0, 0])


def cdb_vs_read(lba):                      # SMART READ LOG (B0/D5)
    return bytes([0xA1, 0x08, 0x0E, 0xD5, 1, lba & 0xFF, 0x4F, 0xC2, 0, 0xB0, 0, 0])


def cdb_prevent_allow(prevent):
    return bytes([0x1E, 0, 0, 0, 1 if prevent else 0, 0, 0, 0, 0, 0, 0, 0])


def cdb_start_stop(load):
    return bytes([0x1B, 0, 0, 0, (load & 1) | 0x2, 0, 0, 0, 0, 0, 0, 0])


def cdb_mode_sense6(page=0x3F, alloc=0xC0):
    return bytes([0x1A, 0, page & 0x3F, 0, alloc & 0xFF, 0])


def cdb_mode_sense10(page=0x3F, alloc=0x8000, dbd=True):
    return bytes([0x5A, 0x08 if dbd else 0, page & 0x3F, 0, 0, 0, 0,
                  (alloc >> 8) & 0xFF, alloc & 0xFF, 0])


class Reader:
    def __init__(self, sg_path, verbose=False):
        self.path = sg_path
        self.v = verbose
        if os.geteuid() != 0:
            sys.exit("must run as root (sudo)")
        self.fd = os.open(sg_path, os.O_RDWR | os.O_NONBLOCK)

    def log(self, *a):
        if self.v:
            print(*a, file=sys.stderr)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def cdb(self, cdb, data=None, direction=0, label="", timeout_ms=60000):
        self.log("  CDB %s %s" % (bytes(cdb).hex(), label))
        good, out, sense, ms, hs, ds = sg_cmd(self.fd, cdb, data, direction, timeout_ms)
        if not good:
            self.log("    FAIL masked=0x%x host=0x%x driver=0x%x sense=%s" %
                     (ms, hs, ds, sense[:17].hex()))
        return good, out, sense

    def identify(self):
        good, out, _ = self.cdb(cdb_identify(), bytearray(512), 1, "identify")
        if not good or len(out) < 512:
            raise RuntimeError("ATA identify failed")
        return out[:512]

    def write_sector(self, lba, data):
        good, _, _ = self.cdb(cdb_write_sector(lba, len(data) // 512), data, 2,
                              "write %d (lba 0x%x)" % (len(data), lba))
        return good

    def read_sector(self, lba, nbytes=512):
        good, out, _ = self.cdb(cdb_read_sector(lba, nbytes // 512), bytearray(nbytes), 1,
                                "read %d (lba 0x%x)" % (nbytes, lba))
        return (good, out[:nbytes]) if good else (False, b"")

    def vs_write(self, lba, data512):
        return self.cdb(cdb_vs_write(lba), data512, 2, "vs_write 0x%02x" % lba)[0]

    def vs_read(self, lba):
        good, out, _ = self.cdb(cdb_vs_read(lba), bytearray(512), 1, "vs_read 0x%02x" % lba)
        return (good, out[:512]) if good else (False, b"")

    def prevent_allow(self, prevent):
        return self.cdb(cdb_prevent_allow(prevent), None, 0,
                        "prevent_allow(%d)" % (1 if prevent else 0))[0]

    def load_eject(self, load=0):
        return self.cdb(cdb_start_stop(load), None, 0, "load_eject(%d)" % load)[0]


# ============================================================ identify data ====

def ata_string(identify, w0, w1):
    """ATA IDENTIFY string field: words w0..w1-1, bytes swapped within each word."""
    b = bytearray(identify[w0 * 2:w1 * 2])
    b[0::2], b[1::2] = b[1::2], b[0::2]
    return b.decode("ascii", errors="replace").strip()


def card_capacity(identify):
    return struct.unpack_from("<Q", identify, 0xC8)[0]          # 512-byte sectors


def card_write_protected(identify):
    """Byte 0x102 (ATA word 129) bit 0 = the card's write-protect switch."""
    return bool(identify[0x102] & 1)


# ================================================================== exFAT ====

def exfat_checksum(buf):
    """exFAT boot region checksum over 11 sectors, skipping VolumeFlags and PercentInUse."""
    chk = 0
    for i in range(0x1600):
        if i in (0x6A, 0x6B, 0x70):
            continue
        chk = (((chk >> 1) | ((chk & 1) << 31)) + buf[i]) & 0xFFFFFFFF
    return chk


def vol_serial_now(t=None):
    """Sony's GetTimeForVolSer (UTC day/hour/min/sec, hardware-confirmed)."""
    tm = time.gmtime(time.time() if t is None else t)
    return ((tm.tm_sec // 2) + (tm.tm_min << 5) + (tm.tm_hour << 12) + (tm.tm_mday << 17)
            - 0x14000000) & 0xFFFFFFFF


# Sony's formatter writes FAT/bitmap/UCT/root at fixed LBAs, so the computed geometry
# must land on them or the volume would be self-inconsistent.
SONY_PART_OFFSET = 0x800
SONY_FAT_LENGTH = 0x10000
SONY_CLU_OFFSET = 0x2F800


def exfat_geometry(cap, pB, pC):
    """Port of Sony's FormatExFAT geometry arithmetic (identify cap, pB, pC)."""
    p2B, p2C = 1 << pB, 1 << pC
    part_off = (p2B * 4) & 0x7FFFFC
    vol_len = cap - part_off
    fat_need = (((vol_len >> 9) & 0x3FFFFFFFFFFC) + 8) >> 9
    align = (p2C * 4) & 0x7FFFFC
    if align == 0:
        raise ValueError("identify pC=%d gives zero FAT alignment" % pC)
    r14 = align + fat_need - 1
    fat_length = (r14 - r14 % align) & 0xFFFFFFFF
    fat_offset = ((p2B * 0xF800) & 0xFFFFFFFF) >> 9
    clu_offset = (fat_offset + 2 * fat_length) & 0xFFFFFFFF
    heap_bytes = (vol_len << 9) - ((clu_offset << 9) & 0xFFFFFFFF)
    return {
        "part_off": part_off, "vol_len": vol_len,
        "fat_offset": fat_offset, "fat_length": fat_length, "clu_offset": clu_offset,
        "clu_count": (heap_bytes >> 20) & 0xFFFFFFFF,
        "bitmap_len": (heap_bytes >> 23) & 0x1FFFFFFF,
    }


def check_geometry(g):
    errs = []
    if g["part_off"] != SONY_PART_OFFSET:
        errs.append("partition offset 0x%x != 0x800" % g["part_off"])
    if g["fat_offset"] != 0xF800:
        errs.append("fat_offset 0x%x != 0xF800" % g["fat_offset"])
    if g["fat_length"] != SONY_FAT_LENGTH:
        errs.append("fat_length 0x%x != 0x10000" % g["fat_length"])
    if g["clu_offset"] != SONY_CLU_OFFSET:
        errs.append("clu_offset 0x%x != 0x2F800" % g["clu_offset"])
    if g["clu_count"] < 8:
        errs.append("clu_count 0x%x too small" % g["clu_count"])
    return errs


def mbr_patched(mbr_tmpl, g):
    m = bytearray(mbr_tmpl)
    struct.pack_into("<I", m, 0x1C6, g["part_off"] & 0xFFFFFFFF)
    struct.pack_into("<I", m, 0x1CA, g["vol_len"] & 0xFFFFFFFF)
    return bytes(m)


def mbs_patched(mbs_tmpl, g):
    m = bytearray(mbs_tmpl)
    struct.pack_into("<QQIIII", m, 0x40, g["part_off"], g["vol_len"], g["fat_offset"],
                     g["fat_length"], g["clu_offset"], g["clu_count"])
    return bytes(m)


def bitmap_len_for(g, linux_fix=False):
    """Sony writes floor(clu_count/8); exFAT (and Linux) require ceil(clu_count/8).
    They differ only when clu_count % 8 != 0."""
    return (g["clu_count"] + 7) // 8 if linux_fix else g["bitmap_len"]


def format_exfat(r, identify, label, templates, dry=False, linux_fix=False, progress=None):
    """Write Sony's exFAT layout (549 sector writes). Caller handles level/prevent."""
    t = templates
    cap = card_capacity(identify)
    pB, pC = identify[0x10A], identify[0x112]
    g = exfat_geometry(cap, pB, pC)
    r.log("  capacity 0x%x sectors (%.1f GB), pB=%d pC=%d" % (cap, cap * 512 / 1e9, pB, pC))
    r.log("  geometry: " + " ".join("%s=0x%x" % kv for kv in g.items()))
    errs = check_geometry(g)
    if errs:
        raise RuntimeError("refusing to format: geometry does not match the fixed layout: "
                           + "; ".join(errs))
    bmlen = bitmap_len_for(g, linux_fix)
    if not linux_fix and g["clu_count"] % 8:
        r.log("  WARN: clu_count %% 8 = %d; Sony's bitmap length is 1 byte short and Linux "
              "will refuse to mount. Use --linux-fix." % (g["clu_count"] % 8))
    total = 549
    n = [0]

    def w(lba, data):
        n[0] += 1
        if progress:
            progress(n[0], total)
        if dry:
            r.log("  [dry] write lba=0x%x len=0x%x" % (lba, len(data)))
            return True
        if not r.write_sector(lba, data):
            raise RuntimeError("write failed at LBA 0x%x (%d of %d)" % (lba, n[0], total))
        return True

    # 1. MBR
    w(0x000, mbr_patched(t["mbr"], g))
    # 2. boot region (MBS + 8 EMBS + 2 reserved + checksum sector) and its backup
    work = bytearray(0x1800)
    mbs = bytearray(mbs_patched(t["mbs"], g))
    struct.pack_into("<I", mbs, 0x64, vol_serial_now())
    work[0:0x200] = mbs
    for k in range(8):
        work[0x200 + k * 0x200:0x400 + k * 0x200] = t["embs"]
    work[0x1600:0x1800] = struct.pack("<I", exfat_checksum(work)) * 128
    w(0x800, bytes(work))
    w(0x80C, bytes(work))
    # 3. FAT: header + zero fill (512 x 64 KiB, exactly as Sony)
    w(0x10000, t["fat"])
    zero = bytes(0x10000)
    for k in range(512):
        w(0x10001 + 0x80 * k, zero)
    # 4. allocation bitmap, 1 MiB at 0x30000 (cluster 2)
    work = bytearray(0x100000)
    work[0:0x200] = t["bitmap"]
    for k in range(16):
        w(0x30000 + 0x80 * k, bytes(work[k * 0x10000:(k + 1) * 0x10000]))
    # 5. upcase table at 0x30800 (cluster 3)
    w(0x30800, t["uct"])
    # 6. root directory, 1 MiB at 0x31000 (cluster 4)
    work = bytearray(0x100000)
    root = bytearray(t["root"])
    struct.pack_into("<I", root, 0x38, bmlen)          # Allocation Bitmap DataLength
    work[0:0x200] = root
    if label:
        lab = label.encode("utf-16-le")[:22]
        work[0] = 0x83                                  # Volume Label entry
        work[1] = len(lab) // 2
        work[2:2 + len(lab)] = lab
    for k in range(16):
        w(0x31000 + 0x80 * k, bytes(work[k * 0x10000:(k + 1) * 0x10000]))
    return True


# ====================================================== password / levels ====

def password_key(s):
    s &= 0xFFFFFFFF
    x = ((s << 8) & 0x0000FC00) | ((s << 16) & 0x00FC0000) | ((s << 24) & 0xFFFFFFFF)
    return ((x + s) & 0xFFFFFFFF) | 0x03020100


def password_block(idx, identify, seed):
    """Response to the card's challenge: seed XOR t XOR key(4*k) per u32 word k, where
    t = u32 identify[0x130 + idx*4] (a fresh random challenge on every card insert)."""
    t = struct.unpack_from("<I", identify, 0x130 + idx * 4)[0]
    out = bytearray(seed)
    for k in range(128):
        w = struct.unpack_from("<I", out, k * 4)[0] ^ t ^ password_key(4 * k)
        struct.pack_into("<I", out, k * 4, w)
    return bytes(out)


def _vendor_cmd(word6, word8=0):
    cmd = bytearray(512)
    struct.pack_into("<H", cmd, 0, 0x0046)
    struct.pack_into("<H", cmd, 6, word6)
    struct.pack_into("<H", cmd, 8, word8)
    struct.pack_into("<H", cmd, 16, 0x0001)
    return bytes(cmd)


def _authed_op(r, identify, seed, word6, word8, what, dry=False):
    for i in range(4):
        if dry:
            r.log("  [dry] %s ch%d: vs_write 0x%02x, password 0x%02x, ack 0x%02x" %
                  (what, i, 0xA0 + i, 0xA8 + i, 0xA4 + i))
            continue
        if not r.vs_write(0xA0 + i, _vendor_cmd(word6, word8)):
            raise RuntimeError("%s: command %d rejected" % (what, i))
        if not r.vs_write(0xA8 + i, password_block(i, identify, seed)):
            raise RuntimeError("%s: password %d rejected" % (what, i))
        good, buf = r.vs_read(0xA4 + i)
        if not good:
            raise RuntimeError("%s: ack %d read failed" % (what, i))
        ack = struct.unpack_from("<H", buf, 6)[0]
        if ack > 0xFF:
            raise RuntimeError("%s: ack %d = 0x%04x" % (what, i, ack))
    return True


def change_level(r, identify, level, seed, dry=False):
    """Level 0: reader blocks writes (default). Level 1: writes allowed."""
    return _authed_op(r, identify, seed, 0x0080, level, "ChangeLevel(%d)" % level, dry)


def logical_format_real(r, identify, seed, dry=False):
    """Sony FullFormat's first step: ChangeLevel(2) + cmd 0x88 (meaning not confirmed)."""
    change_level(r, identify, 2, seed, dry)
    return _authed_op(r, identify, seed, 0x0088, 0, "LogicalFormat(0x88)", dry)


# ================================================================== health ====

MEDIA_FLAG_CLIP_RECOVERY = 0x01
MEDIA_FLAG_INVALID = 0x02
MEDIA_FLAG_LIFE_LIMIT = 0x04
MEDIA_FLAG_LIFE_20 = 0x08


def media_health(r, param=0):
    """Sony's GetMediaStatus vendor-log query. Needs no password."""
    flags, used, pages = 0, 0, []
    for ch in range(4):
        if not r.vs_write(0xA0 + ch, _vendor_cmd(((param << 8) | 0xF0) & 0xFFFF)):
            flags |= MEDIA_FLAG_INVALID
            break
        good, page = r.vs_read(0xA8 + ch)
        if not good:
            flags |= MEDIA_FLAG_INVALID
            break
        pages.append(page)
        used = max(used, page[0x16F], page[0x17B])
        if sum(page) & 0xFF:
            flags |= MEDIA_FLAG_INVALID | (0x10 << ch)
        good, ack = r.vs_read(0xA4 + ch)
        if not good or struct.unpack_from("<H", ack, 6)[0] >= 0x100:
            flags |= MEDIA_FLAG_INVALID
            break
    if not flags & MEDIA_FLAG_INVALID:
        if used == 100:
            flags |= MEDIA_FLAG_LIFE_LIMIT
        elif 20 <= used < 100:
            flags |= MEDIA_FLAG_LIFE_20
    return {"used": used, "remaining": 100 - used, "flags": flags, "pages": pages}


def find_recovery_clips(mount_dir):
    """<mount>/<subdir>/_SLVG002.slv means a clip needs recovery (Sony's check)."""
    hits = []
    try:
        for e in os.scandir(mount_dir):
            if e.is_dir(follow_symlinks=False):
                f = os.path.join(e.path, "_SLVG002.slv")
                if os.path.exists(f):
                    hits.append(f)
    except OSError:
        pass
    return hits


def health_report(r, h, clips, flags):
    idn = r.identify()
    return {
        "remaining": h["remaining"], "used": h["used"], "flags": flags,
        "invalid": bool(flags & MEDIA_FLAG_INVALID),
        "life_limit": bool(flags & MEDIA_FLAG_LIFE_LIMIT),
        "clip_recovery": clips,
        "channels": [[pg[0x16F], pg[0x17B]] for pg in h["pages"]],
        "model": ata_string(idn, 27, 47), "serial": ata_string(idn, 10, 20),
        "fw": ata_string(idn, 23, 27), "switch_wp": card_write_protected(idn),
        "capacity_bytes": card_capacity(idn) * 512,
    }


# ============================================================= diagnostics ====

WRITE_TEST_LBA = 0x400   # inside the unused 1 MiB gap before the partition


def passthrough_write_test(r, lba=WRITE_TEST_LBA):
    """Rewrite one gap sector with its own contents via ATA WRITE SECTORS."""
    if not SONY_PART_OFFSET > lba > 0:
        raise ValueError("write test LBA must be inside the pre-partition gap")
    good, before = r.read_sector(lba, 512)
    if not good or len(before) != 512:
        return False, "read of LBA 0x%x failed, nothing written" % lba
    if not r.write_sector(lba, before):
        return False, "ATA WRITE SECTORS rejected (reader is blocking writes)"
    good, after = r.read_sector(lba, 512)
    if not good:
        return False, "write accepted but read-back failed"
    if after != before:
        return False, "write accepted but read-back DIFFERS (unexpected!)"
    return True, "pass-through write OK (LBA 0x%x rewritten with identical data)" % lba


# ======================================================== device discovery ====

def find_axsm():
    """SONY / AXS SCSI disks with their sg node."""
    devs = []
    for d in sorted(os.listdir("/sys/block")):
        base = "/sys/block/%s/device" % d
        try:
            with open(base + "/vendor") as f:
                vendor = f.read().strip()
            with open(base + "/model") as f:
                model = f.read().strip()
        except OSError:
            continue
        if "SONY" in vendor.upper() or "AXS" in model.upper():
            sg = None
            try:
                names = os.listdir(base + "/scsi_generic")
                if names:
                    sg = "/dev/" + names[0]
            except OSError:
                pass
            devs.append({"disk": "/dev/" + d, "vendor": vendor, "model": model, "sg": sg})
    return devs


def find_reader(sg=None):
    """Resolve the AXS-CR1 (or the given --sg) to its device dict."""
    devs = find_axsm()
    if sg:
        for d in devs:
            if sg in (d["sg"], d["disk"]):
                return d
        return {"disk": None, "vendor": "?", "model": "?", "sg": sg}
    cr1 = [d for d in devs if d["model"] == "AXS-CR1"] or devs
    if not cr1:
        sys.exit("no SONY AXS-CR1 reader found (is it plugged in?)")
    return cr1[0]


def mount_point_of(disk):
    """First mount point of /dev/sdX or any of its partitions."""
    if not disk:
        return None
    try:
        with open("/proc/self/mounts") as f:
            for line in f:
                dev, mnt = line.split()[:2]
                if dev == disk or (dev.startswith(disk) and dev[len(disk):].isdigit()):
                    return mnt.replace("\\040", " ")
    except OSError:
        pass
    return None


# ===================================================================== CLI ====

def synthetic_identify():
    idn = bytearray(512)
    struct.pack_into("<Q", idn, 0xC8, 0x37A80000)          # AXSM-A512S48 capacity
    idn[0x10A], idn[0x112] = 9, 14
    return bytes(idn)


class DryReader:
    """Hardware-free dry run: logs every operation, returns success."""
    v = True

    def __init__(self):
        self.ident = synthetic_identify()

    def log(self, *a):
        print(*a, file=sys.stderr)

    def close(self):
        pass

    def identify(self):
        return self.ident

    def write_sector(self, lba, data):
        return True

    def read_sector(self, lba, nbytes=512):
        return True, bytes(nbytes)

    def vs_write(self, lba, data512):
        return True

    def vs_read(self, lba):
        return True, bytes(512)

    def prevent_allow(self, prevent):
        self.log("  [dry] prevent_allow(%d)" % prevent)
        return True

    def load_eject(self, load=0):
        self.log("  [dry] eject")
        return True


def cmd_identify(r, args):
    idn = r.identify()
    cap = card_capacity(idn)
    print("model     :", ata_string(idn, 27, 47))
    print("serial    :", ata_string(idn, 10, 20))
    print("firmware  :", ata_string(idn, 23, 27))
    print("capacity  : %d sectors (%.1f GB)" % (cap, cap * 512 / 1e9))
    print("wp switch : %s" % ("ON (card is read-only)" if card_write_protected(idn) else "off"))
    print("pB / pC   : %d / %d" % (idn[0x10A], idn[0x112]))
    try:
        g = exfat_geometry(cap, idn[0x10A], idn[0x112])
        errs = check_geometry(g)
        print("format    :", "supported" if not errs else "NOT supported (" + "; ".join(errs) + ")")
        if not errs and g["clu_count"] % 8:
            print("            (use --linux-fix: cluster count is not a multiple of 8)")
    except ValueError as e:
        print("format    : n/a (%s)" % e)
    if args.save:
        with open(args.save, "wb") as f:
            f.write(idn)
        print("raw identify saved to", args.save)


def cmd_health(r, args, dev):
    mount = args.mount or mount_point_of(dev.get("disk"))
    h = media_health(r)
    clips = find_recovery_clips(mount) if mount else []
    fl = h["flags"] | (MEDIA_FLAG_CLIP_RECOVERY if clips else 0)
    rep = health_report(r, h, clips, fl)
    if args.dump:
        os.makedirs(args.dump, exist_ok=True)
        for ch, pg in enumerate(h["pages"]):
            with open(os.path.join(args.dump, "status_ch%d.bin" % ch), "wb") as f:
                f.write(pg)
    if args.json:
        print(json.dumps(rep))
    else:
        if rep["invalid"]:
            print("status         : WARNING - invalid media status (flags 0x%02x)" % fl)
        else:
            print("remaining life : %d %%" % rep["remaining"])
            print("used / channel : " + "  ".join("ch%d %d%%" % (i, max(c))
                                                 for i, c in enumerate(rep["channels"])))
            print("status         : " + (
                "WARNING - rewriting limit reached, replace the card" if rep["life_limit"] else
                "WARNING - a clip needs recovery" if clips else "OK"))
        for c in clips:
            print("recovery file  :", c)
        if not mount:
            print("(card not mounted: clip-recovery check skipped)")
        if args.dump:
            print("raw pages saved to", args.dump)
    return 1 if rep["invalid"] or rep["life_limit"] else 0


def cmd_format(r, args, dev, full=False):
    dry = args.dry_run
    if args.label is not None and not (0 < len(args.label.encode("utf-16-le")) <= 22):
        sys.exit("label must be 1-11 characters")
    t = load_templates(args.data_dir)
    seed = load_seed(args.data_dir)
    if not dry:
        mnt = mount_point_of(dev.get("disk"))
        if mnt:
            sys.exit("the card is mounted at %s; unmount it first:\n  udisksctl unmount -b %s1"
                     % (mnt, dev["disk"]))
    idn = r.identify()
    if card_write_protected(idn):
        sys.exit("the card's write-protect switch is ON. Turn it OFF to format the card.")
    use_level = full or not args.no_level_change
    raised = False
    done = False
    try:
        if full:
            raised = True            # restore level 0 even if this fails half-way
            logical_format_real(r, idn, seed, dry)
        if use_level:
            raised = True
            change_level(r, idn, 1, seed, dry)
        if not r.prevent_allow(True):
            raise RuntimeError("prevent medium removal failed")
        try:
            last = [-1]

            def prog(n, total):
                pct = n * 100 // total
                if not r.v and pct != last[0] and sys.stderr.isatty():
                    last[0] = pct
                    print("\r  writing filesystem: %3d %%" % pct, end="", file=sys.stderr)
            format_exfat(r, idn, args.label, t, dry=dry, linux_fix=args.linux_fix, progress=prog)
            if not r.v and sys.stderr.isatty():
                print(file=sys.stderr)
        finally:
            r.prevent_allow(False)
        if raised:
            change_level(r, idn, 0, seed, dry)
        done = True
    finally:
        if raised and not done and not dry:
            try:
                change_level(r, idn, 0, seed)
                r.log("  restored level 0 after failure")
            except Exception as e:
                print("WARN: could not restore level 0 (%s); reinsert the card" % e,
                      file=sys.stderr)
    r.load_eject(0)
    print("%s format %s" % ("full" if full else "quick", "(dry run)" if dry else
                            "done; reinsert the card"))
    return 0


def cmd_modesense(r, args):
    tests = [("MODE SENSE(6)  page 3F", cdb_mode_sense6(0x3F, 0xC0), 0xC0, 2),
             ("MODE SENSE(10) page 3F DBD", cdb_mode_sense10(0x3F, 0x8000), 0x8000, 3)]
    for name, cdb, n, wpoff in tests:
        good, out, sense = r.cdb(cdb, bytearray(n), 1, name)
        if not good or len(out) <= wpoff:
            print("%-28s FAILED sense=%s" % (name, sense.hex()))
            continue
        print("%-28s WP=%d  hdr=%s" % (name, out[wpoff] >> 7, out[:8].hex(" ")))
    print("card switch (identify)       WP=%d" % card_write_protected(r.identify()))
    return 0


def cmd_level_test(r, args):
    seed = load_seed(args.data_dir)
    idn = r.identify()
    if card_write_protected(idn):
        sys.exit("the card's write-protect switch is ON; turn it OFF first")
    try:
        change_level(r, idn, 1, seed)
    except RuntimeError as e:
        print("ChangeLevel(1) FAILED: %s" % e)
        return 1
    print("ChangeLevel(1): accepted")
    ok = False
    try:
        ok, msg = passthrough_write_test(r)
        print("at level 1   :", msg)
    finally:
        try:
            change_level(r, idn, 0, seed)
            print("ChangeLevel(0): restored")
        except RuntimeError as e:
            print("ChangeLevel(0) FAILED: %s (reinsert the card)" % e)
    return 0 if ok else 1


def cmd_data(args):
    d = find_data_dir(args.data_dir)
    if d is None:
        print("Sony data: not found (searched: %s)" % ", ".join(data_dir_candidates(args.data_dir)))
        print("Formatting needs it; health, dump and eject do not.")
        print("Extract it with:  python3 axsm_extract.py <AXSMDriveSoftware_*_mac.dmg>")
        return 1
    res = verify_data(d)
    print("Sony data: %s" % d)
    for n, s in res.items():
        print("  %-7s %s" % (n, {"ok": "ok (verified)", "hash": "unverified (different version?)",
                                 "size": "WRONG SIZE", "missing": "MISSING"}[s]))
    return 0 if all(s in ("ok", "hash") for s in res.values()) else 1


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="axsm", description="Sony AXS-M card tool for the AXS-CR1 USB reader (Linux)")
    ap.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = ap.add_subparsers(dest="cmd", metavar="command")

    def dev_parser(name, help_):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--sg", help="reader device (default: auto-detect the AXS-CR1)")
        p.add_argument("-v", "--verbose", action="store_true", help="log every SCSI command")
        return p

    sub.add_parser("list", help="list connected SONY/AXS readers")
    p = sub.add_parser("data", help="show whether the Sony format data is installed")
    p.add_argument("--data-dir")
    p = dev_parser("identify", "show card model, serial, capacity and write-protect state")
    p.add_argument("--save", metavar="FILE", help="also save the raw 512-byte identify block")
    p = dev_parser("health", "remaining life and status (the query Sony's utility uses)")
    p.add_argument("--mount", help="card mount point for the clip-recovery check (auto)")
    p.add_argument("--dump", metavar="DIR", help="save the four raw 512-byte status pages")
    p.add_argument("--json", action="store_true")
    for name, help_ in (("format", "quick format: erase the card and write a fresh exFAT"),
                        ("format-full", "EXPERIMENTAL: Sony's full format sequence (untested)")):
        p = dev_parser(name, help_)
        p.add_argument("--label", default=None, help="volume label (max 11 characters)")
        p.add_argument("--linux-fix", action="store_true",
                       help="bitmap length per exFAT spec (only matters if clusters %% 8 != 0)")
        p.add_argument("--dry-run", action="store_true", help="no device access; show the writes for an example 478 GB card")
        p.add_argument("--data-dir", help="directory with the extracted Sony data")
        if name == "format":
            p.add_argument("--no-level-change", action="store_true",
                           help="do not switch the card to level 1 (Sony quick-format behaviour; "
                                "fails on the AXS-CR1, which blocks writes at level 0)")
        else:
            p.add_argument("--experimental", action="store_true", required=True,
                           help="required: acknowledge this path has not been tested on hardware")
    dev_parser("eject", "allow removal and eject the card")
    dev_parser("modesense", "diagnostic: compare reader vs card write-protect flags")
    dev_parser("write-test", "diagnostic: rewrite one unused sector with identical data")
    p = dev_parser("level-test", "diagnostic: level 1, same-bytes write test, back to level 0")
    p.add_argument("--data-dir")
    args = ap.parse_args(argv)

    if args.cmd is None:
        ap.print_help()
        return 2
    if args.cmd == "list":
        devs = find_axsm()
        if not devs:
            print("no SONY/AXS readers found")
        for d in devs:
            print("%-9s %-5s %-10s sg=%s" % (d["disk"], d["vendor"], d["model"], d["sg"]))
        return 0
    if args.cmd == "data":
        return cmd_data(args)

    try:
        if getattr(args, "dry_run", False):
            r, dev = DryReader(), {"disk": None}
            print("dry run: no device access (synthetic 478 GB AXSM-A512S48 identify)",
                  file=sys.stderr)
        else:
            dev = find_reader(args.sg)
            if not dev["sg"]:
                sys.exit("no SCSI generic node for %s (try: sudo modprobe sg)" % dev["disk"])
            r = Reader(dev["sg"], verbose=args.verbose)
        try:
            if args.cmd == "identify":
                return cmd_identify(r, args) or 0
            if args.cmd == "health":
                return cmd_health(r, args, dev)
            if args.cmd == "format":
                return cmd_format(r, args, dev)
            if args.cmd == "format-full":
                return cmd_format(r, args, dev, full=True)
            if args.cmd == "eject":
                r.prevent_allow(False)
                ok = r.load_eject(0)
                print("ejected" if ok else "eject FAILED")
                return 0 if ok else 1
            if args.cmd == "modesense":
                return cmd_modesense(r, args)
            if args.cmd == "write-test":
                if card_write_protected(r.identify()):
                    sys.exit("the card's write-protect switch is ON; turn it OFF first")
                ok, msg = passthrough_write_test(r)
                print(msg)
                return 0 if ok else 1
            if args.cmd == "level-test":
                return cmd_level_test(r, args)
        finally:
            r.close()
    except DataMissing as e:
        sys.exit(str(e))
    except RuntimeError as e:
        sys.exit("error: %s" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
