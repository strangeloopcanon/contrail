#!/bin/bash

set -euo pipefail

echo "✈️  Installing Contrail (all tools)..."

# Check for Rust
if ! command -v cargo &> /dev/null; then
    echo "❌ Rust is not installed. Please install it from https://rustup.rs"
    exit 1
fi

echo "📦 Building and installing all binaries via contrails..."
cargo install --path contrails --locked --force

echo "✅ Install successful!"
echo ""
echo "Installed commands:"
echo "  contrail    # storage analysis, encrypted Drive backups, native history and services"
echo "  memex       # per-repo context sync/share"
echo "  core_daemon # background capture"
echo "  dashboard   # local log UI"
echo "  analysis    # deeper local analysis UI"
echo "  importer    # original session import commands"
echo "  exporter    # filtered dataset export"
echo "  wrapup      # year-in-code report"
