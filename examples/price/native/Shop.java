package shop;

final class Shop {
    private final long fee;

    private Shop(long fee) { this.fee = fee; }

    static Shop pricing() { return new Shop(7); }

    long total(long subtotal) { return subtotal + fee; }
}
