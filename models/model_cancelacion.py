from pydantic import BaseModel
from typing import Optional


class InputV1Cancelacion(BaseModel):
    rfcEmisor: str
    rfcReceptor: Optional[str] = None
    uuid: str
    total: Optional[str] = None
    cveMotivo: str
    uuidSustitucion: Optional[str] = None
    serie: Optional[str] = None
    folio: Optional[str] = None