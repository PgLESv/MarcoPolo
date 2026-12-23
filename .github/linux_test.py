"""Teste em Linux real: um Pinger por systemd e outro por Docker, vigiando um ao outro.

Instala serviços e altera a rede da máquina. Feito para o GitHub Actions, não para o seu servidor.
"""
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

IP = "100.101.102.103"  # faixa do Tailscale, em uma interface falsa
alerts = []


def sh(command):
    print("$", command)
    subprocess.run(command, shell=True, check=True)


def wait(what, condition, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            print("ok:", what)
            return
        time.sleep(1)
    raise AssertionError(f"não aconteceu em {seconds} s: {what}\navisos: {json.dumps(alerts, ensure_ascii=False)}")


def alerted(text, by):
    found = [a for a in alerts if a["text"].startswith(text)]
    assert len(found) < 2, f"aviso repetido: {found}"
    return bool(found) and found[0]["by"] == by


def status(port):
    try:
        with urlopen(f"http://{IP}:{port}/api/status", timeout=5) as response:
            return {n["name"]: n for n in json.load(response)["nodes"]}
    except OSError:
        return {}


def healthy(port):
    nodes = status(port)
    return len(nodes) == 2 and all(n["ok"] and n["checks"] and all(c["ok"] for c in n["checks"]) for n in nodes.values())


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        alerts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        print("aviso:", alerts[-1]["text"], "| por", alerts[-1]["by"])
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def configure(path, name, port, peer, peer_port, checks):
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.update(name=name, port=port, interval=5, timeout=10, token="teste", checks=checks,
               peers=[{"name": peer, "url": f"http://{IP}:{peer_port}"}],
               notify=[{"type": "webhook", "url": "http://127.0.0.1:9000"}])
    path.write_text(json.dumps(cfg), encoding="utf-8")


def main():
    threading.Thread(target=HTTPServer(("127.0.0.1", 9000), Hook).serve_forever, daemon=True).start()
    sh(f"ip link add ts0 type dummy && ip addr add {IP}/10 dev ts0 && ip link set ts0 up")
    sh("docker run -d --init --name web alpine tail -f /dev/null")
    sh("systemd-run --unit alvo sleep 3600")

    # Os mesmos comandos do README
    sh("useradd --system pinger && usermod -aG docker pinger")
    sh("mkdir -p /opt/pinger && cp -r pinger.py web /opt/pinger/ && cp pinger.service /etc/systemd/system/")
    sh("systemctl daemon-reload && systemctl enable --now pinger")
    sh("docker compose up -d --build")
    by_systemd, by_docker = Path("/var/lib/pinger/config.json"), Path("data/config.json")
    wait("primeira execução cria os dois config.json", lambda: by_systemd.exists() and by_docker.exists())
    assert all(os.stat(p).st_mode & 0o077 == 0 for p in (by_systemd, by_docker)), "config.json legível por outros"

    configure(by_systemd, "alfa", 8765, "beta", 8766, [
        {"type": "docker", "name": "web", "target": "web"},
        {"type": "docker", "name": "todos", "target": "*"},
        {"type": "systemd", "name": "unidade", "target": "alvo.service"},
        {"type": "process", "name": "programa", "target": "sleep"},
    ])
    configure(by_docker, "beta", 8766, "alfa", 8765, [
        {"type": "process", "name": "dockerd", "target": "dockerd"},  # só visível com pid: host
        {"type": "http", "name": "status do alfa", "target": f"http://{IP}:8765/"},
        {"type": "docker", "name": "todos", "target": "*"},
    ])
    sh("systemctl restart pinger && docker compose restart")
    wait("os dois se veem e tudo está no ar", lambda: healthy(8765) and healthy(8766))
    try:
        urlopen("http://127.0.0.1:8765/", timeout=5)
        raise AssertionError("escutando fora do IP do Tailscale")
    except URLError:
        print("ok: só escuta no IP do Tailscale")
    alerts.clear()  # um dos dois pode ter demorado a subir

    sh("docker stop -t 1 web && systemctl stop alvo")
    wait("container, unidade e programa avisados pelo outro servidor",
         lambda: all(alerted(f"alfa: {c} caiu", "beta") for c in ("web", "docker:web", "unidade", "programa")))
    sh("docker start web && systemctl reset-failed alvo 2>/dev/null; systemd-run --unit alvo sleep 3600")
    wait("retorno avisado",
         lambda: all(alerted(f"alfa: {c} voltou", "beta") for c in ("web", "docker:web", "unidade", "programa")))

    alerts.clear()
    sh("systemctl stop pinger")
    wait("queda do alfa avisada pelo beta", lambda: alerted("Servidor alfa parou", "beta"))
    sh("systemctl start pinger")
    wait("volta do alfa avisada pelo beta", lambda: alerted("Servidor alfa voltou", "beta"))
    wait("tudo no ar de novo", lambda: healthy(8765) and healthy(8766))

    alerts.clear()
    sh("docker compose stop")
    wait("queda do beta avisada pelo alfa", lambda: alerted("Servidor beta parou", "alfa"))


try:
    main()
except BaseException:
    subprocess.run("journalctl -u pinger --no-pager | tail -50; docker compose logs --tail 50", shell=True)
    raise
