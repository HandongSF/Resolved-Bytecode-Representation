#!/usr/bin/env python3
"""
token_roles.py - 어휘의 각 토큰이 무슨 역할인지 분류한다.

균등 span masking 은 학습 신호의 81.5% 를 이름 글자에 쓴다(실측).
그런데 이름은 임의 식별자라 문맥으로 맞힐 수 없고, 수리 과제에서
모델이 실제로 해야 하는 일은 대개 기존 심볼을 지목하는 것이다.
결과적으로 구조는 못 배운다 (명령어 24.8%, 심볼참조 29.4%).

역할을 알면 무엇을 가릴지 고를 수 있다. 역할은 토큰 ID 만으로 정해지므로
어휘에서 한 번 계산해 두면 학습 중에는 배열 조회로 끝난다.

역할
    STRUCT   .class .super .method .symbols .code .end · 줄바꿈 · 접근 제어자
    OPCODE   aload invokevirtual ...
    SYMREF   #F0 #M0 #C0 #I0 #D0 ~T0
    LABEL    L0 ...
    NUM      정수
    GLOBAL   @java/lang/Object.<init>:()V
    NAME     이름 조각 (서브워드 · 바이트 폴백)
    SPECIAL  <pad> <bos> <eos> <unk> <mask_k>

사용:
    python3 token_roles.py --vocab vocab.json -o roles.json
"""

import argparse
import collections
import json
import re
import sys

ROLES = ["SPECIAL", "STRUCT", "OPCODE", "SYMREF", "LABEL", "NUM", "GLOBAL", "NAME"]
RID = {r: i for i, r in enumerate(ROLES)}

# 접근 제어자·타입 키워드는 명령어가 아니라 구조에 가깝다
_MODIFIERS = {
    "public", "private", "protected", "static", "final", "abstract",
    "synchronized", "native", "transient", "volatile", "strictfp",
    "bridge", "synthetic", "varargs", "enum", "mandated", "any", "default",
}


# 구분자(<nl> </> <;> <(> ...)는 SPECIAL(가중치 0.0)로 둔다.
#
# 이들은 심볼릭 코퍼스의 48.6% 를 차지한다 — 구분자 27.0% + 줄바꿈 21.6%.
# 그런데 문맥에서 거의 확정적이다: L 뒤에는 클래스명이 오고 ; 로 닫히며,
# 명령어 뒤에는 줄바꿈이 온다. 가려도 배울 것이 없다.
#
# 한 번 <nl> 을 STRUCT(0.5)로 올려봤는데, 이름(0.3)보다 높은 가중치를 준 셈이
# 되어 마스킹의 32.3% 가 줄바꿈에 쓰였다. 되돌린다.
#
# 가중치 0.0 이어도 구간에 휩쓸려 들어가는 것은 막을 수 없다(실측 7.7%).
# 코퍼스의 절반을 차지하는 토큰이라 구조적으로 불가피하다 —
# hexform 은 같은 자리가 10.5% 뿐이다. 이것이 표기법의 실제 차이다.
def role_of(tok):
    if tok.startswith("<") and tok.endswith(">"):
        return "SPECIAL"
    if tok.startswith("."):
        return "STRUCT"
    if re.fullmatch(r"(#[A-Z]|~T)\d+", tok):
        return "SYMREF"
    if re.fullmatch(r"L\d+", tok):
        return "LABEL"
    if tok.startswith("@"):
        return "GLOBAL"
    if re.fullmatch(r"-?\d+", tok):
        return "NUM"
    if tok.startswith("w:") or tok.startswith("b:"):
        return "NAME"
    if re.fullmatch(r"[a-z][a-z0-9_]*", tok):
        return "STRUCT" if tok in _MODIFIERS else "OPCODE"
    return "NAME"


def build(vocab):
    return [RID[role_of(t)] for t in vocab]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vocab", required=True)
    ap.add_argument("-o", "--out", default="roles.json")
    a = ap.parse_args()

    d = json.load(open(a.vocab))
    vocab = d["vocab"]
    roles = build(vocab)

    cnt = collections.Counter(ROLES[r] for r in roles)
    print(f"[*] 어휘 {len(vocab):,}", file=sys.stderr)
    print(f"\n  {'역할':<10}{'토큰 수':>9}{'비율':>8}", file=sys.stderr)
    for r in ROLES:
        print(f"  {r:<10}{cnt[r]:>9,}{cnt[r] / len(vocab) * 100:>7.1f}%",
              file=sys.stderr)

    print(f"\n  예시", file=sys.stderr)
    seen = collections.defaultdict(list)
    for t, r in zip(vocab, roles):
        if len(seen[ROLES[r]]) < 5:
            seen[ROLES[r]].append(t)
    for r in ROLES:
        if seen[r]:
            print(f"    {r:<10}{seen[r]}", file=sys.stderr)

    json.dump({"roles": ROLES, "by_id": roles}, open(a.out, "w"))
    print(f"\n[*] -> {a.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
