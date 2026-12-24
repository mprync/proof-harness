# DuckDB's own client on one database file, in a container so that the case needs no installation.
exec docker run --rm -i --quiet --network none --memory 200m --volume "$1":/data duckdb/duckdb:1.4.3 /duckdb -bail -json /data/shop
