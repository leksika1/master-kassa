FROM golang:1.27-bookworm AS build
WORKDIR /src/go
ENV GOMODCACHE=/src/go/.cache/mod GOCACHE=/src/go/.cache/build GOPATH=/src/go/.cache/gopath
COPY go/go.mod go/go.sum ./
RUN go mod download
COPY go/cmd ./cmd
COPY go/internal ./internal
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/master-kassa ./cmd/master-kassa

FROM gcr.io/distroless/static-debian12:nonroot
WORKDIR /app
COPY --from=build /out/master-kassa /app/master-kassa
COPY codifiers /app/codifiers
COPY docs/mcp_write_contract.json /app/docs/mcp_write_contract.json
USER nonroot:nonroot
ENTRYPOINT ["/app/master-kassa"]
