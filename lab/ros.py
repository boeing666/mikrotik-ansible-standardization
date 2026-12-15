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


def _rows(api, cmd):
    try:
        return run(api, cmd)
    except TrapError:
        return ()


def _flags(r, *pairs):
    """Строка вида «ключ=значение» только для заданных и непустых полей."""
    out = []
    for key, title in pairs:
        v = r.get(key)
        if v in (None, "", False):
            continue
        out.append(title if v is True else f"{title}={v}")
    return " ".join(out)


def config_snapshot(api, v7):
    """Ключевые разделы конфигурации в виде строк: по разнице двух снимков видно, что поменяли.

    Пароли и учётные данные почты не читаются.
    """
    import hashlib
    sec = {}
    sec["Имя узла"] = [str(_rows(api, "/system/identity/print")[0].get("name", ""))]
    sec["Пользователи"] = [f"{u.get('name')} группа={u.get('group')} вход с={u.get('address') or 'любого адреса'}"
                           + (" выключен" if u.get("disabled") else "") for u in _rows(api, "/user/print")]
    sec["IP Services"] = [f"{s.get('name')} порт={s.get('port')} доступ={s.get('available-from') or s.get('address') or 'всем'}"
                          + (" выключен" if s.get("disabled") else "")
                          for s in _rows(api, "/ip/service/print") if not s.get("dynamic")]
    dns = _rows(api, "/ip/dns/print")[0]
    sec["DNS"] = [f"серверы={dns.get('servers') or '-'}", f"запросы извне={'да' if dns.get('allow-remote-requests') else 'нет'}"]
    snmp = _rows(api, "/snmp/print")[0]
    sec["SNMP"] = [f"включён={'да' if snmp.get('enabled') else 'нет'} трапы={snmp.get('trap-target') or '-'}"] + [
        f"сообщество {c.get('name')} адреса={c.get('addresses')} " + ("чтение и запись" if c.get("write-access") else "чтение")
        + (" выключено" if c.get("disabled") else "") for c in _rows(api, "/snmp/community/print")]
    for path, title in (("/ip/firewall/filter/print", "Firewall: фильтр"), ("/ip/firewall/nat/print", "Firewall: NAT")):
        sec[title] = [f"{i + 1}. " + _flags(r, ("chain", "цепочка"), ("action", "действие"), ("protocol", "протокол"),
                                            ("src-address", "откуда"), ("dst-address", "куда"), ("dst-port", "порт"),
                                            ("in-interface", "вход"), ("comment", "комментарий"), ("disabled", "выключено"))
                      for i, r in enumerate(_rows(api, path)) if not r.get("dynamic")]
    sec["IP-адреса"] = [f"{a.get('address')} на {a.get('interface')}" + (" выключен" if a.get("disabled") else "")
                        for a in _rows(api, "/ip/address/print") if not a.get("dynamic")]
    sec["Статические маршруты"] = [f"{r.get('dst-address')} через {r.get('gateway')} дистанция={r.get('distance')}"
                                   + (" выключен" if r.get("disabled") else "")
                                   for r in _rows(api, "/ip/route/print") if r.get("static") or (not r.get("dynamic") and not r.get("connect") and not r.get("ospf"))]
    if v7:
        sec["OSPF"] = [_flags(t, ("interfaces", "порты"), ("area", "зона"), ("cost", "стоимость"), ("type", "тип"),
                              ("passive", "пассивный"), ("disabled", "выключен"))
                       for t in _rows(api, "/routing/ospf/interface-template/print")]
    else:
        sec["OSPF"] = ([f"сеть {n.get('network')} зона={n.get('area')}" for n in _rows(api, "/routing/ospf/network/print")]
                       + [_flags(i, ("interface", "порт"), ("cost", "стоимость"), ("network-type", "тип"), ("passive", "пассивный"))
                          for i in _rows(api, "/routing/ospf/interface/print") if not i.get("dynamic")])
    sec["Бридж и VLAN"] = ([f"бридж {b.get('name')} фильтрация VLAN={'да' if b.get('vlan-filtering') else 'нет'}"
                            for b in _rows(api, "/interface/bridge/print")]
                           + [f"VLAN {v.get('vlan-id')} {v.get('name')} на {v.get('interface')}" for v in _rows(api, "/interface/vlan/print")]
                           + [f"порт {p.get('interface')} в {p.get('bridge')} pvid={p.get('pvid')}" for p in _rows(api, "/interface/bridge/port/print")
                              if not p.get("dynamic")])
    sec["Порты"] = [f"{i.get('name')} выключен" for i in _rows(api, "/interface/print")
                    if i.get("type") == "ether" and i.get("disabled")] or ["все порты включены"]
    sec["Планировщик"] = [f"{s.get('name')} каждые {s.get('interval')} с {s.get('start-time')}" + (" выключено" if s.get("disabled") else "")
                          for s in _rows(api, "/system/scheduler/print")]
    sec["Скрипты"] = [f"{s.get('name')} (текст {hashlib.sha1(str(s.get('source', '')).encode()).hexdigest()[:8]})"
                      for s in _rows(api, "/system/script/print")]
    upd = _rows(api, "/system/package/update/print")[0]
    ntp = _rows(api, "/system/ntp/client/print")[0]
    sec["Обновления и время"] = [f"канал обновлений={upd.get('channel')}", f"версия={upd.get('installed-version')}",
                                 f"NTP={'включён' if ntp.get('enabled') else 'выключен'}"]
    return {k: sorted(v) for k, v in sec.items()}


def config_info(api):
    """Оперативные сведения для карточки: сеансы, история изменений на роутере, ошибки в журнале."""
    sessions = [{"name": s.get("name"), "via": s.get("via"), "address": s.get("address"), "when": s.get("when")}
                for s in _rows(api, "/user/active/print")]
    history = [{"action": h.get("action"), "by": h.get("by"), "time": h.get("time")}
               for h in _rows(api, "/system/history/print")][-8:]
    log = [{"time": r.get("time"), "topics": r.get("topics"), "message": r.get("message")}
           for r in _rows(api, "/log/print")
           if re.search(r"error|critical|warning", str(r.get("topics", ""))) and "account" not in str(r.get("topics", ""))][-10:]
    fails = sum(1 for r in _rows(api, "/log/print") if "login failure" in str(r.get("message", "")))
    clock = _rows(api, "/system/clock/print")[0]
    return {"sessions": sessions, "history": history, "log": log, "login_failures": fails,
            "clock": f"{clock.get('date')} {clock.get('time')}"}


def audit_host(args):
    """Проверка одного узла в отдельном процессе: эталон, снимок конфигурации и оперативные сведения.

    Возвращает (имя, пункты эталона или None, снимок или None, сведения или None, ошибка или None).
    """
    name, expect, point, v7 = args
    try:
        api = connect(name, timeout=3)
        try:
            checks = {k: [ok, text] for k, (ok, text) in audit(api, expect, point).items()}
            return name, checks, config_snapshot(api, v7), config_info(api), None
        finally:
            api.close()
    except Exception as e:
        return name, None, None, None, f"нет связи ({type(e).__name__})"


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
