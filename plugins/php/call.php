<?php
// Invoke the selected PHP function in a child process.
namespace ProofHarness;

final class Stop extends \Exception {}

function stop(string $message): never
{
    fwrite(STDERR, $message . "\n");
    exit(1);
}

function unsupported(mixed $value, string $reason): array
{
    $reason = json_decode(json_encode(substr($reason, 0, 200), JSON_INVALID_UTF8_SUBSTITUTE));
    return ['$unsupported' => get_debug_type($value) . ': ' . $reason];
}

/** Every item of an iterator. A repeated key would replace an earlier item, so numbered items become a list. */
function drained(\Traversable $items): array
{
    $keys = $values = [];
    foreach ($items as $key => $value) {
        $keys[] = $key;
        $values[] = $value;
    }
    if (array_filter($keys, fn($key) => !is_int($key) && !is_string($key))) {
        return unsupported($items, 'a key that is not text or a whole number');
    }
    $named = $keys ? array_combine($keys, $values) : [];
    if (count($named) === count($keys)) {
        return $named;
    }
    return array_filter($keys, is_string(...)) ? unsupported($items, 'two items with one key') : $values;
}

/** Write every digit a whole number holds, and never an exponent. */
function number(float $value): mixed
{
    if (!is_finite($value)) {
        return unsupported($value, (string) $value);
    }
    if (abs($value) >= 2 ** 53) {
        return ['$decimal' => sprintf('%.0F', $value)];
    }
    [$digits, $zeros] = [...explode('e-', json_encode(abs($value))), 0];
    return $zeros ? ['$decimal' => ($value < 0 ? '-' : '') . '0.' . str_repeat('0', $zeros - 1) . str_replace('.', '', $digits)] : $value;
}

/** Describe values JSON has no notation for, without rounding or guessing. */
function plain(mixed $value, int $depth = 0): mixed
{
    if ($depth > 90) {
        throw new Stop('nested too deeply or circular');
    }
    if (is_string($value)) {
        return preg_match('//u', $value) ? $value : unsupported($value, 'not valid UTF-8');
    }
    if (is_float($value)) {
        return number($value);
    }
    if ($value === null || is_scalar($value)) {
        return $value;
    }
    if (is_array($value)) {
        // An application's object must never read as a form only a caller may write.
        $key = count($value) === 1 ? key($value) : null;
        if (in_array($key, ['$decimal', '$text', '$unsupported'], true) && is_string($value[$key])) {
            return unsupported($value, "the key $key");
        }
        return array_map(fn($item) => plain($item, $depth + 1), $value);
    }
    if (is_resource($value) || $value instanceof \Closure || $value instanceof \Throwable) {
        return unsupported($value, 'no JSON form');
    }
    if ($value instanceof \BackedEnum) {
        return $value->value;
    }
    if ($value instanceof \UnitEnum) {
        return $value->name;
    }
    if ($value instanceof \DateTimeInterface) {
        return $value->format((int) $value->format('u') ? 'Y-m-d\TH:i:s.uP' : 'Y-m-d\TH:i:sP');
    }
    if (is_a($value, 'BcMath\Number')) {
        return ['$decimal' => (string) $value];
    }
    if ($value instanceof \JsonSerializable) {
        return plain($value->jsonSerialize(), $depth + 1);
    }
    if ($value instanceof \Traversable) {
        $items = drained($value);
        return isset($items['$unsupported']) && count($items) === 1 ? $items : plain($items, $depth + 1);
    }
    $fields = get_object_vars($value);
    if (!$fields && !$value instanceof \stdClass) {
        return unsupported($value, 'no public properties');
    }
    return (object) plain($fields, $depth);
}

function text(mixed $value): string
{
    $flags = JSON_THROW_ON_ERROR | JSON_PRESERVE_ZERO_FRACTION | JSON_UNESCAPED_SLASHES;
    try {
        return json_encode(plain($value), $flags);
    } catch (\Throwable $error) {
        return json_encode(unsupported($value, $error->getMessage()), $flags);
    }
}

function raised(\Throwable $error): string
{
    $name = (new \ReflectionClass($error))->getShortName();
    return json_encode(['$raised' => $name, 'message' => $error->getMessage()], JSON_INVALID_UTF8_SUBSTITUTE | JSON_THROW_ON_ERROR);
}

/** Convert one input to a parameter's type, exactly as strict types would, or say why it does not fit. */
function input(?\ReflectionType $type, mixed $value): mixed
{
    $exact = is_string($value) && preg_match(DECIMAL, $value);
    $value = unmarked($value);
    if (!$type instanceof \ReflectionNamedType) {
        return $value;
    }
    $kind = $type->getName();
    if (is_a($kind, 'BackedEnum', true) && $value !== null) {
        return $kind::from(input((new \ReflectionEnum($kind))->getBackingType(), $value));
    }
    $whole = is_int($value) || $exact && !preg_match('/\.0*[1-9]/', $value);
    $fits = $value === null ? $type->allowsNull() : match ($kind) {
        'int' => is_int($value),
        'float' => $whole ? sprintf('%.0F', $value) === explode('.', $value)[0] : $exact,
        'BcMath\Number' => is_int($value) || $exact,
        'string' => is_string($value),
        'bool' => is_bool($value),
        'array', 'iterable' => is_array($value),
        'mixed', 'callable', 'true', 'false' => true,
        default => false,
    };
    if (!$fits) {
        throw new Stop("the parameter is $type");
    }
    return match (true) {
        $value === null => null,
        $kind === 'float' => (float) $value,
        $kind === 'BcMath\Number' => new $kind($value),
        default => $value,
    };
}

/** Check the number of values once, then return a converter from JSON to the declared types. */
function arguments(?\ReflectionFunctionAbstract $target, string $label, int $width): \Closure
{
    $needed = $target?->getNumberOfRequiredParameters() ?? 0;
    $params = $target?->getParameters() ?? [];
    if ($width < $needed || $width > count($params) && !$target?->isVariadic()) {
        stop("$label cannot take the rule's $width values");
    }
    return function (array $values) use ($params, $label): array {
        foreach ($values as $i => $value) {
            $param = $params[$i] ?? end($params);
            try {
                $values[$i] = input($param->getType(), $value);
            } catch (\Throwable $error) {
                stop("$label cannot take " . text(unmarked($value)) . " as \${$param->getName()}: " . $error->getMessage());
            }
        }
        return $values;
    };
}

/** Read observations by name from an array, a record or the object under test. */
function pick(mixed $source, array $names): array
{
    $found = [];
    foreach ($names as $name) {
        try {
            if (is_array($source) || $source instanceof \ArrayAccess && isset($source[$name])) {
                if (is_array($source) && !array_key_exists($name, $source)) {
                    continue;
                }
                $value = $source[$name];
            } elseif (array_key_exists($name, get_object_vars($source))) {
                $value = $source->$name;
            } elseif (is_callable([$source, $name]) && method_exists($source, $name)) {
                $value = $source->$name();
            } elseif (isset($source->$name)) {
                $value = $source->$name;
            } else {
                continue;
            }
            $shown = text($value);
        } catch (\Throwable $error) {
            $shown = json_encode(unsupported($error, $error->getMessage())); // The action itself raised nothing.
        }
        $found[] = json_encode($name) . ':' . $shown;
    }
    return $found;
}

function observed(object $owner, mixed $value, array $names): string
{
    $list = is_array($value) && array_is_list($value);
    $record = is_array($value) && !$list || is_object($value) && !$value instanceof \UnitEnum
        && !$value instanceof \DateTimeInterface && !$value instanceof \Traversable && !is_a($value, 'BcMath\Number');
    if ($record || $value === null || count($names) > 1) {
        $found = pick($record ? $value : $owner, $names);
        if ($found || !(count($names) === 1 || $list)) {
            return '{' . implode(',', $found) . '}';
        }
    }
    return '{"$return":' . text($value) . '}';
}

function direct(string $name, string $class, bool $row): \Closure
{
    if ($class === '') {
        function_exists($name) || stop("no function $name");
        $target = new \ReflectionFunction($name);
        $bind = fn() => $name;
    } else {
        class_exists($class) || enum_exists($class) || trait_exists($class) || stop("no class $class");
        method_exists($class, $name) || stop("$class has no method $name");
        $target = new \ReflectionMethod($class, $name);
        $target->isPublic() || stop("$class::$name is not public");
        $bind = fn() => [$target->isStatic() ? $class : new $class(), $name];
    }
    $convert = null;
    return function (array $values) use ($bind, $target, $name, $row, &$convert): string {
        $values = $row ? [$values] : $values;
        $convert ??= arguments($target, $name, count($values));
        $call = $bind();
        $values = $convert($values);
        try {
            $value = $call(...$values);
            $value = $value instanceof \Generator ? drained($value) : $value;
        } catch (\Throwable $error) {
            return raised($error);
        }
        return '{"$return":' . text($value) . '}';
    };
}

/** Each row makes one new object, then calls the methods its last value names. */
function sequence(string $name, array $actions): \Closure
{
    $made = class_exists($name);
    $made || function_exists($name) || stop("no class or function $name");
    $target = $made ? (new \ReflectionClass($name))->getConstructor() : new \ReflectionFunction($name);
    $start = $known = null;
    return function (array $row) use ($name, $made, $target, $actions, &$start, &$known): string {
        $calls = array_pop($row);
        $start ??= arguments($target, $name, count($row));
        $given = $start($row);
        $owner = $made ? new $name(...$given) : $name(...$given);
        if ($known === null) {
            $known = [];
            foreach ($actions as $action => [$params]) {
                method_exists($owner, $action) && is_callable([$owner, $action]) || stop("$name has no method $action");
                $known[$action] = arguments(new \ReflectionMethod($owner, $action), "$name::$action", count($params));
            }
        }
        $entries = [];
        foreach ($calls as $values) {
            $action = array_shift($values);
            $values = $known[$action]($values);
            try {
                $value = $owner->$action(...$values);
            } catch (\Throwable $error) {
                $entries[] = raised($error);
                continue;
            }
            $entries[] = observed($owner, $value, $actions[$action][1]);
        }
        return '[' . implode(',', $entries) . ']';
    };
}

// Marks a decimal, which must not be mistaken for text.
const DECIMAL = '/^\0-?\d+\.\d+$/D';

/** Pass each decimal as a numeric string, because a float would round it. */
function unmarked(mixed $value): mixed
{
    if (is_array($value)) {
        return array_map(unmarked(...), $value);
    }
    return is_string($value) && preg_match(DECIMAL, $value) ? substr($value, 1) : $value;
}

function decode(string $line): array
{
    $exact = preg_replace('/"(?:[^"\\\\]++|\\\\.)*+"(*SKIP)(*FAIL)|-?\d++\.\d++/', '"\u0000$0"', $line);
    return json_decode($exact ?? stop('cannot read the request'), true, 512, JSON_THROW_ON_ERROR);
}

function run(string $file, string $name, string $mode, string $class = ''): void
{
    ini_set('serialize_precision', '-1');
    // The launcher moved the protocol here, away from echo, STDOUT and child processes.
    $source = fopen('php://fd/4', 'r');
    $sink = fopen('php://fd/3', 'w');
    require __DIR__ . '/kept.php';
    $kept = new Kept();
    (static fn() => require_once realpath($file) ?: stop("no file $file"))();
    $reply = $mode[0] === '{' ? sequence($name, json_decode($mode, true)['do']) : direct($name, $class, $mode === 'row');
    $kept->begin();
    $write = fn(string $text) => fwrite($sink, $text) === strlen($text) || stop('incomplete Proof Harness response');
    while (($line = fgets($source)) !== false) {
        $replies = [];
        foreach (decode($line) as $row) {
            $kept->row();
            $replies[] = $reply($row);
        }
        $write('[' . implode(',', $replies) . "]\n");
    }
    $write($kept->close());
}

run(...array_slice($argv, 1));
