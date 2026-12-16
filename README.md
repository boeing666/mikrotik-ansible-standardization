# Стандартизация сетевых устройств: MikroTik + Ansible + GitHub + Zabbix

Плейбуки Ansible, которые приводят маршрутизаторы MikroTik к единой настройке: бэкап на почту, обновление прошивки, DNS, доступ к IP Services, бридж и VLAN, SNMP. Проверены на цифровом двойнике сети: 29 маршрутизаторов MikroTik CHR (RouterOS 6 и 7) в Docker, Zabbix и веб-панель с картой сети.

Подробное описание: [MANUAL.md](MANUAL.md).

## Что нужно

- Docker Desktop, 16 ГБ памяти и больше (29 роутеров занимают около 8 ГБ).
- Для своей сети: доступ к роутерам по API RouterOS (порт 8728 или 8729) с машины, где запускается Ansible.

## Где что прописать

1. `ansible/.env`: скопировать из `ansible/.env.example` и заполнить.
   - `ROS_USER`, `ROS_PASSWORD`: учётная запись на роутерах.
   - `SMTP_SERVER`, `SMTP_USER`, `SMTP_PASSWORD`, `BACKUP_EMAIL_TO`: куда и через какой сервер слать бэкапы.
   - `ZABBIX_URL` и `ZABBIX_TOKEN` (или `ZABBIX_USER` и `ZABBIX_PASSWORD`): если роутеры нужно добавить в Zabbix.

   Остальные параметры (DNS, VLAN, SNMP, канал прошивки) уже заданы по решениям заказчика, менять их не обязательно.
2. `.env` в корне (необязательно): `MT_ACCOUNT` и `MT_PASSWORD` от mikrotik.com, чтобы получить пробную лицензию CHR на 60 дней. Без неё каждый порт роутера ограничен 1 Мбит/с.

Оба файла `.env` в git не попадают.

## Запуск двойника сети

```bash
docker build -t netstd/chr:7.25.1 --build-arg CHR_VERSION=7.25.1 chr
docker build -t netstd/chr:6.49.18 --build-arg CHR_VERSION=6.49.18 chr
docker compose up -d --build
docker compose exec lab python provision.py
```

- Панель: http://localhost:8080
- Zabbix: http://localhost:8081 (Admin / zabbix)

## Запуск плейбуков

```bash
docker compose run --rm ansible ansible-playbook playbooks/site.yml --limit ekb-01   # одна точка
docker compose run --rm ansible ansible-playbook playbooks/site.yml                  # вся сеть
docker compose run --rm ansible ansible-playbook playbooks/snmp_check.yml            # проверка SNMP, без изменений
```

`site.yml` применяет DNS, IP Services, SNMP, бэкап и VLAN. Прошивка (`firmware.yml`), перевод портов в VLAN (`vlan_ports.yml`) и Zabbix (`zabbix.yml`) запускаются отдельно.

## Своя сеть вместо двойника

1. Заполнить список роутеров `ansible/inventory/prod.csv` по образцу `ansible/inventory/registry.example.csv`.
2. Собрать из него инвентарь:
   ```bash
   docker compose run --rm ansible python tools/registry2inventory.py inventory/prod.csv -o inventory/prod/hosts.yml
   ```
3. Сначала проверить доступ, потом запускать на одной точке:
   ```bash
   docker compose run --rm ansible ansible-playbook -i inventory/prod playbooks/snmp_check.yml
   docker compose run --rm ansible ansible-playbook -i inventory/prod playbooks/site.yml --check --diff --limit <точка>
   ```

Пароли для своей сети лучше хранить в ansible-vault, а не в `.env`. Как это сделать и в каком порядке переводить сеть, описано в [MANUAL.md](MANUAL.md#перевод-на-сеть-заказчика).
