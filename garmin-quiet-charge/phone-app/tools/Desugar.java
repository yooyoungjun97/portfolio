import java.io.*;
import java.util.*;
import java.util.zip.*;
import org.objectweb.asm.*;
import org.objectweb.asm.tree.*;

/**
 * dx가 못 하는 두 가지를 대신한다.
 *  1. 람다를 작은 클래스로 바꾼다.
 *  2. 바깥/안쪽 클래스끼리 직접 쓰는 private 필드와 메서드를 같은 패키지에서 쓸 수 있게 연다.
 * 사용: java -cp asm.jar:asm-tree.jar Desugar.java in.jar out.jar
 */
public class Desugar {
    static final Map<String, ClassNode> classes = new LinkedHashMap<>();
    static final Map<String, byte[]> made = new LinkedHashMap<>();

    public static void main(String[] a) throws Exception {
        try (ZipInputStream z = new ZipInputStream(new FileInputStream(a[0]))) {
            for (ZipEntry e; (e = z.getNextEntry()) != null; ) {
                if (!e.getName().endsWith(".class")) continue;
                ClassNode c = new ClassNode();
                new ClassReader(z.readAllBytes()).accept(c, 0);
                classes.put(c.name, c);
            }
        }
        int lambdas = 0;
        for (ClassNode c : classes.values())
            for (MethodNode m : c.methods)
                for (AbstractInsnNode i : m.instructions.toArray())
                    if (i instanceof InvokeDynamicInsnNode d) m.instructions.set(d, lambda(c, d, lambdas++));
        int opened = 0;
        for (ClassNode c : classes.values())
            for (MethodNode m : c.methods)
                for (AbstractInsnNode i : m.instructions) {
                    if (i instanceof FieldInsnNode f && !f.owner.equals(c.name) && classes.containsKey(f.owner)) {
                        for (FieldNode x : classes.get(f.owner).fields)
                            if (x.name.equals(f.name) && x.desc.equals(f.desc) && (x.access & Opcodes.ACC_PRIVATE) != 0) {
                                samePackage(c.name, f.owner);
                                x.access &= ~Opcodes.ACC_PRIVATE;
                                opened++;
                            }
                    } else if (i instanceof MethodInsnNode k && !k.owner.equals(c.name) && classes.containsKey(k.owner)) {
                        for (MethodNode x : classes.get(k.owner).methods)
                            if (x.name.equals(k.name) && x.desc.equals(k.desc) && (x.access & Opcodes.ACC_PRIVATE) != 0) {
                                if ((x.access & Opcodes.ACC_STATIC) == 0) throw new IllegalStateException("인스턴스 private: " + k.owner + "." + k.name);
                                samePackage(c.name, k.owner);
                                x.access &= ~Opcodes.ACC_PRIVATE;
                                opened++;
                            }
                    }
                }
        try (ZipOutputStream z = new ZipOutputStream(new FileOutputStream(a[1]))) {
            for (ClassNode c : classes.values()) {
                c.nestHostClass = null;
                c.nestMembers = null;
                ClassWriter w = new ClassWriter(0);
                c.accept(w);
                put(z, c.name, w.toByteArray());
            }
            for (Map.Entry<String, byte[]> e : made.entrySet()) put(z, e.getKey(), e.getValue());
        }
        System.out.println("람다 " + lambdas + "개, 연 private " + opened + "개");
    }

    static void put(ZipOutputStream z, String name, byte[] b) throws IOException {
        z.putNextEntry(new ZipEntry(name + ".class"));
        z.write(b);
        z.closeEntry();
    }

    static void samePackage(String a, String b) {
        if (!a.substring(0, a.lastIndexOf('/')).equals(b.substring(0, b.lastIndexOf('/')))) throw new IllegalStateException(a + " " + b);
    }

    static AbstractInsnNode lambda(ClassNode c, InvokeDynamicInsnNode d, int n) {
        if (!d.bsm.getOwner().equals("java/lang/invoke/LambdaMetafactory") || !d.bsm.getName().equals("metafactory"))
            throw new IllegalStateException("모르는 호출: " + c.name + " " + d.bsm);
        Handle impl = (Handle) d.bsmArgs[1];
        Type sam = (Type) d.bsmArgs[0], real = (Type) d.bsmArgs[2];
        Type[] caught = Type.getArgumentTypes(d.desc);
        String iface = Type.getReturnType(d.desc).getInternalName();
        String name = c.name + "$$Fn" + n;
        if (!impl.getOwner().equals(c.name)) throw new IllegalStateException("다른 클래스의 메서드: " + impl);
        boolean isStatic = impl.getTag() == Opcodes.H_INVOKESTATIC;
        for (MethodNode m : c.methods)
            if (m.name.equals(impl.getName()) && m.desc.equals(impl.getDesc())) m.access &= ~Opcodes.ACC_PRIVATE;
        ClassWriter w = new ClassWriter(ClassWriter.COMPUTE_MAXS);
        w.visit(Opcodes.V1_6, Opcodes.ACC_FINAL | Opcodes.ACC_SUPER | Opcodes.ACC_SYNTHETIC, name, null, "java/lang/Object", new String[]{iface});
        for (int i = 0; i < caught.length; i++) w.visitField(Opcodes.ACC_FINAL, "f" + i, caught[i].getDescriptor(), null, null);
        String make = Type.getMethodDescriptor(Type.VOID_TYPE, caught);
        MethodVisitor m = w.visitMethod(0, "<init>", make, null, null);
        m.visitCode();
        m.visitVarInsn(Opcodes.ALOAD, 0);
        m.visitMethodInsn(Opcodes.INVOKESPECIAL, "java/lang/Object", "<init>", "()V", false);
        int slot = 1;
        for (int i = 0; i < caught.length; i++) {
            m.visitVarInsn(Opcodes.ALOAD, 0);
            m.visitVarInsn(caught[i].getOpcode(Opcodes.ILOAD), slot);
            m.visitFieldInsn(Opcodes.PUTFIELD, name, "f" + i, caught[i].getDescriptor());
            slot += caught[i].getSize();
        }
        m.visitInsn(Opcodes.RETURN);
        m.visitMaxs(0, 0);
        m.visitEnd();
        // new 를 쓰면 스택 순서를 바꿔야 하므로 만들어 주는 정적 메서드를 둔다.
        m = w.visitMethod(Opcodes.ACC_STATIC, "make", d.desc, null, null);
        m.visitCode();
        m.visitTypeInsn(Opcodes.NEW, name);
        m.visitInsn(Opcodes.DUP);
        slot = 0;
        for (Type t : caught) {
            m.visitVarInsn(t.getOpcode(Opcodes.ILOAD), slot);
            slot += t.getSize();
        }
        m.visitMethodInsn(Opcodes.INVOKESPECIAL, name, "<init>", make, false);
        m.visitInsn(Opcodes.ARETURN);
        m.visitMaxs(0, 0);
        m.visitEnd();
        m = w.visitMethod(Opcodes.ACC_PUBLIC, d.name, sam.getDescriptor(), null, null);
        m.visitCode();
        for (int i = 0; i < caught.length; i++) {
            m.visitVarInsn(Opcodes.ALOAD, 0);
            m.visitFieldInsn(Opcodes.GETFIELD, name, "f" + i, caught[i].getDescriptor());
        }
        Type[] from = sam.getArgumentTypes(), to = real.getArgumentTypes();
        slot = 1;
        for (int i = 0; i < from.length; i++) {
            m.visitVarInsn(from[i].getOpcode(Opcodes.ILOAD), slot);
            if (!from[i].equals(to[i])) m.visitTypeInsn(Opcodes.CHECKCAST, to[i].getInternalName());
            slot += from[i].getSize();
        }
        if (!sam.getReturnType().equals(real.getReturnType())) throw new IllegalStateException("돌려주는 형식이 다름");
        m.visitMethodInsn(isStatic ? Opcodes.INVOKESTATIC : Opcodes.INVOKEVIRTUAL, impl.getOwner(), impl.getName(), impl.getDesc(), false);
        m.visitInsn(sam.getReturnType().getOpcode(Opcodes.IRETURN));
        m.visitMaxs(0, 0);
        m.visitEnd();
        w.visitEnd();
        made.put(name, w.toByteArray());
        return new MethodInsnNode(Opcodes.INVOKESTATIC, name, "make", d.desc, false);
    }
}
