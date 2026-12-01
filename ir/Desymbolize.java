import org.objectweb.asm.*;
import org.objectweb.asm.commons.InstructionAdapter;
import org.objectweb.asm.tree.ClassNode;
import org.objectweb.asm.tree.FieldNode;
import org.objectweb.asm.tree.MethodNode;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.stream.Stream;

/**
 * Desymbolize - 심볼릭 표현 -> .class (SPEC v1)
 *
 * symbolize.py 의 역함수. 심볼 테이블을 읽어 #F0/#M0/#D0 를 실제 참조로 되돌리고,
 * ASM MethodVisitor 로 MethodNode 를 만든 뒤 원본 ClassNode 의 해당 메소드를 교체한다.
 * CP / 오프셋 / StackMapTable / max_stack / max_locals 는 COMPUTE_FRAMES 가 재생성한다(D13).
 *
 * 사용:
 *   # 항등 왕복 검증: 원본 .class + 그 심볼릭 텍스트 -> 재조립 -> 검증
 *   java Desymbolize roundtrip <orig.class> <symbolic.txt> [out.class]
 *
 * 빌드:
 *   javac -cp "jars/asm-9.9.1.jar:jars/asm-tree-9.9.1.jar:jars/asm-commons-9.9.1.jar" Desymbolize.java
 */
public class Desymbolize {

    // 표현에서 의도적으로 통합한 인코딩들 (D8/D9). 비교 시 같은 값으로 접는다.
    static final int C_INT = -1001, C_LONG = -1002, C_FLOAT = -1003, C_DOUBLE = -1004;


    // ---------- 심볼 테이블 항목 ----------
    static final class Sym {
        String kind;          // FIELD/METHOD/IFACE/CLASS/LAMBDA/CONCAT/RECORD/INDY
        String owner, name, desc;
        // indy 전용
        String sam, inst, recipe;
        int implKind = -1;
        String implOwner, implName, implDesc;
        Handle bsm;
        List<Object> args = new ArrayList<>();
    }

    static final Map<String, Integer> MH = Map.of(
            "getField", Opcodes.H_GETFIELD, "getStatic", Opcodes.H_GETSTATIC,
            "putField", Opcodes.H_PUTFIELD, "putStatic", Opcodes.H_PUTSTATIC,
            "invokeVirtual", Opcodes.H_INVOKEVIRTUAL, "invokeStatic", Opcodes.H_INVOKESTATIC,
            "invokeSpecial", Opcodes.H_INVOKESPECIAL, "newInvokeSpecial", Opcodes.H_NEWINVOKESPECIAL,
            "invokeInterface", Opcodes.H_INVOKEINTERFACE);

    static final Handle LAMBDA_MF = new Handle(Opcodes.H_INVOKESTATIC,
            "java/lang/invoke/LambdaMetafactory", "metafactory",
            "(Ljava/lang/invoke/MethodHandles$Lookup;Ljava/lang/String;Ljava/lang/invoke/MethodType;"
            + "Ljava/lang/invoke/MethodType;Ljava/lang/invoke/MethodHandle;Ljava/lang/invoke/MethodType;)"
            + "Ljava/lang/invoke/CallSite;", false);

    static final Handle CONCAT_MF = new Handle(Opcodes.H_INVOKESTATIC,
            "java/lang/invoke/StringConcatFactory", "makeConcatWithConstants",
            "(Ljava/lang/invoke/MethodHandles$Lookup;Ljava/lang/String;Ljava/lang/invoke/MethodType;"
            + "Ljava/lang/String;[Ljava/lang/Object;)Ljava/lang/invoke/CallSite;", false);

    // ---------- 하나의 심볼릭 메소드 ----------
    static final class Unit {
        String owner, superName, name, desc;
        int access;
        int slotBase = -1;                       // 원본 max_locals
        Map<String, Integer> fresh = new LinkedHashMap<>();   // $k -> 실제 슬롯
        List<String> warns = new ArrayList<>();
        Map<String, Sym> syms = new LinkedHashMap<>();
        List<String> code = new ArrayList<>();
        List<String[]> catches = new ArrayList<>();
        List<String[]> newFields = new ArrayList<>();   // 확장: .newfield
    }

    static final Map<String, Integer> ACC = new LinkedHashMap<>();
    static {
        ACC.put("public", Opcodes.ACC_PUBLIC); ACC.put("private", Opcodes.ACC_PRIVATE);
        ACC.put("protected", Opcodes.ACC_PROTECTED); ACC.put("static", Opcodes.ACC_STATIC);
        ACC.put("final", Opcodes.ACC_FINAL); ACC.put("synchronized", Opcodes.ACC_SYNCHRONIZED);
        ACC.put("bridge", Opcodes.ACC_BRIDGE); ACC.put("varargs", Opcodes.ACC_VARARGS);
        ACC.put("native", Opcodes.ACC_NATIVE); ACC.put("abstract", Opcodes.ACC_ABSTRACT);
        ACC.put("strict", Opcodes.ACC_STRICT); ACC.put("synthetic", Opcodes.ACC_SYNTHETIC);
    }

    // ---------- 파서 ----------
    static List<Unit> parse(String text) {
        List<Unit> units = new ArrayList<>();
        Unit u = null;
        String section = "";
        Sym last = null;
        for (String raw : text.split("\n")) {
            String line = raw.strip();
            if (line.isEmpty()) continue;
            if (line.startsWith(".class ")) {
                u = new Unit(); u.owner = line.substring(7).strip(); units.add(u);
                section = ""; continue;
            }
            if (u == null) continue;
            if (line.startsWith(".super ")) { u.superName = line.substring(7).strip(); continue; }
            if (line.startsWith(".method ")) {
                // 마지막 두 토큰이 항상 name, desc 다. 앞에서 플래그를 먹으면
                // 메소드 이름이 우연히 플래그 단어와 같을 때(바이트코드는 허용) 인덱스가 넘친다.
                String[] w = line.substring(8).strip().split("\\s+");
                if (w.length < 2) { u.name = w.length > 0 ? w[0] : ""; u.desc = ""; continue; }
                int acc = 0;
                for (int k = 0; k < w.length - 2; k++) {
                    Integer f = ACC.get(w[k]);
                    if (f != null) acc |= f;
                }
                u.access = acc;
                u.name = w[w.length - 2];
                u.desc = w[w.length - 1];
                continue;
            }
            if (line.equals(".types")) { section = "types"; continue; }   // D20': 입력 전용
            if (line.equals(".symbols")) { section = "sym"; continue; }
            if (line.equals(".code")) { section = "code"; continue; }
            if (line.equals(".end")) { section = ""; continue; }
            if (line.startsWith(".catch ")) {
                u.catches.add(line.substring(7).strip().split("\\s+")); continue;
            }
            // 확장: .newfield <name>:<desc> [flags...]  — 클래스에 필드를 신설한다
            if (line.startsWith(".newfield ")) {
                u.newFields.add(line.substring(10).strip().split("\\s+")); continue;
            }
            if (section.equals("sym")) {
                if (line.startsWith(".")) { applyField(last, line, u); continue; }
                String[] w = line.split("\\s+", 3);
                if (w.length < 2) continue;
                Sym s = new Sym(); s.kind = w[1];
                String body = w.length > 2 ? w[2] : "";
                if (s.kind.equals("CLASS")) {
                    s.owner = expand(body, u);
                } else if (s.kind.equals("FIELD") || s.kind.equals("METHOD") || s.kind.equals("IFACE")) {
                    split(expand(body, u), s);
                } else {                                  // LAMBDA/CONCAT/RECORD/INDY
                    int c = body.lastIndexOf(':');
                    s.name = body.substring(0, c); s.desc = body.substring(c + 1);
                }
                u.syms.put(w[0], s); last = s;
                continue;
            }
            if (section.equals("types")) continue;   // 후보 테이블은 모델 입력용이라 역변환에 불필요
            if (section.equals("code")) u.code.add(line);
        }
        return units;
    }

    static void applyField(Sym s, String line, Unit u) {
        if (s == null) return;
        String[] w = line.split("\\s+", 2);
        String v = w.length > 1 ? w[1] : "";
        switch (w[0]) {
            case ".sam" -> s.sam = v;
            case ".inst" -> s.inst = v.equals("=sam") ? s.sam : v;
            case ".recipe" -> s.recipe = unesc(v);
            case ".impl" -> {
                String[] p = v.split("\\s+", 2);
                if (p.length < 2 || MH.get(p[0]) == null) break;
                s.implKind = MH.get(p[0]);
                Sym t = new Sym(); split(expand(p[1], u), t);
                s.implOwner = t.owner; s.implName = t.name; s.implDesc = t.desc;
            }
            case ".bsm" -> {
                String[] p = v.split("\\s+", 2);
                if (p.length < 2 || MH.get(p[0]) == null) break;
                Sym t = new Sym(); split(expand(p[1], u), t);
                s.bsm = new Handle(MH.get(p[0]), t.owner, t.name, t.desc,
                        p[0].equals("invokeInterface"));
            }
            case ".arg" -> s.args.add(constOf(v));
            default -> { }
        }
    }

    /**
     * D22 — 새 지역 변수는 max_locals 뒤에 잡는다.
     *
     * `$0`, `$1` 은 "새 슬롯을 달라" 는 요청이다. 실제 번호는 여기서 정하므로
     * 모델이 번호를 고를 일이 없고, 살아 있는 슬롯과 충돌할 수 없다.
     * verifier 는 타입 호환 덮어쓰기를 잡지 못하므로(I9: slot_clash 100% 통과)
     * 검증이 아니라 이 규칙으로 막는다.
     *
     * 원본 max_locals 이상의 생 번호가 오면 모델이 슬롯을 지어낸 것이다.
     * 새 슬롯으로 재배치하고 경고를 남긴다.
     */
    static int slot(Unit u, String tok) {
        if (tok.startsWith("$")) {
            Integer got = u.fresh.get(tok);
            if (got != null) return got;
            int at = nextFree(u);
            u.fresh.put(tok, at);
            return at;
        }
        int n;
        try { n = Integer.parseInt(tok); }
        catch (NumberFormatException e) {
            u.warns.add("bad_slot:" + tok);
            return nextFree(u);
        }
        if (u.slotBase >= 0 && n >= u.slotBase) {
            String k = "raw" + n;
            Integer got = u.fresh.get(k);
            if (got != null) return got;
            int at = nextFree(u);
            u.fresh.put(k, at);
            u.warns.add("invented_slot:" + n + "->" + at);
            return at;
        }
        return n;
    }

    /** 이미 잡아 준 새 슬롯들의 폭을 고려해 다음 빈 자리를 준다. */
    static int nextFree(Unit u) {
        int at = Math.max(u.slotBase, 0);
        for (Map.Entry<String, Integer> e : u.fresh.entrySet())
            at = Math.max(at, e.getValue() + width(u, e.getKey()));
        return at;
    }

    /** long/double 은 슬롯 두 칸을 쓴다. 정의하는 store 명령어에서 폭을 읽는다. */
    static int width(Unit u, String key) {
        String tok = key.startsWith("raw") ? key.substring(3) : key;
        for (String l : u.code) {
            String[] w = l.split("\\s+");
            if (w.length < 2) continue;
            String a = w[1];
            if (!(a.equals(tok) || a.equals("$" + tok) || a.equals(key))) continue;
            if (w[0].equals("lstore") || w[0].equals("dstore")
                    || w[0].equals("lload") || w[0].equals("dload")) return 2;
        }
        return 1;
    }

    /** D5/D6/D7 역변환: `.x`, `~/x`, `@x` 를 완전한 이름으로 되돌린다. */
    static String expand(String s, Unit u) {
        if (s.startsWith("@")) return expand(s.substring(1), u);   // 확장: @ 뒤 축약(.x, ~/x)도 푼다
        if (s.startsWith(".")) return u.owner + s;
        if (s.startsWith("~/")) {
            int i = u.owner.lastIndexOf('/');
            return (i < 0 ? "" : u.owner.substring(0, i) + "/") + s.substring(2);
        }
        return s;
    }

    static void split(String full, Sym s) {
        int d = full.indexOf('.');
        int c = full.lastIndexOf(':');
        if (d < 0 || c < 0) { s.owner = full; return; }
        s.owner = full.substring(0, d);
        s.name = full.substring(d + 1, c);
        s.desc = full.substring(c + 1);
    }

    static Object constOf(String v) {
        String[] w = v.split("\\s+", 2);
        return switch (w[0]) {
            case "iconst" -> Integer.parseInt(w[1]);
            case "lconst" -> Long.parseLong(w[1]);
            case "fconst" -> Float.parseFloat(w[1]);
            case "dconst" -> Double.parseDouble(w[1]);
            case "sconst" -> unesc(w[1]);
            case "cconst" -> Type.getObjectType(w[1]);
            case "mtconst" -> Type.getMethodType(w[1]);
            default -> w.length > 1 ? w[1] : w[0];
        };
    }

    static String unesc(String s) {
        if (s.length() >= 2 && s.charAt(0) == '"') s = s.substring(1, s.length() - 1);
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c != '\\') { b.append(c); continue; }
            char n = s.charAt(++i);
            switch (n) {
                case 'n' -> b.append('\n');
                case 'r' -> b.append('\r');
                case 't' -> b.append('\t');
                case 'u' -> { b.append((char) Integer.parseInt(s.substring(i + 1, i + 5), 16)); i += 4; }
                default -> b.append(n);
            }
        }
        return b.toString();
    }

    // ---------- 코드 방출 ----------
    static void emit(Unit u, MethodVisitor mv) {
        InstructionAdapter ia = new InstructionAdapter(mv);
        Map<String, Label> labels = new HashMap<>();
        for (String[] c : u.catches)
            for (int i = 0; i < 3; i++) labels.computeIfAbsent(c[i], k -> new Label());
        for (String l : u.code) {
            if (l.endsWith(":") && l.startsWith("L")) labels.computeIfAbsent(l.substring(0, l.length() - 1), k -> new Label());
            int sp = l.indexOf(' ');
            if (sp > 0) {
                String a = l.substring(sp + 1).strip();
                if (a.startsWith("L") && a.matches("L\\d+")) labels.computeIfAbsent(a, k -> new Label());
                if (l.startsWith("switch ")) for (String tk : a.split("[\\s{}]+"))
                    if (tk.contains("->")) {
                        String t = tk.substring(tk.indexOf("->") + 2);
                        labels.computeIfAbsent(t, k -> new Label());
                    } else if (tk.startsWith("default->")) labels.computeIfAbsent(tk.substring(9), k -> new Label());
            }
        }
        mv.visitCode();
        for (String[] c : u.catches)
            mv.visitTryCatchBlock(labels.get(c[0]), labels.get(c[1]), labels.get(c[2]),
                    c[3].equals("any") ? null : c[3]);
        for (String l : u.code) {
            if (l.endsWith(":") && l.matches("L\\d+:")) {
                mv.visitLabel(labels.get(l.substring(0, l.length() - 1)));
                continue;
            }
            String[] w = l.split("\\s+");
            String op = w[0];
            switch (op) {
                case "iconst" -> ia.iconst(Integer.parseInt(w[1]));
                case "lconst" -> ia.lconst(Long.parseLong(w[1]));
                case "fconst" -> ia.fconst(Float.parseFloat(w[1]));
                case "dconst" -> ia.dconst(Double.parseDouble(w[1]));
                case "sconst" -> mv.visitLdcInsn(unesc(l.substring(op.length() + 1).strip()));
                case "cconst" -> {
                    Sym s = u.syms.get(w[1]);
                    mv.visitLdcInsn(Type.getObjectType(s != null ? s.owner : expand(w[1], u)));
                }
                case "mtconst" -> mv.visitLdcInsn(Type.getMethodType(w[1]));
                case "iinc" -> mv.visitIincInsn(slot(u, w[1]), Integer.parseInt(w[2]));
                case "newarray" -> mv.visitIntInsn(Opcodes.NEWARRAY, atype(w[1]));
                case "switch" -> emitSwitch(l, labels, mv);
                default -> emitGeneric(op, w, l, u, labels, mv);
            }
        }
        mv.visitMaxs(0, 0);          // COMPUTE_FRAMES 가 재계산
        mv.visitEnd();
    }

    static int atype(String s) {
        return switch (s) {
            case "boolean" -> 4; case "char" -> 5; case "float" -> 6; case "double" -> 7;
            case "byte" -> 8; case "short" -> 9; case "int" -> 10; default -> 11;
        };
    }

    static void emitSwitch(String l, Map<String, Label> labels, MethodVisitor mv) {
        String def = null;
        List<int[]> keys = new ArrayList<>();
        List<Label> tl = new ArrayList<>();
        for (String tk : l.split("[\\s{}]+")) {
            if (tk.startsWith("default->")) { def = tk.substring(9); continue; }
            int i = tk.indexOf("->");
            if (i <= 0) continue;
            keys.add(new int[]{Integer.parseInt(tk.substring(0, i))});
            tl.add(labels.get(tk.substring(i + 2)));
        }
        int[] k = new int[keys.size()];
        for (int i = 0; i < k.length; i++) k[i] = keys.get(i)[0];
        mv.visitLookupSwitchInsn(labels.get(def), k, tl.toArray(new Label[0]));
    }

    static void emitGeneric(String op, String[] w, String l, Unit u,
                            Map<String, Label> labels, MethodVisitor mv) {
        Integer opc = OPCODES.get(op);
        if (opc == null) throw new IllegalArgumentException("unknown op: " + l);
        if (w.length == 1) { mv.visitInsn(opc); return; }
        String a = w[1];
        if (a.matches("L\\d+")) { mv.visitJumpInsn(opc, labels.get(a)); return; }
        if (a.startsWith("#") || a.startsWith("@") || a.startsWith(".") || a.startsWith("~/")
                || a.contains(".")) {
            Sym s = u.syms.get(a);
            if (s == null) { s = new Sym(); split(expand(a, u), s); }
            switch (op) {
                case "getstatic", "putstatic", "getfield", "putfield" ->
                        mv.visitFieldInsn(opc, s.owner, s.name, s.desc);
                case "invokevirtual", "invokespecial", "invokestatic", "invokeinterface" ->
                        mv.visitMethodInsn(opc, s.owner, s.name, s.desc,
                                op.equals("invokeinterface"));
                case "new", "anewarray", "checkcast", "instanceof" ->
                        mv.visitTypeInsn(opc, s.owner);
                case "multianewarray" ->
                        mv.visitMultiANewArrayInsn(s.owner, Integer.parseInt(w[2]));
                case "invokedynamic" -> indy(s, mv);
                default -> throw new IllegalArgumentException("sym op? " + l);
            }
            return;
        }
        mv.visitVarInsn(opc, slot(u, a));
    }

    static void indy(Sym s, MethodVisitor mv) {
        switch (s.kind) {
            case "LAMBDA" -> mv.visitInvokeDynamicInsn(s.name, s.desc, LAMBDA_MF,
                    Type.getMethodType(s.sam),
                    new Handle(s.implKind, s.implOwner, s.implName, s.implDesc,
                            s.implKind == Opcodes.H_INVOKEINTERFACE),
                    Type.getMethodType(s.inst));
            case "CONCAT" -> {
                Object[] a = new Object[1 + s.args.size()];
                a[0] = s.recipe;
                for (int i = 0; i < s.args.size(); i++) a[i + 1] = s.args.get(i);
                mv.visitInvokeDynamicInsn(s.name, s.desc, CONCAT_MF, a);
            }
            default -> mv.visitInvokeDynamicInsn(s.name, s.desc, s.bsm, s.args.toArray());
        }
    }

    static final Map<String, Integer> OPCODES = new HashMap<>();
    static {
        String[] names = ("nop aconst_null - - - - - - - - - - - - - - bipush sipush ldc - - "
                + "iload lload fload dload aload - - - - - - - - - - - - - - - - - - - - "
                + "iaload laload faload daload aaload baload caload saload "
                + "istore lstore fstore dstore astore - - - - - - - - - - - - - - - - - - - - "
                + "iastore lastore fastore dastore aastore bastore castore sastore "
                + "pop pop2 dup dup_x1 dup_x2 dup2 dup2_x1 dup2_x2 swap "
                + "iadd ladd fadd dadd isub lsub fsub dsub imul lmul fmul dmul idiv ldiv fdiv ddiv "
                + "irem lrem frem drem ineg lneg fneg dneg ishl lshl ishr lshr iushr lushr "
                + "iand land ior lor ixor lxor iinc "
                + "i2l i2f i2d l2i l2f l2d f2i f2l f2d d2i d2l d2f i2b i2c i2s "
                + "lcmp fcmpl fcmpg dcmpl dcmpg ifeq ifne iflt ifge ifgt ifle "
                + "if_icmpeq if_icmpne if_icmplt if_icmpge if_icmpgt if_icmple if_acmpeq if_acmpne "
                + "goto jsr ret tableswitch lookupswitch "
                + "ireturn lreturn freturn dreturn areturn return "
                + "getstatic putstatic getfield putfield "
                + "invokevirtual invokespecial invokestatic invokeinterface invokedynamic "
                + "new newarray anewarray arraylength athrow checkcast instanceof "
                + "monitorenter monitorexit wide multianewarray ifnull ifnonnull goto_w jsr_w").split("\\s+");
        for (int i = 0; i < names.length; i++)
            if (!names[i].equals("-")) OPCODES.put(names[i], i);
    }

    /**
     * 심볼릭 표현에 담기지 않는 비코드 메타데이터를 원본에서 그대로 옮긴다.
     * 3분할 설계의 "원본에서 복사" 버킷 -- 모델이 보지도 생성하지도 않는 부분.
     * (LineNumberTable / LocalVariableTable 은 D13 에 따라 의도적으로 제외)
     */
    static void carryOver(MethodNode src, MethodNode dst) {
        dst.visibleAnnotations = src.visibleAnnotations;
        dst.invisibleAnnotations = src.invisibleAnnotations;
        dst.visibleTypeAnnotations = src.visibleTypeAnnotations;
        dst.invisibleTypeAnnotations = src.invisibleTypeAnnotations;
        dst.visibleParameterAnnotations = src.visibleParameterAnnotations;
        dst.invisibleParameterAnnotations = src.invisibleParameterAnnotations;
        dst.visibleAnnotableParameterCount = src.visibleAnnotableParameterCount;
        dst.invisibleAnnotableParameterCount = src.invisibleAnnotableParameterCount;
        dst.annotationDefault = src.annotationDefault;
        dst.parameters = src.parameters;
        dst.attrs = src.attrs;
    }

    /** 신설 메소드의 슬롯 하한 — 원본 max_locals 가 없으므로 서술자에서 계산한다. */
    static int argLocals(int access, String desc) {
        int n = (access & Opcodes.ACC_STATIC) != 0 ? 0 : 1;
        for (Type t : Type.getArgumentTypes(desc)) n += t.getSize();
        return n;
    }

    /** max_locals 가 0 으로 기록된 경우(추상/네이티브)의 하한. */
    static int minLocals(MethodNode m) {
        int n = (m.access & Opcodes.ACC_STATIC) != 0 ? 0 : 1;
        for (Type t : Type.getArgumentTypes(m.desc)) n += t.getSize();
        return n;
    }

    /** 불일치 지점 주변 opcode 를 이름으로 (진단용). */
    static String ctx(List<Integer> l, int i) {
        StringBuilder sb = new StringBuilder();
        for (int k = Math.max(0, i - 2); k < Math.min(l.size(), i + 3); k++) {
            if (sb.length() > 0) sb.append(' ');
            if (k == i) sb.append('>');
            sb.append(OPNAME.getOrDefault(l.get(k), "?" + l.get(k)));
        }
        return sb.toString();
    }

    static final Map<Integer, String> OPNAME = new HashMap<>();
    static {
        for (Map.Entry<String, Integer> e : OPCODES.entrySet())
            OPNAME.putIfAbsent(e.getValue(), e.getKey());
        OPNAME.put(C_INT, "<int>"); OPNAME.put(C_LONG, "<long>");
        OPNAME.put(C_FLOAT, "<float>"); OPNAME.put(C_DOUBLE, "<double>");
        for (int i = Opcodes.ICONST_M1; i <= Opcodes.ICONST_5; i++)
            OPNAME.putIfAbsent(i, "iconst_" + (i - Opcodes.ICONST_0));
        OPNAME.putIfAbsent(Opcodes.LDC + 1, "ldc_w");
        OPNAME.putIfAbsent(Opcodes.LDC + 2, "ldc2_w");
    }

    /** 의도적으로 정규화한 인코딩 차이를 흡수한 opcode 열 (I5 비교용). */
    static List<Integer> opcodes(MethodNode m) {
        List<Integer> out = new ArrayList<>();
        for (org.objectweb.asm.tree.AbstractInsnNode n : m.instructions) {
            int op = n.getOpcode();
            if (op < 0) continue;
            out.add(canon(op, n));
        }
        return out;
    }

    /**
     * D8/D9 로 통합한 인코딩을 하나로 접는다.
     *   tableswitch / lookupswitch          -> switch
     *   iconst_N / bipush / sipush / ldc<int> -> 정수 push
     *   (scalac 은 작은 정수에도 ldc 를 쓰고 ASM 은 bipush 를 고르는 등,
     *    같은 의미의 서로 다른 인코딩이 컴파일러마다 다르다)
     */
    static int canon(int op, org.objectweb.asm.tree.AbstractInsnNode n) {
        if (op == Opcodes.TABLESWITCH) return Opcodes.LOOKUPSWITCH;
        if (op >= Opcodes.ICONST_M1 && op <= Opcodes.ICONST_5) return C_INT;
        if (op == Opcodes.BIPUSH || op == Opcodes.SIPUSH) return C_INT;
        if (op == Opcodes.LCONST_0 || op == Opcodes.LCONST_1) return C_LONG;
        if (op >= Opcodes.FCONST_0 && op <= Opcodes.FCONST_2) return C_FLOAT;
        if (op == Opcodes.DCONST_0 || op == Opcodes.DCONST_1) return C_DOUBLE;
        if (op == Opcodes.LDC && n instanceof org.objectweb.asm.tree.LdcInsnNode) {
            org.objectweb.asm.tree.LdcInsnNode l = (org.objectweb.asm.tree.LdcInsnNode) n;
            Object c = l.cst;
            if (c instanceof Integer) return C_INT;
            if (c instanceof Long) return C_LONG;
            if (c instanceof Float) return C_FLOAT;
            if (c instanceof Double) return C_DOUBLE;
        }
        return op;
    }

    // ---- JDK Class-File API verifier (없으면 비활성) ----
    static Object CF; static java.lang.reflect.Method VERIFY;
    static {
        try {
            Class<?> c = Class.forName("java.lang.classfile.ClassFile");
            java.lang.reflect.Method of = null;
            for (java.lang.reflect.Method mm : c.getMethods())
                if (mm.getName().equals("of") && mm.getParameterCount() == 1 && mm.isVarArgs()) of = mm;
            CF = of.invoke(null, java.lang.reflect.Array.newInstance(
                    of.getParameterTypes()[0].getComponentType(), 0));
            VERIFY = c.getMethod("verify", byte[].class);
        } catch (Throwable ignored) { }
    }

    /** null=검증불가, ""=통과, 그 외=첫 에러 */
    static String verify(byte[] b) {
        if (VERIFY == null) return null;
        try {
            List<?> e = (List<?>) VERIFY.invoke(CF, (Object) b);
            return e.isEmpty() ? "" : String.valueOf(e.get(0));
        } catch (Throwable t) {
            Throwable r = t.getCause() != null ? t.getCause() : t;
            return r.getClass().getSimpleName() + " " + r.getMessage();
        }
    }

    // ---------- 왕복 ----------
    public static void main(String[] args) throws Exception {
        if (args.length < 3) {
            System.err.println("usage:");
            System.err.println("  Desymbolize roundtrip <orig.class> <sym.txt> [out.class]");
            System.err.println("  Desymbolize batch <orig-dir> <sym-dir> <out.csv>");
            System.exit(2);
        }
        if (args[0].equals("batch")) { batch(args[1], args[2], args[3]); return; }

        Res r;
        try {
            r = one(Files.readAllBytes(Paths.get(args[1])),
                    Files.readString(Paths.get(args[2]), StandardCharsets.UTF_8));
        } catch (Throwable t) {
            System.err.println("[!] 역변환 실패 — 스택 트레이스:");
            t.printStackTrace();
            System.exit(1);
            return;
        }
        if (args.length > 3 && r.out != null) Files.write(Paths.get(args[3]), r.out);
        System.out.printf("units=%d replaced=%d added=%d newfields=%d  %d -> %d bytes%n",
                r.units, r.replaced, r.added, r.addedFields, r.sizeOrig, r.sizeNew);
        System.out.printf("  I5 opcode 열 보존 : %s%n",
                r.insnMatch ? "OK" : "FAIL - " + r.mismatch);
        System.out.printf("  I3 verifier       : %s%n",
                r.verifyOk == null ? "N/A" : r.verifyOk ? "OK" : "FAIL - " + r.err);
    }

    static final class Res {
        int units, replaced, added, addedFields, sizeOrig, sizeNew;
        boolean insnMatch, indy;
        Boolean verifyOk;
        int freshSlots;
        String err = "", mismatch = "";   // 어느 메소드에서 opcode 열이 어긋났는가
        byte[] out;
    }

    static Res one(byte[] orig, String text) {
        Res r = new Res();
        r.sizeOrig = orig.length;
        List<Unit> units = parse(text);
        r.units = units.size();
        for (Unit u : units)
            for (Sym s : u.syms.values())
                if (s.kind.equals("LAMBDA") || s.kind.equals("CONCAT")
                        || s.kind.equals("INDY") || s.kind.equals("RECORD")) r.indy = true;

        ClassReader cr = new ClassReader(orig);
        ClassNode cn = new ClassNode();
        cr.accept(cn, ClassReader.SKIP_FRAMES);
        Map<String, List<Integer>> before = new HashMap<>();
        for (MethodNode m : cn.methods) before.put(m.name + m.desc, opcodes(m));

        for (Unit u : units) {
            boolean hit = false;
            for (int i = 0; i < cn.methods.size(); i++) {
                MethodNode m = cn.methods.get(i);
                if (!m.name.equals(u.name) || !m.desc.equals(u.desc)) continue;
                u.slotBase = Math.max(m.maxLocals, minLocals(m));
                MethodNode fresh = new MethodNode(Opcodes.ASM9, u.access, u.name, u.desc,
                        m.signature, m.exceptions.toArray(new String[0]));
                emit(u, fresh);
                if (!u.warns.isEmpty()) r.err = String.join(";", u.warns);
                r.freshSlots = u.fresh.size();
                carryOver(m, fresh);
                cn.methods.set(i, fresh);
                r.replaced++;
                hit = true;
                break;
            }
            if (hit) continue;
            // 확장: 원본에 없는 메소드 유닛은 교체 대신 **추가**한다 (.newmethod).
            // 기존 동작과의 차이는 여기뿐이다 — 전에는 조용히 무시됐다.
            if (u.name == null || u.name.isEmpty() || u.desc == null
                    || u.desc.isEmpty() || u.code.isEmpty()) continue;
            u.slotBase = argLocals(u.access, u.desc);
            MethodNode add = new MethodNode(Opcodes.ASM9, u.access, u.name, u.desc, null, null);
            emit(u, add);
            if (!u.warns.isEmpty()) r.err = String.join(";", u.warns);
            cn.methods.add(add);
            r.added++;
        }
        // 확장: 신설 필드
        for (Unit u : units)
            for (String[] f : u.newFields) {
                int c = f[0].lastIndexOf(':');
                if (c < 0) continue;
                String fn = f[0].substring(0, c), fd = f[0].substring(c + 1);
                int acc = 0;
                for (int k = 1; k < f.length; k++) {
                    Integer v = ACC.get(f[k]);
                    if (v != null) acc |= v;
                }
                if (acc == 0) acc = Opcodes.ACC_PRIVATE;
                boolean dup = false;
                for (FieldNode ex : cn.fields)
                    if (ex.name.equals(fn) && ex.desc.equals(fd)) dup = true;
                if (dup) continue;
                cn.fields.add(new FieldNode(Opcodes.ASM9, acc, fn, fd, null, null));
                r.addedFields++;
            }

        r.insnMatch = true;
        for (MethodNode m : cn.methods) {
            List<Integer> b = before.get(m.name + m.desc);
            if (b == null) continue;
            List<Integer> a = opcodes(m);
            if (b.equals(a)) continue;
            r.insnMatch = false;
            int i = 0;
            while (i < b.size() && i < a.size() && b.get(i).equals(a.get(i))) i++;
            r.mismatch = m.name + m.desc + " @" + i
                    + " len " + b.size() + "->" + a.size()
                    + " [" + ctx(b, i) + "] -> [" + ctx(a, i) + "]";
            break;
        }

        // 확장: StackMapTable 은 클래스 포맷 50(Java 6) 부터다. 49 이하는 프레임이 없고
        // jsr/ret 을 쓸 수 있는데 COMPUTE_FRAMES 가 그것을 거부한다. 버전에 맞춰 고른다.
        int major = ((orig[6] & 0xff) << 8) | (orig[7] & 0xff);
        int cwFlags = major >= 50 ? ClassWriter.COMPUTE_FRAMES : ClassWriter.COMPUTE_MAXS;
        ClassWriter cw = new ClassWriter(cr, cwFlags) {
            @Override protected String getCommonSuperClass(String a, String b) {
                try { return super.getCommonSuperClass(a, b); }
                catch (Throwable t) { return "java/lang/Object"; }
            }
        };
        cn.accept(cw);
        r.out = cw.toByteArray();
        r.sizeNew = r.out.length;
        String v = verify(r.out);
        if (v != null) { r.verifyOk = v.isEmpty(); if (!v.isEmpty()) r.err = v; }
        return r;
    }

    static void batch(String origDir, String symDir, String csv) throws Exception {
        Path od = Paths.get(origDir), sd = Paths.get(symDir);
        List<Path> files = new ArrayList<>();
        try (Stream<Path> s = Files.walk(od)) {
            s.filter(p -> p.toString().endsWith(".class")).forEach(files::add);
        }
        System.err.println("[*] 대상 " + files.size());
        List<String> rows = Collections.synchronizedList(new ArrayList<>());
        int[] st = new int[8];   // n, ok, insn, verifyAvail, verifyOk, indy, indyOk, fail
        files.parallelStream().forEach(p -> {
            Path sp = sd.resolve(od.relativize(p) + ".sym");
            if (!Files.exists(sp)) return;
            String path = od.relativize(p).toString();
            try {
                Res r = one(Files.readAllBytes(p), Files.readString(sp, StandardCharsets.UTF_8));
                synchronized (st) {
                    st[0]++; st[1]++;
                    if (r.insnMatch) st[2]++;
                    if (r.verifyOk != null) { st[3]++; if (r.verifyOk) st[4]++; }
                    if (r.indy) { st[5]++; if (r.insnMatch && Boolean.TRUE.equals(r.verifyOk)) st[6]++; }
                }
                rows.add(String.join(",", '"' + path + '"', "" + r.units, "" + r.replaced,
                        "" + r.sizeOrig, "" + r.sizeNew, r.insnMatch ? "1" : "0",
                        r.verifyOk == null ? "" : (r.verifyOk ? "1" : "0"),
                        r.indy ? "1" : "0", "" + r.freshSlots,
                        '"' + r.err.replace('"', '\'') + '"',
                        '"' + r.mismatch.replace('"', '\'') + '"'));
            } catch (Throwable t) {
                synchronized (st) { st[0]++; st[7]++; }
                rows.add(String.join(",", '"' + path + '"', "0,0,0,0,0,,0,0,\"\"",
                        '"' + (t.getClass().getSimpleName() + " " + t.getMessage()).replace('"', '\'') + '"'));
            }
        });
        try (java.io.BufferedWriter w = Files.newBufferedWriter(Paths.get(csv))) {
            w.write("path,units,replaced,size_orig,size_new,insn_match,verify_ok,indy,"
                  + "fresh_slots,error,mismatch\n");
            for (String r : rows) { w.write(r); w.write('\n'); }
        }
        int n = st[0];
        System.err.printf("[*] 클래스 %,d  역변환 실패 %,d%n", n, st[7]);
        System.err.printf("    I5 opcode 열 보존 %,d  (%.2f%%)%n", st[2], 100.0 * st[2] / n);
        if (st[3] > 0)
            System.err.printf("    I3 verifier 통과  %,d  (%.2f%%)%n", st[4], 100.0 * st[4] / st[3]);
        System.err.printf("    I6 indy 클래스    %,d 중 %,d 통과 (%.2f%%)%n",
                st[5], st[6], st[5] == 0 ? 0.0 : 100.0 * st[6] / st[5]);
        System.err.println("[*] -> " + csv);
    }
}
