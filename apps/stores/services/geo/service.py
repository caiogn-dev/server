import hashlib
import logging
import math
import re
import unicodedata
from decimal import Decimal
from typing import Optional, Dict, List, Tuple

from django.conf import settings
from django.core.cache import cache

from .google_provider import GoogleMapsProvider

logger = logging.getLogger(__name__)

CACHE_TTL_ROUTE = 86400
CACHE_TTL_GEOCODE = 86400
CACHE_TTL_ISOLINE = 21600


def _round_coords(lat: float, lng: float, precision: int = 4) -> Tuple[float, float]:
    return (round(lat, precision), round(lng, precision))


def _haversine_km(origin: Tuple[float, float], destination: Tuple[float, float]) -> float:
    lat1, lon1 = float(origin[0]), float(origin[1])
    lat2, lon2 = float(destination[0]), float(destination[1])
    r = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return r * c


def _make_cache_key(prefix: str, *args) -> str:
    key_data = f"{prefix}:{':'.join(str(a) for a in args)}"
    return hashlib.md5(key_data.encode()).hexdigest()[:32]


class GeoService:
    """Provider-agnostic geo service with Google as the primary backend."""

    DEFAULT_CITY_SUFFIX = "Palmas, Tocantins, Brasil"

    def __init__(self, provider: GoogleMapsProvider | None = None):
        self.provider = provider or GoogleMapsProvider()
        self.provider_name = getattr(settings, 'GEO_PROVIDER', 'google') or 'google'

    @staticmethod
    def _normalize_text(value: str) -> str:
        if not value:
            return ""
        normalized = unicodedata.normalize("NFD", str(value).lower())
        return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")

    def _legacy_address_components(self, components: Dict[str, str]) -> Dict[str, str]:
        return {
            'street': components.get('street', ''),
            'houseNumber': components.get('number', ''),
            'house_number': components.get('number', ''),
            'district': components.get('neighborhood', ''),
            'neighborhood': components.get('neighborhood', ''),
            'city': components.get('city', ''),
            'state': components.get('state', ''),
            'stateCode': components.get('state_code', ''),
            'state_code': components.get('state_code', ''),
            'postalCode': components.get('zip_code', ''),
            'zip_code': components.get('zip_code', ''),
            'country': components.get('country', ''),
            'countryCode': components.get('country_code', ''),
            'country_code': components.get('country_code', ''),
        }

    def _normalize_geo_result(self, result: Dict) -> Dict:
        components = result.get('address_components') or {}
        legacy = self._legacy_address_components(components)
        lat = result.get('lat')
        lng = result.get('lng')
        formatted_address = result.get('formatted_address', '')
        normalized = {
            'lat': lat,
            'lng': lng,
            'latitude': lat,
            'longitude': lng,
            'formatted_address': formatted_address,
            'display_name': formatted_address,
            'place_id': result.get('place_id'),
            'address_confidence': result.get('address_confidence', 'high'),
            'location_type': result.get('location_type', ''),
            'address_components': components,
            'address': legacy,
            'provider': self.provider_name,
            'street': components.get('street', ''),
            'number': components.get('number', ''),
            'house_number': components.get('number', ''),
            'neighborhood': components.get('neighborhood', ''),
            'city': components.get('city', ''),
            'state': components.get('state', ''),
            'state_code': components.get('state_code', ''),
            'zip_code': components.get('zip_code', ''),
            'country': components.get('country', ''),
            'country_code': components.get('country_code', ''),
        }
        return normalized

    def _fallback_route(
        self,
        origin: Tuple[float, float],
        destination: Tuple[float, float],
    ) -> Dict:
        distance_km = round(_haversine_km(origin, destination), 2)
        avg_speed_kmh = 30.0
        duration_minutes = round((distance_km / avg_speed_kmh) * 60, 1) if avg_speed_kmh > 0 else 0
        duration_seconds = int(round(duration_minutes * 60))
        return {
            'distance_km': distance_km,
            'distance_meters': int(round(distance_km * 1000)),
            'duration_minutes': duration_minutes,
            'duration_seconds': duration_seconds,
            'polyline': '',
            'departure': {},
            'arrival': {},
            'fallback': True,
            'provider': self.provider_name,
        }

    def _normalize_route_result(self, result: Dict, origin: Tuple[float, float], destination: Tuple[float, float]) -> Dict:
        if not result:
            return self._fallback_route(origin, destination)

        distance_meters = int(result.get('distance_meters', 0))
        duration_seconds = int(result.get('duration_seconds', 0))
        return {
            'distance_km': round(distance_meters / 1000, 2),
            'distance_meters': distance_meters,
            'duration_minutes': round(duration_seconds / 60, 1),
            'duration_seconds': duration_seconds,
            'polyline': result.get('polyline') or '',
            'departure': result.get('departure', {}),
            'arrival': result.get('arrival', {}),
            'fallback': False,
            'provider': self.provider_name,
        }

    def _match_fixed_price_zone(
        self,
        store,
        customer_lat: float,
        customer_lng: float,
        address_text: str = "",
    ) -> Optional[Dict]:
        """Retorna a zona fixa correspondente ao endereço do cliente, ou None.

        Campos suportados em cada zona (store.metadata['fixed_price_zones']):
          name        (str)   — nome da zona
          fee         (float) — taxa fixa; ignorado se surcharge_on_km=True
          keywords    (list)  — termos buscados no endereço reverso
          surcharge_on_km (bool)  — se True, soma 'surcharge' à taxa por km em vez de substituir
          surcharge   (float) — valor extra adicionado à taxa por km (ex.: R$5 para condos fechados)
          ate_km      (float) — só casa até essa distância (linha reta) da loja. Luzimangues
                                (06/10): o Google devolve "Porto Nacional" para o distrito
                                colado em Palmas; só a distância o separa da cidade de Porto.
        """
        metadata = getattr(store, 'metadata', None) or {}
        return self.casar_zona(
            store, customer_lat, customer_lng,
            metadata.get('fixed_price_zones') or [], address_text=address_text,
        )

    def casar_zona(
        self,
        store,
        customer_lat: float,
        customer_lng: float,
        zonas: List[Dict],
        address_text: str = "",
    ) -> Optional[Dict]:
        """A primeira zona de `zonas` que casa com o ponto (palavras + reverso).

        Mesmo casamento das zonas fixas, para qualquer lista no formato delas
        (`name`, `keywords`, `ate_km`) — a entrega programada usa com as
        regiões dela, sem mexer nas zonas da entrega do dia.
        """
        fixed_price_zones = zonas or []
        if not fixed_price_zones:
            return None

        reverse = self.reverse_geocode(customer_lat, customer_lng) or {}
        searchable_parts = [
            address_text,
            reverse.get('formatted_address', ''),
            reverse.get('street', ''),
            reverse.get('neighborhood', ''),
            reverse.get('sublocality', ''),
            reverse.get('city', ''),
            reverse.get('state', ''),
        ]
        searchable_text = self._normalize_text(" | ".join(part for part in searchable_parts if part))
        if not searchable_text:
            return None

        distancia_da_loja = None
        if store.latitude is not None and store.longitude is not None:
            distancia_da_loja = _haversine_km(
                (float(store.latitude), float(store.longitude)), (customer_lat, customer_lng),
            )

        for zone in fixed_price_zones:
            ate_km = zone.get('ate_km')
            if ate_km not in (None, '') and distancia_da_loja is not None and distancia_da_loja > float(ate_km):
                continue
            keywords = list(zone.get('keywords') or [])
            if zone.get('name'):
                keywords.append(zone['name'])

            normalized_keywords = [self._normalize_text(kw) for kw in keywords if kw]
            if any(kw and kw in searchable_text for kw in normalized_keywords):
                return zone

        return None

    def _matches_dynamic_delivery_area(
        self,
        store,
        customer_lat: float | None = None,
        customer_lng: float | None = None,
        address_text: str = "",
    ) -> bool:
        """Return True when a store-specific dynamic delivery area allows km pricing.

        If ``metadata.dynamic_delivery_area_keywords`` is absent, legacy stores keep
        the old behavior and dynamic pricing remains unrestricted.
        """
        metadata = getattr(store, 'metadata', None) or {}
        keywords = metadata.get('dynamic_delivery_area_keywords') or []
        if not keywords:
            return True

        def _matches(text: str) -> bool:
            normalized_text = self._normalize_text(text)
            if not normalized_text:
                return False

            # Palmas' Plano Diretor addresses are often written as "404 Sul" or
            # "103 Norte", while reverse geocoding may return ARSE/ARNO aliases.
            # 4-digit quadras (1001–1508) are in the expanded Plano Diretor and
            # must also be accepted — e.g. "1302 Sul", "1101 Norte".
            if re.search(r'\b\d{3,4}\s*(sul|norte)\b', normalized_text):
                return True

            normalized_keywords = [self._normalize_text(kw) for kw in keywords if kw]
            return any(kw and kw in normalized_text for kw in normalized_keywords)

        if address_text and _matches(address_text):
            return True

        searchable_parts = []
        if customer_lat is not None and customer_lng is not None:
            reverse = self.reverse_geocode(customer_lat, customer_lng) or {}
            searchable_parts.extend([
                reverse.get('formatted_address', ''),
                reverse.get('street', ''),
                reverse.get('neighborhood', ''),
                reverse.get('sublocality', ''),
                reverse.get('city', ''),
            ])

        searchable_text = self._normalize_text(" | ".join(part for part in searchable_parts if part))
        if not searchable_text:
            return False

        return _matches(searchable_text)

    def _build_circle_polygon(self, center: Tuple[float, float], radius_km: float, points: int = 24) -> List[Dict[str, float]]:
        lat, lng = center
        lat_rad = math.radians(lat)
        km_per_deg_lat = 111.32
        km_per_deg_lng = max(111.32 * math.cos(lat_rad), 0.01)
        polygon: List[Dict[str, float]] = []

        for step in range(points + 1):
            angle = (2 * math.pi * step) / points
            dlat = (radius_km * math.sin(angle)) / km_per_deg_lat
            dlng = (radius_km * math.cos(angle)) / km_per_deg_lng
            polygon.append({'lat': lat + dlat, 'lng': lng + dlng})
        return polygon

    def geocode(self, address: str, country: str = "BRA", restrict_to_city: bool = True, city_suffix: str | None = None) -> Optional[Dict]:
        query = address.strip()
        if restrict_to_city:
            suffix = city_suffix or self.DEFAULT_CITY_SUFFIX
            lower_q = query.lower()
            lower_suffix = suffix.lower().split(',')[0].strip()
            if lower_suffix and lower_suffix not in lower_q:
                query = f"{query}, {suffix}"

        cache_key = _make_cache_key("geocode3", query.strip().lower(), country, restrict_to_city)  # 3: até 22/10 a validação gravava rua vazia
        cached = cache.get(cache_key)
        if cached:
            return cached

        try:
            result = None
            if restrict_to_city and hasattr(self.provider, 'validate_address'):
                try:
                    result = self.provider.validate_address(query, region_code='BR')
                except Exception as exc:
                    logger.warning(
                        "Address validation unavailable; falling back to geocode: %s",
                        exc,
                    )
            if not result:
                result = self.provider.geocode(query, country=country, restrict_to_city=restrict_to_city)
            if not result and restrict_to_city:
                return self.geocode(address, country=country, restrict_to_city=False)
            if not result:
                return None

            normalized = self._normalize_geo_result(result)
            cache.set(cache_key, normalized, CACHE_TTL_GEOCODE)
            return normalized
        except Exception as exc:
            logger.error("Geocode error: %s", exc, exc_info=True)
            return None

    def localizar(self, texto: str, city_suffix: str | None = None) -> Optional[Dict]:
        """Onde fica este texto — só se der para confiar no ponto.

        1. Geocode do endereço; se a granularidade localiza (rua, número), vale.
        2. Senão, o texto pode ser um LUGAR ("Secretaria da Segurança Pública"):
           busca de estabelecimento na cidade da loja.
        3. Nada preciso → None. Nunca o centro genérico da cidade: com ele o
           frete saía de -10.249091 (OTHER), a 7 km da loja — R$ 15 em vez de
           R$ 11 (Ana e PDV, 05/10).
        """
        from apps.stores.services.coerencia_do_ponto import geocode_e_preciso

        texto = (texto or '').strip()
        if not texto:
            return None
        geo = self.geocode(texto, city_suffix=city_suffix)
        if geocode_e_preciso(geo):
            return geo

        sufixo = city_suffix or self.DEFAULT_CITY_SUFFIX
        cidade = sufixo.split(',')[0].strip().lower()
        consulta = texto if cidade and cidade in texto.lower() else f"{texto}, {sufixo}"
        cache_key = _make_cache_key("lugar", consulta.lower())
        lugar = cache.get(cache_key)
        if lugar is None:
            lugar = {}
            for r in self.provider.search_places(consulta) or []:
                endereco = (r.get('formatted_address') or '').lower()
                if r.get('lat') is not None and r.get('lng') is not None and (not cidade or cidade in endereco):
                    lugar = {
                        'lat': r['lat'], 'lng': r['lng'], 'latitude': r['lat'], 'longitude': r['lng'],
                        'formatted_address': r.get('formatted_address') or '',
                        'display_name': r.get('name') or r.get('formatted_address') or '',
                        'place_id': r.get('place_id'), 'location_type': 'PLACE',
                        'address_components': {}, 'provider': self.provider_name,
                    }
                    break
            cache.set(cache_key, lugar, CACHE_TTL_GEOCODE)
        return lugar or None

    def cotar_texto(self, store, texto: str) -> Optional[Dict]:
        """Frete de um endereço ESCRITO — porta única para quem só tem texto.

        Localiza com ponto confiável (`localizar`) e cota por coordenada.
        None = não deu para saber onde é: peça a localização, não cote o
        centro da cidade. A resposta traz `lugar` (lat, lng, formatted_address).
        """
        metadata = getattr(store, 'metadata', None) or {}
        address_data = getattr(store, 'address_data', None) or {}
        city_suffix = self._build_city_suffix(store, address_data, metadata)
        lugar = self.localizar(texto, city_suffix=city_suffix)
        if not lugar or lugar.get('lat') is None or lugar.get('lng') is None:
            return None
        cotacao = self.calculate_delivery_fee(
            store,
            customer_lat=float(lugar['lat']),
            customer_lng=float(lugar['lng']),
            customer_address_text=texto,
        )
        return {**cotacao, 'lugar': lugar}

    def reverse_geocode(self, lat: float, lng: float) -> Optional[Dict]:
        rounded_lat, rounded_lng = _round_coords(lat, lng, 4)
        cache_key = _make_cache_key("revgeo", rounded_lat, rounded_lng)
        cached = cache.get(cache_key)
        if cached:
            return cached

        try:
            result = self.provider.reverse_geocode(lat, lng)
            if not result:
                return None
            normalized = self._normalize_geo_result(result)
            cache.set(cache_key, normalized, CACHE_TTL_GEOCODE)
            return normalized
        except Exception as exc:
            logger.error("Reverse geocode error: %s", exc, exc_info=True)
            return None

    def _resolve_destination(
        self,
        destination: Tuple[float, float] | str,
        city_suffix: str | None = None,
    ) -> Tuple[float, float] | None:
        if isinstance(destination, tuple):
            return destination

        # localizar, não geocode: o centro genérico de Palmas (-10.249091)
        # virava destino e cobrava 9 km (Nair, "Colégio Marista", 20/10).
        geocoded = self.localizar(destination, city_suffix=city_suffix)
        if not geocoded:
            return None

        lat = geocoded.get('lat')
        lng = geocoded.get('lng')
        if lat is None or lng is None:
            return None

        return (float(lat), float(lng))

    def _get_route(
        self,
        origin: Tuple[float, float],
        destination: Tuple[float, float] | str,
        transport_mode: str = "car",
        city_suffix: str | None = None,
    ) -> Dict:
        resolved_destination = self._resolve_destination(destination, city_suffix=city_suffix)
        if not resolved_destination:
            return self._fallback_route(origin, origin)

        origin_rounded = _round_coords(origin[0], origin[1], 4)
        dest_rounded = _round_coords(resolved_destination[0], resolved_destination[1], 4)
        cache_key = _make_cache_key("route", origin_rounded, dest_rounded, transport_mode)
        cached = cache.get(cache_key)
        if cached:
            return cached

        google_mode = {
            'car': 'driving',
            'pedestrian': 'walking',
            'bicycle': 'bicycling',
            'truck': 'driving',
        }.get(transport_mode, 'driving')

        try:
            result = self.provider.route(origin, resolved_destination, transport_mode=google_mode)
            normalized = self._normalize_route_result(result, origin, resolved_destination)
            cache.set(cache_key, normalized, CACHE_TTL_ROUTE)
            return normalized
        except Exception as exc:
            logger.error("Route calculation error: %s", exc, exc_info=True)
            return self._fallback_route(origin, resolved_destination)

    def calculate_route(
        self,
        origin: Tuple[float, float],
        destination: Tuple[float, float],
        transport_mode: str = "car",
    ) -> Optional[Dict]:
        return self._get_route(origin, destination, transport_mode=transport_mode)

    def calculate_distance(
        self,
        origin: Tuple[float, float],
        destination: Tuple[float, float],
    ) -> Optional[Decimal]:
        route = self.calculate_route(origin, destination)
        if route:
            return Decimal(str(route['distance_km']))
        return None

    def get_isoline(
        self,
        center: Tuple[float, float],
        range_type: str = "time",
        range_value: int = 900,
        transport_mode: str = "car",
    ) -> Optional[Dict]:
        center_rounded = _round_coords(center[0], center[1], 3)
        cache_key = _make_cache_key("isoline", center_rounded, range_type, range_value, transport_mode)
        cached = cache.get(cache_key)
        if cached:
            return cached

        if range_type == "time":
            radius_km = max((range_value / 3600) * 30.0, 0.5)
        else:
            radius_km = max(range_value / 1000, 0.5)

        result = {
            'range_type': range_type,
            'range_value': range_value,
            'transport_mode': transport_mode,
            'polygons': [self._build_circle_polygon(center, radius_km)],
            'center': {'lat': center[0], 'lng': center[1]},
            'provider': self.provider_name,
            'approximate': True,
        }
        cache.set(cache_key, result, CACHE_TTL_ISOLINE)
        return result

    def get_delivery_zones_isolines(
        self,
        center: Tuple[float, float],
        time_ranges: List[int] | None = None,
    ) -> List[Dict]:
        if time_ranges is None:
            time_ranges = [10, 20, 30, 45]

        zones = []
        for minutes in time_ranges:
            isoline = self.get_isoline(
                center=center,
                range_type="time",
                range_value=minutes * 60,
                transport_mode="car",
            )
            if isoline:
                isoline['minutes'] = minutes
                zones.append(isoline)
        return zones

    def autosuggest(
        self,
        query: str,
        center: Tuple[float, float] | None = None,
        country: str = "BRA",
        limit: int = 5,
        tipos: str | None = 'geocode',
        radius_km: int = 30,
    ) -> List[Dict]:
        from apps.stores.services.endereco_de_palmas import ponto_contradiz_o_setor

        try:
            if tipos != 'geocode':
                sugestoes = self.provider.autosuggest(query, center=center, limit=limit, tipos=tipos, radius_km=radius_km)
            else:
                sugestoes = self.provider.autosuggest(query, center=center, limit=limit, radius_km=radius_km)
            # "407 Norte" que cai no Sul (Jardim Aureny, 22/10) vai para o fim:
            # quem toca na primeira opção não pode ir parar a 13 km.
            return sorted(sugestoes or [], key=lambda s: ponto_contradiz_o_setor(query, s))
        except Exception as exc:
            logger.error("Autosuggest error: %s", exc, exc_info=True)
            return []

    def validate_delivery_address(
        self,
        store_location: Tuple[float, float],
        delivery_address: Tuple[float, float],
        max_distance_km: float = 20.0,
        max_time_minutes: float = 45.0,
    ) -> Dict:
        route = self.calculate_route(store_location, delivery_address)
        if not route:
            return {
                'is_valid': False,
                'message': 'Não foi possível calcular a rota',
            }

        distance_km = route['distance_km']
        duration_minutes = route['duration_minutes']
        polyline = route.get('polyline')

        if distance_km > max_distance_km:
            return {
                'is_valid': False,
                'distance_km': distance_km,
                'duration_minutes': duration_minutes,
                'polyline': polyline,
                'message': f'Endereço fora da área de entrega (máx: {max_distance_km}km)',
            }

        if duration_minutes > max_time_minutes:
            return {
                'is_valid': False,
                'distance_km': distance_km,
                'duration_minutes': duration_minutes,
                'polyline': polyline,
                'message': f'Tempo de entrega muito longo (máx: {max_time_minutes}min)',
            }

        return {
            'is_valid': True,
            'distance_km': distance_km,
            'duration_minutes': duration_minutes,
            'polyline': polyline,
            'message': 'Endereço válido para entrega',
        }

    def _get_checkout_service_cls(self):
        from apps.stores.services.checkout_service import CheckoutService

        return CheckoutService

    # ──────────────────────────────────────────────────────────────────────
    # Helpers de calculate_delivery_fee (extraídos para reduzir complexidade)
    # ──────────────────────────────────────────────────────────────────────

    _RAIN_EXTRA = Decimal('2.00')

    def _resolve_store_coords(self, store, address_data, metadata):
        """Resolve as coordenadas da loja (atributo → address_data → metadata)."""
        store_lat = (
            getattr(store, 'latitude', None)
            or address_data.get('lat')
            or metadata.get('store_latitude')
        )
        store_lng = (
            getattr(store, 'longitude', None)
            or address_data.get('lng')
            or metadata.get('store_longitude')
        )
        return store_lat, store_lng

    def _default_fee_response(self, store, rain_surcharge):
        """Resposta de taxa padrão quando a loja não tem coordenadas."""
        base = float(store.default_delivery_fee or Decimal('0.00'))
        return {
            'fee': base + float(self._RAIN_EXTRA) if rain_surcharge else base,
            'distance_km': None,
            'duration_minutes': None,
            'is_within_area': True,
            'zone': None,
            'message': 'Taxa de entrega padrão aplicada',
        }

    def _build_city_suffix(self, store, address_data, metadata):
        """Monta o sufixo de cidade/estado para geocodificação por endereço."""
        store_city = getattr(store, 'city', None) or address_data.get('city') or metadata.get('city')
        store_state = getattr(store, 'state', None) or address_data.get('state') or metadata.get('state')
        if store_city and store_state:
            return f"{store_city}, {store_state}, Brasil"
        if store_city:
            return f"{store_city}, Brasil"
        return None

    def _resolve_route(
        self, store_lat, store_lng, customer_location_known,
        customer_lat, customer_lng, destination_address, city_suffix,
    ):
        """Calcula a rota loja→cliente por coordenadas ou por endereço."""
        if customer_location_known:
            return self._get_route(
                (float(store_lat), float(store_lng)),
                (float(customer_lat), float(customer_lng)),
            )
        if destination_address:
            return self._get_route(
                (float(store_lat), float(store_lng)),
                destination_address,
                city_suffix=city_suffix,
            )
        return None

    def _no_route_response(self, store):
        """Resposta quando não foi possível geocodificar o endereço."""
        return {
            'fee': float(store.default_delivery_fee or Decimal('0.00')),
            'distance_km': None,
            'duration_minutes': None,
            'is_within_area': False,
            'zone': None,
            'message': 'Não foi possível geocodificar o endereço',
        }

    def _make_rain_applier(self, rain_surcharge):
        """Devolve uma função que aplica (ou não) a sobretaxa de chuva."""
        def _apply_rain(fee_val):
            if fee_val is None:
                return None
            return (
                float(Decimal(str(fee_val)) + self._RAIN_EXTRA)
                if rain_surcharge else float(fee_val)
            )
        return _apply_rain

    def _fixed_zone_response(
        self, store, fixed_zone, distance_km, duration_minutes,
        polyline, rain_surcharge, apply_rain,
    ):
        """Resposta para zonas fixas (plana ou aditiva por km)."""
        zone_name = fixed_zone.get('name') or 'Zona especial'
        is_additive = fixed_zone.get('surcharge_on_km', False)

        if is_additive:
            # Condomínio fechado: taxa por km + sobretaxa fixa
            surcharge_val = Decimal(str(fixed_zone.get('surcharge', '5.00')))
            checkout_service_cls = self._get_checkout_service_cls()
            km_fee_info = checkout_service_cls._calculate_dynamic_fee(
                store, Decimal(str(distance_km))
            )
            km_fee = km_fee_info.get('fee')
            if km_fee is None:
                fee_val = None
            else:
                fee_val = float(Decimal(str(km_fee)) + surcharge_val)
            message = (
                f"Condomínio fechado: taxa por km + R$ {surcharge_val:.2f} de acesso"
            )
        else:
            fee_val = float(Decimal(str(fixed_zone.get('fee', store.default_delivery_fee or 0))))
            message = f"Entrega com taxa fixa para a região: {zone_name}"

        regiao = None
        if not is_additive:
            from apps.stores.services import regioes_de_entrega as regioes
            regiao = regioes.RegrasDaRegiao.da_zona(fixed_zone).para_api(regioes.agora_na_loja(store))
        return {
            'fee': apply_rain(fee_val),
            'distance_km': distance_km,
            'duration_minutes': duration_minutes,
            'is_within_area': fee_val is not None,
            # Regras da região (categorias, mínimo, data de entrega, pagamento antecipado)
            # para a vitrine filtrar o cardápio e avisar a data — o checkout revalida.
            'regiao': regiao,
            'zone': {'id': None, 'name': zone_name, 'min_distance': None, 'max_distance': None},
            'polyline': polyline,
            'rain_surcharge_applied': rain_surcharge,
            'message': message,
        }

    def _outside_dynamic_area_response(
        self, metadata, distance_km, duration_minutes, polyline,
    ):
        """Resposta quando o endereço está fora da área dinâmica permitida."""
        area_label = metadata.get(
            'dynamic_delivery_area_label',
            'Plano Diretor Norte/Sul',
        )
        return {
            'fee': None,
            'distance_km': distance_km,
            'duration_minutes': duration_minutes,
            'is_within_area': False,
            'zone': None,
            'polyline': polyline,
            'rain_surcharge_applied': False,
            'reason': 'outside_dynamic_delivery_area',
            'message': f'Entrega dinâmica disponível apenas para {area_label}.',
        }

    def _db_zone_response(
        self, store, distance_km, duration_minutes, polyline,
        rain_surcharge, apply_rain,
    ):
        """Resposta para StoreDeliveryZone (distance_band) configuradas no banco.

        Retorna None quando nenhuma zona casa com a distância.
        """
        from apps.stores.models import StoreDeliveryZone

        delivery_zones = StoreDeliveryZone.objects.filter(
            store=store, is_active=True, zone_type='distance_band',
        ).order_by('min_km')

        if not delivery_zones.exists():
            return None

        for zone in delivery_zones:
            if zone.matches_distance(distance_km):
                fee = zone.calculate_fee(distance_km)
                return {
                    'fee': apply_rain(float(fee)),
                    'distance_km': distance_km,
                    'duration_minutes': duration_minutes,
                    'is_within_area': True,
                    'zone': {
                        'id': str(zone.id),
                        'name': zone.name,
                        'min_distance': zone.min_km,
                        'max_distance': zone.max_km,
                    },
                    'polyline': polyline,
                    'rain_surcharge_applied': rain_surcharge,
                    'message': f'Entrega na zona: {zone.name}',
                }
        return None

    def _dynamic_fee_response(
        self, store, distance_km, duration_minutes, polyline,
        rain_surcharge, apply_rain,
    ):
        """Cálculo dinâmico final (base + por km, ou None acima do limite)."""
        checkout_service_cls = self._get_checkout_service_cls()
        fee_info = checkout_service_cls._calculate_dynamic_fee(store, Decimal(str(distance_km)))
        raw_fee = fee_info.get('fee')

        if raw_fee is None:
            return {
                'fee': None,
                'distance_km': distance_km,
                'duration_minutes': duration_minutes,
                'is_within_area': False,
                'zone': None,
                'polyline': polyline,
                'rain_surcharge_applied': False,
                'message': fee_info.get('message', 'Distância acima do limite — entrar em contato'),
            }

        final_fee = apply_rain(raw_fee)
        return {
            'fee': final_fee,
            'distance_km': distance_km,
            'duration_minutes': duration_minutes,
            'is_within_area': True,
            'zone': None,
            'polyline': polyline,
            'rain_surcharge_applied': rain_surcharge,
            'message': (
                f"Taxa: R$ {final_fee:.2f} ({distance_km:.1f} km)"
                + (" + R$2,00 chuva" if rain_surcharge else "")
            ),
        }

    def calculate_delivery_fee(
        self,
        store,
        customer_lat: float | None = None,
        customer_lng: float | None = None,
        destination_address: str | None = None,
        rain_surcharge: bool = False,
        customer_address_text: str | None = None,
    ) -> Dict:
        """Calcula a taxa de entrega aplicando, em ordem de prioridade:

        1. Zona fixa por bairro/região (ex.: Taquaralto R$40, Aeroporto R$45)
        2. Zona de condomínio plana (ex.: Caribe/Polinésia R$25)
        3. Zona de condomínio fechado com sobretaxa (ex.: Alphaville = km_fee + R$5)
        4. StoreDeliveryZone configuradas no banco
        5. Cálculo dinâmico (via DeliveryQuoteService — fonte única da matemática):
           base plana até 4 km, +R$1,00/km acima disso. A base é
           store.default_delivery_fee (ou metadata['delivery_base_fee'], ou 9.00
           como fallback final). per_km/flat_km/max_km são overridáveis por metadata.
        6. Acima de 16 km (delivery_max_km) → fee=None (a combinar)

        Parâmetro extra:
          rain_surcharge (bool) — adiciona R$2,00 quando está chovendo
        """
        metadata = getattr(store, 'metadata', None) or {}
        address_data = getattr(store, 'address_data', None) or {}

        store_lat, store_lng = self._resolve_store_coords(store, address_data, metadata)
        if not store_lat or not store_lng:
            return self._default_fee_response(store, rain_surcharge)

        address_text = customer_address_text or destination_address or ""
        city_suffix = self._build_city_suffix(store, address_data, metadata)
        customer_location_known = customer_lat is not None and customer_lng is not None

        route = self._resolve_route(
            store_lat, store_lng, customer_location_known,
            customer_lat, customer_lng, destination_address, city_suffix,
        )
        if not route:
            return self._no_route_response(store)

        distance_km = route['distance_km']
        duration_minutes = route['duration_minutes']
        polyline = route.get('polyline')
        apply_rain = self._make_rain_applier(rain_surcharge)

        # ── 1-3. Zonas fixas / condomínios (metadado fixed_price_zones) ──────
        fixed_zone = None
        if customer_location_known:
            # Com pino, a zona é ONDE o pino está — o texto digitado não escolhe
            # zona (dono, 19/11: "Aureny" escrito no Plano Diretor dava R$ 40).
            fixed_zone = self._match_fixed_price_zone(
                store, float(customer_lat), float(customer_lng), address_text=''
            )
        if fixed_zone:
            return self._fixed_zone_response(
                store, fixed_zone, distance_km, duration_minutes,
                polyline, rain_surcharge, apply_rain,
            )

        if not self._matches_dynamic_delivery_area(
            store,
            float(customer_lat) if customer_location_known else None,
            float(customer_lng) if customer_location_known else None,
            address_text=address_text,
        ):
            return self._outside_dynamic_area_response(
                metadata, distance_km, duration_minutes, polyline,
            )

        # ── 4. StoreDeliveryZone configuradas no banco (apenas distance_band) ────
        db_zone_response = self._db_zone_response(
            store, distance_km, duration_minutes, polyline,
            rain_surcharge, apply_rain,
        )
        if db_zone_response is not None:
            return db_zone_response

        # ── 5-6. Cálculo dinâmico (base R$9, +R$1,00/km após 4 km, >16 km=None) ──
        return self._dynamic_fee_response(
            store, distance_km, duration_minutes, polyline,
            rain_surcharge, apply_rain,
        )


geo_service = GeoService()
