import java.util.concurrent.atomic.AtomicBoolean;

/** Its name and those below are also names in the JDK. */
public class List {
    private final AtomicBoolean busy = new AtomicBoolean();
    private final Handle handle = new Handle();

    public int take() {
        while (!busy.compareAndSet(false, true)) Thread.onSpinWait();
        int next = ++handle.sold;
        busy.set(false);
        return next;
    }

    public int count() { return handle.sold; }
}

class Handle { volatile int sold; }

class Map { }

class Path { }

class Method { }
