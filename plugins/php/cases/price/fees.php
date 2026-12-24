<?php

enum Tier: string
{
    case Standard = 'standard';
    case Express = 'express';
}

final class Fees
{
    public static function fee(string $tier, string $amount, bool $gift): array
    {
        $tier = Tier::tryFrom($tier) ?? throw new ValueError('unknown tier');
        $free = $tier === Tier::Standard && $amount >= 2;
        // Tenths of a cent, rounded half to even.
        $mills = $free ? 0 : (int) round($amount * 100) * 125;
        $cents = intdiv($mills, 1000);
        $rest = $mills % 1000;
        $cents += $rest > 500 || ($rest === 500 && $cents % 2) ? 1 : 0;
        return [
            'label' => $free ? 'Free' : 'Paid',
            'fee' => ($cents + ($gift ? 50 : 0)) / 100,
            'insured' => $tier === Tier::Express,
        ];
    }
}
