import os

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.uploadedfile import UploadedFile
from rest_framework import serializers

from .models import SolicitudReserva, ReservaOperativa, Cliente, Tarifa, Vehiculo, Conductor

User = get_user_model()

ALLOWED_DOC_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.pdf'}
ALLOWED_DOC_CONTENT_TYPES = {'image/jpeg', 'image/jpg', 'image/png', 'application/pdf'}
MAX_DOC_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB


class ClienteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Cliente
        fields = '__all__'

    def validate_edad(self, value):
        if value is not None and (value < 0 or value > 120):
            raise serializers.ValidationError('La edad debe estar entre 0 y 120 años.')
        return value

    def validate_foto_documento(self, value):
        if isinstance(value, UploadedFile):
            ext = os.path.splitext(value.name)[1].lower()
            if ext not in ALLOWED_DOC_EXTENSIONS:
                raise serializers.ValidationError(
                    'Formato de documento no permitido. Usa JPG, PNG o PDF.'
                )
            content_type = (getattr(value, 'content_type', '') or '').lower()
            if content_type and content_type not in ALLOWED_DOC_CONTENT_TYPES:
                raise serializers.ValidationError(
                    'Tipo MIME de archivo no permitido. Usa JPG, PNG o PDF.'
                )
            if value.size > MAX_DOC_SIZE_BYTES:
                raise serializers.ValidationError(
                    'El documento supera el tamaño máximo permitido (5 MB).'
                )
        return value


class SolicitudReservaSerializer(serializers.ModelSerializer):
    cliente_detalles = ClienteSerializer(source='cliente', read_only=True)

    class Meta:
        model = SolicitudReserva
        fields = '__all__'

    def validate_cantidad_pasajeros(self, value):
        if value is None or value < 1 or value > 46:
            raise serializers.ValidationError('La cantidad de pasajeros debe estar entre 1 y 46.')
        return value

    def validate_costo_total(self, value):
        if value is None or value < 0:
            raise serializers.ValidationError('El costo total no puede ser negativo.')
        return value

    def create(self, validated_data):
        solicitud = SolicitudReserva.objects.create(**validated_data)
        ReservaOperativa.objects.create(solicitud=solicitud, estado_pago_90='EN_ESPERA')
        return solicitud


class TarifaSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tarifa
        fields = '__all__'


class VehiculoSerializer(serializers.ModelSerializer):
    conductor_nombre = serializers.CharField(source='conductor_actual.nombre', read_only=True)

    class Meta:
        model = Vehiculo
        fields = '__all__'


class ConductorSerializer(serializers.ModelSerializer):
    class Meta:
        model = Conductor
        fields = '__all__'


class ReservaOperativaSerializer(serializers.ModelSerializer):
    solicitud_detalles = SolicitudReservaSerializer(source='solicitud', read_only=True)
    conductor_nombre = serializers.CharField(source='conductor.nombre', read_only=True)
    vehiculo_patente = serializers.CharField(source='vehiculo.patente', read_only=True)

    class Meta:
        model = ReservaOperativa
        fields = '__all__'


class UsuarioSerializer(serializers.ModelSerializer):
    role = serializers.ChoiceField(
        choices=[('admin', 'Administrador'), ('operator', 'Operador')],
        required=False,
    )
    password = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        style={'input_type': 'password'},
    )
    nombre_completo = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = User
        fields = [
            'id',
            'username',
            'first_name',
            'last_name',
            'nombre_completo',
            'email',
            'role',
            'password',
            'is_active',
            'is_staff',
            'is_superuser',
            'last_login',
            'date_joined',
        ]
        read_only_fields = [
            'id',
            'is_staff',
            'is_superuser',
            'last_login',
            'date_joined',
            'nombre_completo',
        ]

    def get_nombre_completo(self, obj):
        full = obj.get_full_name().strip()
        if full:
            return full
        perfil = getattr(obj, 'perfil', None)
        nombre_perfil = getattr(perfil, 'nombre_completo', None) if perfil else None
        return nombre_perfil or obj.username

    def to_representation(self, instance):
        data = super().to_representation(instance)
        group_names = {g.name for g in instance.groups.all()}
        es_admin = (
            instance.is_superuser
            or 'Administrador' in group_names
            or (instance.is_staff and 'Operador' not in group_names)
        )
        data['role'] = 'admin' if es_admin else 'operator'
        return data

    def validate_username(self, value):
        value = value.strip()
        if ' ' in value:
            raise serializers.ValidationError('El nombre de usuario no puede contener espacios.')
        return value

    def validate_password(self, value):
        if value:
            try:
                validate_password(value, user=self.instance)
            except DjangoValidationError as exc:
                raise serializers.ValidationError(list(exc.messages))
        return value

    def validate(self, attrs):
        if self.instance is None and not attrs.get('password'):
            raise serializers.ValidationError(
                {'password': 'Debes ingresar una contraseña para crear la cuenta.'}
            )
        return attrs

    def _sync_groups(self, user, role):
        admin_group, _ = Group.objects.get_or_create(name='Administrador')
        op_group, _ = Group.objects.get_or_create(name='Operador')
        if role == 'admin':
            user.groups.remove(op_group)
            user.groups.add(admin_group)
        elif role == 'operator':
            user.groups.remove(admin_group)
            user.groups.add(op_group)

    def create(self, validated_data):
        role = validated_data.pop('role', 'operator')
        password = validated_data.pop('password')
        user = User(**validated_data)
        user.set_password(password)
        if role == 'admin':
            user.is_staff = True
            user.is_superuser = True
        else:
            user.is_staff = False
            user.is_superuser = False
        user.save()
        self._sync_groups(user, role)
        return user

    def update(self, instance, validated_data):
        role = validated_data.pop('role', None)
        password = validated_data.pop('password', None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        if role == 'admin':
            instance.is_staff = True
            instance.is_superuser = True
        elif role == 'operator':
            instance.is_staff = False
            instance.is_superuser = False

        if password:
            instance.set_password(password)

        instance.save()
        if role is not None:
            self._sync_groups(instance, role)
        return instance