#!/usr/bin/env python3
"""Реестр устройств (CSV) -> инвентарь Ansible (YAML).

Колонки реестра (разделитель ; или ,; первая строка - заголовок):
  name           имя узла в Ansible и Zabbix                          обязательно
  host           адрес управления, доступный с сервера Ansible        обязательно
  model          модель (hEX, RB4011, CCR2004...) - шаблон Zabbix
  role           point | hub | core, по умолчанию point
  region         код региона или ДЗО для групп region_<код>; пусто - dzo<октет>
  dzo            второй октет ДЗО (0..255)                            для point
  site           номер точки в ДЗО (0..31): сети 10.<dzo>.<8*site>.0/21 для point
  wave           номер волны работ; пусто - порядок точки в регионе (1, 2, ...)
  monitoring_ip  адрес для опроса Zabbix; пусто - host
  exclude_ports  порты точки, которые нельзя трогать (ether5 ether6), через пробел или запятую

Группы: core, hub, point, region_<код>, wave<N>, pilot (= wave1).

  python tools/registry2inventory.py inventory/prod.csv -o inventory/prod/hosts.yml
  python tools/registry2inventory.py --from-topology /build/topology.json -o inventory/lab.csv   # реестр стенда
"""
import argparse
import csv
import io
import ipaddress
import json
import re
import sys

import yaml

ROLES = ("core", "hub", "point")


def read_registry(path):
    text = open(path, encoding="utf-8-sig").read()          # Excel сохраняет CSV с BOM
    dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=";,")
    rows = list(csv.DictReader(io.StringIO(text), dialect=dialect))
    return [{k.strip().lower(): (v or "").strip() for k, v in r.items() if k} for r in rows]


def build(rows):
    errors, hosts = [], {}
    seen_host, seen_site = {}, {}
    for line, r in enumerate(rows, start=2):
        name, host = r.get("name", ""), r.get("host", "")
        if not name and not host:
            continue                                          # пустая строка
        where = f"строка {line} ({name or '?'})"
        if not name or not host:
            errors.append(f"{where}: нужны name и host")
            continue
        if name in hosts:
            errors.append(f"{where}: имя {name} уже есть")
        if host in seen_host:
            errors.append(f"{where}: адрес {host} уже у {seen_host[host]}")
        seen_host[host] = name
        role = r.get("role") or "point"
        if role not in ROLES:
            errors.append(f"{where}: role должна быть одной из {', '.join(ROLES)}")
        v = {"ansible_host": host, "ros_model": r.get("model", ""), "ros_role": role}
        if r.get("monitoring_ip"):
            v["monitoring_ip"] = r["monitoring_ip"]
        for ip in (host, r.get("monitoring_ip")):
            if ip and re.fullmatch(r"[\d.]+", ip):
                try:
                    ipaddress.IPv4Address(ip)
                except ValueError:
                    errors.append(f"{where}: неверный адрес {ip}")
        if r.get("exclude_ports"):
            v["vlan_exclude_host"] = [p for p in re.split(r"[\s,|]+", r["exclude_ports"]) if p]
        if role == "point":
            try:
                dzo, site = int(r.get("dzo", "")), int(r.get("site", ""))
            except ValueError:
                errors.append(f"{where}: для точки нужны числа dzo и site")
                continue
            if not 0 <= dzo <= 255 or not 0 <= site <= 31:
                errors.append(f"{where}: dzo 0..255, site 0..31")
            if (dzo, site) in seen_site:
                errors.append(f"{where}: ДЗО {dzo} точка {site} уже у {seen_site[dzo, site]}")
            seen_site[dzo, site] = name
            v.update(dzo_octet=dzo, site_index=site)
        if r.get("wave") and not r["wave"].isdigit():
            errors.append(f"{where}: wave - номер волны")
        v["ros_region"] = r.get("region") or (f"dzo{v['dzo_octet']}" if "dzo_octet" in v else "dc")
        hosts[name] = (v, r.get("wave", ""))
    if errors:
        sys.exit("Реестр с ошибками:\n  " + "\n  ".join(errors))

    groups = {g: {"hosts": {}} for g in ROLES}
    extra = {}
    for name, (v, _) in hosts.items():
        groups[v["ros_role"]]["hosts"][name] = v
        extra.setdefault(f"region_{v['ros_region']}", []).append(name)
    # волны: явный номер из реестра или порядок точки в своём регионе
    by_region = {}
    for name, (v, wave) in hosts.items():
        if v["ros_role"] == "point":
            by_region.setdefault(v["ros_region"], []).append((v["site_index"], name, wave))
    for pts in by_region.values():
        for k, (_, name, wave) in enumerate(sorted(pts), start=1):
            w = int(wave) if wave else k
            extra.setdefault(f"wave{w}", []).append(name)
            if w == 1:
                extra.setdefault("pilot", []).append(name)
    for g in sorted(extra, key=lambda g: (re.sub(r"\d+", "", g), int(re.sub(r"\D", "", g) or 0), g)):
        groups[g] = {"hosts": {h: None for h in extra[g]}}
    groups = {g: d for g, d in groups.items() if d["hosts"]}
    print(f"узлов {len(hosts)}: " + ", ".join(f"{g} {len(groups[g]['hosts'])}" for g in ROLES if g in groups),
          file=sys.stderr)
    return {"all": {"children": groups}}


def from_topology(path):
    """Реестр стенда: адрес управления - адрес роутера в сети мониторинга 10.0.1.0/24."""
    topo = json.load(open(path, encoding="utf-8"))
    regions = [r["code"] for r in topo["regions"]]
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\n")
    w.writerow(["name", "host", "model", "role", "region", "dzo", "site", "wave", "monitoring_ip", "exclude_ports"])
    for n in topo["nodes"]:
        point = n["role"] == "point"
        w.writerow([n["name"], n["noc_ip"], n["model"], n["role"], n["region"],
                    1 + regions.index(n["region"]) if point else "",
                    int(n["name"].rsplit("-", 1)[1]) - 1 if point else "", "", "",
                    " ".join(i["ether"] for i in n["ifaces"]) if point else ""])   # каналы стенда
    return out.getvalue()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("registry", nargs="?", help="CSV реестра устройств")
    ap.add_argument("-o", "--out", help="файл инвентаря (по умолчанию вывод на экран)")
    ap.add_argument("--from-topology", metavar="JSON", help="выгрузить реестр стенда из build/topology.json")
    a = ap.parse_args()
    if a.from_topology:
        text = from_topology(a.from_topology)
    elif a.registry:
        text = ("# Создано tools/registry2inventory.py из " + a.registry + ", правьте реестр, а не этот файл\n"
                + yaml.safe_dump(build(read_registry(a.registry)), allow_unicode=True, sort_keys=False))
    else:
        ap.error("нужен файл реестра или --from-topology")
    if a.out:
        open(a.out, "w", encoding="utf-8", newline="\n").write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
