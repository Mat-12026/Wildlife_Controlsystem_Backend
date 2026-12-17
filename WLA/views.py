import json
import logging
import os
import re
import urllib.error
import urllib.request
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.decorators import login_required, permission_required
from django.db import transaction
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.authtoken.models import Token
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated, SAFE_METHODS
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from .models import Tarifa, Conductor, Vehiculo, SolicitudReserva, ReservaOperativa, Cliente
from .forms import TarifaForm, ConductorForm, VehiculoForm, AsignarReservaForm, ClienteForm
from .serializers import (
    ALLOWED_DOC_CONTENT_TYPES,
    ALLOWED_DOC_EXTENSIONS,
    MAX_DOC_SIZE_BYTES,
    SolicitudReservaSerializer,
    ClienteSerializer,
    TarifaSerializer,
    VehiculoSerializer,
    ConductorSerializer,
    ReservaOperativaSerializer,
    UsuarioSerializer,
)

User = get_user_model()
security_logger = logging.getLogger('wla.security')


# --- HELPERS DE SEGURIDAD Y CONTROL DE ACCESO (ISO 27001 A.5.15 / A.8.2 / A.8.3 / A.8.15) ---

def _obtener_ip_cliente(request):
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'desconocida')


def es_admin_user(user):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    group_names = {g.name for g in user.groups.all()}
    return (
        user.is_superuser
        or 'Administrador' in group_names
        or (user.is_staff and 'Operador' not in group_names)
    )


def es_admin_o_operador_user(user):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser or user.is_staff:
        return True
    return user.groups.filter(name__in=['Administrador', 'Operador']).exists()


class EsAdministrador(BasePermission):
    def has_permission(self, request, view):
        return es_admin_user(request.user)


class EsAdminOOperador(BasePermission):
    def has_permission(self, request, view):
        return es_admin_o_operador_user(request.user)


class SoloAdminEscribe(BasePermission):
    """Operador y Admin pueden leer; solo Admin puede crear, editar o eliminar."""
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return es_admin_o_operador_user(request.user)
        return es_admin_user(request.user)


class LoginRateThrottle(AnonRateThrottle):
    scope = 'login'


class PublicBookingThrottle(AnonRateThrottle):
    scope = 'public_booking'


def _calcular_tarifa_servidor(destino, cantidad_pax):
    """Recalcula el precio oficial desde PostgreSQL para impedir manipulación del monto."""
    tarifa = Tarifa.objects.filter(servicio__iexact=(destino or '').strip()).first()
    if not tarifa:
        return None
    try:
        pax = int(cantidad_pax)
    except (TypeError, ValueError):
        return None
    if pax < 1 or pax > 46:
        return None

    tiers = [
        (2, getattr(tarifa, 'pax_2', None)),
        (4, getattr(tarifa, 'pax_4', None)),
        (10, getattr(tarifa, 'pax_10', None)),
        (19, getattr(tarifa, 'pax_19', None)),
        (24, getattr(tarifa, 'pax_24', None)),
        (46, getattr(tarifa, 'pax_46', None)),
    ]
    for max_pax, valor in tiers:
        if pax <= max_pax and valor is not None:
            valor_dec = Decimal(str(valor))
            if valor_dec > 0:
                return valor_dec

    disponibles = []
    for _, valor in tiers:
        if valor is not None:
            valor_dec = Decimal(str(valor))
            if valor_dec > 0:
                disponibles.append(valor_dec)
    return disponibles[-1] if disponibles else None


# --- 0. MENÚ PRINCIPAL (DASHBOARD NATIVO DJANGO) ---
@login_required
def menu_principal(request):
    return render(request, 'WLA/menu.html', {
        'tarifas': Tarifa.objects.all()[:3],
        'conductores': Conductor.objects.all()[:3],
        'vehiculos': Vehiculo.objects.all()[:3],
    })


# --- 1. MÓDULO TARIFAS (CRUD NATIVO) ---
@login_required
def lista_tarifas(request):
    return render(request, 'WLA/lista_tarifas.html', {'tarifas': Tarifa.objects.all()})

@login_required
@permission_required('WLA.add_tarifa', raise_exception=True)
def crear_tarifa(request):
    if request.method == 'POST':
        form = TarifaForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('lista_tarifas')
    else:
        form = TarifaForm()
    return render(request, 'WLA/tarifa_form.html', {'form': form, 'accion': 'Agregar'})

@login_required
@permission_required('WLA.change_tarifa', raise_exception=True)
def editar_tarifa(request, pk):
    tarifa = get_object_or_404(Tarifa, pk=pk)
    if request.method == 'POST':
        form = TarifaForm(request.POST, instance=tarifa)
        if form.is_valid():
            form.save()
            return redirect('lista_tarifas')
    else:
        form = TarifaForm(instance=tarifa)
    return render(request, 'WLA/tarifa_form.html', {'form': form, 'accion': 'Editar'})

@login_required
@permission_required('WLA.delete_tarifa', raise_exception=True)
def eliminar_tarifa(request, pk):
    tarifa = get_object_or_404(Tarifa, pk=pk)
    if request.method == 'POST':
        tarifa.delete()
        return redirect('lista_tarifas')
    return render(request, 'WLA/tarifa_confirm_delete.html', {'tarifa': tarifa})


# --- 2. MÓDULO CONDUCTORES (CRUD NATIVO) ---
@login_required
def lista_conductores(request):
    return render(request, 'WLA/lista_conductores.html', {'conductores': Conductor.objects.all()})

@login_required
@permission_required('WLA.add_conductor', raise_exception=True)
def crear_conductor(request):
    if request.method == 'POST':
        form = ConductorForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('lista_conductores')
    else:
        form = ConductorForm()
    return render(request, 'WLA/conductor_form.html', {'form': form, 'accion': 'Agregar'})

@login_required
@permission_required('WLA.change_conductor', raise_exception=True)
def editar_conductor(request, pk):
    conductor = get_object_or_404(Conductor, pk=pk)
    if request.method == 'POST':
        form = ConductorForm(request.POST, instance=conductor)
        if form.is_valid():
            form.save()
            return redirect('lista_conductores')
    else:
        form = ConductorForm(instance=conductor)
    return render(request, 'WLA/conductor_form.html', {'form': form, 'accion': 'Editar'})

@login_required
@permission_required('WLA.delete_conductor', raise_exception=True)
def eliminar_conductor(request, pk):
    conductor = get_object_or_404(Conductor, pk=pk)
    if request.method == 'POST':
        conductor.delete()
        return redirect('lista_conductores')
    return render(request, 'WLA/conductor_confirm_delete.html', {'conductor': conductor})


# --- 3. MÓDULO FLOTA / VEHÍCULOS (CRUD NATIVO) ---
@login_required
def lista_flota(request):
    return render(request, 'WLA/lista_flota.html', {'vehiculos': Vehiculo.objects.all()})

@login_required
@permission_required('WLA.add_vehiculo', raise_exception=True)
def crear_vehiculo(request):
    if request.method == 'POST':
        form = VehiculoForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('lista_flota')
    else:
        form = VehiculoForm()
    return render(request, 'WLA/vehiculo_form.html', {'form': form, 'accion': 'Agregar'})

@login_required
@permission_required('WLA.change_vehiculo', raise_exception=True)
def editar_vehiculo(request, pk):
    vehiculo = get_object_or_404(Vehiculo, pk=pk)
    if request.method == 'POST':
        form = VehiculoForm(request.POST, instance=vehiculo)
        if form.is_valid():
            form.save()
            return redirect('lista_flota')
    else:
        form = VehiculoForm(instance=vehiculo)
    return render(request, 'WLA/vehiculo_form.html', {'form': form, 'accion': 'Editar'})

@login_required
@permission_required('WLA.delete_vehiculo', raise_exception=True)
def eliminar_vehiculo(request, pk):
    vehiculo = get_object_or_404(Vehiculo, pk=pk)
    if request.method == 'POST':
        vehiculo.delete()
        return redirect('lista_flota')
    return render(request, 'WLA/vehiculo_confirm_delete.html', {'vehiculo': vehiculo})


# --- 4. MÓDULO RESERVAS (NATIVO) ---
@login_required
def lista_reservas(request):
    reservas_operativas = ReservaOperativa.objects.select_related('solicitud', 'conductor', 'vehiculo').all()
    return render(request, 'WLA/lista_reservas.html', {'operaciones': reservas_operativas})

@login_required
@permission_required('WLA.change_reservaoperativa', raise_exception=True)
def editar_operacion(request, pk):
    operacion = get_object_or_404(ReservaOperativa, pk=pk)
    if request.method == 'POST':
        form = AsignarReservaForm(request.POST, instance=operacion)
        if form.is_valid():
            form.save()
            return redirect('lista_reservas')
    else:
        form = AsignarReservaForm(instance=operacion)

    return render(request, 'WLA/asignar_reserva_form.html', {
        'form': form,
        'operacion': operacion
    })


# --- 5. MÓDULO CLIENTES (NATIVO) ---
@login_required
def lista_clientes(request):
    clientes = Cliente.objects.all()
    return render(request, 'WLA/lista_clientes.html', {'clientes': clientes})

@login_required
@permission_required('WLA.add_cliente', raise_exception=True)
def crear_cliente(request):
    if request.method == 'POST':
        form = ClienteForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            return redirect('lista_clientes')
    else:
        form = ClienteForm()
    return render(request, 'WLA/cliente_form.html', {'form': form, 'accion': 'Agregar'})

@login_required
@permission_required('WLA.change_cliente', raise_exception=True)
def editar_cliente(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk)
    if request.method == 'POST':
        form = ClienteForm(request.POST, request.FILES, instance=cliente)
        if form.is_valid():
            form.save()
            return redirect('lista_clientes')
    else:
        form = ClienteForm(instance=cliente)
    return render(request, 'WLA/cliente_form.html', {'form': form, 'accion': 'Editar'})

@login_required
@permission_required('WLA.delete_cliente', raise_exception=True)
def eliminar_cliente(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk)
    if request.method == 'POST':
        cliente.delete()
        return redirect('lista_clientes')
    return render(request, 'WLA/cliente_confirm_delete.html', {'cliente': cliente})


# --- VIEWSETS CRUD PROTEGIDOS PARA EL DASHBOARD REACT ---

class TarifaViewSet(viewsets.ModelViewSet):
    queryset = Tarifa.objects.all().order_by('id')
    serializer_class = TarifaSerializer
    permission_classes = [SoloAdminEscribe]

class VehiculoViewSet(viewsets.ModelViewSet):
    queryset = Vehiculo.objects.all().order_by('id')
    serializer_class = VehiculoSerializer
    permission_classes = [SoloAdminEscribe]

class ConductorViewSet(viewsets.ModelViewSet):
    queryset = Conductor.objects.all().order_by('id')
    serializer_class = ConductorSerializer
    permission_classes = [SoloAdminEscribe]

class ClienteViewSet(viewsets.ModelViewSet):
    queryset = Cliente.objects.all().order_by('-id')
    serializer_class = ClienteSerializer
    permission_classes = [EsAdminOOperador]

    def perform_destroy(self, instance):
        cliente_id = instance.id
        instance.delete()
        security_logger.info(
            'Cliente eliminado id=%s por actor=%s ip=%s',
            cliente_id, self.request.user.username, _obtener_ip_cliente(self.request)
        )

class SolicitudReservaViewSet(viewsets.ModelViewSet):
    queryset = SolicitudReserva.objects.select_related('cliente').all().order_by('-created_at')
    serializer_class = SolicitudReservaSerializer
    permission_classes = [EsAdminOOperador]

    def perform_destroy(self, instance):
        reserva_id = instance.id
        instance.delete()
        security_logger.info(
            'Reserva eliminada id=%s por actor=%s ip=%s',
            reserva_id, self.request.user.username, _obtener_ip_cliente(self.request)
        )

class ReservaOperativaViewSet(viewsets.ModelViewSet):
    queryset = ReservaOperativa.objects.select_related('solicitud', 'conductor', 'vehiculo').all().order_by('-id')
    serializer_class = ReservaOperativaSerializer
    permission_classes = [EsAdminOOperador]

class UsuarioViewSet(viewsets.ModelViewSet):
    queryset = User.objects.prefetch_related('groups').all().order_by('-is_superuser', '-is_staff', 'username')
    serializer_class = UsuarioSerializer
    permission_classes = [EsAdministrador]

    def _es_ultimo_admin_activo(self, instance):
        if not instance.is_active or not es_admin_user(instance):
            return False
        otros_activos = User.objects.filter(is_active=True).exclude(pk=instance.pk).prefetch_related('groups')
        return not any(es_admin_user(u) for u in otros_activos)

    def perform_create(self, serializer):
        nuevo = serializer.save()
        security_logger.info(
            'Usuario creado id=%s username=%s por actor=%s ip=%s',
            nuevo.id, nuevo.username, self.request.user.username, _obtener_ip_cliente(self.request)
        )

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        nuevo_rol = request.data.get('role')
        nuevo_activo = request.data.get('is_active')

        pierde_rol_admin = nuevo_rol == 'operator'
        se_desactiva = (
            'is_active' in request.data
            and (nuevo_activo is False or str(nuevo_activo).lower() == 'false')
        )

        if (pierde_rol_admin or se_desactiva) and request.user.pk == instance.pk:
            return Response(
                {'error': 'No puedes quitarte privilegios ni desactivar tu propia cuenta.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if (pierde_rol_admin or se_desactiva) and self._es_ultimo_admin_activo(instance):
            return Response(
                {'error': 'No puedes quitar privilegios ni desactivar al último administrador activo.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        response = super().update(request, *args, **kwargs)
        security_logger.info(
            'Usuario actualizado id=%s username=%s rol_solicitado=%s activo_solicitado=%s por actor=%s ip=%s',
            instance.id, instance.username, nuevo_rol, nuevo_activo,
            request.user.username, _obtener_ip_cliente(request)
        )
        return response

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if request.user.pk == instance.pk:
            return Response(
                {'error': 'No puedes eliminar tu propia cuenta mientras tienes la sesión abierta.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if self._es_ultimo_admin_activo(instance):
            return Response(
                {'error': 'No puedes eliminar al último administrador activo.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        target_id, target_user = instance.id, instance.username
        response = super().destroy(request, *args, **kwargs)
        security_logger.info(
            'Usuario eliminado id=%s username=%s por actor=%s ip=%s',
            target_id, target_user, request.user.username, _obtener_ip_cliente(request)
        )
        return response


# --- API ENDPOINTS PARA REACT ---

@api_view(['GET'])
@permission_classes([EsAdminOOperador])
def consultar_patente_chile(request, patente):
    """Consulta marca, modelo y año de una patente chilena para autocompletar en flota."""
    patente_limpia = re.sub(r'[^A-Za-z0-9]', '', patente or '').upper()

    if not re.match(r'^[A-Z]{2}([A-Z]{2}|\d{2})\d{2}$', patente_limpia):
        return Response(
            {
                'encontrado': False,
                'error': 'Formato de patente chilena inválido (ej: KJHS45 o AB1234).'
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    url = f'https://api.boostr.cl/vehicle/{patente_limpia}.json'
    headers = {
        'Accept': 'application/json',
        'User-Agent': 'WildLifeAdventure/1.0'
    }
    api_key = os.environ.get('BOOSTR_API_KEY')
    if api_key:
        headers['X-API-KEY'] = api_key

    try:
        req = urllib.request.Request(url, headers=headers, method='GET')
        with urllib.request.urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
            data = payload.get('data') if isinstance(payload, dict) else None

            if isinstance(data, dict) and (data.get('make') or data.get('model') or data.get('year')):
                return Response({
                    'encontrado': True,
                    'patente': patente_limpia,
                    'marca': data.get('make') or '',
                    'modelo': data.get('model') or '',
                    'anio': data.get('year') or None,
                }, status=status.HTTP_200_OK)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as exc:
        security_logger.warning(
            'Fallo consulta patente=%s error=%s',
            patente_limpia, type(exc).__name__
        )

    # Respaldo: verificar si la patente ya existe en PostgreSQL con datos cargados
    existente = Vehiculo.objects.filter(patente__iexact=patente_limpia).first()
    if existente and (getattr(existente, 'marca', None) or getattr(existente, 'modelo', None) or getattr(existente, 'anio', None)):
        return Response({
            'encontrado': True,
            'patente': patente_limpia,
            'marca': getattr(existente, 'marca', '') or '',
            'modelo': getattr(existente, 'modelo', '') or '',
            'anio': getattr(existente, 'anio', None),
        }, status=status.HTTP_200_OK)

    return Response({
        'encontrado': False,
        'patente': patente_limpia,
        'marca': '',
        'modelo': '',
        'anio': None,
        'mensaje': 'No se encontraron datos automáticos para esta patente. Puedes ingresar marca, modelo y año manualmente.'
    }, status=status.HTTP_200_OK)


# Endpoints de demostración HTTP: heredan DEFAULT_PERMISSION_CLASSES = [IsAuthenticated]
@api_view(['GET'])
def servicios_parciales(request):
    total = Tarifa.objects.count()
    parcial = Tarifa.objects.all()[:3]
    serializer = TarifaSerializer(parcial, many=True)
    fin = max(0, len(parcial) - 1)

    return Response(
        serializer.data,
        status=status.HTTP_206_PARTIAL_CONTENT,
        headers={'Content-Range': f'items 0-{fin}/{total}'}
    )

@api_view(['GET'])
def tarifas_v1_redirect(request):
    return Response(
        {"detalle": "Recurso movido permanentemente a /api/servicios/"},
        status=status.HTTP_301_MOVED_PERMANENTLY,
        headers={"Location": "/api/servicios/"}
    )


# 302 Found: redirección temporal hacia la gestión de reservas
@api_view(['GET'])
def reservas_activas_redirect(request):
    return Response(
        {"detalle": "Redirección temporal hacia /api/manage/reservas/"},
        status=status.HTTP_302_FOUND,
        headers={"Location": "/api/manage/reservas/"}
    )


# 304 Not Modified: validación de caché condicional mediante ETag
@api_view(['GET'])
def servicios_cacheados(request):
    ultimo = Tarifa.objects.order_by('-id').first()
    total = Tarifa.objects.count()
    etag = f'"tarifas-{total}-{ultimo.id if ultimo else 0}"'

    if request.headers.get('If-None-Match') == etag:
        return Response(status=status.HTTP_304_NOT_MODIFIED, headers={'ETag': etag})

    tarifas = Tarifa.objects.all()
    serializer = TarifaSerializer(tarifas, many=True)
    return Response(serializer.data, headers={'ETag': etag})


# 307 Temporary Redirect: redirección temporal preservando el método POST y su Body JSON
@api_view(['POST'])
def clientes_v1_redirect(request):
    return Response(
        {"detalle": "Endpoint v1 deprecado. Repita el POST en /api/manage/clientes/"},
        status=status.HTTP_307_TEMPORARY_REDIRECT,
        headers={"Location": "/api/manage/clientes/"}
    )


@api_view(['GET'])
@permission_classes([AllowAny])
def lista_servicios_api(request):
    """Retorna todas las Tarifas/Servicios para el catálogo público dinámico en React."""
    tarifas = Tarifa.objects.all()
    serializer = TarifaSerializer(tarifas, many=True)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([PublicBookingThrottle])
@parser_classes([MultiPartParser, FormParser])
def registrar_cliente(request):
    """Registra la reserva pública validando documento, recalculando tarifa y protegiendo PII."""
    archivo = request.FILES.get('foto_documento')
    if archivo:
        ext = os.path.splitext(archivo.name)[1].lower()
        content_type = (getattr(archivo, 'content_type', '') or '').lower()
        if ext not in ALLOWED_DOC_EXTENSIONS or (content_type and content_type not in ALLOWED_DOC_CONTENT_TYPES):
            return Response(
                {'error': 'Formato de documento no permitido. Usa JPG, PNG o PDF.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if archivo.size > MAX_DOC_SIZE_BYTES:
            return Response(
                {'error': 'El documento supera el tamaño máximo permitido (5 MB).'},
                status=status.HTTP_400_BAD_REQUEST
            )

    destino = request.data.get('destino')
    cantidad_pax = request.data.get('cantidad_pasajeros')
    costo_servidor = _calcular_tarifa_servidor(destino, cantidad_pax)
    if costo_servidor is None:
        return Response(
            {'error': 'No se pudo validar el paquete turístico o la cantidad de pasajeros.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    email = (request.data.get('email') or '').strip()
    cliente = Cliente.objects.filter(email__iexact=email).first() if email else None

    with transaction.atomic():
        # No sobrescribir datos PII de un cliente existente desde un endpoint sin sesión (A.5.34 / IDOR)
        if cliente is None:
            cliente_serializer = ClienteSerializer(data=request.data)
            if not cliente_serializer.is_valid():
                return Response(cliente_serializer.errors, status=status.HTTP_400_BAD_REQUEST)
            cliente = cliente_serializer.save()

        datos_reserva = {
            'fecha_viaje': request.data.get('fecha_viaje'),
            'punto_pickup': request.data.get('punto_pickup'),
            'destino': destino,
            'cantidad_pasajeros': cantidad_pax,
            'costo_total': costo_servidor,
            'tipo_servicio': request.data.get('tipo_servicio'),
            'cliente': cliente.id,
        }

        reserva_serializer = SolicitudReservaSerializer(data=datos_reserva)
        if not reserva_serializer.is_valid():
            transaction.set_rollback(True)
            return Response({'error_reserva': reserva_serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        reserva_serializer.save()

    security_logger.info(
        'Reserva pública creada cliente_id=%s ip=%s',
        cliente.id, _obtener_ip_cliente(request)
    )
    return Response(
        {'id': cliente.id, 'mensaje': 'Cliente y Reserva procesados exitosamente'},
        status=status.HTTP_201_CREATED
    )


@api_view(['POST'])
@permission_classes([EsAdminOOperador])
def crear_reserva_api(request):
    serializer = SolicitudReservaSerializer(data=request.data)
    if serializer.is_valid():
        serializer.save()
        return Response(
            {'mensaje': 'Reserva y operación creadas con éxito', 'data': serializer.data},
            status=status.HTTP_201_CREATED
        )
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LoginRateThrottle])
def login_api(request):
    """Valida credenciales, emite un Token DRF verificable y registra auditoría."""
    username = (request.data.get('username') or '').strip()
    password = request.data.get('password') or ''
    ip = _obtener_ip_cliente(request)

    user = authenticate(username=username, password=password)
    if user is not None and user.is_active:
        role = 'admin' if es_admin_user(user) else 'operator'
        token, _ = Token.objects.get_or_create(user=user)
        user.last_login = timezone.now()
        user.save(update_fields=['last_login'])

        perfil = getattr(user, 'perfil', None)
        nombre_mostrar = (
            user.get_full_name().strip()
            or (perfil.nombre_completo if (perfil and perfil.nombre_completo) else user.username)
        )

        security_logger.info('Login exitoso user=%s role=%s ip=%s', user.username, role, ip)
        return Response({
            'mensaje': 'Authentication successful',
            'token': token.key,
            'login_user': user.username,
            'username': nombre_mostrar,
            'nombre_completo': nombre_mostrar,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'is_staff': user.is_staff,
            'role': role,
        }, status=status.HTTP_200_OK)

    security_logger.warning('Login fallido user=%s ip=%s', username[:50], ip)
    return Response({'error': 'Credenciales corporativas inválidas.'}, status=status.HTTP_401_UNAUTHORIZED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout_api(request):
    """Revoca el token en el servidor al cerrar sesión."""
    if isinstance(request.auth, Token):
        request.auth.delete()
    security_logger.info('Logout user=%s ip=%s', request.user.username, _obtener_ip_cliente(request))
    return Response({'mensaje': 'Sesión cerrada correctamente.'}, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([EsAdminOOperador])
def dashboard_reservas_api(request):
    reservas = SolicitudReserva.objects.select_related('cliente').all().order_by('-created_at')
    serializer = SolicitudReservaSerializer(reservas, many=True)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([EsAdminOOperador])
def dashboard_vehiculos_api(request):
    vehiculos = Vehiculo.objects.all()
    serializer = VehiculoSerializer(vehiculos, many=True)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([EsAdminOOperador])
def dashboard_conductores_api(request):
    conductores = Conductor.objects.all()
    serializer = ConductorSerializer(conductores, many=True)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([EsAdminOOperador])
def dashboard_asignaciones_api(request):
    asignaciones = ReservaOperativa.objects.select_related('solicitud', 'conductor', 'vehiculo').all()
    serializer = ReservaOperativaSerializer(asignaciones, many=True)
    return Response(serializer.data, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([EsAdminOOperador])
def notificaciones_api(request):
    """Genera alertas automáticas de vencimientos de flota/choferes, reservas y pagos."""
    hoy = date.today()
    limite_30_dias = hoy + timedelta(days=30)
    notificaciones = []

    for c in Conductor.objects.all():
        venc_lic = getattr(c, 'vencimiento_licencia', None)
        if venc_lic:
            if venc_lic < hoy:
                notificaciones.append({
                    'tipo': 'danger',
                    'categoria': 'Conductor',
                    'titulo': f'Licencia Vencida: {c.nombre}',
                    'mensaje': f'La licencia expiró el {venc_lic}.'
                })
            elif venc_lic <= limite_30_dias:
                dias = (venc_lic - hoy).days
                notificaciones.append({
                    'tipo': 'warning',
                    'categoria': 'Conductor',
                    'titulo': f'Licencia por Vencer: {c.nombre}',
                    'mensaje': f'Vence en {dias} días ({venc_lic}).'
                })

    for v in Vehiculo.objects.all():
        docs = [
            ('Revisión Técnica', getattr(v, 'fecha_revision_tecnica', None)),
            ('SOAP', getattr(v, 'fecha_soap', None)),
            ('Permiso Circulación', getattr(v, 'fecha_permiso_circulacion', None)),
        ]
        for nombre_doc, fecha_doc in docs:
            if fecha_doc:
                if fecha_doc < hoy:
                    notificaciones.append({
                        'tipo': 'danger',
                        'categoria': 'Vehículo',
                        'titulo': f'{nombre_doc} Vencido: {v.patente}',
                        'mensaje': f'Expiró el {fecha_doc}.'
                    })
                elif fecha_doc <= limite_30_dias:
                    notificaciones.append({
                        'tipo': 'warning',
                        'categoria': 'Vehículo',
                        'titulo': f'{nombre_doc} por Vencer: {v.patente}',
                        'mensaje': f'Vence el {fecha_doc}.'
                    })

    for r in SolicitudReserva.objects.select_related('cliente').all().order_by('-created_at')[:10]:
        notificaciones.append({
            'tipo': 'info',
            'categoria': 'Reserva',
            'titulo': f'Nueva Reserva #{r.id}',
            'mensaje': f'Cliente: {r.cliente.nombre} - Destino: {r.destino} ({r.fecha_viaje}).'
        })
        if hasattr(r, 'operacion'):
            if r.operacion.estado_pago_90 == 'EN_ESPERA':
                notificaciones.append({
                    'tipo': 'warning',
                    'categoria': 'Pago Pendiente',
                    'titulo': f'Cobro Pendiente (90%) - Reserva #{r.id}',
                    'mensaje': f'Saldo: ${r.saldo_pendiente_90} USD por cobrar a {r.cliente.nombre}.'
                })
            elif r.operacion.estado_pago_90 == 'PAGADO':
                notificaciones.append({
                    'tipo': 'success',
                    'categoria': 'Pago Completado',
                    'titulo': f'Pago 100% Liquidado - Reserva #{r.id}',
                    'mensaje': f'El cliente {r.cliente.nombre} completó el 100% (${r.costo_total} USD).'
                })

    return Response(notificaciones, status=status.HTTP_200_OK)