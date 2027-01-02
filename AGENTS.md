# For anyone, or any agent, working on a server that runs Ad Bandit

Ad Bandit is a separate product. It shares nothing with other projects on the same server: it has its
own folder, containers, network, database and settings.

- Everything it owns is in this folder or in the Docker Compose project `adbandit`.
- When working on another project, do not change, restart or reuse anything here.
- When working on Ad Bandit, do not change anything outside this folder and that Compose project. Never
  run commands that affect all of Docker, such as `docker system prune`.
- `private/` holds secrets. Do not read, print or commit it.
- The `adbandit_database` volume holds customer data. Never run `docker compose down --volumes`.
- The page on port 8710 signs in without a password. It must stay on 127.0.0.1, reached through SSH.
  Never point a web server at it. The page on port 8711 has a sign-in and is the public one.

On a shared server, `deploy/create-user.sh` gives Ad Bandit its own limited user and its own Docker. Run
everything through it, as root, by putting `as-adbandit` in front: `as-adbandit docker compose ps`.
The limits are in `/etc/systemd/system/user-2901.slice.d/limits.conf`.

Start or update: `docker compose up -d --build`. Status: `docker compose ps`.
Make it public: run `deploy/go-public.sh`, then follow what it prints. `deploy/nginx.example.conf` is a
starting point for the web server. Invite someone, or reset a password:
`docker compose run --rm web adbandit-admin invite <email>`.
Open the private page from your own computer: `ssh -L 8000:127.0.0.1:8710 <server>`, then http://localhost:8000.
