import Foundation

struct Quote {
    let band: String
    let price: Decimal
}

func postage(kilos: Decimal, express: Bool) -> Quote {
    var exact = Decimal(string: express ? "8.50" : "3.20")! + kilos * Decimal(string: "0.45")!
    var price = Decimal()
    NSDecimalRound(&price, &exact, 2, .bankers)
    return Quote(band: kilos > 20 ? "heavy" : "standard", price: price)
}
