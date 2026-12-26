#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Extract the data formatting needs from YOUR copy of Sony's AXSM Drive Software.

Formatting an AXS card needs two things that live inside Sony's free macOS driver
download and are not distributed with this project:
  * the exFAT layout templates Sony's formatter writes (7 small blobs), and
  * the 512-byte key used to answer the card's challenge when changing its level.

Usage:
  python3 axsm_extract.py AXSMDriveSoftware_3_5_0_mac.dmg      # or the .pkg, or a folder
  python3 axsm_extract.py --out DIR ...                         # default ~/.local/share/axsm

Needs `7z` (Fedora: p7zip-plugins, Debian/Ubuntu: p7zip-full) to open the .dmg/.pkg.
Results are checked against known SHA-256 hashes (AXSM Drive Software 3.5.0).
"""

import argparse
import gzip
import hashlib
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import axsm  # noqa: E402
from axsm import read_file  # noqa: E402

CONTROL_LIB = "libAxsMemContorlLib.dylib"      # (sic) Sony's spelling
FORMAT_LIB = "libAxsMemExFatFormatter.dylib"

# name -> (dylib, Mach-O symbol, length)
SYMBOLS = {
    "seed": (CONTROL_LIB, "_PasswordDataBin", 0x200),
    "mbr": (FORMAT_LIB, "_MBR", 0x200),
    "mbs": (FORMAT_LIB, "_MBS", 0x200),
    "embs": (FORMAT_LIB, "_EMBS", 0x200),
    "fat": (FORMAT_LIB, "_FAT", 0x200),
    "bitmap": (FORMAT_LIB, "_BITMAPFILE", 0x200),
    "uct": (FORMAT_LIB, "_UCT", 0x1800),
    "root": (FORMAT_LIB, "_ROOT", 0x200),
}


# ------------------------------------------------------------------ Mach-O ----

def macho_x86_64(data):
    """Return the x86_64 slice of a (possibly universal) Mach-O file."""
    magic = struct.unpack_from(">I", data, 0)[0]
    if magic == 0xCAFEBABE:
        for i in range(struct.unpack_from(">I", data, 4)[0]):
            cpu, _sub, off, size, _al = struct.unpack_from(">IIIII", data, 8 + i * 20)
            if cpu == 0x01000007:
                return data[off:off + size]
        raise ValueError("no x86_64 slice")
    if struct.unpack_from("<I", data, 0)[0] != 0xFEEDFACF:
        raise ValueError("not a 64-bit Mach-O file")
    return data


def macho_symbol_bytes(data, symbol, length):
    d = macho_x86_64(data)
    ncmds = struct.unpack_from("<I", d, 16)[0]
    off, segs, addr = 32, [], None
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", d, off)
        if cmd == 0x19:                                   # LC_SEGMENT_64
            vm, vms, fo, _fs = struct.unpack_from("<QQQQ", d, off + 24)
            segs.append((vm, vms, fo))
        elif cmd == 0x2:                                  # LC_SYMTAB
            symoff, nsyms, stroff, _ = struct.unpack_from("<IIII", d, off + 8)
            want = symbol.encode()
            for i in range(nsyms):
                strx, _t, sect, _desc, val = struct.unpack_from("<IBBHQ", d, symoff + i * 16)
                end = d.index(b"\0", stroff + strx)
                if sect and d[stroff + strx:end] == want:
                    addr = val
                    break
        off += size
    if addr is None:
        raise KeyError("symbol %s not found" % symbol)
    for vm, vms, fo in segs:
        if vm <= addr < vm + vms:
            o = addr - vm + fo
            return d[o:o + length]
    raise KeyError("symbol %s not in any segment" % symbol)


# ---------------------------------------------------------------- archives ----

def run_7z(archive, outdir):
    exe = shutil.which("7z") or shutil.which("7za") or shutil.which("7zz")
    if not exe:
        sys.exit("7z is needed to open %s\n  Fedora: sudo dnf install p7zip-plugins\n"
                 "  Debian/Ubuntu: sudo apt install p7zip-full" % os.path.basename(archive))
    r = subprocess.run([exe, "x", "-y", "-o" + outdir, archive],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if r.returncode not in (0, 1):            # 1 = warnings (HFS+ metadata etc.)
        sys.exit("7z failed on %s:\n%s" % (archive, r.stderr.strip()[-500:]))


def cpio_odc_members(blob, wanted):
    """Yield (basename, data) for members of an odc cpio archive whose basename is wanted."""
    pos = 0
    while pos + 76 <= len(blob):
        hdr = blob[pos:pos + 76]
        if hdr[:6] != b"070707":
            raise ValueError("unsupported Payload format (not odc cpio)")
        namesize = int(hdr[59:65], 8)
        filesize = int(hdr[65:76], 8)
        name = blob[pos + 76:pos + 76 + namesize - 1].decode(errors="replace")
        data_off = pos + 76 + namesize
        if name == "TRAILER!!!":
            return
        base = os.path.basename(name)
        if base in wanted:
            yield base, blob[data_off:data_off + filesize]
        pos = data_off + filesize


def find_files(root, names):
    found = {}
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            if f in names and f not in found:
                found[f] = os.path.join(dp, f)
    return found


def libraries_from(path, work):
    """Return {dylib name: bytes} from a .dmg, .pkg, folder or the dylibs themselves."""
    want = {CONTROL_LIB, FORMAT_LIB}
    libs = {}
    if os.path.isdir(path):
        for n, p in find_files(path, want).items():
            libs[n] = read_file(p)
        if want <= set(libs):
            return libs
        # maybe a folder containing the dmg/pkg
        for dp, _dn, fn in os.walk(path):
            for f in fn:
                if f.endswith((".dmg", ".pkg")):
                    return libraries_from(os.path.join(dp, f), work)
        sys.exit("no Sony libraries, .dmg or .pkg found in %s" % path)
    if os.path.basename(path) in want:
        libs[os.path.basename(path)] = read_file(path)
        other = os.path.join(os.path.dirname(path), (want - set(libs)).pop())
        if os.path.exists(other):
            libs[os.path.basename(other)] = read_file(other)
        return libs

    low = path.lower()
    if low.endswith(".dmg"):
        d = tempfile.mkdtemp(dir=work)
        print("opening disk image…")
        run_7z(path, d)
        pkgs = [os.path.join(dp, f) for dp, _dn, fn in os.walk(d) for f in fn if f.endswith(".pkg")]
        if not pkgs:
            sys.exit("no .pkg inside %s" % path)
        return libraries_from(pkgs[0], work)
    if low.endswith(".pkg"):
        d = tempfile.mkdtemp(dir=work)
        print("opening installer package…")
        run_7z(path, d)
        payloads = [os.path.join(dp, f) for dp, _dn, fn in os.walk(d) for f in fn if f == "Payload"]
        for pl in sorted(payloads, key=lambda p: "AXSMDriveUtility" not in p):
            raw = read_file(pl)
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
            try:
                for n, b in cpio_odc_members(raw, want):
                    libs.setdefault(n, b)
            except ValueError:
                continue
            if want <= set(libs):
                break
        return libs
    sys.exit("don't know how to open %s (expected .dmg, .pkg, folder or dylib)" % path)


# -------------------------------------------------------------- validation ----

def structural_problems(blobs):
    p = []
    if blobs["mbr"][0x1FE:] != b"\x55\xaa":
        p.append("MBR signature")
    if blobs["mbs"][3:11] != b"EXFAT   " or blobs["mbs"][0x1FE:] != b"\x55\xaa":
        p.append("boot sector is not exFAT")
    root = blobs["root"]
    if root[0x20] != 0x81 or root[0x40] != 0x82:
        p.append("root directory entries")
    else:
        n = struct.unpack_from("<Q", root, 0x58)[0]
        want = struct.unpack_from("<I", root, 0x44)[0]
        c = 0
        for b in blobs["uct"][:n]:
            c = (((c >> 1) | ((c & 1) << 31)) + b) & 0xFFFFFFFF
        if n > len(blobs["uct"]) or c != want:
            p.append("upcase table checksum")
    if not any(blobs["seed"]):
        p.append("key is all zeros")
    return p


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("source", help="AXSMDriveSoftware_*_mac.dmg, its .pkg, a folder, or the dylib(s)")
    ap.add_argument("--out", default=axsm.default_data_dir(),
                    help="where to store the data (default: %(default)s)")
    ap.add_argument("--allow-unverified", action="store_true",
                    help="accept data whose hash differs from the tested 3.5.0 release "
                         "(still structurally checked)")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="axsm-extract-") as work:
        libs = libraries_from(os.path.abspath(args.source), work)
    missing = {CONTROL_LIB, FORMAT_LIB} - set(libs)
    if missing:
        sys.exit("could not find %s in %s" % (", ".join(sorted(missing)), args.source))

    blobs = {}
    for name, (lib, sym, ln) in SYMBOLS.items():
        try:
            blobs[name] = macho_symbol_bytes(libs[lib], sym, ln)
        except (KeyError, ValueError) as e:
            sys.exit("%s: %s" % (lib, e))

    unverified = [n for n, b in blobs.items()
                  if hashlib.sha256(b).hexdigest() != axsm.DATA_FILES[n][0]]
    problems = structural_problems(blobs)
    if problems:
        sys.exit("extracted data looks wrong (%s); nothing written" % ", ".join(problems))
    if unverified and not args.allow_unverified:
        sys.exit("extracted data differs from the tested release (%s).\n"
                 "This may be a newer Sony version. Re-run with --allow-unverified to use it "
                 "anyway (at your own risk)." % ", ".join(unverified))

    os.makedirs(args.out, exist_ok=True)
    for name, b in blobs.items():
        tmp = os.path.join(args.out, name + ".bin.tmp")
        with open(tmp, "wb") as f:
            f.write(b)
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(args.out, name + ".bin"))
    print("saved %d files to %s (%s)" % (len(blobs), args.out,
                                         "verified" if not unverified else "UNVERIFIED"))
    print("formatting is now enabled.")


if __name__ == "__main__":
    main()
