export const total = subtotal => subtotal + 7

export async function label(tier, amount, gift) {
  if (!['standard', 'express'].includes(tier)) throw new RangeError('unknown tier')
  const free = tier === 'standard' && amount >= 2
  return { label: free ? 'Free' : 'Paid', words: [tier, gift ? 'gift' : null] }
}

export function createShop(ready) {
  const shop = { fee: 7, total(subtotal) { return subtotal + this.fee }, close() {} }
  ready?.(shop)
  return shop
}
