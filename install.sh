#!/bin/sh
# Build Proof Harness and install the `ph` command. No sudo is used.
#
#   curl --proto '=https' --tlsv1.2 -fsSL https://raw.githubusercontent.com/mprync/proof-harness/main/install.sh | sh
#   ./install.sh                 from a checkout, installs that checkout
#
# Options:
#   --ref <name>   Branch, tag or commit to install. Default: main. Not used from a checkout.
#   --to <dir>     Where the `ph` command goes. Default: ~/.local/bin.
#   --lib <dir>    Where its files go. Default: ~/.local/share/proof-harness.
#   --uninstall    Remove the command and its files.
#   --help         Show this help.
#
# The whole script is functions and `main "$@"` is the last line, so half a download never runs.
set -eu

REPO="https://github.com/mprync/proof-harness"

say() { printf '%s\n' "$*"; }
die() { printf 'install: error: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
cleanup() { if [ -n "${WORK:-}" ]; then rm -rf "$WORK"; fi; }

usage() {
  cat <<'EOF'
Build Proof Harness and install the `ph` command. No sudo is used.

Usage: install.sh [--ref <name>] [--to <dir>] [--lib <dir>] [--uninstall] [--help]

  --ref <name>   Branch, tag or commit to install. Default: main. Not used from a checkout.
  --to <dir>     Where the `ph` command goes. Default: ~/.local/bin.
  --lib <dir>    Where its files go. Default: ~/.local/share/proof-harness.
  --uninstall    Remove the command and its files.
EOF
}

# Only a link to our own files is replaced or removed, never another program with the same name.
ours() { [ -L "$BIN/ph" ] && case "$(readlink "$BIN/ph")" in "$LIB"/*) true ;; *) false ;; esac; }

main() {
  BIN="$HOME/.local/bin" LIB="$HOME/.local/share/proof-harness" REF=main REMOVE=
  while [ $# -gt 0 ]; do
    case "$1" in
      --ref) REF="${2:?--ref needs a name}"; shift ;;
      --to) BIN="${2:?--to needs a folder}"; shift ;;
      --lib) LIB="${2:?--lib needs a folder}"; shift ;;
      --uninstall) REMOVE=yes ;;
      --help|-h) usage; exit 0 ;;
      *) die "unknown option $1. Try --help." ;;
    esac
    shift
  done
  case "$BIN$LIB" in /*) ;; *) die "name whole paths" ;; esac

  if [ -n "$REMOVE" ]; then
    if ours; then rm "$BIN/ph"; fi
    for old in "$LIB"/build-*; do
      if [ -f "$old/bundle.json" ]; then rm -rf "$old"; fi
    done
    rmdir "$LIB" 2>/dev/null || true
    say "Removed Proof Harness."
    exit 0
  fi

  { [ ! -e "$BIN/ph" ] && [ ! -L "$BIN/ph" ]; } || ours || die "$BIN/ph is another program. Choose another folder with --to."
  have python3 || die "Python 3.11 or newer is needed."
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "Python 3.11 or newer is needed. This is $(python3 --version)."
  have cargo || die "Rust is needed to build the engine. Get it from https://rustup.rs"

  WORK=$(mktemp -d)
  trap cleanup EXIT
  trap 'exit 130' INT TERM
  HERE=$(dirname "$0")
  if [ -f "$HERE/ph" ] && [ -f "$HERE/Cargo.toml" ] && [ -d "$HERE/agent" ]; then
    SOURCE=$(cd "$HERE" && pwd)
  else
    have git || die "Git is needed to fetch the source."
    SOURCE="$WORK/source"
    say "Fetching $REPO ($REF)"
    git init -q "$SOURCE"
    git -C "$SOURCE" fetch -q --depth 1 "$REPO" "$REF"
    git -C "$SOURCE" -c advice.detachedHead=false checkout -q FETCH_HEAD
  fi

  say "Building the engine"
  mkdir -p "$BIN" "$LIB"
  BUILD="$LIB/build-$(date +%Y%m%d%H%M%S)-$$"
  (cd "$SOURCE" && python3 -B -m agent.bundle "$BUILD") >/dev/null
  "$BUILD/ph" help >/dev/null || die "the build does not start"

  # The new link replaces the old one in one step. Older builds go only after that.
  ln -s "$BUILD/ph" "$BIN/.ph-$$"
  mv -f "$BIN/.ph-$$" "$BIN/ph"
  for old in "$LIB"/build-*; do
    if [ "$old" != "$BUILD" ] && [ -f "$old/bundle.json" ]; then rm -rf "$old"; fi
  done

  say "Installed $BIN/ph"
  case ":$PATH:" in
    *":$BIN:"*) say "Try: ph help" ;;
    *) say "Add $BIN to your PATH, then try: ph help" ;;
  esac
}

main "$@"
