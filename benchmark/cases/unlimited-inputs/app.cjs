exports.fee = (amount, code, region, weight) => {
  let fee = 5;
  if (weight > 1000) fee = 12;
  if (code === "STAFF") fee = 0;
  return { area: region, fee };
};
