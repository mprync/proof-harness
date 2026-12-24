# Firebird's own client, inside the server's container. ISC_USER and ISC_PASSWORD are set there.
exec docker exec -i "$PROOF_HARNESS_SERVER" isql -quiet -bail -charset UTF8 "$@"
