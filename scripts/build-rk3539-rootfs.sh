#!/bin/sh
# Populate the ext4 image without mounting it or requiring root.
set -eu
busybox=$1
output=$2
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp"/bin "$tmp"/sbin "$tmp"/dev "$tmp"/proc "$tmp"/sys "$tmp"/root "$tmp"/tmp
install -m 755 "$busybox" "$tmp/bin/busybox"
ln -s busybox "$tmp/bin/sh"
chmod 1777 "$tmp/tmp"
cat > "$tmp/sbin/init" <<'EOF'
#!/bin/sh
export PATH=/bin:/sbin HOME=/root TERM=dumb PS1='rk3539# '
cd "$HOME"
busybox mount -t proc proc /proc || exit 1
busybox mount -t sysfs sysfs /sys || exit 1
exec busybox sh -i
EOF
chmod 755 "$tmp/sbin/init"
truncate -s 64M "$output"
mke2fs -q -F -t ext4 -L rk3539-root -d "$tmp" "$output"
