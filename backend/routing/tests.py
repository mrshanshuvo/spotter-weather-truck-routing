"""Comprehensive tests for risk engine, checkpoint sampling, 3-route planning, and DRF API."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from rest_framework.test import APIClient

from routing.risk import (
    RiskLevel,
    RouteSummary,
    classify_checkpoint,
    classify_rain,
    classify_snow,
    classify_wind,
    rank_routes,
)
from routing.services import (
    ExternalServiceError,
    METERS_PER_MILE,
    sample_checkpoints,
)


class RiskRulesTests(SimpleTestCase):
    def test_wind_thresholds(self):
        self.assertEqual(classify_wind(24.9), RiskLevel.LOW)
        self.assertEqual(classify_wind(25.0), RiskLevel.MODERATE)
        self.assertEqual(classify_wind(34.9), RiskLevel.MODERATE)
        self.assertEqual(classify_wind(35.0), RiskLevel.HIGH)
        self.assertEqual(classify_wind(44.9), RiskLevel.HIGH)
        self.assertEqual(classify_wind(45.0), RiskLevel.SEVERE)
        self.assertEqual(classify_wind(54.9), RiskLevel.SEVERE)
        self.assertEqual(classify_wind(55.0), RiskLevel.NO_TRAVEL)

    def test_rain_thresholds(self):
        self.assertEqual(classify_rain(0.09), RiskLevel.LOW)
        self.assertEqual(classify_rain(0.10), RiskLevel.MODERATE)
        self.assertEqual(classify_rain(0.25), RiskLevel.HIGH)
        self.assertEqual(classify_rain(0.50), RiskLevel.SEVERE)
        self.assertEqual(classify_rain(1.00), RiskLevel.SEVERE)
        self.assertEqual(classify_rain(1.01), RiskLevel.NO_TRAVEL)

    def test_snow_thresholds(self):
        self.assertEqual(classify_snow(0.4), RiskLevel.LOW)
        self.assertEqual(classify_snow(0.5), RiskLevel.MODERATE)
        self.assertEqual(classify_snow(1.0), RiskLevel.HIGH)
        self.assertEqual(classify_snow(2.0), RiskLevel.SEVERE)
        self.assertEqual(classify_snow(3.0), RiskLevel.SEVERE)
        self.assertEqual(classify_snow(3.1), RiskLevel.NO_TRAVEL)

    def test_load_weight_rules(self):
        lvl, _ = classify_checkpoint(48.0, 0.0, 0.0, 30_000)
        self.assertEqual(lvl, RiskLevel.SEVERE)
        lvl, _ = classify_checkpoint(48.0, 0.0, 0.0, 30_001)
        self.assertEqual(lvl, RiskLevel.NO_TRAVEL)
        lvl, _ = classify_checkpoint(40.0, 0.0, 0.0, 40_000)
        self.assertEqual(lvl, RiskLevel.HIGH)
        lvl, _ = classify_checkpoint(40.0, 0.0, 0.0, 40_001)
        self.assertEqual(lvl, RiskLevel.SEVERE)
        lvl, _ = classify_checkpoint(55.0, 0.0, 0.0, 0)
        self.assertEqual(lvl, RiskLevel.NO_TRAVEL)

    def test_route_ranking_and_tie_breaking(self):
        # Exact PDF page 2 priority order:
        # 1. Fewest Severe miles
        # 2. Fewest High miles
        # 3. Lowest average risk
        # 4. Shortest travel time
        # Deterministic final tie-break: route_id
        r_sev_20 = RouteSummary("sev_20", 0, 20, 0, 0.5, 200)
        r_sev_10 = RouteSummary("sev_10", 0, 10, 0, 0.5, 210)
        r_high_25 = RouteSummary("high_25", 0, 0, 25, 0.5, 220)
        r_avg_high = RouteSummary("avg_high", 0, 0, 10, 1.2, 230)
        r_slower = RouteSummary("slower", 0, 0, 10, 0.6, 300)
        r_winner = RouteSummary("winner", 0, 0, 10, 0.6, 250)
        ranked = rank_routes([r_sev_20, r_sev_10, r_high_25, r_avg_high, r_slower, r_winner])
        self.assertEqual(
            [r.route_id for r in ranked],
            ["winner", "slower", "avg_high", "high_25", "sev_10", "sev_20"],
        )

    def test_fewer_severe_miles_wins_even_with_more_no_travel_miles(self):
        # PDF p.2 ranks strictly by Severe miles (not combined Severe + No Travel)
        r_more_nt_fewer_sev = RouteSummary("nt_30_sev_0", 30, 0, 0, 0.9, 300)
        r_no_nt_some_sev = RouteSummary("nt_0_sev_10", 0, 10, 0, 0.4, 200)
        ranked = rank_routes([r_no_nt_some_sev, r_more_nt_fewer_sev])
        self.assertEqual([r.route_id for r in ranked], ["nt_30_sev_0", "nt_0_sev_10"])

    def test_complete_tie_is_deterministic(self):
        a = RouteSummary("route-b", 0, 5, 10, 0.8, 240)
        b = RouteSummary("route-a", 0, 5, 10, 0.8, 240)
        self.assertEqual([r.route_id for r in rank_routes([a, b])], ["route-a", "route-b"])
        self.assertEqual([r.route_id for r in rank_routes([b, a])], ["route-a", "route-b"])


class CheckpointSamplingTests(SimpleTestCase):
    def test_spacing_and_eta_math(self):
        # Straight line east-west near equator-ish
        coords = [[-87.6, 41.8], [-86.6, 41.8]]
        dep = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        cps = sample_checkpoints(coords, total_distance_miles=100.0, total_duration_minutes=120.0, spacing_miles=25, departure_dt=dep)
        self.assertEqual([c["mile"] for c in cps], [0.0, 25.0, 50.0, 75.0, 100.0])
        self.assertEqual([c["eta_minutes"] for c in cps], [0.0, 30.0, 60.0, 90.0, 120.0])
        self.assertEqual(cps[0]["eta_iso"], "2026-12-29T12:00:00+00:00")
        self.assertEqual(cps[-1]["eta_iso"], "2026-12-29T14:00:00+00:00")


class RoutePlanAPITests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def test_health_endpoint(self):
        resp = self.client.get("/api/health/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "ok")

    def test_validation_rejects_bad_spacing_and_negative_weight(self):
        resp = self.client.post(
            "/api/routes/plan/",
            {
                "origin": "Chicago, IL",
                "destination": "Indianapolis, IN",
                "departure_time": "2026-12-29T12:00:00Z",
                "load_weight_lb": -100,
                "spacing_miles": 17,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("details", resp.data)
        self.assertIn("load_weight_lb", resp.data["details"])
        self.assertIn("spacing_miles", resp.data["details"])

    @patch("routing.services.fetch_open_meteo_hourly")
    @patch("routing.services._osrm_request")
    def test_plan_returns_three_ranked_routes(self, mock_osrm, mock_wx):
        def mk_route(dist_mi, dur_min, lat_shift):
            return {
                "distance": dist_mi * METERS_PER_MILE,
                "duration": dur_min * 60.0,
                "geometry": {
                    "coordinates": [[-87.6, 41.8], [-86.9, 40.9 + lat_shift], [-86.1, 39.7]]
                },
            }

        # OSRM returns 2 alternatives, fallback adds 3rd
        mock_osrm.side_effect = [
            [mk_route(180, 180, 0.0), mk_route(195, 200, 0.8)],
            [mk_route(210, 215, -0.8)],
        ]

        times = [f"2026-12-29T{h:02d}:00" if h < 24 else f"2026-12-30T{h-24:02d}:00" for h in range(49)]
        def calm_series():
            return {"times": times, "wind_mph": [10.0] * 49, "rain_in_hr": [0.0] * 49, "snow_in_hr": [0.0] * 49}
        def windy_series():
            return {"times": times, "wind_mph": [48.0] * 49, "rain_in_hr": [0.0] * 49, "snow_in_hr": [0.0] * 49}

        # Make route-1 windy (mile 100 checkpoint near 40.646, -86.731 -> No Travel for >30k lb!),
        # route-2 calm (200 min, should win!), route-3 calm (215 min).
        def fake_wx(pts):
            out = []
            for lat, lon in pts:
                if abs(lat - 40.646) < 0.05 and abs(lon - (-86.731)) < 0.05:
                    out.append(windy_series())
                else:
                    out.append(calm_series())
            return out

        mock_wx.side_effect = fake_wx

        resp = self.client.post(
            "/api/routes/plan/",
            {
                "origin": "41.8, -87.6",
                "destination": "39.7, -86.1",
                "departure_time": "2026-12-29T12:00:00Z",
                "load_weight_lb": 35000,
                "spacing_miles": 50,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data["routes"]), 3)
        # Route 2 (calm, 200 min) must beat Route 1 (windy No Travel!) and Route 3 (calm, 215 min)
        self.assertEqual(resp.data["recommended_route_id"], "route-2")
        self.assertTrue(resp.data["routes"][0]["recommended"])
        self.assertEqual(resp.data["routes"][0]["rank"], 1)
        self.assertGreater(resp.data["routes"][2]["risk_summary"]["no_travel_miles"], 0)

    @patch("routing.services._osrm_request", side_effect=ExternalServiceError("OSRM down"))
    def test_upstream_failure_returns_502(self, _mock_osrm):
        resp = self.client.post(
            "/api/routes/plan/",
            {
                "origin": "41.8, -87.6",
                "destination": "39.7, -86.1",
                "departure_time": "2026-12-29T12:00:00Z",
                "load_weight_lb": 20000,
                "spacing_miles": 50,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 502)
        self.assertIn("OSRM down", resp.data["error"])

    def test_stateless_json_post_works_with_csrf_middleware_enabled(self):
        from django.test import Client
        import json as _json

        csrf_client = Client(enforce_csrf_checks=True)
        resp = csrf_client.post(
            "/api/routes/plan/",
            data=_json.dumps({"origin": "Chicago, IL", "destination": "Indianapolis, IN", "departure_time": "2026-12-29T12:00:00Z", "load_weight_lb": -5, "spacing_miles": 17}),
            content_type="application/json",
            HTTP_ORIGIN="https://spotter-web.vercel.app",
        )
        # Must reach DRF validation (400), NOT be blocked by CSRF (403)
        self.assertEqual(resp.status_code, 400)

    @patch("routing.services.fetch_open_meteo_hourly")
    @patch("routing.services._osrm_request")
    def test_forecast_aligned_to_departure_and_all_checkpoints_have_hourly_idx(self, mock_osrm, mock_wx):
        # 500-mile trip at 10-mi spacing -> 51 checkpoints (> 40 weather sample cap)
        mock_osrm.side_effect = [
            [{
                "distance": 500 * METERS_PER_MILE,
                "duration": 480 * 60.0,
                "geometry": {"coordinates": [[-104.9, 39.7], [-111.9, 40.7]]},
            }],
            [{
                "distance": 520 * METERS_PER_MILE,
                "duration": 500 * 60.0,
                "geometry": {"coordinates": [[-104.9, 39.7], [-108.0, 41.5], [-111.9, 40.7]]},
            }],
            [{
                "distance": 540 * METERS_PER_MILE,
                "duration": 520 * 60.0,
                "geometry": {"coordinates": [[-104.9, 39.7], [-108.0, 38.5], [-111.9, 40.7]]},
            }],
        ]
        # Build 96-hour series starting 2026-12-29T00:00
        times = []
        for day in range(4):
            for h in range(24):
                times.append(f"2026-12-{29 + day if day < 3 else 31}T{h:02d}:00")
        times[24 * 3 :] = [f"2027-01-01T{h:02d}:00" for h in range(24)]

        mock_wx.side_effect = lambda pts: [
            {
                "times": times,
                "wind_mph": [float(i) for i in range(96)],
                "rain_in_hr": [0.0] * 96,
                "snow_in_hr": [0.0] * 96,
            }
            for _ in pts
        ]

        # Departure is 2026-12-29T18:00Z -> slider +0h MUST align to index 18 (wind = 18.0 mph!)
        resp = self.client.post(
            "/api/routes/plan/",
            {
                "origin": "39.7, -104.9",
                "destination": "40.7, -111.9",
                "departure_time": "2026-12-29T18:00:00Z",
                "load_weight_lb": 35000,
                "spacing_miles": 10,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data["forecast_times"]), 49)
        self.assertEqual(resp.data["forecast_times"][0], "2026-12-29T18:00")
        r0 = resp.data["routes"][0]
        self.assertEqual(r0["checkpoint_count"], 51)
        # EVERY checkpoint gets its own actual weather sample (no 40-point cap / interpolation)
        self.assertEqual(r0["weather_sampled_points"], 51)
        self.assertEqual(len(r0["weather_series"]), 51)
        for idx, cp in enumerate(r0["checkpoints"]):
            self.assertEqual(cp["hourly_idx"], idx)
            self.assertTrue(cp["is_weather_sampled"])
        # Hour 0 in the aligned series must be departure hour (wind 18.0 mph)
        self.assertEqual(r0["checkpoints"][0]["eta_hour_offset"], 0)
        self.assertEqual(r0["weather_series"][0]["wind_mph"][0], 18.0)

    @patch("routing.services.requests.get")
    def test_weather_batching_dedup_and_incomplete_response_raises(self, mock_get):
        from routing.services import fetch_open_meteo_hourly

        # 45 unique coords + 1 duplicate = 46 requested -> 2 HTTP batches (40 + 5)
        pts = [(40.0 + i * 0.1, -90.0) for i in range(45)] + [(40.0, -90.0)]
        times = ["2026-12-29T00:00", "2026-12-29T01:00"]

        def fake_resp(n):
            m = MagicMock()
            m.raise_for_status.return_value = None
            m.json.return_value = [
                {"hourly": {"time": times, "wind_speed_10m": [5.0, 6.0], "rain": [0.0, 0.0], "snowfall": [0.0, 0.0]}}
                for _ in range(n)
            ]
            return m

        mock_get.side_effect = [fake_resp(40), fake_resp(5)]
        out = fetch_open_meteo_hourly(pts)
        self.assertEqual(len(out), 46)
        self.assertEqual(mock_get.call_count, 2)

        # Partial / mismatched response count must raise ExternalServiceError (no silent fallback)
        cache.clear()
        bad = MagicMock()
        bad.raise_for_status.return_value = None
        bad.json.return_value = [
            {"hourly": {"time": times, "wind_speed_10m": [5.0, 6.0], "rain": [0.0, 0.0], "snowfall": [0.0, 0.0]}}
        ]
        mock_get.side_effect = [bad]
        with self.assertRaises(ExternalServiceError):
            fetch_open_meteo_hourly([(41.0, -87.0), (42.0, -87.0)])

    @patch("routing.services.requests.get")
    def test_geocoder_falls_back_to_photon_on_nominatim_html_error(self, mock_get):
        from routing.services import geocode_place

        bad_nom = MagicMock()
        bad_nom.raise_for_status.return_value = None
        bad_nom.json.side_effect = ValueError("Expecting value: line 2 column 1 (char 1)")

        ok_photon = MagicMock()
        ok_photon.raise_for_status.return_value = None
        ok_photon.json.return_value = {
            "features": [
                {
                    "geometry": {"coordinates": [-104.9849, 39.7392]},
                    "properties": {"name": "Denver", "state": "Colorado", "country": "United States"},
                }
            ]
        }
        mock_get.side_effect = [bad_nom, ok_photon]
        res = geocode_place("Denver, CO")
        self.assertAlmostEqual(res["lat"], 39.7392, places=4)
        self.assertAlmostEqual(res["lon"], -104.9849, places=4)

    @patch("routing.services._fetch_nws_point_hourly")
    @patch("routing.services.requests.get")
    def test_open_meteo_429_falls_back_to_nws(self, mock_get, mock_nws):
        from routing.services import fetch_open_meteo_hourly

        rate_limited = MagicMock()
        rate_limited.status_code = 429
        mock_get.return_value = rate_limited
        nws_series = {
            "times": ["2026-12-29T00:00", "2026-12-29T01:00"],
            "wind_mph": [12.0, 14.0],
            "rain_in_hr": [0.0, 0.0],
            "snow_in_hr": [0.0, 0.0],
        }
        mock_nws.return_value = nws_series
        out = fetch_open_meteo_hourly([(39.7392, -104.9903)])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["wind_mph"], [12.0, 14.0])
        mock_nws.assert_called_once()
