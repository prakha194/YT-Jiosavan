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

## Secrets

Keys and tokens go in the host's environment variables (Render → Environment), never in this
folder. Locally, put them in `melzo-backend/.env`, which is git-ignored; list the names only in a
`.env.example`.
