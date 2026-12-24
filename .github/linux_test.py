"""Testes em Linux real.

    host       um MarcoPolo por systemd e outro por Docker, vigiando um ao outro
    tailscale  dois containers, cada um com o próprio Tailscale, em uma rede Tailscale de verdade (Headscale)

Instala serviços e altera a rede da máquina. Feito para o GitHub Actions, não para o seu servidor.
"""
import json
import os
import shutil
import subprocess
import sys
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
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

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


def host():
    sh(f"ip link add ts0 type dummy && ip addr add {IP}/10 dev ts0 && ip link set ts0 up")
    sh("docker run -d --init --name web alpine tail -f /dev/null")
    sh("systemd-run --unit alvo sleep 3600")

    # Os mesmos comandos do README
    sh("useradd --system marcopolo && usermod -aG docker marcopolo")
    sh("mkdir -p /opt/marcopolo && cp -r marcopolo.py web /opt/marcopolo/ && cp marcopolo.service /etc/systemd/system/")
    sh("systemctl daemon-reload && systemctl enable --now marcopolo")
    sh("docker compose up -d")
    by_systemd, by_docker = Path("/var/lib/marcopolo/config.json"), Path("data/config.json")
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
    sh("systemctl restart marcopolo && docker compose restart")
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
    sh("systemctl stop marcopolo")
    wait("queda do alfa avisada pelo beta", lambda: alerted("Servidor alfa parou", "beta"))
    sh("systemctl start marcopolo")
    wait("volta do alfa avisada pelo beta", lambda: alerted("Servidor alfa voltou", "beta"))
    wait("tudo no ar de novo", lambda: healthy(8765) and healthy(8766))

    alerts.clear()
    sh("docker compose stop")
    wait("queda do beta avisada pelo alfa", lambda: alerted("Servidor beta parou", "alfa"))


HEADSCALE = "v0.29.9"


def tailscale():
    # O servidor de controle. Os containers entram nele como entrariam no Tailscale.
    url = "http://172.17.0.1:8080"
    raw = f"https://raw.githubusercontent.com/juanfont/headscale/{HEADSCALE}/config-example.yaml"
    config = urlopen(raw, timeout=30).read().decode()
    config = config.replace("server_url: http://127.0.0.1:8080", f"server_url: {url}")
    config = config.replace("listen_addr: 127.0.0.1:8080", "listen_addr: 0.0.0.0:8080")
    Path("/tmp/headscale").mkdir()
    Path("/tmp/headscale/config.yaml").write_text(config)
    sh("docker run -d --name headscale -p 8080:8080 -v /tmp/headscale:/etc/headscale "
       f"docker.io/headscale/headscale:{HEADSCALE[1:]} serve")

    def headscale(command):
        run = subprocess.run(f"docker exec headscale headscale {command}", shell=True, capture_output=True, text=True)
        return run.stdout.strip() if run.returncode == 0 else ""

    wait("Headscale pronto", lambda: headscale("users create teste") or "teste" in headscale("users list"))
    key = headscale("preauthkeys create --user 1 --reusable").splitlines()[-1]
    sh("docker run -d --init --name web alpine tail -f /dev/null")

    def compose(name, command):
        run = subprocess.run(f"docker compose {command}", shell=True, cwd=f"/tmp/{name}", capture_output=True, text=True)
        return run.stdout.strip()

    def nodes(name):
        code = f"import urllib.request as u; print(u.urlopen('http://{ips[name]}:8765/api/status', timeout=5).read().decode())"
        out = compose(name, f'exec -T marcopolo python -c "{code}"')
        return json.loads(out)["nodes"] if out else []

    def all_good():
        return all(len(n) == 2 and all(x["ok"] and x["checks"] and all(c["ok"] for c in x["checks"]) for x in n)
                   for n in map(nodes, names))

    names, ips = ("alfa", "beta"), {}
    for name in names:
        Path(f"/tmp/{name}").mkdir()
        shutil.copy("compose.tailscale.yaml", f"/tmp/{name}/compose.yaml")
        Path(f"/tmp/{name}/.env").write_text(f"TS_AUTHKEY={key}\nTS_EXTRA_ARGS=--login-server={url}\n")
        sh(f"cd /tmp/{name} && docker compose up -d")
    for name in names:
        wait(f"{name} entrou na rede", lambda: compose(name, "exec -T marcopolo tailscale ip -4"))
        ips[name] = compose(name, "exec -T marcopolo tailscale ip -4")
        assert ips[name].startswith("100."), ips
    first = json.loads(Path("/tmp/alfa/data/config.json").read_text(encoding="utf-8"))
    assert first["name"] == os.uname().nodename, "o nome padrão deve ser o do servidor"

    for name, other in (names, names[::-1]):
        path = Path(f"/tmp/{name}/data/config.json")
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg.update(name=name, interval=5, timeout=20, token="teste",
                   peers=[{"name": other, "url": f"http://{ips[other]}:8765"}],
                   notify=[{"type": "webhook", "url": "http://host.docker.internal:9000"}],
                   checks=[{"type": "docker", "name": "web", "target": "web"},
                           {"type": "process", "name": "dockerd", "target": "dockerd"},
                           {"type": "http", "name": "porta do servidor", "target": "http://host.docker.internal:9000"},
                           {"type": "tcp", "name": "internet", "target": "1.1.1.1:443"}])
        path.write_text(json.dumps(cfg), encoding="utf-8")
        sh(f"cd /tmp/{name} && docker compose restart")
    wait("os dois se veem pelo Tailscale e tudo está no ar", all_good, 120)

    assert "tailscale" not in subprocess.run("ip link; ip route show table all", shell=True, capture_output=True, text=True).stdout
    for name in names:
        try:
            urlopen(f"http://{ips[name]}:8765/", timeout=5)
        except OSError:
            continue
        raise AssertionError("o servidor não deveria alcançar a rede do container")
    print("ok: o servidor continua fora da rede Tailscale")

    sh("pkill -x tailscaled")
    wait("containers reiniciam se o Tailscale deles morre", lambda: not all_good(), 30)
    wait("tudo volta sozinho", all_good, 120)

    # Versão nova: só troca a imagem, sem mexer em arquivo nenhum.
    before = {n: Path(f"/tmp/{n}/data/config.json").read_bytes() for n in names}
    sh("docker build -q --label versao=nova -t pglesv/marcopolo .")
    for name in names:
        sh(f"cd /tmp/{name} && docker compose up -d")
        assert "nova" in subprocess.run(f"docker inspect {name}-marcopolo-1", shell=True, capture_output=True, text=True).stdout
    wait("tudo no ar depois de atualizar", all_good, 120)
    for name in names:
        assert compose(name, "exec -T marcopolo tailscale ip -4") == ips[name], "o IP mudou na atualização"
        assert Path(f"/tmp/{name}/data/config.json").read_bytes() == before[name]
    print("ok: mesmo IP e mesma configuração depois de atualizar")

    # Sem chave, como no README: o link de login precisa aparecer no log.
    Path("/tmp/gama").mkdir()
    shutil.copy("compose.tailscale.yaml", "/tmp/gama/compose.yaml")
    sh("cd /tmp/gama && docker compose up -d")
    wait("link de login no log", lambda: "https://login.tailscale.com/a/" in compose("gama", "logs"))
    sh("cd /tmp/gama && docker compose down")

    alerts.clear()
    sh("cd /tmp/beta && docker compose stop")
    wait("queda do beta avisada pelo alfa", lambda: alerted("Servidor beta parou", "alfa"))


threading.Thread(target=HTTPServer(("0.0.0.0", 9000), Hook).serve_forever, daemon=True).start()
sh("docker build -q -t pglesv/marcopolo .")
try:
    {"host": host, "tailscale": tailscale}[sys.argv[1]]()
except BaseException:
    subprocess.run("journalctl -u marcopolo --no-pager | tail -50; "
                   "for c in $(docker ps -aq); do docker inspect -f '== {{.Name}} {{.State.Status}}' $c; docker logs --tail 40 $c 2>&1; done",
                   shell=True)
    raise
