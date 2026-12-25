# Set up a real server

You need a small server with Docker, and a web address for it. One process is enough, because the portal keeps its data in one SQLite file.

1. Copy `.env.example` to `.env`. Set `WF_BASE_URL` to the `https://` address and `WF_SECRET` to the output of `python -m app.manage new-secret`. Keep a copy of the secret somewhere safe, because the saved QuickBooks sign-in can't be read without it.
2. Put your real products, prices and stores in a folder shaped like `demo/`. Keep that folder out of this repository.
3. Load the folder, then make the owner's sign-in link:

   ```sh
   docker compose build
   docker compose run --rm -v /path/to/your/folder:/setup:ro portal python -m app.manage setup /setup
   docker compose run --rm portal python -m app.manage add-user "Their Name" their-email
   docker compose up -d
   ```

4. Point an HTTPS tunnel or proxy at port 8000. The container only listens on the server itself, so nothing else can reach it.
5. Open the owner's link on their phone and add a passkey.

If a proxy sits in front, set `WF_CLIENT_IP_HEADER` to the header it puts the visitor's address in. Do this only when the portal can't be reached any other way, because a visitor could fake that header.

## Backups

```sh
docker compose exec portal python -m app.manage backup /data/backups
```

This makes one zip with the database, photos and shared files, and it's safe while the portal runs. Schedule it daily and copy the zip somewhere else. It has customer details in it, so keep it private. The `.env` file isn't included.

To restore, start with an empty data folder:

```sh
python -m app.manage restore portal-20270301-060000.zip
```

Everyone signs in again afterward. Try a restore once before you rely on it.

## If something's wrong

- **Someone lost their phone:** remove them under Settings, Team, or run `python -m app.manage new-link their-email`.
- **An invoice or email is stuck:** it shows up under Needs you with the reason. Nothing is lost while QuickBooks or email is down.
- **Moving to a new version:** back up, pull, then `docker compose up -d --build`. Database changes apply by themselves.
