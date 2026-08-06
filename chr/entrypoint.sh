#!/bin/sh
# Запуск CHR в QEMU. ether1 смотрит в сеть контейнера: порты 22/8728/80/161 контейнера
# пробрасываются на роутер. EXTRA_NICS добавляет «пустые» порты, чтобы имитировать
# разные модели (hEX, RB4011, CCR отличаются числом интерфейсов).
set -e

DISK=/data/disk.qcow2
if [ ! -f "$DISK" ]; then
    # копия при записи поверх базового образа: состояние роутера живёт в томе /data
    qemu-img create -q -f qcow2 -b /chr/base.img -F raw "$DISK"
fi

if [ -e /dev/kvm ]; then
    ACCEL="-enable-kvm -cpu host"
else
    ACCEL="-accel tcg,thread=multi"
fi

FWD="hostfwd=tcp::22-:22,hostfwd=tcp::8728-:8728,hostfwd=tcp::80-:80,hostfwd=udp::161-:161"
NICS="-netdev user,id=n0,net=10.0.2.0/24,$FWD -device virtio-net-pci,netdev=n0"
i=1
while [ "$i" -le "$EXTRA_NICS" ]; do
    NICS="$NICS -netdev user,id=n$i,restrict=on -device virtio-net-pci,netdev=n$i"
    i=$((i + 1))
done

# shellcheck disable=SC2086
exec qemu-system-x86_64 $ACCEL -smp 1 -m "$RAM" -nographic -serial mon:stdio \
    -drive file="$DISK",if=ide,format=qcow2 $NICS
