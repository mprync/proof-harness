# The languages and compilers of the Linux runs. linux.py builds a stage of this for each system.
ARG BASE
FROM golang:1.27-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50 AS go
FROM eclipse-temurin:25-jdk@sha256:a3004be8af9de358fb952d3535a3c3475d16d32430b9dff29f91a6fb8f9c8677 AS java
FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:75e4e163eab3277548a21815b44d3ac4aef3ecfd86150ab7543ba9074555dc2e AS dotnet
FROM rust:1.99.1-slim-trixie@sha256:f6c4a35d21dbb3c89d7a8d056c193e94fc09037f2b58dd858b09c39a47dd02d7 AS rust
RUN cd /usr/local/rustup/toolchains/* && mkdir -p /rust/bin && cp bin/rustc /rust/bin && cp -R lib /rust

FROM $BASE AS usual
RUN if command -v apk; \
    then apk add --no-cache python3 nodejs ruby ruby-bigdecimal ruby-logger php83-cli jq gcc g++ musl-dev && ln -sf php83 /usr/bin/php; \
    else apt-get update && apt-get install -y --no-install-recommends python3 ruby php-cli jq gcc g++ libc6-dev \
         && rm -rf /var/lib/apt/lists/*; \
    fi

# Four times as large, so only the tests that need these languages wait for it.
FROM usual AS languages
COPY --from=go /usr/local/go /usr/local/go
COPY --from=java /opt/java/openjdk /usr/local/java
COPY --from=dotnet /usr/share/dotnet /usr/local/dotnet
COPY --from=rust /rust /usr/local/rust
ENV PATH=/usr/local/rust/bin:/usr/local/go/bin:/usr/local/java/bin:/usr/local/dotnet:$PATH \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1 DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1
# Go compiles its own library here once instead of in every test.
RUN printf 'package main\nimport _ "net/http"\nfunc main() {}\n' > /tmp/a.go && go build -o /tmp/a /tmp/a.go && rm /tmp/a /tmp/a.go
