# axsm-linux

Use **Sony AXS-M memory cards** with the **AXS-CR1** USB reader on Linux: dump footage,
check card health, format cards and eject them, from the command line or from a GNOME
tray icon.

Sony's AXSM Drive Software only exists for macOS and Windows. This project reimplements
the parts you need, from a study of how that software talks to the reader (see
[docs/PROTOCOL.md](docs/PROTOCOL.md)). The command-line tool needs only Python 3.

> **Not affiliated with or endorsed by Sony.** "Sony", "AXS" and "AXS-CR1" are
> trademarks of Sony Group Corporation and are used here only to describe compatibility.
> No Sony code or data is included in this repository. Use at your own risk: formatting
> erases a card.

## What works

| Task | Status | Needs |
|---|---|---|
| **Dump** (copy footage off) | ✅ | nothing special; the card mounts as normal exFAT (read-only) |
| **Health** (remaining life, warnings) | ✅ | root, or the [no-password helper](#health-without-a-password) |
| **Format** | ✅ tested | root + [Sony data](#enabling-formatting-sony-data) |
| **Eject** | ✅ | nothing |
| **GNOME tray app** | ✅ | the AppIndicator GNOME extension |

Tested on: AXS-CR1 (USB 3) + **AXSM-A512S48** (card firmware `03000000`), on Fedora 44
(kernel 7.3, GNOME 50). Other AXS cards should behave the same but haven't been tested;
[reports welcome](#reporting-other-cards).

## Requirements

- Linux with exFAT support (kernel ≥ 5.7) and Python ≥ 3.8
- `rsync` (for dumps), `7z` (only once, to [extract the Sony data](#enabling-formatting-sony-data))
  - Fedora: `sudo dnf install rsync p7zip-plugins`
  - Debian/Ubuntu: `sudo apt install rsync p7zip-full`
- For the tray app: GNOME with the **AppIndicator and KStatusNotifierItem Support**
  extension, plus PyGObject and GTK 3 (`python3-gobject gtk3` on Fedora,
  `python3-gi gir1.2-gtk-3.0 gir1.2-notify-0.7` on Debian/Ubuntu).

Clone or download this repository, then run this from its folder:

```sh
./axsm.py list          # should show: /dev/sdX  SONY  AXS-CR1  sg=/dev/sgN
```

If `sg=None`, load the SCSI generic driver: `sudo modprobe sg`.

## Dumping a card

Insert the card. GNOME mounts it automatically, **read-only**. That is normal: the reader
blocks writes until the card is switched to "level 1", which only the format command
does (see [Why read-only?](#why-does-the-card-mount-read-only)).

Copy it and verify the copy:

```sh
rsync -a --info=progress2 /run/media/$USER/<CARD>/ ~/Footage/card01/
rsync -rcn --out-format="%n" /run/media/$USER/<CARD>/ ~/Footage/card01/   # no output = identical
```

The tray app's **Dump…** does both steps and remembers the result. If the files on the card
change afterwards, the card no longer counts as dumped.

## Health

```sh
sudo ./axsm.py health
```
```
remaining life : 99 %
used / channel : ch0 1%  ch1 1%  ch2 1%  ch3 1%
status         : OK
```

This is the same query Sony's utility sends on every card insert. It reports remaining
rewrite life, the "rewriting limit reached" warning and "a clip needs recovery".
`--json` gives machine-readable output, and `--dump DIR` saves the raw status pages.

## Enabling formatting (Sony data)

**Formatting needs two pieces of data from Sony's own driver download:**

1. **The format templates**: the exFAT structures Sony's formatter writes, so the card
   ends up laid out the way the camera expects.
2. **The 512-byte key**: used to answer the card's challenge. Without it the card stays
   write-protected.

Both live inside Sony's free **AXSM Drive Software** installer for **macOS**. They are
Sony's copyrighted data, so they are **not included here**. You extract them yourself, once:

1. Download *AXSM Drive Software* for Mac from Sony's professional support site (search
   for "AXSM Drive Software"). You get `AXSMDriveSoftware_3_5_0_mac.dmg`, possibly inside
   a `.zip`. You don't need a Mac; the `.dmg` is only read, never installed.
2. Run:
   ```sh
   ./axsm_extract.py ~/Downloads/AXSMDriveSoftware_3_5_0_mac.dmg
   ./axsm.py data        # check: every file "ok (verified)"
   ```

This saves 8 small files to `~/.local/share/axsm/` and checks them against the tested 3.5.0
release. Run it as your normal user; `sudo ./axsm.py format` finds them there. Other Sony
versions are refused unless you pass `--allow-unverified`.

Dump, Health and Eject work without this data.

## Formatting

> ⚠️ **This erases everything on the card.** Dump and verify first.

```sh
udisksctl unmount -b /dev/sdX1                     # the card's partition
sudo ./axsm.py format --label MYCARD --dry-run     # optional: example run, see below
sudo ./axsm.py format --label MYCARD
```

`--dry-run` doesn't touch the reader. It lists the writes for an example 478 GB card, not
for the card you have inserted.

What a format does:
1. Switches the card to level 1 (the password handshake).
2. Writes Sony's exFAT layout: 549 writes, all in the first ~100 MB. The rest of the card
   isn't touched.
3. Switches the card back to level 0 and ejects it.

If anything fails, it still tries to put the card back to level 0.

Reinsert the card: it should mount **empty** (and read-only again, as usual). Before
trusting a card on a shoot, record a test clip in the camera.

The command refuses to run if:
- the card is mounted
- the card's write-protect switch is on
- the card's geometry doesn't match Sony's fixed layout

`format-full --experimental` reproduces Sony's *full* format, which adds an extra card
command (`0x88`) whose effect isn't known. **It has not been tested on hardware**, so use
the normal `format`.

## GNOME tray app

```sh
sh packaging/install_tray.sh           # app grid entry + start at login, and starts it now
sh packaging/install_tray.sh --remove
```

The menu shows the card's label and size, and whether it has been dumped and verified.
Its items:

- **Dump…**: pick a folder, then copy with a progress bar and verify every file by
  checksum.
- **Format…**: asks for a label. It warns, and requires a tick box, if what's on the card
  now hasn't been dumped and verified. It offers to extract the Sony data if that's missing, and asks
  for your password.
- **Health**: remaining life, per-channel wear, model, serial and firmware.
- **Eject**, **Open card**, **Quit**.

## Health without a password

The tray's Health asks for your password, unless you install a small root-owned helper
that can **only** read health:

```sh
sudo sh packaging/install_health_helper.sh            # --remove to uninstall
pkexec /usr/local/libexec/axsm/axsm-health            # test: prints JSON, no prompt
```

- **What it installs:** a root-owned copy of `axsm.py` and the `axsm-health` helper in
  `/usr/local/libexec/axsm/`, plus a polkit action. The action allows only that helper,
  only for the active local session, without a password.
- **Why it's safe:** the helper takes no arguments, only talks to a device that identifies
  as `SONY AXS-CR1`, and writes nothing to disk. Format still needs your password.
- **After updating:** re-run the installer when you update `axsm.py`.

## Command reference

| Command | |
|---|---|
| `axsm.py list` | connected readers |
| `axsm.py data` | is the Sony data installed and verified? |
| `axsm.py identify [--save FILE]` | model, serial, capacity, write-protect switch, whether formatting is supported |
| `axsm.py health [--json] [--dump DIR]` | remaining life and status |
| `axsm.py format --label NAME [--dry-run]` | quick format |
| `axsm.py eject` | eject the card |
| `axsm.py modesense` / `write-test` / `level-test` | diagnostics (see `--help`); `write-test` and `level-test` rewrite one unused sector with its own contents |

Device commands auto-detect the AXS-CR1; pass `--sg /dev/sgN` to choose one. Add `-v` to
log every command sent to the reader.

## Troubleshooting

### Why does the card mount read-only?
At the card's default "level 0", the AXS-CR1 reports the card as write-protected to any
computer, whatever position the card's switch is in. Sony's software does the same, and
the reader only allows writes after the challenge–response switch to level 1. This tool
does that during a format and then switches back. Copying files *onto* the card isn't
supported, by Sony either.

### "write-protect switch is ON"
Slide the card's physical switch to OFF, then reinsert the card.

### "geometry does not match the fixed layout"
Your card's identify data differs from the tested card. Please open an issue with the
output of `sudo ./axsm.py identify` (you may blank the serial).

### The camera asks to format the card
Format it in the camera. That's always a safe fallback.

## Reporting other cards

Issues and pull requests are welcome, especially reports from other cards (AXS-A1TS48,
A1TS66, …) or other readers. Please include `sudo ./axsm.py identify`, `sudo ./axsm.py
health`, and whether `format` and the camera test worked.

## Development

```sh
python3 -m unittest discover -s tests -v
```

The tests need no hardware. Tests that need the Sony data, or `fsck.exfat` from
exfatprogs, skip when those are missing. With both present, formatted images are checked
with `fsck.exfat`.

## How it works

See [docs/PROTOCOL.md](docs/PROTOCOL.md) for the reader commands, the challenge–response, the
health pages and the exFAT layout. It was worked out by reverse engineering, for
interoperability. The notes mark what was confirmed on real hardware and what wasn't.

## AI assistance

This project was built with AI assistance (Claude). See
[What works](#what-works) for the hardware it was tested on.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
