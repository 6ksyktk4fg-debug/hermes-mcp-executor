# hermes-mcp-executor

Serveur MCP (Model Context Protocol) qui expose un agent **Hermes Agent** à des
clients MCP comme Claude (connecteur personnalisé) ou ChatGPT, ainsi que des
endpoints HTTP compagnons (exécution synchrone de tâches, notifications
Telegram, voix STT/TTS).

> ⚠️ **Exemple d'adaptateur, à adapter.** Ce dépôt est un point de départ pour
> brancher votre propre installation Hermes Agent en MCP. Les chemins, ports,
> noms d'hôte et jetons sont tous configurables par variables d'environnement ;
> les valeurs par défaut sont des placeholders génériques. Ne le déployez pas
> tel quel sans revoir la configuration et la sécurité.

## Composants

| Fichier | Rôle |
|---|---|
| `server.py` | Serveur MCP **Streamable HTTP** (ASGI/uvicorn) + middleware d'authentification Bearer. Outils : `run_task`, `submit_brief`, `brief_link`, `deploy_files`. Expose aussi `POST /task` (exécution synchrone) et `GET /health`. |
| `task_http.py` | Petit endpoint HTTP synchrone (loopback, `TASK_HOST`/`TASK_PORT`) qui réutilise la logique d'exécution de `server.py` : `POST /` avec `{"task": ...}` ou `{"notify": ..., "bot": ...}` (notification Telegram via un `bot_registry` externe optionnel). |
| `voice_http.py` | Service voix : `POST /transcribe` (faster-whisper local) et `POST /synthesize` (edge-tts → WAV via ffmpeg), protégés par le même jeton Bearer ; `GET /healthz` ouvert (état du modèle). |
| `hermes-mcp-executor.service` | Exemple d'unité systemd — **adaptez les chemins** à votre installation. |

## Transport MCP

- Protocole : **MCP Streamable HTTP** (SSE), chemin servi à la racine (`/`),
  typiquement monté sur `/mcp` par un reverse proxy / tunnel en frontal.
- L'application ASGI est construite avec `mcp.server.streamable_http_app`
  (`json_response=False`, `stateless_http=False`).
- Pas de mode stdio : le serveur écoute en HTTP sur loopback et TLS est
  terminé en frontal (tunnel type Tailscale funnel ou reverse proxy HTTPS).

## Outils MCP exposés

- **`run_task(task, timeout_seconds)`** — délègue une tâche en langage naturel
  à l'agent Hermes local (`hermes chat -Q`), qui l'exécute avec toute sa
  chaîne d'outils (terminal, fichiers, web…) et renvoie le résultat texte.
- **`submit_brief(title, brief, project, priority)`** — transmet un « brief »
  structuré à l'utilisateur pour validation (stocké par un relais local, qui
  notifie p. ex. sur Telegram). N'exécute rien.
- **`brief_link(...)`** — calcule un lien signé (HMAC, 72 h) qui transmet le
  brief quand l'utilisateur l'ouvre ; aucun effet de bord côté serveur.
- **`deploy_files(project_name, files, dockerfile, port, host_port)`** — écrit
  des fichiers dans un répertoire bac à sable (`HERMES_DEPLOY_BASE/<nom>`),
  construit une image Docker et lance un conteneur avec limites de ressources.

## Prérequis

- Python 3.11+ ; dépendances : `mcp`, `uvicorn` (pour `voice_http.py` :
  `faster-whisper`, `edge-tts`, et `ffmpeg` sur l'hôte).
- Une installation **Hermes Agent** fonctionnelle sur l'hôte : le binaire CLI
  `hermes` (variable `HERMES_BIN`) avec un profil configuré.
- Docker (uniquement si vous utilisez `deploy_files`), et l'utilisateur du
  service dans le groupe `docker`.
- Optionnel : un relais de briefs local (`BRIEF_RELAY_URL`) avec ses fichiers
  de jeton (`RELAY_TOKEN_FILE`) et de clé HMAC (`RELAY_HMAC_FILE`).
- Un tunnel privé ou reverse proxy TLS en frontal (Tailscale funnel, nginx,
  Caddy…) : le serveur n'écoute que sur loopback.

## Installation

```bash
git clone https://github.com/6ksyktk4fg-debug/hermes-mcp-executor.git
cd hermes-mcp-executor
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt  # + faster-whisper edge-tts pour voice_http.py
cp .env.example .env             # éditer les valeurs
# créer le jeton d'accès (dans le dossier du dépôt, ou ailleurs via HERMES_TOKEN_FILE) :
openssl rand -hex 32 > token && chmod 600 token
```

Le code ne lit **pas** le fichier `.env` lui-même (pas de dotenv) : les
variables doivent être **exportées** dans l'environnement du processus, soit
manuellement :

```bash
set -a; . ./.env; set +a
```

soit via systemd (`EnvironmentFile=-/opt/hermes-mcp-executor/.env`, voir
l'unité fournie).

Lancement :

```bash
# MCP (Streamable HTTP) sur 127.0.0.1:20129
python3 server.py

# endpoint HTTP synchrone sur 127.0.0.1:20130 (TASK_HOST/TASK_PORT)
python3 task_http.py

# service voix sur 127.0.0.1:20132
python3 voice_http.py
```

Exposer ensuite via votre tunnel/reverse proxy, p. ex. monté sur `/mcp`,
`/task`, `/voice`. Un exemple d'unité systemd est fourni
(`hermes-mcp-executor.service`) — adaptez `User`, `WorkingDirectory`,
`EnvironmentFile` et `ExecStart`.

## Variables d'environnement

Voir `.env.example` pour la liste complète et les valeurs par défaut.

## Tests

```bash
pip install -r requirements.txt pytest
pytest -q
```

Tests unitaires sur les fonctions pures et le contrôle d'authentification
(aucun accès réseau). La CI (`.github/workflows/ci.yml`) byte-compile tout le
dépôt et lance pytest à chaque push.

## Sécurité

- **Jeton Bearer obligatoire** sur chaque requête (`Authorization: Bearer …`
  ou `?token=`), comparé à temps constant (`hmac.compare_digest`) ; si le
  fichier de jeton est absent ou vide, **toute requête est rejetée** (sauf
  `/health`/`/healthz`). Le jeton est lu depuis `HERMES_TOKEN_FILE` et n'est
  jamais journalisé (filtre de logs qui masque `?token=…`).
- **Loopback uniquement** : n'exposez le service que via un réseau privé /
  tunnel chiffré ; ne le publiez jamais directement sur une interface publique.
- `run_task` donne au client la puissance d'un agent Hermes complet
  (terminal, fichiers, web) : ne partagez le jeton qu'avec des clients de
  confiance.
- `deploy_files` restreint les chemins (pas d'absolu ni de `..`), la taille
  (≤ 1 Mo au total, ≤ 100 fichiers), publie le port sur `127.0.0.1` uniquement
  et impose des limites CPU/mémoire Docker. **Attention** : le Dockerfile est
  fourni par le client et s'exécute au `docker build` — n'acceptez des builds
  que de clients de confiance.
- `GET /health` (server.py) et `GET /healthz` (voice_http.py) sont ouverts
  (sondes de disponibilité, sans donnée sensible).
- Voir `SECURITY.md` pour signaler une vulnérabilité.

## Limites

- Dépend fortement d'une installation Hermes Agent locale ; sans `hermes`
  fonctionnel, `run_task` échoue.
- `submit_brief`/`brief_link` supposent un relais de briefs externe (non
  fourni) ; sans lui, ces outils renvoient une erreur.
- La notification Telegram de `task_http.py` suppose un module `bot_registry`
  externe (optionnel, ignoré si absent).
- Une seule tâche Hermes à la fois par processus (subprocess synchrone) ;
  prévoyez un dimensionnement adapté.

## Licence

MIT — © 2026 VDH. Voir `LICENSE`.
