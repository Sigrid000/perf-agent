import struct
import sys
import zipfile


def parse_string_pool(b, off, hs):
    string_count, _style_count, flags, strings_start, _styles_start = struct.unpack_from("<IIIII", b, off + 8)
    utf8 = bool(flags & 0x100)
    offs = struct.unpack_from("<%dI" % string_count, b, off + hs)
    base = off + strings_start
    out = []
    for o in offs:
        p = base + o
        if utf8:
            n = b[p]
            p += 1
            if n & 0x80:
                n = ((n & 0x7F) << 8) | b[p]
                p += 1
            n2 = b[p]
            p += 1
            if n2 & 0x80:
                n2 = ((n2 & 0x7F) << 8) | b[p]
                p += 1
            out.append(b[p:p + n2].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", b, p)[0]
            p += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", b, p)[0]
                p += 2
            out.append(b[p:p + n * 2].decode("utf-16-le", "replace"))
    return out


def dump(path):
    with zipfile.ZipFile(path) as z:
        b = z.read("AndroidManifest.xml")
    _typ, hsz, _size = struct.unpack_from("<HHI", b, 0)
    off = hsz
    strings = []
    depth = 0
    while off < len(b):
        t, hs, sz = struct.unpack_from("<HHI", b, off)
        if t == 0x0001:
            strings = parse_string_pool(b, off, hs)
        elif t == 0x0102:
            p = off + hs
            name = strings[struct.unpack_from("<I", b, p + 4)[0]]
            attr_start, _attr_size, attr_count = struct.unpack_from("<HHH", b, p + 8)
            attrs = []
            aoff = p + attr_start
            for i in range(attr_count):
                q = aoff + i * 20
                _ns, an_idx, raw_idx = struct.unpack_from("<III", b, q)
                an = strings[an_idx]
                _tsz, _res0, dt = struct.unpack_from("<HBB", b, q + 12)
                data = struct.unpack_from("<I", b, q + 16)[0]
                if raw_idx != 0xFFFFFFFF:
                    val = strings[raw_idx]
                elif dt == 0x03:
                    val = strings[data]
                elif dt == 0x12:
                    val = str(bool(data))
                elif dt == 0x10:
                    val = str(data)
                else:
                    val = "type=0x%02x data=%s" % (dt, data)
                attrs.append("%s=%s" % (an, val))
            print("  " * depth + "<" + name + (" " + " ".join(attrs) if attrs else "") + ">")
            depth += 1
        elif t == 0x0103:
            depth = max(0, depth - 1)
        off += sz


if __name__ == "__main__":
    dump(sys.argv[1])
