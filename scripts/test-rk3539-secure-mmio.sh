#!/bin/sh
# Exercise secure peripherals from EL3 and verify denial from nonsecure EL1.
set -eu
cd "$(dirname "$0")/.."
tmp=$(mktemp -d "${TMPDIR:-/tmp/opencode}/rk3539-secure.XXXXXX")
trap 'rm -f "$tmp/test.o" "$tmp/test.bin"; rmdir "$tmp"' EXIT
prefix=${CROSS_COMPILE:-aarch64-linux-gnu-}
run_test() {
    "${prefix}objcopy" -O binary "$tmp/test.o" "$tmp/test.bin"
    timeout 10 "${QEMU:-build/qemu/qemu-system-aarch64}" -M rk3539 \
        -display none -serial none -monitor none -semihosting-config enable=on,target=native \
        -device "loader,file=$tmp/test.bin,addr=0x10000,cpu-num=0,force-raw=on" "$@"
}
"${prefix}as" -o "$tmp/test.o" scripts/test-rk3539-secure-mmio.S
run_test
echo 'PASS: RK3539 RKCE reset, RNG freshness, OTP and SARADC completion, TrustZone access, and GIC self-SGI'
"${prefix}as" --defsym SYNTHETIC_KEYLAD=1 -o "$tmp/test.o" scripts/test-rk3539-secure-mmio.S
run_test -global rk3539-rkce.synthetic-keylad=on
echo 'PASS: RK3539 synthetic key ladder, AES-ECB known answer, TD error, and TrustZone access'
