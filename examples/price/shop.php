<?php

final class Shop
{
    public static function total(int $subtotal): int
    {
        return $subtotal + 7;
    }
}
