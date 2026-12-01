#!/usr/bin/env python3
"""
symtok.py - 심볼릭 표현 전용 토크나이저 (SPEC v6: D1/D7/D19/D21, O3)

설계: 하이브리드.
  구조 토큰(지시자·opcode·종류·플래그·라벨·심볼 포인터)은 **원자적으로 고정**하고,
  식별자와 리터럴 내용만 BPE 에 태운다.
  통짜 BPE 를 쓰면 문법 경계를 넘어 병합되어 (예: "aload 0" 이 한 토큰) 표현이 무너진다.

D21 에 따라 참조는 (owner, name, desc) 로 분해하고 두 개의 구분자 토큰으로 잇는다.
    java/lang/String.length:()I
    -> [java][##lang][##String] <.> [length] <:> [()I 원자들]

사용:
    python3 symtok.py build symbolic/ --globals globals.txt -o vocab.json --merges 8000
    python3 symtok.py encode symbolic/ --vocab vocab.json          # 왕복 검증 + 길이 통계
    python3 symtok.py encode one.sym --vocab vocab.json --show
"""

import argparse
import collections
import time
import json
import os
import re
import sys

# ---------------------------------------------------------------- 진행 표시
def _hms(sec):
    sec = int(max(0, sec))
    h, m = divmod(sec, 3600)
    m, s = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _prog(done, total, t0, label, extra="", work=None, frac=None):
    """진행률 · 속도 · 남은 시간.

    샤드는 몇 개뿐인데 안에 수십만 메소드가 들어 있으므로
    샤드 경계만으로는 진행률이 성기다. frac 으로 파일 안 진행까지 받는다.
    속도는 실제 처리량(work) 기준으로 낸다."""
    el = time.time() - t0
    prog = frac if frac is not None else (done / max(1, total))
    prog = min(max(prog, 0.0), 1.0)
    rate = (work if work else done) / max(el, 1e-9)
    eta = el * (1 - prog) / prog if prog > 0.01 else 0
    bar = "#" * int(prog * 20) + "." * (20 - int(prog * 20))
    print(f"\r[*] {label} [{bar}] {prog * 100:5.1f}%  "
          f"{rate:,.0f}/s  경과 {_hms(el)}  남은 {_hms(eta) if eta else '--'}  "
          f"{extra}   ", end="", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 고정 어휘
DIRECTIVES = [".class", ".super", ".method", ".symbols", ".types", ".code",
              ".catch", ".end", ".sam", ".impl", ".inst", ".recipe", ".arg", ".bsm"]
# 심볼 항목의 하위 필드 — 들여쓰기 4칸. 새 하위 지시자를 추가하면 여기에도 넣을 것.
SUBDIRECTIVES = {".sam", ".impl", ".inst", ".recipe", ".arg", ".bsm"}
KINDS = ["FIELD", "METHOD", "IFACE", "CLASS", "LAMBDA", "CONCAT", "RECORD",
         "INDY", "CONDY", "STR"]
FLAGS = ["public", "private", "protected", "static", "final", "synchronized",
         "bridge", "varargs", "native", "abstract", "strict", "synthetic"]
MHKINDS = ["getField", "getStatic", "putField", "putStatic", "invokeVirtual",
           "invokeStatic", "invokeSpecial", "newInvokeSpecial", "invokeInterface"]
CONSTFORMS = ["iconst", "lconst", "fconst", "dconst", "sconst", "cconst",
              "mtconst", "mhconst"]
ATYPES = ["boolean", "char", "float", "double", "byte", "short", "int", "long"]
PRIMS = list("BCDFIJSZV")
SPECIALS = ["<pad>", "<bos>", "<eos>", "<mask>", "<unk>", "<nl>", "<w>",
            *[f"<mask_{i}>" for i in range(100)],
            "<.>", "<:>", "<;>", "<[>", "<(>", "<)>", "<L>", "</>",
            "=sam", "any", "->", "{", "}", "default", "switch", "<newsym>"]

OPCODES = """nop aconst_null iconst lconst fconst dconst sconst cconst mtconst mhconst
iload lload fload dload aload istore lstore fstore dstore astore
iaload laload faload daload aaload baload caload saload
iastore lastore fastore dastore aastore bastore castore sastore
pop pop2 dup dup_x1 dup_x2 dup2 dup2_x1 dup2_x2 swap
iadd ladd fadd dadd isub lsub fsub dsub imul lmul fmul dmul idiv ldiv fdiv ddiv
irem lrem frem drem ineg lneg fneg dneg ishl lshl ishr lshr iushr lushr
iand land ior lor ixor lxor iinc
i2l i2f i2d l2i l2f l2d f2i f2l f2d d2i d2l d2f i2b i2c i2s
lcmp fcmpl fcmpg dcmpl dcmpg
ifeq ifne iflt ifge ifgt ifle if_icmpeq if_icmpne if_icmplt if_icmpge if_icmpgt
if_icmple if_acmpeq if_acmpne goto jsr ret ireturn lreturn freturn dreturn areturn
return getstatic putstatic getfield putfield invokevirtual invokespecial invokestatic
invokeinterface invokedynamic new newarray anewarray arraylength athrow checkcast
instanceof monitorenter monitorexit multianewarray ifnull ifnonnull""".split()

# 실측: 심볼 테이블 크기 p95=214(JDK) 이므로 256 을 통짜 토큰으로 두고
# 그 이상은 접두 토큰 + 자릿수로 분해한다 (어휘 폭발 없이 무제한 표현)
MAX_LABEL, MAX_SYM, MAX_TYPE = 512, 256, 256

# ---------------------------------------------------------------- 프리토크나이저
RE_LABEL_DEF = re.compile(r"^L(\d+):$")
RE_LABEL = re.compile(r"^L(\d+)$")
RE_LOCAL = re.compile(r"^#([FMCDS])(\d+)$")
RE_TYPEP = re.compile(r"^~T(\d+)$")
RE_CASE = re.compile(r"^(default|-?\d+)->L(\d+)$")
RE_NUM = re.compile(r"^-?(\d+|\d*\.\d+([eE][-+]?\d+)?|Infinity|NaN|\d+\.\d+E-?\d+)$")
TYPE_ATOM = re.compile(r"\[|[BCDFIJSZV]|L[^;]*;")

# 줄 종류별 들여쓰기 (디코드 시 복원)
def indent_of(first):
    if first.startswith("#") or first in OPCODES or first == "switch":
        return 2
    if first in SUBDIRECTIVES:
        return 4
    if first.startswith("~T"):
        return 2
    return 0


def desc_atoms(d):
    """디스크립터를 무손실 원자 열로. 객체 타입은 경로 성분으로 분해 (O3-fine)."""
    out, i, n = [], 0, len(d)
    while i < n:
        c = d[i]
        if c == "(":
            out.append(("SP", "<(>")); i += 1
        elif c == ")":
            out.append(("SP", "<)>")); i += 1
        elif c == "[":
            out.append(("SP", "<[>")); i += 1
        elif c in PRIMS:
            out.append(("SP", c)); i += 1
        elif c == "L":
            j = d.find(";", i)
            if j < 0:
                out.append(("IDENT", d[i:])); break
            out.append(("SP", "<L>"))
            out += path_atoms(d[i + 1:j])
            out.append(("SP", "<;>"))
            i = j + 1
        else:
            out.append(("IDENT", d[i:])); break
    return out


def path_atoms(p):
    out = []
    for i, c in enumerate(p.split("/")):
        if i:
            out.append(("SP", "</>"))
        out.append(("IDENT", c))
    return out


def ref_atoms(s):
    """owner.name:desc -> D21 분해. `.x` / `~/x` 축약도 그대로 성분 처리."""
    out = []
    if ":" in s:
        left, desc = s.rsplit(":", 1)
    else:
        left, desc = s, None
    if "." in left:
        owner, name = left.split(".", 1)
    else:
        owner, name = left, None
    if owner:
        out += path_atoms(owner)
    if name is not None:
        out.append(("SP", "<.>"))
        out += path_atoms(name)
    if desc is not None:
        out.append(("SP", "<:>"))
        if desc.startswith("(") or TYPE_ATOM.match(desc):
            out += desc_atoms(desc)
        else:
            out += path_atoms(desc)
    return out


def str_atoms(lit):
    """문자열 리터럴 -> 문자 단위(나중에 BPE 병합). 따옴표는 구조 토큰."""
    body = lit[1:-1]
    return [("SP", "STR")] + [("CH", c) for c in body] + [("SP", "STR")]


def field_atoms(f, globals_set):
    m = RE_CASE.match(f)
    if m:                                   # switch 케이스: key -> 라벨
        k = m.group(1)
        head = ("SP", "default") if k == "default" else ("NUM", k)
        return [head, ("SP", "->"), ("LABEL", m.group(2))]
    if RE_LABEL_DEF.match(f):
        return [("LABEL_DEF", RE_LABEL_DEF.match(f).group(1))]
    if RE_LABEL.match(f):
        return [("LABEL", RE_LABEL.match(f).group(1))]
    m = RE_LOCAL.match(f)
    if m:
        return [("LOCAL", m.group(1) + m.group(2))]
    m = RE_TYPEP.match(f)
    if m:
        return [("TYPEP", m.group(1))]
    if f.startswith("@"):
        body = f[1:]
        if body in globals_set:
            return [("GLOBAL", body)]
        return [("SP", "<newsym>")] + ref_atoms(body)
    if f in DIRECTIVES or f in KINDS or f in FLAGS or f in MHKINDS \
            or f in ATYPES or f in OPCODES or f in SPECIALS:
        return [("SP", f)]
    if f.startswith('"'):
        return str_atoms(f)
    if RE_NUM.match(f):
        return [("NUM", f)]
    if f.startswith("(") or (TYPE_ATOM.fullmatch(f) and not f[0].isalpha()):
        return desc_atoms(f)
    if "." in f or ":" in f:
        return ref_atoms(f)
    if "/" in f:
        return path_atoms(f)
    return [("IDENT", f)]


def split_fields(line):
    """공백 분리하되 문자열 리터럴은 보존."""
    out, buf, q = [], "", False
    i = 0
    while i < len(line):
        c = line[i]
        if q:
            buf += c
            if c == "\\":
                i += 1
                if i < len(line):
                    buf += line[i]
            elif c == '"':
                q = False
        elif c == '"':
            q = True
            buf += c
        elif c.isspace():
            if buf:
                out.append(buf); buf = ""
        else:
            buf += c
        i += 1
    if buf:
        out.append(buf)
    return out


OPEN_SP = {"</>", "<.>", "<:>", "<;>", "<[>", "<(>", "<)>", "<L>"} | set(PRIMS)


# 상한을 넘어 접두 토큰 + 자릿수로 분해되는 원자는 buf 를 연 채로 남긴다.
_CAP = {"LABEL": MAX_LABEL, "LABEL_DEF": MAX_LABEL, "TYPEP": MAX_TYPE}


def _overflow(a):
    k, v = a
    if k == "LOCAL":
        return int(v[1:]) >= MAX_SYM
    if k in _CAP:
        return int(v) >= _CAP[k]
    return False


def _open_end(a):
    """이 원자로 필드가 끝나면 디코더의 buf 가 열린 채로 남는가."""
    k, v = a
    if _overflow(a):
        return True                    # `~T*` + 자릿수 -> buf 가 열린 상태
    return k in ("IDENT", "CH", "NUM") or (k == "SP" and v in OPEN_SP)


def _flush_start(a):
    """이 원자로 필드가 시작하면 디코더가 알아서 flush 하는가."""
    k, v = a
    if k in ("LABEL_DEF", "LOCAL", "TYPEP", "GLOBAL", "LABEL", "NUM"):
        return True
    return k == "SP" and v not in OPEN_SP and v != "STR"


def pretokenize(text, globals_set):
    """필드 경계는 디코더가 스스로 못 가르는 경우에만 <w> 로 표시한다.
    (앞 필드가 열린 채 끝나고, 다음 필드가 flush 를 유발하지 않을 때)"""
    atoms = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        prev = None
        for f in split_fields(line):
            a = field_atoms(f, globals_set)
            if not a:
                continue
            if prev is not None and _open_end(prev) and not _flush_start(a[0]):
                atoms.append(("SP", "<w>"))
            atoms += a
            prev = a[-1]
        atoms.append(("SP", "<nl>"))
    return atoms


# ---------------------------------------------------------------- BPE
def train_bpe(counter, merges, min_count=2):
    """식별자 성분 빈도 사전 위에서 BPE.

    페어 카운트를 증분 갱신한다 (매 반복 전체 재계산은 O(merges x |V|) 로 느림).

"""
    words = [list(w) + ["</w>"] for w in counter]
    freq = [c for c in counter.values()]
    pairs = collections.Counter()
    where = collections.defaultdict(set)          # pair -> 그 페어를 가진 단어 인덱스
    for i, w in enumerate(words):
        for j in range(len(w) - 1):
            p = (w[j], w[j + 1])
            pairs[p] += freq[i]
            where[p].add(i)

    rules = []
    t0 = time.time()
    for _mi in range(merges):
        if _mi and _mi % 500 == 0:
            _prog(_mi, merges, t0, "BPE 병합", f"후보 {len(pairs):,}", work=_mi)
        if not pairs:
            break
        best, cnt = max(pairs.items(), key=lambda kv: kv[1])
        if cnt < min_count:
            break
        rules.append(best)
        a, b = best
        ab = a + b
        for i in list(where[best]):
            w = words[i]
            f = freq[i]
            for j in range(len(w) - 1):           # 이 단어의 기존 페어 제거
                p = (w[j], w[j + 1])
                pairs[p] -= f
                if pairs[p] <= 0:
                    del pairs[p]
                where[p].discard(i)
            nw, j = [], 0
            while j < len(w):
                if j < len(w) - 1 and w[j] == a and w[j + 1] == b:
                    nw.append(ab); j += 2
                else:
                    nw.append(w[j]); j += 1
            words[i] = nw
            for j in range(len(nw) - 1):          # 새 페어 반영
                p = (nw[j], nw[j + 1])
                pairs[p] += f
                where[p].add(i)
        pairs.pop(best, None)
        where.pop(best, None)
    if merges >= 500:
        print(f"\r[*] BPE 병합 완료 {len(rules):,}개  ({_hms(time.time() - t0)})"
              + " " * 40, file=sys.stderr)
    return rules


class BPE:
    def __init__(self, rules):
        self.rank = {tuple(r): i for i, r in enumerate(rules)}
        self.cache = {}

    def apply(self, word):
        if word in self.cache:
            return self.cache[word]
        w = list(word) + ["</w>"]
        while len(w) > 1:
            best, bi = None, None
            for i in range(len(w) - 1):
                r = self.rank.get((w[i], w[i + 1]))
                if r is not None and (best is None or r < best):
                    best, bi = r, i
            if bi is None:
                break
            w[bi:bi + 2] = [w[bi] + w[bi + 1]]
        self.cache[word] = w
        return w


# ---------------------------------------------------------------- 어휘/인코딩
class Tokenizer:
    def __init__(self, vocab, rules, globals_list):
        self.itos = vocab
        self.stoi = {t: i for i, t in enumerate(vocab)}
        self.bpe = BPE(rules)
        self.globals = set(globals_list)

    def _id(self, t):
        return self.stoi.get(t, self.stoi["<unk>"])

    def encode(self, text):
        ids = [self._id("<bos>")]
        for kind, v in pretokenize(text, self.globals):
            if kind in ("SP",):
                ids.append(self._id(v))
            elif kind == "LABEL_DEF":
                ids += self._idx("Ldef", int(v), MAX_LABEL)
            elif kind == "LABEL":
                ids += self._idx("L", int(v), MAX_LABEL)
            elif kind == "LOCAL":
                ids += self._idx("#" + v[0], int(v[1:]), MAX_SYM)
            elif kind == "TYPEP":
                ids += self._idx("~T", int(v), MAX_TYPE)
            elif kind == "GLOBAL":
                ids.append(self._id("@" + v))
            elif kind == "NUM":
                ids += self._num(v)
            elif kind == "CH":
                k = "c:" + v
                if k in self.stoi:
                    ids.append(self.stoi[k])
                else:
                    for b in v.encode("utf-8"):
                        ids.append(self.stoi[f"b:{b:02x}"])
            else:                                    # IDENT
                for p in self.bpe.apply(v):
                    ids += self._sub(p)
        ids.append(self._id("<eos>"))
        return ids

    def _sub(self, p):
        """어휘에 없는 BPE 조각은 문자 단위까지 재분해한다.
        상위 N개로 어휘를 자르면 개별 문자 조각도 잘려나가므로 폴백이 필요하다.
        `</w>` 경계는 반드시 보존해야 왕복이 성립한다."""
        t = "w:" + p
        if t in self.stoi:
            return [self.stoi[t]]
        end = p.endswith("</w>")
        body = p[:-4] if end else p
        out = []
        for c in body:
            k = "w:" + c
            if k in self.stoi:
                out.append(self.stoi[k])
            else:                       # 유니코드 식별자: UTF-8 바이트로 최종 폴백
                for b in c.encode("utf-8"):
                    out.append(self.stoi[f"b:{b:02x}"])
        if end:
            out.append(self.stoi["w:</w>"])
        return out or [self.stoi["<unk>"]]

    def _idx(self, pre, n, cap):
        """상한 안이면 통짜 토큰, 넘으면 접두 토큰 + 자릿수."""
        if n < cap:
            return [self._id(f"{pre}{n}")]
        return [self._id(pre + "*")] + [self._id("d:" + c) for c in str(n)]

    def _num(self, v):
        if v in self.stoi:                            # 고빈도 상수는 통짜
            return [self._id(v)]
        return [self._id("<num>")] + [self._id("d:" + c) for c in v] + \
               [self._id("</num>")]

    def decode(self, ids):
        """구조 토큰이 무손실이므로 원문을 그대로 복원한다 (I7)."""
        toks = [self.itos[i] for i in ids
                if self.itos[i] not in ("<bos>", "<eos>", "<pad>")]
        lines, cur, buf = [], [], ""
        word = ""
        in_str = False
        pending_case = False       # switch 케이스 `key->Ln` 은 한 필드
        pending_ldef = False       # Ldef* 오버플로: 자릿수 뒤에 ':' 를 붙여야 함
        pend_bytes = []            # 유니코드 바이트 폴백 재조립 버퍼

        def flush():
            nonlocal buf, pending_case
            if buf:
                cur.append(buf); buf = ""
            pending_case = False

        def endword():
            nonlocal word, buf
            if word:
                buf += word; word = ""

        for t in toks:
            if t.startswith("b:"):
                pend_bytes.append(int(t[2:], 16))
                continue
            if pend_bytes:
                word += bytes(pend_bytes).decode("utf-8", "replace")
                pend_bytes.clear()
            if t.startswith("w:"):
                p = t[2:]
                if p == "</w>":
                    endword()
                elif p.endswith("</w>"):
                    word += p[:-4]; endword()
                else:
                    word += p
                continue
            endword()
            if t == "<nl>":
                if pending_ldef and buf:
                    buf += ":"; pending_ldef = False
                flush()
                if cur:
                    lines.append(" " * indent_of(cur[0]) + " ".join(cur))
                cur = []
            elif t == "<w>":
                if pending_ldef and buf:
                    buf += ":"; pending_ldef = False
                flush()
            elif t == "STR":
                if in_str:
                    buf += '"'; in_str = False; flush()
                else:
                    flush(); buf = '"'; in_str = True
            elif t.startswith("c:"):
                buf += t[2:]
            elif t.startswith("d:"):
                buf += t[2:]
            elif t == "<num>":
                flush()
            elif t == "</num>":
                pass
            elif t == "</>":
                buf += "/"
            elif t == "<.>":
                buf += "."
            elif t == "<:>":
                buf += ":"
            elif t == "<;>":
                buf += ";"
            elif t == "<[>":
                buf += "["
            elif t == "<(>":
                buf += "("
            elif t == "<)>":
                buf += ")"
            elif t == "<L>":
                buf += "L"
            elif t == "<newsym>":
                flush(); buf = "@"
            elif t in PRIMS:
                buf += t
            elif t == "->":
                if not buf and cur:
                    buf = cur.pop()
                buf += "->"
                pending_case = True
            elif pending_case and t == "L*":
                buf += "L"                      # 오버플로 라벨: 자릿수가 뒤에 이어진다
            elif pending_case and (t.startswith("L") and t[1:].isdigit()):
                buf += t; flush(); pending_case = False
            elif t == "Ldef*":
                flush(); buf = "L"; pending_ldef = True
            elif t in ("L*", "~T*") or (len(t) == 3 and t[0] == "#" and t[2] == "*"):
                flush(); buf = t[:-1]
            elif t.startswith("Ldef"):
                flush(); cur.append("L" + t[4:] + ":")
            elif t.startswith("@"):
                flush(); cur.append(t)
            else:
                flush(); cur.append(t)
        if pend_bytes:
            word += bytes(pend_bytes).decode("utf-8", "replace")
        endword(); flush()
        if cur:
            lines.append(" " * indent_of(cur[0]) + " ".join(cur))
        return "\n".join(lines)


# ---------------------------------------------------------------- CLI
DELIM = "\n\n@@@\n\n"


def collect(p):
    """`.sym` 파일과 collect.py 의 `shard-*.sym.gz` 를 모두 받는다."""
    if os.path.isfile(p):
        return [p]
    out = []
    for root, _d, fs in os.walk(p):
        for f in fs:
            if f.endswith(".sym") or f.endswith(".sym.gz"):
                out.append(os.path.join(root, f))
    return sorted(out)


def read_units(path):
    """파일 하나 -> 메소드 단위 텍스트 목록."""
    if path.endswith(".gz"):
        import gzip
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return [u for u in f.read().split(DELIM) if u.strip()]
    with open(path, encoding="utf-8") as f:
        return [u for u in f.read().split("\n\n") if u.strip()]


def build(a):
    g = set()
    if a.globals and os.path.exists(a.globals):
        g = {x.strip() for x in open(a.globals) if x.strip()}
    files = collect(a.path)
    if not files:
        sys.exit(f"[!] {a.path} 에서 .sym / .sym.gz 를 못 찾았습니다.\n"
                 f"    collect.py fetch 를 먼저 실행해 코퍼스를 만드세요.")
    print(f"[*] .sym {len(files):,}개", file=sys.stderr)

    ident, nums, chars = collections.Counter(), collections.Counter(), collections.Counter()
    unknown_dir = collections.Counter()
    t0, n_units = time.time(), 0
    n_files = min(len(files), a.limit) if a.limit else len(files)
    for i, f in enumerate(files):
        if a.limit and i >= a.limit:
            break
        try:
            units_ = read_units(f)
        except Exception:
            continue
        # 샤드를 통째로 합치지 않는다 (20만 단위면 문자열이 수백 MB 가 된다)
        for j, u in enumerate(units_):
            n_units += 1
            for line in u.split("\n"):
                t = line.strip().split(" ")[0] if line.strip() else ""
                if t.startswith(".") and t not in DIRECTIVES:
                    unknown_dir[t] += 1
            for kind, v in pretokenize(u, g):
                if kind == "IDENT":
                    ident[v] += 1
                elif kind == "NUM":
                    nums[v] += 1
                elif kind == "CH":
                    chars[v] += 1
            if n_units % 20000 == 0:
                _prog(i, n_files, t0, "어휘 스캔",
                      f"메소드 {n_units:,} · 식별자 {len(ident):,}", work=n_units,
                      frac=(i + (j + 1) / len(units_)) / n_files)
        _prog(i + 1, n_files, t0, "어휘 스캔",
              f"메소드 {n_units:,} · 식별자 {len(ident):,}", work=n_units,
              frac=(i + 1) / n_files)

    print(f"\n[*] 메소드 {n_units:,}  ·  고유 식별자 성분 {len(ident):,} / "
          f"숫자 {len(nums):,} / 문자 {len(chars):,}", file=sys.stderr)
    if not ident:
        sys.exit("[!] 식별자를 하나도 못 읽었습니다. 코퍼스 내용을 확인하세요.")
    rules = train_bpe(ident, a.merges)
    print(f"[*] BPE 병합 규칙 {len(rules):,}", file=sys.stderr)

    bp = BPE(rules)
    sub = collections.Counter()
    for w, c in ident.items():
        for p in bp.apply(w):
            sub[p] += c

    vocab = list(SPECIALS) + ["<num>", "</num>"]
    vocab += [f"L{i}" for i in range(MAX_LABEL)] + ["L*"]
    vocab += [f"Ldef{i}" for i in range(MAX_LABEL)] + ["Ldef*"]
    vocab += [f"#{k}{i}" for k in "FMCDS" for i in range(MAX_SYM)]
    vocab += [f"#{k}*" for k in "FMCDS"]
    vocab += [f"~T{i}" for i in range(MAX_TYPE)] + ["~T*"]
    vocab += DIRECTIVES + KINDS + FLAGS + MHKINDS + ATYPES + PRIMS + OPCODES
    vocab += ["@" + x for x in sorted(g)]
    vocab += [n for n, c in nums.most_common(a.num_vocab)]
    vocab += ["d:" + c for c in "0123456789.-+eE"] + ["d:I", "d:n", "d:f", "d:i", "d:t", "d:y", "d:a", "d:N"]
    vocab += [f"b:{b:02x}" for b in range(256)]        # 최종 폴백 (유니코드)
    vocab += ["c:" + chr(c) for c in range(0x20, 0x7F)]
    vocab += ["c:" + c for c, _ in chars.most_common(a.char_vocab)]
    # 문자 폴백 (필수). 빌드 시 본 문자만 넣으면 다른 코퍼스에서 <unk> 가 난다.
    # 자바 식별자·패키지에 쓰일 수 있는 인쇄 가능 ASCII 전체를 무조건 포함한다.
    alpha = {chr(c) for c in range(0x20, 0x7F)}
    for w in ident:
        alpha.update(w)
    vocab += ["w:" + c for c in sorted(alpha)] + ["w:</w>"]
    vocab += ["w:" + s for s, _ in sub.most_common(a.subword_vocab)]
    seen, uniq = set(), []
    for t in vocab:
        if t not in seen:
            seen.add(t); uniq.append(t)

    json.dump({"vocab": uniq, "merges": rules, "globals": sorted(g)},
              open(a.out, "w"), ensure_ascii=False)
    if unknown_dir:
        print(f"[!] 어휘에 없는 지시자 발견 — DIRECTIVES/SUBDIRECTIVES 에 추가 필요:",
              file=sys.stderr)
        for d, c in unknown_dir.most_common(10):
            print(f"      {d}  x{c:,}", file=sys.stderr)
    print(f"[*] 어휘 {len(uniq):,} -> {a.out}", file=sys.stderr)
    comp = collections.Counter()
    for t in uniq:
        comp[t.split(":")[0] if ":" in t[:2] else "구조/심볼"] += 1
    for k, v in comp.most_common():
        lbl = {"w": "서브워드", "c": "문자", "d": "숫자자리"}.get(k, k)
        print(f"    {lbl:<12}{v:>8,}", file=sys.stderr)


def encode(a):
    d = json.load(open(a.vocab))
    tk = Tokenizer(d["vocab"], [tuple(r) for r in d["merges"]], d["globals"])
    files = collect(a.path)
    if not files:
        sys.exit(f"[!] {a.path} 에서 .sym / .sym.gz 를 못 찾았습니다.")
    print(f"[*] .sym {len(files):,}개, 어휘 {len(d['vocab']):,}", file=sys.stderr)

    lens, ok, bad, unk, tot = [], 0, 0, 0, 0
    samples = []
    t0, n_files = time.time(), (min(len(files), a.limit) if a.limit else len(files))
    for i, f in enumerate(files):
        if a.limit and i >= a.limit:
            break
        try:
            units = read_units(f)
        except Exception:
            continue
        for j, unit in enumerate(units):
            unit = unit.strip()
            if not unit:
                continue
            if len(lens) % 20000 == 0:
                _prog(i, n_files, t0, "인코딩",
                      f"메소드 {len(lens):,} · 불일치 {bad:,}", work=len(lens),
                      frac=(i + (j + 1) / max(1, len(units))) / n_files)
            ids = tk.encode(unit)
            lens.append(len(ids))
            tot += len(ids)
            unk += sum(1 for x in ids if x == tk.stoi["<unk>"])
            back = tk.decode(ids)
            if back.strip() == unit.strip():
                ok += 1
            else:
                bad += 1
                if len(samples) < a.show_bad:
                    samples.append((f, unit, back))
    _prog(n_files, n_files, t0, "인코딩",
          f"메소드 {len(lens):,} · 불일치 {bad:,}", work=len(lens), frac=1.0)
    print(file=sys.stderr)
    n = ok + bad
    if not lens:
        sys.exit("[!] 인코딩된 단위가 0개입니다 (샤드가 비었을 수 있습니다).")
    import statistics as st
    lens.sort()
    print(f"\n=== I7 왕복 (encode -> decode == 원문) ===", file=sys.stderr)
    print(f"  일치 {ok:,}/{n:,}  ({ok / max(1, n) * 100:.2f}%)", file=sys.stderr)
    print(f"  <unk> 비율 {unk / max(1, tot) * 100:.4f}%", file=sys.stderr)
    print(f"\n=== 토큰 길이 (메소드 단위) ===", file=sys.stderr)
    print(f"  중앙값 {st.median(lens):.0f}  평균 {st.mean(lens):.1f}  "
          f"p95 {lens[int(len(lens) * .95)]:,}  최대 {lens[-1]:,}", file=sys.stderr)
    print(f"  512 이내 {sum(1 for x in lens if x <= 512) / len(lens) * 100:.2f}%",
          file=sys.stderr)
    for f, a1, b1 in samples:
        print(f"\n[불일치] {f}", file=sys.stderr)
        import difflib
        for line in list(difflib.unified_diff(a1.split("\n"), b1.split("\n"),
                                              "orig", "decoded", lineterm=""))[:12]:
            print("  " + line, file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("path"); b.add_argument("--globals")
    b.add_argument("-o", "--out", default="vocab.json")
    b.add_argument("--merges", type=int, default=8000)
    b.add_argument("--subword-vocab", type=int, default=12000)
    b.add_argument("--char-vocab", type=int, default=512)
    b.add_argument("--num-vocab", type=int, default=512)
    b.add_argument("--limit", type=int)
    b.set_defaults(fn=build)
    e = sub.add_parser("encode")
    e.add_argument("path"); e.add_argument("--vocab", default="vocab.json")
    e.add_argument("--limit", type=int)
    e.add_argument("--show-bad", type=int, default=2)
    e.set_defaults(fn=encode)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
