"""Начальная настройка всех узлов стенда (исходное состояние сети заказчика).

Запуск внутри сервиса lab: docker compose exec lab python provision.py
"""
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import ros

TOPO = json.load(open("/build/topology.json", encoding="utf-8"))


def one(node):
    t0 = time.time()
    try:
        result = ros.provision(node, TOPO)
        if node["role"] == "core":
            result += ", " + ros.dc_service(node, TOPO)
        if node["role"] == "point":
            result += ", " + ros.traffic(node, TOPO)
        return node["name"], result, round(time.time() - t0)
    except Exception as e:
        return node["name"], f"ОШИБКА {type(e).__name__}: {e}", round(time.time() - t0)


if __name__ == "__main__":
    only = set(sys.argv[1:])
    nodes = [n for n in TOPO["nodes"] if not only or n["name"] in only]
    with ThreadPoolExecutor(32) as ex:
        failed = 0
        for name, result, sec in ex.map(one, nodes):
            failed += result.startswith("ОШИБКА")
            print(f"{name:10} {result} ({sec} с)", flush=True)
    sys.exit(1 if failed else 0)
