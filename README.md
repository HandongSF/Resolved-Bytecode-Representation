# Resolved-Bytecode-Representation

JVM 바이트코드의 보안 취약점을 **소스 코드 없이** 수리하기 위한 중간 표현(IR)입니다.

상수풀 인덱스·바이트 오프셋·스택맵 프레임을 이름과 라벨로 **해소(resolve)** 하고,
그것들은 재조립기가 다시 생성합니다. 모델은 패치만 쓰면 됩니다.

---

## 왜 필요한가

바이트코드는 **읽기보다 쓰기가 어렵다.** 한 메소드에 명령 하나를 끼워 넣으려면
상수풀 항목, `code_length`, `Code.attribute_length`, 분기 오프셋, 예외표 경계,
`LineNumberTable`, `LocalVariableTable`, `StackMapTable` 프레임 델타,
`max_stack`/`max_locals`, `invokeinterface` 인자 개수를 전부 다시 맞춰야 한다.

실측: zstd 디컴프레서의 경계 검사 하나를 고치는 데 **7종 56개 값**을 재계산해야 했다
(`lload_2` 1바이트가 `lload 11` 2바이트가 되어 코드가 늘고 오프셋 계열이 전부 밀린다).
같은 수정을 이 IR 로 하면 **피연산자 3개를 바꾸면 끝이다.**

---

## 표현

`.class` 한 메소드가 이렇게 된다.

```
.class net/sourceforge/plantuml/security/SURL
.super java/lang/Object
.method public readRasterImageFromURL ()Ljava/awt/image/BufferedImage;
.symbols
  #M0 METHOD .isUrlOk:()Z
  #M1 METHOD .getBytes:()[B
  #C0 CLASS javax/swing/ImageIcon
  #M2 METHOD javax/swing/ImageIcon.<init>:([B)V
  #M3 METHOD ~/SecurityUtils.readRasterImage:(Ljavax/swing/ImageIcon;)Ljava/awt/image/BufferedImage;
  #M4 METHOD net/sourceforge/plantuml/log/Logme.error:(Ljava/lang/Throwable;)V
.code
  aload 0
  invokespecial #M0
  ifeq L6
L0:
  aload 0
  invokevirtual #M1
  astore 1
  aload 1
  ifnull L1
  aload 1
  arraylength
  ifne L3
L1:
  aconst_null
L2:
  areturn
L3:
  new #C0
  dup
  aload 1
  invokespecial #M2
  astore 2
  aload 2
  invokestatic #M3
L4:
  areturn
L5:
  astore 1
  aload 1
  invokestatic #M4
L6:
  aconst_null
  areturn
.catch L0 L2 L5 java/lang/Exception
.catch L3 L4 L5 java/lang/Exception
.end
```

### 표기 규칙

| 표기 | 뜻 |
|---|---|
| `.name:desc` | 자기 클래스의 멤버 |
| `~/X.name:desc` | 같은 패키지의 클래스 |
| `full/path.name:desc` | 전체 경로 |
| `@X` | 전역 어휘(`ir/globals.txt`, 512개)에 있는 참조 — 선언 없이 인라인 |
| `#M0` `#F0` `#C0` `#D0` | 메소드/인터페이스 · 필드 · 클래스 · invokedynamic 선언 |
| `L0:` / `.catch L0 L2 L5 <타입>` | 분기·예외표를 바이트 오프셋 대신 라벨로 |
| `$0` | 새 지역변수 슬롯 요청 (실제 번호는 재조립기가 정한다) |

**없는 것**: 상수풀 인덱스, 바이트 오프셋, `code_length`, `max_stack`/`max_locals`,
`StackMapTable`, `LineNumberTable`. 전부 재조립기가 생성한다.

### 인라인 모드 (`--inline`)

참조를 전부 `@` 인라인으로 써서 `.symbols` 섹션을 없앤다.
invokedynamic(`LAMBDA`/`CONCAT`)은 `.sam`/`.impl`/`.inst`/`.recipe` 하위 필드가 필요해
한 줄로 접을 수 없으므로 선언으로 남는다.

측정(1,003쌍 중 판독 가능한 991건):

| | |
|---|---|
| 항등 왕복 opcode 열 보존 | 991/991 = **100.0%** |
| 크기 (문항별 중앙) | **−1.7%** (전체 합계 +3.9%) |
| 인라인이 더 짧아진 문항 | 628/991 = **63.4%** |
| `.symbols` 가 완전히 사라진 문항 | 840/991 = **84.8%** |

선언된 심볼의 **77.4% 가 한 번만 쓰인다**(평균 1.51회)는 점이 배경이다.
기본값은 심볼 테이블 형태이고, 인라인은 플래그다.

---

## 설치

```bash
# 자바 (재조립기 + 검증기) — JDK 24 이상
#   VerifyLenient 가 쓰는 java.lang.classfile 은 JDK 24 에서 정식 API 가 됐다
#   (JDK 22·23 에서는 preview 라 --enable-preview 가 필요하다)
mvn -q compile                        # ASM 9.9.1 을 내려받고 ir/ + verify/ 를 컴파일
mvn -q dependency:copy-dependencies   # ASM jar 를 target/dependency/ 로 모은다

# 파이썬 (IR 생성기 + 토크나이저) — 표준 라이브러리만. 설치할 것 없음
python3 --version       # 3.10+
```

---

## 사용법

### 1. `.class` → IR

```bash
python3 ir/symbolize.py <Target.class> --method <메소드이름> --globals ir/globals.txt
python3 ir/symbolize.py <Target.class> --globals ir/globals.txt          # 전체 메소드
python3 ir/symbolize.py <Target.class> --globals ir/globals.txt --inline # 인라인 모드
python3 ir/symbolize.py <dir>/ --batch <out>/ --globals ir/globals.txt   # 코퍼스 일괄 변환
```

### 2. IR 편집

취약점을 고친다. 상수풀·오프셋·프레임은 **건드리지 않는다.**

### 3. IR → `.class` (재조립)

```bash
CP=$(ls target/dependency/*.jar | tr '\n' ':')target/classes
java -cp "$CP" Desymbolize roundtrip <원본.class> <편집한.sym> <출력.class>
```

출력:

```
units=1 replaced=1 added=0 newfields=0  23109 -> 22739 bytes
  I5 opcode 열 보존 : OK                 ← 의도한 변경 외에 opcode 열이 바뀌지 않았는가
  I3 verifier       : OK                 ← JVM 검증기 (엄격 — 의존 클래스가 필요하다)
```

`batch` 모드도 있다: `Desymbolize batch <원본디렉터리> <IR디렉터리> <결과.csv>`

### 4. 검증

내장 `I3 verifier` 는 **엄격 검증기**라 의존 클래스가 없으면 패치가 맞아도 실패한다
(`Could not resolve class ...`). 실측으로 **67.8% 의 건에서 쓸 수 없었다.**
그 경우 `verify/VerifyLenient` 를 쓴다 — `ClassHierarchyResolver` 로 의존성 부재를
우회한다.

```bash
java -cp target/classes VerifyLenient <출력.class>     # PASS / FAIL
```

엄격 검증기가 실패한 40건 표본에서 `VerifyLenient` 는 **37/40 = 92.5%** 를 통과시켰다.

### 5. 토크나이즈

```bash
python3 tokenizer/symtok.py build <IR디렉터리>/ --globals ir/globals.txt -o vocab.json
python3 tokenizer/symtok.py encode <파일.sym> --vocab vocab.json
python3 tokenizer/token_roles.py --vocab vocab.json   # 어휘 토큰의 역할 분포
```

`build` 는 구조/심볼 토큰 · 서브워드 · 바이트 · 문자 · 숫자 자리를 섞은 어휘를 만들고,
`encode` 는 **왕복 검증**(encode → decode == 원문)과 `<unk>` 비율을 함께 보고한다.

---

## 표현 상한

gold 패치를 이 IR 로 쓰고 재조립해 **동작하는 `.class` 가 되는지**를 991건 전부에서
측정했다. 여기서 실패하는 건은 어떤 모델도 이 표현으로는 고칠 수 없다(모델 무관 상한).

| 단계 | 상한 |
|---|---|
| 메소드 단위 IR, 초기 | 61.0% |
| + `.newfield` / `.newmethod` (필드·메소드 신설 문법) | 78.6% |
| + IR 재생성 · 포맷 버전별 writer · 추이적 폐쇄 | 97.2% |
| + 람다 `.impl` 핸들까지 폐쇄 추적 | **99.3%** |

비교: 원본 `.class` 16진 덤프를 입력으로 주는 경우 **94.6%** (파일 64KB 초과 54건이 탈락).
IR 은 입력이 항상 메소드 단위라 컨텍스트 예산과 무관하다 — 8KB 예산에서는 16진이
49.9% 로 떨어진다.

**토큰 비교** (같은 클래스, 중앙값):

| 표현 | 토큰 |
|---|---|
| IR (메소드 단위) | **512** |
| 역컴파일 소스 (CFR, 클래스 단위) | 2,155 |
| 16진 덤프 (클래스 단위) | 6,707 |

---

## 디렉터리

```
ir/         symbolize.py        .class -> IR
            Desymbolize.java    IR -> .class (ASM 기반 재조립)
            globals.txt         전역 어휘 512개 (런타임 필수)
tokenizer/  symtok.py           IR 전용 토크나이저 (build / encode)
            token_roles.py      어휘 토큰 역할 분류
verify/     VerifyLenient.java  의존성 없이 .class 검증
```

---

## 관련

- [ByteTok](https://github.com/jonghyuk/ByteTok) — JVM 바이트코드용 토크나이저.
  자연어와 바이트코드의 차이를 이용한 토크나이즈 기법을 연구한다.

## 라이선스

TBD
