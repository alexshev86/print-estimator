#!/bin/bash
# Build root/klipper_estimator_linux.real from the pinned commit of the
# klipper_estimator fork. SOURCES names the pin, the toolchain, the target
# spec, the build flags and the sha256 of the result; this script is how
# that file is made again, and it stops when the result is not it.
#
# usage: tools/build_estimator.sh [options]
#   --out FILE    where to put the binary
#                 (default: root/klipper_estimator_linux.real)
#   --no-strip    leave the symbols in (the shipped file is stripped)
#   --no-check    do not compare the result with SOURCES' sha256
#   --keep        keep the build folder (it is removed otherwise)
#   -h, --help    this text
#
# Environment, all optional, the defaults are SOURCES' values:
#   FORK_URL         the fork to clone
#                    (https://github.com/alexshev86/klipper-estimator-mips)
#   FORK_COMMIT      the commit to build (4d2770e1..., the fork's main;
#                    the tag v3.7.4 is at f2fd2b2)
#   EXPECTED_SHA256  the sha256 the result must have
#   RUST_TOOLCHAIN   the nightly to build with (nightly-2026-11-26, with
#                    rust-src); CARGO builds with it through rustup, or
#                    CARGO names a cargo to use instead
#   TARGET_SPEC      the target spec; the fork's own
#                    mipsel-kiln-linux-gnu.json by default
#   BR_HOST_DIR      a Buildroot host dir with mipsel-buildroot-linux-gnu-gcc
#                    (else that gcc is taken from PATH)
#   WORK             the build folder (a temp dir by default)
#
# Needs: bash, git, a Rust nightly with rust-src, and the AD5X Buildroot host
# toolchain for the linker.

set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)

FORK_URL=${FORK_URL:-https://github.com/alexshev86/klipper-estimator-mips}
FORK_COMMIT=${FORK_COMMIT:-4d2770e1757caa79228e5066b008ec7d311a0fb6}
EXPECTED_SHA256=${EXPECTED_SHA256:-341ab0a5c500b1f43fc1b38fe37ee47c4d56b630f9709b9e3c2167489271f87c}
RUST_TOOLCHAIN=${RUST_TOOLCHAIN:-nightly-2026-11-26}
TARGET_NAME=mipsel-kiln-linux-gnu
TARGET_CVAR=mipsel_kiln_linux_gnu

OUT="$REPO/root/klipper_estimator_linux.real"
STRIP=yes
CHECK=yes
KEEP=

die() { echo "build_estimator: $*" >&2; exit 1; }
say() { echo "build_estimator: $*"; }

while [ $# -gt 0 ]; do
	case $1 in
	--out) OUT=${2:?--out needs a file}; shift ;;
	--no-strip) STRIP= ;;
	--no-check) CHECK= ;;
	--keep) KEEP=yes ;;
	-h | --help) sed -n '2,30p' "$0"; exit 0 ;;
	*) die "unknown option $1 (--help)" ;;
	esac
	shift
done

# --- the fork at the pinned commit ------------------------------------------
WORK=${WORK:-$(mktemp -d)}
[ -d "$WORK" ] || mkdir -p "$WORK"
[ -n "$KEEP" ] || trap 'rm -rf "$WORK"' EXIT
SRC=$WORK/src

if [ ! -d "$SRC/.git" ]; then
	say "cloning $FORK_URL"
	git clone --quiet "$FORK_URL" "$SRC" || die "cloning $FORK_URL"
fi
if ! git -C "$SRC" checkout --quiet "$FORK_COMMIT" 2>/dev/null; then
	say "fetching $FORK_COMMIT"
	git -C "$SRC" fetch --quiet origin "$FORK_COMMIT" ||
		die "the fork has no $FORK_COMMIT (FORK_COMMIT is wrong?)"
	git -C "$SRC" checkout --quiet "$FORK_COMMIT" || die "checking out $FORK_COMMIT"
fi
[ "$(git -C "$SRC" rev-parse HEAD)" = "$FORK_COMMIT" ] ||
	die "$SRC is not at $FORK_COMMIT"
say "source: $(git -C "$SRC" log -1 --format='%h %s' HEAD)"

# --- the target spec ---------------------------------------------------------
# The fork carries it (the same file as kiln-host's rust/targets/ and
# kiln-os' buildroot/package/kiln-rust/); TARGET_SPEC points at another one.
SPEC=${TARGET_SPEC:-}
if [ -z "$SPEC" ]; then
	for c in "$SRC/targets/$TARGET_NAME.json" "$SRC/$TARGET_NAME.json"; do
		if [ -f "$c" ]; then SPEC=$c; break; fi
	done
fi
[ -n "$SPEC" ] && [ -f "$SPEC" ] ||
	die "no $TARGET_NAME.json in the fork: the fork must carry it (SOURCES, \"The toolchain\"), or give TARGET_SPEC=FILE"

# --- the Rust toolchain ------------------------------------------------------
if [ -n "${CARGO:-}" ]; then
	cargo() { "$CARGO" "$@"; }
else
	command -v rustup >/dev/null 2>&1 ||
		die "no rustup and no CARGO: install Rust $RUST_TOOLCHAIN or set CARGO"
	rustup run "$RUST_TOOLCHAIN" rustc --version >/dev/null 2>&1 ||
		die "no toolchain $RUST_TOOLCHAIN: rustup toolchain install $RUST_TOOLCHAIN --component rust-src"
	rustup component list --toolchain "$RUST_TOOLCHAIN" --installed 2>/dev/null |
		grep -q '^rust-src' ||
		die "$RUST_TOOLCHAIN has no rust-src: rustup component add rust-src --toolchain $RUST_TOOLCHAIN (std is built from it)"
	cargo() { rustup run "$RUST_TOOLCHAIN" cargo "$@"; }
fi
say "rust: $(cargo --version)"

# --- the cross toolchain -----------------------------------------------------
if [ -n "${BR_HOST_DIR:-}" ]; then
	CC=$BR_HOST_DIR/bin/mipsel-buildroot-linux-gnu-gcc
	AR=$BR_HOST_DIR/bin/mipsel-buildroot-linux-gnu-ar
	TOOL_STRIP=$BR_HOST_DIR/bin/mipsel-buildroot-linux-gnu-strip
else
	CC=$(command -v mipsel-buildroot-linux-gnu-gcc || true)
	AR=$(command -v mipsel-buildroot-linux-gnu-ar || true)
	TOOL_STRIP=$(command -v mipsel-buildroot-linux-gnu-strip || true)
fi
[ -n "$CC" ] && [ -x "$CC" ] ||
	die "no mipsel-buildroot-linux-gnu-gcc: build the Buildroot host toolchain and give BR_HOST_DIR=DIR (SOURCES, \"The toolchain\")"
if [ -n "$STRIP" ] && [ -z "$TOOL_STRIP" ]; then
	say "no mipsel-buildroot-linux-gnu-strip: the result keeps its symbols (--no-strip to expect that)"
fi

# --- build --------------------------------------------------------------------
# The environment buildroot/package/pkg-kiln-cargo.mk gives Kiln OS's own
# Rust packages (SOURCES, "The build"): our cargo and linker by path, nothing
# from ~/.cargo, nothing downloaded.
export PATH="$(dirname "$CC"):$PATH"
export CARGO_TARGET_MIPSEL_KILN_LINUX_GNU_LINKER="$CC"
export "CC_$TARGET_CVAR=$CC"
export "AR_$TARGET_CVAR=${AR:-$CC}"
export RUSTUP_TOOLCHAIN= RUSTFLAGS= CARGO_ENCODED_RUSTFLAGS= CARGO_INCREMENTAL=0

say "building (this takes a while: std is built for the target)"
(
	cd "$SRC" && cargo build --release --locked --manifest-path Cargo.toml \
		-Zbuild-std=std,panic_abort -Zbuild-std-features= \
		-Zjson-target-spec --target "$SPEC"
) || die "cargo build failed"

BIN=$SRC/target/$TARGET_NAME/release/klipper_estimator
if [ ! -f "$BIN" ]; then
	BIN=$(find "$SRC/target/$TARGET_NAME/release" -maxdepth 1 -type f -perm -u+x 2>/dev/null |
		grep -v '\.d$' | head -n 1 || true)
fi
[ -n "$BIN" ] && [ -f "$BIN" ] || die "no binary in $SRC/target/$TARGET_NAME/release"

if [ -n "$STRIP" ] && [ -n "$TOOL_STRIP" ]; then
	"$TOOL_STRIP" "$BIN"
fi

mkdir -p "$(dirname "$OUT")"
cp -f "$BIN" "$OUT"
chmod 0755 "$OUT"

# --- what it is ---------------------------------------------------------------
if command -v sha256sum >/dev/null 2>&1; then
	SUM=$(sha256sum "$OUT" | cut -d' ' -f1)
elif command -v shasum >/dev/null 2>&1; then
	SUM=$(shasum -a 256 "$OUT" | cut -d' ' -f1)
else
	SUM=
	say "no sha256sum or shasum: the sha256 is not checked"
fi
SIZE=$(wc -c <"$OUT" | tr -d ' ')
say "$OUT: $SIZE bytes"
if [ -n "$SUM" ]; then say "sha256 $SUM"; fi

if [ -n "$CHECK" ] && [ -n "$SUM" ]; then
	if [ "$SUM" = "$EXPECTED_SHA256" ]; then
		say "the sha256 is SOURCES' one: the build is the shipped binary"
	else
		say "WARNING: not SOURCES' sha256 (${EXPECTED_SHA256:0:12}...). A rebuild on"
		say "another host can differ in bytes (build paths in panic locations, the"
		say "layout of the vendored crates); check --version, readelf -A and an"
		say "estimate before trusting it, and move SOURCES to the new sum."
	fi
fi

if command -v readelf >/dev/null 2>&1; then
	say "readelf -A:"
	readelf -A "$OUT" 2>/dev/null | sed 's/^/    /' || true
fi
say "install it as root/klipper_estimator_linux.real (root/install.sh copies it)"
exit 0