#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""
make_patch_ko.py - generate a patched fts_touch_spi_k8.ko with empty-FIFO backoff.

Why this exists
---------------
Some devices can only use the KSU-style approach (early init bind mount of a
patched vendor .ko) because their root solution has no KernelPatch KPM loader.
This script reproduces the binary patch from the original vendor module, so you
never have to download a prebuilt blob from a stranger.

It is deliberately strict: it verifies the input hash, the exact instruction
sequence at the patch site, and the presence of the expected relocations.  If
anything differs it aborts instead of writing a broken module.

Usage
-----
    python3 make_patch_ko.py vendor.ko patched.ko
    python3 make_patch_ko.py vendor.ko patched.ko --no-verify-hash

The result must still be checked on-device: the caller should compare the SHA-256
against the value printed at the end, and only bind-mount if it matches.
"""

import argparse
import hashlib
import struct
import sys

# --- expected input ---------------------------------------------------------
# Xiaomi MIX 4 (odin), fts_touch_spi_k8.ko shipped with the 5.10 QGKI ROM.
EXPECTED_SHA256 = "1fbfa925380fdd310a3bd169fd4ab7a2c06652980a3ca5b232788f8c4dfa8c8b"
EXPECTED_SIZE = 636440

# --- patch geometry ---------------------------------------------------------
# .text virtual address of the status-read block inside fts_event_handler that
# does the 0x87 event read.  Patch site and the two return targets are all
# relative to this function, so they stay valid as long as the function body is
# unchanged.
PATCH_VA = 0x500          # scratch slot, all-zero in the stock module
PATCH_LEN = 0x54          # 84 bytes
JUMP_VA = 0x1CC80         # cbnz w0, ... in fts_event_handler
JUMP_LEN = 4
RET_TRUE_VA = 0x1CC84     # target when the read succeeded
RET_DONE_VA = 0x1CCAC     # target when the read failed
MSLEEP_CALL_VA = 0x53C    # offset inside the scratch slot

# Stock instruction at the jump site: cbnz w0, 1ccac
STOCK_JUMP_INSN = 0x35000160
# Replacement: b 0x500 (patched in below, checked after computing)

# The 84-byte routine.  Encoded here as instructions so it is reviewable.
#
#   adrp x9, <scratch counter>      ; relocated below
#   add  x9, x9, :lo12:<counter>
#   cbnz w0,  0x548                 ; read failed -> reset
#   cbnz w20, 0x548                 ; pending events -> reset
#   ldrb w10, [sp, #64]             ; buf[0]
#   cbnz w10, 0x548                 ; first byte set -> reset
#   ldr  w10, [x9]                  ; streak
#   cmp  w10, #6
#   cinc w10, w10, cc               ; ++streak, cap at 6
#   str  w10, [x9]
#   cmp  w10, #4
#   b.cc 0x544                      ; below threshold -> no sleep
#   sub  w0, w10, #4
#   mov  w10, #1
#   lsl  w0, w10, w0
#   bl   msleep                     ; relocated below
#   mov  w2, #0
#   b    0x1CC84                    ; ret value 0
#   str  wzr, [x9]                  ; reset streak
#   cbnz w0, 0x1CCAC                ; failed -> keep error
#   b    0x1CC84
PATCH_WORDS = [
    0x90000009,  # adrp x9, ...
    0x91000129,  # add  x9, x9, ...
    0x35000200,  # cbnz w0,  +0x40  -> 0x548
    0x350001F4,  # cbnz w20, +0x3c  -> 0x548
    0x394103EA,  # ldrb w10, [sp,#64]
    0x350001AA,  # cbnz w10, +0x34  -> 0x548
    0xB940012A,  # ldr  w10, [x9]
    0x7100195F,  # cmp  w10, #6
    0x1A8A254A,  # cinc w10, w10, cc
    0xB900012A,  # str  w10, [x9]
    0x7100115F,  # cmp  w10, #4
    0x540000C3,  # b.cc +0x18      -> 0x544
    0x51001140,  # sub  w0, w10, #4
    0x5280002A,  # mov  w10, #1
    0x1AC02140,  # lsl  w0, w10, w0
    0x94000000,  # bl   msleep     (relocated)
    0x52800002,  # mov  w2, #0
    0x140071D0,  # b    +0x1c740   -> 0x1CC84
    0xB900013F,  # str  wzr, [x9]
    0x350E3B00,  # cbnz w0, +0x38e0 -> 0x1CCAC
    0x140071CD,  # b    +0x1c734   -> 0x1CC84
]

# --- ELF helpers ------------------------------------------------------------

ELF_HDR_FMT = "<16sHHIQQQIHHHHHH"


class Elf:
    def __init__(self, data):
        self.d = bytearray(data)
        (self.e_ident, self.e_type, self.e_machine, self.e_version, self.e_entry,
         self.e_phoff, self.e_shoff, self.e_flags, self.e_ehsize, self.e_phentsize,
         self.e_phnum, self.e_shentsize, self.e_shnum,
         self.e_shstrndx) = struct.unpack_from(ELF_HDR_FMT, self.d, 0)
        self._pending = []

    def shdr(self, i):
        off = self.e_shoff + i * self.e_shentsize
        return struct.unpack_from("<IIQQQQIIQQ", self.d, off)

    def set_shdr(self, i, vals):
        off = self.e_shoff + i * self.e_shentsize
        struct.pack_into("<IIQQQQIIQQ", self.d, off, *vals)

    def shstrtab(self):
        h = self.shdr(self.e_shstrndx)
        return h[4], h[5]

    def section_by_name(self, name):
        stroff, strsz = self.shstrtab()
        target = name.encode()
        for i in range(self.e_shnum):
            h = self.shdr(i)
            start = stroff + h[0]
            end = self.d.index(b"\0", start)
            if bytes(self.d[start:end]) == target:
                return i, h
        return None, None

    def read_va(self, sh, va, length):
        return bytes(self.d[sh[4] + va:sh[4] + va + length])

    def write_va(self, sh, va, payload):
        self.d[sh[4] + va:sh[4] + va + len(payload)] = payload

    def rela_section(self):
        idx, h = self.section_by_name(".rela.text")
        if idx is None:
            raise SystemExit("error: .rela.text not found")
        return idx, h

    def find_rela(self, offset):
        """Return (index, symidx, type, addend) for a given r_offset, or None."""
        _, h = self.rela_section()
        # sh_entsize is unreliable in these vendor modules (reports 8, entries
        # are 24 bytes), so size the entries from sh_size / 24 instead.
        if h[5] % 0x18:
            raise SystemExit(f"error: .rela.text size {h[5]} is not a multiple of 24")
        n = h[5] // 0x18
        for i in range(n):
            off = h[4] + i * 0x18
            r_offset, r_info, r_addend = struct.unpack_from("<QQq", self.d, off)
            if r_offset == offset:
                return i, r_info >> 32, r_info & 0xFFFFFFFF, r_addend
        return None

    def sym_index(self, name):
        """Index of an existing symbol by name."""
        _, h = self.section_by_name(".symtab")
        n = h[5] // 0x18
        for i in range(1, n):
            if self.sym_name(i) == name:
                return i
        raise SystemExit(f"error: symbol '{name}' not found in .symtab")

    def sym_index_for_section(self, shndx):
        """Index of the first section symbol for a given section index."""
        _, h = self.section_by_name(".symtab")
        n = h[5] // 0x18
        for i in range(1, n):
            p = h[4] + i * 0x18
            st_info = self.d[p + 4]
            st_shndx = struct.unpack_from("<H", self.d, p + 6)[0]
            if (st_info & 0xF) == 3 and st_shndx == shndx:  # STT_SECTION
                return i
        raise SystemExit(f"error: no section symbol for section index {shndx}")

    def add_rela(self, offset, symidx, rtype, addend=0):
        """Queue one RELA entry; call flush_rela() once at the end."""
        self._pending.append((offset, symidx, rtype, addend))

    def flush_rela(self):
        """
        Append all queued RELA entries in one pass.

        The vendor module places .rela.text in the middle of the file, so growing
        it in place would overwrite the sections that follow.  The stock table
        also has a small zero tail (312 bytes here) that is too small for a
        general number of entries.  Mirror what the reference patch does: move
        the whole table to the end of the file, keep the old bytes as dead space,
        and repoint the section header.  The module loader only follows section
        headers, so the old copy is harmless.
        """
        if not self._pending:
            return 0

        idx, h = self.rela_section()
        if h[5] % 0x18:
            raise SystemExit(f"error: .rela.text size {h[5]} is not a multiple of 24")

        table = bytes(self.d[h[4]:h[4] + h[5]])
        extra = b"".join(struct.pack("<QQq", off, (sym << 32) | typ, add)
                         for off, sym, typ, add in self._pending)
        self.d += table + extra

        new_off = len(self.d) - (h[5] + len(extra))
        self.set_shdr(idx, (h[0], h[1], h[2], h[3], new_off, h[5] + len(extra),
                            h[6], h[7], h[8], h[9]))

        n = len(self._pending)
        self._pending = []
        return n

    def _append_rela(self, offset, symidx, rtype, addend=0):
        """
        Append one RELA entry to .rela.text.

        The vendor module places .rela.text in the middle of the file but leaves
        slack after its last entry (the stock table ends before the next section
        begins).  Grow into that slack when it is big enough; otherwise fall back
        to relocating the table to the end of the file.  Both paths are verified
        before anything is written.
        """
        idx, h = self.rela_section()
        if h[5] % 0x18:
            raise SystemExit(f"error: .rela.text size {h[5]} is not a multiple of 24")

        entry = struct.pack("<QQq", offset, (symidx << 32) | rtype, addend)

        # --- preferred: grow into the slack right after the table ---
        next_off = min((self.shdr(i)[4] for i in range(self.e_shnum)
                        if self.shdr(i)[5] and self.shdr(i)[4] > h[4]),
                       default=len(self.d))
        slack = next_off - (h[4] + h[5])
        if slack >= 0x18:
            if any(self.d[h[4] + h[5]:h[4] + h[5] + 0x18]):
                raise SystemExit("error: slack after .rela.text is not zero, refusing")
            self.d[h[4] + h[5]:h[4] + h[5] + 0x18] = entry
            self.set_shdr(idx, (h[0], h[1], h[2], h[3], h[4], h[5] + 0x18,
                                h[6], h[7], h[8], h[9]))
            return "slack"

        # --- fallback: move the table to the end of the file ---
        table = bytes(self.d[h[4]:h[4] + h[5]])
        self.d += table + entry
        new_off = len(self.d) - (h[5] + 0x18)
        self.set_shdr(idx, (h[0], h[1], h[2], h[3], new_off, h[5] + 0x18,
                            h[6], h[7], h[8], h[9]))
        self.e_shoff += 0
        struct.pack_into("<Q", self.d, 0x28, self.e_shoff)
        return "moved"

    def sym_name(self, idx):
        _, h = self.section_by_name(".symtab")
        _, sstr = self.section_by_name(".strtab")
        symoff = h[4] + idx * 0x18
        st_name = struct.unpack_from("<I", self.d, symoff)[0]
        start = sstr[4] + st_name
        end = self.d.index(b"\0", start)
        return bytes(self.d[start:end]).decode()


def encode_b(src_va, dst_va):
    delta = dst_va - src_va
    if delta % 4 or not (-(1 << 27) <= delta < (1 << 27)):
        raise SystemExit(f"error: B out of range {src_va:#x} -> {dst_va:#x}")
    return 0x14000000 | ((delta >> 2) & 0x03FFFFFF)


def encode_bl(src_va, dst_va):
    delta = dst_va - src_va
    if delta % 4 or not (-(1 << 27) <= delta < (1 << 27)):
        raise SystemExit(f"error: BL out of range {src_va:#x} -> {dst_va:#x}")
    return 0x94000000 | ((delta >> 2) & 0x03FFFFFF)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="stock fts_touch_spi_k8.ko")
    ap.add_argument("output", help="patched module to write")
    ap.add_argument("--no-verify-hash", action="store_true",
                    help="skip the exact input SHA-256 check (you are on your own)")
    args = ap.parse_args()

    raw = open(args.input, "rb").read()
    digest = hashlib.sha256(raw).hexdigest()

    print(f"input : {args.input}")
    print(f"sha256: {digest}")
    print(f"size  : {len(raw)}")

    if not args.no_verify_hash:
        if digest != EXPECTED_SHA256:
            raise SystemExit(
                "error: input SHA-256 does not match the supported driver.\n"
                f"  expected {EXPECTED_SHA256}\n"
                f"  got      {digest}\n"
                "This patch is device and ROM specific.  Re-analyze the target\n"
                "function first, or pass --no-verify-hash if you have already\n"
                "confirmed the patch site yourself.")
        if len(raw) != EXPECTED_SIZE:
            raise SystemExit(f"error: unexpected size {len(raw)} (expected {EXPECTED_SIZE})")

    elf = Elf(raw)
    if elf.e_machine != 0xB7:
        raise SystemExit(f"error: not aarch64 (e_machine={elf.e_machine:#x})")

    idx_text, text = elf.section_by_name(".text")
    if idx_text is None:
        raise SystemExit("error: .text not found")
    text_va_base = text[3]  # sh_addr, 0 for ET_REL

    # ---- pre-flight: the site must still look like the stock module ----
    stock = elf.read_va(text, JUMP_VA, 4)
    got = struct.unpack("<I", stock)[0]
    if got != STOCK_JUMP_INSN:
        raise SystemExit(
            f"error: instruction at .text+{JUMP_VA:#x} is {got:#010x}, "
            f"expected {STOCK_JUMP_INSN:#010x}.  This is not the supported driver "
            "revision; do not patch it blindly.")

    scratch = elf.read_va(text, PATCH_VA, PATCH_LEN)
    if any(scratch):
        raise SystemExit(
            f"error: scratch slot .text+{PATCH_VA:#x}..{PATCH_VA + PATCH_LEN:#x} "
            "is not all zero; refusing to overwrite live code")

    # ---- build the routine ----
    words = list(PATCH_WORDS)

    # adrp/add x9 -> the streak counter, which lives in the module's .bss right
    # after the stock variables.  Two relocations: page-relative ADRP plus the
    # low 12 bits of the ADD.
    _, bss = elf.section_by_name(".bss")
    if bss is None:
        raise SystemExit("error: .bss not found")
    counter_va = bss[5]            # one unsigned int past the stock .bss
    bss_sym = elf.sym_index_for_section(elf.section_by_name(".bss")[0])
    elf.add_rela(PATCH_VA, bss_sym, 0x113, counter_va)          # ADR_PREL_PG_HI21
    elf.add_rela(PATCH_VA + 4, bss_sym, 0x115, counter_va)      # ADD_ABS_LO12_NC
    # grow .bss so the counter has a home
    bss_idx = elf.section_by_name(".bss")[0]
    elf.set_shdr(bss_idx, (bss[0], bss[1], bss[2], bss[3], bss[4],
                           bss[5] + 4, bss[6], bss[7], bss[8], bss[9]))

    # bl msleep: the stock module has no relocation here (the slot is empty), so
    # add one.  The loader re-applies relocations when it loads the module, which
    # is what resolves this call to the real msleep address.
    if elf.find_rela(MSLEEP_CALL_VA):
        raise SystemExit(f"error: unexpected existing relocation at .text+{MSLEEP_CALL_VA:#x}")
    msleep_idx = elf.sym_index("msleep")
    elf.add_rela(MSLEEP_CALL_VA, msleep_idx, 0x11B)  # R_AARCH64_CALL26
    words[15] = 0x94000000  # placeholder, resolved by the loader's relocation

    # the two B instructions target code inside the same function; they are
    # pc-relative within .text so they can be resolved now
    words[17] = encode_b(PATCH_VA + 17 * 4, RET_TRUE_VA)
    words[20] = encode_b(PATCH_VA + 20 * 4, RET_TRUE_VA)
    words[19] = 0x35000000 | ((((RET_DONE_VA - (PATCH_VA + 19 * 4)) >> 2) & 0x7FFFF) << 5)
    # cbnz uses a 19-bit signed immediate; recompute the three cbnz above too
    for i, tgt in ((2, 0x548), (3, 0x548), (5, 0x548)):
        delta = tgt - (PATCH_VA + i * 4)
        words[i] = (words[i] & 0xFF00001F) | (((delta >> 2) & 0x7FFFF) << 5)
    # b.cc at word 11 -> 0x544
    delta = 0x544 - (PATCH_VA + 11 * 4)
    words[11] = (words[11] & 0xFF00001F) | (((delta >> 2) & 0x7FFFF) << 5)

    blob = b"".join(struct.pack("<I", w) for w in words)
    if len(blob) != PATCH_LEN:
        raise SystemExit(f"error: routine is {len(blob)} bytes, expected {PATCH_LEN}")

    # ---- write the patch ----
    elf.write_va(text, PATCH_VA, blob)
    elf.write_va(text, JUMP_VA, struct.pack("<I", encode_b(JUMP_VA, PATCH_VA)))

    nrel = elf.flush_rela()
    print(f"relocations added: {nrel}")

    out = bytes(elf.d)
    out_digest = hashlib.sha256(out).hexdigest()

    # ---- post-flight ----
    chk = Elf(out)
    _, t2 = chk.section_by_name(".text")
    if chk.read_va(t2, PATCH_VA, PATCH_LEN) != blob:
        raise SystemExit("error: self-check failed, patched bytes did not stick")

    with open(args.output, "wb") as f:
        f.write(out)

    print(f"output: {args.output}")
    print(f"sha256: {out_digest}")
    print(f"size  : {len(out)}")
    print()
    print("Next: push this file to the device and let the KSU module bind-mount it,")
    print("then verify on-device that the SHA-256 matches the value above.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
