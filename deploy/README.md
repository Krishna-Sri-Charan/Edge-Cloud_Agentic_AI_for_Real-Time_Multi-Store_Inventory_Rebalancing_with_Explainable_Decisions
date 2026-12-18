# Deploying the cloud service

Only `cloud_service` goes to the cloud. The edge nodes and the dashboard stay on your
laptop and talk to it over HTTPS - that split is the point of the architecture.

## Before you deploy

Commit the trained model so the deployed service does not fall back to the moving average:

```bash
python -m simulation.generate_data
python -m ml_models.train_forecaster
git add -f ml_models/artifacts/forecaster.joblib ml_models/artifacts/forecaster_meta.json
git commit -m "add trained forecaster"
```

The artifact is a few hundred KB. Without it the service still starts and still works -
it just forecasts with a seasonal moving average and says so on `/health`.

## Option 1 - Render (blueprint, no Docker)

1. Push the repo to GitHub.
2. Render -> **New +** -> **Blueprint** -> select the repo. It reads `deploy/render.yaml`.
3. Set `API_KEY` in the dashboard if you want authentication (optional).
4. Wait for the build, then check `https://<your-service>.onrender.com/health`.

## Option 2 - Railway / Heroku

Copy `deploy/Procfile` to the repository root, or set the start command manually:

```
uvicorn cloud_service.main:app --host 0.0.0.0 --port $PORT
```

## Option 3 - Docker (any host, or locally)

```bash
docker build -f deploy/Dockerfile -t inventory-cloud .
docker run -p 8000:8000 -e API_KEY=secret123 inventory-cloud
```

## Pointing your laptop at the deployed service

```bash
export CLOUD_URL=https://your-service.onrender.com
export API_KEY=secret123            # only if you set one
python -m edge_service.main --store-id S1
streamlit run dashboard/app.py
```

Or put both values in `.env` and they are picked up automatically.

## Checks after deploying

```bash
curl $CLOUD_URL/health          # forecaster_trained should be true
curl $CLOUD_URL/api/v1/config   # stores and thresholds
open  $CLOUD_URL/docs           # interactive API documentation
```

## Things that catch people out

| Symptom | Cause |
|---|---|
| `forecaster_trained: false` | the `.joblib` was not committed - `.gitignore` needs the `!` exception, already included |
| 401 on every edge tick | `API_KEY` set on the server but not in your local `.env` |
| First request takes 30 s | free instance waking from sleep; harmless, the edge retries |
| Coordinator never issues transfers | it waits for **all** stores to report - start all three edges |
| Build fails on LightGBM | remove it from `requirements.txt`; the code falls back to scikit-learn |
