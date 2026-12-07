from models.model_cancelacion import InputV1Cancelacion
from pymongo import MongoClient
from copy import deepcopy
from datetime import datetime
import requests
import json


def procesa_cancelacion_v1(input_cancelacion: InputV1Cancelacion) -> dict:
    solicitud_cancelacion = {
        "rfc": input_cancelacion.rfcEmisor ,
        "uuid": input_cancelacion.uuid,
        "cveMotivo": input_cancelacion.cveMotivo,
        "folioSustitucion": input_cancelacion.uuidSustitucion if input_cancelacion.uuidSustitucion is not None else "",
        "serie": input_cancelacion.serie if input_cancelacion.serie is not None else "",
        "folio": input_cancelacion.folio if input_cancelacion.folio is not None else "",
        "totalFactura": input_cancelacion.total if input_cancelacion.total is not None else "",
        "rfcReceptor": input_cancelacion.rfcReceptor if input_cancelacion.rfcReceptor is not None else ""
    }

    return solicitud_cancelacion


def enviar_solicitud_cancelacion(
    endpoint: str, solicitud: dict, endpoint_archivos: str, modo: str,
    cliente: str, base_url_acuses_dummy: str = "https://apps.com"
) -> tuple:
    """Devuelve (respuesta, UUID), simulando acuses o enviando JSON al proveedor.

    El modo real conserva el contrato original del proveedor (codigo/mensaje).
    endpoint_archivos se mantiene en la firma por compatibilidad; no se consulta.
    Las URLs del dummy son ilustrativas y no generan archivos.
    """

    if modo == "dummy":
        uuid = solicitud["uuid"]
        base_url = base_url_acuses_dummy.rstrip("/")
        return {
            "mensaje": " Cancelado Sin Aceptación",
            "codigo": 1,
            "xml": f"{base_url}/{cliente}/acuses/{uuid}.xml",
            "pdf": f"{base_url}/{uuid}/acuses/{uuid}.pdf"
        }, uuid

    if modo == "real":
        headers = {
            "Content-Type": "application/json"
        }
        response_cancelacion = requests.post(endpoint, headers=headers, data=json.dumps(solicitud))
        if response_cancelacion.status_code not in [200, 201]:
            return {
                "mensaje": f"Error durante la cancelación, HTTP: {response_cancelacion.status_code}",
                "codigo": 0,
                "xml": None,
                "pdf": None
            }, solicitud["uuid"]

        response_cancelacion = response_cancelacion.json()
        if response_cancelacion["codigo"] in [200, 201]:
            return {
                "mensaje": "Cancelación Exitosa",
                "codigo": 1,
                "xml": None,
                "pdf": None
            }, solicitud["uuid"]

        return {
                "mensaje": f"Error durante la cancelación, Motivo: {response_cancelacion['mensaje']}",
                "codigo": 0,
                "xml": None,
                "pdf": None
            }, solicitud["uuid"]

    raise ValueError("Modo de cancelación inválido: use 'dummy' o 'real'")


def guarda_response_mongo(response: dict, uuid_solicitud: str, cliente: str, conn: MongoClient, payload: str, modo: str = "real") -> None:
    response_copy = deepcopy(response)
    db = conn[cliente]
    collection = db["cu_cancelacion_dummy" if modo == "dummy" else "cu"]
    response_copy["_id"] = uuid_solicitud
    response_copy["proceso"] = "cancelacion"
    response_copy["modo_cancelacion"] = modo
    response_copy["fecha_procesamiento"] = datetime.now()
    response_copy["input_payload"] = payload
    _ = collection.update_one({"_id": uuid_solicitud}, {'$set': response_copy}, upsert=True)
