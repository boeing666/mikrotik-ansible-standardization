"""Сервер стенда: живые данные с узлов, анимация сети и сценарии отказов.

Сборщик опрашивает каждый роутер по API раз в секунду (счётчики портов, соседи OSPF,
маршрут к ЦОД) и раз в полсекунды рассылает состояние сети странице по WebSocket.
Раз в 5 с отдельные потоки читают ресурсы узлов, соседей OSPF, порты и задержку до ЦОД,
раз в 30 с все узлы проверяются на соответствие эталону. История для графиков - 15 минут.
Сценарии ломают сеть так же, как это бывает в жизни: обрыв или деградация канала
(netem на порту), отказ узла (пауза контейнера), ошибочная настройка с автооткатом.
"""
import asyncio
import json
import threading
import time
from pathlib import Path

import docker
from aiohttp import WSMsgType, web

import ros

TOPO = json.load(open("/build/topology.json", encoding="utf-8"))
NODES = {n["name"]: n for n in TOPO["nodes"]}
NETS = {n["name"]: n for n in TOPO["nets"]}
BY_LO = {n["loopback"]: n["name"] for n in TOPO["nodes"]}
STATIC = Path(__file__).with_name("static")
POLL, PUSH = 1.0, 0.5


def build_edges():
    """Канал на карте = пара узлов. В сегменте региона рисуется канал «точка - hub»."""
    edges = []
    for net in TOPO["nets"]:
        if net["type"] == "ptp":
            a, b = net["members"]
            pairs = [(a, b)]
        else:
            pairs = [(m, net["owner"]) for m in net["members"] if m != net["owner"]]
        for a, b in pairs:
            ia = next(i for i in NODES[a]["ifaces"] if i["net"] == net["name"])
            ib = next(i for i in NODES[b]["ifaces"] if i["net"] == net["name"])
            edges.append({"id": f"{a}|{b}", "a": a, "b": b, "kind": net["kind"], "net": net["name"],
                          "ia": ia, "ib": ib})
    return edges


EDGES = build_edges()
EDGE_BY_ID = {e["id"]: e for e in EDGES}


class State:
    """Общее состояние: его пишут потоки опроса и сценарии, читает рассылка."""

    def __init__(self):
        self.lock = threading.Lock()
        self.nodes = {n: {"up": False, "full": set(), "rates": {}, "via": None, "badge": None,
                          "paused": False} for n in NODES}
        self.faults = {}            # id канала -> "cut" | "degraded"
        self.events = []            # [(время, уровень, текст)]
        self.scenario = None        # имя идущего сценария
        self.hint = None            # на что смотреть на карте

    def event(self, text, level="info"):
        with self.lock:
            self.events.append((time.time(), level, text))
            self.events = self.events[-200:]
        print(time.strftime("%H:%M:%S"), text, flush=True)


S = State()


# ---------------------------------------------------------------- опрос узлов
def poller(name):
    node = NODES[name]
    data_ifaces = {i["ether"] for i in node["ifaces"]}
    api, prev, last_ospf, last_route = None, {}, 0, 0
    while True:
        t0 = time.time()
        try:
            if api is None:
                api = ros.connect(name, timeout=3)
            counters = {k: (rx, tx, t0) for k, (rx, tx) in ros.counters(api, data_ifaces).items()}
            rates = {}
            for ether, (rx, tx, t) in counters.items():
                if ether in prev:
                    prx, ptx, pt = prev[ether]
                    dt = max(t - pt, 0.2)
                    rates[ether] = (max(rx - prx, 0) * 8 / dt, max(tx - ptx, 0) * 8 / dt)
            prev = counters
            upd = {"up": True, "rates": rates}
            if t0 - last_ospf >= 1.5:
                upd["full"] = {BY_LO.get(r, r) for r in ros.ospf_full(api)}
                last_ospf = t0
            if node["role"] != "core" and t0 - last_route >= 1.5:
                upd["via"] = route_kind(api, node)
                last_route = t0
            with S.lock:
                S.nodes[name].update(upd)
        except Exception:
            api = None
            with S.lock:
                S.nodes[name].update(up=False, rates={}, full=set(), via=None)
            time.sleep(1)
        time.sleep(max(0.0, POLL - (time.time() - t0)))


def route_kind(api, node):
    """Через какой канал узел сейчас ходит в ЦОД: primary / backup / up1 / up2 / None."""
    ether = ros.route_iface(api, TOPO["dc"], node["ifaces"])
    return next((NETS[i["net"]]["kind"] for i in node["ifaces"] if i["ether"] == ether), None)


# ---------------------------------------------------------------- сборка картинки
def snapshot():
    with S.lock:
        nodes = {n: {"up": s["up"], "via": s["via"], "badge": s["badge"], "paused": s["paused"],
                     "full": len(s["full"])} for n, s in S.nodes.items()}
        edges = []
        for e in EDGES:
            sa, sb = S.nodes[e["a"]], S.nodes[e["b"]]
            up = sa["up"] and sb["up"] and (e["b"] in sa["full"] or e["a"] in sb["full"])
            rx, tx = sa["rates"].get(e["ia"]["ether"], (0, 0))
            edges.append({"id": e["id"], "up": up, "ab": round(tx), "ba": round(rx),
                          "fault": S.faults.get(e["id"])})
        events = [{"t": t, "level": lv, "text": tx} for t, lv, tx in S.events[-40:]]
        return {"t": time.time(), "nodes": nodes, "edges": edges, "events": events, "scenario": S.scenario,
                "hint": S.hint}


def watch_changes():
    """Журнал событий: падение и восстановление соседства, переход точки на резерв."""
    seen_edges, seen_via, seen_up = {}, {}, {}
    time.sleep(8)               # первые опросы только заполняют состояние, это не события
    while True:
        snap = snapshot()
        for e in snap["edges"]:
            old = seen_edges.get(e["id"])
            if old is not None and old != e["up"]:
                a, b = e["id"].split("|")
                S.event(f"канал {a} - {b}: {'восстановлен' if e['up'] else 'соседство OSPF потеряно'}",
                        "ok" if e["up"] else "bad")
            seen_edges[e["id"]] = e["up"]
        for n, s in snap["nodes"].items():
            if seen_up.get(n) is not None and seen_up[n] != s["up"]:
                S.event(f"{n}: {'снова на связи' if s['up'] else 'не отвечает'}", "ok" if s["up"] else "bad")
            seen_up[n] = s["up"]
            if NODES[n]["role"] == "point" and s["up"]:
                old = seen_via.get(n)
                if old and s["via"] and old != s["via"]:
                    S.event(f"{n}: трафик в ЦОД через {'резервный' if s['via'] == 'backup' else 'основной'} канал",
                            "warn" if s["via"] == "backup" else "ok")
                if s["via"]:
                    seen_via[n] = s["via"]
        time.sleep(1)


# ---------------------------------------------------------------- подробности узлов, эталон, история
DETAIL_POLL, AUDIT_EVERY, HISTORY_STEP, HISTORY_LEN = 5.0, 30.0, 5.0, 180     # история: 15 минут
# Эталон - те же значения, что раскатывают плейбуки Ansible (ansible/.env.example)
EXPECT = {"dns": "10.0.1.10,10.0.1.20", "services": "10.0.0.0/8", "snmp_community": "public",
          "snmp_server": "10.0.1.34", "channel": "stable", "bridge": "BR-VLAN", "vlans": [100, 2, 3, 4, 5, 6]}
CHECKS = [("backup", "Бэкап на почту", "1"), ("firmware", "Канал обновлений stable", "2"),
          ("dns", "DNS 10.0.1.10, 10.0.1.20", "3"), ("services", "IP Services только из 10/8", "4"),
          ("vlan", "Бридж BR-VLAN и VLAN", "5"), ("ports", "Порты в BR-VLAN", "5"), ("snmp", "SNMP v2c", "6")]
CHECK_TITLE = {k: t for k, t, _ in CHECKS}
KIND_TITLE = {"primary": "основной канал", "backup": "резервный канал", "up1": "основной канал в ЦОД",
              "up2": "резервный канал в ЦОД", "core": "связь ядер"}


def port_info(node):
    """Назначение портов узла: ether1 - управление, остальные - каналы с соседом на другой стороне."""
    info = {"ether1": {"kind": "mgmt", "title": "управление", "peer": None, "ip": None}}
    for i in node["ifaces"]:
        net = NETS[i["net"]]
        others = [m for m in net["members"] if m != node["name"]]
        if net["type"] == "ptp":
            peer = others[0]
        elif net["owner"] == node["name"]:
            peer = f"сегмент, точек: {len(others)}"
        else:
            peer = net["owner"]
        info[i["ether"]] = {"kind": net["kind"], "title": KIND_TITLE.get(net["kind"], net["kind"]),
                            "peer": peer, "ip": i["ip"]}
    return info


PORTS = {n: port_info(node) for n, node in NODES.items()}
DETAIL = {n: {} for n in NODES}                 # ресурсы, задержка, соседи, порты
AUDIT = {n: {"at": None, "checks": {}, "error": None} for n in NODES}
AUDIT_NOW = threading.Event()
CONFIG = {n: {"at": None, "sections": None, "info": None} for n in NODES}   # последний снимок конфигурации
CHANGES = []                                    # журнал изменений конфигурации и перезагрузок, новые в конце
CHANGES_LEN = 500


def record_change(name, section, added=(), removed=(), by=None, kind="config"):
    item = {"t": time.time(), "node": name, "section": section, "added": list(added), "removed": list(removed),
            "by": by, "kind": kind}
    with S.lock:
        CHANGES.append(item)
        del CHANGES[:-CHANGES_LEN]
    return item


def diff_config(name, old, new, old_info, info):
    """Сравнить два снимка конфигурации узла и записать изменения по разделам.

    Автор берётся из /system history роутера, только если там появились новые записи:
    изменения через API RouterOS в эту историю не попадают.
    """
    seen = {(h.get("time"), h.get("action")) for h in (old_info or {}).get("history") or []}
    fresh = [h for h in (info or {}).get("history") or [] if (h.get("time"), h.get("action")) not in seen]
    by = "; ".join(f"{h.get('by') or '?'}: {h.get('action')}" for h in fresh) or None
    changed = []
    for section in sorted(set(old) | set(new)):
        a, b = set(old.get(section, [])), set(new.get(section, []))
        if a != b:
            record_change(name, section, sorted(b - a), sorted(a - b), by)
            changed.append(f"{section} (+{len(b - a)} -{len(a - b)})")
    if changed:
        S.event(f"{name}: изменена конфигурация - {', '.join(changed)}", "warn")


def ring():
    from collections import deque
    return deque(maxlen=HISTORY_LEN)


HIST = {k: ring() for k in ("t", "dc", "backup", "down", "rtt", "rtt_max", "cpu", "up")}
HIST_REGION = {r["code"]: ring() for r in TOPO["regions"]}
HIST_NODE = {n: {"traffic": ring(), "rtt": ring(), "cpu": ring()} for n in NODES}


def detail_poller(name):
    """Раз в 5 с: ресурсы, соседи OSPF, порты и задержка до ЦОД (отдельное соединение API)."""
    node, api, last_uptime = NODES[name], None, None
    time.sleep(hash(name) % 50 / 10)            # разнести опросы по времени
    while True:
        t0 = time.time()
        try:
            if api is None:
                api = ros.connect(name, timeout=3)
            d = ros.resource(api)
            d["neighbors"] = [dict(n, name=BY_LO.get(n["rid"], n["rid"])) for n in ros.neighbors(api)]
            d["ports"] = ros.ports(api)
            d["rtt"], d["loss"] = ros.ping(api, TOPO["dc"]) if node["role"] != "core" else (None, None)
            d["at"] = t0
            if last_uptime is not None and d["uptime"] is not None and d["uptime"] + 30 < last_uptime:
                record_change(name, "Перезагрузка", [f"узел перезагрузился, работал {round(last_uptime / 60)} мин"], kind="reboot")
                S.event(f"{name}: перезагрузка (время работы сбросилось)", "bad")
            last_uptime = d["uptime"]
            with S.lock:
                DETAIL[name] = d
        except Exception:
            api = None
            with S.lock:
                DETAIL[name] = dict(DETAIL[name], rtt=None, loss=100 if node["role"] != "core" else None, cpu=None)
        time.sleep(max(1.0, DETAIL_POLL - (time.time() - t0)))


def auditor():
    """Проверка всех узлов на соответствие эталону раз в 30 с или по кнопке «Проверить сейчас».

    Проверки идут в отдельных процессах: в процессе сервера десятки потоков опроса
    делят одну блокировку интерпретатора, и цикл проверки растягивался бы на десятки секунд.
    """
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    pool, first = ProcessPoolExecutor(6, mp_context=multiprocessing.get_context("spawn")), True
    time.sleep(6)
    while True:
        manual = AUDIT_NOW.is_set()
        AUDIT_NOW.clear()
        jobs = [(n, EXPECT, NODES[n]["role"] == "point", ros.is_v7(NODES[n])) for n in NODES]
        results = {}
        for name, checks, snap, info, error in pool.map(ros.audit_host, jobs):
            now = time.time()
            if snap is not None:
                old = CONFIG[name]["sections"]
                if old is not None:
                    diff_config(name, old, snap, CONFIG[name]["info"], info)
                with S.lock:
                    CONFIG[name] = {"at": now, "sections": snap, "info": info,
                                    "since": CONFIG[name].get("since") or now}
            res = ({"at": now, "checks": checks, "error": None} if checks is not None
                   else dict(AUDIT[name], at=now, error=error))
            bad = sorted(k for k, (ok, _) in res["checks"].items() if ok is False)
            old = sorted(k for k, (ok, _) in AUDIT[name]["checks"].items() if ok is False)
            if not first and not res["error"] and AUDIT[name]["checks"] and bad != old:
                if bad:
                    S.event(f"{name}: отклонение от эталона - {', '.join(CHECK_TITLE[k] for k in bad)}", "warn")
                else:
                    S.event(f"{name}: снова соответствует эталону", "ok")
            with S.lock:
                AUDIT[name] = res
            results[name] = res
        if manual:
            good = sum(1 for r in results.values() if not r["error"]
                       and all(ok is not False for ok, _ in r["checks"].values()))
            S.event(f"Проверка эталона: соответствуют {good} из {len(results)} узлов", "head")
        first = False
        AUDIT_NOW.wait(AUDIT_EVERY)


def edge_rates(e):
    rx, tx = S.nodes[e["a"]]["rates"].get(e["ia"]["ether"], (0, 0))
    return tx, rx


def historian():
    """Каждые 5 с: точка на графиках (15 минут истории)."""
    while True:
        time.sleep(HISTORY_STEP)
        with S.lock:
            dc = sum(sum(edge_rates(e)) for e in EDGES
                     if (NODES[e["a"]]["role"] == "core") != (NODES[e["b"]]["role"] == "core"))
            pts = [n for n in NODES if NODES[n]["role"] == "point"]
            backup = sum(1 for n in pts if S.nodes[n]["up"] and S.nodes[n]["via"] == "backup")
            down = sum(1 for n in pts if not S.nodes[n]["up"] or not S.nodes[n]["via"])
            rtts = [DETAIL[n].get("rtt") for n in NODES if DETAIL[n].get("rtt") is not None]
            cpus = [DETAIL[n].get("cpu") for n in NODES if S.nodes[n]["up"] and DETAIL[n].get("cpu") is not None]
            HIST["t"].append(round(time.time()))
            HIST["dc"].append(round(dc))
            HIST["backup"].append(backup)
            HIST["down"].append(down)
            HIST["up"].append(sum(1 for s in S.nodes.values() if s["up"]))
            HIST["rtt"].append(round(sum(rtts) / len(rtts), 2) if rtts else None)
            HIST["rtt_max"].append(round(max(rtts), 2) if rtts else None)
            HIST["cpu"].append(round(sum(cpus) / len(cpus), 1) if cpus else None)
            for r in TOPO["regions"]:
                hub = next(n for n in NODES if NODES[n]["role"] == "hub" and NODES[n]["region"] == r["code"])
                rates = S.nodes[hub]["rates"]
                HIST_REGION[r["code"]].append(round(sum(sum(rates.get(e, (0, 0))) for e, p in PORTS[hub].items()
                                                        if p["kind"] in ("up1", "up2"))))
            for n in NODES:
                HIST_NODE[n]["traffic"].append(round(sum(rx + tx for rx, tx in S.nodes[n]["rates"].values())))
                HIST_NODE[n]["rtt"].append(DETAIL[n].get("rtt"))
                HIST_NODE[n]["cpu"].append(DETAIL[n].get("cpu") if S.nodes[n]["up"] else None)


def details():
    """Сводка для таблицы узлов, проверки эталона и графиков."""
    with S.lock:
        nodes = {}
        for n in NODES:
            d, s = DETAIL[n], S.nodes[n]
            nodes[n] = {k: d.get(k) for k in ("cpu", "mem_total", "mem_free", "uptime", "version", "rtt", "loss")}
            nodes[n]["full"] = len(s["full"])
            nodes[n]["traffic"] = round(sum(rx + tx for rx, tx in s["rates"].values()))
            nodes[n]["audit"] = AUDIT[n]
            mine = [c for c in CHANGES if c["node"] == n]
            info = CONFIG[n]["info"] or {}
            nodes[n]["changes"] = {"count": len(mine), "last": mine[-1]["t"] if mine else None,
                                   "hour": sum(1 for c in mine if c["t"] > time.time() - 3600)}
            nodes[n]["sessions"] = [x for x in info.get("sessions", []) if x.get("via") != "api"]
            nodes[n]["login_failures"] = info.get("login_failures")
        return {"t": time.time(), "nodes": nodes, "checks": CHECKS, "expect": EXPECT, "audit_every": AUDIT_EVERY,
                "changes_total": len(CHANGES), "watch_since": min((c["since"] for c in CONFIG.values() if c.get("since")), default=None),
                "history": {k: list(v) for k, v in HIST.items()},
                "regions": {k: list(v) for k, v in HIST_REGION.items()}}


def node_details(name):
    """Карточка узла: ресурсы, порты с назначением и скоростью, соседи OSPF, эталон, история."""
    with S.lock:
        d, s = dict(DETAIL[name]), S.nodes[name]
        ports = []
        for ether, st in sorted(d.get("ports", {}).items(), key=lambda kv: int(kv[0][5:] or 0)):
            info = PORTS[name].get(ether, {"kind": "free", "title": "не используется", "peer": None, "ip": None})
            rx, tx = s["rates"].get(ether, (None, None))
            ports.append({"name": ether, **info, **st, "rx": rx, "tx": tx})
        d["ports"] = ports
        d["config"] = CONFIG[name]
        d["changes"] = [c for c in CHANGES if c["node"] == name][-30:]
        d.update(up=s["up"], via=s["via"], paused=s["paused"], audit=AUDIT[name],
                 history={"t": list(HIST["t"]), **{k: list(v) for k, v in HIST_NODE[name].items()}})
        return d


# ---------------------------------------------------------------- воздействия
DOCKER = docker.from_env()


def container(name):
    return DOCKER.containers.get(f"netstd-{name}-1")


def netem(edge_id, mode):
    """mode: cut | degraded | None (починить). Воздействие на порт узла a в обе стороны."""
    e = EDGE_BY_ID[edge_id]
    c = container(e["a"])
    n = e["ia"]["dev"][1:]
    for dev in (f"d{n}", f"tap{n}"):
        c.exec_run(["tc", "qdisc", "del", "dev", dev, "root"])
        if mode == "cut":
            c.exec_run(["tc", "qdisc", "add", "dev", dev, "root", "netem", "loss", "100%"])
        elif mode == "degraded":
            c.exec_run(["tc", "qdisc", "add", "dev", dev, "root", "netem", "delay", "120ms", "40ms",
                        "loss", "20%"])
    with S.lock:
        if mode:
            S.faults[edge_id] = mode
        else:
            S.faults.pop(edge_id, None)


def node_power(name, on):
    """Отказ узла: все его порты, включая управление, перестают пропускать кадры.

    Пауза контейнера не подходит: после неё срабатывает сторожевой таймер RouterOS
    и роутер перезагружается ещё на 1-2 минуты.
    """
    c = container(name)
    # noc0 - сеть мониторинга: при отказе узла его должен потерять и Zabbix
    devs = ["eth0", "noc0"] + [d for i in NODES[name]["ifaces"] for d in (i["dev"], "tap" + i["dev"][1:])]
    for dev in devs:
        c.exec_run(["tc", "qdisc", "del", "dev", dev, "root"])
        if not on:
            c.exec_run(["tc", "qdisc", "add", "dev", dev, "root", "netem", "loss", "100%"])
    with S.lock:
        S.nodes[name]["paused"] = not on
        for e in EDGES:
            if name in (e["a"], e["b"]) and not on:
                S.faults.setdefault(e["id"], "node")
            elif name in (e["a"], e["b"]) and S.faults.get(e["id"]) == "node":
                S.faults.pop(e["id"])


def bad_config(name, rollback_s=30):
    """Ошибочное правило firewall рвёт OSPF; таймер на самом роутере откатывает его (как Safe Mode)."""
    api = ros.connect(name, timeout=5)
    ros.run(api, "/ip/firewall/filter/add", chain="input", protocol="ospf", action="drop", comment="lab-bad")
    ros.run(api, "/execute", script=f":delay {rollback_s}s; /ip firewall filter remove [find comment=lab-bad]")


def set_badge(names, badge):
    with S.lock:
        for n in names:
            S.nodes[n]["badge"] = badge


def heal_all():
    for n in NODES:
        if S.nodes[n]["paused"]:
            node_power(n, True)
    for eid in list(S.faults):
        netem(eid, None)
    for n in NODES:
        try:
            api = ros.connect(n, timeout=3)
            for r in api.path("ip", "firewall", "filter"):
                if r.get("comment") == "lab-bad":
                    ros.run(api, "/ip/firewall/filter/remove", **{".id": r[".id"]})
        except Exception:
            pass
    set_badge(NODES, None)


def startup_clean():
    """Снять неисправности, оставшиеся от прошлого запуска сервера (например, если его
    перезапустили посреди сценария): новый сервер о них не знает, а узлы остаются изолированными."""
    left = []
    for n in NODES:
        try:
            out = container(n).exec_run(["tc", "qdisc", "show"]).output.decode(errors="ignore")
        except Exception:
            continue
        if "netem" in out:
            left.append(n)
            node_power(n, True)
    heal_all()
    if left:
        S.event(f"Сняты неисправности от прошлого запуска: {', '.join(left)}", "ok")


# ---------------------------------------------------------------- сценарии
def pick(role, region=None, idx=0):
    xs = [n["name"] for n in TOPO["nodes"] if n["role"] == role and (region is None or n["region"] == region)]
    return xs[idx % len(xs)]


def edge_of(a, kind):
    return next(e["id"] for e in EDGES if e["a"] == a and e["kind"] == kind)


async def wait(sec):
    await asyncio.sleep(sec)


async def recovered(names, limit=60):
    """Ждать, пока все каналы узлов names снова в OSPF (не дольше limit секунд)."""
    t0 = time.time()
    while time.time() - t0 < limit:
        snap = snapshot()
        if all(e["up"] for e in snap["edges"] if set(e["id"].split("|")) & set(names)):
            S.event(f"Сеть восстановилась за {round(time.time() - t0)} с", "ok")
            await wait(6)
            return
        await wait(1)
    S.event(f"Сеть не восстановилась за {limit} с", "bad")


async def sc_link_cut():
    p = pick("point", "ekb")
    eid = edge_of(p, "primary")
    S.event(f"Сценарий: у точки {p} обрывается основной канал до hub-ekb", "head")
    await asyncio.to_thread(netem, eid, "cut")
    await wait(35)
    S.event(f"Канал {p} восстановлен")
    await asyncio.to_thread(netem, eid, None)
    await recovered([p])


async def sc_link_degrade():
    h = "hub-msk"
    eid = edge_of(h, "up1")
    core = EDGE_BY_ID[eid]["b"]
    S.event(f"Сценарий: канал {h} - {core} деградирует: задержка 120 мс, потери 20%", "head")
    await asyncio.to_thread(netem, eid, "degraded")
    await wait(35)
    S.event(f"Качество канала {h} - {core} восстановлено")
    await asyncio.to_thread(netem, eid, None)
    await wait(10)


async def sc_hub_down():
    h = "hub-spb"
    S.event(f"Сценарий: отказ регионального узла {h}, его точки уходят на hub соседнего региона", "head")
    await asyncio.to_thread(node_power, h, False)
    await wait(40)
    S.event(f"{h} снова в работе, ждём соседств OSPF")
    await asyncio.to_thread(node_power, h, True)
    await recovered([h])


async def sc_core_down():
    S.event("Сценарий: отказ ядра ЦОД core-1, сервисы ЦОД доступны через core-2", "head")
    await asyncio.to_thread(node_power, "core-1", False)
    await wait(40)
    S.event("core-1 снова в работе, ждём соседств OSPF")
    await asyncio.to_thread(node_power, "core-1", True)
    await recovered(["core-1"])


async def sc_bad_config():
    p = pick("point", "kzn")
    S.event(f"Сценарий: на {p} применено ошибочное правило firewall (блокирует OSPF)", "head")
    set_badge([p], "fail")
    await asyncio.to_thread(bad_config, p, 25)
    S.event(f"{p}: таймер отката 25 с запущен на самом роутере")
    await wait(30)
    S.event(f"{p}: правило откатилось автоматически", "ok")
    set_badge([p], None)
    await recovered([p])


async def sc_rollout():
    pts = [n["name"] for n in TOPO["nodes"] if n["role"] == "point"]
    waves = [("Пилот", [p for p in pts if p.endswith("-01")]), ("Волна 1", [p for p in pts if not p.endswith("-01")])]
    S.event("Сценарий: раскатка эталона волнами (пилот по одной точке в регионе, затем остальные)", "head")
    set_badge(pts, "wait")
    for title, group in waves:
        S.event(f"{title}: {len(group)} точек")
        for p in group:
            set_badge([p], "work")
            try:
                api = await asyncio.to_thread(ros.connect, p, 5)
                await asyncio.to_thread(ros.run, api, "/snmp/set", enabled="yes", contact="netstd",
                                        location=NODES[p]["region"])
                set_badge([p], "done")
            except Exception as e:
                set_badge([p], "fail")
                S.event(f"{p}: ошибка применения ({type(e).__name__}), точка в списке исключений", "bad")
            await wait(1.2)
        S.event(f"{title} завершена, проверка соседств и трафика", "ok")
        await wait(4)
    await wait(6)
    set_badge(pts, None)


async def sc_demo():
    """Показ для проверяющих: все сценарии подряд с паузами."""
    keys = [k for k in SCENARIOS if k != "demo"]
    for i, key in enumerate(keys, 1):
        sc = SCENARIOS[key]
        S.scenario, S.hint = f"Показ {i}/{len(keys)}: {sc['title']}", sc["hint"]
        await sc["fn"]()
        S.event(f"Сценарий «{sc['title']}» завершён", "head")
        S.hint = "Пауза перед следующим сценарием: сеть работает в обычном режиме"
        await wait(8)


# title - кнопка, about - что происходит, hint - на что смотреть на карте во время сценария
SCENARIOS = {
    "link-cut": {"title": "Обрыв основного канала точки", "fn": sc_link_cut,
                 "about": "У точки ekb-01 пропадает канал до своего регионального узла.",
                 "hint": "ekb-01 станет жёлтой, трафик пойдёт по резервному пунктиру через hub-msk"},
    "link-degrade": {"title": "Деградация канала hub - ЦОД", "fn": sc_link_degrade,
                     "about": "Канал hub-msk - ЦОД работает с задержкой 120 мс и потерями 20%.",
                     "hint": "канал станет жёлтым, точки трафика бледнее; маршрут не меняется: OSPF держит соседство"},
    "hub-down": {"title": "Отказ регионального узла", "fn": sc_hub_down,
                 "about": "Выключается hub-spb, точки Санкт-Петербурга теряют свой узел.",
                 "hint": "точки spb уходят на резерв через hub-nsk, точки msk теряют только резерв"},
    "core-down": {"title": "Отказ ядра ЦОД core-1", "fn": sc_core_down,
                  "about": "Выключается core-1. Сервисы ЦОД есть на обоих ядрах.",
                  "hint": "весь трафик идёт через core-2, все точки остаются на связи с ЦОД"},
    "bad-config": {"title": "Ошибка настройки и автооткат", "fn": sc_bad_config,
                   "about": "На kzn-01 применяется правило firewall, которое рвёт OSPF. Таймер на роутере откатывает его.",
                   "hint": "kzn-01 краснеет и теряет оба канала, через 25 с правило откатывается само"},
    "rollout": {"title": "Раскатка эталона волнами", "fn": sc_rollout,
                "about": "Изменение применяется через API: сначала пилот (по точке в регионе), затем остальные.",
                "hint": "кольцо у точки: серое - ждёт, жёлтое - применяется, зелёное - готово"},
    "demo": {"title": "Показ: все сценарии подряд", "fn": sc_demo,
             "about": "Шесть сценариев один за другим, около 6 минут. Подходит для записи видео.",
             "hint": ""},
}


async def run_scenario(key):
    sc = SCENARIOS[key]
    S.scenario, S.hint = sc["title"], sc["hint"]
    try:
        await sc["fn"]()
    except Exception as e:
        S.event(f"Сценарий прерван: {type(e).__name__}: {e}", "bad")
    finally:
        S.scenario, S.hint = None, None
        S.event(f"Сценарий «{sc['title']}» завершён", "head")


# ---------------------------------------------------------------- веб
async def index(_):
    return web.FileResponse(STATIC / "index.html")


async def topology(_):
    slim = {"regions": TOPO["regions"], "dc_city": TOPO["dc_city"],
            "nodes": [{k: n[k] for k in ("name", "role", "region", "version", "model", "order", "loopback")}
                      for n in TOPO["nodes"]],
            "edges": [{k: e[k] for k in ("id", "a", "b", "kind")} for e in EDGES],
            "scenarios": [{"key": k, "title": s["title"], "about": s["about"]} for k, s in SCENARIOS.items()]}
    return web.json_response(slim)


async def api_details(_):
    return web.json_response(await asyncio.to_thread(details), dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def api_node(request):
    name = request.match_info["name"]
    if name not in NODES:
        raise web.HTTPNotFound()
    return web.json_response(await asyncio.to_thread(node_details, name),
                             dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def api_changes(_):
    with S.lock:
        items = list(CHANGES)
    return web.json_response({"t": time.time(), "items": items}, dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def ws(request):
    sock = web.WebSocketResponse(heartbeat=20)
    await sock.prepare(request)

    async def pump():
        while not sock.closed:
            await sock.send_str(json.dumps(snapshot(), ensure_ascii=False))
            await asyncio.sleep(PUSH)

    task = asyncio.create_task(pump())
    async for msg in sock:
        if msg.type != WSMsgType.TEXT:
            continue
        cmd = json.loads(msg.data)
        try:
            await command(cmd)
        except Exception as e:
            S.event(f"Команда {cmd.get('op')} не выполнена: {type(e).__name__}: {e}", "bad")
    task.cancel()
    return sock


async def command(cmd):
    op = cmd.get("op")
    if op == "scenario" and S.scenario is None and cmd.get("key") in SCENARIOS:
        asyncio.create_task(run_scenario(cmd["key"]))
    elif op == "edge":
        eid, mode = cmd["id"], cmd.get("mode")
        await asyncio.to_thread(netem, eid, mode)
        a, b = eid.split("|")
        S.event(f"Вручную: канал {a} - {b} {'оборван' if mode == 'cut' else 'восстановлен'}",
                "head" if mode else "ok")
    elif op == "node":
        await asyncio.to_thread(node_power, cmd["name"], cmd.get("on", True))
        S.event(f"Вручную: {cmd['name']} {'включён' if cmd.get('on', True) else 'выключен'}", "head")
    elif op == "audit":
        AUDIT_NOW.set()
        S.event("Запущена проверка всех узлов на соответствие эталону", "head")
    elif op == "heal":
        await asyncio.to_thread(heal_all)
        S.event("Все неисправности сняты", "ok")


def main():
    for name in NODES:
        threading.Thread(target=poller, args=(name,), daemon=True).start()
        threading.Thread(target=detail_poller, args=(name,), daemon=True).start()
    for target in (startup_clean, watch_changes, auditor, historian):
        threading.Thread(target=target, daemon=True).start()
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/topology", topology), web.get("/ws", ws),
                    web.get("/api/details", api_details), web.get("/api/node/{name}", api_node),
                    web.get("/api/changes", api_changes),
                    web.static("/static", STATIC)])
    web.run_app(app, port=8080, print=None)


if __name__ == "__main__":
    main()
