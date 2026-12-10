#!/usr/bin/env python3
"""Extract NVIDIA DL-DSR kernels and weights from a Windows driver installer or nvlddmkm.sys.

Usage: python3 tools/extract-dldsr.py <nvidia-driver.exe | nvlddmkm.sys | dir> [output-dir]
Output defaults to <repo>/dldsr-assets.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile

PARAM_BYTES = 40
ARCHES = (75, 86, 120, 121)
MIN_DRIVER_BYTES = 1024 * 1024
MAX_DRIVER_BYTES = 512 * 1024 * 1024
MAX_WEIGHT_BYTES = 1024 * 1024
SELECTION_SIGNATURE = struct.pack(
    "<I6HI6H",
    0, 0xFF, 0xFF, 0, 0, 0, 0,
    1, 0xFF, 0xFF, 1, 1, 1, 1,
)


class ExtractionError(Exception):
    """An input, binary-structure, or destination validation failure."""


def require(condition, message):
    if not condition:
        raise ExtractionError(message)


def check_range(total, offset, size, label):
    require(0 <= offset <= total and 0 <= size <= total - offset,
            f"{label} range exceeds its containing data")


def unpack(fmt, data, offset, label):
    check_range(len(data), offset, struct.calcsize(fmt), label)
    return struct.unpack_from(fmt, data, offset)


def u32(data, offset, label):
    return unpack("<I", data, offset, label)[0]


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def take(data, offset, size, label):
    check_range(len(data), offset, size, label)
    return data[offset:offset + size]


class PEImage:
    """Bounds-checked PE32+ image parser."""

    def __init__(self, data):
        self.data = data
        check_range(len(data), 0, 0x40, "DOS header")
        require(data[:2] == b"MZ", "driver requires an MZ DOS header")
        pe = u32(data, 0x3C, "PE header pointer")
        require(pe >= 0x40, "PE header overlaps the DOS header")
        check_range(len(data), pe, 24, "PE header")
        require(data[pe:pe + 4] == b"PE\0\0", "driver requires a PE signature")
        machine, count, _, _, _, optional_size, _ = unpack(
            "<HHIIIHH", data, pe + 4, "COFF header")
        require(machine == 0x8664, "driver requires the AMD64 PE machine type")
        require(1 <= count <= 96, "PE section count must be between 1 and 96")
        optional = pe + 24
        require(optional_size >= 136, "PE32+ optional header is truncated")
        check_range(len(data), optional, optional_size, "PE optional header")
        require(unpack("<H", data, optional, "PE magic")[0] == 0x20B,
                "driver requires the PE32+ optional-header format")
        self.image_base = unpack("<Q", data, optional + 24, "PE image base")[0]
        self.image_size = u32(data, optional + 56, "PE image size")
        header_size = u32(data, optional + 60, "PE header size")
        check_range(len(data), 0, header_size, "PE headers")
        require(self.image_base + self.image_size <= 1 << 64,
                "PE virtual address range overflows 64 bits")
        self.rsrc_rva, self.rsrc_size = unpack(
            "<II", data, optional + 112 + 2 * 8, "PE resource directory")
        table = optional + optional_size
        check_range(header_size, table, 40 * count, "PE section table")
        self.sections = []
        for index in range(count):
            name, virtual_size, rva, raw_size, raw_offset = unpack(
                "<8sIIII", data, table + index * 40, "PE section header")
            span = max(virtual_size, raw_size)
            check_range(self.image_size, rva, span, "PE virtual section")
            if raw_size:
                require(raw_offset >= header_size,
                        "PE raw section overlaps its headers")
                check_range(len(data), raw_offset, raw_size, "PE raw section")
            self.sections.append((name.rstrip(b"\0").decode("ascii", "replace"),
                                  rva, span, raw_size, raw_offset))

    def read_rva(self, rva, size):
        require(size > 0, "PE RVA read requires a positive length")
        check_range(self.image_size, rva, size, "PE RVA")
        matches = [section for section in self.sections
                   if rva < section[1] + section[2] and section[1] < rva + size]
        require(len(matches) == 1,
                f"RVA {hex(rva)} requires exactly one PE section mapping")
        _, section_rva, span, raw_size, raw_offset = matches[0]
        delta = rva - section_rva
        check_range(span, delta, size, "PE virtual section read")
        check_range(raw_size, delta, size, "PE file-backed section read")
        return take(self.data, raw_offset + delta, size, "PE file read")

    def offset_to_rva(self, offset):
        for name, rva, _, raw_size, raw_offset in self.sections:
            if raw_size and raw_offset <= offset < raw_offset + raw_size:
                return name, rva + (offset - raw_offset)
        return None, None

    def section_by_name(self, wanted):
        for section in self.sections:
            if section[0] == wanted:
                return section
        return None


def read_driver_version(pe):
    """Extract NVIDIA marketing version (e.g. '621.47') from PE .rsrc, if present."""
    if not pe.rsrc_rva or not pe.rsrc_size:
        return "unknown"
    try:
        rsrc = pe.read_rva(pe.rsrc_rva, pe.rsrc_size)
    except ExtractionError:
        return "unknown"
    sig = struct.pack("<I", 0xFEEF04BD)
    idx = rsrc.find(sig)
    if idx < 0 or idx + 24 > len(rsrc):
        return "unknown"
    _, _, fv_ms, fv_ls, _, _ = struct.unpack_from("<6I", rsrc, idx)
    v2 = fv_ls >> 16
    v3 = fv_ls & 0xFFFF
    nv_num = (v2 % 10) * 10000 + v3
    if nv_num <= 0:
        return "unknown"
    return f"{nv_num // 100}.{nv_num % 100:02d}"


def load_driver_bytes(source):
    """Read nvlddmkm.sys directly, from a directory, or from an NVIDIA .exe installer."""
    require(source.exists(), f"input path does not exist: {source}")
    if source.is_dir():
        for rel in ("nvlddmkm.sys", "Display.Driver/nvlddmkm.sys"):
            candidate = source / rel
            if candidate.is_file():
                source = candidate
                break
        else:
            raise ExtractionError(
                f"no nvlddmkm.sys found under {source} (checked root and Display.Driver/)")

    require(stat.S_ISREG(source.stat().st_mode), f"input must be a regular file: {source}")
    # Treat .exe (or any non-PE64 installer) as an archive containing Display.Driver/nvlddmkm.sys.
    is_exe = source.suffix.lower() == ".exe"
    if not is_exe:
        with source.open("rb") as stream:
            head = stream.read(4096)
        if head[:2] == b"MZ" and len(head) >= 0x40:
            pe_off = struct.unpack_from("<I", head, 0x3C)[0]
            if pe_off + 6 <= len(head) and head[pe_off:pe_off + 4] == b"PE\0\0":
                machine = struct.unpack_from("<H", head, pe_off + 4)[0]
                if machine != 0x8664:
                    is_exe = True

    if is_exe:
        seven_zip = shutil.which("7z") or shutil.which("7zz")
        require(seven_zip is not None,
                "extracting directly from an NVIDIA .exe installer requires 7z in PATH")
        with tempfile.TemporaryDirectory(prefix=".extract-dldsr-exe-") as tmp:
            extracted = None
            for member in ("Display.Driver/nvlddmkm.sys", "Display.Driver/nvlddmkm.sy_"):
                proc = subprocess.run(
                    [seven_zip, "e", "-y", f"-o{tmp}", str(source), member],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                candidate = Path(tmp) / Path(member).name
                if proc.returncode == 0 and candidate.is_file():
                    extracted = candidate
                    break
            require(extracted is not None,
                    f"could not extract Display.Driver/nvlddmkm.sys from {source.name}")
            if extracted.suffix.lower() == ".sy_":
                cab = shutil.which("cabextract")
                if cab:
                    subprocess.run([cab, "-q", "-d", tmp, str(extracted)], check=True)
                else:
                    subprocess.run([seven_zip, "e", "-y", f"-o{tmp}", str(extracted)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
                extracted = Path(tmp) / "nvlddmkm.sys"
                require(extracted.is_file(), "failed to expand nvlddmkm.sy_")
            return read_regular_driver(extracted)

    return read_regular_driver(source)


def read_regular_driver(path):
    with path.open("rb") as stream:
        meta = os.fstat(stream.fileno())
        require(stat.S_ISREG(meta.st_mode), "driver must be a regular file")
        require(MIN_DRIVER_BYTES <= meta.st_size <= MAX_DRIVER_BYTES,
                f"unexpected nvlddmkm.sys size: {meta.st_size} bytes")
        data = stream.read(MAX_DRIVER_BYTES + 1)
    require(len(data) == meta.st_size, "driver size changed during the read")
    return data


def scan_nvuc_containers(pe):
    """Find contiguous same-SM NVuc containers in nvlddmkm.sys."""
    data = pe.data
    magic = struct.pack("<II", 0x6375564E, 0x10001)
    records = []
    idx = 0
    while True:
        idx = data.find(magic, idx)
        if idx < 0:
            break
        if idx + 0xC4 <= len(data):
            hdr = struct.unpack_from("<8I", data, idx)
            sm = hdr[3] & 0xFFFF
            rec_len = hdr[6]
            if (hdr[2] == (sm << 16 | 5) and hdr[3] == (sm << 16 | sm) and
                    hdr[4] == (sm << 16 | 5) and hdr[5] == 1 and hdr[7] == 0 and
                    0xC4 < rec_len <= 1024 * 1024 and idx + rec_len <= len(data)):
                s0 = struct.unpack_from("<8I", data, idx + 0x20)
                s1 = struct.unpack_from("<8I", data, idx + 0x40)
                s2 = struct.unpack_from("<8I", data, idx + 0x60)
                s3 = struct.unpack_from("<8I", data, idx + 0x80)
                inline = struct.unpack_from("<8I", data, idx + 0xA0)
                regs = struct.unpack_from("<I", data, idx + 0xC0)[0]
                code_len = s0[1]
                if (s0[0] == 1 and s0[2] == 0xC4 and s0[3:] == (0, 0, 0, 0, 0) and
                        s1 == (3, 4, 0xC0, 0, 0, 0, 0, 0) and
                        s2 == (0x15, 0, 0, 0, 0, 0, 0, 0) and
                        s3 == (0x17, 0, 0, 0, 0, 0, 0, 0) and
                        inline[0] == 0x1403 and inline[1:4] == (0, 0, 0) and
                        inline[5] == (1 if inline[4] else 0) and
                        inline[6:8] == (0x10001, 1) and
                        rec_len == 0xC4 + code_len and code_len % 16 == 0 and
                        0 < regs <= 255):
                    sec_name, rva = pe.offset_to_rva(idx)
                    if rva is not None:
                        records.append({
                            "offset": idx,
                            "section": sec_name,
                            "rva": rva,
                            "sm": sm,
                            "record_bytes": rec_len,
                            "code_bytes": code_len,
                            "nvuc_shared_bytes": inline[4],
                            "registers": regs,
                            "code": data[idx + 0xC4:idx + 0xC4 + code_len],
                        })
                        idx += rec_len
                        continue
        idx += 4

    containers = []
    for rec in records:
        if (containers and
                containers[-1]["sm"] == rec["sm"] and
                containers[-1]["end_offset"] == rec["offset"]):
            containers[-1]["records"].append(rec)
            containers[-1]["end_offset"] = rec["offset"] + rec["record_bytes"]
        else:
            containers.append({
                "sm": rec["sm"],
                "section": rec["section"],
                "rva": rec["rva"],
                "offset": rec["offset"],
                "end_offset": rec["offset"] + rec["record_bytes"],
                "records": [rec],
            })
    return containers


def find_rip_leas(text_bytes, text_rva, start_pos, end_pos):
    """Yield (pos, target_rva) for RIP-relative x86-64 LEA instructions in [start_pos, end_pos)."""
    limit = min(end_pos, len(text_bytes) - 7)
    for pos in range(max(0, start_pos), limit):
        b0 = text_bytes[pos]
        if (b0 == 0x48 or b0 == 0x4C) and text_bytes[pos + 1] == 0x8D and (text_bytes[pos + 2] & 0xC7) == 0x05:
            disp = struct.unpack_from("<i", text_bytes, pos + 3)[0]
            yield pos, text_rva + pos + 7 + disp


def locate_weights(pe, containers, dldsr_by_sm):
    """Locate weights00 and weights01 via .text LEA references + size immediates."""
    text_sec = pe.section_by_name(".text")
    require(text_sec is not None, "driver has no .text section")
    _, text_rva, _, text_raw_size, text_raw_off = text_sec
    text = take(pe.data, text_raw_off, text_raw_size, ".text section")

    # Find the container loader function by its RIP-relative LEA to the sm75 container.
    sm75_rva = dldsr_by_sm[75]["rva"]
    loader_hits = [pos for pos, target in find_rip_leas(text, text_rva, 0, len(text))
                   if target == sm75_rva]
    require(len(loader_hits) == 1,
            f"expected 1 .text reference to sm75 DL-DSR container, found {len(loader_hits)}")
    loader_pos = loader_hits[0]

    # The first scaling NVuc container (sm50 today, or whichever earliest SM ships)
    # immediately follows weights01 in the same section.
    preceding = [c["rva"] for c in containers
                 if c["section"] == dldsr_by_sm[75]["section"] and c["rva"] <= sm75_rva]
    require(len(preceding) > 0, "no scaling container found for weight boundary")
    weights_end_rva = min(preceding)

    # Find the two weight LEAs shortly after the container loader pointing just before sm50.
    seen = {}
    ordered = []
    for pos, target in find_rip_leas(text, text_rva, loader_pos, loader_pos + 0x1800):
        if weights_end_rva - 2 * MAX_WEIGHT_BYTES <= target < weights_end_rva:
            if target not in seen:
                seen[target] = pos
                ordered.append((target, pos))
    require(len(ordered) == 2,
            f"expected 2 weight references in DL-DSR loader, found {len(ordered)}")
    (w0_rva, w0_pos), (w1_rva, w1_pos) = ordered
    require(w0_rva < w1_rva < weights_end_rva, "unexpected weight layout order")

    size0 = w1_rva - w0_rva
    size1 = weights_end_rva - w1_rva
    require(1024 <= size0 <= MAX_WEIGHT_BYTES and 1024 <= size1 <= MAX_WEIGHT_BYTES,
            f"unexpected weight sizes: {size0}, {size1}")

    # Cross-check that the driver's own upload code passes these exact byte counts.
    win0 = text[w0_pos:w0_pos + 64]
    win1 = text[w1_pos:w1_pos + 64]
    require(struct.pack("<I", size0) in win0 and struct.pack("<I", size1) in win1,
            f"weight size cross-check failed ({size0}, {size1} not found in loader)")

    return pe.read_rva(w0_rva, size0), pe.read_rva(w1_rva, size1)


def find_exits(code):
    exits = [pc for pc in range(0, len(code), 16)
             if (struct.unpack_from("<I", code, pc)[0] & 0xFFF) == 0x94D]
    require(len(exits) > 0, "kernel contains no EXIT instructions")
    return exits


def adapt_code(code, sm, label):
    """Preserve packed-handle SM75/86; load the independent sampler on SM12x."""
    if sm < 120:
        return code, []

    # Verify parameter slot c[0x0][0x3a0] is unused by any LDC/LDCU instruction.
    ldcu_384 = []
    tex_urs = set()
    for pc in range(0, len(code), 16):
        w0, w1, w2, _ = struct.unpack_from("<4I", code, pc)
        op = w0 & 0xFFF
        if op == 0x7AC and ((w1 >> 5) & 0x3FFF) == 0x3A0 and (w2 & 0x1F) == 0:
            raise ExtractionError(f"{label}: c[0x0][0x3a0] already read by LDCU at {hex(pc)}")
        if op == 0xB82 and ((w1 >> 6) & 0x3FFF) == 0x3A0 and (w2 & 0x1F) == 0:
            raise ExtractionError(f"{label}: c[0x0][0x3a0] already read by LDC at {hex(pc)}")
        if op == 0x7AC and (w0 & 0xFF00FFFF) == 0xFF0077AC and w1 == (0x384 << 5) and w2 == 0x08000800:
            reg = (w0 >> 16) & 0xFF
            ldcu_384.append((pc, reg))
        if op in (0xF60, 0xF63):  # TEX / TLD4
            tex_urs.add((w1 >> 8) & 0xFF)

    require(len(ldcu_384) > 0, f"{label}: no LDCU c[0x0][0x384] texture handle loads found")
    regs = {reg for _, reg in ldcu_384}
    require(len(regs) == 1, f"{label}: inconsistent texture handle registers {sorted(regs)}")
    base_ur = next(iter(regs))
    require(base_ur % 2 == 0 and base_ur + 1 < 64, f"{label}: unexpected handle register UR{base_ur}")
    require(tex_urs == {base_ur},
            f"{label}: TEX/TLD4 handle registers {sorted(tex_urs)} do not match UR{base_ur}")

    sampler_ur = base_ur + 1
    umov_w0 = 0x00007C82 | (sampler_ur << 16)
    umovs = []
    for pc in range(0, len(code), 16):
        w0, w1, w2, w3 = struct.unpack_from("<4I", code, pc)
        if (w0, w1, w2) == (umov_w0, 0xFF, 0x08000000):
            wb = (w3 >> 14) & 7
            rb = (w3 >> 17) & 7
            require(wb == 7 and rb == 7,
                    f"{label}: UMOV UR{sampler_ur},URZ at {hex(pc)} uses barrier wb={wb} rb={rb}")
            require(pc + 32 <= len(code), f"{label}: patch range at {hex(pc)} exceeds code")
            umovs.append(pc)

    require(len(umovs) == len(ldcu_384),
            f"{label}: expected {len(ldcu_384)} UMOV UR{sampler_ur},URZ sites, found {len(umovs)}")
    for (ld_pc, _), um_pc in zip(ldcu_384, umovs):
        require(0 < um_pc - ld_pc <= 512,
                f"{label}: UMOV at {hex(um_pc)} is not paired with LDCU at {hex(ld_pc)}")

    result = bytearray(code)
    ldcu_sampler_w0 = 0xFF0077AC | (sampler_ur << 16)
    for pc in umovs:
        # LDCU UR(sampler), c[0x0][0x3a0], stall 15, write barrier 0.
        # The following instruction waits on barrier 0 while keeping its control bits.
        struct.pack_into("<4I", result, pc, ldcu_sampler_w0, 0x3A0 << 5, 0x08000800, 0x000E2F00)
        following, = unpack("<I", code, pc + 28, "following dependency control")
        struct.pack_into("<I", result, pc + 28, following | 0x00100000)

    changed = [pc for patch in umovs for pc in (patch, patch + 16)]
    return bytes(result), changed


def attr(tag, *values):
    data = struct.pack("<" + "I" * len(values), *values)
    return struct.pack("<BBH", 4, tag, len(data)) + data


def half_attr(tag, value):
    return struct.pack("<BBH", 3, tag, value)


def byte_attr(tag, value):
    return struct.pack("<BBH", 2, tag, value)


def build_cubin(code, sm, registers, shared, exit_pcs, param_bytes=PARAM_BYTES):
    """Build a traditional CUDA ELF64 ABI7 cubin for VK_NVX_binary_import."""
    require(sm in ARCHES and 0 < registers <= 255, "invalid CUDA target/resources")
    require(len(code) % 16 == 0 and 0 < param_bytes <= 0xFFFF, "invalid code/parameters")
    param_base = 0x160 if sm < 120 else 0x380
    names = ["", ".shstrtab", ".strtab", ".symtab", ".nv.info", ".nv.info.dldsr",
             ".text.dldsr", ".nv.constant0.dldsr", ".nv.shared.dldsr"]
    name_data = b"\0"
    name_offsets = []
    for name in names:
        name_offsets.append(len(name_data) if name else 0)
        if name:
            name_data += name.encode("ascii") + b"\0"
    strings = b"\0dldsr\0"

    def symbol(name, info, other, section, value, size):
        return struct.pack("<IBBHQQ", name, info, other, section, value, size)

    symbols = (bytes(24) + symbol(0, 3, 0, 6, 0, 0) + symbol(0, 3, 0, 7, 0, 0)
               + symbol(0, 3, 0, 8, 0, 0) + symbol(1, 0x12, 0x10, 6, 0, len(code)))
    module_info = attr(0x2F, 4, registers) + attr(0x11, 4, 0) + attr(0x12, 4, 0)
    kparam = struct.pack("<BBHIHHI", 4, 0x17, 12, 0, 0, 0, (param_bytes << 18) | 0x1F000)
    entry_info = (attr(0x37, 130) + kparam + half_attr(0x1B, 255) + byte_attr(0x4C, 1)
                  + attr(0x1C, *exit_pcs) + half_attr(0x19, param_bytes)
                  + attr(0x0A, 2, (param_bytes << 16) | param_base))
    constants = bytes(param_base + param_bytes)
    sections = [
        (0, 0, 0, 0, 0, 0, b"", 0),
        (3, 0, 0, 0, 1, 0, name_data, len(name_data)),
        (3, 0, 0, 0, 1, 0, strings, len(strings)),
        (2, 0, 2, 4, 8, 24, symbols, len(symbols)),
        (0x70000000, 0, 3, 0, 4, 0, module_info, len(module_info)),
        (0x70000000, 0x40, 3, 6, 4, 0, entry_info, len(entry_info)),
        (1, 6, 3, registers << 24 | 4, 128, 0, code, len(code)),
        (1, 0x42, 0, 6, 4, 0, constants, len(constants)),
        (8, 3, 0, 6, 16, 0, b"", shared),
    ]
    data = bytearray(64)
    headers = []
    for i, (kind, flags, link, info, alignment, entsize, payload, size) in enumerate(sections):
        if alignment:
            data.extend(bytes((-len(data)) % alignment))
        offset = len(data) if i else 0
        data.extend(payload)
        headers.append(struct.pack("<IIQQQQIIQQ", name_offsets[i], kind, flags, 0,
                                   offset, size, link, info, alignment, entsize))
    data.extend(bytes((-len(data)) % 8))
    shoff = len(data)
    data.extend(b"".join(headers))
    ident = b"\x7fELF" + bytes([2, 1, 1, 0x33, 7]) + bytes(7)
    flags = sm << 16 | 0x500 | sm
    data[:64] = struct.pack("<16sHHIQQQIHHHHHH", ident, 2, 190, 1, 0, 0, shoff,
                            flags, 64, 56, 0, 64, len(sections), 1)
    return bytes(data)


def make_assets(driver):
    """Extract weights and Vulkan-adapted cubins structurally from nvlddmkm.sys."""
    pe = PEImage(driver)
    driver_version = read_driver_version(pe)
    require(pe.data.find(SELECTION_SIGNATURE) >= 0,
            "driver does not contain the expected DL-DSR program selection table")

    containers = scan_nvuc_containers(pe)
    dldsr_by_sm = {}
    for sm in ARCHES:
        matches = [
            c for c in containers
            if c["sm"] == sm and len(c["records"]) >= 2
            and c["records"][0]["nvuc_shared_bytes"] >= 20000
            and c["records"][1]["nvuc_shared_bytes"] > c["records"][0]["nvuc_shared_bytes"]
        ]
        require(len(matches) == 1,
                f"expected 1 DL-DSR container for sm{sm}, found {len(matches)}")
        dldsr_by_sm[sm] = matches[0]

    weights_list = locate_weights(pe, containers, dldsr_by_sm)

    assets = {}
    manifest = {
        "schema_version": 2,
        "driver_version": driver_version,
        "source_driver_sha256": sha256(driver),
        "kernel_name": "dldsr",
        "parameter_bytes": PARAM_BYTES,
        "architectures": {},
        "weights": [],
    }

    for model, wdata in enumerate(weights_list):
        name = f"weights{model:02}.bin"
        assets[name] = wdata
        manifest["weights"].append({
            "path": name,
            "bytes": len(wdata),
            "sha256": sha256(wdata),
        })

    for sm in ARCHES:
        use64 = sm >= 120
        param_base = 0x380 if use64 else 0x160
        shared_pad = 1024 if use64 else 0
        entry = {
            "compatible_sm": [86, 89] if sm == 86 else [sm],
            "directory": f"sm{sm}",
            "elf_flags": (sm << 16) | 0x500 | sm,
            "parameter_base": param_base,
            "source_handle_mode": (
                "handle64-low32-image-high32-sampler" if use64
                else "packed32-image-low20-sampler-high12"
            ),
            "use64bit_texturing": use64,
            "programs": [],
        }
        for model in range(2):
            rec = dldsr_by_sm[sm]["records"][model]
            label = f"sm{sm}/prog{model:02}"
            exits = find_exits(rec["code"])
            adapted, changed_pcs = adapt_code(rec["code"], sm, label)
            elf_shared = rec["nvuc_shared_bytes"] + shared_pad
            cubin = build_cubin(adapted, sm, rec["registers"], elf_shared, exits)
            name = f"sm{sm}/prog{model:02}-vk.cubin"
            assets[name] = cubin
            entry["programs"].append({
                "path": name,
                "sha256": sha256(cubin),
                "factor": ["1.78", "2.25"][model],
                "source_tile": [[32, 48], [48, 48]][model],
                "output_tile": [[24, 36], [32, 32]][model],
                "block": [[384, 1, 1], [320, 1, 1]][model],
                "grid": [
                    "ceil(source_width/32),ceil(source_height/48),1",
                    "ceil(source_width/48),ceil(source_height/48),1",
                ][model],
                "dynamic_shared_bytes": 0,
                "registers": rec["registers"],
                "elf_shared_bytes": elf_shared,
                "code_sha256": sha256(adapted),
                "changed_instruction_pcs": changed_pcs,
            })
        manifest["architectures"][str(sm)] = entry

    assets["manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return assets, driver_version


def check_destination(destination):
    require(destination.parent.is_dir(),
            f"output parent must be an existing directory: {destination.parent}")
    if os.path.lexists(destination):
        require(not destination.is_symlink() and destination.is_dir(),
                f"output path exists and is not a directory: {destination}")
        entries = list(destination.iterdir())
        if entries:
            looks_like_assets = (
                (destination / "manifest.json").is_file() or
                (destination / "weights00.bin").is_file()
            )
            require(looks_like_assets,
                    f"refusing to overwrite non-empty directory that does not look like DL-DSR assets: {destination}")


def publish_assets(files, destination):
    check_destination(destination)
    with tempfile.TemporaryDirectory(prefix=".extract-dldsr-", dir=destination.parent) as scratch:
        stage = Path(scratch) / "assets"
        stage.mkdir(mode=0o755)
        for name, data in files.items():
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())

        backup = Path(scratch) / "previous"
        had_previous = os.path.lexists(destination)
        if had_previous:
            destination.rename(backup)
        try:
            stage.rename(destination)
        except BaseException:
            if had_previous and backup.exists() and not os.path.lexists(destination):
                backup.rename(destination)
            raise


def default_output_dir():
    return Path(__file__).resolve().parent.parent / "dldsr-assets"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver", type=Path,
                        help="NVIDIA Windows driver installer (.exe), nvlddmkm.sys, or directory")
    parser.add_argument("output_directory", type=Path, nargs="?", default=default_output_dir(),
                        help="output directory (default: <repo>/dldsr-assets)")
    args = parser.parse_args(argv)
    destination = Path(os.path.abspath(args.output_directory))
    try:
        check_destination(destination)
        driver_bytes = load_driver_bytes(args.driver)
        assets, version = make_assets(driver_bytes)
        publish_assets(assets, destination)
    except (ExtractionError, OSError, KeyError, struct.error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, f"{parser.prog}: extraction interrupted\n")
    print(f"Extracted DL-DSR Vulkan assets (NVIDIA {version}) to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
