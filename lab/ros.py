"""Работа с RouterOS через API: подключение, команды v6/v7, начальная настройка узла."""
import time

import librouteros
from librouteros.exceptions import TrapError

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
                hello_interval="1s", dead_interval="4s")
    else:
        inst = next(i for i in api.path("routing", "ospf", "instance") if i["name"] == "default")
        run(api, "/routing/ospf/instance/set", **{".id": inst[".id"]}, router_id=node["loopback"])
        run(api, "/routing/ospf/network/add", network=f"{node['loopback']}/32", area="backbone")
        for i in node["ifaces"]:
            net = next(n for n in topo["nets"] if n["name"] == i["net"])
            run(api, "/routing/ospf/network/add", network=net["subnet"], area="backbone")
            run(api, "/routing/ospf/interface/add", interface=i["ether"], cost=str(i["cost"]),
                priority=str(i["priority"]), hello_interval="1s", dead_interval="4s",
                network_type="point-to-point" if i["type"] == "ptp" else "broadcast")
    if node["role"] == "core":
        try:
            run(api, "/tool/bandwidth-server/set", enabled="yes", authenticate="no")
        except TrapError:
            pass
    return "настроен"


def ospf_full(api):
    """router-id соседей OSPF в состоянии Full. Пара узлов однозначно задаёт канал между ними."""
    return {n.get("router-id") for n in api.path("routing", "ospf", "neighbor")
            if n.get("state", "").lower().startswith("full")}
