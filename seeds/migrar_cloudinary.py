"""
Migración única de imágenes de una cuenta de Cloudinary anterior a la actual.

Copia a la cuenta configurada (CLOUDINARY_*) toda imagen cuya URL pertenezca a
otra cuenta y actualiza esa URL en la base de datos:

    imagenes.url
    config.logo_url, config.favicon_url
    venta_pagos.comprobante_url

Incluye registros eliminados lógicamente, por si se restauran. Cloudinary
descarga cada imagen directamente desde su URL anterior y guarda el original
sin transformaciones, en la misma carpeta y con el mismo formato de URL que
usaría el código actual. La cuenta anterior no se modifica: queda de respaldo.

Uso:
    python -m seeds.migrar_cloudinary            → solo lista lo que migraría
    python -m seeds.migrar_cloudinary --aplicar  → copia y actualiza la base

Es repetible: las URLs que ya son de la cuenta actual se saltan. Si alguna
copia falla, no se modifica la base y se eliminan las copias ya hechas.
"""

import argparse
import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import cloudinary.uploader
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.core.base_model import utc_now
from app.core.config import Settings, get_settings
from app.core.database import check_database_connection, close_database, initialize_database
from app.core.logging import get_logger, setup_logging
import app.domains.model_registry  # noqa: F401
from app.domains.config.models import Config
from app.domains.imagenes.models import Imagen
from app.domains.imagenes.services import ImagenService
from app.domains.producto_colores.models import ProductoColor
from app.domains.venta_pagos.models import VentaPago
from app.domains.venta_pagos.services import COMPROBANTES_FOLDER
from app.integrations.cloudinary import UPLOADS_PREFIX, CloudinaryService, configure_cloudinary


logger = get_logger(__name__)

CLOUD_NAME_RE = re.compile(r"^https?://res\.cloudinary\.com/([^/]+)/")


@dataclass
class Pendiente:
    """Una URL de la cuenta anterior y dónde debe quedar en la cuenta actual."""

    descripcion: str
    url: str
    destino: dict[str, str]
    asignar: Callable[[str], None]
    registro: Any
    nueva_url: str | None = field(default=None)


def es_de_otra_cuenta(url: str | None, cloud_name: str) -> bool:
    if not url:
        return False
    coincidencia = CLOUD_NAME_RE.match(url)
    return coincidencia is not None and coincidencia.group(1) != cloud_name


async def buscar_pendientes(db_session: AsyncSession, settings: Settings) -> list[Pendiente]:
    cloud_name = settings.CLOUDINARY_CLOUD_NAME or ""
    carpeta = settings.CLOUDINARY_FOLDER_NAME
    pendientes: list[Pendiente] = []

    # Imágenes de producto: mismo formato que POST /imagenes/uploads, ya en la
    # carpeta de su color, para que is_uploaded_image_url las acepte.
    filas = await db_session.execute(
        select(Imagen, ProductoColor.producto_id)
        .join(ProductoColor, ProductoColor.id == Imagen.producto_color_id)
        .order_by(Imagen.created_at)
    )
    for imagen, producto_id in filas.all():
        if not es_de_otra_cuenta(imagen.url, cloud_name):
            continue
        subcarpeta = ImagenService.folder_for(producto_id, imagen.producto_color_id)
        pendientes.append(
            Pendiente(
                descripcion=f"imagenes.url id={imagen.id}" + (" (eliminada)" if imagen.is_deleted else ""),
                url=imagen.url,
                destino={
                    "asset_folder": f"{carpeta}/{subcarpeta}",
                    "public_id_prefix": f"{carpeta}/{UPLOADS_PREFIX}",
                },
                asignar=lambda url, r=imagen: setattr(r, "url", url),
                registro=imagen,
            )
        )

    config = (await db_session.execute(select(Config))).scalar_one_or_none()
    if config is not None:
        for campo in ("logo_url", "favicon_url"):
            url = getattr(config, campo)
            if es_de_otra_cuenta(url, cloud_name):
                pendientes.append(
                    Pendiente(
                        descripcion=f"config.{campo}",
                        url=url,
                        destino={"folder": f"{carpeta}/config"},
                        asignar=lambda nueva, c=campo, r=config: setattr(r, c, nueva),
                        registro=config,
                    )
                )

    pagos = await db_session.execute(
        select(VentaPago).where(VentaPago.comprobante_url.is_not(None)).order_by(VentaPago.created_at)
    )
    for pago in pagos.scalars().all():
        if not es_de_otra_cuenta(pago.comprobante_url, cloud_name):
            continue
        pendientes.append(
            Pendiente(
                descripcion=f"venta_pagos.comprobante_url id={pago.id}" + (" (eliminado)" if pago.is_deleted else ""),
                url=pago.comprobante_url,
                destino={"folder": f"{carpeta}/{COMPROBANTES_FOLDER}"},
                asignar=lambda url, r=pago: setattr(r, "comprobante_url", url),
                registro=pago,
            )
        )

    return pendientes


async def copiar(pendiente: Pendiente) -> str:
    # Cloudinary descarga la imagen desde la URL anterior; el SDK es síncrono.
    respuesta = await asyncio.to_thread(
        cloudinary.uploader.upload,
        pendiente.url,
        resource_type="image",
        **pendiente.destino,
    )
    url = respuesta.get("secure_url")
    if not url:
        raise RuntimeError(f"Cloudinary no devolvió la URL de {pendiente.descripcion}")
    return url


async def migrar(settings: Settings, aplicar: bool) -> None:
    if not settings.CLOUDINARY_CLOUD_NAME or not settings.CLOUDINARY_API_KEY or not settings.CLOUDINARY_API_SECRET:
        raise RuntimeError("Faltan CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY o CLOUDINARY_API_SECRET.")
    configure_cloudinary(settings)
    engine, session_factory = initialize_database(settings)

    try:
        await check_database_connection(engine)
        logger.info(
            "Entorno=%s · cuenta destino=%s · carpeta=%s",
            settings.ENVIRONMENT, settings.CLOUDINARY_CLOUD_NAME, settings.CLOUDINARY_FOLDER_NAME,
        )

        async with session_factory() as db_session:
            pendientes = await buscar_pendientes(db_session, settings)
            if not pendientes:
                logger.info("No hay imágenes de otra cuenta: nada que migrar.")
                return

            for pendiente in pendientes:
                logger.info("Pendiente: %s → %s", pendiente.descripcion, pendiente.url)
            logger.info("Total: %s imágenes por migrar.", len(pendientes))

            if not aplicar:
                logger.info("Modo prueba: no se copió ni modificó nada. Ejecuta con --aplicar para migrar.")
                return

            copiadas: list[str] = []
            try:
                for pendiente in pendientes:
                    pendiente.nueva_url = await copiar(pendiente)
                    copiadas.append(pendiente.nueva_url)
                    logger.info("Copiada: %s → %s", pendiente.descripcion, pendiente.nueva_url)

                ahora = utc_now()
                for pendiente in pendientes:
                    pendiente.asignar(pendiente.nueva_url)
                    # Cambio del sistema, no de un usuario: updated_by queda vacío.
                    pendiente.registro.updated_at = ahora
                    pendiente.registro.updated_by = None
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                logger.exception("La migración falló: la base no se modificó. Eliminando las copias hechas...")
                for url in copiadas:
                    await CloudinaryService.safe_delete_image(url)
                raise

            logger.info(
                "Migración completada: %s imágenes. La cuenta anterior no se modificó y queda de respaldo.",
                len(pendientes),
            )
    finally:
        await close_database(engine)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--aplicar", action="store_true", help="Copiar las imágenes y actualizar la base.")
    args = parser.parse_args()
    app_settings = get_settings()
    setup_logging(app_settings)
    asyncio.run(migrar(app_settings, args.aplicar))
