from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from routing.serializers import RoutePlanRequestSerializer
from routing.services import ExternalServiceError, RoutePlanningError, plan_weather_routes


@api_view(["GET"])
def health_view(request):
    return Response({"status": "ok", "service": "spotter-weather-truck-routing"})


@api_view(["POST"])
def plan_routes_view(request):
    serializer = RoutePlanRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({"error": "Invalid request parameters.", "details": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    data = serializer.validated_data
    try:
        result = plan_weather_routes(
            origin_query=data["origin"],
            destination_query=data["destination"],
            departure_dt=data["departure_time"],
            load_weight_lb=data["load_weight_lb"],
            spacing_miles=int(data["spacing_miles"]),
        )
    except RoutePlanningError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except ExternalServiceError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

    return Response(result, status=status.HTTP_200_OK)
