#!/bin/sh
# Запуск CHR в QEMU.
#  ether1      - управление: NAT QEMU, порты 22/8728/8291/80/21/161 контейнера пробрасываются на роутер;
#  ether2..    - каналы данных: интерфейсы контейнера d1, d2, ... (сети Docker) связаны с tap роутера
#                перенаправлением кадров tc mirred, поэтому OSPF и трафик идут по сетям Docker;
#                обрыв и деградацию канала имитирует netem на dN и tapN (lab/faults);
#  дальше      - EXTRA_NICS «пустых» портов, чтобы имитировать число портов модели.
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

# MAC-адреса постоянны для узла: 52:54:00:<3 байта от имени>:<номер порта>
H=$(hostname | cksum | cut -d' ' -f1)
MACBASE=$(printf '52:54:%02x:%02x:%02x' $((H % 256)) $((H / 256 % 256)) $((H / 65536 % 256)))

FWD="hostfwd=tcp::22-:22,hostfwd=tcp::8728-:8728,hostfwd=tcp::8291-:8291,hostfwd=tcp::80-:80"
FWD="$FWD,hostfwd=tcp::21-:21,hostfwd=udp::161-:161"
NICS="-netdev user,id=n0,net=10.0.2.0/24,$FWD -device virtio-net-pci,netdev=n0,mac=$MACBASE:00"

i=1
while ip link show "d$i" >/dev/null 2>&1; do
    # мост Linux здесь не подходит: он выучивает MAC роутера на порту dN по отражённым
    # широковещательным кадрам и перестаёт отдавать ответы в tap
    ip addr flush dev "d$i"
    ip tuntap add "tap$i" mode tap
    ip link set "d$i" promisc on up
    ip link set "tap$i" promisc on up
    for pair in "d$i tap$i" "tap$i d$i"; do
        set -- $pair
        tc qdisc add dev "$1" ingress
        tc filter add dev "$1" parent ffff: matchall action mirred egress redirect dev "$2"
    done
    NICS="$NICS -netdev tap,id=d$i,ifname=tap$i,script=no,downscript=no"
    NICS="$NICS -device virtio-net-pci,netdev=d$i,mac=$MACBASE:$(printf %02x "$i")"
    i=$((i + 1))
done

j=0
while [ "$j" -lt "$EXTRA_NICS" ]; do
    NICS="$NICS -netdev user,id=x$j,restrict=on -device virtio-net-pci,netdev=x$j"
    j=$((j + 1))
done

# shellcheck disable=SC2086
exec qemu-system-x86_64 $ACCEL -smp 1 -m "$RAM" -nographic -serial mon:stdio \
    -drive file="$DISK",if=ide,format=qcow2 $NICS
