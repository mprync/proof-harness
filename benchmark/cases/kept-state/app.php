<?php
// The same as app.py. A handle is data that PHP cannot show.
const RATES = ['a' => 8, 'b' => 1];

class Totals
{
    public static int $calls = 0;
    public static $file = null;
}

if (getenv('KEEP') === 'unreadable') {
    Totals::$file = fopen('/dev/null', 'r');
}

function square(int $a, int $b): int
{
    static $last = null;
    if (getenv('KEEP') === 'global') {
        $last = $a;
    } elseif (getenv('KEEP') === 'class') {
        Totals::$calls++;
    }
    return $a * RATES['a'] + $b * RATES['b'];
}
