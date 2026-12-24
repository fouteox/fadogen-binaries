"""PE images the tests of the Windows archives are made of."""

import struct


def pe_image(imports=(), machine=0x8664, linker=(0, 0)):
    """A PE32+ image whose import directory names `imports`, written by a linker of version `linker`."""
    section_rva, section_raw = 0x1000, 0x200
    descriptors = 20 * (len(imports) + 1)
    names, offsets = b"", []
    for name in imports:
        offsets.append(section_rva + descriptors + len(names))
        names += name.encode("ascii") + b"\0"
    body = b"".join(struct.pack("<IIIII", 0, 0, 0, offset, 0) for offset in offsets)
    body += b"\0" * 20 + names
    optional = bytearray(240)
    struct.pack_into("<H", optional, 0, 0x20B)
    struct.pack_into("BB", optional, 2, *linker)
    struct.pack_into("<I", optional, 108, 16)
    struct.pack_into("<II", optional, 112 + 8, section_rva if imports else 0, len(body))
    header = bytearray(64)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 64)
    file_header = struct.pack("<4sHHIIIHH", b"PE\0\0", machine, 1, 0, 0, 0, len(optional), 0x22)
    section = struct.pack(
        "<8sIIIIIIHHI", b".idata", len(body), section_rva, len(body), section_raw, 0, 0, 0, 0, 0
    )
    image = bytes(header) + file_header + bytes(optional) + section
    return image + b"\0" * (section_raw - len(image)) + body
