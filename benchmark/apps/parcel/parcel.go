package parcel

type Quote struct {
	Band  string `json:"band"`
	Price int64  `json:"price"`
}

func quote(grams int64, express bool) Quote {
	band, extra := "light", int64(3)
	if grams > 500 {
		band = "heavy"
	}
	if express {
		extra = 7
	}
	return Quote{Band: band, Price: grams*2 + extra}
}
