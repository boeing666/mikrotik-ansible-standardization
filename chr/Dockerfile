# MikroTik CHR внутри контейнера: QEMU + официальный образ с download.mikrotik.com
FROM alpine:3.22

ARG CHR_VERSION=7.25.1
RUN apk add --no-cache qemu-system-x86_64 qemu-img \
 && wget -q -O /tmp/chr.zip "https://download.mikrotik.com/routeros/${CHR_VERSION}/chr-${CHR_VERSION}.img.zip" \
 && unzip -q /tmp/chr.zip -d /tmp \
 && mkdir /chr && mv /tmp/chr-${CHR_VERSION}.img /chr/base.img \
 && rm /tmp/chr.zip

ENV CHR_VERSION=${CHR_VERSION} \
    EXTRA_NICS=0 \
    RAM=256

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

VOLUME /data
# 22 SSH, 8728 API, 80 WebFig, 161/udp SNMP
EXPOSE 22 8728 80 161/udp
ENTRYPOINT ["/entrypoint.sh"]
