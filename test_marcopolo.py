import base64
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import marcopolo

HOOK = {"type": "webhook", "url": "http://hook.test"}


class Network(unittest.TestCase):
    """Vários nós no mesmo processo, com relógio e entregas falsos."""

    def setUp(self):
        self.now = 1000.0
        self.posts = []  # (quem postou, texto)
        self.offline = set()  # nós sem internet para postar
        self.cut = set()  # (origem, destino) sem rota
        self.dead = set()
        self.results = {}
        self.nodes = {}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        marcopolo.log.disabled = True

    def start(self, *names, notify=(HOOK,)):
        for name in names:
            folder = Path(self.tmp.name) / name
            folder.mkdir(exist_ok=True)
            peers = [{"name": n, "url": f"http://{n}"} for n in names if n != name]
            cfg = {**marcopolo.default_config(), "name": name, "peers": peers, "notify": list(notify)}
            marcopolo.write_json(folder / "config.json", cfg)
            self.nodes[name] = marcopolo.MarcoPolo(folder, clock=lambda: self.now)
            self.results.setdefault(name, {"web": (True, "ok")})

    def run_for(self, seconds):
        for _ in range(seconds // 30):
            self.now += 30
            alive = {n: node for n, node in self.nodes.items() if n not in self.dead}
            for name, node in alive.items():
                with patch.object(marcopolo, "run_checks", lambda _, r=self.results[name]: r):
                    node.check()
            for name, node in alive.items():
                data = json.loads(json.dumps(node.heartbeat()))
                for other, target in alive.items():
                    if other != name and (name, other) not in self.cut:
                        target.receive(data)
            for name, node in alive.items():
                node.watch()

                def send(channel, event, name=name):
                    if name in self.offline:
                        raise OSError("sem internet")
                    self.posts.append((name, event["text"]))

                with patch.object(marcopolo, "send", send):
                    node.deliver()

    def texts(self):
        return [text for _, text in self.posts]

    def test_peer_announces_service_failure_once_and_recovery(self):
        self.start("s1", "s2")
        self.run_for(120)
        self.assertEqual(self.posts, [])
        self.results["s1"] = {"web": (False, "parado")}
        self.run_for(30)
        self.assertEqual(self.posts, [], "uma falha isolada não avisa")
        self.run_for(300)
        self.assertEqual(self.posts, [("s2", "s1: web caiu: parado")])
        self.results["s1"] = {"web": (True, "ok")}
        self.run_for(120)
        self.assertEqual(len(self.posts), 2)
        self.assertIn("web voltou", self.posts[1][1])

    def test_dead_server_is_announced_both_ways(self):
        for dead, alive in (("s1", "s2"), ("s2", "s1")):
            with self.subTest(dead=dead):
                self.start("s1", "s2")
                self.posts.clear()
                self.run_for(60)
                self.dead = {dead}
                self.run_for(300)
                self.assertEqual(self.posts, [(alive, f"Servidor {dead} parou de responder")])
                self.dead = set()
                self.run_for(60)
                self.assertEqual(len(self.posts), 2)
                self.assertIn(f"Servidor {dead} voltou", self.posts[1][1])

    def test_three_servers_post_once(self):
        self.start("s1", "s2", "s3")
        self.run_for(60)
        self.dead = {"s3"}
        self.run_for(300)
        self.assertEqual(self.posts, [("s1", "Servidor s3 parou de responder")])

    def test_different_channels_all_post(self):
        self.start("s1", "s2", "s3")
        self.nodes["s2"].cfg["notify"] = [{"type": "webhook", "url": "http://outro.test"}]
        self.run_for(60)
        self.dead = {"s3"}
        self.run_for(300)
        self.assertEqual(sorted(p[0] for p in self.posts), ["s1", "s2"])

    def test_broken_route_is_not_an_outage(self):
        self.start("s1", "s2", "s3")
        self.run_for(60)
        self.cut = {("s3", "s1")}
        self.run_for(300)
        self.assertEqual(self.posts, [])
        # Sem rota até s3, s1 não recebe os dados dele: s2 precisa avisar.
        self.results["s3"] = {"web": (False, "parado")}
        self.run_for(300)
        self.assertEqual(self.posts, [("s2", "s3: web caiu: parado")])
        self.dead = {"s3"}
        self.run_for(300)
        self.assertEqual(self.texts().count("Servidor s3 parou de responder"), 1)

    def test_next_server_takes_over_when_announcer_dies(self):
        self.start("s1", "s2", "s3")
        self.run_for(60)
        self.offline = {"s1"}  # recebe o problema, mas não consegue postar antes de cair
        self.results["s3"] = {"web": (False, "parado")}
        self.run_for(60)
        self.dead = {"s1"}
        self.run_for(300)
        self.assertIn(("s2", "s3: web caiu: parado"), self.posts)
        self.assertIn(("s2", "Servidor s1 parou de responder"), self.posts)

    def test_alert_survives_lost_internet_and_restart(self):
        self.start("s1", "s2")
        self.run_for(60)
        self.dead, self.offline = {"s1"}, {"s2"}
        self.run_for(300)
        self.assertEqual(self.posts, [])
        self.nodes["s2"] = marcopolo.MarcoPolo(Path(self.tmp.name) / "s2", clock=lambda: self.now)
        self.offline = set()
        self.run_for(300)
        self.assertEqual(self.posts, [("s2", "Servidor s1 parou de responder")])

    def test_never_seen_peer_is_announced(self):
        self.start("s1", "s2")
        self.dead = {"s1"}
        self.run_for(60)
        self.assertEqual(self.posts, [])
        self.run_for(120)
        self.assertEqual(self.posts, [("s2", "Servidor s1 parou de responder")])

    def test_first_outage_is_announced_at_the_timeout(self):
        self.start("s1", "s2")
        s2 = self.nodes["s2"]
        s2.receive(self.nodes["s1"].heartbeat())  # chega antes da primeira verificação
        self.now += 89
        s2.watch()
        self.assertEqual(s2.outbox, [])
        self.now += 1
        s2.watch()
        self.assertEqual(len(s2.outbox), 1)

    def test_readded_peer_is_not_announced_at_once(self):
        self.start("s1", "s2")
        s2 = self.nodes["s2"]
        full = s2.cfg
        s2.watch()
        s2.receive(self.nodes["s1"].heartbeat())
        s2.save_config({**full, "peers": []})
        self.now += 1000
        s2.save_config(full)
        s2.watch()
        self.assertEqual(s2.outbox, [])

    def test_slow_sender_is_not_an_outage(self):
        self.start("s1", "s2")
        s1, s2 = self.nodes["s1"], self.nodes["s2"]
        s1.cfg.update(interval=120, timeout=240)
        for step in range(120):
            if step % 24 == 0:
                s2.receive(s1.heartbeat())
            self.now += 5
            s2.watch()
        self.assertEqual(s2.outbox, [])
        self.now += 240
        s2.watch()
        self.assertEqual(len(s2.outbox), 1)

    def test_alert_survives_when_slow_announcer_dies(self):
        self.start("s1", "s2", "s3")
        self.nodes["s1"].cfg.update(interval=120, timeout=600)
        self.run_for(60)
        s2, s3 = self.nodes["s2"], self.nodes["s3"]
        s3.set_checks("s3", {"web": (False, "parado")})
        s2.receive(s3.heartbeat())
        self.assertEqual(s2.outbox, [], "s1 é quem avisa")
        for _ in range(125):  # s1 morre sem avisar
            self.now += 5
            s2.receive(s3.heartbeat())
            s2.watch()
        self.assertIn("s3: web caiu: parado", [event["text"] for _, event in s2.outbox])

    def test_full_disk_does_not_repeat_the_alert(self):
        self.start("s1", "s2", "s3")
        self.run_for(60)
        s2, s3 = self.nodes["s2"], self.nodes["s3"]
        s3.set_checks("s3", {"web": (False, "parado")})
        s2.receive(s3.heartbeat())
        self.now += 90  # s1 cai antes de avisar
        with patch.object(marcopolo, "write_json", side_effect=OSError("disco cheio")):
            for _ in range(5):
                s2.seen["s3"] = self.now
                try:
                    s2.watch()
                except OSError:
                    pass
        self.assertEqual([e["text"] for _, e in s2.outbox].count("s3: web caiu: parado"), 1)

    def test_rate_limit_does_not_hand_the_channel_over(self):
        self.start("s1", "s2")
        s2 = self.nodes["s2"]
        for code, still_ours in ((429, True), (500, False)):
            s2.queue(marcopolo.channel_key(HOOK), {"text": "x"})
            with patch.object(marcopolo, "send", side_effect=HTTPError("http://hook.test", code, "erro", None, None)):
                s2.deliver()
            self.assertEqual(bool(s2.heartbeat()["channels"]), still_ours)
            self.assertTrue(s2.outbox)

    def test_previous_version_is_still_accepted(self):
        self.start("s1", "s2")
        s2 = self.nodes["s2"]
        first_version = {k: v for k, v in self.nodes["s1"].heartbeat().items() if k not in ("timeout", "failing")}
        for _ in range(10):
            self.now += 30
            s2.receive(first_version)
            s2.watch()
        self.assertEqual(s2.outbox, [])
        self.assertTrue(s2.status()["nodes"][1]["ok"])

    def test_failing_channel_shows_on_every_status(self):
        self.start("s1", "s2")
        s1, s2 = self.nodes["s1"], self.nodes["s2"]
        s1.queue(marcopolo.channel_key(HOOK), {"text": "x"})
        for error, expected in ((OSError("fora"), ["webhook"]), (None, [])):
            with patch.object(marcopolo, "send", side_effect=error):
                s1.deliver()
            s2.receive(s1.heartbeat())
            self.assertEqual(s1.status()["nodes"][0]["failing"], expected)
            self.assertEqual(s2.status()["nodes"][1]["failing"], expected)

    def test_config_from_older_version_gets_defaults_but_never_secrets(self):
        cfg = marcopolo.default_config()
        folder = Path(self.tmp.name)
        marcopolo.write_json(folder / "config.json", {"name": "s1", "token": cfg["token"], "password": cfg["password"]})
        self.assertEqual(marcopolo.MarcoPolo(folder).cfg["timeout"], cfg["timeout"])
        marcopolo.write_json(folder / "config.json", {**cfg, "token": ""})
        self.assertRaises(ValueError, marcopolo.MarcoPolo, folder)
        marcopolo.write_json(folder / "config.json", {k: v for k, v in cfg.items() if k != "password"})
        self.assertRaises(ValueError, marcopolo.MarcoPolo, folder)

    def test_docker_recovery_is_announced(self):
        self.start("s1")
        s1 = self.nodes["s1"]
        s1.cfg["checks"] = [{"type": "docker", "name": "docker", "target": "*"}]
        up = {"web": ("running", "Up 1 hour")}
        for answer in ([up], OSError("recusado"), OSError("recusado"), [up]):
            with patch.object(marcopolo, "docker_containers", side_effect=answer):
                s1.check()
        self.assertEqual([event["ok"] for _, event in s1.outbox], [False, True])


class Checks(unittest.TestCase):
    def test_docker(self):
        containers = {
            "web": ("running", "Up 2 hours (healthy)"),
            "doente": ("running", "Up 2 hours (unhealthy)"),
            "tarefa": ("exited", "Exited (0) 3 hours ago"),
            "morto": ("exited", "Exited (137) 3 hours ago"),
        }
        with patch.object(marcopolo, "docker_containers", lambda: containers):
            found = marcopolo.run_checks([{"type": "docker", "name": "tudo", "target": "*"}])
            self.assertEqual({n: ok for n, (ok, _) in found.items()},
                             {"tudo": True, "docker:web": True, "docker:doente": False, "docker:tarefa": True, "docker:morto": False})
            named = [{"type": "docker", "name": n, "target": n} for n in ("web", "tarefa", "sumiu")]
            self.assertEqual([ok for ok, _ in marcopolo.run_checks(named).values()], [True, False, False])

    def test_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            for pid, comm, argv in [("10", "python3", "python3\0-u\0/srv/bot.py\0"), ("11", "nginx", "nginx: master process\0"),
                                    ("12", "zumbi", ""),
                                    ("13", "prometheus-node", "/usr/bin/prometheus-node-exporter\0")]:
                folder = Path(tmp) / pid
                folder.mkdir()
                (folder / "comm").write_text(comm + "\n")
                (folder / "cmdline").write_text(argv)
            with patch.object(marcopolo, "PROC", Path(tmp)):
                found = [marcopolo.check_process(n)[0] for n in
                         ("bot.py", "nginx", "prometheus-node-exporter", "prometheus-node-agente", "zumbi", "outro")]
            self.assertEqual(found, [True, True, True, False, False, False])

    def test_failing_check_does_not_break_the_others(self):
        found = marcopolo.run_checks([{"type": "tcp", "name": "a", "target": "127.0.0.1:1"},
                                   {"type": "http", "name": "b", "target": "http://127.0.0.1:1"}])
        self.assertEqual([found["a"][0], found["b"][0]], [False, False])

    def test_email_never_sends_password_without_tls(self):
        event = {"ok": False, "text": "s1 caiu", "by": "s2", "time": 0}
        channel = {"type": "email", "host": "h", "from": "a@x.test", "to": "b@x.test", "user": "u", "password": "p"}
        with patch.object(marcopolo.smtplib, "SMTP") as smtp:
            server = smtp.return_value
            marcopolo.send({**channel, "port": 25}, event)
            server.login.assert_not_called()
            marcopolo.send({**channel, "port": 587}, event)
            calls = [c[0] for c in server.method_calls]
            self.assertLess(calls.index("starttls"), calls.index("login"))
            self.assertEqual(server.send_message.call_count, 2)
            self.assertTrue(server.starttls.call_args.kwargs["context"].check_hostname)
        with patch.object(marcopolo.smtplib, "SMTP_SSL") as smtp:
            marcopolo.send({**channel, "port": 465}, event)
            self.assertTrue(smtp.call_args.kwargs["context"].check_hostname)


class Api(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        marcopolo.log.disabled = True
        self.app = marcopolo.MarcoPolo(tmp.name)
        self.cfg = {**self.app.cfg, "name": "s2", "peers": [{"name": "s1", "url": "http://s1"}]}
        self.app.save_config(self.cfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), marcopolo.make_handler(self.app))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.basic = {"Authorization": "Basic " + base64.b64encode(f"x:{self.cfg['password']}".encode()).decode()}
        self.bearer = {"Authorization": f"Bearer {self.cfg['token']}"}

    def call(self, method, path, data=None, headers=None, kind="application/json"):
        body = None if data is None else json.dumps(data).encode()
        request = Request(self.url + path, body, {"Content-Type": kind, **(headers or {})}, method=method)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except HTTPError as error:
            with error:
                return error.code, error.read()

    def test_status_is_open_and_has_no_secrets(self):
        code, body = self.call("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertNotIn(self.cfg["token"].encode(), body)
        self.assertEqual(self.call("GET", "/")[0], 200)

    def test_config_page_offers_every_type(self):
        page = (marcopolo.WEB / "config.html").read_text(encoding="utf-8")
        for kind in ("docker", *marcopolo.CHECKS, *marcopolo.CHANNEL_FIELDS):
            self.assertIn(f"\n    {kind}: [", page)

    def test_config_needs_password(self):
        for method, path in (("GET", "/config"), ("GET", "/api/config"), ("PUT", "/api/config")):
            data = self.cfg if method == "PUT" else None
            self.assertEqual(self.call(method, path, data)[0], 401)
            self.assertEqual(self.call(method, path, data, self.basic)[0], 200)
        self.assertEqual(self.call("PUT", "/api/config", self.cfg, self.basic, "text/plain")[0], 415)

    def test_invalid_config_is_rejected_and_old_one_kept(self):
        bad = [
            {"name": ""}, {"interval": "30"}, {"timeout": 31}, {"port": 0}, {"token": ""},
            {"peers": [{"name": "s2", "url": "http://x"}]}, {"peers": [{"name": "s3", "url": "file:///etc"}]},
            {"checks": [{"type": "tcp", "target": "sem-porta"}]}, {"checks": [{"type": "rm", "target": "x"}]},
            {"notify": [{"type": "discord"}]}, {"notify": "x"},
        ]
        for change in bad:
            with self.subTest(change=change):
                self.assertEqual(self.call("PUT", "/api/config", {**self.cfg, **change}, self.basic)[0], 400)
        self.assertEqual(self.app.cfg["name"], "s2")

    def test_heartbeat(self):
        beat = {"node": "s1", "checks": {"web": {"ok": True, "detail": "ok"}}, "sees": {"s1": True}, "channels": [],
                "timeout": 90}
        self.assertEqual(self.call("POST", "/api/heartbeat", beat)[0], 401)
        self.assertEqual(self.call("POST", "/api/heartbeat", {**beat, "node": "x"}, self.bearer)[0], 403)
        for broken in ({}, {**beat, "checks": []}, {**beat, "sees": 1}, {**beat, "timeout": "x"}, {**beat, "failing": 1}, {**beat, "checks": {"web": 1}}):
            self.assertEqual(self.call("POST", "/api/heartbeat", broken, self.bearer)[0], 400)
        self.assertEqual(self.call("POST", "/api/heartbeat", beat, self.bearer)[0], 200)
        node = json.loads(self.call("GET", "/api/status")[1])["nodes"][1]
        self.assertEqual((node["name"], node["ok"], node["checks"][0]["name"]), ("s1", True, "web"))


if __name__ == "__main__":
    unittest.main()
