#!/bin/bash
set -eu
curl -fsS -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"set_stock","arguments":{"sku":"amber-17","quantity":13}}}' http://inventory:8080/mcp
