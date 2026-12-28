// Exact client mirror of backend routing/risk.py for zero-latency 0-48h slider scrubbing.
export const RISK_META = [
  { level: 0, label: 'Low', color: '#22c55e' },
  { level: 1, label: 'Moderate', color: '#eab308' },
  { level: 2, label: 'High', color: '#f97316' },
  { level: 3, label: 'Severe', color: '#ef4444' },
  { level: 4, label: 'No Travel', color: '#991b1b' },
];

export function classifyWind(mph) {
  if (mph >= 55) return 4;
  if (mph >= 45) return 3;
  if (mph >= 35) return 2;
  if (mph >= 25) return 1;
  return 0;
}

export function classifyRain(inHr) {
  if (inHr > 1.0) return 4;
  if (inHr >= 0.5) return 3;
  if (inHr >= 0.25) return 2;
  if (inHr >= 0.1) return 1;
  return 0;
}

export function classifySnow(inHr) {
  if (inHr > 3.0) return 4;
  if (inHr >= 2.0) return 3;
  if (inHr >= 1.0) return 2;
  if (inHr >= 0.5) return 1;
  return 0;
}

export function classifyConditions(windMph, rainInHr, snowInHr, loadWeightLb) {
  const windRisk = classifyWind(windMph);
  const rainRisk = classifyRain(rainInHr);
  const snowRisk = classifySnow(snowInHr);
  let lvl = Math.max(windRisk, rainRisk, snowRisk);
  const reasons = [];
  if (windRisk > 0) reasons.push(`Wind ${windMph.toFixed(1)} mph (${RISK_META[windRisk].label})`);
  if (rainRisk > 0) reasons.push(`Rain ${rainInHr.toFixed(2)} in/hr (${RISK_META[rainRisk].label})`);
  if (snowRisk > 0) reasons.push(`Snow ${snowInHr.toFixed(2)} in/hr (${RISK_META[snowRisk].label})`);
  if (windMph >= 55) {
    lvl = 4;
    reasons.push('Load rule: >=55 mph wind is No Travel for any load');
  } else if (windMph >= 45 && windMph < 55 && loadWeightLb > 30000) {
    lvl = 4;
    reasons.push(`Load rule: 45-54 mph wind + ${loadWeightLb.toLocaleString()} lb (>30,000 lb) -> No Travel`);
  } else if (windMph >= 35 && windMph < 45 && loadWeightLb > 40000 && lvl < 3) {
    lvl = 3;
    reasons.push(`Load rule: 35-44 mph wind + ${loadWeightLb.toLocaleString()} lb (>40,000 lb) -> Severe`);
  }
  if (!reasons.length) reasons.push('Clear conditions');
  return { ...RISK_META[lvl], reasons };
}

export function getWeatherAtHour(checkpoint, hourOffset, route) {
  const series =
    (typeof checkpoint?.hourly_idx === 'number' && route?.weather_series?.[checkpoint.hourly_idx]) ||
    checkpoint?.hourly;
  if (series?.wind_mph?.length) {
    const maxIdx = series.wind_mph.length - 1;
    const idx = Math.max(0, Math.min(maxIdx, Math.round(hourOffset)));
    return {
      wind_mph: series.wind_mph[idx] ?? 0,
      rain_in_hr: series.rain_in_hr[idx] ?? 0,
      snow_in_hr: series.snow_in_hr[idx] ?? 0,
    };
  }
  return checkpoint.weather;
}

export function formatDuration(mins) {
  const h = Math.floor(mins / 60);
  const m = Math.round(mins % 60);
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}
