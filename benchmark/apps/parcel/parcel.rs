#[derive(Debug)]
pub struct Quote {
    pub band: &'static str,
    pub price: i64,
}

pub fn quote(grams: i64, express: bool) -> Quote {
    Quote {
        band: if grams > 500 { "heavy" } else { "light" },
        price: grams * 2 + if express { 7 } else { 3 },
    }
}
