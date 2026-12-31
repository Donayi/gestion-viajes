"""Contrato común del paquete y su registro. NULL histórico no acredita compatibilidad."""

PACKAGE_FORMAT_VERSION = 1


def supported_format_version(value: object) -> bool:
    return type(value) is int and value == PACKAGE_FORMAT_VERSION
