<div align="center">

# MarcoPolo

**Servers that keep an eye on each other.**<br>
One calls "Marco", the others expect a "Polo". When the answer stops, you get a message.

[![Tests](https://github.com/PgLESv/MarcoPolo/actions/workflows/test.yml/badge.svg)](https://github.com/PgLESv/MarcoPolo/actions/workflows/test.yml)
[![Docker image](https://img.shields.io/docker/v/pglesv/marcopolo?label=docker&sort=semver)](https://hub.docker.com/r/pglesv/marcopolo)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-0e5a6b)

<img src="docs/status.jpg" width="720" alt="Status page showing two servers, venice and beijing, with every check up">

</div>

Run the same small program on two or more servers. Each one checks its own containers, programs and connections, and sends the result to the others every 30 seconds. If something breaks, or a whole server goes silent, another server tells you on **Discord**, by **email** or through a **webhook**.

```mermaid
flowchart LR
    A[Server 1] <-- "heartbeat every 30 s<br>over Tailscale" --> B[Server 2]
    B <--> C[Server 3, optional]
    A <--> C
    A & B & C --> D([Discord, email, webhook])
```

- **No central server.** Every node watches all the others, so there is no single point of failure.
- **One alert, not three.** Servers that share a channel agree on who posts. If that one dies, the next takes over.
- **Nothing gets lost.** Alerts wait on disk while the internet is down and are sent later with the original time.
- **Status page, settings page and API** on every server.
- **No dependencies.** Plain Python, or a Docker image for amd64 and arm64.

> The web pages and the alerts are in Portuguese for now.

## Quick start

The servers need a private network between them. MarcoPolo uses [Tailscale](https://tailscale.com), which is free for personal use. Pick one option **on each server**; they can be mixed.

| | Use it when | What joins the Tailscale network |
|---|---|---|
| **A. Built-in Tailscale** | the server has no Tailscale and you want it only for MarcoPolo | only the MarcoPolo container |
| **B. Tailscale on the server** | the server already runs Tailscale or another VPN | the whole server |
| **C. systemd or source** | you do not use Docker | the whole server |

### A. Docker with built-in Tailscale

```sh
mkdir marcopolo && cd marcopolo
curl -fsSL -o compose.yaml https://raw.githubusercontent.com/PgLESv/MarcoPolo/main/compose.tailscale.yaml
docker compose up -d
docker compose logs -f | grep login.tailscale.com
```

Open the link that appears and approve the machine. Its name is `marcopolo-` plus the name of the server. Then get its address and the password of the settings page:

```sh
docker compose exec marcopolo tailscale ip -4
sudo grep password data/config.json
```

### B. Docker, with Tailscale already on the server

```sh
mkdir marcopolo && cd marcopolo
curl -fsSL -O https://raw.githubusercontent.com/PgLESv/MarcoPolo/main/compose.yaml
docker compose up -d
tailscale ip -4
sudo grep password data/config.json
```

### C. systemd or source

<details>
<summary>Show the commands</summary>

```sh
git clone https://github.com/PgLESv/MarcoPolo.git && cd MarcoPolo
sudo useradd --system marcopolo
sudo usermod -aG docker marcopolo   # only to check containers
sudo mkdir -p /opt/marcopolo && sudo cp -r marcopolo.py web /opt/marcopolo/
sudo cp marcopolo.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now marcopolo
sudo grep password /var/lib/marcopolo/config.json
```

Or run it straight from the source, with data in `./data`:

```sh
python3 marcopolo.py
```

</details>

### Connect the servers

From a device on the same Tailscale network, open `http://100.x.y.z:8765/config` for each server. Any user name works; the password is the one you just printed.

1. Copy the **Token da rede** (network token) from the first server to all the others.
2. Under **Outros servidores** (other servers), add the name and the address (`http://100.x.y.z:8765`) of every other server. The name must match the one set over there.
3. Choose what to check under **O que checar aqui**, and where to post under **Onde avisar**.

For a third server, do the same: it lists the other two, and they list it.

To see it working, stop a container you do not need and wait for the alert.

## Tailscale in detail

Tailscale gives each machine a private `100.x.y.z` address and encrypts the traffic between them. It opens no port on your router. MarcoPolo finds that address and listens **only** on it, so its pages are not on the internet.

### What option A changes on your server

Nothing outside the container. Tailscale runs inside the MarcoPolo container, with a network of its own:

- the server gets no new network interface, route, DNS or firewall rule;
- your other services are not visible on the Tailscale network, and the server cannot reach it either;
- the login is kept in `data/tailscale`, so updates keep the same address and never ask again.

It needs `/dev/net/tun`. Some cheap VPS types (LXC, OpenVZ) do not offer it; if the container fails to start because of that, use option B or ask your provider to enable TUN.

Because the container has its own network, `localhost` in a check means the container, not the server. To check a port of the server, use `host.docker.internal`, for example `host.docker.internal:5432`. A service that listens only on `127.0.0.1` cannot be reached this way, and a firewall on the server may block it. Check those by container or program name.

### Options for the built-in Tailscale

All optional. Put them in a `.env` file next to `compose.yaml` and run `docker compose up -d`.

| Variable | Use |
|---|---|
| `TS_AUTHKEY` | Join without opening a link, using an [auth key](https://login.tailscale.com/admin/settings/keys). You can remove it after the first start. |
| `TS_EXTRA_ARGS` | More options for `tailscale up`, such as `--advertise-tags=tag:marcopolo` |
| `TZ` | Time zone, `America/Sao_Paulo` by default |

### Do this once: stop the login from expiring

Tailscale logs machines out after about 180 days. For a monitor, that looks exactly like a dead server. In the [admin console](https://login.tailscale.com/admin/machines), open the menu of each server and choose **Disable key expiry**. Machines with a tag do not expire.

### Installing Tailscale on the server (options B and C)

```sh
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --accept-dns=false
```

Only traffic to `100.x.y.z` goes through it; your sites and containers keep their normal route. `--accept-dns=false` leaves the DNS of the server alone.

One thing to know: services that listen on every address, such as SSH or a database, also become reachable **from your own Tailscale devices**, even with `ufw` on. The rule below prevents that.

### Allow only the MarcoPolo port

In **Access controls** of the admin console. This is for a new account; if you already have rules, merge it with them and remove the one that allows everything.

```json
{
  "tagOwners": { "tag:marcopolo": ["autogroup:admin"] },
  "grants": [
    { "src": ["tag:marcopolo", "autogroup:member"], "dst": ["tag:marcopolo"], "ip": ["tcp:8765"] }
  ]
}
```

Then tag the servers: `TS_EXTRA_ARGS=--advertise-tags=tag:marcopolo` in option A, or `sudo tailscale up --accept-dns=false --advertise-tags=tag:marcopolo` in the others.

### Without Tailscale

Any private network works, such as WireGuard or the internal network of your provider. Use option B or C and put the private IP in `listen`, in `config.json`. Do not expose port 8765 to the internet: it is plain HTTP, and the token and password would travel unencrypted.

## Updating

**Docker**, in the folder of `compose.yaml`:

```sh
docker compose pull && docker compose up -d
```

That is all. Settings, history and the Tailscale login live in `data/`, and settings added by new versions get a default value. You do not need to edit or move files.

**systemd**, in the cloned folder:

```sh
git pull && sudo cp -r marcopolo.py web /opt/marcopolo/ && sudo systemctl restart marcopolo
```

Update one server at a time. Different versions can talk to each other. If one takes more than 90 seconds to come back, the others report it as down.

## Checks

| Type | Page label | Target | Up when |
|---|---|---|---|
| Container | Container Docker | name, or `*` for all | running and not `unhealthy` |
| systemd | Serviço systemd | `nginx.service` | `active` |
| Program | Programa | process or script name | a process with that name exists |
| Page or API | Página ou API | URL | it answers with a status below 400 |
| TCP | Conexão TCP | `address:port` | it accepts the connection |

- With `*`, a container that exited with code 0 counts as finished, and a removed container is forgotten. Add the important ones by name.
- The systemd check does not work from inside Docker. Use a program or TCP check, or option C.

## When it alerts

- **A service** is down after two failed checks in a row. With the default 30 seconds, the alert arrives within about 2 minutes.
- **A server** is down after 90 seconds of silence. With three or more servers, only if none of the others can see it. If the time limits differ between two servers, the longer one counts.
- **Repeated alerts** are rare: if the server that posts dies, the next one may repeat a recent alert.
- **With only two servers**, if just the link between them breaks, each one reports the other as down. A third server solves this.

## Good to know

**An alert did not arrive.** The status page shows when a channel is failing, starting from the first alert that could not be sent. The reason is in the log: `docker compose logs marcopolo` or `journalctl -u marcopolo`.

**Backup.** Keep `config.json` (in `data/` or `/var/lib/marcopolo/`). It contains passwords, so keep it out of git.

**Changing the token.** Save the new one on every server within 90 seconds. While they differ, the servers reject each other's data and then report each other as down.

## API

| Route | Authentication | Use |
|---|---|---|
| `GET /api/status` | none | state of every server |
| `GET /api/config`, `PUT /api/config` | Basic (password) | read or replace all the settings |
| `POST /api/heartbeat` | Bearer (token) | used between servers |

The webhook receives `{"node", "check", "ok", "text", "time", "by"}`. `check` is `null` when the whole server is down.

## Security

- The status page has no password: whoever can reach the port sees the names of your services. To publish it, expose only `/`, `/style.css` and `/api/status` in your proxy.
- Access to the Docker socket is equal to root on the server. If you do not check containers, remove that line from the compose file.
- Email needs a valid certificate on the SMTP server. Port 25 is not encrypted, so the password is never sent through it.
- `config.json` can be read only by its owner.

## Development

```sh
python3 -m unittest
```

On every push, GitHub Actions runs these tests on Python 3.9 and 3.14 and then installs MarcoPolo on real Linux machines: with systemd, with Docker, and with the built-in Tailscale on a private network ([linux_test.py](.github/linux_test.py)). It takes services and servers down and checks the alerts. Do not run that file on your own server, since it changes the machine.

A tag such as `v1.2.0` publishes the image to Docker Hub, once the tests pass.
