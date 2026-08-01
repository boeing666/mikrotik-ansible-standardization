# netstd-lab

Стенд проекта «Стандартизация сетевых устройств (MikroTik + Ansible + GitHub + Zabbix)» на эмуляторе MikroTik CHR в Docker Desktop.

## Что внутри

- `chr/` - образ CHR: Alpine + QEMU + официальный образ RouterOS с download.mikrotik.com
- `compose.yaml` - пробный стенд из 3 точек:
  - `ekb-01` - RouterOS 7.25.1, 5 портов (как hEX)
  - `msk-01` - RouterOS 7.25.1, 10 портов (как RB4011)
  - `nsk-01` - RouterOS 6.49.23, 5 портов (старая точка на v6)

## Запуск

```bash
docker compose build ekb-01 nsk-01   # по одному образу на версию
docker compose up -d --no-build
```

- Каждая точка грузится около минуты, без KVM процессор эмулируется программно.
- Доступ из сети `netstd_mgmt` по имени точки: SSH 22, API 8728, WebFig 80, SNMP 161/udp.
- Логин `admin`, пароль пустой (до первой настройки).
- Состояние роутера хранится в томе, `docker compose down -v` сбрасывает стенд к заводскому.
