import copy
import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import paho.mqtt.client as mqtt_client
import requests

# ---------- настройки ----------
DEBUG = True                      # True: данные из ef.json + симуляция команд
DEBUG_FILE = Path("ef.json")

SUBNET_PREFIX = "10.71.0."        # у стенда меняются только последние цифры
stand_ip = "10.71.0.93"
stand_port = 8004

BROKER = "91.229.10.143"
BROKER_PORT = 9001                # если это WebSocket-порт: transport="websockets" в Client(...)
USERNAME = "daniil"
PASSWORD = "мой_пароль"

TOPIC_DATA   = "energo/data"           # полный снимок дерева (retained)
TOPIC_TOTAL  = "energo/total"          # суммы и общие флаги (retained)
TOPIC_STATUS = "energo/bridge/status"  # online/offline моста (retained)
TOPIC_CMD    = "energo/cmd"            # команды от сайта
TOPIC_RESULT = "energo/cmd/result"     # результат выполнения команды

POLL_INTERVAL = 5

# ---------- общее состояние ----------
lock = threading.Lock()
poll_now = threading.Event()      # просыпаться раньше срока после команды
known_ids = set()                 # ID, которые есть в последнем снимке
sim_raw = None                    # состояние симуляции (только DEBUG)
last_sent = {"data": None, "total": None}


# ---------- разбор дерева ----------
def children_of(node):
    ch = node.get("Childs")
    if isinstance(ch, dict):
        return [ch]               # один дочерний узел словарём
    if isinstance(ch, list):
        return [c for c in ch if c is not None]
    return []


def walk(node, parent_id, out):
    """Собирает ВСЕ узлы дерева в плоский список."""
    if node is None:
        return
    if isinstance(node, list):
        for n in node:
            walk(n, parent_id, out)
        return
    if not isinstance(node, dict):
        return

    kids = children_of(node)
    out.append({
        "ID": node.get("ID"),
        "ParentID": parent_id,
        "ObjectType": node.get("ObjectType"),
        "IsON": node.get("IsON"),
        "Power": node.get("Power"),
        "GeneratedPower": node.get("GeneratedPower"),
        "RequiredPower": node.get("RequiredPower"),
        "Leaf": not kids,
    })
    for k in kids:
        walk(k, node.get("ID"), out)


def build_snapshot(raw):
    root = raw.get("RootNode") or {}
    stations, lines = [], []
    walk(root.get("Stations"), None, stations)
    walk(root.get("Lines"), None, lines)

    total = {
        "generated": root.get("GeneratedPower"),   # сколько отдаёт стенд
        "required": root.get("RequiredPower"),     # сколько потребляет
        "ElementsOK": raw.get("ElementsOK"),
        "TreeOK": raw.get("TreeOK"),
        "Lamp1val": raw.get("Lamp1val"),
        "Lamp2val": raw.get("Lamp2val"),
        "Windval": raw.get("Windval"),
    }
    data = {"Stations": stations, "Lines": lines}
    ids = {str(e["ID"]) for e in stations + lines if e["ID"] is not None}
    return data, total, ids


# ---------- поиск IP стенда ----------
def probe(ip):
    """Стенд ли это? Узнаём по ответу: JSON с ключом RootNode."""
    try:
        r = requests.get(f"http://{ip}:{stand_port}", timeout=0.7)
        r.raise_for_status()
        return ip if "RootNode" in json.loads(r.content) else None
    except Exception:
        return None


def find_stand_ip():
    print("Ищу стенд в сети...")
    with ThreadPoolExecutor(64) as ex:
        for found in ex.map(probe, (f"{SUBNET_PREFIX}{i}" for i in range(1, 255))):
            if found:
                print(f"Стенд найден: {found}")
                return found
    return None


# ---------- источник данных ----------
def get_data():
    global stand_ip, sim_raw
    if DEBUG:
        with lock:
            if sim_raw is None:
                if not DEBUG_FILE.exists():
                    raise FileNotFoundError(f"Файл не найден: {DEBUG_FILE}")
                sim_raw = json.loads(DEBUG_FILE.read_text(encoding="utf-8"))
            return copy.deepcopy(sim_raw)

    for attempt in (1, 2):
        try:
            r = requests.get(f"http://{stand_ip}:{stand_port}", timeout=10)
            r.raise_for_status()
            return json.loads(r.content)
        except requests.exceptions.RequestException:
            if attempt == 2:
                raise
            new_ip = find_stand_ip()          # IP мог измениться
            if new_ip:
                stand_ip = new_ip


def set_is_on(obj, target_id, value):
    """Симуляция: ищет элемент по ID в сыром дереве и меняет IsON."""
    if isinstance(obj, list):
        return any(set_is_on(o, target_id, value) for o in obj)
    if isinstance(obj, dict):
        if str(obj.get("ID")) == target_id and "IsON" in obj:
            obj["IsON"] = value
            return True
        return any(set_is_on(v, target_id, value) for v in obj.values())
    return False


def send_command(element_id, action):
    value = action == "on"
    if DEBUG:
        with lock:
            if not set_is_on(sim_raw, element_id, value):
                raise ValueError(f"элемент {element_id} не найден в симуляции")
        return
    # TODO: реальная отправка команды стенду (ваш скрипт с командами), на адрес
    # http://{stand_ip}:{stand_port}
    raise NotImplementedError("команда стенду ещё не подключена")


# ---------- MQTT ----------
def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        print("Подключились к брокеру")
        last_sent["data"] = last_sent["total"] = None   # перепубликовать всё после реконнекта
        client.publish(TOPIC_STATUS, "online", retain=True)
        client.subscribe(TOPIC_CMD)
    else:
        print(f"Неудача, код: {rc}")


def on_message(client, userdata, msg):
    """Формат команды: {"id": "...", "action": "on" | "off"}"""
    result = {"ok": False}
    try:
        cmd = json.loads(msg.payload)
        element_id = str(cmd["id"])
        action = cmd["action"]
        result.update(id=element_id, action=action)
        if action not in ("on", "off"):
            raise ValueError("недопустимое действие")
        if element_id not in known_ids:
            raise ValueError("неизвестный ID")
        send_command(element_id, action)
        result["ok"] = True
        poll_now.set()                      # сразу обновить данные
    except Exception as e:
        result["error"] = str(e)
        print(f"Команда {msg.payload!r} отклонена: {e}")
    client.publish(TOPIC_RESULT, json.dumps(result, ensure_ascii=False))


client = mqtt_client.Client(
    mqtt_client.CallbackAPIVersion.VERSION2,
    client_id=f"python-mqtt-{random.randint(0, 1000)}",
)
client.username_pw_set(USERNAME, PASSWORD)
client.will_set(TOPIC_STATUS, "offline", retain=True)
client.on_connect = on_connect
client.on_message = on_message
client.connect_async(BROKER, BROKER_PORT, keepalive=60)   # сам переподключается
client.loop_start()


# ---------- основной цикл ----------
def publish_if_changed(key, topic, obj):
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    if payload != last_sent[key]:
        client.publish(topic, payload, retain=True)
        last_sent[key] = payload


while True:
    try:
        raw = get_data()
        data, total, ids = build_snapshot(raw)
        known_ids = ids
        publish_if_changed("data", TOPIC_DATA, data)
        publish_if_changed("total", TOPIC_TOTAL, total)
    except requests.exceptions.RequestException as e:
        print(f"Ошибка запроса: {e}")
    except json.JSONDecodeError as e:
        print(f"Не удалось распарсить JSON: {e}")
    except Exception as e:
        print(f"Ошибка: {e}")

    poll_now.wait(POLL_INTERVAL)
    poll_now.clear()
