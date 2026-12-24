<?php
// What `plugin check` calls.

function same(mixed $value): mixed
{
    return $value;
}

function fail(int $value): never
{
    throw new DomainException('as asked');
}

function noisy(int $value): int
{
    echo "[{\"\$return\":0}]\n";
    system('echo \'[{"$return":0}]\'');
    return $value;
}
