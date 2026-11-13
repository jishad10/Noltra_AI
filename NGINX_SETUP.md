# Nginx + HTTPS setup for `si.noltra.ai`

This guide puts Nginx in front of the `noltra-ai` Docker container on an AWS EC2
instance and serves it over HTTPS at **https://si.noltra.ai**.

```
Internet ──443/80──▶ Nginx (on the EC2 host) ──127.0.0.1:8001──▶ noltra-ai container
```

The commands assume **Ubuntu** (22.04 / 24.04). Amazon Linux differences are noted
where they matter.

---

## 1. Prerequisites

- The container is already running on the server with `docker compose up -d`, and
  `curl http://localhost:8001/health` returns `{"status":"ok", ...}`.
- You can SSH into the instance.
- You can edit DNS records for `noltra.ai`.

---

## 2. Point the domain at the server

1. **Give the instance a fixed IP.** In the EC2 console, go to **Elastic IPs**, choose
   **Allocate**, then **Associate** it with your instance. Without an Elastic IP, the
   public IP changes every time the instance stops and starts.
2. **Create a DNS record** with your DNS provider (Route 53, Cloudflare, etc.):

   | Type | Name | Value                | TTL |
   | ---- | ---- | -------------------- | --- |
   | A    | `si` | `<your Elastic IP>`  | 300 |

   > **Cloudflare:** set the record to **DNS only** (grey cloud) until the certificate
   > is issued in step 6. After that you can turn the proxy on, as long as SSL mode is
   > **Full (strict)**.

3. Check that it resolves. This can take a few minutes:

   ```bash
   nslookup si.noltra.ai      # should return your Elastic IP
   ```

---

## 3. Open the right ports in the security group

In the instance's **Security group → Inbound rules**:

| Type  | Port | Source              | Why                                 |
| ----- | ---- | ------------------- | ----------------------------------- |
| SSH   | 22   | Your IP only        | Admin access                        |
| HTTP  | 80   | `0.0.0.0/0`, `::/0` | Let's Encrypt check + HTTPS redirect |
| HTTPS | 443  | `0.0.0.0/0`, `::/0` | The API                             |

**Remove any rule that opens port 8001.** Once Nginx is in front, nothing outside
the server should reach the container directly.

---

## 4. Make the container listen on localhost only

In `docker-compose.yml` on the server, the port mapping should be:

```yaml
    ports:
      - "127.0.0.1:${HOST_PORT:-8001}:8001"
```

Then apply it:

```bash
docker compose up -d
curl http://127.0.0.1:8001/health     # still works from the server itself
```

> Docker writes its own iptables rules, which bypass `ufw`. Binding to `127.0.0.1`
> is what actually keeps port 8001 private.

---

## 5. Install Nginx and add the site config

### Install

```bash
sudo apt update
sudo apt install -y nginx
sudo systemctl enable --now nginx
```

> **Amazon Linux 2023:** `sudo dnf install -y nginx && sudo systemctl enable --now nginx`.
> It has no `sites-available` folder, so put the config file in
> `/etc/nginx/conf.d/si.noltra.ai.conf` and skip the symlink step.

### Create the site config

```bash
sudo nano /etc/nginx/sites-available/si.noltra.ai
```

Paste:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name si.noltra.ai;

    # Transcripts and source context are sent inline as JSON and can be large.
    # A chat turn with files carries up to CHAT_MAX_UPLOAD_BYTES (20 MB) of files
    # plus the conversation JSON, so this sits above that limit.
    client_max_body_size 30M;

    location / {
        proxy_pass http://127.0.0.1:8001;
        proxy_http_version 1.1;

        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection        "";

        # LLM calls (chat replies, briefings, analyze-source) can take a while.
        proxy_connect_timeout 10s;
        proxy_send_timeout    300s;
        proxy_read_timeout    300s;
        proxy_buffering       off;
    }
}
```

### Enable it

```bash
sudo ln -s /etc/nginx/sites-available/si.noltra.ai /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default    # optional: removes the "Welcome to nginx" page
sudo nginx -t                                  # must print "syntax is ok" and "test is successful"
sudo systemctl reload nginx
```

Test over plain HTTP before adding SSL:

```bash
curl http://si.noltra.ai/health
```

---

## 6. Add HTTPS with Let's Encrypt (free)

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d si.noltra.ai --redirect -m you@noltra.ai --agree-tos --no-eff-email
```

Certbot:

- gets the certificate,
- adds `listen 443 ssl` and the certificate paths to the config above,
- redirects all HTTP traffic to HTTPS (`--redirect`).

Certificates last 90 days. Certbot installs a timer that renews them automatically.
To check that renewal works:

```bash
sudo certbot renew --dry-run
systemctl list-timers | grep certbot
```

> **Amazon Linux 2023:** `sudo dnf install -y certbot python3-certbot-nginx`. If the
> package isn't found, install it with pip:
> `sudo python3 -m venv /opt/certbot && sudo /opt/certbot/bin/pip install certbot certbot-nginx && sudo ln -s /opt/certbot/bin/certbot /usr/bin/certbot`.

---

## 7. Test it

From your own computer:

```bash
curl https://si.noltra.ai/health
# {"status":"ok","llm_provider":"openai","llm_model":"...","llm_configured":true}

curl -I http://si.noltra.ai/health
# HTTP/1.1 301 Moved Permanently  ->  https://si.noltra.ai/health
```

You can also open **https://si.noltra.ai/docs** in a browser.

Finally, tell the Main Backend to use the new address for this AI service
(`https://si.noltra.ai`), with the same `x-ai-actions-secret` as before.

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
| ------- | ------------ | --- |
| `curl` times out from outside | Security group doesn't allow 80/443, or DNS points elsewhere | Check step 3; run `nslookup si.noltra.ai` |
| `502 Bad Gateway` | Container is down or not on `127.0.0.1:8001` | `docker ps`, `curl 127.0.0.1:8001/health`, `docker logs noltra-ai` |
| `504 Gateway Timeout` | A request took longer than `proxy_read_timeout` | Increase it in the config, then `sudo systemctl reload nginx` |
| `413 Request Entity Too Large` | Request body is bigger than `client_max_body_size` | Raise it (e.g. `50M`) and reload |
| `411 LENGTH_REQUIRED` from `/api/v1/ai/chat` | A multipart request reached the AI Backend without `Content-Length` (for example `proxy_request_buffering off` with a chunked client body) | Keep Nginx's default request buffering on this location; Main Backend always sends `Content-Length` |
| Certbot: "Timeout during connect" / "unauthorized" | Port 80 is closed, DNS isn't ready yet, or Cloudflare proxy is on | Open port 80, wait for DNS, set Cloudflare to DNS only |
| "Welcome to nginx" page | The default site still answers | Remove `/etc/nginx/sites-enabled/default` and reload |

Useful logs:

```bash
sudo tail -f /var/log/nginx/error.log
sudo tail -f /var/log/nginx/access.log
docker logs -f noltra-ai
```

---

## 9. Deploying a new version

Nginx needs no changes when the app updates:

```bash
docker compose pull
docker compose up -d
```
