from django.urls import path

from routing.views import health_view, plan_routes_view

urlpatterns = [
    path("health/", health_view, name="health"),
    path("routes/plan/", plan_routes_view, name="plan-routes"),
]
