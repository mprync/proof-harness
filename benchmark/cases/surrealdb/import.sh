# Runs statements with SurrealDB's own client, inside the server's container. `surreal sql` would end well after an error.
exec docker exec -i "$PROOF_HARNESS_SERVER" /surreal import --log error --database "$1" /dev/stdin
