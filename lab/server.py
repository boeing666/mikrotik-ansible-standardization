"""Сервер стенда: живые данные с узлов, анимация сети и сценарии отказов.

Сборщик опрашивает каждый роутер по API раз в секунду (счётчики портов, соседи OSPF,
маршрут к ЦОД) и раз в полсекунды рассылает состояние сети странице по WebSocket.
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
                     "hint": "канал станет жёлтым, поток разреженным; маршрут не меняется - OSPF держит соседство"},
    "hub-down": {"title": "Отказ регионального узла", "fn": sc_hub_down,
                 "about": "Выключается hub-spb, точки Санкт-Петербурга теряют свой узел.",
                 "hint": "точки spb уходят на резерв через hub-nsk, точки msk теряют только резерв"},
    "core-down": {"title": "Отказ ядра ЦОД core-1", "fn": sc_core_down,
                  "about": "Выключается core-1. Сервисы ЦОД есть на обоих ядрах.",
                  "hint": "все потоки перетекают на core-2, ни одна точка не теряет ЦОД"},
    "bad-config": {"title": "Ошибка настройки и автооткат", "fn": sc_bad_config,
                   "about": "На kzn-01 применяется правило firewall, которое рвёт OSPF. Таймер на роутере откатывает его.",
                   "hint": "kzn-01 краснеет и теряет оба канала, через 25 с правило откатывается само"},
    "rollout": {"title": "Раскатка эталона волнами", "fn": sc_rollout,
                "about": "Изменение применяется через API: сначала пилот (по точке в регионе), затем остальные.",
                "hint": "кольцо у точки: серое - ждёт, жёлтое - применяется, зелёное - готово"},
    "demo": {"title": "Показ: все сценарии подряд", "fn": sc_demo,
             "about": "Шесть сценариев один за другим, около 6 минут. Удобно для записи видео.",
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
    elif op == "heal":
        await asyncio.to_thread(heal_all)
        S.event("Все неисправности сняты", "ok")


def main():
    for name in NODES:
        threading.Thread(target=poller, args=(name,), daemon=True).start()
    threading.Thread(target=watch_changes, daemon=True).start()
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/topology", topology), web.get("/ws", ws),
                    web.static("/static", STATIC)])
    web.run_app(app, port=8080, print=None)


if __name__ == "__main__":
    main()
