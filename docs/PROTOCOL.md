# AXS-CR1 / AXS-M card protocol notes

How Sony's **AXSM Drive Software 3.5.0** (macOS, x86_64) talks to the **AXS-CR1** USB
reader, written for interoperability. Addresses refer to that release:
`libAxsMemContorlLib.dylib` (control, "ctl"), `libAxsMemExFatFormatter.dylib`
("fmt") and the `AXSMDriveUtility` app ("app").

Status markers: **[hw]** confirmed on hardware (AXS-CR1 + AXSM-A512S48, card firmware
`03000000`), **[bin]** read from the binary only, **[?]** not understood.

This document contains no Sony code or data. The format templates and the 512-byte
key mentioned below are extracted locally by `axsm_extract.py` from the user's own copy of
Sony's installer.

---

## 1. Transport

- USB `054c:0849`, mass storage bulk-only, Linux `usb-storage`. SCSI INQUIRY
  `SONY     AXS-CR1          0001`. **[hw]**
- The card shows up as an ordinary SCSI disk with one MBR partition holding exFAT, and
  reads through the normal block layer. **[hw]**
- Every vendor operation is a standard **ATA PASS-THROUGH(12)** CDB (opcode `A1`), sent
  with SG_IO. The only exception is the write-protect probe, which is a MODE SENSE.
  **[hw]**
- On the Mac, the `AXSMem.kext` kernel extension only matches `SONY`/`AXS-CR1` and gives
  the utility a SCSI pass-through. It sends no commands of its own when a card is
  inserted. **[bin]**

## 2. Commands (USB path)

| Operation | CDB | Dir | Source |
|---|---|---|---|
| IDENTIFY | `A1 08 0D 01 00 00 00 00 00 EC 00 00` | in 512 | ctl 0xf784 **[hw]** |
| READ SECTORS | `A1 08 0E 00 n l0 l1 l2 (l3\|40) 20 00 00` | in | ctl 0x1030c **[hw]** |
| WRITE SECTORS | `A1 0A 06 00 n l0 l1 l2 (l3\|40) 30 00 00` | out | ctl 0x10466 **[hw]** |
| vendor log read (SMART READ LOG) | `A1 08 0E D5 01 lba 4F C2 00 B0 00 00` | in 512 | ctl 0xf8f4 **[hw]** |
| vendor log write (SMART WRITE LOG) | `A1 0A 06 D6 01 lba 4F C2 00 B0 00 00` | out 512 | ctl 0xf8f4 **[hw]** |
| write-protect probe | `5A 08 3F 00 00 00 00 80 00 00` (MODE SENSE(10)) | in | ctl 0x10bb8 **[hw]** |
| prevent / allow removal | `1E 00 00 00 p 00 …` | – | ctl 0xfc48 |
| eject | `1B 00 00 00 02 00 …` | – | ctl 0x10d02 **[hw]** |

`n` is the 512-byte sector count. The LBA is plain ATA 28-bit: `l0` = bits 0–7, `l1` =
bits 8–15, `l2` = bits 16–23, and the device byte is `0x40 | bits 24–27`. In byte 1,
`0x08` means PIO data-in and `0x0A` PIO data-out. In byte 2, `0x0E` means from the device
and `0x06` to the device.

The Thunderbolt readers (AR1/AR3) set bytes 1–2 to zero and use different identify
bytes. They are not covered here.

## 3. IDENTIFY block (512 bytes)

| Offset | Meaning |
|---|---|
| words 10–19 / 23–26 / 27–46 | serial / firmware / model, as ATA byte-swapped strings, e.g. `SONY    AXSM-A512S48` **[hw]** |
| `0xC8` u64 | capacity in 512-byte sectors (`0x37A80000` for A512S48) **[hw]** |
| `0x102` bit 0 | the card's **write-protect switch** (1 = protected). It follows the switch. **[hw]** The utility's `CheckWriteProtected` (app 0x10002c9da) and `GetMediaInformation` (ctl 0x451b) read it, and it is what gates Sony's Format button. |
| `0x10A` u8 | `pB` = 9 **[hw]** (2^pB × 4 = partition offset 0x800) |
| `0x112` u8 | `pC` = 14 **[hw]** (2^pC × 4 = 0x10000, the FAT alignment) |
| `0x124–0x127` | four mount-status bytes, expected `0x11` **[hw]** |
| `0x128–0x12B` | four status bytes; `0x11` → status 2, `0x14`/`0x15` → status 3, otherwise 0 (normal). Seen: `0x12`. ctl 0x10628 |
| `0x130–0x13F` | **4 × u32 challenge**, freshly random on **every** card insert **[hw]** |
| `0x1FF` | ATA integrity checksum |

## 4. Vendor log mailbox

Each of the card's four channels `i = 0..3` uses three vendor log pages:

- `0xA0+i`: command block (written)
- `0xA8+i`: data (written for authenticated operations, read for status)
- `0xA4+i`: acknowledgement (read). The u16 at offset 6 must be `< 0x100`.

Command block layout: 512 bytes of zeros with u16 `0x0046` at +0, the opcode at +6, an
argument at +8 and u16 `1` at +16.

| Opcode (+6) | Argument (+8) | Data page | Meaning |
|---|---|---|---|
| `0x00F0` | – | read 512 B status | health query (§6) **[hw]** |
| `0x0080` | level | write password | ChangeLevel (§5) **[hw]** |
| `0x0088` | 0 | write password | first step of the full format, after ChangeLevel(2) **[bin]**, meaning **[?]** |

## 5. Levels and the password

### Levels **[hw]**

- **Level 0 (default):** the reader reports the medium as write-protected. The MODE SENSE
  device-specific byte is `0x80` even with the card's switch off, so Linux mounts the card
  read-only. ATA WRITE SECTORS is refused: the USB transfer fails, and the kernel resets
  the device.
- **Level 1:** ATA WRITE SECTORS works.

Sony's insert handler (`tryChangeLevel:`, app 0x100004686) sets level 1 **only if** MODE
SENSE already reports the card as writable. Its quick format (`FsFormatEx`) never changes
the level. On a CR1 that reports write-protect at level 0, Sony's quick format would
therefore fail; its **full** format raises the level first.

### Password block for channel `i` **[hw]**

```
t      = u32le(identify[0x130 + 4*i])          # the challenge
key(s) = ((((s<<24) | ((s<<16) & 0x00FC0000) | ((s<<8) & 0x0000FC00)) + s) & 0xFFFFFFFF) | 0x03020100
for k in 0..127:                               # u32 words of the 512-byte block
    out[k] = seed[k] ^ t ^ key(4*k)
```

`seed` is the 512-byte `_PasswordDataBin` from the control library (ctl 0x208e0). The
algorithm is `getPasswordData` (ctl 0xfd94), an SSE loop whose masks come from the
constants at 0x1c848, 0x1c880, 0x1c8a0 and 0x1c8a4. The card accepted blocks computed
this way.

`ChangeLevel(n)` (ctl 0xffbc) does the following for each `i` in turn: write command
`0x80`/`n` to `0xA0+i`, write the password to `0xA8+i`, then read the ack from `0xA4+i`.

## 6. Health (`GetMediaStatus`, ctl 0x10724) **[hw]**

For each channel `i`:
1. Write command `0x00F0` to `0xA0+i`.
2. Read the 512-byte status page from `0xA8+i`. A valid page's bytes sum to `0 mod 256`.
3. Read the ack from `0xA4+i`.

No password is needed. Sony runs this on every insert.

- `used = max(page[0x16F], page[0x17B])` across all four channels, and remaining life =
  `100 − used` %.
- The flags are:
  - `0x02`: invalid (a command failed or a checksum is bad)
  - `0x04`: `used == 100` ("Media reached rewriting limit")
  - `0x08`: `20 ≤ used < 100`
  - `0x10 << i`: channel `i` failed its checksum
- The page starts with `"SONYAXSM"` (byte-swapped), then a firmware string. From `0x10`
  on there are 40 records of 12 bytes, each starting with an id byte (`0x01`–`0x28`). The
  two life bytes are in records `0x1E` and `0x1F`. The other records hold per-channel
  counters **[?]**.
- "Clip needs recovery" means a file `<mount>/<any directory>/_SLVG002.slv` exists.

## 7. Formatting

### Quick format (`FsFormatEx`)

The sequence is: prevent removal → IDENTIFY → `FormatExFAT` → allow removal → eject.
`axsm format` wraps this in ChangeLevel(1) … ChangeLevel(0); see §5. **[hw]**

### Full format (`FullFormat`, ctl 0x4e23) **[bin]**

1. `LogicalFormatReal` (ctl 0x496b, called with both flags 0): unmount → ChangeLevel(2)
   → opcode `0x88` with the 4 passwords → mount.
2. ChangeLevel(1) → prevent removal → IDENTIFY → `FormatExFAT` → allow removal →
   ChangeLevel(0) → eject.

### Geometry (`FormatExFAT` prologue, fmt 0x3aaa) **[hw]**

```
part_off   = (2^pB * 4) & 0x7FFFFC                    = 0x800
vol_len    = cap - part_off
fat_need   = (((vol_len >> 9) & ~3) + 8) >> 9          # FAT sectors for 1 MiB clusters
align      = (2^pC * 4) & 0x7FFFFC                    = 0x10000
fat_length = roundup(fat_need, align)                 = 0x10000 for any card < ~8 TiB
fat_offset = (2^pB * 0xF800) >> 9                     = 0xF800
clu_offset = fat_offset + 2*fat_length                = 0x2F800
clu_count  = (vol_len*512 - u32(clu_offset*512)) >> 20
bitmap_len = (vol_len*512 - u32(clu_offset*512)) >> 23   # = floor(clu_count / 8)
```

Writes are made to fixed LBAs that only match this geometry, so `axsm` refuses to format
if the computed values differ. Clusters are 1 MiB (`sect_per_clus_bits = 11`) and there
is one FAT.

The runtime patches are:
- MBR `+0x1C6` = part_off and `+0x1CA` = vol_len
- MBS `+0x40` part_off, `+0x48` vol_len, `+0x50` fat_offset, `+0x54` fat_length,
  `+0x58` clu_offset, `+0x5C` clu_count, `+0x64` volume serial
- root `+0x38` (the Allocation Bitmap's DataLength) = bitmap_len

**Bitmap length:** exFAT and Linux (`fs/exfat/balloc.c`) require `ceil(clu_count/8)`.
Sony writes `floor(clu_count/8)`, which is one byte short whenever `clu_count % 8 ≠ 0`,
and Linux then refuses to mount (`bogus allocation bitmap size`). The A512S48 has
`clu_count = 0x6F4A0`, a multiple of 8, so it is unaffected. `--linux-fix` writes the
ceiling instead.

### Layout (549 sector writes)

| LBA | Content |
|---|---|
| `0x000` | MBR (exFAT partition type `0x07`) |
| `0x800` | boot region, 12 sectors: MBS, 8 × EMBS, 2 × zero, checksum sector |
| `0x80C` | backup boot region (identical) |
| `0x10000` | FAT header, then 512 × 64 KiB zero writes from `0x10001` (the last one spills one sector past the FAT; harmless) |
| `0x30000` | allocation bitmap, 1 MiB (cluster 2); first byte `0x07` = clusters 2–4 in use |
| `0x30800` | upcase table (cluster 3; standard table, 5836 bytes, checksum `0xE619D30D`) |
| `0x31000` | root directory, 1 MiB (cluster 4) |

- **Checksum sector:** the standard exFAT boot checksum over bytes 0–0x15FF, skipping
  offsets 0x6A, 0x6B and 0x70, repeated 128 times to fill the whole sector (fmt 0x3c8f).
  **[hw]**
- **Volume serial:** computed in UTC as
  `(sec/2 + (min<<5) + (hour<<12) + (mday<<17) − 0x14000000) mod 2^32`. **[hw]**
- **Root directory:** the template holds an empty Volume Label (`0x03`), an Allocation
  Bitmap entry (`0x81`, cluster 2) and an Up-case Table entry (`0x82`, cluster 3). With a
  label, entry 0 becomes `0x83` + length + up to 11 UTF-16 characters. **[hw]**

## 8. Open questions

- What the full format's `0x88` command does to the card.
- The meaning of the other status-page records, and of the `0x12` status bytes.
- Whether other cards (AXS-A1TS48, AXS-A1TS66) and other card firmware behave the same.
- The Thunderbolt readers (AR1/AR3).
