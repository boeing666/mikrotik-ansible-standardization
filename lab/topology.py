"""Генератор топологии стенда: узлы, каналы, адреса, OSPF.

Сеть заказчика в упрощённом виде:
  - ЦОД: два ядра core-1 и core-2, связанных между собой;
  - 9 регионов: региональный узел hub-<регион> с каналами на оба ядра;
  - точки <регион>-NN: основной канал в сегмент своего региона (к своему hub),
    резервный канал в резервный сегмент, который обслуживает hub следующего региона.

Каждый канал - отдельная сеть Docker. Результат: build/topology.json (его читают
provision.py и server.py) и compose.yaml. Запуск: python lab/topology.py --points 2
"""
import argparse
import ipaddress
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGIONS = [("ekb", "Екатеринбург"), ("msk", "Москва"), ("spb", "Санкт-Петербург"),
           ("nsk", "Новосибирск"), ("kzn", "Казань"), ("nnv", "Нижний Новгород"),
           ("sam", "Самара"), ("prm", "Пермь"), ("chl", "Челябинск")]
# координаты городов (широта, долгота) для карты; ЦОД условно в Екатеринбурге
CITY = {"ekb": (56.84, 60.61), "msk": (55.76, 37.62), "spb": (59.94, 30.34), "nsk": (55.01, 82.94),
        "kzn": (55.80, 49.11), "nnv": (56.30, 43.94), "sam": (53.20, 50.10), "prm": (58.01, 56.25),
        "chl": (55.16, 61.44), "dc": (56.84, 60.61)}
# CHR 6.49.23 в QEMU теряет настройку после перезагрузки, 6.49.18 и 6.48.7 сохраняют
V7, V6 = "7.25.1", "6.49.18"
MODELS = {"hEX": 5, "RB4011": 10, "CCR2004": 12, "CCR2116": 16}   # число портов модели

# Сеть мониторинга (NOC): сервер Zabbix на 10.0.1.34, как в задании заказчика. Роутер ходит в неё
# с ether1 через NAT QEMU, Zabbix опрашивает роутер по адресу контейнера в этой сети (порт 161 проброшен).
NOC_PREFIX = "10.0.1"
ZABBIX_VERSION = "alpine-7.0.32"

# стоимость OSPF: основной путь точки через свой hub и core-1, резервные дороже
COST = {"core": 100, "up1": 10, "up2": 20, "primary": 10, "backup": 50}


def build(points_per_region):
    nodes, nets = [], []
    p2p = ipaddress.ip_network("10.0.0.0/16").subnets(new_prefix=30)

    def node(name, role, region, version, model, x_order=0):
        n = {"name": name, "role": role, "region": region, "version": version, "model": model,
             "loopback": f"10.255.{len(nodes) // 250}.{len(nodes) % 250 + 1}", "ifaces": [], "order": x_order}
        nodes.append(n)
        return n

    def attach(n, net, ip, cost, priority=1):
        n["ifaces"].append({"net": net["name"], "ether": f"ether{len(n['ifaces']) + 2}",
                            "dev": f"d{len(n['ifaces']) + 1}", "ip": ip, "cost": cost,
                            "priority": priority, "type": net["type"]})
        net["members"].append(n["name"])

    def link(kind, a, b, cost_a, cost_b=None):
        sub = next(p2p)
        h = list(sub.hosts())
        net = {"name": f"l-{a['name']}-{b['name']}", "kind": kind, "type": "ptp", "subnet": str(sub),
               "owner": b["name"], "members": []}
        nets.append(net)
        attach(a, net, f"{h[0]}/30", cost_a)
        attach(b, net, f"{h[1]}/30", cost_b or cost_a)

    core1 = node("core-1", "core", "dc", V7, "CCR2116")
    core2 = node("core-2", "core", "dc", V7, "CCR2116")
    link("core", core1, core2, COST["core"])
    hubs = []
    for r, (code, _) in enumerate(REGIONS):
        hub = node(f"hub-{code}", "hub", code, V7, "CCR2004", r)
        hubs.append(hub)
        # регионы поровну делят ядра: под программной эмуляцией одно ядро не тянет трафик всех точек
        main, spare = (core1, core2) if r % 2 == 0 else (core2, core1)
        link("up1", hub, main, COST["up1"])
        link("up2", hub, spare, COST["up2"])

    seq = 0
    for r, (code, _) in enumerate(REGIONS):
        prim = {"name": f"s-{code}-a", "kind": "primary", "type": "broadcast", "subnet": f"10.{100 + r}.0.0/24",
                "owner": hubs[r]["name"], "members": []}
        back = {"name": f"s-{code}-b", "kind": "backup", "type": "broadcast", "subnet": f"10.{150 + r}.0.0/24",
                "owner": hubs[(r + 1) % len(hubs)]["name"], "members": []}
        nets += [prim, back]
        attach(hubs[r], prim, f"10.{100 + r}.0.1/24", COST["primary"], priority=100)
        attach(hubs[(r + 1) % len(hubs)], back, f"10.{150 + r}.0.1/24", COST["backup"], priority=100)
        for i in range(1, points_per_region + 1):
            # каждая пятая точка ещё на RouterOS v6, модели чередуются как в реестре заказчика
            version = V6 if seq % 5 == 4 else V7
            model = "hEX" if version == V6 or seq % 3 else "RB4011"
            p = node(f"{code}-{i:02d}", "point", code, version, model, i)
            attach(p, prim, f"10.{100 + r}.0.{10 + i}/24", COST["primary"], priority=0)
            attach(p, back, f"10.{150 + r}.0.{10 + i}/24", COST["backup"], priority=0)
            seq += 1

    for k, n in enumerate(nodes):
        n["extra_nics"] = max(0, MODELS[n["model"]] - 1 - len(n["ifaces"]))
        n["noc_ip"] = f"{NOC_PREFIX}.{100 + k}"     # адрес в сети мониторинга, его опрашивает Zabbix
    for k, net in enumerate(nets):
        net["docker_subnet"] = f"198.18.{k}.0/24"
    # трафик точек делится на их число: суммарная нагрузка на ядра (эмуляция без KVM) не зависит от размера сети
    # "dc" - адрес сервисов ЦОД, его анонсируют оба ядра: при отказе core-1 маршрут уходит на core-2
    return {"regions": [{"code": c, "name": t, "lat": CITY[c][0], "lon": CITY[c][1]} for c, t in REGIONS],
            "dc_city": {"name": "Екатеринбург", "lat": CITY["dc"][0], "lon": CITY["dc"][1]},
            "nodes": nodes, "nets": nets,
            "dc": "10.255.255.1", "traffic_scale": min(1.0, 2 / points_per_region)}


def compose(topo):
    lines = ["# Сгенерировано lab/topology.py, правьте генератор, а не этот файл", "name: netstd", "",
             "x-chr: &chr", "  restart: unless-stopped", "  cap_add: [NET_ADMIN]", "  devices: [/dev/net/tun]",
             "  stop_grace_period: 60s",
             "", "services:"]
    for n in topo["nodes"]:
        smp = 2 if n["role"] == "core" else 1       # ядро обслуживает трафик всех точек
        lines += [f"  {n['name']}:", "    <<: *chr", f"    image: netstd/chr:{n['version']}",
                  f"    hostname: {n['name']}", f"    environment: {{EXTRA_NICS: {n['extra_nics']}, SMP: {smp}}}",
                  f"    volumes: [{n['name']}:/data]", "    networks:",
                  "      mgmt: {interface_name: eth0, gw_priority: 1}",
                  f"      noc: {{interface_name: noc0, ipv4_address: {n['noc_ip']}}}"]
        lines += [f"      {i['net']}: {{interface_name: {i['dev']}}}" for i in n["ifaces"]]
    pg = "{POSTGRES_USER: zabbix, POSTGRES_PASSWORD: zabbix, POSTGRES_DB: zabbix"
    lines += ["", "  # мониторинг: Zabbix 7.0 LTS, сервер на адресе из задания, веб http://localhost:8081 (Admin / zabbix)",
              "  zabbix-db:", "    image: postgres:16-alpine", "    restart: unless-stopped",
              f"    environment: {pg}}}", "    volumes: [zabbix-db:/var/lib/postgresql/data]",
              f"    networks: {{noc: {{ipv4_address: {NOC_PREFIX}.2}}}}", "",
              "  zabbix-server:", f"    image: zabbix/zabbix-server-pgsql:{ZABBIX_VERSION}", "    restart: unless-stopped",
              f"    environment: {pg}, DB_SERVER_HOST: zabbix-db, ZBX_ENABLE_SNMP_TRAPS: 'true'}}",
              "    # приёмник трапов живёт в сети этого контейнера и слушает стандартный порт 162 без root",
              "    sysctls: {net.ipv4.ip_unprivileged_port_start: 0}",
              "    volumes: [zabbix-traps:/var/lib/zabbix/snmptraps]", "    depends_on: [zabbix-db]",
              f"    networks: {{noc: {{ipv4_address: {NOC_PREFIX}.34}}}}", "",
              "  zabbix-traps:", f"    image: zabbix/zabbix-snmptraps:{ZABBIX_VERSION}", "    restart: unless-stopped",
              "    network_mode: service:zabbix-server", "    depends_on: [zabbix-server]",
              "    volumes: [zabbix-traps:/var/lib/zabbix/snmptraps, ./zabbix/snmptrapd.conf:/etc/snmp/snmptrapd.conf:ro]", "",
              "  zabbix-web:", f"    image: zabbix/zabbix-web-nginx-pgsql:{ZABBIX_VERSION}", "    restart: unless-stopped",
              f"    environment: {pg}, DB_SERVER_HOST: zabbix-db, ZBX_SERVER_HOST: zabbix-server, PHP_TZ: Asia/Yekaterinburg}}",
              "    ports: ['8081:8080']", "    depends_on: [zabbix-server]",
              f"    networks: {{noc: {{ipv4_address: {NOC_PREFIX}.3}}, mgmt: {{}}}}"]
    lines += ["", "  lab:", "    build: ./lab", "    image: netstd/lab", "    restart: unless-stopped",
              "    env_file: [{path: .env, required: false}]",
              "    ports: ['8080:8080']", "    volumes:", "      - ./build:/build:ro",
              "      - /var/run/docker.sock:/var/run/docker.sock", "    networks: [mgmt]", "",
              # плейбуки: docker compose run --rm ansible ansible-playbook playbooks/<имя>.yml
              "  ansible:", "    build: ./ansible", "    image: netstd/ansible", "    profiles: [tools]",
              "    env_file: [{path: ./ansible/.env, required: false}]",
              "    volumes: [./ansible:/ansible, ./build:/build:ro]", "    networks: [mgmt, noc]", "",
              # сеть управления внутри 10.0.0.0/8, как у заказчика: эталон разрешает IP Services только из 10/8
              "networks:", "  mgmt:", "    ipam: {config: [{subnet: 10.254.0.0/22}]}",
              # динамические адреса только из .16-.31: остальные заняты постоянными (Zabbix, роутеры)
              "  noc:", f"    ipam: {{config: [{{subnet: {NOC_PREFIX}.0/24, ip_range: {NOC_PREFIX}.16/28}}]}}"]
    lines += [f"  {net['name']}: {{ipam: {{config: [{{subnet: {net['docker_subnet']}}}]}}}}" for net in topo["nets"]]
    lines += ["", "volumes:", "  zabbix-db:", "  zabbix-traps:"] + [f"  {n['name']}:" for n in topo["nodes"]]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--points", type=int, default=2, help="точек на регион (полная сеть: 15)")
    args = ap.parse_args()
    topo = build(args.points)
    (ROOT / "build").mkdir(exist_ok=True)
    (ROOT / "build" / "topology.json").write_text(json.dumps(topo, ensure_ascii=False, indent=1), encoding="utf-8")
    (ROOT / "compose.yaml").write_text(compose(topo), encoding="utf-8", newline="\n")
    roles = {r: sum(n["role"] == r for n in topo["nodes"]) for r in ("core", "hub", "point")}
    print(f"узлов {len(topo['nodes'])} {roles}, сетей {len(topo['nets'])}")
