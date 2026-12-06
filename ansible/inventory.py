#!/usr/bin/env python3
"""Динамический инвентарь стенда из build/topology.json.

Группы:
  core, hub, point - роли узлов;
  ros6, ros7       - ветка RouterOS;
  pilot            - пилотная волна: первая точка каждого региона (то же, что wave1);
  wave<K>          - K-я точка каждого региона: работы идут по одной точке, параллельно в нескольких регионах;
  region_<код>     - узлы региона.
Регион стенда играет роль ДЗО заказчика: второй октет адресов VLAN (10.<ДЗО>.<блок точки>.0/21).
На реальной сети вместо этого скрипта будет инвентарь из реестра устройств заказчика.
"""
import json
import os
import sys

TOPOLOGY = os.environ.get("TOPOLOGY", "/build/topology.json")
# второй октет ДЗО: на стенде регионы получают 1..9 (0, 100-158, 254 и 255 заняты каналами стенда)
DZO_OCTET_BASE = 1


def inventory():
    topo = json.load(open(TOPOLOGY, encoding="utf-8"))
    groups = {"all": {"children": ["core", "hub", "point"]}}
    hostvars = {}

    def add(group, host):
        groups.setdefault(group, {"hosts": []})["hosts"].append(host)

    regions = [r["code"] for r in topo["regions"]]
    for n in topo["nodes"]:
        name = n["name"]
        add(n["role"], name)
        add("ros7" if n["version"].startswith("7") else "ros6", name)
        add(f"region_{n['region']}", name)
        hostvars[name] = {"ansible_host": name, "ros_model": n["model"], "ros_region": n["region"],
                          "ros_role": n["role"], "monitoring_ip": n.get("noc_ip", name)}
        if n["role"] == "point":
            k = int(name.rsplit("-", 1)[1])               # номер точки в регионе: ekb-01 -> 1
            hostvars[name].update(dzo_octet=DZO_OCTET_BASE + regions.index(n["region"]), site_index=k - 1,
                                  vlan_exclude_host=[i["ether"] for i in n["ifaces"]])   # каналы стенда в бридж не идут
            add(f"wave{k}", name)
            if k == 1:
                add("pilot", name)
    groups["_meta"] = {"hostvars": hostvars}
    return groups


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--host":
        print("{}")
    else:
        print(json.dumps(inventory(), ensure_ascii=False, indent=1))
