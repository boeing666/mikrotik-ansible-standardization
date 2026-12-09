#!/bin/sh
# Запуск CHR в QEMU.
#  ether1      - управление: NAT QEMU, порты 22/8728/8729/8291/80/21/161 контейнера пробрасываются на роутер;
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

FWD="hostfwd=tcp::22-:22,hostfwd=tcp::8728-:8728,hostfwd=tcp::8729-:8729,hostfwd=tcp::8291-:8291,hostfwd=tcp::80-:80"
FWD="$FWD,hostfwd=tcp::21-:21,hostfwd=udp::161-:161"
NICS="-netdev user,id=n0,net=10.0.2.0/24,$FWD -device virtio-net-pci,netdev=n0,mac=$MACBASE:00"

i=1
while ip link show "d$i" >/dev/null 2>&1; do
    # мост Docker возвращает отправителю его же широковещательные кадры (hairpin), поэтому
    # кадры с MAC самого роутера отбрасываются: иначе OSPF видит свои hello и не сходится,
    # а мост Linux на месте mirred выучил бы MAC роутера не на том порту
    MAC="$MACBASE:$(printf %02x "$i")"
    ip addr flush dev "d$i"
    ip tuntap add "tap$i" mode tap
    ip link set "d$i" promisc on up
    ip link set "tap$i" promisc on up
    tc qdisc add dev "d$i" ingress
    tc filter add dev "d$i" parent ffff: prio 1 protocol all flower src_mac "$MAC" action drop
    tc filter add dev "d$i" parent ffff: prio 2 matchall action mirred egress redirect dev "tap$i"
    tc qdisc add dev "tap$i" ingress
    tc filter add dev "tap$i" parent ffff: matchall action mirred egress redirect dev "d$i"
    NICS="$NICS -netdev tap,id=d$i,ifname=tap$i,script=no,downscript=no"
    NICS="$NICS -device virtio-net-pci,netdev=d$i,mac=$MAC"
    i=$((i + 1))
done

j=0
while [ "$j" -lt "$EXTRA_NICS" ]; do
    NICS="$NICS -netdev user,id=x$j,restrict=on -device virtio-net-pci,netdev=x$j"
    j=$((j + 1))
done

# При остановке контейнера роутер выключается штатно (ACPI): RouterOS 6 иначе теряет
# конфигурацию, которую ещё не записал на диск.
MON=/run/qemu-monitor
shutdown() {
    echo "system_powerdown" | socat - "UNIX-CONNECT:$MON" >/dev/null 2>&1 || kill "$QEMU"
    wait "$QEMU"
}
trap shutdown TERM INT

# shellcheck disable=SC2086
qemu-system-x86_64 $ACCEL -smp "${SMP:-1}" -m "$RAM" -display none -serial stdio \
    -monitor "unix:$MON,server,nowait" -drive file="$DISK",if=ide,format=qcow2 $NICS &
QEMU=$!
wait "$QEMU"
