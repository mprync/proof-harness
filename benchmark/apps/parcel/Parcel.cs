namespace Shop;

public sealed record Quote(string Band, long Price);

public static class Parcel
{
    public static Quote Quote(long grams, bool express) => new(grams > 500 ? "heavy" : "light", grams * 2 + (express ? 7 : 3));
}
