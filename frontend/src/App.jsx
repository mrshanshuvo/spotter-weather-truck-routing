import React, { useEffect, useMemo, useState } from 'react';
import {
  Circle,
  CircleMarker,
  MapContainer,
  Polyline,
  Popup,
  TileLayer,
  useMap,
} from 'react-leaflet';
import { RISK_META, classifyConditions, formatDuration, getWeatherAtHour } from './risk.js';

const ROUTE_COLORS = ['#38bdf8', '#a78bfa', '#94a3b8'];
const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || '').replace(/\/+$/, '');

function FitBounds({ routes }) {
  const map = useMap();
  useEffect(() => {
    const pts = routes.flatMap((r) => r.polyline || []);
    if (pts.length > 1) {
      map.fitBounds(pts, { padding: [48, 48] });
    }
  }, [map, routes]);
  return null;
}

function defaultDepartureLocal() {
  const d = new Date(Date.now() + 60 * 60 * 1000);
  d.setMinutes(0, 0, 0);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:00`;
}

export default function App() {
  const [origin, setOrigin] = useState('Chicago, IL');
  const [destination, setDestination] = useState('Indianapolis, IN');
  const [departureTime, setDepartureTime] = useState(defaultDepartureLocal);
  const [loadWeight, setLoadWeight] = useState(35000);
  const [spacingMiles, setSpacingMiles] = useState(25);

  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [plan, setPlan] = useState(null);
  const [selectedRouteId, setSelectedRouteId] = useState(null);

  // M4: 0-48h weather heatmap slider
  const [sliderMode, setSliderMode] = useState('eta'); // 'eta' | 'forecast'
  const [forecastHour, setForecastHour] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [showHeatmap, setShowHeatmap] = useState(true);

  useEffect(() => {
    if (!playing) return undefined;
    const id = setInterval(() => {
      setForecastHour((h) => (h >= 48 ? 0 : h + 1));
    }, 550);
    return () => clearInterval(id);
  }, [playing]);

  async function handlePlan(e) {
    e.preventDefault();
    setLoading(true);
    setError('');
    setPlaying(false);
    try {
      const isoDep = new Date(departureTime).toISOString();
      const resp = await fetch(`${API_BASE_URL}/api/routes/plan/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          origin,
          destination,
          departure_time: isoDep,
          load_weight_lb: Number(loadWeight),
          spacing_miles: Number(spacingMiles),
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.error || 'Failed to plan weather-aware routes.');
      }
      setPlan(data);
      setSelectedRouteId(data.recommended_route_id || data.routes?.[0]?.route_id || null);
      setSliderMode('eta');
      setForecastHour(0);
    } catch (err) {
      setError(err.message || 'Network error.');
    } finally {
      setLoading(false);
    }
  }

  const routes = plan?.routes || [];
  const weightLb = Number(plan?.load_weight_lb ?? loadWeight);

  // Heatmap points come strictly from unique sampled weather series (zero extra API calls!)
  const heatmapPoints = useMemo(() => {
    if (!showHeatmap || !routes.length) return [];
    const pts = [];
    for (const r of routes) {
      for (const cp of r.checkpoints) {
        if (cp.is_weather_sampled === false && !cp.hourly) continue;
        const h = sliderMode === 'forecast' ? forecastHour : cp.eta_hour_offset;
        const wx = getWeatherAtHour(cp, h, r);
        const meta = classifyConditions(wx.wind_mph, wx.rain_in_hr, wx.snow_in_hr, weightLb);
        const intensity = Math.max(meta.level, wx.wind_mph / 20, wx.rain_in_hr * 4, wx.snow_in_hr * 2);
        pts.push({
          key: `${r.route_id}-${cp.mile}`,
          lat: cp.lat,
          lon: cp.lon,
          color: meta.color,
          radius: 16000 + Math.min(28000, intensity * 7500),
          opacity: 0.14 + meta.level * 0.09,
        });
      }
    }
    return pts;
  }, [routes, showHeatmap, sliderMode, forecastHour, weightLb]);

  const activeRoute = routes.find((r) => r.route_id === selectedRouteId) || routes[0] || null;
  const forecastTimeLabel = (() => {
    const raw = plan?.forecast_times?.[forecastHour];
    if (!raw) return null;
    const d = new Date(raw.endsWith('Z') ? raw : `${raw}Z`);
    return Number.isNaN(d.getTime()) ? raw : d.toLocaleString();
  })();

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <h1>Weather-Aware Truck Routing</h1>
          <p>Spotter Labs Assessment · 3 OSRM Routes · Open-Meteo 0–48h</p>
        </div>

        <form className="form-grid" onSubmit={handlePlan}>
          <div className="field">
            <label htmlFor="origin">Origin</label>
            <input id="origin" value={origin} onChange={(e) => setOrigin(e.target.value)} placeholder="City, State or lat, lon" required />
          </div>
          <div className="field">
            <label htmlFor="destination">Destination</label>
            <input id="destination" value={destination} onChange={(e) => setDestination(e.target.value)} placeholder="City, State or lat, lon" required />
          </div>
          <div className="field">
            <label htmlFor="departure">Departure Date / Time</label>
            <input id="departure" type="datetime-local" value={departureTime} onChange={(e) => setDepartureTime(e.target.value)} required />
          </div>
          <div className="row-2">
            <div className="field">
              <label htmlFor="weight">Load Weight (lb)</label>
              <input id="weight" type="number" min="0" max="200000" step="500" value={loadWeight} onChange={(e) => setLoadWeight(e.target.value)} required />
            </div>
            <div className="field">
              <label htmlFor="spacing">Checkpoint Spacing</label>
              <select id="spacing" value={spacingMiles} onChange={(e) => setSpacingMiles(Number(e.target.value))}>
                <option value={10}>Every 10 miles</option>
                <option value={25}>Every 25 miles</option>
                <option value={50}>Every 50 miles</option>
              </select>
            </div>
          </div>
          <button className="btn-primary" type="submit" disabled={loading}>
            {loading ? 'Analyzing 3 routes & weather…' : 'Plan Safest Route'}
          </button>
        </form>

        {error && <div className="error-box" role="alert">{error}</div>}

        {routes.length > 0 && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            {routes.map((r, i) => {
              const meta = RISK_META[r.risk_summary.max_risk_level] || RISK_META[0];
              return (
                <div
                  key={r.route_id}
                  className={`route-card ${r.route_id === activeRoute?.route_id ? 'active' : ''} ${r.recommended ? 'recommended' : ''}`}
                  onClick={() => setSelectedRouteId(r.route_id)}
                >
                  <div className="route-head">
                    <h3>
                      #{r.rank} {r.name}
                      {r.recommended && <span className="badge badge-rec" style={{ marginLeft: 6 }}>Recommended</span>}
                    </h3>
                    <span className="badge" style={{ background: meta.color }}>{meta.label}</span>
                  </div>
                  <div className="route-meta">
                    {r.distance_miles} mi · {formatDuration(r.duration_minutes)} · {r.checkpoint_count} checkpoints
                  </div>
                  <div className="risk-strip">
                    <span>No Travel: <strong>{r.risk_summary.no_travel_miles} mi</strong></span>
                    <span>Severe: <strong>{r.risk_summary.severe_miles} mi</strong></span>
                    <span>High: <strong>{r.risk_summary.high_miles} mi</strong></span>
                    <span>Avg: <strong>{r.risk_summary.average_risk}</strong></span>
                  </div>
                  {r.recommendation_reason && <div className="rec-reason">{r.recommendation_reason}</div>}
                </div>
              );
            })}
          </div>
        )}
      </aside>

      <main className="map-pane">
        <MapContainer className="map-container" center={[39.8, -98.5]} zoom={4} scrollWheelZoom>
          <TileLayer
            attribution='&copy; OpenStreetMap contributors'
            url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
          />
          {routes.length > 0 && <FitBounds routes={routes} />}

          {/* M4 Spatial Weather Heatmap Corridor */}
          {heatmapPoints.map((pt) => (
            <Circle
              key={pt.key}
              center={[pt.lat, pt.lon]}
              radius={pt.radius}
              pathOptions={{ stroke: false, fillColor: pt.color, fillOpacity: pt.opacity }}
            />
          ))}

          {/* 3 Route Polylines */}
          {routes.map((r, i) => {
            const isSelected = r.route_id === activeRoute?.route_id;
            const riskMeta = RISK_META[r.risk_summary.max_risk_level] || RISK_META[0];
            return (
              <Polyline
                key={r.route_id}
                positions={r.polyline}
                pathOptions={{
                  color: isSelected
                    ? riskMeta.color
                    : r.recommended
                      ? riskMeta.color
                      : ROUTE_COLORS[i % ROUTE_COLORS.length],
                  weight: isSelected ? 6 : 4,
                  opacity: isSelected ? 0.95 : 0.6,
                  dashArray: r.recommended || isSelected ? undefined : '8 6',
                }}
                eventHandlers={{ click: () => setSelectedRouteId(r.route_id) }}
              />
            );
          })}

          {/* Checkpoints synced to either ETA or selected 0-48h slider hour */}
          {activeRoute?.checkpoints.map((cp) => {
            const h = sliderMode === 'forecast' ? forecastHour : cp.eta_hour_offset;
            const wx = getWeatherAtHour(cp, h, activeRoute);
            const meta = classifyConditions(wx.wind_mph, wx.rain_in_hr, wx.snow_in_hr, weightLb);
            return (
              <CircleMarker
                key={`${activeRoute.route_id}-${cp.mile}`}
                center={[cp.lat, cp.lon]}
                radius={cp.mile === 0 || cp.mile === activeRoute.distance_miles ? 7 : 5}
                pathOptions={{ color: '#0f172a', weight: 1.5, fillColor: meta.color, fillOpacity: 0.95 }}
              >
                <Popup>
                  <div style={{ fontSize: 12, lineHeight: 1.5 }}>
                    <strong>{activeRoute.name} — Mile {cp.mile}</strong><br />
                    Risk: <strong style={{ color: meta.color }}>{meta.label}</strong><br />
                    ETA: {new Date(cp.eta_iso).toLocaleString()}<br />
                    Mode: {sliderMode === 'forecast' ? `Forecast +${forecastHour}h${forecastTimeLabel ? ` (${forecastTimeLabel})` : ''}` : 'At Checkpoint ETA'}<br />
                    Wind: {wx.wind_mph.toFixed(1)} mph · Rain: {wx.rain_in_hr.toFixed(2)} in/hr · Snow: {wx.snow_in_hr.toFixed(2)} in/hr<br />
                    <span>{meta.reasons.join(' · ')}</span>
                  </div>
                </Popup>
              </CircleMarker>
            );
          })}
        </MapContainer>

        <div className="legend" aria-label="Risk level legend">
          {RISK_META.map((m) => (
            <div key={m.level} className="legend-row">
              <span className="dot" style={{ background: m.color }} />
              <span>{m.label}</span>
            </div>
          ))}
        </div>

        {routes.length > 0 && (
          <div className="slider-panel">
            <div className="slider-top">
              <strong>
                {sliderMode === 'eta'
                  ? 'Weather Mode: At Each Checkpoint ETA'
                  : `Forecast +${forecastHour}h from Departure${forecastTimeLabel ? ` · ${forecastTimeLabel}` : ''}`}
              </strong>
              <div style={{ display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  className="btn-mini"
                  onClick={() => setSliderMode(sliderMode === 'eta' ? 'forecast' : 'eta')}
                >
                  {sliderMode === 'eta' ? 'Switch to 0–48h Slider' : 'Snap to ETA'}
                </button>
                <button type="button" className="btn-mini" onClick={() => setShowHeatmap((s) => !s)}>
                  {showHeatmap ? 'Hide Heatmap' : 'Show Heatmap'}
                </button>
              </div>
            </div>
            <div className="slider-controls">
              <button
                type="button"
                className="btn-mini"
                onClick={() => {
                  setSliderMode('forecast');
                  setPlaying((p) => !p);
                }}
              >
                {playing ? 'Pause' : 'Play'}
              </button>
              <span style={{ fontSize: 11, color: '#94a3b8' }}>0h</span>
              <input
                type="range"
                min={0}
                max={48}
                step={1}
                aria-label="Forecast hour slider"
                value={forecastHour}
                onChange={(e) => {
                  setSliderMode('forecast');
                  setPlaying(false);
                  setForecastHour(Number(e.target.value));
                }}
              />
              <span style={{ fontSize: 11, color: '#94a3b8' }}>48h</span>
            </div>
          </div>
        )}
      </main>
    </div>
  );
}
