package shop

import java.math.BigDecimal
import java.math.RoundingMode

data class Quote(val band: String, val price: BigDecimal)

fun postage(kilos: BigDecimal, express: Boolean): Quote {
    val price = BigDecimal(if (express) "8.50" else "3.20") + kilos * BigDecimal("0.45")
    return Quote(if (kilos > BigDecimal(20)) "heavy" else "standard", price.setScale(2, RoundingMode.HALF_EVEN))
}
