# Deploying

## Docker (recommended)

```bash
cp .env.example .env     # fill it in
docker compose up -d --build
docker compose logs -f
```

Data lives in the `data` volume. Update:

```bash
git pull && docker compose up -d --build
```

Running batches are saved on stop and continue afterwards.

With MongoDB on the same server: set `MONGO_URI=mongodb://mongo:27017` in `.env`
and start with `docker compose --profile mongo up -d --build`.

## Heroku

The disk is wiped at every restart (at least once a day), so use `MONGO_URI`
(a free MongoDB Atlas cluster is enough). Without it the library comes back from
the Telegram backup, but an unfinished queue is lost, and so are the API keys of
your programs (a backup never carries them).

```bash
heroku create --stack container
heroku config:set API_ID=… API_HASH=… BOT_TOKEN=… OWNER_ID=… STORAGE_CHAT=… \
  MONGO_URI=… ADMIN_PASSWORD=… TRUST_PROXY=true HEAVY_SLOTS=1
git push heroku main
```

Or use the deploy button in the README after filling in your repository.

## A server without Docker

```bash
sudo apt install python3 python3-venv ffmpeg      # Python 3.11 or newer
sudo useradd --system --no-create-home --home-dir /opt/telebatch telebatch
sudo git clone <your repository> /opt/telebatch
cd /opt/telebatch
sudo python3 -m venv .venv && sudo .venv/bin/pip install -r requirements.txt
sudo cp .env.example .env          # fill it in
sudo mkdir -p data && sudo chown -R telebatch data && sudo chown telebatch .env && sudo chmod 600 .env
sudo cp deploy/telebatch.service /etc/systemd/system/
sudo systemctl enable --now telebatch
journalctl -u telebatch -f
```

## HTTPS

The dashboard has no TLS of its own. Put a proxy in front and set
`TRUST_PROXY=true`. Caddy needs two lines:

```caddy
bot.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

nginx: switch buffering off for the live view.

```nginx
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 120s;
}
```

## Moving to another server

1. `/backup` on the old one.
2. Stop the old bot. Two bots with one token disturb each other.
3. Start the new one with the same settings and an empty data folder. It restores
   the pinned backup by itself and, with MongoDB, fetches what is newer. Settings
   changed with `/control` or on the *Settings* page travel with the database.

Merging two libraries: reply to a backup file with `/restore`. It only adds.

## One instance only

Run exactly one copy per bot token and database. The scheduler keeps its state in
memory; a second copy would work on the same queue. On Heroku keep *preboot* off: with
it the new dyno starts while the old one still runs, and would resume the old one's
queue.
