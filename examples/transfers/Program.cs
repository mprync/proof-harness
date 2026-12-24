using Npgsql;

var builder = WebApplication.CreateSlimBuilder(args);
builder.WebHost.UseUrls("http://127.0.0.1:0");
builder.Logging.ClearProviders();
await using var bank = NpgsqlDataSource.Create(builder.Configuration.GetConnectionString("Bank")!);
var app = builder.Build();

app.MapPost("/withdraw", async (Withdrawal request) =>
{
    await using var connection = await bank.OpenConnectionAsync();
    await using var transaction = await connection.BeginTransactionAsync();
    // Without FOR UPDATE two requests can read the same balance, and one withdrawal is lost.
    await using var read = new NpgsqlCommand("SELECT balance FROM account WHERE id = 1 FOR UPDATE", connection);
    var balance = (decimal)(await read.ExecuteScalarAsync())!;
    if (request.Amount > balance)
        return Results.Conflict();
    await using var write = new NpgsqlCommand("UPDATE account SET balance = @left WHERE id = 1", connection);
    write.Parameters.AddWithValue("left", balance - request.Amount);
    await write.ExecuteNonQueryAsync();
    await transaction.CommitAsync();
    return Results.Ok();
});

await app.StartAsync();
Console.WriteLine(app.Urls.Single());
await app.WaitForShutdownAsync();

record Withdrawal(decimal Amount);
