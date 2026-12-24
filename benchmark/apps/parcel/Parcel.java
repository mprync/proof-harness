package parcel;

final class Parcel {
    record Quote(String band, long price) {}

    static Quote quote(long grams, boolean express) {
        return new Quote(grams > 500 ? "heavy" : "light", grams * 2 + (express ? 7 : 3));
    }
}
