# melzo-backend

The server for this project. `main.py` is the entry point; everything else is the packaging
around it.

```
melzo-backend/
├── main.py           # the server (entry point)
├── requirements.txt  # dependencies
├── Dockerfile        # container image
├── render.yaml       # Render blueprint for this folder
└── README.md
```

## Run locally

```bash
cd melzo-backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

The app is `main:app` (FastAPI). The port comes from `PORT`, default 8000; Docker and Render both set it.
The image installs `ffmpeg`, so the container can mux streams.

## Deploy on Render

Point Render at this repository and it picks up `render.yaml`: it builds `melzo-backend/Dockerfile`
with `melzo-backend` as the context and checks `/health`.

## Endpoints

| Route | |
|---|---|
| `GET /health` | `{ok, version}` — the Render health check |
| `GET /api/analyze?url=` | source, title, artist, duration, image, and the qualities |
| `GET /api/proxy?t=&dl=1` | streams a signed address (Range passed through); `dl=1` sends it as an attachment |
| `GET /api/merge?video_id=&format_id=` | merges a video-only format with audio through ffmpeg and returns the mp4 |

## Secrets

`TOKEN_SECRET` signs the proxy tokens: Render generates it (`generateValue: true` in
`render.yaml`); without it the code falls back to a development string, so set it in production.

A `cookies.txt` for `YTDL_COOKIES` is optional and git-ignored — put it in the host's secret files,
never in this repo.

Keys and tokens go in the host's environment variables (Render → Environment), never in this
folder. Locally, put them in `melzo-backend/.env`, which is git-ignored; list the names only in a
`.env.example`.
