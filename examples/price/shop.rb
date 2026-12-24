require "bigdecimal"

class ValueError < StandardError; end

def total(subtotal) = subtotal + 7

def fee(tier, amount, gift)
  raise ValueError, "unknown tier" unless %w[standard express].include?(tier)

  free = tier == "standard" && amount >= 2
  shipping = free ? 0 : (amount * BigDecimal("0.125")).round(2, :half_even)
  { label: free ? "Free" : "Paid", fee: shipping + (gift ? BigDecimal("0.50") : 0), insured: tier == "express" }
end
