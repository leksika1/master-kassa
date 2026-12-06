$env:GOMODCACHE = Join-Path $PSScriptRoot '.cache/mod'
$env:GOCACHE = Join-Path $PSScriptRoot '.cache/build'
$env:GOPATH = Join-Path $PSScriptRoot '.cache/gopath'
