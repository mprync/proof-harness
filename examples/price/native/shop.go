package shop

type prices struct{ fee int64 }

func pricing() prices { return prices{fee: 7} }

func (p prices) total(subtotal int64) int64 { return subtotal + p.fee }
