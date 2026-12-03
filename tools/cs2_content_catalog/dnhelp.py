"""dnfile helper: dump .NET metadata (types, fields, methods, enum constants) and method IL bodies.

Read-only helper for reverse engineering Cities: Skylines II managed assemblies.
"""
from __future__ import annotations

import os
import struct
import sys
from dataclasses import dataclass

import dnfile

#: 游戏托管程序集目录；由 CS2_GAME_DIR 覆盖（提取器的 --game-dir 会设置它）。
MANAGED = os.path.join(os.environ.get("CS2_GAME_DIR") or r"D:\User App\Steam\steamapps\common\Cities Skylines II",
                       "Cities2_Data", "Managed")

_cache: dict[str, dnfile.dnPE] = {}


def load(name: str) -> dnfile.dnPE:
    if name not in _cache:
        _cache[name] = dnfile.dnPE(f"{MANAGED}\\{name}")
    return _cache[name]


def type_fullname(t) -> str:
    ns = t.TypeNamespace or ""
    return f"{ns}.{t.TypeName}" if ns else t.TypeName


def find_type(pe: dnfile.dnPE, name: str):
    """name may be 'Ns.Type' or 'Type' (unique suffix match)."""
    for t in pe.net.mdtables.TypeDef.rows:
        if type_fullname(t) == name or t.TypeName == name:
            return t
    return None


def _as_bytes(v) -> bytes:
    """dnfile returns HeapItemBinary for blobs; coerce to bytes."""
    if isinstance(v, (bytes, bytearray)):
        return bytes(v)
    for attr in ("value", "__bytes__"):
        if hasattr(v, attr):
            try:
                r = getattr(v, attr)() if callable(getattr(v, attr)) else getattr(v, attr)
                if isinstance(r, (bytes, bytearray)):
                    return bytes(r)
            except Exception:
                pass
    try:
        return bytes(v)
    except Exception:
        return b""


def enum_values(pe: dnfile.dnPE, type_def):
    """Return {field_name(str): value} for enum members by scanning the Constant table."""
    out = {}
    idx_to_name = {f.row_index: str(f.row.Name) for f in type_def.FieldList}
    if not idx_to_name or pe.net.mdtables.Constant is None:
        return out
    sizes = {0x02: 1, 0x03: 2, 0x04: 1, 0x05: 1, 0x06: 2, 0x07: 2, 0x08: 4, 0x09: 4, 0x0A: 8, 0x0B: 8}
    for c in pe.net.mdtables.Constant.rows:
        p = c.Parent
        if p.table is None or p.table.name != "Field" or p.row_index not in idx_to_name:
            continue
        v = c.Value
        raw = v.value if hasattr(v, "value") else bytes(v)
        tcode = c.Type
        raw = bytes(raw)[:sizes.get(tcode, len(raw))]
        out[idx_to_name[p.row_index]] = int.from_bytes(raw, "little", signed=tcode in (0x04, 0x06, 0x08, 0x0A))
    return out


def fields(pe: dnfile.dnPE, type_def):
    out = []
    for f in type_def.FieldList:
        row = f.row
        if row is None:
            continue
        sig = _as_bytes(row.Signature)
        out.append((row.Name, sig, row.Flags))
    return out


def methods(pe: dnfile.dnPE, type_def):
    out = []
    for m in type_def.MethodList:
        row = m.row
        if row is None:
            continue
        out.append(row)
    return out


# ---------- signature decoding (minimal) ----------
def decode_field_sig(blob: bytes) -> str:
    """Decode a FIELD signature blob (0x06 FIELD, type...). Returns approximate type string."""
    if not blob:
        return "?"
    i = 0
    if blob[i] == 0x06:
        i += 1
    return decode_type(blob, i)[0]


def _read_compressed_uint(b: bytes, i: int):
    if b[i] & 0x80 == 0:
        return b[i], i + 1
    if b[i] & 0xC0 == 0x80:
        return ((b[i] & 0x3F) << 8) | b[i + 1], i + 2
    return ((b[i] & 0x1F) << 24) | (b[i + 1] << 16) | (b[i + 2] << 8) | b[i + 3], i + 4


ELEMENT_TYPES = {
    0x01: "void", 0x02: "bool", 0x03: "char", 0x04: "sbyte", 0x05: "byte", 0x06: "short",
    0x07: "ushort", 0x08: "int", 0x09: "uint", 0x0A: "long", 0x0B: "ulong", 0x0C: "float",
    0x0D: "double", 0x0E: "string", 0x16: "TypedReference", 0x18: "IntPtr", 0x19: "UIntPtr",
    0x1C: "object",
}


def decode_type(b: bytes, i: int, depth: int = 0):
    """Return (string, next_index). Limited but adequate for common signatures."""
    et = b[i]
    i += 1
    if et in ELEMENT_TYPES:
        return ELEMENT_TYPES[et], i
    if et in (0x11, 0x12):  # VALUETYPE / CLASS
        tok, i = _read_compressed_uint(b, i)
        return f"T:{tok:04x}", i  # TypeRef/TypeDef coded token; resolved by caller
    if et == 0x15:  # GenericTypeInstance
        base, i = decode_type(b, i)
        n, i = _read_compressed_uint(b, i)
        args = []
        for _ in range(n):
            a, i = decode_type(b, i, depth + 1)
            args.append(a)
        return f"{base}<{', '.join(args)}>", i
    if et == 0x13:  # VAR (generic type param)
        n, i = _read_compressed_uint(b, i)
        return f"!{n}", i
    if et == 0x1E:  # MVAR
        n, i = _read_compressed_uint(b, i)
        return f"!!{n}", i
    if et == 0x1D:  # SZARRAY
        t, i = decode_type(b, i)
        return f"{t}[]", i
    if et in (0x14, 0x1F):  # ARRAY (type, rank, sizes, lobounds)
        t, i = decode_type(b, i)
        rank, i = _read_compressed_uint(b, i)
        ns, i = _read_compressed_uint(b, i)
        for _ in range(ns):
            _, i = _read_compressed_uint(b, i)
        nl, i = _read_compressed_uint(b, i)
        for _ in range(nl):
            _, i = _read_compressed_uint(b, i)
        return f"{t}[rank={rank}]", i
    if et == 0x1B:  # FNPTR
        return "fnptr", i
    if et == 0x1F:  # CMOD_REQD
        tok, i = _read_compressed_uint(b, i)
        t, i = decode_type(b, i)
        return t, i
    if et == 0x20:  # CMOD_OPT
        tok, i = _read_compressed_uint(b, i)
        t, i = decode_type(b, i)
        return t, i
    return f"et:0x{et:02x}", i


def resolve_typeref(pe: dnfile.dnPE, tok: int) -> str:
    """Resolve a TypeDefOrRef coded token (from sig decoding) to a name.
    ECMA-335: tag bits 0=TypeDef, 1=TypeRef, 2=TypeSpec."""
    tag = tok & 0x03
    idx = tok >> 2
    try:
        if tag == 0:
            r = pe.net.mdtables.TypeDef.rows[idx - 1]
            return type_fullname(r)
        if tag == 1:
            r = pe.net.mdtables.TypeRef.rows[idx - 1]
            return f"{r.TypeNamespace}.{r.TypeName}" if r.TypeNamespace else r.TypeName
        if tag == 2:
            r = pe.net.mdtables.TypeSpec.rows[idx - 1]
            return "TypeSpec:" + _as_bytes(r.Signature).hex()
    except Exception:
        return f"tok:{tok:04x}"
    return f"tok:{tok:04x}"


def field_type_name(pe: dnfile.dnPE, blob: bytes, _depth: int = 0) -> str:
    """Decode a field signature with TypeRef resolution (handles generic instances)."""
    if not blob:
        return "?"
    try:
        i = 1 if blob and blob[0] == 0x06 else 0
        # custom modifiers may precede
        while blob[i] in (0x1F, 0x20):
            _, i = _read_compressed_uint(blob, i + 1)
        et = blob[i]
        i += 1
        if et in (0x11, 0x12):
            tok, i = _read_compressed_uint(blob, i)
            return resolve_typeref(pe, tok)
        if et == 0x1D:
            return field_type_name(pe, b"\x06" + blob[i:], _depth + 1) + "[]"
        if et == 0x15:
            tok, i = _read_compressed_uint(blob, i)
            base = resolve_typeref(pe, tok)
            n, i = _read_compressed_uint(blob, i)
            args = []
            for _ in range(n):
                # find the end of this nested type by decoding with the pure decoder
                _, j2 = decode_type(blob, i)
                args.append(field_type_name(pe, b"\x06" + blob[i:j2], _depth + 1))
                i = j2
            return f"{base}<{', '.join(args)}>"
        if et in ELEMENT_TYPES:
            return ELEMENT_TYPES[et]
        if et == 0x13:
            n, _ = _read_compressed_uint(blob, i)
            return f"!{n}"
        if et == 0x1E:
            n, _ = _read_compressed_uint(blob, i)
            return f"!!{n}"
        return f"et:0x{et:02x}"
    except Exception as e:
        return f"ERR:{e}"


# ---------- method body / IL ----------
@dataclass
class MethodBody:
    rva: int
    max_stack: int
    local_tok: int
    code: bytes


def rva_to_offset(pe: dnfile.dnPE, rva: int) -> int:
    for s in pe.sections:
        va = s.VirtualAddress
        size = s.Misc_VirtualSize
        if va <= rva < va + size:
            return s.PointerToRawData + (rva - va)
    raise ValueError(f"rva {rva:#x} not mapped")


def method_body(pe: dnfile.dnPE, mdef) -> MethodBody | None:
    rva = mdef.Rva
    if rva == 0:
        return None
    off = rva_to_offset(pe, rva)
    data = pe.__data__
    b0 = data[off]
    if (b0 & 0x03) == 0x02:  # tiny
        size = b0 >> 2
        code = bytes(data[off + 1: off + 1 + size])
        return MethodBody(rva, 8, 0, code)
    if (b0 & 0x03) == 0x03:  # fat
        flags_size = struct.unpack_from("<H", data, off)[0]
        hdr_size = (flags_size >> 12) * 4
        max_stack = struct.unpack_from("<H", data, off + 2)[0]
        code_size = struct.unpack_from("<I", data, off + 4)[0]
        local_tok = struct.unpack_from("<I", data, off + 8)[0]
        code = bytes(data[off + hdr_size: off + hdr_size + code_size])
        return MethodBody(rva, max_stack, local_tok, code)
    return None


# Minimal IL opcode table (one-byte opcodes we care about)
OP1 = {
    0x00: ("nop", 0), 0x01: ("break", 0),
    0x02: ("ldarg.0", 0), 0x03: ("ldarg.1", 0), 0x04: ("ldarg.2", 0), 0x05: ("ldarg.3", 0),
    0x06: ("ldloc.0", 0), 0x07: ("ldloc.1", 0), 0x08: ("ldloc.2", 0), 0x09: ("ldloc.3", 0),
    0x0A: ("stloc.0", 0), 0x0B: ("stloc.1", 0), 0x0C: ("stloc.2", 0), 0x0D: ("stloc.3", 0),
    0x0E: ("ldarg.s", 1), 0x0F: ("ldarga.s", 1), 0x10: ("starg.s", 1),
    0x11: ("ldloc.s", 1), 0x12: ("ldloca.s", 1), 0x13: ("stloc.s", 1), 0x14: ("ldnull", 0),
    0x15: ("ldc.i4.m1", 0), 0x16: ("ldc.i4.0", 0), 0x17: ("ldc.i4.1", 0), 0x18: ("ldc.i4.2", 0),
    0x19: ("ldc.i4.3", 0), 0x1A: ("ldc.i4.4", 0), 0x1B: ("ldc.i4.5", 0), 0x1C: ("ldc.i4.6", 0),
    0x1D: ("ldc.i4.7", 0), 0x1E: ("ldc.i4.8", 0), 0x1F: ("ldc.i4.s", 1), 0x20: ("ldc.i4", 4),
    0x21: ("ldc.i8", 8), 0x22: ("ldc.r4", 4), 0x23: ("ldc.r8", 8),
    0x25: ("dup", 0), 0x26: ("pop", 0), 0x27: ("jmp", 4), 0x28: ("call", 4), 0x29: ("calli", 4),
    0x2A: ("ret", 0), 0x2B: ("br.s", 1), 0x2C: ("brfalse.s", 1), 0x2D: ("brtrue.s", 1),
    0x2E: ("beq.s", 1), 0x2F: ("bge.s", 1), 0x30: ("bgt.s", 1), 0x31: ("ble.s", 1), 0x32: ("blt.s", 1),
    0x33: ("bne.un.s", 1), 0x34: ("bge.un.s", 1), 0x35: ("bgt.un.s", 1), 0x36: ("ble.un.s", 1),
    0x37: ("blt.un.s", 1), 0x38: ("br", 4), 0x39: ("brfalse", 4), 0x3A: ("brtrue", 4),
    0x3B: ("beq", 4), 0x3C: ("bge", 4), 0x3D: ("bgt", 4), 0x3E: ("ble", 4), 0x3F: ("blt", 4),
    0x40: ("bne.un", 4), 0x41: ("bge.un", 4), 0x42: ("bgt.un", 4), 0x43: ("ble.un", 4), 0x44: ("blt.un", 4),
    0x45: ("switch", -1),
    0x46: ("ldind.i1", 0), 0x47: ("ldind.u1", 0), 0x48: ("ldind.i2", 0), 0x49: ("ldind.u2", 0),
    0x4A: ("ldind.i4", 0), 0x4B: ("ldind.u4", 0), 0x4C: ("ldind.i8", 0), 0x4D: ("ldind.i", 0),
    0x4E: ("ldind.r4", 0), 0x4F: ("ldindind.r8", 0), 0x50: ("ldind.ref", 0),
    0x51: ("stind.ref", 0), 0x52: ("stind.i1", 0), 0x53: ("stind.i2", 0), 0x54: ("stind.i4", 0),
    0x55: ("stind.i8", 0), 0x56: ("stind.r4", 0), 0x57: ("stind.r8", 0),
    0x58: ("add", 0), 0x59: ("sub", 0), 0x5A: ("mul", 0), 0x5B: ("div", 0), 0x5C: ("div.un", 0),
    0x5D: ("rem", 0), 0x5E: ("rem.un", 0), 0x5F: ("and", 0), 0x60: ("or", 0), 0x61: ("xor", 0),
    0x62: ("shl", 0), 0x63: ("shr", 0), 0x64: ("shr.un", 0), 0x65: ("neg", 0), 0x66: ("not", 0),
    0x67: ("conv.i1", 0), 0x68: ("conv.i2", 0), 0x69: ("conv.i4", 0), 0x6A: ("conv.i8", 0),
    0x6B: ("conv.r4", 0), 0x6C: ("conv.r8", 0), 0x6D: ("conv.u4", 0), 0x6E: ("conv.u8", 0),
    0x6F: ("callvirt", 4), 0x70: ("cpobj", 4), 0x71: ("ldobj", 4), 0x72: ("ldstr", 4),
    0x73: ("newobj", 4), 0x74: ("castclass", 4), 0x75: ("isinst", 4), 0x76: ("conv.r.un", 0),
    0x79: ("unbox", 4), 0x7A: ("throw", 0), 0x7B: ("ldfld", 4), 0x7C: ("ldflda", 4),
    0x7D: ("stfld", 4), 0x7E: ("ldsfld", 4), 0x7F: ("ldsflda", 4), 0x80: ("stsfld", 4),
    0x81: ("stobj", 4), 0x82: ("conv.ovf.i1.un", 0), 0x8C: ("box", 4), 0x8D: ("newarr", 4),
    0x8E: ("ldlen", 0), 0x8F: ("ldelema", 4), 0x90: ("ldelem.i1", 0), 0x91: ("ldelem.u1", 0),
    0x92: ("ldelem.i2", 0), 0x93: ("ldelem.u2", 0), 0x94: ("ldelem.i4", 0), 0x95: ("ldelem.u4", 0),
    0x96: ("ldelem.i8", 0), 0x97: ("ldelem.i", 0), 0x98: ("ldelem.r4", 0), 0x99: ("ldelem.r8", 0),
    0x9A: ("ldelem.ref", 0), 0x9B: ("stelem.i", 0), 0x9C: ("stelem.i1", 0), 0x9D: ("stelem.i2", 0),
    0x9E: ("stelem.i4", 0), 0x9F: ("stelem.i8", 0), 0xA0: ("stelem.r4", 0), 0xA1: ("stelem.r8", 0),
    0xA2: ("stelem.ref", 0), 0xA3: ("ldelem", 4), 0xA4: ("stelem", 4), 0xA5: ("unbox.any", 4),
    0xB3: ("conv.ovf.i1", 0), 0xB4: ("conv.ovf.u1", 0), 0xB5: ("conv.ovf.i2", 0), 0xB6: ("conv.ovf.u2", 0),
    0xB7: ("conv.ovf.i4", 0), 0xB8: ("conv.ovf.u4", 0), 0xB9: ("conv.ovf.i8", 0), 0xBA: ("conv.ovf.u8", 0),
    0xC2: ("refanyval", 4), 0xC3: ("ckfinite", 0), 0xC6: ("mkrefany", 4), 0xD0: ("ldtoken", 4),
    0xD1: ("conv.u2", 0), 0xD2: ("conv.u1", 0), 0xD3: ("conv.i", 0), 0xD4: ("conv.ovf.i", 0),
    0xD5: ("conv.ovf.u", 0), 0xD6: ("add.ovf", 0), 0xD7: ("add.ovf.un", 0), 0xD8: ("mul.ovf", 0),
    0xD9: ("mul.ovf.un", 0), 0xDA: ("sub.ovf", 0), 0xDB: ("sub.ovf.un", 0), 0xDC: ("endfinally", 0),
    0xDD: ("leave", 4), 0xDE: ("leave.s", 1), 0xDF: ("stind.i", 0), 0xE0: ("conv.u", 0),
}
OP2 = {
    0x00: ("arglist", 0), 0x01: ("ceq", 0), 0x02: ("cgt", 0), 0x03: ("cgt.un", 0), 0x04: ("clt", 0),
    0x05: ("clt.un", 0), 0x06: ("ldftn", 4), 0x07: ("ldvirtftn", 4), 0x09: ("ldarg", 2),
    0x0A: ("ldarga", 2), 0x0B: ("starg", 2), 0x0C: ("ldloc", 2), 0x0D: ("ldloca", 2), 0x0E: ("stloc", 2),
    0x0F: ("localloc", 0), 0x11: ("endfilter", 0), 0x12: ("unaligned.", 1), 0x13: ("volatile.", 0),
    0x14: ("tail.", 0), 0x15: ("initobj", 4), 0x16: ("constrained.", 4), 0x17: ("cpblk", 0),
    0x18: ("initblk", 0), 0x1A: ("rethrow", 0), 0x1C: ("sizeof", 4), 0x1D: ("refanytype", 0),
    0x1E: ("readonly.", 0),
}


def token_name(pe: dnfile.dnPE, tok: int) -> str:
    table = tok >> 24
    idx = tok & 0xFFFFFF
    md = pe.net.mdtables
    try:
        if table == 0x0A:  # MemberRef
            r = md.MemberRef.rows[idx - 1]
            cls = r.Class
            cname = "?"
            try:
                cr = cls.row
                if cr is not None:
                    if hasattr(cr, "TypeName"):
                        cname = f"{cr.TypeNamespace}.{cr.TypeName}" if cr.TypeNamespace else cr.TypeName
                    else:
                        # TypeSpec: decode blob
                        cname = "spec"
            except Exception:
                pass
            return f"{cname}::{r.Name}"
        if table == 0x06:  # MethodDef
            r = md.MethodDef.rows[idx - 1]
            # find owning type
            owner = "?"
            for t in md.TypeDef.rows:
                lst = list(t.MethodList)
                if any(m.row_index == idx for m in lst):
                    owner = type_fullname(t)
                    break
            return f"{owner}::{r.Name}"
        if table == 0x04:  # Field
            r = md.Field.rows[idx - 1]
            owner = "?"
            for t in md.TypeDef.rows:
                if any(f.row_index == idx for f in t.FieldList):
                    owner = type_fullname(t)
                    break
            return f"{owner}::{r.Name}"
        if table == 0x01:
            r = md.TypeRef.rows[idx - 1]
            return f"{r.TypeNamespace}.{r.TypeName}" if r.TypeNamespace else r.TypeName
        if table == 0x02:
            return type_fullname(md.TypeDef.rows[idx - 1])
        if table == 0x1B:  # TypeSpec
            return "TypeSpec"
        if table == 0x11:  # StandAloneSig
            return "sig"
        if table == 0x70:
            return f"US[{idx:#x}]"
    except Exception as e:
        return f"tok:{tok:08x}({e})"
    return f"tok:{tok:08x}"


def user_string(pe: dnfile.dnPE, tok: int) -> str:
    idx = tok & 0xFFFFFF
    try:
        us = pe.net.user_strings.get(idx)
        if us is None:
            return ""
        v = us.value
        return v if isinstance(v, str) else str(v)
    except Exception:
        return ""


def disasm(pe: dnfile.dnPE, code: bytes) -> list[tuple[int, str]]:
    out = []
    i = 0
    n = len(code)
    while i < n:
        off = i
        b = code[i]
        i += 1
        if b == 0xFE:
            b2 = code[i]
            i += 1
            name, sz = OP2.get(b2, (f"unk.fe.{b2:02x}", 0))
        else:
            name, sz = OP1.get(b, (f"unk.{b:02x}", 0))
        arg = ""
        if name == "switch":
            cnt = struct.unpack_from("<I", code, i)[0]
            i += 4
            tg = []
            base = i + 4 * cnt
            for k in range(cnt):
                rel = struct.unpack_from("<i", code, i)[0]
                i += 4
                tg.append(base + rel)
            arg = "\n" + "\n".join(f"      [{k:2d}] -> IL_{t:04x}" for k, t in enumerate(tg))
        elif sz == 1:
            v = code[i]
            i += 1
            if name.endswith(".s") and name not in ("ldarg.s", "ldarga.s", "starg.s", "ldloc.s", "ldloca.s", "stloc.s", "ldc.i4.s", "leave.s"):
                arg = f"-> IL_{i + (v - 256 if v > 127 else v):04x}"
            elif name == "ldc.i4.s":
                arg = str(v - 256 if v > 127 else v)
            else:
                arg = str(v)
        elif sz == 2:
            v = struct.unpack_from("<H", code, i)[0]
            i += 2
            arg = str(v)
        elif sz == 4:
            v = struct.unpack_from("<i", code, i)[0]
            i += 4
            if name in ("br", "brfalse", "brtrue", "beq", "bge", "bgt", "ble", "blt", "bne.un", "bge.un", "bgt.un", "ble.un", "blt.un", "leave"):
                arg = f"-> IL_{i + v:04x}"
            elif name == "ldstr":
                arg = repr(user_string(pe, v & 0xFFFFFF))
            elif name in ("call", "callvirt", "newobj", "ldfld", "ldflda", "stfld", "ldsfld", "ldsflda", "stsfld", "ldtoken", "newarr", "ldelema", "initobj", "box", "unbox.any", "castclass", "isinst", "ldftn", "constrained.", "sizeof", "ldelem", "stelem", "unbox", "cpobj", "ldobj", "stobj", "jmp"):
                arg = token_name(pe, v & 0xFFFFFFFF)
            elif name in ("ldc.i4",):
                arg = str(v)
            else:
                arg = f"{v & 0xFFFFFFFF:08x}"
        elif sz == 8:
            v = struct.unpack_from("<q", code, i)[0]
            i += 8
            arg = str(v)
        out.append((off, f"{name} {arg}".rstrip()))
    return out


def disasm_method(pe: dnfile.dnPE, type_name: str, method_name: str, max_ins: int = 400) -> str:
    t = find_type(pe, type_name)
    if t is None:
        return f"type {type_name} not found"
    for m in methods(pe, t):
        if m.Name == method_name:
            body = method_body(pe, m)
            if body is None:
                return f"{type_name}::{method_name} (no body)"
            ins = disasm(pe, body.code)
            lines = [f"// {type_name}::{method_name} rva={body.rva:#x} maxstack={body.max_stack} il_len={len(body.code)}"]
            for off, s in ins[:max_ins]:
                lines.append(f"IL_{off:04x}: {s}")
            if len(ins) > max_ins:
                lines.append(f"... ({len(ins) - max_ins} more)")
            return "\n".join(lines)
    return f"method {method_name} not found in {type_name}"


if __name__ == "__main__":
    dll = sys.argv[1]
    pe = load(dll)
    if len(sys.argv) == 2:
        for t in pe.net.mdtables.TypeDef.rows:
            print(type_fullname(t))
    elif sys.argv[2] == "type":
        for t in pe.net.mdtables.TypeDef.rows:
            if type_fullname(t) == sys.argv[3] or t.TypeName == sys.argv[3]:
                print("TYPE", type_fullname(t))
                print(" Fields:")
                for name, sig, flags in fields(pe, t):
                    print(f"   {field_type_name(pe, sig)} {name}")
                print(" Methods:")
                for m in methods(pe, t):
                    print(f"   {m.Name}")
                ev = enum_values(pe, t)
                if ev:
                    print(" Enum values:")
                    for k, v in ev.items():
                        print(f"   {k} = {v} (0x{v & 0xff:02x})")
    elif sys.argv[2] == "il":
        print(disasm_method(pe, sys.argv[3], sys.argv[4], int(sys.argv[5]) if len(sys.argv) > 5 else 400))
