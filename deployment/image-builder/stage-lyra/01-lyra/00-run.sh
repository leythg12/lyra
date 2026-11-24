#!/bin/bash -e
# pi-gen sub-stage: install LYRA into the image by running the regular installer inside the
# chroot in --image mode (no service starts, no first boot, no device identity).
# files/lyra-src is populated by deployment/image-builder/build.sh.

SRC_DIR="files/lyra-src"
STAGING="${ROOTFS_DIR}/var/tmp/lyra-src"   # not /tmp: on_chroot mounts a tmpfs there

if [ ! -f "${SRC_DIR}/deployment/installation/install.sh" ]; then
	echo "LYRA sources missing in $(pwd)/${SRC_DIR} - run deployment/image-builder/build.sh" >&2
	exit 1
fi

rm -rf "${STAGING}"
mkdir -p "${STAGING}"
cp -a "${SRC_DIR}/." "${STAGING}/"

on_chroot << EOF
bash /var/tmp/lyra-src/deployment/installation/install.sh --image --src /var/tmp/lyra-src --hostname "${TARGET_HOSTNAME}"
EOF

rm -rf "${STAGING}"

# Safety net: an image must never carry a device identity, secret or database - every card
# flashed from it creates its own on first boot.
for f in device/identity.json device/credentials.json device/firstboot.done database/lyra.db; do
	if [ -e "${ROOTFS_DIR}/var/lib/lyra/${f}" ]; then
		echo "FATAL: ${ROOTFS_DIR}/var/lib/lyra/${f} exists in the image" >&2
		exit 1
	fi
done

# Owner-facing Wi-Fi template on the FAT boot partition (install.sh copies it; make sure).
if [ ! -f "${ROOTFS_DIR}/boot/firmware/lyra-wifi.txt.example" ]; then
	install -m 644 "${SRC_DIR}/pi/os/boot/lyra-wifi.txt.example" "${ROOTFS_DIR}/boot/firmware/lyra-wifi.txt.example"
fi

# Apt caches are not needed on the device.
on_chroot << EOF
apt-get clean
EOF
