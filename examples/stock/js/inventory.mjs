export class Inventory {
  #receipts = new Map()
  holds = new Map()
  revision = 0
  shipped = 0

  constructor(opening) {
    this.available = opening
  }

  reserve(order, units) {
    if (this.#receipts.has(order)) {
      return this.#receipts.get(order) === units ? units : 0
    }
    if (units < 1 || units > this.available) return 0
    this.#receipts.set(order, units)
    this.holds.set(order, units)
    this.available -= units
    this.revision++
    return units
  }

  #release(order) {
    const units = this.holds.get(order) ?? 0
    if (this.holds.delete(order)) this.revision++
    return units
  }

  cancel(order) {
    const units = this.#release(order)
    this.available += units
    return units
  }

  ship(order) {
    const units = this.#release(order)
    this.shipped += units
    return units
  }
}
