#!/usr/bin/env python3
"""Verified pointer relocation map for the streamed System 1.1 floppy.

Strictly audited instruction-boundary map for the ROM candidate based at
0x264000. Applied to sector replies, never to the source disk image.
Excludes the 82 false cross-instruction/SANE/DA matches from the earlier
213-entry scan (and 0x2cda2).
"""

import base64
import hashlib
import zlib

RELOCATION_MAP_SHA256 = (
    'b05329fef8d2ab8a37c3b1bacb2ee6b53d75c102d7f1224c83d7b8acd71a40e8'
)
SOURCE_DISK_SHA256 = (
    "b0a35cfb484dd91c70e5a5a16e382f1d1ec41b87b5f8ebeaddd8da643c8ce5ef"
)
RELOCATION_COUNT = 131
EXCLUDED_FALSE_MATCH = 0x2CDA2

_COMPRESSED_MAP = (
    'c-mE!Te2W22t>boR)dPD%khExU&7QS(~iDB6>)-'
    'xm>?x0+2^0{Ybv7u{b1dXXRz5nocEOQZ{@TdoDkpJPyEL@gR5I`(coGZ;;a7luO9i5-'
    '~Pi(h4IM0tb@k^kMOs4XXIZC^)+|c_a@&sZyjTN_F&Jbf7CdCU7V-'
    '0MEn+<H?N0%FWg55>OB+rY)KAYyw8!y?*jieR@}!c^l4{?|I@SW1a3lmi~PQy-'
    'H`9yryt}yFF)${L;ZV~V5k0_=Uv$EfxegZU5Ee82L0Ozy{;;`!C%>*4LvUI)3R9Tf9>_p;NSe'
    'WeL(MY8+Zyi#r-'
    'bs_xW$cd;jf!5ua1Z;K_QTzvmlU`r8gpwBP8@5#xDhN^ocX(ZNIit^dem{7f3W7(X)dul*SQo'
    'A>jHdiKjN;Pd7K`I6ATtAU@sGxDdze#{Dc;&~JIOPPAKp25_wH{>tWzgPIPpSdsi*G^XW8+i^'
    '7#yo!Z3HzkImC!5kJ$>zoe0k!0Sp&TAepc!m?0i2B_KkTQ-'
    'vS6eu-{!mPwt~8-9x|3_jxn=RTAg-OAN+&S5aTd$T!-'
    'Bo%`pu4OY(Y&5^%U=w0MQeZ`=ce2&4?<FhOH`Fqq`I`^TYA7#+~J>=m1_6O#rIP%GkeRj%a|F'
    'FM~3ib9A@tU~5b_QqMrxnb<azEOR{qV8VUy*Nce`L&)PVW1Yqh4LyKbBx;zgmrbcJw@d34PVM'
    'FAx2l`^r4>Rhhr}%_sKhsmlIYnPA*kj=^53zZ>l1=@a|#)XDkxVc@6Nq@DBc9nAe~3wl^)y*c'
    '*HG3xb~vA?WpiTu_XZ_wYc&py2;c=P|ZN}Sgc^r?=1H_m50=x1a9zW*ug>_=UAuZ{nkx-'
    'j2u!EQDF7pGJI-7)Xo(ce9G#1HNpU3lN)^=swupUVDha^wF(upj3@z21j{{hdGm2P7-X!v'
)


def candidate_relocations(disk_data):
    """Return [[disk_offset, flash_address], ...] after checking image/map."""
    raw = zlib.decompress(base64.b85decode(_COMPRESSED_MAP.encode("ascii")))
    if hashlib.sha256(raw).hexdigest() != RELOCATION_MAP_SHA256:
        raise ValueError("relocation map integrity check failed")
    if len(disk_data) != 400 * 1024:
        raise ValueError("System 1.1 image must be exactly 400 KiB")
    if hashlib.sha256(disk_data).hexdigest() != SOURCE_DISK_SHA256:
        raise ValueError("relocation map is for a different source disk image")

    entries = []
    for line in raw.decode("ascii").splitlines():
        offset_text, replacement_text = line.split("\t")
        offset, replacement = int(offset_text, 16), int(replacement_text, 16)
        if offset == EXCLUDED_FALSE_MATCH:
            raise ValueError("known false relocation is present in the map")
        original = int.from_bytes(disk_data[offset:offset + 4], "big")
        if (offset + 4 > len(disk_data) or
                not 0x00400000 <= original < 0x00410000 or
                replacement != 0x00264000 + original - 0x00400000):
            raise ValueError("relocation does not match disk contents at 0x%x" %
                             offset)
        entries.append([offset, replacement])
    if len(entries) != RELOCATION_COUNT:
        raise ValueError("unexpected relocation map entry count: %d" %
                         len(entries))
    return entries
