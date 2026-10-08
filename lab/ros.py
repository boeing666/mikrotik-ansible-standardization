"""Работа с RouterOS через API: подключение, команды v6/v7, начальная настройка узла."""
import ipaddress
import re
import time

import librouteros
from librouteros.exceptions import TrapError
from librouteros.query import Key

USER, PASSWORD = "admin", ""   # заводская учётная запись CHR; пароль задаёт baseline проекта


def connect(host, timeout=5, wait=0):
    """Подключиться к узлу; wait > 0 - ждать загрузки роутера до wait секунд."""
    deadline = time.time() + wait
    while True:
        try:
            return librouteros.connect(host=host, username=USER, password=PASSWORD, timeout=timeout)
        except Exception:
            if time.time() >= deadline:
                raise
            time.sleep(3)


def run(api, cmd, **kw):
    """Выполнить команду API целиком (librouteros выполняет команды лениво)."""
    return tuple(api(cmd, **{k.replace("_", "-"): v for k, v in kw.items()}))


def is_v7(node):
    return node["version"].startswith("7")


def provision(node, topo):
    """Начальная настройка «существующей сети»: имя, loopback, адреса каналов, OSPF, сервер bandwidth-test.

    Это не baseline проекта, а исходное состояние сети заказчика до стандартизации.
    Повторный запуск ничего не меняет: узел с настроенным loopback пропускается.
    """
    api = connect(node["name"], wait=600)
    if any(a["address"] == f"{node['loopback']}/32" for a in api.path("ip", "address")):
        return "уже настроен"
    run(api, "/system/identity/set", name=node["name"])
    run(api, "/interface/bridge/add", name="loopback", protocol_mode="none")
    run(api, "/ip/address/add", address=f"{node['loopback']}/32", interface="loopback")
    for i in node["ifaces"]:
        run(api, "/ip/address/add", address=i["ip"], interface=i["ether"], comment=i["net"])
    if is_v7(node):
        run(api, "/routing/ospf/instance/add", name="backbone", router_id=node["loopback"])
        run(api, "/routing/ospf/area/add", name="area0", area_id="0.0.0.0", instance="backbone")
        run(api, "/routing/ospf/interface-template/add", area="area0", interfaces="loopback", passive="yes")
        for i in node["ifaces"]:
            run(api, "/routing/ospf/interface-template/add", area="area0", interfaces=i["ether"],
                cost=str(i["cost"]), priority=str(i["priority"]), type=i["type"],
                hello_interval="1s", dead_interval="6s")
    else:
        inst = next(i for i in api.path("routing", "ospf", "instance") if i["name"] == "default")
        run(api, "/routing/ospf/instance/set", **{".id": inst[".id"]}, router_id=node["loopback"])
        run(api, "/routing/ospf/network/add", network=f"{node['loopback']}/32", area="backbone")
        for i in node["ifaces"]:
            net = next(n for n in topo["nets"] if n["name"] == i["net"])
            run(api, "/routing/ospf/network/add", network=net["subnet"], area="backbone")
            run(api, "/routing/ospf/interface/add", interface=i["ether"], cost=str(i["cost"]),
                priority=str(i["priority"]), hello_interval="1s", dead_interval="6s",
                network_type="point-to-point" if i["type"] == "ptp" else "broadcast")
    return "настроен"


def dc_service(node, topo):
    """Адрес сервисов ЦОД на ядре (anycast, анонсируется в OSPF) и сервер bandwidth-test для трафика точек."""
    api = connect(node["name"], wait=600)
    if any(a["address"] == f"{topo['dc']}/32" for a in api.path("ip", "address")):
        return "ЦОД уже настроен"
    if not any(b["name"] == "dc" for b in api.path("interface", "bridge")):
        run(api, "/interface/bridge/add", name="dc", protocol_mode="none")
    # комментарии только латиницей: API RouterOS передаёт строки в ASCII
    run(api, "/ip/address/add", address=f"{topo['dc']}/32", interface="dc", comment="dc services")
    run(api, "/routing/ospf/interface-template/add", area="area0", interfaces="dc", passive="yes")
    try:
        run(api, "/tool/bandwidth-server/set", enabled="yes", authenticate="no")
    except TrapError:
        pass
    return "ЦОД настроен"


def traffic(node, topo, on=True):
    """Фоновый трафик точки в ЦОД: каждые 30 с bandwidth-test до адреса ЦОД (выгрузка и загрузка).

    Скорости рассчитаны на пробную лицензию p1 (license.py). С бесплатной лицензией порт
    ограничен 1 Мбит/с, и канал hub - ЦОД упрётся в лимит.

    Короткий цикл важен для сценариев: загрузка по сессии, открытой до обрыва канала, идёт
    на адрес основного канала и теряется, пока следующая сессия не откроется с резервного.
    """
    api = connect(node["name"], wait=600)
    for s in api.path("system", "scheduler"):
        if s["name"] == "lab-traffic":
            run(api, "/system/scheduler/remove", **{".id": s[".id"]})
    if not on:
        return "трафик выключен"
    h = sum(map(ord, node["name"]))
    up = int((160 + h % 5 * 80) * topo["traffic_scale"])      # кбит/с из офиса в ЦОД
    down = int((400 + h % 7 * 120) * topo["traffic_scale"])   # кбит/с из ЦОД в офис
    test = (f"/tool bandwidth-test address={topo['dc']} protocol=udp direction=both "
            f"local-tx-speed={up}k remote-tx-speed={down}k duration=29s")
    run(api, "/system/scheduler/add", name="lab-traffic", interval="30s", on_event=test)
    run(api, "/execute", script=test)          # не ждать первой минуты
    return f"трафик {up}/{down} кбит/с"


def ospf_full(api):
    """router-id соседей OSPF в состоянии Full. Пара узлов однозначно задаёт канал между ними."""
    rows = api.path("routing", "ospf", "neighbor").select(Key("router-id"), Key("state"))
    return {n.get("router-id") for n in rows if n.get("state", "").lower().startswith("full")}


def counters(api, names):
    """Счётчики байт портов: {ether: (rx, tx)}. Только нужные поля, чтобы опрос был дешёвым."""
    rows = api.path("interface").select(Key("name"), Key("rx-byte"), Key("tx-byte"))
    return {r["name"]: (int(r.get("rx-byte", 0)), int(r.get("tx-byte", 0))) for r in rows if r["name"] in names}


def route_iface(api, dst, ifaces):
    """Порт, через который сейчас идёт маршрут к dst (/32), или None.

    Порт находится по подсети шлюза: v6 при выборке отдельных полей не отдаёт gateway-status.
    """
    keys = (Key("dst-address"), Key("gateway"), Key("active"))
    for r in api.path("ip", "route").select(*keys).where(Key("dst-address") == f"{dst}/32"):
        if r.get("active", True) is False:
            continue
        m = re.search(r"\d+\.\d+\.\d+\.\d+", str(r.get("gateway", "")))
        if not m:
            continue
        gw = ipaddress.ip_address(m.group(0))
        for i in ifaces:
            if gw in ipaddress.ip_interface(i["ip"]).network:
                return i["ether"]
    return None
