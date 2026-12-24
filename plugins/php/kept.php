<?php
// Compare the application's own global data before its first call and after its last one, as kept.py does for Python.
// Nothing here calls a method that the application wrote.
namespace ProofHarness;

final class Unread extends \Exception {}
final class Full extends \Exception {}

/** What the application's data held at one moment. */
final class Walk
{
    private const LIMIT = 100_000; // Objects. A walk over more would cost more than most proofs.
    private const MOST = 1_000_000; // Values in them.

    public array $found = [];
    public array $unread = [];
    private array $seen = [];
    private int $items = 0;

    public function __construct(array $start)
    {
        try {
            foreach ($GLOBALS as $name => $value) {
                array_key_exists($name, $start[0]) || $this->data("\$$name", $value);
            }
            foreach (array_diff(get_defined_functions()['user'], $start[1]) as $name) {
                $this->statics(new \ReflectionFunction($name), '');
            }
            foreach (array_diff(get_declared_classes(), $start[2]) as $name) {
                $class = new \ReflectionClass($name);
                if (!self::own($class->getFileName())) {
                    continue;
                }
                foreach ($class->getProperties(\ReflectionProperty::IS_STATIC) as $field) {
                    if ($field->class === $class->name) {
                        $this->data("{$class->name}::\${$field->name}", $field->isInitialized() ? $field->getValue() : null);
                    }
                }
                foreach ($class->getMethods() as $method) {
                    $method->class === $class->name && $this->statics($method, "{$class->name}::");
                }
            }
        } catch (Full) {
            $this->unread['the data'] = 'more than ' . self::LIMIT . ' objects';
        }
        $this->seen = []; // Keep nothing alive that the application would let go.
    }

    /** Whether the application's authors wrote this file, rather than a package's. */
    private static function own(string|false $file): bool
    {
        return $file !== false && !str_starts_with($file, __DIR__ . DIRECTORY_SEPARATOR)
            && !str_contains($file, DIRECTORY_SEPARATOR . 'vendor' . DIRECTORY_SEPARATOR);
    }

    private function statics(\ReflectionFunctionAbstract $function, string $owner): void
    {
        if (self::own($function->getFileName())) {
            foreach ($function->getStaticVariables() as $name => $value) {
                $this->data("$owner{$function->name}.\$$name", $value);
            }
        }
    }

    private function data(string $name, mixed $value): void
    {
        $facts = [];
        $pending = [$value];
        while ($pending) {
            $value = array_pop($pending);
            if (is_float($value)) {
                $value = ['float', pack('E', $value)];
            } elseif (is_array($value) || is_object($value) || is_resource($value)) {
                $id = is_object($value) ? spl_object_id($value) : null;
                if (isset($this->seen[$id])) {
                    $facts[] = $this->seen[$id][1];
                    continue;
                }
                if ($id !== null) {
                    $this->seen[$id] = [$value, ['same', $name, count($facts)]];
                }
                try {
                    [$value, $inside] = $this->look($value);
                } catch (Unread $kind) {
                    $this->unread[$name] ??= $kind->getMessage();
                    continue;
                }
                $this->items += count($inside);
                if (count($this->seen) > self::LIMIT || $this->items > self::MOST) {
                    throw new Full();
                }
                $value = ['object', $value, count($inside)];
                array_push($pending, ...array_reverse($inside, false));
            }
            $facts[] = $value;
        }
        $this->found[$name] = $facts;
    }

    private static function flat(array $items): array
    {
        $found = [];
        foreach ($items as $key => $value) {
            $found[] = $key;
            $found[] = $value;
        }
        return $found;
    }

    /** A plain fact about this value, and the values it holds. */
    private function look(mixed $value): array
    {
        if (is_array($value)) {
            return ['array', self::flat($value)];
        }
        if (is_resource($value)) {
            foreach ([STDIN, STDOUT, STDERR] as $i => $stream) {
                if ($value === $stream) {
                    return [$i, []];
                }
            }
            throw new Unread(get_resource_type($value));
        }
        $class = new \ReflectionClass($value);
        $name = $class->getName();
        if ($value instanceof \UnitEnum) {
            return ["$name::{$value->name}", []];
        }
        if ($value instanceof \Closure) {
            $function = new \ReflectionFunction($value);
            $place = "{$function->getFileName()}:{$function->getStartLine()}:{$function->getName()}";
            return [$place, [$function->getClosureThis(), ...self::flat($function->getStaticVariables())]];
        }
        if (method_exists($class, 'isUninitializedLazyObject') && $class->isUninitializedLazyObject($value)) {
            throw new Unread("a lazy $name");
        }
        for ($made = $class; $made && !$made->isInternal(); $made = $made->getParentClass());
        // A cast shows every field, private ones too.
        $fields = $value instanceof \ArrayObject || $value instanceof \ArrayIterator ? [] : self::flat((array) $value);
        return [$name, [...$fields, ...($made ? $this->native($value, $made) : [])]];
    }

    /** What an object of one of PHP's own classes holds beside its fields. */
    private function native(object $value, \ReflectionClass $made): array
    {
        return match (true) {
            $value instanceof \stdClass, $value instanceof \Throwable => [],
            $value instanceof \WeakReference => [$value->get()],
            $value instanceof \WeakMap => $this->entries($value),
            $made->hasMethod('__serialize') && $made->getMethod('__serialize')->isInternal() =>
                self::flat($made->getMethod('__serialize')->invoke($value)),
            default => throw new Unread($made->name),
        };
    }

    private function entries(\WeakMap $map): array
    {
        $found = [];
        foreach ($map as $key => $value) {
            array_push($found, $key, $value);
        }
        return $found;
    }
}

final class Kept
{
    private const EARLY = 3; // Rows. A value that goes back and forth is away after an odd number.
    private const SHOWN = 20; // Names in one answer.

    private array $start;
    private Walk $before;
    private array $changed = [];
    private array $unread = [];
    private int $rows = 0;

    /** Note what is there before the application. */
    public function __construct()
    {
        $this->start = [$GLOBALS, get_defined_functions()['user'], get_declared_classes()];
    }

    public function begin(): void
    {
        $this->before = new Walk($this->start);
        $this->unread = $this->before->unread;
    }

    /** Before each row. Compare early as well, because data can be back where it was after the last row, which is often the first. */
    public function row(): void
    {
        if ($this->rows++ === self::EARLY) {
            $this->glance();
        }
    }

    private function glance(): void
    {
        $before = $this->before->found;
        $after = new Walk($this->start);
        $moved = array_filter($before + $after->found,
            fn($name) => ($before[$name] ?? null) !== ($after->found[$name] ?? null), ARRAY_FILTER_USE_KEY);
        // Leave out where in other changed data an object is. Those are named themselves.
        $settled = fn(?array $facts) => $facts === null ? null : array_map(
            fn($fact) => is_array($fact) && $fact[0] === 'same' && isset($moved[$fact[1]]) ? $fact[1] : $fact, $facts);
        $changed = array_filter($moved, fn($name) => $settled($before[$name] ?? null) !== $settled($after->found[$name] ?? null),
            ARRAY_FILTER_USE_KEY);
        $this->changed += $changed ?: $moved;
        $this->unread += $after->unread;
    }

    /** The last line of a worker, after its last row: the data that changed, and what could not be read. */
    public function close(): string
    {
        $this->glance();
        $unread = [];
        foreach ($this->unread as $name => $reason) {
            $unread[] = "$name ($reason)";
        }
        $changed = array_map('strval', array_keys(array_diff_key($this->changed, $this->unread)));
        return json_encode(['$kept' => ['changed' => self::names($changed), 'unread' => self::names($unread)]],
            JSON_INVALID_UTF8_SUBSTITUTE | JSON_THROW_ON_ERROR) . "\n";
    }

    private static function names(array $found): array
    {
        $more = count($found) > self::SHOWN ? [count($found) - self::SHOWN . ' more'] : [];
        return [...array_map(fn($name) => substr($name, 0, 200), array_slice($found, 0, self::SHOWN)), ...$more];
    }
}
