#!/usr/bin/env python3
"""Динамический инвентарь стенда из build/topology.json.

Группы:
  core, hub, point - роли узлов;
  ros6, ros7       - ветка RouterOS;
  pilot            - пилотная волна: первая точка каждого региона;
  region_<код>     - узлы региона.
На реальной сети вместо этого скрипта будет инвентарь из реестра устройств заказчика.
"""
import json
import os
import sys

TOPOLOGY = os.environ.get("TOPOLOGY", "/build/topology.json")
# второй октет сети площадки (10.<site>.0.0/21): на стенде 0, 100-158 (каналы), 254 (управление)
# и 255 (loopback) заняты
SITE_OCTETS = [o for o in range(1, 254) if not 100 <= o <= 158]


def inventory():
    topo = json.load(open(TOPOLOGY, encoding="utf-8"))
    groups = {"all": {"children": ["core", "hub", "point"]}}
    hostvars = {}

    def add(group, host):
        groups.setdefault(group, {"hosts": []})["hosts"].append(host)

    points = [n for n in topo["nodes"] if n["role"] == "point"]
    for n in topo["nodes"]:
        name = n["name"]
        add(n["role"], name)
        add("ros7" if n["version"].startswith("7") else "ros6", name)
        add(f"region_{n['region']}", name)
        hostvars[name] = {"ansible_host": name, "ros_model": n["model"], "ros_region": n["region"],
                          "ros_role": n["role"], "monitoring_ip": n.get("noc_ip", name)}
        if n["role"] == "point":
            hostvars[name]["site_octet"] = SITE_OCTETS[points.index(n)]
            if name.endswith("-01"):
                add("pilot", name)
    groups["_meta"] = {"hostvars": hostvars}
    return groups


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--host":
        print("{}")
    else:
        print(json.dumps(inventory(), ensure_ascii=False, indent=1))
