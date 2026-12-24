use std::sync::atomic::{AtomicI64, Ordering::SeqCst};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

#[derive(Debug)]
pub struct ShortError;

/// An account that any number of threads may use at once.
pub struct Account {
    balance: Mutex<i64>,
    saved: Mutex<i64>,
}

/// For every account, made with the first ticket.
static COUNTER: Mutex<Option<Arc<AtomicI64>>> = Mutex::new(None);

fn hold<T>(value: &Mutex<T>) -> MutexGuard<'_, T> {
    value.lock().unwrap_or_else(PoisonError::into_inner)
}

fn counter() -> Arc<AtomicI64> {
    hold(&COUNTER).get_or_insert_default().clone()
}

impl Account {
    pub fn new(opening: i64) -> Self {
        if let Some(counter) = &*hold(&COUNTER) {
            counter.store(0, SeqCst);
        }
        Account { balance: Mutex::new(opening), saved: Mutex::new(0) }
    }

    pub fn deposit(&self) -> i64 {
        let mut balance = hold(&self.balance);
        *balance += 1;
        *balance
    }

    pub fn withdraw(&self, amount: i64) -> Result<i64, ShortError> {
        let mut balance = hold(&self.balance);
        if amount > *balance {
            return Err(ShortError);
        }
        *balance -= amount;
        Ok(*balance)
    }

    pub fn save(&self) -> Result<i64, ShortError> {
        let mut balance = hold(&self.balance); // Always before the other lock.
        if *balance == 0 {
            return Err(ShortError);
        }
        *balance -= 1;
        let mut saved = hold(&self.saved);
        *saved += 1;
        Ok(*saved)
    }

    pub fn ticket(&self) -> i64 {
        counter().fetch_add(1, SeqCst) + 1
    }

    pub fn totals(&self) -> [i64; 2] {
        let balance = hold(&self.balance);
        let saved = hold(&self.saved);
        [*balance, *saved]
    }
}
