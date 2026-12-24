#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* C has no decimal type. Money arrives and leaves as exact text. */
struct quote {
    const char *band;
    char price[16];
};

struct quote postage(const char *kilos, bool express) {
    long tenths = strtol(kilos, NULL, 10) * 10 + strtol(strchr(kilos, '.') + 1, NULL, 10);
    long mills = (express ? 8500 : 3200) + tenths * 45;
    long cents = mills / 10 + (mills % 10 > 5 || (mills % 10 == 5 && mills / 10 % 2));
    struct quote quote = {.band = tenths > 200 ? "heavy" : "standard"};
    snprintf(quote.price, sizeof quote.price, "%ld.%02ld", cents / 100, cents % 100);
    return quote;
}
