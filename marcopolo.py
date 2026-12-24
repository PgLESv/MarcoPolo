#!/usr/bin/env python3
"""MarcoPolo: servidores que vigiam uns aos outros pelo Tailscale.

Uso: python marcopolo.py [pasta_de_dados]     (padrão: ./data)
"""
import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import secrets
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

log = logging.getLogger("marcopolo")
WEB = Path(__file__).resolve().parent / "web"
DOCKER_SOCKET = "/var/run/docker.sock"
PROC = Path("/proc")
MAX_BODY = 1_000_000
# O Discord bloqueia o User-Agent padrão do urllib.
HEADERS = {"User-Agent": "MarcoPolo/1.0", "Content-Type": "application/json"}


def clean(value, limit=200):
    """Uma linha só: nomes e detalhes vindos de fora vão parar em assunto de email."""
    return " ".join(str(value).split())[:limit]


def ago(seconds):
    minutes = int(seconds) // 60
    if minutes < 1:
        return f"{int(seconds)} s"
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 1440:
        return f"{minutes // 60} h {minutes % 60} min"
    return f"{minutes // 1440} d {minutes % 1440 // 60} h"


def write_json(path, data):
    """Grava de forma atômica e só legível pelo dono (tem senhas)."""
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- configuração

CHANNEL_FIELDS = {
    "discord": ("url",),
    "webhook": ("url",),
    "email": ("host", "from", "to"),
}


def default_config():
    return {
        "name": socket.gethostname(),
        "listen": "",
        "port": 8765,
        "interval": 30,
        "timeout": 90,
        "token": secrets.token_urlsafe(24),
        "password": secrets.token_urlsafe(12),
        "peers": [],
        "checks": [{"type": "tcp", "name": "internet", "target": "1.1.1.1:443"}],
        "notify": [],
    }


def validate_config(raw):
    """Devolve a configuração normalizada ou levanta ValueError com o que corrigir."""
    if not isinstance(raw, dict):
        raise ValueError("A configuração deve ser um objeto JSON")

    def text(source, field, where):
        value = source.get(field)
        if not isinstance(value, str) or not clean(value):
            raise ValueError(f"{where}: preencha “{field}”")
        return clean(value, 2000)

    def number(source, field, where, low, high):
        value = source.get(field)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{where}: “{field}” deve ser um número inteiro de {low} a {high}")
        return value

    def url(source, field, where):
        value = text(source, field, where).rstrip("/")
        if not value.startswith(("http://", "https://")) or not urlsplit(value).hostname:
            raise ValueError(f"{where}: “{field}” deve começar com http:// ou https://")
        return value

    def items(field):
        value = raw.get(field, [])
        if not isinstance(value, list) or not all(isinstance(i, dict) for i in value):
            raise ValueError(f"“{field}” deve ser uma lista de objetos")
        return value

    def unique(names, what):
        repeated = {n for n in names if names.count(n) > 1}
        if repeated:
            raise ValueError(f"{what} com nome repetido: {', '.join(sorted(repeated))}")

    where = "Este servidor"
    cfg = {
        "name": text(raw, "name", where),
        "listen": clean(raw.get("listen") or ""),
        "port": number(raw, "port", where, 1, 65535),
        "interval": number(raw, "interval", where, 5, 3600),
        "timeout": number(raw, "timeout", where, 10, 86400),
        "token": text(raw, "token", where),
        "password": text(raw, "password", where),
        "peers": [],
        "checks": [],
        "notify": [],
    }
    if cfg["timeout"] < 2 * cfg["interval"]:
        raise ValueError("“timeout” deve ser pelo menos o dobro de “interval”")

    for peer in items("peers"):
        cfg["peers"].append({"name": text(peer, "name", "Outro servidor"), "url": url(peer, "url", "Outro servidor")})
    unique([cfg["name"]] + [p["name"] for p in cfg["peers"]], "Servidores")

    for check in items("checks"):
        kind = check.get("type")
        if kind != "docker" and kind not in CHECKS:
            raise ValueError(f"Checagem: tipo desconhecido “{kind}”")
        target = url(check, "target", "Checagem http") if kind == "http" else text(check, "target", f"Checagem {kind}")
        if kind == "tcp":
            host, _, port = target.rpartition(":")
            if not host or not port.isdecimal() or not 0 < int(port) < 65536:
                raise ValueError("Checagem tcp: use o formato endereço:porta")
        cfg["checks"].append({"type": kind, "name": clean(check.get("name") or target), "target": target})
    unique([c["name"] for c in cfg["checks"]], "Checagens")

    for channel in items("notify"):
        kind = channel.get("type")
        if kind not in CHANNEL_FIELDS:
            raise ValueError(f"Aviso: tipo desconhecido “{kind}”")
        entry = {"type": kind}
        for field in CHANNEL_FIELDS[kind]:
            entry[field] = (url if field == "url" else text)(channel, field, f"Aviso por {kind}")
        if kind == "email":
            entry["port"] = number(channel, "port", "Aviso por email", 1, 65535)
            entry["user"] = str(channel.get("user") or "")
            entry["password"] = str(channel.get("password") or "")
        cfg["notify"].append(entry)
    return cfg


# ------------------------------------------------------------------- checagens


class DockerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(DOCKER_SOCKET)


def docker_containers():
    """{nome: (estado, texto)} de todos os containers, inclusive parados."""
    conn = DockerConnection("localhost", timeout=10)
    try:
        conn.request("GET", "/containers/json?all=1")
        response = conn.getresponse()
        body = response.read()
        if response.status != 200:
            raise OSError(f"API do Docker respondeu {response.status}")
        return {c["Names"][0].lstrip("/"): (c["State"], c["Status"]) for c in json.loads(body) if c["Names"]}
    finally:
        conn.close()


def check_docker(checks):
    try:
        containers = docker_containers()
    except Exception as error:
        return {c["name"]: (False, f"Docker inacessível: {error}") for c in checks}
    results = {}
    for check in checks:
        if check["target"] == "*":
            results[check["name"]] = (True, "respondendo")
            for name, (state, status) in containers.items():
                # Em "*", container que terminou com sucesso é tarefa concluída, não queda.
                ok = (state == "running" and "(unhealthy)" not in status) or status.startswith("Exited (0)")
                results[f"docker:{name}"] = (ok, status or state)
        else:
            state, status = containers.get(check["target"], ("", "container não existe"))
            results[check["name"]] = (state == "running" and "(unhealthy)" not in status, status or state)
    return results


def check_systemd(unit):
    run = subprocess.run(["systemctl", "is-active", "--", unit], capture_output=True, text=True, timeout=10)
    state = run.stdout.strip() or clean(run.stderr) or "desconhecido"
    return state in ("active", "reloading"), state


def check_process(name):
    if not PROC.is_dir():
        raise OSError("só funciona em Linux")
    for folder in PROC.glob("[0-9]*"):
        try:
            argv = (folder / "cmdline").read_text(errors="replace").split("\0")
            comm = (folder / "comm").read_text(errors="replace").strip()
        except OSError:  # o processo terminou durante a leitura
            continue
        if not argv[0]:  # zumbi ou thread do kernel
            continue
        # Os dois primeiros argumentos cobrem "python -u bot.py" e "node app.js".
        programs = [Path(a).name for a in argv if a and not a.startswith("-")][:2]
        if comm == name or name in programs:
            return True, f"rodando (pid {folder.name})"
    return False, "processo não encontrado"


def check_http(target):
    with urlopen(Request(target, headers={"User-Agent": HEADERS["User-Agent"]}), timeout=10) as response:
        return True, f"HTTP {response.status}"


def check_tcp(target):
    host, _, port = target.rpartition(":")
    with socket.create_connection((host.strip("[]"), int(port)), timeout=5):
        return True, "conectou"


CHECKS = {"systemd": check_systemd, "process": check_process, "http": check_http, "tcp": check_tcp}


def run_checks(checks):
    """{nome: (ok, detalhe)}. Uma checagem que dá erro é uma checagem que falhou."""

    def one(check):
        try:
            return {check["name"]: CHECKS[check["type"]](check["target"])}
        except Exception as error:
            if type(error) is URLError:  # o motivo real vem embrulhado
                error = error.reason
            return {check["name"]: (False, clean(error) or type(error).__name__)}

    results = {}
    docker = [c for c in checks if c["type"] == "docker"]
    if docker:
        results.update(check_docker(docker))
    with ThreadPoolExecutor(16) as pool:
        for result in pool.map(one, [c for c in checks if c["type"] != "docker"]):
            results.update(result)
    return results


# ---------------------------------------------------------------------- avisos


def post_json(url, data, headers=None, timeout=10):
    request = Request(url, json.dumps(data).encode(), {**HEADERS, **(headers or {})}, method="POST")
    with urlopen(request, timeout=timeout) as response:
        response.read()


def send(channel, event):
    line = f"{'🟢' if event['ok'] else '🔴'} {event['text']} (avisado por {event['by']})"
    if channel["type"] == "discord":
        content = f"{line[:1900]} <t:{event['time']}:f>"
        post_json(channel["url"], {"content": content, "allowed_mentions": {"parse": []}})
    elif channel["type"] == "webhook":
        post_json(channel["url"], event)
    else:
        mail = EmailMessage()
        mail["Subject"] = line
        mail["From"], mail["To"] = channel["from"], channel["to"]
        mail.set_content(f"{line}\n{time.strftime('%d/%m/%Y %H:%M:%S %z', time.localtime(event['time']))}\n")
        tls = ssl.create_default_context()  # sem isto, o smtplib não confere o certificado
        if channel["port"] == 465:
            server = smtplib.SMTP_SSL(channel["host"], 465, timeout=15, context=tls)
        else:
            server = smtplib.SMTP(channel["host"], channel["port"], timeout=15)
        with server:
            if channel["port"] not in (25, 465):
                server.starttls(context=tls)
            # Porta 25 não é criptografada: nunca mandar a senha por ela.
            if channel["user"] and channel["port"] != 25:
                server.login(channel["user"], channel["password"])
            server.send_message(mail)


def channel_key(channel):
    """Identifica o destino sem revelar a URL; igual em todos os servidores que o usam."""
    destination = channel["to"] if channel["type"] == "email" else channel["url"]
    return hashlib.sha256(f"{channel['type']} {destination}".encode()).hexdigest()[:16]


# ------------------------------------------------------------------------- nó


class MarcoPolo:
    def __init__(self, folder, clock=time.monotonic):
        self.dir = Path(folder)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.lock = threading.RLock()
        config = self.dir / "config.json"
        if not config.exists():
            write_json(config, default_config())
            log.info("Configuração criada em %s (a senha da página /config está lá)", config.resolve())
        loaded = json.loads(config.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):  # campos criados em versões novas ganham o padrão; segredos, nunca
            loaded = {**{k: v for k, v in default_config().items() if k not in ("token", "password")}, **loaded}
        self.cfg = validate_config(loaded)
        try:
            saved = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            saved = {}
        except ValueError:
            log.warning("state.json ilegível; começando sem histórico")
            saved = {}
        self.state = saved.get("nodes", {})  # nome -> {ok, since, checks: {nome: {ok, detail, since}}}
        self.outbox = saved.get("outbox", [])  # [chave do canal, evento], até ser entregue
        self.fails = {}  # checagem local -> falhas seguidas
        self.seen = {}  # servidor -> quando chegou o último heartbeat
        self.waiting = {}  # servidor -> desde quando esperamos o primeiro heartbeat
        self.remote = {}  # servidor -> {sees, channels, timeout, failing} do último heartbeat
        self.deferred = []  # avisos deixados para outro servidor que usa o mesmo canal
        self.broken = set()  # canais cuja última entrega falhou
        self.forget_strangers()

    def peers(self):
        return [p["name"] for p in self.cfg["peers"]]

    def forget_strangers(self):
        for known in (self.state, self.seen, self.waiting):
            for name in known.keys() - {self.cfg["name"], *self.peers()}:
                del known[name]

    def save_state(self):
        write_json(self.dir / "state.json", {"nodes": self.state, "outbox": self.outbox})

    def save_config(self, raw):
        cfg = validate_config(raw)
        with self.lock:
            write_json(self.dir / "config.json", cfg)
            self.cfg = cfg
            self.forget_strangers()
            self.save_state()

    def limit(self, name):
        """Silêncio tolerado. Quem envia mais devagar tem um limite maior: vale o maior dos dois."""
        return max(self.cfg["timeout"], self.remote[name]["timeout"])

    def fresh(self, name):
        return name in self.seen and self.clock() - self.seen[name] < self.limit(name)

    def vouched(self, name):
        """Outro servidor vivo recebe heartbeats dele: o problema é só a nossa rota até lá."""
        return any(p != name and self.fresh(p) and self.remote[p]["sees"].get(name) for p in self.peers())

    # --- estado e transições

    def node(self, name):
        return self.state.setdefault(name, {"ok": None, "since": time.time(), "checks": {}})

    def set_node(self, name, ok):
        node = self.node(name)
        was, since = node["ok"], node["since"]
        if was == ok:
            return
        node.update(ok=ok, since=time.time())
        if not ok:
            self.announce(name, None, False, f"Servidor {name} parou de responder")
        elif was is False:
            self.announce(name, None, True, f"Servidor {name} voltou após {ago(time.time() - since)}")
        self.save_state()

    def set_checks(self, name, results):
        """results: {checagem: (ok, detalhe)}. Checagens que sumiram são esquecidas."""
        node, now = self.node(name), time.time()
        old, node["checks"] = node["checks"], {}
        changed = old.keys() != results.keys()
        for check, (ok, detail) in results.items():
            before = old.get(check)
            same = before is not None and before["ok"] == ok
            node["checks"][check] = {"ok": ok, "detail": detail, "since": before["since"] if same else now}
            if same:
                continue
            changed = True
            if not ok:
                self.announce(name, check, False, f"{name}: {check} caiu: {detail}")
            elif before:
                self.announce(name, check, True, f"{name}: {check} voltou após {ago(now - before['since'])}")
        if changed:
            self.save_state()

    # --- quem avisa: o primeiro nome em ordem alfabética, e o próprio afetado por último

    def posts(self, name, key):
        return self.fresh(name) and key in self.remote[name]["channels"]

    def announce(self, about, check, ok, text):
        me = self.cfg["name"]
        event = {"node": about, "check": check, "ok": ok, "text": text, "time": int(time.time()), "by": me}
        log.info("%s", text)

        def goes_first(peer, key):
            if not self.posts(peer, key) or (peer == about, peer) > (me == about, me):
                return False
            sees = self.remote[peer]["sees"].get(about)
            # Queda de servidor: basta que o outro também o vigie. Serviço: precisa estar recebendo os dados.
            return sees is not None if check is None else bool(sees)

        for key in dict.fromkeys(map(channel_key, self.cfg["notify"])):
            first = [p for p in self.peers() if goes_first(p, key)]
            if first:
                self.deferred.append({"at": self.clock(), "first": first, "key": key, "event": event})
            else:
                self.queue(key, event)

    def queue(self, key, event):
        self.outbox.append([key, event])
        del self.outbox[:-200]

    # --- tarefas periódicas

    def check(self):
        cfg = self.cfg
        raw = run_checks(cfg["checks"])
        with self.lock:
            if cfg is not self.cfg:  # a configuração mudou no meio; a próxima rodada usa a nova
                return
            known = self.node(cfg["name"])["checks"]
            self.fails = {n: 0 if ok else self.fails.get(n, 0) + 1 for n, (ok, _) in raw.items()}
            results = {}
            for name, (ok, detail) in raw.items():
                # Uma falha isolada ainda não é queda: confirma na rodada seguinte.
                if not ok and self.fails[name] < 2 and known.get(name, {"ok": True})["ok"]:
                    ok, detail = True, f"confirmando falha: {detail}"
                results[name] = (ok, detail)
            self.set_node(cfg["name"], True)
            self.set_checks(cfg["name"], results)

    def failing(self):
        return [c["type"] for c in self.cfg["notify"] if channel_key(c) in self.broken]

    def heartbeat(self):
        with self.lock:
            me = self.cfg["name"]
            channels = {channel_key(c) for c in self.cfg["notify"]} - self.broken
            return {
                "node": me,
                "checks": {n: {"ok": c["ok"], "detail": c["detail"]} for n, c in self.node(me)["checks"].items()},
                "sees": {me: True, **{p: self.fresh(p) for p in self.peers()}},
                "channels": sorted(channels),
                "timeout": self.cfg["timeout"],
                "failing": self.failing(),
            }

    def beat(self):
        cfg, data = self.cfg, self.heartbeat()

        def one(peer):
            try:
                post_json(f"{peer['url']}/api/heartbeat", data, {"Authorization": f"Bearer {cfg['token']}"}, 5)
            except Exception as error:
                log.warning("Heartbeat para %s falhou: %s", peer["name"], error)

        with ThreadPoolExecutor(16) as pool:
            list(pool.map(one, cfg["peers"]))

    def receive(self, data):
        """Processa o heartbeat de outro servidor. Levanta erro se o formato for inválido."""
        name = data["node"]
        results = {clean(n): (c["ok"] is True, clean(c["detail"])) for n, c in data["checks"].items()}
        remote = {
            "sees": dict(data["sees"]),
            "channels": list(data["channels"]),
            # Campos posteriores à primeira versão são opcionais: os servidores são atualizados um por vez.
            "timeout": int(data.get("timeout", 0)),
            "failing": [clean(kind) for kind in data.get("failing", [])],
        }
        with self.lock:
            if name not in self.peers():
                raise PermissionError(f"“{clean(name)}” não está na lista de servidores de {self.cfg['name']}")
            self.seen[name] = self.clock()
            self.remote[name] = remote
            self.set_node(name, True)
            self.set_checks(name, results)

    def watch(self):
        with self.lock:
            now, timeout = self.clock(), self.cfg["timeout"]
            for name in self.peers():
                if self.fresh(name) or self.vouched(name):
                    self.set_node(name, True)
                elif name in self.seen or now - self.waiting.setdefault(name, now) >= timeout:
                    self.set_node(name, False)
            # Se quem ia avisar caiu ou não consegue postar, o aviso passa para nós.
            # Pode repetir um aviso recente, mas nunca perder um.
            waiting, self.deferred = self.deferred, []
            for item in waiting:
                if any(self.posts(p, item["key"]) for p in item["first"]):
                    if now - item["at"] < 2 * max(map(self.limit, item["first"])):
                        self.deferred.append(item)
                else:
                    self.queue(item["key"], item["event"])
            if len(self.deferred) < len(waiting):
                self.save_state()

    def deliver(self):
        with self.lock:
            channels = {channel_key(c): c for c in self.cfg["notify"]}
            pending = list(self.outbox)
        for key in dict.fromkeys(k for k, _ in pending):
            for item in [i for i in pending if i[0] == key]:
                if key in channels:
                    try:
                        send(channels[key], item[1])
                    except Exception as error:
                        log.error("Aviso por %s falhou, vou tentar de novo: %s", channels[key]["type"], error)
                        if getattr(error, "code", None) != 429:  # 429 é só "devagar", o canal funciona
                            self.broken.add(key)
                        break
                with self.lock:
                    self.broken.discard(key)
                    if item in self.outbox:
                        self.outbox.remove(item)
                    self.save_state()

    def status(self):
        with self.lock:
            now, nodes = self.clock(), []
            me = self.cfg["name"]
            for name in [me, *self.peers()]:
                node = self.node(name)
                watchers = [p for p in self.peers() if p != name and self.fresh(p) and self.remote[p]["sees"].get(name)]
                if name != me and self.fresh(name):
                    watchers.insert(0, me)
                nodes.append({
                    "name": name,
                    "ok": node["ok"],
                    "since": node["since"],
                    "last_seen": 0 if name == me else round(now - self.seen[name]) if name in self.seen else None,
                    "seen_by": watchers,
                    "failing": self.failing() if name == me else self.remote[name]["failing"] if self.fresh(name) else [],
                    "checks": [{"name": n, **c} for n, c in node["checks"].items()],
                })
            return {"node": me, "time": time.time(), "nodes": nodes}

    # --- execução

    def loop(self, every, job):
        def run():
            while True:
                start = time.monotonic()
                try:
                    job()
                except Exception:
                    log.exception("Erro em %s", job.__name__)
                time.sleep(max(1, every() - (time.monotonic() - start)))

        threading.Thread(target=run, name=job.__name__, daemon=True).start()

    def run(self):
        try:
            self.check()  # o primeiro heartbeat já sai com o estado real
        except Exception:
            log.exception("Erro na primeira checagem")
        self.loop(lambda: self.cfg["interval"], self.check)
        self.loop(lambda: self.cfg["interval"], self.beat)
        self.loop(lambda: 5, self.watch)
        self.loop(lambda: 5, self.deliver)
        while True:  # no boot, o Tailscale pode subir depois do MarcoPolo
            host, port = self.cfg["listen"] or tailscale_ip(self.cfg["peers"]), self.cfg["port"]
            if host:
                try:
                    server = Server((host, port), make_handler(self))
                    log.info("%s em http://%s:%s", self.cfg["name"], host, port)
                    server.serve_forever()
                except OSError as error:
                    log.error("Não consegui abrir %s:%s: %s", host, port, error)
            else:
                log.warning("Tailscale não encontrado, tentando de novo. Para usar outro IP, preencha “listen”")
            time.sleep(10)


def tailscale_ip(peers):
    """IP desta máquina na faixa do Tailscale (100.64.0.0/10), ou None."""
    for target in ["100.100.100.100", *(urlsplit(p["url"]).hostname for p in peers)]:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.connect((target, 9))  # UDP: só consulta a rota, não envia nada
            except OSError:
                continue
            ip = probe.getsockname()[0]
        if ipaddress.ip_address(ip) in ipaddress.ip_network("100.64.0.0/10"):
            return ip
    return None


# ------------------------------------------------------------------------ http

PAGES = {
    "/": ("status.html", "text/html"),
    "/config": ("config.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
}


def same(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        # Cliente que desconecta no meio é normal: uma linha basta.
        log.warning("Conexão de %s: %s", client_address[0], error, exc_info=not isinstance(error, OSError))


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        timeout = 15
        server_version = "MarcoPolo"

        def reply(self, status, body, kind="application/json", headers=()):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            for name, value in [
                ("Content-Type", f"{kind}; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                 "style-src 'self' 'unsafe-inline'; img-src data:; frame-ancestors 'none'"),
                *headers,
            ]:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def fail(self, status, message, headers=()):
            self.reply(status, {"error": message}, headers=headers)

        def body(self):
            """Corpo JSON, ou None se já respondeu com erro."""
            # Exigir JSON impede que outro site envie formulários com a senha salva no navegador.
            if self.headers.get_content_type() != "application/json":
                return self.fail(415, "Envie Content-Type: application/json")
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or int(length) > MAX_BODY:
                return self.fail(413, "Corpo ausente ou grande demais")
            try:
                data = json.loads(self.rfile.read(int(length)))
            except (ValueError, RecursionError):
                return self.fail(400, "JSON inválido")
            return data if isinstance(data, dict) else self.fail(400, "Envie um objeto JSON")

        def admin(self):
            kind, _, value = self.headers.get("Authorization", "").partition(" ")
            try:
                password = base64.b64decode(value).decode().partition(":")[2] if kind == "Basic" else ""
            except ValueError:
                password = ""
            if same(password, app.cfg["password"]):
                return True
            if password:
                time.sleep(1)
            self.fail(401, "Senha necessária", [("WWW-Authenticate", 'Basic realm="MarcoPolo", charset="UTF-8"')])
            return False

        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/config", "/api/config") and not self.admin():
                return
            if path == "/api/status":
                self.reply(200, app.status())
            elif path == "/api/config":
                self.reply(200, app.cfg)
            elif path in PAGES:
                file, kind = PAGES[path]
                self.reply(200, (WEB / file).read_bytes(), kind)
            else:
                self.fail(404, "Não existe")

        def do_PUT(self):
            if urlsplit(self.path).path != "/api/config":
                return self.fail(404, "Não existe")
            data = self.body()
            if data is None or not self.admin():
                return
            try:
                app.save_config(data)
            except ValueError as error:
                return self.fail(400, str(error))
            self.reply(200, app.cfg)

        def do_POST(self):
            if urlsplit(self.path).path != "/api/heartbeat":
                return self.fail(404, "Não existe")
            data = self.body()
            if data is None:
                return
            if not same(self.headers.get("Authorization", ""), f"Bearer {app.cfg['token']}"):
                return self.fail(401, "Token inválido")
            try:
                app.receive(data)
            except PermissionError as error:
                return self.fail(403, str(error))
            except (KeyError, TypeError, ValueError, AttributeError):
                return self.fail(400, "Heartbeat inválido")
            self.reply(200, {"ok": True})

        def log_message(self, *args):  # um heartbeat por intervalo encheria o log
            pass

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        app = MarcoPolo(sys.argv[1] if len(sys.argv) > 1 else "data")
    except ValueError as error:
        sys.exit(f"config.json inválido: {error}")
    try:
        app.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
