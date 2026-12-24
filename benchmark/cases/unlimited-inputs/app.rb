def fee(amount, code, region, weight)
  fee = 5
  fee = 12 if weight > 1000
  fee = 0 if code == "STAFF"
  { area: region, fee: }
end
