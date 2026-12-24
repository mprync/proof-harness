var builder = WebApplication.CreateBuilder(args);
builder.Services.AddSingleton(new Pricing(7));
await using var app = builder.Build();

#if PROOF_HARNESS
if (ProofHarness.Run(app.Services.GetRequiredService<Pricing>())) return;
#endif

app.MapGet("/price/{subtotal:long}", (long subtotal, Pricing pricing) => pricing.Total(subtotal));
app.Run();

sealed class Pricing(long fee)
{
    public long Total(long subtotal) => subtotal + fee;
}
