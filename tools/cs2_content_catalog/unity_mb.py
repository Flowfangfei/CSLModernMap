"""Metadata-driven parser for Unity-serialized MonoBehaviour / ScriptableObject bodies.

The game's resources.assets carries no TypeTree, so field layouts are reconstructed from the managed
assemblies with dnfile (ECMA-335 metadata) and applied with Unity's serialization rules:

  * header: m_GameObject PPtr(12) | m_Enabled u8 + align4 | m_Script PPtr(12) | m_Name string + align4
  * fields in declaration order, base class fields first
  * only public instance fields, or private/protected fields with [SerializeField]; static/const/[NonSerialized] skipped
  * bool: 1 byte + align 4 ; string: i32 len + utf8 + NUL + align 4
  * PPtr (any UnityEngine.Object derived type incl. ScriptableObject/MonoBehaviour): i32 fileID + i64 pathID
  * arrays and List<T>: i32 count + elements (+ align 4 if element size is not a multiple of 4)
  * enums by underlying type; nested structs/classes inline (recursively)
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import dnfile

import dnhelp

MANAGED = dnhelp.MANAGED

# Assemblies searched in order when resolving a type by full name
PRIMARY_DLLS = [
    "Game.dll", "Colossal.Core.dll", "Colossal.Mathematics.dll", "Unity.Mathematics.dll",
    "Colossal.IO.AssetDatabase.dll", "UnityEngine.CoreModule.dll", "Colossal.Localization.dll",
    "Unity.Mathematics.Extensions.dll", "Game.UI.dll", "Colossal.UI",
]
ALL_DLLS: list[str] | None = None


@dataclass
class Field:
    name: str
    type: "TypeDesc"


# ---- type descriptors ----
@dataclass
class Prim:
    fmt: str  # struct format char
    size: int


@dataclass
class Bool:
    pass


@dataclass
class Str:
    pass


@dataclass
class Enum:
    full: str
    prim: Prim


@dataclass
class PPtr:
    target: str


@dataclass
class Arr:
    elem: "TypeDesc"
    elem_size: int | None  # fixed size or None (variable)


@dataclass
class Struct:
    full: str
    fields: list[Field]
    size: int | None  # fixed size if all fields fixed & 4-aligned, else None


@dataclass
class Skip:
    why: str


PRIMS = {
    "byte": Prim("B", 1), "sbyte": Prim("b", 1), "short": Prim("h", 2), "ushort": Prim("H", 2),
    "int": Prim("i", 4), "uint": Prim("I", 4), "long": Prim("q", 8), "ulong": Prim("Q", 8),
    "float": Prim("f", 4), "double": Prim("d", 8), "char": Prim("H", 2),
}


class MetaModel:
    def __init__(self):
        self.pes: dict[str, dnfile.dnPE] = {}
        self.type_index: dict[str, tuple[str, int]] = {}  # fullname -> (dll, row index 1-based)
        self._field_cache: dict[str, list[Field]] = {}
        self._desc_cache: dict[tuple, Any] = {}
        self._enum_cache: dict[str, dict] = {}
        for d in PRIMARY_DLLS:
            try:
                self._pe(d)
            except Exception as e:
                pass

    def _pe(self, dll: str) -> dnfile.dnPE:
        if dll not in self.pes:
            self.pes[dll] = dnfile.dnPE(f"{MANAGED}\\{dll}")
            pe = self.pes[dll]
            for t in pe.net.mdtables.TypeDef.rows:
                self.type_index.setdefault(dnhelp.type_fullname(t), (dll, 0))
                # store row index by re-scanning lazily (see typedef)
        return self.pes[dll]

    def typedef(self, fullname: str):
        """Return (pe, TypeDefRow) or None."""
        hit = self.type_index.get(fullname)
        if hit and hit[1]:
            return self.pes[hit[0]], self.pes[hit[0]].net.mdtables.TypeDef.rows[hit[1] - 1]
        # search primary dlls
        for d in PRIMARY_DLLS:
            if d not in self.pes:
                try:
                    self._pe(d)
                except Exception:
                    continue
            pe = self.pes[d]
            for i, t in enumerate(pe.net.mdtables.TypeDef.rows):
                if dnhelp.type_fullname(t) == fullname:
                    self.type_index[fullname] = (d, i + 1)
                    return pe, t
        return None

    def enum_values(self, fullname: str) -> dict:
        if fullname not in self._enum_cache:
            r = self.typedef(fullname)
            self._enum_cache[fullname] = dnhelp.enum_values(r[0], r[1]) if r else {}
        return self._enum_cache[fullname]

    # ---- custom attribute helpers ----
    def _field_attrs(self, pe, field_row_index: int) -> set[str]:
        """Return set of attribute type names applied to a Field row (1-based index)."""
        cache = self.__dict__.setdefault("_attr_cache", {})
        key = (id(pe), field_row_index)
        if key in cache:
            return cache[key]
        names = set()
        md = pe.net.mdtables
        try:
            if md.CustomAttribute is None:
                cache[key] = names
                return names
            for ca in md.CustomAttribute.rows:
                p = ca.Parent
                if p.table is not None and p.table.name == "Field" and p.row_index == field_row_index:
                    names.add(self._attr_type_name(pe, ca.Type))
        except Exception:
            pass
        cache[key] = names
        return names

    def _attr_type_name(self, pe, cat) -> str:
        try:
            row = cat.row
            if row is None:
                return "?"
            if cat.table.name in ("MemberRef",):
                cls = row.Class.row
                if cls is not None and hasattr(cls, "TypeName"):
                    return f"{cls.TypeNamespace}.{cls.TypeName}" if cls.TypeNamespace else str(cls.TypeName)
                return str(row.Name)
            if cat.table.name in ("TypeRef",):
                return f"{row.TypeNamespace}.{row.TypeName}" if row.TypeNamespace else str(row.TypeName)
            if cat.table.name in ("TypeDef",):
                return dnhelp.type_fullname(row)
            if cat.table.name in ("MethodDef",):
                return "methoddef"
        except Exception:
            pass
        return "?"

    # ---- base chain ----
    def base_chain(self, fullname: str) -> list[str]:
        """Return list of base type full names from the type itself up to (excluding) System.Object/ValueType.
        Bases that cannot be resolved (System.*, external) terminate the chain without failing."""
        chain = []
        cur = fullname
        guard = 0
        while cur and guard < 30:
            guard += 1
            chain.append(cur)
            r = self.typedef(cur)
            if not r:
                break
            pe, t = r
            ext = t.Extends
            if ext is None or ext.row is None:
                break
            row = ext.row
            if hasattr(row, "TypeName") and hasattr(row, "TypeNamespace"):
                # TypeRef: check nested scope
                name = f"{row.TypeNamespace}.{row.TypeName}" if row.TypeNamespace else str(row.TypeName)
                try:
                    scope = row.ResolutionScope
                    if scope is not None and scope.table is not None and scope.table.name == "TypeRef" and scope.row is not None:
                        parent = scope.row
                        pname = f"{parent.TypeNamespace}.{parent.TypeName}" if parent.TypeNamespace else str(parent.TypeName)
                        name = f"{pname}+{name}"
                except Exception:
                    pass
            elif hasattr(row, "TypeName"):
                name = dnhelp.type_fullname(row)
            else:
                break
            if name in ("System.Object", "System.ValueType"):
                break
            cur = name
        return chain

    def is_unity_object(self, fullname: str) -> bool:
        return "UnityEngine.Object" in self.base_chain(fullname)

    # ---- signature decoding to descriptors ----
    def desc_from_sig(self, pe, blob: bytes) -> Any:
        try:
            i = 1 if blob and blob[0] == 0x06 else 0
            while blob[i] in (0x1F, 0x20):
                _, i = dnhelp._read_compressed_uint(blob, i + 1)
            return self._desc(pe, blob, i)[0]
        except Exception as e:
            return Skip(f"sig-error:{e}")

    def _desc(self, pe, b: bytes, i: int, depth: int = 0):
        key = (id(pe), bytes(b), i)
        if key in self._desc_cache:
            out, end = self._desc_cache[key]
            return out, end
        et = b[i]
        i += 1
        out: Any
        if et in dnhelp.ELEMENT_TYPES:
            n = dnhelp.ELEMENT_TYPES[et]
            if n == "bool":
                out = Bool()
            elif n == "string":
                out = Str()
            elif n == "object":
                out = Skip("System.object")
            elif n in PRIMS:
                out = PRIMS[n]
            else:
                out = Skip(n)
        elif et in (0x11, 0x12):  # VALUETYPE / CLASS
            tok, i = dnhelp._read_compressed_uint(b, i)
            name = dnhelp.resolve_typeref(pe, tok)
            # nested TypeRef resolution (only when the token is a TypeRef, tag == 1)
            if (tok & 3) == 1 and name and "+" not in name:
                try:
                    idx = tok >> 2
                    row = pe.net.mdtables.TypeRef.rows[idx - 1]
                    sc = row.ResolutionScope
                    if sc is not None and sc.table is not None and sc.table.name == "TypeRef" and sc.row is not None:
                        pr = sc.row
                        pname = f"{pr.TypeNamespace}.{pr.TypeName}" if pr.TypeNamespace else str(pr.TypeName)
                        name = f"{pname}+{name}"
                except Exception:
                    pass
            out = self._desc_named(name, depth)
        elif et == 0x15:  # generic instance: CLASS|VALUETYPE token, arg count, args
            if b[i] in (0x11, 0x12):
                i += 1
            tok, i = dnhelp._read_compressed_uint(b, i)
            base = dnhelp.resolve_typeref(pe, tok)
            n, i = dnhelp._read_compressed_uint(b, i)
            args = []
            for _ in range(n):
                d, i = self._desc(pe, b, i, depth + 1)
                args.append(d)
            if base in ("System.Collections.Generic.List`1", "System.Array") and len(args) == 1:
                out = Arr(args[0], self.fixed_size(args[0]))
            elif base == "Colossal.IO.AssetDatabase.AssetReference`1":
                # AssetReference: 16 bytes (Hash128 split into 4 int32 GUID parts; verified against RenderPrefab objects)
                out = Struct(base, [Field(f"m_GuidPart{i}", PRIMS["int"]) for i in range(1, 5)], 16)
            elif base == "System.Collections.Generic.Dictionary`2":
                out = Skip("Dictionary")
            elif base == "System.Nullable`1":
                out = Skip("Nullable")
            else:
                out = Skip(f"generic:{base}")
        elif et == 0x1D:  # SZARRAY
            d, i = self._desc(pe, b, i, depth + 1)
            out = Arr(d, self.fixed_size(d))
        elif et in (0x13, 0x1E):  # generic var
            out = Skip("genericvar")
        elif et == 0x1F or et == 0x20:
            _, i = dnhelp._read_compressed_uint(b, i)
            out, i = self._desc(pe, b, i, depth)
        else:
            out = Skip(f"et:0x{et:02x}")
        self._desc_cache[key] = (out, i)
        return out, i

    def _desc_named(self, name: str, depth: int) -> Any:
        if depth > 12:
            return Skip("depth")
        if name in PRIMS:
            return PRIMS[name]
        r = self.typedef(name)
        if not r:
            # unknown external type: try common Unity structs
            return Skip(f"unknown:{name}")
        pe, t = r
        ev = dnhelp.enum_values(pe, t)
        if "value__" in ev or self._is_enum(pe, t):
            prim = self._enum_underlying(pe, t)
            return Enum(name, prim)
        if self.is_unity_object(name):
            return PPtr(name)
        if name == "System.String":
            return Str()
        if name == "UnityEngine.Hash128" or name == "Colossal.Hash128":
            return Struct(name, [Field("u32_0", PRIMS["uint"]), Field("u32_1", PRIMS["uint"]), Field("u32_2", PRIMS["uint"]), Field("u32_3", PRIMS["uint"])], 16)
        flds = self.serialized_fields(name)
        if flds is None:
            return Skip(f"not-serializable:{name}")
        size = 0
        fixed = True
        for f in flds:
            s = self.fixed_size(f.type)
            if s is None:
                fixed = False
                break
            size += s
        return Struct(name, flds, size if fixed else None)

    def _is_enum(self, pe, t) -> bool:
        try:
            ext = t.Extends.row
            return hasattr(ext, "TypeName") and str(ext.TypeName) == "Enum" and str(ext.TypeNamespace) == "System"
        except Exception:
            return False

    def _enum_underlying(self, pe, t) -> Prim:
        try:
            f = t.FieldList[0].row
            sig = dnhelp._as_bytes(f.Signature)
            name = dnhelp.field_type_name(pe, sig)
            return PRIMS.get(name, PRIMS["int"])
        except Exception:
            return PRIMS["int"]

    def fixed_size(self, d: Any) -> int | None:
        if isinstance(d, Prim):
            return d.size if d.size % 4 == 0 else 4
        if isinstance(d, Bool):
            return 4
        if isinstance(d, Enum):
            return d.prim.size if d.prim.size % 4 == 0 else 4
        if isinstance(d, PPtr):
            return 12
        if isinstance(d, Struct):
            return d.size
        return None

    def serialized_fields(self, fullname: str) -> list[Field] | None:
        """Fields Unity would serialize, base-first. None if the type cannot be resolved."""
        if fullname in self._field_cache:
            return self._field_cache[fullname]
        chain = self.base_chain(fullname)
        if not chain:
            return None
        result = []
        for pos, tn in enumerate(reversed(chain)):
            r = self.typedef(tn)
            if not r:
                if pos == len(chain) - 1:
                    return None  # the type itself is unresolved
                continue  # unresolved base (System.ValueType, external): nothing to add
            pe, t = r
            for fi in t.FieldList:
                row = fi.row
                fl = row.Flags
                if fl.fdStatic or fl.fdLiteral or fl.fdNotSerialized:
                    continue
                attrs = self._field_attrs(pe, fi.row_index)
                if any("NonSerialized" in a for a in attrs):
                    continue
                if not fl.fdPublic:
                    if not any(a.endswith("SerializeAttribute") or a.endswith("SerializeField") or a.endswith("SerializeFieldAttribute") for a in attrs):
                        continue
                name = str(row.Name)
                sig = dnhelp._as_bytes(row.Signature)
                d = self.desc_from_sig(pe, sig)
                if isinstance(d, Skip):
                    continue
                result.append(Field(name, d))
        self._field_cache[fullname] = result
        return result


# ---- binary reader for MonoBehaviour bodies ----
class UnityMBReader:
    def __init__(self, data: bytes, model: MetaModel):
        self.d = data
        self.pos = 0
        self.model = model

    def align(self):
        r = self.pos % 4
        if r:
            self.pos += 4 - r

    def read(self, n: int) -> bytes:
        b = self.d[self.pos:self.pos + n]
        self.pos += n
        return b

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.d, self.pos)[0]
        self.pos += 4
        return v

    def string(self) -> str:
        # Unity 2022 (serialized file v22+): i32 length + UTF-8 bytes, NO NUL terminator, padded to 4
        n = self.i32()
        if n <= 0 or self.pos + n > len(self.d):
            self.pos += max(n, 0)
            self.align()
            return ""
        s = self.d[self.pos:self.pos + n].decode("utf-8", errors="replace")
        self.pos += n
        self.align()
        return s

    def pptr(self):
        fid = struct.unpack_from("<i", self.d, self.pos)[0]
        pid = struct.unpack_from("<q", self.d, self.pos + 4)[0]
        self.pos += 12
        return ("PPtr", fid, pid)

    def read_value(self, d: Any, depth: int = 0):
        if depth > 16:
            raise ValueError("too deep")
        if isinstance(d, Prim):
            v = struct.unpack_from("<" + d.fmt, self.d, self.pos)[0]
            self.pos += d.size
            if d.size % 4:
                self.align()  # Unity: every field starts on a 4-byte boundary
            return v
        if isinstance(d, Bool):
            v = self.d[self.pos]
            self.pos += 1
            self.align()
            return bool(v)
        if isinstance(d, Str):
            return self.string()
        if isinstance(d, Enum):
            v = struct.unpack_from("<" + d.prim.fmt, self.d, self.pos)[0]
            self.pos += d.prim.size
            if d.prim.size % 4:
                self.align()
            return v
        if isinstance(d, PPtr):
            return self.pptr()
        if isinstance(d, Struct):
            out = {}
            for f in d.fields:
                out[f.name] = self.read_value(f.type, depth + 1)
            if d.size is None:
                self.align()
            return out
        if isinstance(d, Arr):
            n = self.i32()
            if n < 0 or n > 10_000_000:
                raise ValueError(f"bad array length {n} at {self.pos - 4:#x}")
            items = []
            for _ in range(n):
                items.append(self.read_value(d.elem, depth + 1))
            esz = d.elem_size
            if esz is None or esz % 4 != 0:
                self.align()
            return items
        raise ValueError(f"unsupported descriptor {d!r}")

    def read_mono_behaviour(self, script_fullname: str | None):
        """Read header + fields. Returns dict. script_fullname None -> header only."""
        out = {}
        out["m_GameObject"] = self.pptr()
        out["m_Enabled"] = bool(self.d[self.pos])
        self.pos += 1
        self.align()
        out["m_Script"] = self.pptr()
        out["m_Name"] = self.string()
        if script_fullname:
            flds = self.model.serialized_fields(script_fullname)
            if flds is None:
                raise ValueError(f"cannot resolve serialized fields for {script_fullname}")
            for f in flds:
                out[f.name] = self.read_value(f.type)
        return out
