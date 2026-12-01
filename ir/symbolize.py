#!/usr/bin/env python3
"""
symbolize.py - .class -> 심볼릭 표현 (SPEC v1, D1~D18 반영)

의존성 없음. 메소드 단위(D12)로 출력한다.

사용:
    python3 symbolize.py Layer.class
    python3 symbolize.py Layer.class --method forward
    python3 symbolize.py Consumers.class --globals globals.txt
    python3 symbolize.py out/ --batch symbolic/          # 코퍼스 일괄 변환

globals.txt: symbol_freq.py 결과에서 뽑은 전역 어휘. 한 줄에 하나.
    java/lang/Object.<init>:()V
    java/lang/StringBuilder.append:(Ljava/lang/String;)Ljava/lang/StringBuilder;
"""

import argparse
import os
import struct
import sys

# --------------------------------------------------------------------------
OPS = """nop aconst_null iconst_m1 iconst_0 iconst_1 iconst_2 iconst_3 iconst_4 iconst_5
lconst_0 lconst_1 fconst_0 fconst_1 fconst_2 dconst_0 dconst_1 bipush sipush ldc ldc_w ldc2_w
iload lload fload dload aload iload_0 iload_1 iload_2 iload_3 lload_0 lload_1 lload_2 lload_3
fload_0 fload_1 fload_2 fload_3 dload_0 dload_1 dload_2 dload_3 aload_0 aload_1 aload_2 aload_3
iaload laload faload daload aaload baload caload saload istore lstore fstore dstore astore
istore_0 istore_1 istore_2 istore_3 lstore_0 lstore_1 lstore_2 lstore_3 fstore_0 fstore_1
fstore_2 fstore_3 dstore_0 dstore_1 dstore_2 dstore_3 astore_0 astore_1 astore_2 astore_3
iastore lastore fastore dastore aastore bastore castore sastore pop pop2 dup dup_x1 dup_x2
dup2 dup2_x1 dup2_x2 swap iadd ladd fadd dadd isub lsub fsub dsub imul lmul fmul dmul
idiv ldiv fdiv ddiv irem lrem frem drem ineg lneg fneg dneg ishl lshl ishr lshr iushr lushr
iand land ior lor ixor lxor iinc i2l i2f i2d l2i l2f l2d f2i f2l f2d d2i d2l d2f i2b i2c i2s
lcmp fcmpl fcmpg dcmpl dcmpg ifeq ifne iflt ifge ifgt ifle if_icmpeq if_icmpne if_icmplt
if_icmpge if_icmpgt if_icmple if_acmpeq if_acmpne goto jsr ret tableswitch lookupswitch
ireturn lreturn freturn dreturn areturn return getstatic putstatic getfield putfield
invokevirtual invokespecial invokestatic invokeinterface invokedynamic new newarray anewarray
arraylength athrow checkcast instanceof monitorenter monitorexit wide multianewarray
ifnull ifnonnull goto_w jsr_w""".split()

OPLEN = {}
for _o in range(0x00, 0x10):
    OPLEN[_o] = 0
OPLEN.update({0x10: 1, 0x11: 2, 0x12: 1, 0x13: 2, 0x14: 2})
for _o in range(0x15, 0x1A):
    OPLEN[_o] = 1
for _o in range(0x1A, 0x36):
    OPLEN[_o] = 0
for _o in range(0x36, 0x3B):
    OPLEN[_o] = 1
for _o in range(0x3B, 0x84):
    OPLEN[_o] = 0
OPLEN[0x84] = 2
for _o in range(0x85, 0x99):
    OPLEN[_o] = 0
for _o in range(0x99, 0xA8):
    OPLEN[_o] = 2
OPLEN.update({0xA8: 2, 0xA9: 1})
for _o in range(0xAC, 0xB2):
    OPLEN[_o] = 0
for _o in range(0xB2, 0xB9):
    OPLEN[_o] = 2
OPLEN.update({0xB9: 4, 0xBA: 4, 0xBB: 2, 0xBC: 1, 0xBD: 2, 0xBE: 0, 0xBF: 0,
              0xC0: 2, 0xC1: 2, 0xC2: 0, 0xC3: 0, 0xC5: 3, 0xC6: 2, 0xC7: 2,
              0xC8: 4, 0xC9: 4})

CP_OPS = set(range(0xB2, 0xBB)) | {0xBB, 0xBD, 0xC0, 0xC1, 0xC5}   # 심볼 피연산자
BR2 = set(range(0x99, 0xA8)) | {0xC6, 0xC7}
BR4 = {0xC8, 0xC9}
ATYPE = {4: "boolean", 5: "char", 6: "float", 7: "double",
         8: "byte", 9: "short", 10: "int", 11: "long"}
MH_KIND = {1: "getField", 2: "getStatic", 3: "putField", 4: "putStatic",
           5: "invokeVirtual", 6: "invokeStatic", 7: "invokeSpecial",
           8: "newInvokeSpecial", 9: "invokeInterface"}
PREFIX = {7: "C", 9: "F", 10: "M", 11: "M", 17: "D", 18: "D"}
KIND = {7: "CLASS", 9: "FIELD", 10: "METHOD", 11: "IFACE", 17: "CONDY", 18: "INDY"}

ACC_M = [(0x0001, "public"), (0x0002, "private"), (0x0004, "protected"),
         (0x0008, "static"), (0x0010, "final"), (0x0020, "synchronized"),
         (0x0040, "bridge"), (0x0080, "varargs"), (0x0100, "native"),
         (0x0400, "abstract"), (0x0800, "strict"), (0x1000, "synthetic")]

# D8/D9: 압축 인코딩 -> 정규형
NORM = {}
for _i, _n in enumerate(["m1", "0", "1", "2", "3", "4", "5"]):
    NORM[f"iconst_{_n}"] = ("iconst", "-1" if _n == "m1" else _n)
for _t in "ilfda":
    for _k in range(4):
        NORM[f"{_t}load_{_k}"] = (f"{_t}load", str(_k))
        NORM[f"{_t}store_{_k}"] = (f"{_t}store", str(_k))
NORM.update({"lconst_0": ("lconst", "0"), "lconst_1": ("lconst", "1"),
             "fconst_0": ("fconst", "0"), "fconst_1": ("fconst", "1"),
             "fconst_2": ("fconst", "2"),
             "dconst_0": ("dconst", "0"), "dconst_1": ("dconst", "1")})

LAMBDA_BSM = "java/lang/invoke/LambdaMetafactory"
CONCAT_BSM = "java/lang/invoke/StringConcatFactory"
RECORD_BSM = "java/lang/runtime/ObjectMethods"


def fmt_float(v, single):
    """D10: Java Float/Double.parseFloat 이 파싱 가능한 최단 왕복 표기.
    Python repr() 은 inf/-inf/nan 을 내놓아 Java 에서 NumberFormatException 이 난다."""
    if v != v:
        return "NaN"
    if v == float("inf"):
        return "Infinity"
    if v == float("-inf"):
        return "-Infinity"
    pack = ">f" if single else ">d"
    for p in range(1, 10 if single else 18):
        t = "%.*g" % (p, v)
        try:
            if struct.unpack(pack, struct.pack(pack, float(t)))[0] == v:
                return t
        except (OverflowError, ValueError):
            pass
    return repr(v)


def mutf8(b):
    """CONSTANT_Utf8 는 modified UTF-8. 표준 utf-8 디코더로는
    U+0000(0xC0 0x80) 과 보충 문자(6바이트 형식)가 조용히 깨진다.
    Java 의 char 와 동일하게 UTF-16 code unit 열로 돌려준다."""
    out, i, n = [], 0, len(b)
    while i < n:
        c = b[i]
        if c < 0x80:
            out.append(c); i += 1
        elif c & 0xE0 == 0xC0 and i + 1 < n:
            out.append(((c & 0x1F) << 6) | (b[i + 1] & 0x3F)); i += 2
        elif c & 0xF0 == 0xE0 and i + 2 < n:
            out.append(((c & 0x0F) << 12) | ((b[i + 1] & 0x3F) << 6) | (b[i + 2] & 0x3F))
            i += 3
        else:
            out.append(0xFFFD); i += 1
    return "".join(chr(x) for x in out)


def esc(s):
    out = ['"']
    for ch in s:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) > 0x7E:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


class R:
    __slots__ = ("b", "p")

    def __init__(self, b, p=0):
        self.b, self.p = b, p

    def u1(self):
        v = self.b[self.p]; self.p += 1; return v

    def u2(self):
        v = struct.unpack_from(">H", self.b, self.p)[0]; self.p += 2; return v

    def u4(self):
        v = struct.unpack_from(">I", self.b, self.p)[0]; self.p += 4; return v


class ClassFile:
    def __init__(self, data):
        self.data = data
        r = R(data)
        if r.u4() != 0xCAFEBABE:
            raise ValueError("not a class file")
        self.minor, self.major = r.u2(), r.u2()
        self.cp = self._cp(r)
        self.access = r.u2()
        self.this = self.cls(r.u2())
        self.super = self.cls(r.u2())
        self.interfaces = [self.cls(r.u2()) for _ in range(r.u2())]
        self.fields = [self._member(r) for _ in range(r.u2())]
        self.methods = [self._member(r) for _ in range(r.u2())]
        self.attrs = self._attrs(r)
        self.pkg = self.this.rsplit("/", 1)[0] if "/" in self.this else ""
        self.bsm = self._bootstrap()

    def _cp(self, r):
        cnt = r.u2(); cp = {}; i = 1
        while i < cnt:
            t = r.u1()
            if t == 1:
                n = r.u2(); v = mutf8(r.b[r.p:r.p + n]); r.p += n
            elif t == 3:
                v = struct.unpack_from(">i", r.b, r.p)[0]; r.p += 4
            elif t == 4:
                v = struct.unpack_from(">f", r.b, r.p)[0]; r.p += 4
            elif t == 5:
                v = struct.unpack_from(">q", r.b, r.p)[0]; r.p += 8
            elif t == 6:
                v = struct.unpack_from(">d", r.b, r.p)[0]; r.p += 8
            elif t in (7, 8, 16, 19, 20):
                v = r.u2()
            elif t in (9, 10, 11, 12, 17, 18):
                v = (r.u2(), r.u2())
            elif t == 15:
                v = (r.u1(), r.u2())
            else:
                raise ValueError(f"cp tag {t}")
            cp[i] = (t, v); i += 2 if t in (5, 6) else 1
        return cp

    def utf(self, i):
        e = self.cp.get(i)
        return e[1] if e and e[0] == 1 else f"<#{i}>"

    def cls(self, i):
        e = self.cp.get(i)
        return self.utf(e[1]) if e and e[0] == 7 else "-"

    def _attrs(self, r):
        out = []
        for _ in range(r.u2()):
            ni = r.u2(); ln = r.u4()
            out.append((self.utf(ni), r.p, ln)); r.p += ln
        return out

    def _member(self, r):
        acc, ni, di = r.u2(), r.u2(), r.u2()
        return {"acc": acc, "name": self.utf(ni), "desc": self.utf(di),
                "attrs": self._attrs(r)}

    def _bootstrap(self):
        a = next((x for x in self.attrs if x[0] == "BootstrapMethods"), None)
        if not a:
            return []
        r = R(self.data, a[1]); out = []
        for _ in range(r.u2()):
            mh = r.u2()
            out.append((mh, [r.u2() for _ in range(r.u2())]))
        return out

    # -------- 심볼 문자열화 --------
    def member_ref(self, i):
        """Fieldref/Methodref/InterfaceMethodref -> owner.name:desc"""
        t, v = self.cp[i]
        nt = self.cp.get(v[1])
        n, d = (self.utf(nt[1][0]), self.utf(nt[1][1])) if nt else ("?", "?")
        return f"{self.cls(v[0])}.{n}:{d}"

    def nat(self, i):
        t, v = self.cp[i]
        nt = self.cp.get(v[1])
        return (self.utf(nt[1][0]), self.utf(nt[1][1])) if nt else ("?", "?")

    def handle(self, i):
        kind, ref = self.cp[i][1]
        return f"{MH_KIND.get(kind, kind)} {self.member_ref(ref)}"

    def const(self, i):
        """loadable constant -> (형태, 값문자열)"""
        t, v = self.cp[i]
        if t == 3:
            return "iconst", str(v)
        if t == 4:
            return "fconst", fmt_float(v, True)
        if t == 5:
            return "lconst", str(v)
        if t == 6:
            return "dconst", fmt_float(v, False)
        if t == 8:
            return "sconst", esc(self.utf(v))
        if t == 7:
            return "cconst", self.utf(v)
        if t == 16:
            return "mtconst", self.utf(v)
        if t == 15:
            return "mhconst", self.handle(i)
        return "?", "?"


# --------------------------------------------------------------------------
OBJ_TYPE = __import__("re").compile(r"L([^;]+);")


def class_types(cf):
    """D20': owner 후보 타입 집합.

    구성은 **CP 전체가 아니라 도달 가능한 것만** 이어야 한다.
    ASM 재구성은 미사용 CP 엔트리를 버리므로, CP 를 그대로 훑으면
    같은 클래스인데도 .types 가 달라져 I1(순열 불변성)이 깨진다.

      super + interfaces           구조적, 안정
      필드/메소드 시그니처의 객체 타입  구조적, 안정
      메소드 Code 가 참조하는 owner   재구성에도 보존됨
      + BootstrapMethods 경유 (D13')

    자기 클래스는 D5 의 `.` 축약이 더 짧으므로 제외한다."""
    out = {cf.super} | set(cf.interfaces)
    for m in list(cf.fields) + list(cf.methods):
        out |= set(OBJ_TYPE.findall(m["desc"]))

    def add_cp(ci):
        e = cf.cp.get(ci)
        if not e:
            return
        t, v = e
        try:
            if t in (9, 10, 11):
                out.add(cf.member_ref(ci).split(".", 1)[0])
                nt = cf.cp.get(v[1])
                if nt and nt[0] == 12:
                    out.update(OBJ_TYPE.findall(cf.utf(nt[1][1])))
            elif t == 7:
                out.add(cf.utf(v))
            elif t == 16:
                out.update(OBJ_TYPE.findall(cf.utf(v)))
            elif t == 15:
                add_cp(v[1])
            elif t in (17, 18):
                nt = cf.cp.get(v[1])
                if nt and nt[0] == 12:
                    out.update(OBJ_TYPE.findall(cf.utf(nt[1][1])))
                if cf.bsm and 0 <= v[0] < len(cf.bsm):      # D13'
                    h, args = cf.bsm[v[0]]
                    add_cp(h)
                    for x in args:
                        add_cp(x)
        except Exception:
            pass

    sz = Symbolizer.__new__(Symbolizer)
    sz.cf = cf
    for m in cf.methods:
        ca = next((a for a in m["attrs"] if a[0] == "Code"), None)
        if not ca:
            continue
        r = R(cf.data, ca[1]); r.u2(); r.u2()
        clen = r.u4()
        code = cf.data[r.p:r.p + clen]
        r.p = r.p + clen
        for _ in range(r.u2()):                            # 예외 테이블의 catch 타입
            r.u2(); r.u2(); r.u2()
            ct = r.u2()
            if ct:
                add_cp(ct)
        try:
            insns, _t = sz._decode(code)
        except Exception:
            continue
        for _o, _op, _mn, arg in insns:
            if isinstance(arg, tuple) and arg and arg[0] in ("CP", "LDC"):
                add_cp(arg[1])

    out.discard(cf.this)
    out.discard("-")
    return sorted(x for x in out if x and not x.startswith("["))


class Symbolizer:
    def __init__(self, cf, globals_set=None, emit_types=True, inline_all=False):
        self.cf = cf
        self.g = globals_set or set()
        # inline_all: METHOD/FIELD/CLASS/IFACE 를 전부 @ 인라인으로 쓴다.
        # invokedynamic(LAMBDA/CONCAT)은 하위 필드가 필요해 인라인 불가 — 선언으로 남는다.
        self.inline_all = inline_all
        self.emit_types = emit_types
        self.types = class_types(cf) if emit_types else []
        self.tidx = {t: i for i, t in enumerate(self.types)}

    def short(self, full):
        """D5/D6/D7: owner 축약 + 전역 어휘 판정. (텍스트, is_global)"""
        if full in self.g:
            return "@" + full, True
        cf = self.cf
        if "." in full and ":" in full:
            owner, rest = full.split(".", 1)
            if owner == cf.this:
                return "." + rest, False
            if cf.pkg and owner.startswith(cf.pkg + "/"):
                return f"~/{owner[len(cf.pkg) + 1:]}.{rest}", False
            return full, False
        if cf.pkg and full.startswith(cf.pkg + "/"):
            return "~/" + full[len(cf.pkg) + 1:], False
        return full, False

    def method(self, m):
        cf = self.cf
        ca = next((a for a in m["attrs"] if a[0] == "Code"), None)
        if not ca:
            return None
        r = R(cf.data, ca[1]); r.u2(); r.u2()
        clen = r.u4(); base = r.p
        code = cf.data[base:base + clen]
        r.p = base + clen
        exc = [(r.u2(), r.u2(), r.u2(), r.u2()) for _ in range(r.u2())]

        insns, targets = self._decode(code)
        for s, e, h, _t in exc:
            targets |= {s, e, h}
        # D4: 등장 순 재번호
        lab = {off: f"L{i}" for i, off in enumerate(sorted(targets))}

        self.ids = {}          # cp index -> 표기 (조회 캐시)
        self.by_key = {}       # (kind, 내용) -> 표기  <- D2: 정체성 정규화
        self.table = []        # (id, kind, 본문 줄들)
        self.counter = {}

        body = []
        for off, op, mn, operand in insns:
            if off in lab:
                body.append(f"{lab[off]}:")
            body.append("  " + self._render(op, mn, operand, lab))

        out = [f".class {cf.this}", f".super {cf.super}"]
        flags = " ".join(n for b, n in ACC_M if m["acc"] & b)
        out.append(f".method {flags + ' ' if flags else ''}{m['name']} {m['desc']}")
        if self.emit_types and self.types:                 # D20'
            out.append(".types")
            for i, t in enumerate(self.types):
                out.append(f"  ~T{i} {self.short(t)[0]}")
        if self.table:
            out.append(".symbols")
            for sid, kind, lines in self.table:
                out.append(f"  {sid} {kind} {lines[0]}")
                out.extend("    " + x for x in lines[1:])
        out.append(".code")
        out.extend(body)
        for s, e, h, t in exc:
            out.append(f".catch {lab[s]} {lab[e]} {lab[h]} "
                       f"{cf.cls(t) if t else 'any'}")
        out.append(".end")
        return "\n".join(out)

    # -------- 심볼 등록 (D2/D3: 코드 최초 등장 순, 메소드 로컬, 종류별) --------
    def _sym(self, ci):
        """D2: 심볼 ID 는 CP 인덱스가 아니라 *내용* 으로 결정한다.
        같은 참조가 CP 에 중복 엔트리로 들어 있어도 하나의 심볼로 접힌다
        (도구마다 CP 중복 제거 정책이 달라 인덱스 기준이면 I1 이 깨진다)."""
        if ci in self.ids:
            return self.ids[ci]
        cf = self.cf
        tag = cf.cp[ci][0]
        pre = PREFIX.get(tag, "X")

        if tag in (17, 18):
            kind, lines = self._indy(ci)
            key = (kind, tuple(lines))
        else:
            full = cf.utf(cf.cp[ci][1]) if tag == 7 else cf.member_ref(ci)
            txt, is_global = self.short(full)
            if self.inline_all and not is_global:
                txt, is_global = "@" + txt, True      # 축약 소유자 유지 (@.foo:()V 등)
            if is_global:
                self.ids[ci] = txt
                return txt
            kind, lines = KIND[tag], [txt]
            key = (kind, txt)

        if key in self.by_key:                 # 이미 등록된 내용 -> 같은 ID 재사용
            sid = self.by_key[key]
            self.ids[ci] = sid
            return sid
        n = self.counter.get(pre, 0); self.counter[pre] = n + 1
        sid = f"#{pre}{n}"
        self.ids[ci] = sid
        self.by_key[key] = sid
        self.table.append((sid, kind, lines))
        return sid

    # -------- D14~D18: invokedynamic / condy --------
    def _indy(self, ci):
        cf = self.cf
        bsm_idx, args = cf.bsm[cf.cp[ci][1][0]] if cf.bsm else (None, [])
        name, desc = cf.nat(ci)
        head = f"{name}:{desc}"
        if bsm_idx is None:
            return "INDY", [head]
        kind, ref = cf.cp[bsm_idx][1]
        owner = cf.member_ref(ref).split(".", 1)[0]

        if owner == LAMBDA_BSM and len(args) >= 3:          # D14 LAMBDA
            sam = cf.utf(cf.cp[args[0]][1])
            impl_kind, impl_ref = cf.cp[args[1]][1]
            impl_full = cf.member_ref(impl_ref)
            impl_txt, _ = self.short(impl_full)
            inst = cf.utf(cf.cp[args[2]][1])
            lines = [head, f".sam {sam}",
                     f".impl {MH_KIND.get(impl_kind, impl_kind)} {impl_txt}",
                     ".inst =sam" if inst == sam else f".inst {inst}"]   # D16
            for extra in args[3:]:
                f, v = cf.const(extra)
                lines.append(f".arg {f} {v}")
            return "LAMBDA", lines
        if owner == CONCAT_BSM:                              # D14 CONCAT
            lines = [head]
            if args:
                lines.append(f".recipe {esc(cf.utf(cf.cp[args[0]][1]))}")
            for extra in args[1:]:
                f, v = cf.const(extra)
                lines.append(f".arg {f} {v}")
            return "CONCAT", lines
        if owner == RECORD_BSM:
            return "RECORD", [head, f".bsm {cf.handle(bsm_idx)}"] + \
                   [f".arg {cf.const(a)[0]} {cf.const(a)[1]}" for a in args]
        lines = [head, f".bsm {cf.handle(bsm_idx)}"]        # D17 폴백
        for a in args:
            f, v = cf.const(a)
            lines.append(f".arg {f} {v}")
        return "INDY", lines

    # -------- 명령어 --------
    def _decode(self, code):
        out, targets, i, n = [], set(), 0, len(code)
        while i < n:
            op = code[i]
            if op == 0xC4:                      # D8: wide 는 순수 인코딩 -> 일반형으로 정규화
                sub = code[i + 1]
                idx = struct.unpack_from(">H", code, i + 2)[0]
                if sub == 0x84:
                    c = struct.unpack_from(">h", code, i + 4)[0]
                    out.append((i, sub, "iinc", ("IINC", idx, c))); i += 6
                else:
                    out.append((i, sub, OPS[sub], ("N", idx))); i += 4
                continue
            if op in (0xAA, 0xAB):
                p = i + 1; p += (4 - (p % 4)) % 4
                d = struct.unpack_from(">i", code, p)[0]; targets.add(i + d)
                cases = []
                if op == 0xAA:
                    lo = struct.unpack_from(">i", code, p + 4)[0]
                    hi = struct.unpack_from(">i", code, p + 8)[0]
                    for k in range(hi - lo + 1):
                        o = struct.unpack_from(">i", code, p + 12 + k * 4)[0]
                        targets.add(i + o); cases.append((lo + k, i + o))
                    sz = p + 12 + (hi - lo + 1) * 4 - i
                else:
                    np_ = struct.unpack_from(">i", code, p + 4)[0]
                    for k in range(np_):
                        key = struct.unpack_from(">i", code, p + 8 + k * 8)[0]
                        o = struct.unpack_from(">i", code, p + 12 + k * 8)[0]
                        targets.add(i + o); cases.append((key, i + o))
                    sz = p + 8 + np_ * 8 - i
                out.append((i, op, "switch", (i + d, cases))); i += sz
                continue
            ln = OPLEN.get(op)
            if ln is None:
                raise ValueError(f"unknown opcode 0x{op:02x}")
            arg = None
            if op in BR2:
                d = struct.unpack_from(">h", code, i + 1)[0]
                targets.add(i + d); arg = ("L", i + d)
            elif op in BR4:                     # D8: goto_w/jsr_w -> goto/jsr (ASM 이 필요시 재확장)
                d = struct.unpack_from(">i", code, i + 1)[0]
                targets.add(i + d); arg = ("L", i + d)
                out.append((i, op, "goto" if op == 0xC8 else "jsr", arg)); i += 1 + ln
                continue
            elif op in CP_OPS or op == 0xB9 or op == 0xBA:
                arg = ("CP", struct.unpack_from(">H", code, i + 1)[0],
                       code[i + 3] if op == 0xC5 else None)
            elif op in (0x12, 0x13, 0x14):
                arg = ("LDC", code[i + 1] if op == 0x12
                       else struct.unpack_from(">H", code, i + 1)[0])
            elif op == 0xBC:
                arg = ("AT", code[i + 1])
            elif op == 0x84:
                arg = ("IINC", code[i + 1], struct.unpack_from(">b", code, i + 2)[0])
            elif op == 0x10:
                arg = ("I", struct.unpack_from(">b", code, i + 1)[0])
            elif op == 0x11:
                arg = ("I", struct.unpack_from(">h", code, i + 1)[0])
            elif ln == 1:
                arg = ("N", code[i + 1])
            elif ln == 2:
                arg = ("N", struct.unpack_from(">H", code, i + 1)[0])
            out.append((i, op, OPS[op], arg)); i += 1 + ln
        return out, targets

    def _render(self, op, mn, arg, lab):
        if mn == "switch":
            default, cases = arg
            body = " ".join(f"{k}->{lab[t]}" for k, t in cases)
            # 케이스가 0개면 공백이 겹치므로 정규화한다 (tableswitch high<low 등)
            return (f"switch default->{lab[default]} {{ {body} }}" if body
                    else f"switch default->{lab[default]} {{ }}")
        if arg is None:
            if mn in NORM:
                b, v = NORM[mn]; return f"{b} {v}"
            return mn
        kind = arg[0]
        if kind == "L":
            return f"{mn} {lab[arg[1]]}"
        if kind == "CP":
            s = self._sym(arg[1])
            return f"{mn} {s}" + (f" {arg[2]}" if arg[2] is not None else "")
        if kind == "LDC":
            form, val = self.cf.const(arg[1])
            if form in ("cconst", "mtconst", "mhconst"):
                t = self.cf.cp[arg[1]][0]
                if t == 7:
                    return f"cconst {self._sym(arg[1])}"
                return f"{form} {val}"
            return f"{form} {val}"                       # D9/D10
        if kind == "AT":
            return f"newarray {ATYPE.get(arg[1], arg[1])}"
        if kind == "IINC":
            return f"iinc {arg[1]} {arg[2]}"
        if kind == "I":
            return f"iconst {arg[1]}"                    # D9
        if mn in NORM:
            b, v = NORM[mn]; return f"{b} {v}"
        return f"{mn} {arg[1]}"


# --------------------------------------------------------------------------
def symbolize_file(path, method=None, globals_set=None, emit_types=True, inline_all=False):
    cf = ClassFile(open(path, "rb").read())
    sz = Symbolizer(cf, globals_set, emit_types, inline_all)
    out = []
    for m in cf.methods:
        if method and m["name"] != method:
            continue
        t = sz.method(m)
        if t:
            out.append(t)
    return "\n\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--method")
    ap.add_argument("--globals", help="전역 어휘 파일 (한 줄에 심볼 하나)")
    ap.add_argument("--batch", help="디렉토리 일괄 변환 시 출력 디렉토리")
    ap.add_argument("--no-types", action="store_true",
                    help="D20' 후보 테이블(.types) 생략 — ablation 용")
    ap.add_argument("--inline", action="store_true",
                    help="참조를 전부 @ 인라인으로 쓴다 (심볼 선언 생략). "
                         "invokedynamic 은 하위 필드가 필요해 선언으로 남는다")
    a = ap.parse_args()

    gs = set()
    if a.globals and os.path.exists(a.globals):
        gs = {l.strip() for l in open(a.globals) if l.strip()}

    if a.batch:
        os.makedirs(a.batch, exist_ok=True)
        n = ok = 0
        for root, _d, files in os.walk(a.path):
            for fn in files:
                if not fn.endswith(".class"):
                    continue
                n += 1
                src = os.path.join(root, fn)
                try:
                    txt = symbolize_file(src, None, gs, not a.no_types, a.inline)
                except Exception as e:
                    print(f"[!] {src}: {e}", file=sys.stderr)
                    continue
                rel = os.path.relpath(src, a.path)
                dst = os.path.join(a.batch, rel + ".sym")
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w") as f:
                    f.write(txt)
                ok += 1
        print(f"[*] {ok:,}/{n:,} 변환", file=sys.stderr)
    else:
        try:
            print(symbolize_file(a.path, a.method, gs, not a.no_types, a.inline))
        except BrokenPipeError:
            pass


if __name__ == "__main__":
    main()
