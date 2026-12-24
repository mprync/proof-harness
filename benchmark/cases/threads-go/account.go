package account

import (
	"sync"
	"sync/atomic"
)

type ShortError struct{}

func (ShortError) Error() string { return "short" }

type Account struct {
	lock           sync.Mutex
	balance, saved int
}

var (
	other   sync.Mutex
	counter *atomic.Int64 // For every account, made with the first ticket.
)

func NewAccount(opening int) *Account {
	if counter != nil {
		counter.Store(0)
	}
	return &Account{balance: opening}
}

func (a *Account) Deposit() int {
	a.lock.Lock()
	defer a.lock.Unlock()
	balance := a.balance
	a.balance = balance + 1
	return a.balance
}

func (a *Account) Withdraw(amount int) (int, error) {
	a.lock.Lock()
	defer a.lock.Unlock()
	if amount > a.balance {
		return 0, ShortError{}
	}
	a.balance -= amount
	return a.balance, nil
}

func (a *Account) Save() (int, error) {
	a.lock.Lock() // Always before the other lock.
	defer a.lock.Unlock()
	if a.balance == 0 {
		return 0, ShortError{}
	}
	a.balance--
	other.Lock()
	defer other.Unlock()
	a.saved++
	return a.saved, nil
}

func (a *Account) Ticket() int {
	other.Lock() // Only one counter.
	if counter == nil {
		counter = new(atomic.Int64)
	}
	other.Unlock()
	return int(counter.Add(1))
}

func (a *Account) Totals() (balance, saved int) {
	a.lock.Lock()
	defer a.lock.Unlock()
	balance = a.balance
	return balance, a.saved
}
