# Стандартизация сетевых устройств MikroTik

**MikroTik RouterOS · Ansible · Zabbix · Docker**

Плейбуки Ansible приводят маршрутизаторы MikroTik к единой эталонной настройке: бэкап на почту, обновление прошивки, DNS, доступ к IP Services, бридж и VLAN, SNMP. Плейбуки проверены на цифровом двойнике сети. В двойнике 29 маршрутизаторов MikroTik CHR на RouterOS 6 и 7, все в Docker, к ним подключены Zabbix и веб-панель мониторинга.

![Панель мониторинга: карта сети](assets/screenshots/map.png)

## Состав

| Компонент | Назначение |
|---|---|
| `ansible/` | 11 плейбуков по пунктам задачи, инвентарь двойника и конвертер реестра устройств для рабочей сети |
| `chr/` | Образ MikroTik CHR (RouterOS 6.49 и 7.25) на QEMU для Docker |
| `lab/` | Генератор топологии, начальная настройка роутеров, сервер и страница панели мониторинга |
| `zabbix/` | Приём SNMP-трапов для Zabbix 7.0 |

## Архитектура

```mermaid
flowchart LR
    A["Ansible<br/>сервер управления"] -- "API RouterOS" --> C1
    A -- "API RouterOS" --> C2
    subgraph DC["ЦОД"]
        C1["core-1"]
        C2["core-2"]
    end
    C1 --- H["9 региональных узлов<br/>hub-регион"]
    C2 --- H
    H -- "основной канал" --- P["точки<br/>регион-NN"]
    H -. "резервный канал" .- P
    Z["Zabbix<br/>10.0.1.34"] -- "SNMP v2c" --> H
    Z -- "SNMP v2c" --> P
    L["Панель<br/>мониторинга"] -- "API RouterOS" --> H
```

Маршрутизация OSPF. У каждой точки основной канал к своему региональному узлу и резервный к соседнему. Адрес сервисов ЦОД есть на обоих ядрах.

## Настройка

1. Скопировать `ansible/.env.example` в `ansible/.env` и заполнить:
   - `ROS_USER`, `ROS_PASSWORD` - учётная запись на роутерах;
   - `SMTP_SERVER`, `SMTP_USER`, `SMTP_PASSWORD`, `BACKUP_EMAIL_TO` - отправка бэкапов;
   - `ZABBIX_URL` и `ZABBIX_TOKEN` (или `ZABBIX_USER` и `ZABBIX_PASSWORD`) - регистрация роутеров в Zabbix.

   DNS, VLAN, SNMP и канал прошивки уже заданы по решениям заказчика.
2. По желанию: скопировать `.env.example` в `.env` в корне и указать `MT_ACCOUNT` и `MT_PASSWORD` от mikrotik.com. Это пробная лицензия CHR на 60 дней, без неё порт роутера ограничен 1 Мбит/с.

Файлы `.env` в git не попадают.

## Запуск

Требуется Docker Desktop и 16 ГБ памяти (29 роутеров занимают около 8 ГБ).

```bash
docker build -t netstd/chr:7.25.1 --build-arg CHR_VERSION=7.25.1 chr
docker build -t netstd/chr:6.49.18 --build-arg CHR_VERSION=6.49.18 chr
docker compose up -d --build
docker compose exec lab python provision.py
```

| Сервис | Адрес |
|---|---|
| Панель мониторинга | http://localhost:8080 |
| Zabbix | http://localhost:8081 (Admin / zabbix) |

Плейбуки:

```bash
docker compose run --rm ansible ansible-playbook playbooks/site.yml --limit ekb-01   # одна точка
docker compose run --rm ansible ansible-playbook playbooks/site.yml                  # вся сеть
docker compose run --rm ansible ansible-playbook playbooks/snmp_check.yml            # проверка SNMP без изменений
```

## Плейбуки

| Пункт задачи | Плейбук |
|---|---|
| 1. Ежедневный бэкап на почту | `backup.yml` |
| 2. Обновление RouterOS и RouterBOARD | `firmware.yml` |
| 3. DNS 10.0.1.10 и 10.0.1.20 | `dns.yml` |
| 4. IP Services только из 10.0.0.0/8 | `services.yml` |
| 5. Бридж BR-VLAN, VLAN и порты | `vlans.yml`, `vlan_ports.yml` |
| 6. SNMP v2c, сервер 10.0.1.34 | `snmp_enable.yml`, `snmp_check.yml` |
| Регистрация в Zabbix | `zabbix.yml` |
| Шифрование API (api-ssl) | `api_ssl.yml` |
| Эталон целиком (пункты 1, 3-6) | `site.yml` |

## Рабочая сеть

1. Заполнить список роутеров `ansible/inventory/prod.csv` по образцу `ansible/inventory/registry.example.csv`.
2. Собрать инвентарь:
   ```bash
   docker compose run --rm ansible python tools/registry2inventory.py inventory/prod.csv -o inventory/prod/hosts.yml
   ```
3. Проверить доступ и запустить на одной точке в режиме проверки:
   ```bash
   docker compose run --rm ansible ansible-playbook -i inventory/prod playbooks/snmp_check.yml
   docker compose run --rm ansible ansible-playbook -i inventory/prod playbooks/site.yml --check --diff --limit <точка>
   ```

Пароли для рабочей сети хранятся в ansible-vault. Порядок перевода описан в [MANUAL.md](MANUAL.md#перевод-на-сеть-заказчика).

## Панель мониторинга

Данные на панель приходят с роутеров по API RouterOS раз в секунду.

| | |
|---|---|
| ![Таблица узлов](assets/screenshots/nodes.png) | ![Карточка узла](assets/screenshots/card.png) |
| Таблица узлов: состояние, канал в ЦОД, задержка, ресурсы, соответствие эталону | Карточка узла: ресурсы, графики за 15 минут, порты, соседи OSPF |
| ![Сценарий отказа](assets/screenshots/scenario.png) | ![Соответствие эталону](assets/screenshots/audit.png) |
| Отказ регионального узла: точки переходят на резервные каналы | Проверка эталона по пунктам задачи каждые 30 с. На снимке отправка бэкапов выключена, поэтому пункт 1 отмечен как отклонение |

## Документация

Подробное описание архитектуры, панели, плейбуков, перевода на рабочую сеть и результатов испытаний: [MANUAL.md](MANUAL.md).
