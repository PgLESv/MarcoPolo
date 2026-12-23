# Pinger

Dois ou mais servidores que vigiam uns aos outros pelo Tailscale. Cada um roda o mesmo programa:

1. checa seus containers, programas e conexões;
2. envia o resultado aos outros a cada 30 segundos (heartbeat);
3. avisa no Discord, por email ou webhook quando algo do outro cai, ou quando o outro para de enviar.

Precisa só de Python 3.9 ou mais novo, sem dependências.

## Instalar

Em cada servidor:

```sh
git clone https://github.com/PgLESv/Pinger.git && cd Pinger
```

Depois, escolha uma forma. A primeira execução cria `config.json` com um token e uma senha aleatórios.

**Docker**

```sh
docker compose up -d --build
sudo grep password data/config.json
```

**systemd**

```sh
sudo useradd --system pinger
sudo usermod -aG docker pinger   # só se for checar containers
sudo mkdir -p /opt/pinger && sudo cp -r pinger.py web /opt/pinger/
sudo cp pinger.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now pinger
sudo grep password /var/lib/pinger/config.json
```

**Direto do código**

```sh
python3 pinger.py          # dados em ./data
```

## Conectar os servidores

Abra `http://IP-DO-TAILSCALE:8765/config` em cada servidor (qualquer usuário, senha do `config.json`):

1. copie o **token** do primeiro para os demais;
2. em **Outros servidores**, cadastre o nome e o endereço de cada um dos outros;
3. escolha o que checar e onde avisar.

Para um terceiro servidor, repita: ele cadastra os dois, e os dois cadastram ele.

O status fica em `http://IP-DO-TAILSCALE:8765/`, igual em qualquer servidor.

## Manter

**Atualizar:** um servidor por vez, sem mexer na configuração. Se levar mais de 90 s, os outros avisam que ele parou.

```sh
git pull
docker compose up -d --build                                                       # Docker
sudo cp -r pinger.py web /opt/pinger/ && sudo systemctl restart pinger             # systemd
```

**Backup:** guarde o `config.json` (em `data/` ou `/var/lib/pinger/`). Ele tem senhas, então não o coloque no git. O `state.json` é recriado sozinho.

**Trocar o token:** salve o novo em todos os servidores em menos de 90 s. Enquanto forem diferentes, um recusa os dados do outro e, depois desse tempo, avisa que ele parou.

**Aviso que não chega:** a página de status mostra quando um destino está falhando, a partir do primeiro aviso que não saiu. O motivo está no log: `docker compose logs pinger` ou `journalctl -u pinger`.

## Checagens

| Tipo | Alvo | Está bem quando |
|---|---|---|
| Container | nome, ou `*` para todos | está rodando e não está `unhealthy` |
| systemd | `nginx.service` | está `active` |
| Programa | nome do processo ou script | existe um processo com esse nome |
| Página ou API | URL | responde sem erro (abaixo de 400) |
| TCP | `endereço:porta` | aceita conexão |

- Com `*`, um container que terminou com código 0 conta como concluído, e um container removido deixa de ser vigiado. Para os importantes, cadastre o nome.
- Rodando em Docker, a checagem systemd não funciona. Use "Programa" ou TCP, ou instale o Pinger pelo systemd.

## Como decide avisar

- **Serviço:** duas falhas seguidas. Com o intervalo de 30 s, o aviso sai em até uns 2 minutos.
- **Servidor:** 90 s sem heartbeat. Se o tempo limite for diferente entre dois servidores, vale o maior. Com três ou mais, só conta como queda se nenhum outro ainda o vê.
- **Sem repetição:** se vários usam o mesmo destino, avisa o primeiro em ordem alfabética. Se ele cair, o seguinte assume, e um aviso recente pode sair repetido.
- **Sem internet:** o aviso fica guardado e é enviado, com o horário original, quando a conexão voltar.
- **Com só dois servidores**, se apenas a ligação entre eles cair, cada um avisa que o outro parou. Um terceiro resolve isso.

## API

| Rota | Autenticação | Uso |
|---|---|---|
| `GET /api/status` | nenhuma | estado de todos os servidores |
| `GET /api/config`, `PUT /api/config` | Basic (senha) | ler ou trocar a configuração inteira |
| `POST /api/heartbeat` | Bearer (token) | usada entre os servidores |

O webhook recebe `{"node", "check", "ok", "text", "time", "by"}`; `check` é `null` quando o servidor inteiro caiu.

## Segurança

- Por padrão só escuta no IP do Tailscale. A página de status não pede senha: quem alcança a porta vê os nomes dos serviços.
- Para publicar o status na internet, exponha apenas `/`, `/style.css` e `/api/status` no seu proxy.
- Acesso ao socket do Docker equivale a root no servidor. Sem checagem de containers, remova a linha do `compose.yaml`.
- O envio de email exige um certificado válido no servidor SMTP. A porta 25 não é criptografada, por isso a senha nunca é enviada por ela.
- `config.json` guarda senhas e só o dono pode ler.

## Testes

```sh
python3 -m unittest
```

A cada envio, o GitHub Actions roda esses testes no Python 3.9 e no 3.14. Também instala o Pinger por systemd e por Docker em um Linux real, derruba serviços e servidores e confere os avisos ([linux_test.py](.github/linux_test.py)). Esse segundo teste altera a máquina: não rode no seu servidor.
