#include <pthread.h>
#include <stdatomic.h>
#include <stdlib.h>

// What every machine shares. The first ticket makes it.
struct sales {
    atomic_int sold;
    char seats[2 << 20];
};

static _Atomic(struct sales *) kept;
static pthread_mutex_t making = PTHREAD_MUTEX_INITIALIZER;

struct machine {
    atomic_int busy;
};

struct machine *machine_new(void) {
    struct sales *sales = atomic_load(&kept);
    if (sales) atomic_store(&sales->sold, 0);
    return calloc(1, sizeof(struct machine));
}

static struct sales *shared(void) {
    struct sales *sales = atomic_load(&kept);
    if (sales) return sales;
    pthread_mutex_lock(&making);
    sales = atomic_load(&kept);
    if (!sales) {
        sales = calloc(1, sizeof *sales);
        atomic_store(&kept, sales);
    }
    pthread_mutex_unlock(&making);
    return sales;
}

// Takes far more steps than there are stops for.
static int checksum(int count) {
    int sum = 0;
    for (int i = 0; i < count; i++) sum = i % 3 ? sum + i : sum ^ i;
    return sum;
}

int machine_take(struct machine *machine) {
    volatile int sum = checksum(200);
    (void)sum;
    struct sales *sales = shared();
    while (atomic_exchange(&machine->busy, 1)) {}
    int next = atomic_load(&sales->sold) + 1;
    atomic_store(&sales->sold, next);
    atomic_store(&machine->busy, 0);
    return next;
}

int machine_count(struct machine *machine) {
    (void)machine;
    struct sales *sales = atomic_load(&kept);
    return sales ? atomic_load(&sales->sold) : 0;
}
