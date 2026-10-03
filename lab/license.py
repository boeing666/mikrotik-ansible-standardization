"""Пробная лицензия CHR (60 дней) на всех узлах стенда: снимает ограничение 1 Мбит/с на порт.

Учётная запись mikrotik.com берётся из переменных MT_ACCOUNT и MT_PASSWORD (файл .env в корне,
в git не попадает). Запуск: docker compose exec lab python license.py [p1|p10|p-unlimited]
У каждого роутера свой system-id, поэтому после `docker compose down -v` лицензию нужно запросить заново.
"""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import ros

TOPO = json.load(open("/build/topology.json", encoding="utf-8"))
LEVEL = sys.argv[1] if len(sys.argv) > 1 else "p1"
ACCOUNT, PASSWORD = os.environ.get("MT_ACCOUNT", ""), os.environ.get("MT_PASSWORD", "")


def one(node):
    try:
        api = ros.connect(node["name"], timeout=60)
        lic = list(api.path("system", "license"))[0]
        if lic.get("level") not in (None, "free"):
            return node["name"], f"уже {lic['level']}"
        ros.run(api, "/system/license/renew", account=ACCOUNT, password=PASSWORD, level=LEVEL)
        lic = list(api.path("system", "license"))[0]
        return node["name"], f"{lic.get('level')}, до {lic.get('deadline-at') or lic.get('limited-upgrades') or '?'}"
    except Exception as e:
        return node["name"], f"ОШИБКА {type(e).__name__}: {e}"


if __name__ == "__main__":
    if not ACCOUNT or not PASSWORD:
        sys.exit("Заполните MT_ACCOUNT и MT_PASSWORD в файле .env и перезапустите: docker compose up -d lab")
    with ThreadPoolExecutor(8) as ex:
        for name, result in ex.map(one, TOPO["nodes"]):
            print(f"{name:10} {result}", flush=True)
