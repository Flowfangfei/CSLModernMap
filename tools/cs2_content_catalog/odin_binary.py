"""Pure-Python reader for the Colossal.IO variant of the OdinSerializer binary format.

Format was reverse engineered from Colossal.OdinSerializer.dll (Game dir, Cities: Skylines II 1.6.4f1)
by disassembling BinaryDataWriter / BinaryDataReader IL (see dnhelp.py and il/*.il).

Stream grammar (all integers little-endian):

    stream        := entry* EndOfStream(49)
    entry         := u8 BinaryEntryType
                     [ name (only for the "Named*" variants, see NAME_SET) ]
                     payload
    name          := string_value
    string_value  := u8 flag (1 = UTF-16LE, 0 = 8-bit Latin-1)
                     i32 char_length
                     byte[char_length * (2 if flag else 1)]
    StartOfReferenceNode (1/2) := type_entry, i32 reference_id
    StartOfStructNode     (3/4) := type_entry
    type_entry    := u8 47 TypeName  -> i32 type_id, string_value
                   | u8 48 TypeID    -> i32 type_id
                   | u8 46 UnnamedNull
    EndOfNode (5) / EndOfArray (7) / Null (45/46) := (empty)
    StartOfArray (6)   := i64 length   (BinaryDataReader.EnterArray reads UNSAFE_Read_8_Int64)
    PrimitiveArray (8) := i32 count, i32 element_size, byte[count * element_size]
    InternalReference (9/10)          := i32 id
    ExternalReferenceByIndex (11/12)  := i32 index
    ExternalReferenceByGuid (13/14)   := 16 bytes
    ExternalReferenceByString (50/51) := string_value
    SByte 15/16 -> i8 ; Byte 17/18 -> u8 ; Short 19/20 -> i16 ; UShort 21/22 -> u16
    Int 23/24 -> i32 ; UInt 25/26 -> u32 ; Long 27/28 -> i64 ; ULong 29/30 -> u64
    Float 31/32 -> f32 ; Double 33/34 -> f64 ; Decimal 35/36 -> 16 bytes ; Char 37/38 -> u16
    String 39/40 -> string_value ; Guid 41/42 -> 16 bytes ; Boolean 43/44 -> u8

The binary entry type numbering (Colossal fork) was read from the Constant table of the DLL:
  Invalid=0, NamedStartOfReferenceNode=1, UnnamedStartOfReferenceNode=2, NamedStartOfStructNode=3,
  UnnamedStartOfStructNode=4, EndOfNode=5, StartOfArray=6, EndOfArray=7, PrimitiveArray=8,
  NamedInternalReference=9, UnnamedInternalReference=10, NamedExternalReferenceByIndex=11,
  UnnamedExternalReferenceByIndex=12, NamedExternalReferenceByGuid=13, UnnamedExternalReferenceByGuid=14,
  NamedSByte=15, UnnamedSByte=16, NamedByte=17, UnnamedByte=18, NamedShort=19, UnnamedShort=20,
  NamedUShort=21, UnnamedUShort=22, NamedInt=23, UnnamedInt=24, NamedUInt=25, UnnamedUInt=26,
  NamedLong=27, UnnamedLong=28, NamedULong=29, UnnamedULong=30, NamedFloat=31, UnnamedFloat=32,
  NamedDouble=33, UnnamedDouble=34, NamedDecimal=35, UnnamedDecimal=36, NamedChar=37, UnnamedChar=38,
  NamedString=39, UnnamedString=40, NamedGuid=41, UnnamedGuid=42, NamedBoolean=43, UnnamedBoolean=44,
  NamedNull=45, UnnamedNull=46, TypeName=47, TypeID=48, EndOfStream=49,
  NamedExternalReferenceByString=50, UnnamedExternalReferenceByString=51
"""
from __future__ import annotations

import struct
import uuid
from dataclasses import dataclass, field
from typing import Any

# --- BinaryEntryType constants (verified from DLL) ---
Invalid = 0
NamedStartOfReferenceNode = 1
UnnamedStartOfReferenceNode = 2
NamedStartOfStructNode = 3
UnnamedStartOfStructNode = 4
EndOfNode = 5
StartOfArray = 6
EndOfArray = 7
PrimitiveArray = 8
NamedInternalReference = 9
UnnamedInternalReference = 10
NamedExternalReferenceByIndex = 11
UnnamedExternalReferenceByIndex = 12
NamedExternalReferenceByGuid = 13
UnnamedExternalReferenceByGuid = 14
NamedSByte = 15
UnnamedSByte = 16
NamedByte = 17
UnnamedByte = 18
NamedShort = 19
UnnamedShort = 20
NamedUShort = 21
UnnamedUShort = 22
NamedInt = 23
UnnamedInt = 24
NamedUInt = 25
UnnamedUInt = 26
NamedLong = 27
UnnamedLong = 28
NamedULong = 29
UnnamedULong = 30
NamedFloat = 31
UnnamedFloat = 32
NamedDouble = 33
UnnamedDouble = 34
NamedDecimal = 35
UnnamedDecimal = 36
NamedChar = 37
UnnamedChar = 38
NamedString = 39
UnnamedString = 40
NamedGuid = 41
UnnamedGuid = 42
NamedBoolean = 43
UnnamedBoolean = 44
NamedNull = 45
UnnamedNull = 46
TypeName = 47
TypeID = 48
EndOfStream = 49
NamedExternalReferenceByString = 50
UnnamedExternalReferenceByString = 51

NAMES = {
    0: "Invalid", 1: "NamedStartOfReferenceNode", 2: "UnnamedStartOfReferenceNode",
    3: "NamedStartOfStructNode", 4: "UnnamedStartOfStructNode", 5: "EndOfNode", 6: "StartOfArray",
    7: "EndOfArray", 8: "PrimitiveArray", 9: "NamedInternalReference", 10: "UnnamedInternalReference",
    11: "NamedExternalReferenceByIndex", 12: "UnnamedExternalReferenceByIndex",
    13: "NamedExternalReferenceByGuid", 14: "UnnamedExternalReferenceByGuid",
    15: "NamedSByte", 16: "UnnamedSByte", 17: "NamedByte", 18: "UnnamedByte", 19: "NamedShort",
    20: "UnnamedShort", 21: "NamedUShort", 22: "UnnamedUShort", 23: "NamedInt", 24: "UnnamedInt",
    25: "NamedUInt", 26: "UnnamedUInt", 27: "NamedLong", 28: "UnnamedLong", 29: "NamedULong",
    30: "UnnamedULong", 31: "NamedFloat", 32: "UnnamedFloat", 33: "NamedDouble", 34: "UnnamedDouble",
    35: "NamedDecimal", 36: "UnnamedDecimal", 37: "NamedChar", 38: "UnnamedChar", 39: "NamedString",
    40: "UnnamedString", 41: "NamedGuid", 42: "UnnamedGuid", 43: "NamedBoolean", 44: "UnnamedBoolean",
    45: "NamedNull", 46: "UnnamedNull", 47: "TypeName", 48: "TypeID", 49: "EndOfStream",
    50: "NamedExternalReferenceByString", 51: "UnnamedExternalReferenceByString",
}
NAMED = {1, 3, 9, 11, 13, 15, 17, 19, 21, 23, 25, 27, 29, 31, 33, 35, 37, 39, 41, 43, 45, 50}
# unnamed counterpart of each named entry type
UNNAMED_OF = {1: 2, 3: 4, 9: 10, 11: 12, 13: 14, 15: 16, 17: 18, 19: 20, 21: 22, 23: 24, 25: 26,
              27: 28, 29: 30, 31: 32, 33: 34, 35: 36, 37: 38, 39: 40, 41: 42, 43: 44, 45: 46, 50: 51}

# primitive payload: (struct fmt, size) keyed by the "unnamed" value of each pair
_PRIM = {
    UnnamedSByte: ("b", 1), UnnamedByte: ("B", 1), UnnamedShort: ("h", 2), UnnamedUShort: ("H", 2),
    UnnamedInt: ("i", 4), UnnamedUInt: ("I", 4), UnnamedLong: ("q", 8), UnnamedULong: ("Q", 8),
    UnnamedFloat: ("f", 4), UnnamedDouble: ("d", 8), UnnamedDecimal: ("16s", 16), UnnamedChar: ("H", 2),
    UnnamedGuid: ("16s", 16), UnnamedBoolean: ("B", 1),
}


class OdinFormatError(Exception):
    pass


@dataclass
class Node:
    """A deserialized node. kind: 'object' | 'array' | 'primitive_array' | 'ref'"""
    kind: str
    type_name: str | None = None
    type_id: int | None = None
    ref_id: int | None = None
    members: dict[str, Any] = field(default_factory=dict)
    items: list[Any] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)  # extra info e.g. primitive array elem size


@dataclass
class ExternalRef:
    kind: str  # 'index' | 'guid' | 'string'
    value: Any


@dataclass
class InternalRef:
    id: int


@dataclass
class PrimitiveArrayValue:
    elem_size: int
    raw: bytes

    def decode(self, fmt: str | None = None):
        """Decode with an explicit element format char (e.g. 'f', 'i', 'B'); default is heuristic."""
        if fmt is None:
            fmt = {1: "B", 2: "H", 4: "i", 8: "q", 16: "16s"}.get(self.elem_size, "B")
        n = len(self.raw) // self.elem_size if self.elem_size else 0
        if fmt == "16s":
            return list(struct.unpack(f"<{n}16s", self.raw))
        return list(struct.unpack(f"<{n}{fmt}", self.raw))


class OdinReader:
    def __init__(self, data: bytes | bytearray | memoryview):
        self.d = memoryview(data)
        self.pos = 0
        self.types: dict[int, str | None] = {}
        self.string_count = 0
        self.wide_strings = 0
        self.entry_counts: dict[int, int] = {}
        self.raw_tail = b""

    # ---- low level ----
    def _need(self, n: int) -> bool:
        return self.pos + n <= len(self.d)

    def u8(self) -> int:
        v = self.d[self.pos]
        self.pos += 1
        return v

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.d, self.pos)[0]
        self.pos += 4
        return v

    def i64(self) -> int:
        v = struct.unpack_from("<q", self.d, self.pos)[0]
        self.pos += 8
        return v

    def raw(self, n: int) -> bytes:
        v = bytes(self.d[self.pos:self.pos + n])
        self.pos += n
        return v

    def read_string_value(self) -> str | None:
        if not self._need(1):
            return None
        flag = self.u8()
        length = self.i32()
        self.string_count += 1
        if flag:
            self.wide_strings += 1
            b = self.raw(length * 2)
            return b.decode("utf-16-le", errors="replace")
        b = self.raw(length)
        return b.decode("latin-1")

    def read_type_entry(self) -> str | None:
        et = self.u8()
        if et == TypeID:
            tid = self.i32()
            return self.types.get(tid)
        if et == TypeName:
            tid = self.i32()
            name = self.read_string_value()
            self.types[tid] = name
            return name
        if et == UnnamedNull:
            return None
        raise OdinFormatError(f"expected TypeName/TypeID/UnnamedNull at {self.pos - 1:#x}, got {et} ({NAMES.get(et)})")

    # ---- entries ----
    def read_entry(self, keep_raw: bool = False) -> tuple[str | None, Any]:
        """Read one entry, returning (name or None, value). Descends into nodes/arrays."""
        if not self._need(1):
            return None, None
        et = self.u8()
        self.entry_counts[et] = self.entry_counts.get(et, 0) + 1
        name = None
        if et in NAMED:
            name = self.read_string_value()
        unnamed = UNNAMED_OF.get(et, et)
        if unnamed in (UnnamedStartOfReferenceNode, UnnamedStartOfStructNode):
            tname = self.read_type_entry()
            ref_id = None
            if unnamed == UnnamedStartOfReferenceNode:
                ref_id = self.i32()
            node = Node(kind="ref" if ref_id is not None else "object", type_name=tname, ref_id=ref_id)
            # members until EndOfNode
            while True:
                if not self._need(1):
                    raise OdinFormatError(f"unexpected EOF inside node {tname!r} at {self.pos:#x}")
                if self.d[self.pos] == EndOfNode:
                    self.pos += 1
                    self.entry_counts[EndOfNode] = self.entry_counts.get(EndOfNode, 0) + 1
                    break
                if self.d[self.pos] == EndOfStream:
                    raise OdinFormatError(f"EndOfStream inside node {tname!r} at {self.pos:#x}")
                mname, mval = self.read_entry(keep_raw)
                if mname is None:
                    # unnamed member inside an object: store positionally
                    mname = f"$unnamed_{len(node.members)}"
                node.members[mname] = mval
            return name, node
        if unnamed == EndOfNode:
            return name, EndOfNode
        if unnamed == StartOfArray:
            n = self.i64()  # EnterArray reads an Int64 length (verified in IL)
            arr = Node(kind="array", type_name=f"array[{n}]")
            for i in range(n):
                if not self._need(1):
                    raise OdinFormatError(f"unexpected EOF inside array at element {i}/{n} pos {self.pos:#x}")
                if self.d[self.pos] == EndOfStream:
                    raise OdinFormatError(f"EndOfStream inside array at element {i}/{n} pos {self.pos:#x}")
                ename, ev = self.read_entry(keep_raw)
                arr.items.append(ev)
            # consume EndOfArray
            if self._need(1) and self.d[self.pos] == EndOfArray:
                self.pos += 1
                self.entry_counts[EndOfArray] = self.entry_counts.get(EndOfArray, 0) + 1
            return name, arr
        if unnamed == PrimitiveArray:
            count = self.i32()
            esz = self.i32()
            raw = self.raw(count * esz)
            return name, PrimitiveArrayValue(esz, raw)
        if unnamed in (UnnamedInternalReference,):
            return name, InternalRef(self.i32())
        if unnamed in (UnnamedExternalReferenceByIndex,):
            return name, ExternalRef("index", self.i32())
        if unnamed in (UnnamedExternalReferenceByGuid,):
            return name, ExternalRef("guid", str(uuid.UUID(bytes_le=self.raw(16))))
        if unnamed in (UnnamedExternalReferenceByString,):
            return name, ExternalRef("string", self.read_string_value())
        if unnamed in (UnnamedNull,):
            return name, None
        if unnamed in (UnnamedString,):
            return name, self.read_string_value()
        if unnamed in (EndOfStream,):
            return name, EndOfStream
        if unnamed in _PRIM:
            fmt, sz = _PRIM[unnamed]
            v = struct.unpack_from("<" + fmt, self.d, self.pos)[0]
            self.pos += sz
            if fmt == "16s":
                v = bytes(v)
                if unnamed == UnnamedGuid:
                    v = str(uuid.UUID(bytes_le=v))
            return name, v
        raise OdinFormatError(f"unknown entry type {et} at {self.pos - 1:#x}")

    def read_all(self) -> Node | None:
        name, root = self.read_entry()
        if root is EndOfStream or root is None:
            return None
        # optionally consume trailing EndOfStream
        if self._need(1) and self.d[self.pos] == EndOfStream:
            self.pos += 1
        self.raw_tail = bytes(self.d[self.pos:])
        return root


def to_plain(v: Any) -> Any:
    """Convert Node/PrimitiveArray/ExternalRef/InternalRef into plain JSON-able structures."""
    if isinstance(v, Node):
        if v.kind == "array":
            return [to_plain(x) for x in v.items]
        return {k: to_plain(x) for k, x in v.members.items()}
    if isinstance(v, PrimitiveArrayValue):
        return {"__primitive_array__": v.elem_size, "count": len(v.raw) // v.elem_size if v.elem_size else 0,
                "values": v.decode()}
    if isinstance(v, ExternalRef):
        return {"__external_ref__": v.kind, "value": v.value}
    if isinstance(v, InternalRef):
        return {"__internal_ref__": v.id}
    if isinstance(v, bytes):
        return v.hex()
    return v


def loads(data: bytes | bytearray | memoryview) -> Node | None:
    r = OdinReader(data)
    return r.read_all()


def is_odin_binary(data: bytes | bytearray | memoryview) -> bool:
    """Heuristic: first byte is a StartOf*Node entry type and the type entry parses."""
    try:
        if len(data) < 10:
            return False
        r = OdinReader(data)
        et = r.u8()
        if et in NAMED:
            if r.read_string_value() is None:
                return False
            unnamed = UNNAMED_OF[et]
        else:
            unnamed = et
        if unnamed not in (UnnamedStartOfReferenceNode, UnnamedStartOfStructNode):
            return False
        t = r.read_type_entry()
        return t is None or isinstance(t, str)
    except Exception:
        return False

