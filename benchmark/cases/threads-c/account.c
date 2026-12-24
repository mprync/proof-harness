#include <pthread.h>
#include <stdatomic.h>
#include <stdlib.h>

struct account {
    pthread_mutex_t lock;
    int balance, saved;
};

static pthread_mutex_t other = PTHREAD_MUTEX_INITIALIZER;
static atomic_int *counter;  // For every account, made with the first ticket.

struct totals {
    int balance, saved;
};

struct account *account_new(int opening) {
    struct account *account = calloc(1, sizeof *account);
    pthread_mutex_init(&account->lock, NULL);
    account->balance = opening;
    if (counter) *counter = 0;
    return account;
}

int account_deposit(struct account *account) {
    pthread_mutex_lock(&account->lock);
    int balance = account->balance;
    account->balance = ++balance;
    pthread_mutex_unlock(&account->lock);
    return balance;
}

int account_withdraw(struct account *account, int amount) {
    int left = -1;
    pthread_mutex_lock(&account->lock);
    if (amount <= account->balance) {
        left = account->balance -= amount;
    }
    pthread_mutex_unlock(&account->lock);
    return left;
}

int account_save(struct account *account) {
    int saved = -1;
    pthread_mutex_lock(&account->lock);  // Always before the other lock.
    if (account->balance > 0) {
        account->balance--;
        pthread_mutex_lock(&other);
        saved = ++account->saved;
        pthread_mutex_unlock(&other);
    }
    pthread_mutex_unlock(&account->lock);
    return saved;
}

int account_ticket(struct account *account) {
    (void)account;
    pthread_mutex_lock(&other);
    if (!counter) counter = calloc(1, sizeof *counter);  // Only one counter.
    pthread_mutex_unlock(&other);
    return atomic_fetch_add(counter, 1) + 1;
}

struct totals account_totals(struct account *account) {
    struct totals totals;
    pthread_mutex_lock(&account->lock);
    totals.balance = account->balance;
    totals.saved = account->saved;
    pthread_mutex_unlock(&account->lock);
    return totals;
}

void account_free(struct account *account) {
    pthread_mutex_destroy(&account->lock);
    free(account);
}
