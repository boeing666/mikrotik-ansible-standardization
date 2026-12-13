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


def duration(text):
    """Длительность RouterOS в секундах: 1d2h3m4s, 3ms468us (v7) или 3ms (v6)."""
    if text in (None, ""):
        return None
    units = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6}
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|us|w|d|h|m|s)", str(text))
    return sum(float(v) * units[u] for v, u in parts) if parts else None


def resource(api):
    """Загрузка процессора, память, время работы и версия RouterOS."""
    r = run(api, "/system/resource/print")[0]
    return {"cpu": int(r.get("cpu-load", 0)), "mem_total": int(r.get("total-memory", 0)),
            "mem_free": int(r.get("free-memory", 0)), "hdd_total": int(r.get("total-hdd-space", 0)),
            "hdd_free": int(r.get("free-hdd-space", 0)), "uptime": duration(r.get("uptime")),
            "version": str(r.get("version", "")).split(" ")[0]}


def ping(api, dst, count=3):
    """Задержка (мс) и потери (%) до адреса: несколько пакетов с интервалом 0,2 с."""
    rows = [r for r in run(api, "/ping", address=dst, count=str(count), interval="0.2") if "sent" in r]
    if not rows:
        return None, 100
    last = rows[-1]
    rtt = duration(last.get("avg-rtt"))
    return (round(rtt * 1000, 2) if rtt is not None else None), int(last.get("packet-loss", 100))


def neighbors(api):
    """Соседи OSPF: router-id, порт, состояние (Full, 2-Way/TwoWay ...) и время соседства."""
    out = []
    for n in run(api, "/routing/ospf/neighbor/print"):
        state = str(n.get("state", ""))
        out.append({"rid": n.get("router-id"), "iface": n.get("interface"), "address": n.get("address"),
                    "state": "2-Way" if state.lower() in ("twoway", "2-way") else state,
                    "adjacency": duration(n.get("adjacency"))})
    return out


def ports(api):
    """Порты ether: связь, счётчики ошибок и потерь, число обрывов связи."""
    out = {}
    for i in run(api, "/interface/print"):
        if i.get("type") != "ether":
            continue
        out[i["name"]] = {"running": bool(i.get("running")), "disabled": bool(i.get("disabled")),
                          "errors": int(i.get("rx-error", 0)) + int(i.get("tx-error", 0)),
                          "drops": int(i.get("rx-drop", 0)) + int(i.get("tx-drop", 0)),
                          "link_downs": int(i.get("link-downs", 0))}
    return out


def audit(api, expect, point):
    """Проверка узла на соответствие эталону. {пункт: (True/False/None, пояснение)}.

    None - пункт к узлу не относится (VLAN и порты есть только на точках).
    """
    res = {}
    dns = str(run(api, "/ip/dns/print")[0].get("servers", ""))
    res["dns"] = (dns == expect["dns"], dns or "не заданы")

    open_svc = [s["name"] for s in run(api, "/ip/service/print")
                if not s.get("dynamic") and (s.get("available-from") or s.get("address") or "") != expect["services"]]
    res["services"] = (not open_svc, "без ограничения: " + ", ".join(open_svc) if open_svc else expect["services"])

    snmp = run(api, "/snmp/print")[0]
    comm = [c for c in run(api, "/snmp/community/print") if not c.get("disabled")]
    ok_comm = [c for c in comm if c.get("name") == expect["snmp_community"] and c.get("read-access")
               and not c.get("write-access") and str(c.get("addresses", "")).split("/")[0] == expect["snmp_server"]]
    snmp_ok = bool(snmp.get("enabled")) and bool(ok_comm) and str(snmp.get("trap-target", "")) == expect["snmp_server"]
    res["snmp"] = (snmp_ok, f"v2c, {expect['snmp_community']}, {expect['snmp_server']}" if snmp_ok
                   else "выключен" if not snmp.get("enabled") else "сообщество или адрес не по эталону")

    script = any(s.get("name") == "backup-daily" for s in run(api, "/system/script/print"))
    tasks = [s for s in run(api, "/system/scheduler/print") if s.get("name") == "backup-daily"]
    sched = [s for s in tasks if not s.get("disabled")]
    res["backup"] = (script and bool(sched), "ежедневно в " + str(sched[0].get("start-time")) if script and sched
                     else "нет скрипта" if not script else "задание в планировщике выключено" if tasks
                     else "нет задания в планировщике")

    upd = run(api, "/system/package/update/print")[0]
    channel = str(upd.get("channel", ""))
    res["firmware"] = (channel == expect["channel"], f"канал {channel}, {upd.get('installed-version', '')}")

    if not point:
        res["vlan"] = res["ports"] = (None, "только на точках")
        return res
    bridge = next((b for b in run(api, "/interface/bridge/print") if b.get("name") == expect["bridge"]), None)
    vlans = {int(v.get("vlan-id", 0)) for v in run(api, "/interface/vlan/print") if v.get("interface") == expect["bridge"]}
    missing = sorted(set(expect["vlans"]) - vlans)
    res["vlan"] = (bridge is not None and not missing,
                   "нет бриджа " + expect["bridge"] if bridge is None
                   else f"нет VLAN {', '.join(map(str, missing))}" if missing else f"{len(vlans)} VLAN на {expect['bridge']}")
    members = len(run(api, "/interface/bridge/port/print"))
    filtering = bool(bridge and bridge.get("vlan-filtering"))
    res["ports"] = (filtering and members > 0, f"портов в бридже: {members}, фильтрация VLAN "
                    + ("включена" if filtering else "выключена"))
    return res


def audit_host(args):
    """Проверка одного узла в отдельном процессе: (имя, пункты или None, ошибка или None)."""
    name, expect, point = args
    try:
        api = connect(name, timeout=3)
        try:
            return name, {k: [ok, text] for k, (ok, text) in audit(api, expect, point).items()}, None
        finally:
            api.close()
    except Exception as e:
        return name, None, f"нет связи ({type(e).__name__})"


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
