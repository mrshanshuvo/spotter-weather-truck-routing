# Spotter Weather-Aware Truck Routing (`ASM-0008`)

Full-stack React + Django web app for the **Spotter Labs Full Stack Developer** assessment.

> **Status:** Deployed live and verified end-to-end.
> - **Frontend (Vercel):** https://spotter-weather-truck-routing-weld.vercel.app
> - **Backend (Render):** https://spotter-weather-truck-routing-api.onrender.com (health: `/api/health/`)

## Features Implemented

### Backend (`backend/`) — Django 5 + DRF + Gunicorn
- Geocoding via Nominatim (with automatic Photon fallback when cloud IPs are challenged, plus direct `"lat, lon"` input) with 24h caching.
- 3-route generation via OSRM (`alternatives=3`) with deterministic perpendicular waypoint fallbacks when fewer than 3 alternatives are returned.
- Polyline checkpoint sampling at `10` / `25` / `50` miles with proportional ETA calculation.
- Batched Open-Meteo hourly forecast fetching (`forecast_days=4`, `wind_speed_10m` mph, `rain` in/hr, `snowfall` in/hr) for **every checkpoint location** (deduplicating only identical coordinates, batched in chunks of 40) aligned to **0–48h from departure UTC hour** with 30-min caching, plus automatic US NWS (`api.weather.gov`) gridpoint fallback if Open-Meteo returns HTTP `429` on shared cloud IPs.
- Complete per-route `weather_series` table (`weather_sampled_points == checkpoint_count`) so **every checkpoint** scrubs dynamically across 0–48h using its own location's forecast.
- Pure, tested risk classification and deterministic ranking engine (`routing/risk.py`).
- Endpoints: `GET /api/health/` and `POST /api/routes/plan/` (DRF validation `400`, upstream errors `502`).

### Frontend (`frontend/`) — React + Vite + Leaflet
- Trip form: origin, destination, departure date/time, load weight (lb), checkpoint spacing (`10` / `25` / `50` mi).
- Interactive Leaflet map showing all 3 routes colored by actual risk level, clickable checkpoint markers, popups (ETA, forecast timestamp, wind/rain/snow, risk reasons including load rules), and route summary cards with Recommended badge & reason.
- **0–48h Weather Heatmap Slider:** Smooth client-side scrubbing aligned to departure time with Play/Pause, ETA vs Forecast mode toggle, Show/Hide Heatmap toggle, and **zero extra API calls** during scrubbing.
- Environment-based API origin via `VITE_API_BASE_URL` (uses Vite `/api` proxy in local dev).

## Risk Thresholds & Rules

| Condition | Low (0) | Moderate (1) | High (2) | Severe (3) | No Travel (4) |
|---|---|---|---|---|---|
| Wind (mph) | `< 25` | `25–34` | `35–44` | `45–54` | `≥ 55` |
| Rain (in/hr) | `< 0.10` | `0.10–0.25` | `0.25–0.50` | `0.50–1.00` | `> 1.00` |
| Snow (in/hr) | `< 0.5` | `0.5–1.0` | `1.0–2.0` | `2.0–3.0` | `> 3.0` |

### Load Rules
- Wind `≥ 55 mph` → **No Travel** for any load
- Wind `45–54 mph` **and** load `> 30,000 lb` → **No Travel**
- Wind `35–44 mph` **and** load `> 40,000 lb` → **Severe**

### Route Recommendation Priority (per `fs-assessment-spotter.pdf`, p. 2)
1. Fewest **Severe** miles
2. Fewest **High** miles
3. Lowest average risk
4. Shortest travel time

*(Deterministic `route_id` tie-break only when all four specified criteria are equal. `No Travel` classifications and load rules remain preserved and displayed on every route summary and checkpoint.)*

## Local Development

### Backend
```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python manage.py runserver 127.0.0.1:8000
```

### Frontend
```bash
cd frontend
npm install
npm run dev
```
Open `http://127.0.0.1:5173/`. Vite proxies `/api` requests to `http://127.0.0.1:8000`.

### Tests & Production Build
```bash
# Backend unit & API tests
cd backend && python manage.py test routing --verbosity=2

# Frontend production bundle
cd frontend && npm run build
```

## Environment Variables

See `backend/.env.example` and `frontend/.env.example`. Never commit real secrets.

### Backend (`backend/`)
| Variable | Required in Prod | Description |
|---|---|---|
| `DJANGO_DEBUG` | Yes (`false`) | Disables debug mode and enforces strict security checks |
| `DJANGO_SECRET_KEY` | Yes | Strong unique secret key (startup fails in prod if unset or default) |
| `DJANGO_ALLOWED_HOSTS` | Yes | Comma-separated allowed hostnames (e.g., `your-api.onrender.com`) |
| `CORS_ALLOWED_ORIGINS` | Yes | Comma-separated allowed frontend origins (e.g., `https://your-app.vercel.app`) |
| `DJANGO_SECURE_SSL_REDIRECT` | Optional (`true`) | Redirect HTTP to HTTPS behind TLS proxy |
| `DJANGO_HSTS_SECONDS` | Optional (`31536000`) | HTTP Strict Transport Security max-age |

### Frontend (`frontend/`)
| Variable | Required in Prod | Description |
|---|---|---|
| `VITE_API_BASE_URL` | Yes | Deployed Django backend origin with no trailing slash (empty in local dev) |

## Deployment Guide

### Backend (Render — Python Web Service)
- Root Directory: `backend`
- Build Command: `pip install -r requirements.txt`
- Start Command: `gunicorn config.wsgi:application --bind 0.0.0.0:$PORT --workers 2 --timeout 60`
- Health Check Path: `/api/health/`
- Set the backend environment variables listed above.

### Frontend (Vercel — Vite)
- Root Directory: `frontend`
- Build Command: `npm run build`
- Output Directory: `dist`
- Set `VITE_API_BASE_URL` to the deployed Render backend URL (no trailing slash).

## Known Limitations
- Public OSRM and Nominatim servers are free rate-limited demo endpoints; waypoint fallbacks can be slightly longer than primary interstate routes.
- Open-Meteo requests are batched in chunks of `WEATHER_BATCH_SIZE = 40` coordinates (deduplicating only genuinely identical coordinates such as shared origin/destination) so **every checkpoint** receives actual forecast data for its own location (`weather_sampled_points == checkpoint_count`). On ultra-long cross-country trips at 10-mile spacing, multiple batched HTTP requests are issued; upstream failures or incomplete responses return explicit `502` errors instead of fabricating weather.
- Heatmap uses translucent Leaflet `Circle` overlays along sampled corridors (smooth, zero extra dependencies) rather than a WebGL raster grid.
- Default `LocMemCache` is in-memory per worker process (sufficient for single/small demo deployments).
