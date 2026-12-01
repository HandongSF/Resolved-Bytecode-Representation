import java.io.ByteArrayInputStream;
import java.io.InputStream;
import java.lang.classfile.ClassFile;
import java.lang.classfile.ClassHierarchyResolver;
import java.lang.constant.ClassDesc;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Function;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * VerifyLenient - 의존 jar 가 없어도 .class 를 검증한다.
 *
 * 기본 검증기는 참조 클래스를 하나라도 해석하지 못하면 통째로 거부한다.
 * 서드파티 코드에서는 의존 jar 를 전부 모아야 하는데 현실적이지 않다
 * (실측: CVEfixes 코퍼스에서 원본조차 24/24 거부).
 *
 * 두 단계로 푼다.
 *   1) --cp 로 준 디렉토리와 jar 에서 실제 클래스를 찾아 계층을 읽는다
 *   2) 그래도 못 찾으면 "Object 를 상속한 일반 클래스" 로 가정한다
 *
 * 2단계까지 가더라도 아래는 그대로 검사된다.
 *   · 스택 형태와 깊이
 *   · 지역 변수 슬롯의 타입 일관성
 *   · 분기 대상의 유효성
 *   · StackMapTable 과 실제 흐름의 일치
 *
 * 즉 ASM 이 재계산한 부분은 전부 검증 대상에 들어간다.
 * 정확한 상속 관계만 확인되지 않으며, 1단계가 그 범위를 넓힌다.
 *
 * 사용:
 *   java VerifyLenient <파일.class> [...] [--cp <디렉토리|jar>:...]
 */
public class VerifyLenient {

    /** --cp 로 준 경로에서 클래스 바이트를 찾아 준다. */
    static final class Lookup implements Function<ClassDesc, InputStream> {
        private final List<Path> dirs = new ArrayList<>();
        private final List<ZipFile> zips = new ArrayList<>();
        private final Map<String, byte[]> cache = new HashMap<>();

        Lookup(String cp) {
            if (cp == null || cp.isEmpty()) return;
            for (String e : cp.split(java.io.File.pathSeparator)) {
                if (e.isEmpty()) continue;
                Path p = Path.of(e);
                try {
                    if (Files.isDirectory(p)) {
                        dirs.add(p);
                    } else if (Files.isRegularFile(p)
                            && (e.endsWith(".jar") || e.endsWith(".zip"))) {
                        zips.add(new ZipFile(p.toFile()));
                    }
                } catch (Exception ignore) {
                    // 못 여는 항목은 건너뛴다. 2단계 폴백이 받아준다.
                }
            }
        }

        @Override
        public InputStream apply(ClassDesc cd) {
            String internal;
            try {
                String d = cd.descriptorString();
                if (!d.startsWith("L") || !d.endsWith(";")) return null;
                internal = d.substring(1, d.length() - 1);
            } catch (Throwable t) {
                return null;
            }
            byte[] b = cache.get(internal);
            if (b == null) {
                b = find(internal + ".class");
                if (b == null) return null;
                cache.put(internal, b);
            }
            return new ByteArrayInputStream(b);
        }

        private byte[] find(String rel) {
            for (Path d : dirs) {
                Path f = d.resolve(rel);
                if (Files.isRegularFile(f)) {
                    try {
                        return Files.readAllBytes(f);
                    } catch (Exception ignore) {
                    }
                }
            }
            for (ZipFile z : zips) {
                ZipEntry e = z.getEntry(rel);
                if (e != null) {
                    try (InputStream in = z.getInputStream(e)) {
                        return in.readAllBytes();
                    } catch (Exception ignore) {
                    }
                }
            }
            return null;
        }
    }

    static ClassFile build(String cp) {
        ClassHierarchyResolver fallback =
                (ClassDesc cd) -> ClassHierarchyResolver.ClassHierarchyInfo.ofClass(null);
        ClassHierarchyResolver r = ClassHierarchyResolver.defaultResolver();
        if (cp != null && !cp.isEmpty()) {
            r = r.orElse(ClassHierarchyResolver
                    .ofResourceParsing(new Lookup(cp)).cached());
        }
        r = r.orElse(fallback);
        return ClassFile.of(ClassFile.ClassHierarchyResolverOption.of(r));
    }

    public static void main(String[] args) throws Exception {
        List<String> files = new ArrayList<>();
        String cp = null;
        for (int i = 0; i < args.length; i++) {
            if ("--cp".equals(args[i]) && i + 1 < args.length) {
                cp = args[++i];
            } else {
                files.add(args[i]);
            }
        }
        if (files.isEmpty()) {
            System.out.println("usage: VerifyLenient <파일.class> [...] "
                    + "[--cp <디렉토리|jar>:...]");
            System.exit(2);
        }

        ClassFile cf = build(cp);
        boolean allOk = true;
        for (String a : files) {
            String verdict;
            try {
                byte[] b = Files.readAllBytes(Path.of(a));
                List<VerifyError> errs = cf.verify(b);
                if (errs.isEmpty()) {
                    verdict = "PASS";
                } else {
                    allOk = false;
                    verdict = "FAIL - " + clip(errs.get(0).getMessage());
                }
            } catch (Throwable t) {
                allOk = false;
                verdict = "FAIL - " + clip(
                        t.getClass().getSimpleName() + ": " + t.getMessage());
            }
            System.out.println(verdict + "\t" + a);
        }
        System.exit(allOk ? 0 : 1);
    }

    static String clip(String m) {
        String s = String.valueOf(m).replace('\n', ' ');
        return s.length() > 120 ? s.substring(0, 120) : s;
    }
}
