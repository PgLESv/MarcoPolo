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
    A[Server 1] <--> B[Server 2]
    A & B --> D([Discord, email or webhook])
```

- **No central server.** Every node watches all the others, so there is no single point of failure.
- **One alert, not three.** Servers that share a channel agree on who posts. If that one dies, the next takes over.
- **Nothing gets lost.** Alerts wait on disk while the internet is down and are sent later with the original time.
- **Status page, settings page and API** on every server.
- **No dependencies.** Plain Python, or a Docker image for amd64, arm64 and 32-bit ARM (armv7).

> The web pages and the alerts are in Portuguese for now.

## Quick start

The servers need a private network between them. MarcoPolo uses [Tailscale](https://tailscale.com), which is free for personal use. Pick one option **for each server**; they can be mixed.

| | Use it when | What joins the Tailscale network |
|---|---|---|
| **[A. Built-in Tailscale](#a-docker-with-built-in-tailscale)** | the server has no Tailscale, or uses it for something else | only the MarcoPolo container |
| **[B. Tailscale on the server](#b-docker-with-tailscale-on-the-server)** | the server already runs Tailscale or another VPN | the whole server |
| **[C. systemd or source](#c-systemd-or-source)** | you do not use Docker | the whole server |

Then [connect the servers](#connect-the-servers) and [test an alert](#test-it).

### A. Docker with built-in Tailscale

You need Docker with Compose on the server, and a Tailscale account. You do not install Tailscale on the server.

**1. Prepare your Tailscale account** (once)

Open [Access controls](https://login.tailscale.com/admin/acls), go to the JSON editor and save this. It creates the tag used below and lets the servers reach each other only on the MarcoPolo port.

```json
{
  "tagOwners": { "tag:marcopolo": ["autogroup:admin"] },
  "grants": [
    { "src": ["tag:marcopolo", "autogroup:member"], "dst": ["tag:marcopolo"], "ip": ["tcp:8765"] }
  ]
}
```

> [!WARNING]
> This replaces the default rule, which lets every device reach every other one. If you already use Tailscale, merge it with your own rules instead.

**2. Create one key for each server**

Open [Settings > Keys](https://login.tailscale.com/admin/settings/keys) and select **Generate auth key**:

| Setting | Value | Why |
|---|---|---|
| Reusable | off | each key works for one server only |
| Ephemeral | off | otherwise the server is removed from your network when it goes offline |
| Tags | `tag:marcopolo` | applies the rule above, and the login never expires |

Copy the key right away, because it is shown only once.

**3. Start MarcoPolo on the server**

```sh
mkdir marcopolo && cd marcopolo
curl -fsSL -o compose.yaml https://raw.githubusercontent.com/PgLESv/MarcoPolo/main/compose.tailscale.yaml
nano .env
```

Put this in the `.env` file, with your key:

```ini
TS_AUTHKEY=tskey-auth-...
TS_EXTRA_ARGS=--advertise-tags=tag:marcopolo
```

```sh
chmod 600 .env
docker compose up -d
```

**4. Get the address and the password**

Wait about 15 seconds, then:

```sh
docker compose exec marcopolo tailscale ip -4
sudo grep password data/config.json
```

In [Machines](https://login.tailscale.com/admin/machines) you should now see `marcopolo-` plus the name of the server, with the tag.

Repeat steps 2 to 4 on the other servers, then [connect them](#connect-the-servers).

<details>
<summary>Prefer a login link to a key?</summary>

Leave `TS_AUTHKEY` empty and look for the link in the log:

```sh
docker compose logs | grep login.tailscale.com
```

Open it with **your** account. The container joins the network of whoever approves it.

</details>

### B. Docker, with Tailscale on the server

If the server does not run Tailscale yet:

```sh
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --accept-dns=false
```

Only traffic to `100.x.y.z` goes through it; your sites and containers keep their normal route, and `--accept-dns=false` leaves the DNS of the server alone.

```sh
mkdir marcopolo && cd marcopolo
curl -fsSL -O https://raw.githubusercontent.com/PgLESv/MarcoPolo/main/compose.yaml
docker compose up -d
tailscale ip -4
sudo grep password data/config.json
```

> [!WARNING]
> In options B and C, services that listen on every address, such as SSH or a database, also become reachable from your other Tailscale devices, even with `ufw` on. To allow only MarcoPolo, use the rule from option A, step 1, and join with `sudo tailscale up --accept-dns=false --advertise-tags=tag:marcopolo`. With that rule SSH over Tailscale stops working, so keep another way into the server.

Without a tag, [turn off the login expiry](#stop-the-login-from-expiring).

### C. systemd or source

Install Tailscale on the server as in option B, then:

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

### Connect the servers

The pages open only from a device on the same Tailscale network. [Install Tailscale](https://tailscale.com/download) on your computer or phone, sign in with the same account, and open `http://100.x.y.z:8765/config` for each server. Any user name works; the password is the one you printed.

Each server has to know the others. With two servers, for example:

| Field | On `home` (100.64.0.1) | On `cloud` (100.64.0.2) |
|---|---|---|
| **Nome** (name) | `home` | `cloud` |
| **Token da rede** (network token) | copy this one | paste it here |
| **Outros servidores** (other servers): Nome | `cloud` | `home` |
| **Outros servidores**: Endereço (address) | `http://100.64.0.2:8765` | `http://100.64.0.1:8765` |

Then choose what to check under **O que checar aqui** and where to post under **Onde avisar**, and save with **Salvar**.

For Discord, create the webhook in the channel settings, under Integrations, and paste its URL. Use the same one on every server: only one of them posts each alert.

A third server works the same way: it lists the other two, and they list it.

### Test it

1. Open `http://100.x.y.z:8765/` on any server. It should say **Tudo funcionando** (everything is working) and list all of them.
2. Stop a container you are checking and do not need. The alert arrives within about 2 minutes, and another one when you start it again.
3. Stop MarcoPolo on one server with `docker compose stop`. The other one reports it after about 90 seconds. Start it again with `docker compose start`.

### Watching a machine that belongs to someone else

You and a friend can watch each other's machines, even if theirs already uses Tailscale with another account. With option A, only the container joins **your** network. Their own Tailscale keeps working as before.

1. You do steps 1 and 2 of option A, and send them a key in private.
2. They do steps 3 and 4 on their machine, and send you the address and the password.
3. You connect both servers from your computer.

They cannot open the pages, because their computer is not on your network. To allow it, add `"autogroup:shared"` to `src` in the rule and use **Share** on the machine, in [Machines](https://login.tailscale.com/admin/machines).

Both sides see the status of all servers, including the names of the services. Alert channels and page passwords are not sent to the other servers. Prefer a machine that stays on: each time it sleeps, you get an alert, and nobody is watching yours.

## Tailscale in detail

Tailscale gives each machine a private `100.x.y.z` address and encrypts the traffic between them. It opens no port on your router. MarcoPolo finds that address and listens **only** on it, so its pages are not on the internet.

### What option A changes on your server

Nothing outside the container. Tailscale runs inside the MarcoPolo container, with a network of its own:

- the server gets no new network interface, route, DNS or firewall rule;
- your other services are not visible on the Tailscale network, and the server cannot reach it either;
- the server can run its own Tailscale, on the same account or on another one;
- the login is kept in `data/tailscale`, so updates keep the same address and never ask again.

Because the container has its own network, `localhost` in a check means the container, not the server. To check a port of the server, use `host.docker.internal`, for example `host.docker.internal:5432`. A service that listens only on `127.0.0.1` cannot be reached this way, and a firewall on the server may block it. Check those by container or program name.

### Settings of the built-in Tailscale

They go in the `.env` file. Run `docker compose up -d` after changing it.

| Variable | Use |
|---|---|
| `TS_AUTHKEY` | Key used to join. You can remove it after the first start. |
| `TS_EXTRA_ARGS` | More options for `tailscale up`, such as the tag |
| `TZ` | Time zone, `America/Sao_Paulo` by default |

### Stop the login from expiring

Machines with a tag do not expire. The others are logged out after 180 days, and for a monitor that looks exactly like a dead server. In [Machines](https://login.tailscale.com/admin/machines), open the menu of each server and select **Disable key expiry**.

### If something does not work

Start with the log: `docker compose logs --tail 50 marcopolo`.

| What you see | What to do |
|---|---|
| The server is not in Machines | The key was already used or has expired. Create another, change `.env` and run `docker compose up -d`. |
| `requested tags ... are invalid or not permitted` | Save the rule from option A, step 1, and check that the key has the tag. |
| `Tailscale não encontrado` keeps repeating | The container has not joined yet. Look for a login link or an error just before it. |
| The page does not open | Turn on Tailscale on your computer, with the same account as the servers. |
| `Aguardando o primeiro contato` (waiting for the first contact) | Look for `Heartbeat para ... falhou` in the log of the **other** server: 401 means a different token, 403 means its name is not registered here, and a timeout means a wrong address or a blocked port. |
| The container does not start and mentions `/dev/net/tun` | Some cheap VPS types (LXC, OpenVZ) do not offer it. Ask the provider to enable TUN, or use option B. |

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
- Avoid `*` if containers are stopped on purpose, such as game servers managed by a panel. Each stop would become an alert.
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
