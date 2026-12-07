import xml.etree.ElementTree as ET
from pymysql import connect
import xmltodict
import requests
from pymongo import MongoClient
from typing import Tuple, Optional, Union, Dict, Any
import re
import os
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CARTA_PORTE_NS = "http://www.sat.gob.mx/CartaPorte20"


def procesa_xml_v1(
    xml_body: str, 
    conn_mysql: connect, 
    conn_mongo: MongoClient,
    cliente: str = None,
    mapping: Dict[str, Any] = None,
    db_name: str = None
) -> Tuple[str, str]:
    """
    Procesa un XML de factura y genera el XML para timbrado.
    
    Args:
        xml_body: XML de entrada
        conn_mysql: Conexión MySQL
        conn_mongo: Conexión MongoDB
        cliente: Nombre del cliente (opcional, default usa 'autotodo' para compatibilidad)
        mapping: Mapping de campos (opcional, si no se provee se obtiene de MongoDB)
        db_name: Nombre de la base de datos de entidades (requerido para obtener datos de entidades)
                 Debe obtenerse desde client_config['mysql']['database']
    
    Returns:
        Tuple de (xml_timbrar, id_ticket)
    """
    # Usar cliente por defecto si no se especifica (compatibilidad backwards)
    if cliente is None:
        cliente = "autotodo"
    
    # Obtener mapping si no se provee
    if mapping is None:
        mapping = obtiene_mapping(cliente, conn_mongo)
    
    datos_xml_body = procesa_xml_entrada(xml_body)

    # Detectar el nodo raíz de forma flexible (sin importar el prefijo del namespace)
    root_key = None
    datos_documento = None
    es_formato_sat_directo = False
    
    # Primero verificar si es formato SAT directo (Comprobante como raíz)
    for key in datos_xml_body.keys():
        if 'comprobante' in key.lower():
            # Es formato SAT directo: <cfdi:Comprobante> como raíz
            root_key = key
            datos_documento = datos_xml_body[key]
            es_formato_sat_directo = True
            print(f"[DEBUG] Formato SAT directo detectado. Nodo raíz: {root_key}")
            break
    
    # Si es formato SAT directo, usar el procesador especializado
    if es_formato_sat_directo:
        print(f"[DEBUG] Usando procesador SAT directo para cliente '{cliente}'")
        from utils.util_emision_sat import procesa_xml_sat_directo
        return procesa_xml_sat_directo(xml_body, conn_mysql, db_name, cliente)
    
    # Si no es formato SAT directo, buscar el wrapper (factura/FactDocMX)
    if not es_formato_sat_directo:
        for key in datos_xml_body.keys():
            key_lower = key.lower()
            if 'factura' in key_lower or 'factdocmx' in key_lower:
                root_key = key
                datos_documento = datos_xml_body[key]
                print(f"[DEBUG] Formato con wrapper detectado. Nodo raíz: {root_key}")
                break
    
    # Si aún no se encontró, usar la primera clave
    if root_key is None and len(datos_xml_body) > 0:
        root_key = list(datos_xml_body.keys())[0]
        datos_documento = datos_xml_body[root_key]
        # Verificar si esta clave es un Comprobante
        if 'comprobante' in root_key.lower():
            es_formato_sat_directo = True
            print(f"[DEBUG] Detectado SAT directo en fallback. Usando procesador especializado.")
            from utils.util_emision_sat import procesa_xml_sat_directo
            return procesa_xml_sat_directo(xml_body, conn_mysql, db_name, cliente)
        print(f"[DEBUG] Usando nodo raíz detectado automáticamente: {root_key} (SAT directo: {es_formato_sat_directo})")
    
    if datos_documento is None:
        raise Exception(f"No se pudo detectar el nodo raíz del XML. Claves encontradas: {list(datos_xml_body.keys())}")

    xml_root = None
    mapping_complemento = obtiene_mapping_complemento(mapping, 'CFDI_40_API')
    for key, map_items in mapping_complemento.items():
        if key == 'CONCEPTO':
            datos_conceptos = []
            # Extraer conceptos del documento
            # En formato wrapper (factura, FactDocMX): Conceptos está directamente en datos_documento
            # En formato SAT directo (Comprobante): Conceptos está en el root
            if es_formato_sat_directo:
                # Formato SAT directo: <Comprobante><Conceptos><Concepto/></Conceptos></Comprobante>
                # datos_documento ya ES el Comprobante
                conceptos_data = datos_documento.get('Conceptos', {}).get('Concepto', [])
            else:
                # Formato wrapper: <factura><Conceptos><Concepto/></Conceptos></factura>
                # datos_documento es el contenido de factura/FactDocMX
                # Los Conceptos están directamente en datos_documento, NO en un Comprobante anidado
                conceptos_data = datos_documento.get('Conceptos', {}).get('Concepto', [])
            
            if isinstance(conceptos_data, dict):
                conceptos_data = [conceptos_data]

            for concepto in conceptos_data:
                xml_root_c = None
                
                # Mapear impuestos del concepto si existen
                # El mapping espera que los impuestos estén en una estructura específica
                if 'Impuestos' in concepto:
                    impuestos_data = concepto['Impuestos']
                    if isinstance(impuestos_data, dict) and 'Impuesto' in impuestos_data:
                        impuestos_concepto = impuestos_data['Impuesto']
                        if isinstance(impuestos_concepto, dict):
                            impuestos_concepto = [impuestos_concepto]
                        # Mantener la estructura original para el mapping
                        concepto['Impuestos']['Impuesto'] = impuestos_concepto
                
                # El mapping usa rutas como "factura,Conceptos,Concepto,..."
                # Necesitamos envolver el concepto con la estructura completa
                concepto_para_mapeo = {
                    root_key: {
                        'Conceptos': {
                            'Concepto': concepto
                        }
                    }
                }
                
                xml_root_c = extrae_info(mapping_complemento["CONCEPTO"], concepto_para_mapeo, xml_root_c)

                # Procesamiento especial para impuestos del concepto
                # extrae_info solo procesa el primer impuesto, necesitamos procesar todos
                if 'Impuestos' in concepto and xml_root_c is not None:
                    impuestos_data = concepto['Impuestos']
                    impuestos_list = []

                    # Normalizar múltiples estructuras posibles a una lista uniforme
                    if isinstance(impuestos_data, dict):
                        if 'Impuesto' in impuestos_data:
                            impuestos_list = impuestos_data['Impuesto']
                        else:
                            # Estructura SAT típica: Impuestos/Traslados/Traslado y/o Impuestos/Retenciones/Retencion
                            tras = []
                            rets = []
                            tras_container = impuestos_data.get('Traslados') or {}
                            ret_container = impuestos_data.get('Retenciones') or {}
                            if isinstance(tras_container, dict):
                                tras = tras_container.get('Traslado') or []
                            if isinstance(ret_container, dict):
                                rets = ret_container.get('Retencion') or []

                            if isinstance(tras, dict):
                                tras = [tras]
                            if isinstance(rets, dict):
                                rets = [rets]

                            # Marcar tipo para routing a trasladados/retenidos
                            impuestos_list = []
                            for t in tras if isinstance(tras, list) else []:
                                if isinstance(t, dict):
                                    t = dict(t)
                                    t.setdefault('Tipo', 'TRASLADO')
                                    impuestos_list.append(t)
                            for r in rets if isinstance(rets, list) else []:
                                if isinstance(r, dict):
                                    r = dict(r)
                                    r.setdefault('Tipo', 'RETENCION')
                                    impuestos_list.append(r)

                    if isinstance(impuestos_list, dict):
                        impuestos_list = [impuestos_list]

                    if isinstance(impuestos_list, list) and impuestos_list:
                        # Verificar si hay al menos un impuesto con valores
                        tiene_valores = False
                        for imp in impuestos_list:
                            if isinstance(imp, dict):
                                for valor in imp.values():
                                    if valor and str(valor).strip():
                                        tiene_valores = True
                                        break
                            if tiene_valores:
                                break

                        # Dovela/PAC: cada partida se representa como <conceptos ...> (plural)
                        nodo_destino_impuestos = (
                            xml_root_c.find(".//conceptos")
                            or xml_root_c.find("conceptos")
                        )
                        if nodo_destino_impuestos is not None:
                            # Importante: NO renombrar a singular; se requiere <conceptos ...>

                            if tiene_valores:
                                # Eliminar nodo impuestos existente (creado por extrae_info) para evitar duplicados
                                nodo_impuestos_viejo = nodo_destino_impuestos.find("impuestos")
                                if nodo_impuestos_viejo is not None:
                                    nodo_destino_impuestos.remove(nodo_impuestos_viejo)

                                nodo_impuestos = ET.SubElement(nodo_destino_impuestos, "impuestos")

                                # Dovela/PAC: NO duplicar trasladados/retenidos. Se usa 1 nodo por tipo.
                                total_base_tras = Decimal("0")
                                total_importe_tras = Decimal("0")
                                total_base_ret = Decimal("0")
                                total_importe_ret = Decimal("0")

                                attrs_tras: Dict[str, str] = {}
                                attrs_ret: Dict[str, str] = {}

                                for impuesto in impuestos_list:
                                    if not isinstance(impuesto, dict):
                                        continue

                                    tiene_valores_imp = False
                                    for valor in impuesto.values():
                                        if valor and str(valor).strip():
                                            tiene_valores_imp = True
                                            break
                                    if not tiene_valores_imp:
                                        continue

                                    tipo = str(impuesto.get('Tipo', '') or impuesto.get('tipo', '')).upper()

                                    base = impuesto.get('Base') or impuesto.get('base')
                                    importe = impuesto.get('Importe') or impuesto.get('importe')
                                    clave = impuesto.get('ClaveImpuesto') or impuesto.get('Impuesto') or impuesto.get('impuesto')
                                    tasa = impuesto.get('Tasa') or impuesto.get('TasaOCuota') or impuesto.get('tasaOCuota') or impuesto.get('tasaocuota')
                                    tipo_factor = impuesto.get('TipoFactor') or impuesto.get('tipoFactor') or impuesto.get('tipofactor')

                                    d_base = _parse_decimal(base)
                                    d_importe = _parse_decimal(importe)

                                    if tipo in ('RETENCION', 'R'):
                                        if d_base is not None:
                                            total_base_ret += d_base
                                        if d_importe is not None:
                                            total_importe_ret += d_importe
                                        if clave and 'impuesto' not in attrs_ret:
                                            attrs_ret['impuesto'] = str(clave)
                                        if tasa and 'tasaOCuota' not in attrs_ret:
                                            attrs_ret['tasaOCuota'] = str(tasa)
                                        if tipo_factor and 'tipoFactor' not in attrs_ret:
                                            attrs_ret['tipoFactor'] = str(tipo_factor)
                                    else:
                                        if d_base is not None:
                                            total_base_tras += d_base
                                        if d_importe is not None:
                                            total_importe_tras += d_importe
                                        if clave and 'impuesto' not in attrs_tras:
                                            attrs_tras['impuesto'] = str(clave)
                                        if tasa and 'tasaOCuota' not in attrs_tras:
                                            attrs_tras['tasaOCuota'] = str(tasa)
                                        if tipo_factor and 'tipoFactor' not in attrs_tras:
                                            attrs_tras['tipoFactor'] = str(tipo_factor)

                                # Crear nodos únicos por tipo (atributos directos en plural)
                                if total_base_tras != Decimal("0") or total_importe_tras != Decimal("0") or attrs_tras:
                                    nodo_trasladados = ET.SubElement(nodo_impuestos, "trasladados")
                                    if total_base_tras != Decimal("0"):
                                        nodo_trasladados.set('base', _format_2_dec(total_base_tras))
                                    if total_importe_tras != Decimal("0"):
                                        nodo_trasladados.set('importe', _format_2_dec(total_importe_tras))
                                    for k_attr, v_attr in attrs_tras.items():
                                        if v_attr and str(v_attr).strip() != "":
                                            nodo_trasladados.set(k_attr, str(v_attr))

                                if total_base_ret != Decimal("0") or total_importe_ret != Decimal("0") or attrs_ret:
                                    nodo_retenidos = ET.SubElement(nodo_impuestos, "retenidos")
                                    if total_base_ret != Decimal("0"):
                                        nodo_retenidos.set('base', _format_2_dec(total_base_ret))
                                    if total_importe_ret != Decimal("0"):
                                        nodo_retenidos.set('importe', _format_2_dec(total_importe_ret))
                                    for k_attr, v_attr in attrs_ret.items():
                                        if v_attr and str(v_attr).strip() != "":
                                            nodo_retenidos.set(k_attr, str(v_attr))
                            else:
                                if nodo_destino_impuestos.find("impuestos") is None:
                                    ET.SubElement(nodo_destino_impuestos, "impuestos")

                if "Opciones" in concepto and isinstance(concepto["Opciones"], dict) and concepto["Opciones"].get(
                        "InformacionAduanera", None):
                    if isinstance(concepto["Opciones"]["InformacionAduanera"], dict):
                        concepto["Opciones"]["InformacionAduanera"] = [concepto["Opciones"]["InformacionAduanera"]]

                    for pedimento in concepto["Opciones"]["InformacionAduanera"]:
                        nodo_aduana = ET.Element("aduana")
                        nodo_aduana.set("numeroPedimento", agregar_espacio_extra(pedimento["NumeroDePedimento"]))
                        nodo_concepto_dest = xml_root_c.find(".//conceptos") or xml_root_c.find("conceptos")
                        if nodo_concepto_dest is not None:
                            nodo_concepto_dest.append(nodo_aduana)
                        flex_lines_pedimento = genera_flex_line_pedimento(pedimento)
                        for f in flex_lines_pedimento:
                            if nodo_concepto_dest is not None:
                                nodo_concepto_dest.append(f)

                datos_conceptos.append(xml_root_c)

            for concepto in datos_conceptos:
                if xml_root is None or concepto is None:
                    continue

                nodo_comprobante = xml_root.find("comprobante")
                if nodo_comprobante is None:
                    continue

                # Dovela/PAC: cada partida debe ser un nodo <conceptos ...> directo bajo <comprobante>
                nodo_partida = concepto.find(".//conceptos") or concepto.find("conceptos")
                if nodo_partida is None:
                    continue

                nodo_comprobante.append(nodo_partida)

        elif key == "RELACIONADO":
            # Procesar CfdiRelacionados del esquema
            if es_formato_sat_directo:
                # En formato SAT directo, los datos están directamente en datos_documento
                tipo_relacion = datos_documento.get('CfdiRelacionadosTipo', '')
                cfdi_relacionados = datos_documento.get('CfdiRelacionados', {})
            else:
                # En formato wrapper, buscar en Comprobante
                comprobante_data = datos_documento.get('Comprobante', {})
                tipo_relacion = comprobante_data.get('CfdiRelacionadosTipo', '')
                cfdi_relacionados = comprobante_data.get('CfdiRelacionados', {})
            
            if cfdi_relacionados:
                datos_cfdirel = []
                uuids = cfdi_relacionados.get('UUID', [])
                
                # Asegurar que uuids es una lista
                if not isinstance(uuids, list):
                    if uuids:  # Si hay un UUID
                        uuids = [uuids]
                    else:
                        uuids = []
                
                # Filtrar UUIDs vacíos
                uuids = [uuid for uuid in uuids if uuid]
                
                for uuid in uuids:
                    nodo_cfdirel = ET.Element("cfdiRel")
                    nodo_cfdirel.set("tipoRelacion", tipo_relacion)
                    nodo_cfdirel.set("uuidRelacionado", uuid)
                    datos_cfdirel.append(nodo_cfdirel)
                
                for cfdirel in datos_cfdirel:
                    if xml_root is not None:
                        nodo_comprobante = xml_root.find("comprobante")
                        if nodo_comprobante is not None:
                            nodo_comprobante.append(cfdirel)
        elif key == "PAGOS":
            # Se omite ya que se procesa dinámicamente en genera_complemento_pago
            continue
        else:
            xml_root = extrae_info(map_items, datos_xml_body, xml_root)

    # Manejo especial para InformacionGlobal.Peridiocidad (error ortográfico que espera el PAC)
    if 'InformacionGlobal' in datos_documento:
        info_global = datos_documento['InformacionGlobal']
        # El PAC espera "peridiocidad" (sin la 'o') - error ortográfico intencional del PAC
        periodicidad_valor = info_global.get('Peridiocidad') or info_global.get('Periodicidad')
        
        if periodicidad_valor and xml_root is not None:
            nodo_comprobante = xml_root.find("comprobante")
            if nodo_comprobante is not None:
                nodo_info_global = nodo_comprobante.find("informacionGlobal")
                if nodo_info_global is not None:
                    # Agregar o actualizar el atributo peridiocidad (sin la 'o')
                    nodo_info_global.set("peridiocidad", str(periodicidad_valor))

    # DatosExtra se procesa manualmente ya que no está en el mapping estándar
    # Procesar DatosExtra si existe (nuevo esquema)
    if 'DatosExtra' in datos_documento:
        datos_extra = datos_documento['DatosExtra']
        # Mapear campos de DatosExtra a flexHeaders o attributes
        if datos_extra.get('FolioInterno'):
            nodo_flex = ET.Element("flexHeaders")
            nodo_flex.attrib = {"clave": "FolioInterno", "nombre": "FolioInterno", "valor": datos_extra['FolioInterno']}
            if xml_root is not None:
                nodo_comprobante = xml_root.find("comprobante")
                if nodo_comprobante is not None:
                    nodo_comprobante.append(nodo_flex)
        
        # EmailXML1 y EmailPDF1
        if datos_extra.get('EmailXML1') or datos_extra.get('EmailPDF1'):
            nodo_flex = ET.Element("flexHeaders")
            email_value = datos_extra.get('EmailXML1', '') or datos_extra.get('EmailPDF1', '')
            nodo_flex.attrib = {"clave": "Email", "nombre": "Email", "valor": email_value}
            if xml_root is not None:
                nodo_comprobante = xml_root.find("comprobante")
                if nodo_comprobante is not None:
                    nodo_comprobante.append(nodo_flex)
        
        # FoliosRelacion -> GRW_NUM_ASOCIADO_NC
        if datos_extra.get('FoliosRelacion'):
            nodo_flex = ET.Element("flexHeaders")
            nodo_flex.attrib = {"clave": "GRW_NUM_ASOCIADO_NC", "nombre": "GRW_NUM_ASOCIADO_NC", "valor": datos_extra['FoliosRelacion']}
            if xml_root is not None:
                nodo_comprobante = xml_root.find("comprobante")
                if nodo_comprobante is not None:
                    nodo_comprobante.append(nodo_flex)

        # PedidoCliente -> PedidoCliente
        if datos_extra.get('PedidoCliente'):
            nodo_flex = ET.Element("flexHeaders")
            nodo_flex.attrib = {"clave": "PedidoCliente", "nombre": "PedidoCliente", "valor": datos_extra['PedidoCliente']}
            if xml_root is not None:
                nodo_comprobante = xml_root.find("comprobante")
                if nodo_comprobante is not None:
                    nodo_comprobante.append(nodo_flex)

        # NoOrdenCompra -> NoOrdenCompra
        if datos_extra.get('NoOrdenCompra'):
            nodo_flex = ET.Element("flexHeaders")
            nodo_flex.attrib = {"clave": "NoOrdenCompra", "nombre": "NoOrdenCompra", "valor": datos_extra['NoOrdenCompra']}
            if xml_root is not None:
                nodo_comprobante = xml_root.find("comprobante")
                if nodo_comprobante is not None:
                    nodo_comprobante.append(nodo_flex)

    if xml_root is None:
        raise Exception("No se pudo construir el XML raíz")
    
    nodo_comprobante_root = xml_root.find("comprobante")
    if nodo_comprobante_root is None:
        raise Exception("No se encontró el nodo comprobante")
    
    xml_root = nodo_comprobante_root
    tipo_comprobante = xml_root.get("tipoComprobante")
    xml_root, id_ticket = acompleta_datos(xml_root, conn_mysql, db_name=db_name)

    # COMPLEMENTO: Procesar Pago y Carta Porte. Se agrega CartaPorte si existe
    complemento = datos_documento.get("Complemento") or datos_documento.get("Complementos")
    if complemento:
        datos_documento["Complemento"] = complemento
        
    if complemento and tipo_comprobante in ["P", "PAGO", "9"]:
        # Intentar generación basada en mapping; si no hay mapping para pagos, cae al XML-driven
        root_complemento = genera_complemento_pago(xml_body, mapping)
        xml_root.append(root_complemento)

    # Siempre intentar generar Carta Porte si viene en el XML de entrada
    root_complemento_cp = genera_complemento_carta_porte(xml_body)
    if root_complemento_cp is not None:
        xml_root.append(root_complemento_cp)

    xml_root = agregar_atributo_si_existe(xml_root, "base", "impuesto", "002")
    xml_root = agregar_atributo_si_existe(xml_root, "base_dr", "impuesto_dr", "002")

    # Asegurar impuestos a nivel comprobante desde la entrada (incluye retenidos)
    # Solo si el mapping no generó ya el nodo (evita duplicar trasladados/retenidos).
    if xml_root.find('impuestos') is None:
        xml_root = asegurar_impuestos_comprobante_desde_entrada(
            xml_root,
            datos_documento,
            es_formato_sat_directo,
        )

    # Totales de impuestos
    xml_root = set_total_impuestos_trasladados(xml_root)

    # Serializar XML y aplicar limpieza de prefijo fx: en etiquetas y declaración de namespace
    xml_bytes = ET.tostring(xml_root, encoding='utf-8', xml_declaration=True)
    xml_str = xml_bytes.decode('utf-8')
    # Quitar la declaración xmlns:fx si existe
    xml_str = re.sub(r"\s+xmlns:fx=(?:\"[^\"]+\"|'[^']+')", '', xml_str)
    # Quitar prefijo fx: en etiquetas (ej. <fx:Tag> -> <Tag> y </fx:Tag> -> </Tag>)
    xml_str = re.sub(r"(<\/?)[Ff][Xx]:", r"\1", xml_str)
    # Do not remove CartaPorte prefix: keep namespace prefix as 'CartaPorte' (case-sensitive)

    return xml_str, id_ticket


def obtiene_mapping(cliente: str, conn_mongo: MongoClient) -> dict:
    db = conn_mongo[cliente]
    collection = db["cu_config"]
    res = collection.find_one({"propiedad": "emision_cfdi40_api"}, {"_id": 0, "mapping": 1})
    if res and isinstance(res, dict):
        return res["mapping"]
    raise Exception("MAPPING NO CONFIGURADO PARA EMISION CFDI.")


def procesa_xml_entrada(xml_body: str) -> dict:
    datos_raw = xmltodict.parse(xml_body)
    # Limpiar prefijos tns: y fx:
    datos_raw = limpia_dict(datos_raw, 'tns:')
    datos_raw = limpia_dict(datos_raw, 'fx:')
    # Asegurar que retornamos un dict
    if isinstance(datos_raw, list):
        raise Exception("El XML debe tener un elemento raíz único")
    return datos_raw  # type: ignore


def limpia_dict(d, substring) -> Union[dict, list]:
    if isinstance(d, dict):
        new_dict = {}
        for k, v in d.items():
            # Remover el `@` del prefijo si existe
            if k.startswith('@'):
                k = k[1:]
            # Reemplazar el substring en la clave si existe
            if substring in k:
                k = k.replace(substring, '')
            # Aplicar la función recursivamente
            new_dict[k] = limpia_dict(v, substring)
        return new_dict
    elif isinstance(d, list):
        # Aplicar la función a cada elemento de la lista
        return [limpia_dict(item, substring) for item in d]
    else:
        return d


def obtiene_mapping_complemento(mapping: dict, tipo_complemento: str) -> dict:
    mapping_complemento = {}
    for k, v in mapping.items():
        if v[0]['complemento'] == tipo_complemento:
            mapping_complemento[k] = v
            continue

    return mapping_complemento


def extrae_info(map_atributos: list, datos_raw: dict, xml_root: Union[ET.Element, None]) -> ET.Element:
    for map_atributo in map_atributos:
        cadena_atributo = map_atributo["nodo_origen"] + "," + map_atributo["atributo_origen"] if map_atributo[
            "nodo_origen"] else map_atributo["atributo_origen"]
        valor_atributo = get_nested_value(datos_raw, cadena_atributo)
        if valor_atributo:
            xml_root = funcion_xml(map_atributo["nodo_destino"], map_atributo["atributo_destino"], valor_atributo,
                                   xml_root)
    
    if xml_root is None:
        raise Exception("No se pudo construir el nodo XML")
    return xml_root


def get_nested_value(d, keys) -> str:
    if isinstance(keys, str):
        keys = keys.split(',')

    current_value = d
    for key in keys:
        if isinstance(current_value, dict) and key in current_value:
            current_value = current_value[key]
            # Si el valor es una lista, tomar el primer elemento para continuar navegando
            if isinstance(current_value, list) and len(current_value) > 0:
                current_value = current_value[0]
        elif isinstance(current_value, list):
            # Si current_value es una lista, intentar acceder por índice numérico
            try:
                index = int(key)
                if 0 <= index < len(current_value):
                    current_value = current_value[index]
                else:
                    return ""
            except (ValueError, IndexError):
                return ""
        else:
            return ""  # Devuelve cadena vacía si alguna llave no existe

    return current_value


def funcion_xml(nodo, llave, valor, root=None) -> ET.Element:
    """
    Construye un XML dinámico basado en la entrada de nodos, llaves y valores.

    Parámetros:
        nodo (str): Cadena que representa la jerarquía de nodos (ej: "comprobante/emisor")
        llave (str): Nombre del atributo a agregar
        valor (str): Valor del atributo a agregar
        root (ET.Element): Nodo raíz del XML. Si es None, se crea uno nuevo

    Retorna:
        ET.Element: Nodo raíz del XML construido.
    """
    # Si no existe un nodo raíz, lo creamos
    if root is None:
        root = ET.Element("root")  # Nodo raíz temporal

    # Dividimos la cadena de nodos en partes
    partes = nodo.split('/')
    current_node = root

    # Iteramos sobre cada parte del nodo
    for parte in partes:
        # Buscamos si el nodo ya existe
        found = current_node.find(parte)
        if found is None:
            # Si no existe, lo creamos
            new_node = ET.SubElement(current_node, parte)
            current_node = new_node
        else:
            # Si existe, lo usamos
            current_node = found

    # Agregamos el atributo al nodo final
    # Garantizar que el valor se preserve tal cual (no aplicar strip/reemplazos)
    valor_str = str(valor) if valor is not None else ''
    current_node.set(llave, valor_str)

    return root


def acompleta_datos(
    root: ET.Element, 
    conn_mysql: connect,
    db_name: str = None
) -> Tuple[ET.Element, str]:
    """
    Completa los datos del XML con información de entidades.
    
    Args:
        root: Elemento raíz del XML
        conn_mysql: Conexión MySQL
        db_name: Nombre de la base de datos de entidades (REQUERIDO en producción)
                 Debe obtenerse desde client_config['mysql']['database']
    
    Returns:
        Tuple de (root modificado, id_ticket)
    
    Raises:
        ValueError: Si db_name es None
    """
    if db_name is None:
        raise ValueError(
            "db_name es requerido. Debe obtenerse desde client_config['mysql']['database']. "
            "Asegúrate de configurar el campo 'database' en MongoDB."
        )
    
    entidades = obtiene_entidades(db_name, conn_mysql)
    if entidades is None:
        raise Exception("No se pudieron obtener las entidades")
    
    tipo_documento_dovela = {
        "I": "1",
        "E": "2",
        "P": "9",
        "N": "10",
        "T": "11",
        'FACTURA': "1",
        "NOTA_DE_CREDITO": "2",
        "PAGO": "9"
    }
    
    # Mapeo inverso para normalizar valores textuales a letras SAT
    tipo_texto_a_letra = {
        'FACTURA': 'I',
        'NOTA_DE_CREDITO': 'E',
        'PAGO': 'P'
    }
    
    # #COMPROBANTE
    tipo_comprobante_original = root.get("tipoComprobante", "")
    
    # Normalizar si viene como texto (FACTURA, PAGO, etc.) a letra SAT
    if tipo_comprobante_original in tipo_texto_a_letra:
        tipo_comprobante_letra = tipo_texto_a_letra[tipo_comprobante_original]
    else:
        tipo_comprobante_letra = tipo_comprobante_original
    
    # Obtener el código numérico de Dovela
    tipo_doc_dovela = tipo_documento_dovela.get(tipo_comprobante_letra, "1")
    
    # Mantener la letra en tipoComprobante (I, E, P, N, T)
    root.set('tipoComprobante', tipo_comprobante_letra)
    
    # Usar el número en tipoDocumento (1, 2, 9, 10, 11)
    root.set("tipoDocumento", tipo_doc_dovela)


    # #EMISOR
    emisor = root.find("emisor")
    if emisor is None:
        raise Exception("No se encontró el nodo emisor")
    
    rfc_emisor = emisor.get("rfc", "")
    emisor.set("idEmisorSto", obtiene_valor_entidad(rfc_emisor, entidades, "id_entidad"))
    emisor.set("idEmisorErp", obtiene_valor_entidad(rfc_emisor, entidades, "numero_entidad"))
    # Respetar el nombre proporcionado en la factura (razón social) si existe.
    nombre_origen = emisor.get("nombre")
    if nombre_origen and str(nombre_origen).strip() != "":
        # No modificar, preservar guiones y guion bajo tal cual vienen en la entrada
        emisor.set("nombre", nombre_origen)
        print(f"[DEBUG] emisor.nombre origen: {repr(nombre_origen)} -> emisor.attrib after set: {emisor.attrib.get('nombre')}")
    else:
        emisor.set("nombre", obtiene_valor_entidad(rfc_emisor, entidades, "entidad"))

    # #SUCURSAL
    sucursal = ET.Element("sucursal")
    sucursal.attrib = obtiene_datos_sucursal(rfc_emisor, entidades)
    # Si la entrada trae un nodo sucursal con atributo nombre, respetarlo tal cual
    nombre_sucursal_origen = None
    nodo_sucursal_entrada = root.find("sucursal")
    if nodo_sucursal_entrada is not None:
        nombre_sucursal_origen = nodo_sucursal_entrada.get("nombre")
    # También revisar si viene como hijo de emisor o receptor
    if not nombre_sucursal_origen:
        nodo_emisor_suc = emisor.find("sucursal") if emisor is not None else None
        if nodo_emisor_suc is not None:
            nombre_sucursal_origen = nodo_emisor_suc.get("nombre")
    if not nombre_sucursal_origen:
        receptor_suc = root.find("receptor/sucursal")
        if receptor_suc is not None:
            nombre_sucursal_origen = receptor_suc.get("nombre")

    if nombre_sucursal_origen and str(nombre_sucursal_origen).strip() != "":
        sucursal.set("nombre", nombre_sucursal_origen)
        print(f"[DEBUG] sucursal.nombre origen: {repr(nombre_sucursal_origen)}")

    root.insert(1, sucursal)
    print(f"[DEBUG] sucursal.attrib after insert: {sucursal.attrib}")

    # #RECEPTOR
    receptor = root.find("receptor")
    if receptor is None:
        raise Exception("No se encontró el nodo receptor")
    receptor.set("idReceptorSto", "1")
    receptor.set("idReceptorErp", "1")
    # receptor.set("email", obtener_valor_anidado(input_json, ["correo", "para"]))
    receptor.set("estatusRegistro", "1")
    # uso = receptor.get("usoCfdi")
    # if not uso:
    #     receptor.set("usoCfdi", "G03")

    # #FLEX HEADERS
    nodo_flex = ET.Element("flexHeaders")
    sys_time = ""
    rfc_receptor = receptor.get("rfc", "")
    if rfc_receptor in ["XEXX010101000", "XAXX010101000"]:
        sys_time = datetime.now().strftime("%Y%m%d%H%M%S")
    
    # Construir id_ticket
    serie = root.get("serie", "")
    folio = root.get("folio", "")
    id_ticket = f'{rfc_emisor}{rfc_receptor}{serie}{folio}{sys_time}'
    
    # Debug: ver componentes del id_ticket
    print(f"[DEBUG] Generando id_ticket:")
    print(f"  - rfc_emisor: {repr(rfc_emisor)}")
    print(f"  - rfc_receptor: {repr(rfc_receptor)}")
    print(f"  - serie: {repr(serie)}")
    print(f"  - folio: {repr(folio)}")
    print(f"  - sys_time: {repr(sys_time)}")
    print(f"  - id_ticket FINAL: {repr(id_ticket)}")
    print(f"  - Longitud: {len(id_ticket)}")
    
    nodo_flex.attrib = {"clave": "Transaction", "nombre": "Transaction",
                        "valor": id_ticket}
    root.insert(3, nodo_flex)

    # #TIPO OPERACION
    tipo_operacion = ET.Element("tipoOperacion")
    tipo_operacion.text = "sincrono"
    root.append(tipo_operacion)

    return root, id_ticket


def obtiene_entidades(bd: str, conn_mysql: connect) -> Union[tuple, None]:
    with conn_mysql.cursor() as crs:
        crs.execute(f"select * from {bd}.c_entidades where estatus = 1;")
        res = crs.fetchall()
    if res:
        return res
    return None


def obtiene_valor_entidad(rfc: str, entidades: tuple, campo: str) -> str:
    """
    Obtiene un valor específico de una entidad que coincide con el RFC y tiene id_tipo_entidad == 1.

    Parámetros:
        rfc (str): RFC de la entidad a buscar
        entidades (list): Lista de diccionarios que representan las entidades
        campo (str): Nombre del campo que se desea obtener (ej: "id_entidad", "entidad", "numero_entidad")

    Retorna:
        str: Valor del campo solicitado, o una cadena vacía si no se encuentra la entidad.
    """
    for entidad in entidades:
        if entidad.get("rfc", None) == rfc and entidad.get("id_tipo_entidad", None) == 1:
            return str(entidad.get(campo, ""))
    return ""


def obtiene_datos_sucursal(rfc: str, entidades: tuple):
    cols_sucursal = {
        'calle': 'calle',
        'codigo_postal': 'codigoPostal',
        'colonia': 'colonia',
        'estado': 'estado',
        'estatus': 'estatusRegistro',
        'numero_entidad': 'idEmisorErp',
        'id_entidad_padre': 'idEntidadPadre',
        'id_entidad': 'idEmisorSto',
        'id_tipo_entidad': 'idTipoEmisor',
        'localidad': 'localidad',
        'municipio': 'municipio',
        'entidad': 'nombre',
        'numero_interior': 'numeroInterior',
        'numero_exterior': 'numeroExterior',
        'pais': 'pais',
        'referencia': 'referencia',
        'rfc': 'rfc',
        'id_regimen': 'regimenFiscal',
        "email": "email"
    }
    datos_sucursal = dict()
    for entidad in entidades:
        if entidad.get("rfc", None) == rfc and entidad.get("id_tipo_entidad", None) == 1:
            for k, v in entidad.items():
                if k in cols_sucursal:
                    datos_sucursal[cols_sucursal[k]] = str(v)
            break
    return datos_sucursal


def genera_complemento_pago(xml_body: str, mapping: dict = None) -> ET.Element:
    """
    Genera el complemento de pagos usando el mapping si se provee.
    Si no hay mapping o no contiene secciones de PAGOS, cae al comportamiento
    clásico basado en copiar el complemento desde el XML de entrada.
    """
    # Intentar ruta mapping-driven
    try:
        datos_raw = procesa_xml_entrada(xml_body)
    except Exception:
        datos_raw = None

    root_complemento = ET.Element("complemento")

    if mapping and datos_raw:
        mapping_pagos = obtiene_mapping_complemento(mapping, 'PAGOS_20_API')
        if mapping_pagos and 'PAGOS' in mapping_pagos:
            # Determinar documento raíz (factura o FactDocMX)
            if 'factura' in datos_raw:
                root_key = 'factura'
                datos_documento = datos_raw['factura']
            elif 'FactDocMX' in datos_raw:
                root_key = 'FactDocMX'
                datos_documento = datos_raw['FactDocMX']
            else:
                datos_documento = datos_raw

            # Categorizar mappings
            totales_maps = mapping_pagos.get('TOTALES_PAGOS', [])
            pagos_maps = mapping_pagos.get('PAGOS', [])
            pagos_dr_maps = mapping_pagos.get('PAGOS_DR', [])
            pagos_dr_tras_maps = mapping_pagos.get('PAGOS_DR_TRASLADOS', [])
            pagos_tras_maps = mapping_pagos.get('PAGOS_TRASLADOS', [])

            # Crear estructura Pagos20
            pagos20 = ET.SubElement(root_complemento, 'Pagos20')

            # Totales
            tot_elem = ET.SubElement(pagos20, 'Totales')
            for m in totales_maps:
                # extraer valor desde datos_documento usando la ruta nodo_origen + atributo_origen
                ruta = m.get('nodo_origen', '')
                clave = m.get('atributo_origen', '')
                # construir cadena para get_nested_value: omitir el prefijo 'factura' si existe
                if ruta.startswith('factura,'):
                    ruta_cadena = ruta + ',' + clave
                else:
                    ruta_cadena = ruta + ',' + clave
                val = ''
                try:
                    val = get_nested_value(datos_documento, ruta_cadena.replace('factura,', ''))
                except Exception:
                    val = ''
                if val:
                    tot_elem.set(m.get('atributo_destino'), str(val))

            # Preparar lista de pagos
            # Tomar el nodo_origen del primer mapping de pagos para localizar la lista
            pagos_list = []
            if pagos_maps:
                nodo_origen = pagos_maps[0].get('nodo_origen', '')
                parts = nodo_origen.split(',')
                if parts and parts[0] in ('factura', 'FactDocMX'):
                    parts = parts[1:]
                # parts ejemplo ['Complemento','Pagos','Pago'] -> parent path parts[:-1]
                parent_parts = parts[:-1]
                child_key = parts[-1] if parts else None

                # navegar datos_documento para obtener contenedor
                container = datos_documento
                for p in parent_parts:
                    if not container:
                        break
                    container = container.get(p, {})

                if container:
                    candidate = container.get(child_key, [])
                    if isinstance(candidate, dict):
                        pagos_list = [candidate]
                    elif isinstance(candidate, list):
                        pagos_list = candidate

            # Iterar pagos
            for pago_raw in pagos_list:
                pago_elem = ET.SubElement(pagos20, 'Pago')
                # Atributos simples de Pago
                for m in pagos_maps:
                    attr_or = m.get('atributo_origen')
                    attr_dest = m.get('atributo_destino')
                    # intentar obtener directamente del dict pago_raw
                    val = ''
                    if isinstance(pago_raw, dict) and attr_or in pago_raw:
                        val = pago_raw.get(attr_or)
                    else:
                        # fallback a búsqueda nested
                        try:
                            val = get_nested_value(pago_raw, attr_or)
                        except Exception:
                            val = ''
                    if val:
                        pago_elem.set(attr_dest, str(val))

                # Documentos relacionados (PAGOS_DR)
                doctos = []
                # posible estructura: DoctoRelacionado -> Docto
                dr_container = pago_raw.get('DoctoRelacionado') or pago_raw.get('Docto') or pago_raw.get('DoctoRel', {})
                if isinstance(dr_container, dict):
                    # may contain 'Docto' key
                    if 'Docto' in dr_container:
                        dr_candidate = dr_container.get('Docto')
                        if isinstance(dr_candidate, dict):
                            doctos = [dr_candidate]
                        elif isinstance(dr_candidate, list):
                            doctos = dr_candidate
                    else:
                        # dr_container might itself be a Docto
                        if dr_container:
                            doctos = [dr_container]
                elif isinstance(dr_container, list):
                    doctos = dr_container

                for doc in doctos:
                    doc_elem = ET.SubElement(pago_elem, 'Documento_relacionado')
                    for m in pagos_dr_maps:
                        attr_or = m.get('atributo_origen')
                        attr_dest = m.get('atributo_destino')
                        val = ''
                        if isinstance(doc, dict) and attr_or in doc:
                            val = doc.get(attr_or)
                        else:
                            try:
                                val = get_nested_value(doc, attr_or)
                            except Exception:
                                val = ''
                        if val:
                            doc_elem.set(attr_dest, str(val))

                    # Traslados dentro de Documento (PAGOS_DR_TRASLADOS)
                    traslados = []
                    impuestos_dr = doc.get('Trasladados') or doc.get('TrasladadosDR') or {}
                    if isinstance(impuestos_dr, dict):
                        t = impuestos_dr.get('Traslado')
                        if isinstance(t, dict):
                            traslados = [t]
                        elif isinstance(t, list):
                            traslados = t
                    elif isinstance(impuestos_dr, list):
                        traslados = impuestos_dr

                    if traslados:
                        impuesto_dr = ET.SubElement(doc_elem, 'Impuesto_DR')
                        traslados_dr = ET.SubElement(impuesto_dr, 'Traslados_DR')
                        for t in traslados:
                            traslado_elem = ET.SubElement(traslados_dr, 'Traslado_DR')
                            for m in pagos_dr_tras_maps:
                                attr_or = m.get('atributo_origen')
                                attr_dest = m.get('atributo_destino')
                                val = ''
                                if isinstance(t, dict) and attr_or in t:
                                    val = t.get(attr_or)
                                else:
                                    try:
                                        val = get_nested_value(t, attr_or)
                                    except Exception:
                                        val = ''
                                if val:
                                    traslado_elem.set(attr_dest, str(val))

                # Traslados en el Pago (PAGOS_TRASLADOS)
                impuestos_p = pago_raw.get('ImpuestosP') or pago_raw.get('Impuestos') or {}
                traslados_p = []
                if isinstance(impuestos_p, dict):
                    t = impuestos_p.get('Trasladados') or impuestos_p.get('TrasladosP')
                    if isinstance(t, dict) and 'Traslado' in t:
                        cand = t.get('Traslado')
                        if isinstance(cand, dict):
                            traslados_p = [cand]
                        elif isinstance(cand, list):
                            traslados_p = cand
                    elif isinstance(t, list):
                        traslados_p = t

                if traslados_p:
                    impuestos_elem = ET.SubElement(pago_elem, 'Impuestos')
                    trasladados_elem = ET.SubElement(impuestos_elem, 'Trasladados')
                    for tr in traslados_p:
                        trasladado = ET.SubElement(trasladados_elem, 'Trasladado')
                        for m in pagos_tras_maps:
                            attr_or = m.get('atributo_origen')
                            attr_dest = m.get('atributo_destino')
                            val = ''
                            if isinstance(tr, dict) and attr_or in tr:
                                val = tr.get(attr_or)
                            else:
                                try:
                                    val = get_nested_value(tr, attr_or)
                                except Exception:
                                    val = ''
                            if val:
                                trasladado.set(attr_dest, str(val))

            return root_complemento

    # Fallback: comportamiento clásico (copiar complemento desde XML de entrada)
    try:
        root = ET.fromstring(xml_body)
    except ET.ParseError:
        return root_complemento

    # Buscar cualquier elemento cuyo nombre local sea 'Complemento' o 'Complementos'
    complementos_encontrados = []
    for elem in root.iter():
        if quita_namespace(elem.tag) in ("Complemento", "Complementos"):
            complementos_encontrados.append(elem)

    for complemento in complementos_encontrados:
        for hijo in list(complemento):
            root_complemento = procesa_complemento(hijo, root_complemento, "pago20")

            root_complemento = reestrucura_xml_agrega("Pago", "Documentos_relacionados", "DoctoRelacionado",
                                                      root_complemento)
            root_complemento = renombrar_etiqueta("DoctoRelacionado", "Documento_relacionado", root_complemento)
            root_complemento = renombrar_etiqueta("ImpuestosDR", "Impuesto_DR", root_complemento)
            root_complemento = renombrar_etiqueta("RetencionesDR", "Retenciones_DR", root_complemento)
            root_complemento = renombrar_etiqueta("RetencionDR", "Retencion_DR", root_complemento)
            root_complemento = renombrar_etiqueta("TrasladosDR", "Traslados_DR", root_complemento)
            root_complemento = renombrar_etiqueta("TrasladoDR", "Traslado_DR", root_complemento)
            root_complemento = renombrar_etiqueta("ImpuestosP", "Impuestos", root_complemento)
            root_complemento = renombrar_etiqueta("RetencionesP", "Retenidos", root_complemento)
            root_complemento = renombrar_etiqueta("RetencionP", "Retenido", root_complemento)
            root_complemento = renombrar_etiqueta("TrasladosP", "Trasladados", root_complemento)
            root_complemento = renombrar_etiqueta("TrasladoP", "Trasladado", root_complemento)

    return root_complemento


def genera_complemento_carta_porte(xml_body: str) -> Optional[ET.Element]:
    """
    Genera un complemento de Carta Porte para CFDI 4.0 a partir del XML entrante.
    Copia la estructura completa desde fx:CartaPorte con namespace cartaporte20,
    preservando los nombres tal cual vienen en el documento (sin fx:),
    y aplicando el namespace 'CartaPorte' (sin convertir a snake_case).
    """
    ET.register_namespace("CartaPorte", CARTA_PORTE_NS)

    try:
        root = ET.fromstring(xml_body)
    except ET.ParseError:
        return None

    # Buscar cualquier elemento 'Complemento' o 'Complementos' y dentro de ellos 'CartaPorte'
    cartas_encontradas = []
    for elem in root.iter():
        if quita_namespace(elem.tag) in ("Complemento", "Complementos"):
            for child in elem:
                if quita_namespace(child.tag) == "CartaPorte":
                    cartas_encontradas.append(child)

    if not cartas_encontradas:
        return None

    root_complemento = ET.Element("complemento")
    for carta_porte in cartas_encontradas:
        copia_cartaporte_element(carta_porte, root_complemento, CARTA_PORTE_NS)

    if not list(root_complemento):
        return None

    return root_complemento


def copia_cartaporte_element(elemento_origen, elemento_destino, namespace: str) -> ET.Element:
    """
    Copia recursivamente un elemento XML de Carta Porte preservando todos los atributos,
    texto y estructura anidada, aplicando conversiones de nombres a snake_case y
    inyectando el namespace cartaporte20 correcto.
    """
    nombre_etiqueta = quita_namespace(elemento_origen.tag)
    # Preserve original tag name (case and formatting) as in source, only remove namespace
    # Usar f-string para crear el tag con namespace
    tag_con_namespace = f"{{{namespace}}}{nombre_etiqueta}"
    nuevo_elemento = ET.SubElement(elemento_destino, tag_con_namespace)
    
    # Preserve attribute names as in source (remove namespace if present, keep case)
    attribs_convertidos = genera_attribs_cartaporte(elemento_origen.attrib)
    nuevo_elemento.attrib.update(attribs_convertidos)

    if elemento_origen.text and elemento_origen.text.strip():
        nuevo_elemento.text = elemento_origen.text.strip()

    for hijo in elemento_origen:
        copia_cartaporte_element(hijo, nuevo_elemento, namespace)

    return nuevo_elemento


def genera_attribs_cartaporte(attribs: dict) -> dict:
    """
    Convierte atributos de Carta Porte: quita namespace y aplica snake_case,
    excluyendo ciertos atributos de esquema.
    """
    atributos_salida = {}
    atributos_exclusion = [
        "schemaLocation", "certificado", "noCertificado", "version", "Version"
    ]

    for k, v in attribs.items():
        # Keep attribute name as-is (remove namespace but do not convert to snake_case)
        atributo_limpio = quita_namespace(k)
        if atributo_limpio not in atributos_exclusion:
            atributos_salida[atributo_limpio] = v

    return atributos_salida


def procesa_complemento(elemento_origen, elemento_destino, tipo_complemento) -> ET.Element:
    """
    Función recursiva para recorrer un XML y copiar su estructura,
    pero convirtiendo los nombres de los nodos y atributos a minúsculas.
    """
    # Convertir el nombre del nodo a minúsculas
    nuevo_elemento = ET.SubElement(elemento_destino, quita_namespace(elemento_origen.tag))

    # Convertir los atributos a minúsculas y copiarlos
    nuevo_elemento.attrib = genera_attribs_complemento(elemento_origen.attrib, tipo_complemento)

    # Si el nodo tiene texto, mantenerlo intacto
    if elemento_origen.text and elemento_origen.text.strip():
        nuevo_elemento.text = elemento_origen.text

    # Recorrer los hijos recursivamente
    for hijo in elemento_origen:
        procesa_complemento(hijo, nuevo_elemento, tipo_complemento)

    return elemento_destino


def quita_namespace(cadena: str) -> str:
    if "}" in cadena:
        cadena = cadena.split('}')[-1]
    return cadena


def genera_attribs_complemento(attribs, tipo_complemento) -> dict:
    atributos_salida = {}
    atributos_exclusion = [
        "schemaLocation", "certificado", "noCertificado", "version", "Version"
    ]

    atributos_cambio_nombre = {
        "cce20": {
            "certificado_origen": "num_certificado_origen",
            "tipo_cambio_usd": "tipo_cambio_USD",
            "total_usd": "total_USD",
            "num_reg_id_trib": "NumRegIdTrib",
        },
        "pago20": {
            "cta_beneficiario": "ctaBeneficiario",
            "forma_de_pago_p": "forma_pago",
            "moneda_p": "monedap",
            "tipo_cambio_p": "tipo_cambiop",
            "rfc_emisor_cta_ben": "rfcEmisorCtaBen",
            "base_p": "base",
            "importe_p": "importe",
            "impuesto_p": "impuesto",
            "tasa_ocuota_p": "tasa_o_cuota",
            "tipo_factor_p": "tipo_factor",
            "tasa_ocuota_dr": "tasa_o_cuota_dr"
        }
    }
    for k, v in attribs.items():
        if convertir_a_snake_case(quita_namespace(k)) in atributos_exclusion:
            continue
        elif convertir_a_snake_case(quita_namespace(k)) in atributos_cambio_nombre[tipo_complemento]:
            atributos_salida[atributos_cambio_nombre[tipo_complemento][convertir_a_snake_case(quita_namespace(k))]] = v
        else:
            atributos_salida[convertir_a_snake_case(quita_namespace(k))] = v

    return atributos_salida


def convertir_a_snake_case(cadena) -> str:
    """
    Convierte una cadena en formato CamelCase o similar a snake_case,
    respetando las palabras especiales ["IVA", "IEPS", "ISR"].

    Args:
        cadena (str): Cadena de entrada en formato CamelCase o similar.

    Returns:
        str: Cadena convertida a snake_case.
    """
    # Lista de palabras especiales que no deben ser separadas
    palabras_especiales = ["IVA", "IEPS", "ISR"]

    # Insertar un "_" antes de cada palabra especial
    for palabra in palabras_especiales:
        cadena = re.sub(f"({palabra})", r"_\1_", cadena)

    # Insertar un "_" antes de cada letra mayúscula o número
    cadena = re.sub(r"(?<=[a-z])([A-Z0-9])", r"_\1", cadena)

    # Eliminar guiones bajos duplicados (si los hay)
    cadena = re.sub(r"_+", "_", cadena)

    # Eliminar guiones bajos al inicio o final (si los hay)
    cadena = cadena.strip("_")

    # Convertir toda la cadena a minúsculas
    cadena = cadena.lower()

    return cadena


def reestrucura_xml_agrega(nodo_padre_general: str, nodo_nuevo_padre: str,
                           nodo_nuevo_hijo: str, root: ET.Element) -> ET.Element:
    """
    Agrega un nodo padre a todos los nodos hijos especificados en un XML.

    Args:
        nodo_padre_general (str):
        nodo_nuevo_padre (str): Nombre del nuevo nodo padre
        nodo_nuevo_hijo (str): Nombre del nodo hijo que se envolverá con el nuevo nodo padre
        root (ET.Element):

    Returns:
        str: Cadena XML modificada.
    """
    # Buscar nodos padre por nombre local, ignorando namespace/prefijos
    for nodo_padre_gral in list(root.iter()):
        if quita_namespace(nodo_padre_gral.tag) != nodo_padre_general:
            continue
        # Buscar todos los nodos hijos que coincidan con el nombre especificado dentro del padre
        hijos = [h for h in list(nodo_padre_gral) if quita_namespace(h.tag) == nodo_nuevo_hijo]

        # Si hay nodos hijos, crear un nuevo nodo padre y moverlos a él
        if hijos:
            # Crear el nuevo nodo padre
            nuevo_padre = ET.Element(nodo_nuevo_padre)

            # Insertar el nuevo nodo padre antes del primer nodo hijo
            primer_hijo_index = list(nodo_padre_gral).index(hijos[0])
            nodo_padre_gral.insert(primer_hijo_index, nuevo_padre)

            # Mover todos los nodos hijos al nuevo nodo padre
            for hijo in hijos:
                nuevo_padre.append(hijo)
                nodo_padre_gral.remove(hijo)

    # Regresa el root
    return root


def renombrar_etiqueta(etiqueta_original: str, etiqueta_nueva: str, root: ET.Element) -> ET.Element:
    """
    Renombra una etiqueta en un XML.

    Args:
        etiqueta_original (str): Nombre de la etiqueta que se desea renombrar
        etiqueta_nueva (str): Nuevo nombre de la etiqueta
        root (ET.Element):

    Returns:
        str: Cadena XML modificada.
    """
    # Buscar todos los nodos con la etiqueta original (ignorando namespace/prefijos)
    for elemento in list(root.iter()):
        if quita_namespace(elemento.tag) == etiqueta_original:
            elemento.tag = etiqueta_nueva

    # Convertir el árbol XML modificado a una cadena
    return root


def agregar_atributo_si_existe(xml_root: ET.Element, atributo_buscado: str,
                               nuevo_atributo: str, valor_nuevo_atributo: str) -> ET.Element:
    """
    Busca un atributo en toda la estructura de un XML y, si lo encuentra,
    agrega un nuevo atributo con su valor dentro de ese nodo.

    :param xml_root:
    :param atributo_buscado: Nombre del atributo que se busca
    :param nuevo_atributo: Nombre del nuevo atributo a agregar
    :param valor_nuevo_atributo: Valor del nuevo atributo
    :return: Cadena de texto del XML modificado
    """

    # Función recursiva para buscar el atributo en todos los nodos
    def buscar_y_agregar(nodo):
        # Verificar si el nodo tiene el atributo buscado
        if atributo_buscado in nodo.attrib:
            # Agregar el nuevo atributo con su valor
            nodo.set(nuevo_atributo, valor_nuevo_atributo)

        # Recorrer todos los hijos del nodo
        for hijo in nodo:
            buscar_y_agregar(hijo)

    # Llamar a la función recursiva desde la raíz
    buscar_y_agregar(xml_root)

    # Convertir el XML modificado de nuevo a una cadena de texto
    return xml_root


def _parse_decimal(valor: Any) -> Optional[Decimal]:
    if valor is None:
        return None
    s = str(valor).strip()
    if s == "":
        return None
    # Normalizar separadores comunes
    s = s.replace(",", "")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def _format_2_dec(valor: Decimal) -> str:
    return str(valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def set_total_impuestos_trasladados(comprobante_root: ET.Element) -> ET.Element:
    """Setea totalImpuestosTrasladados y totalImpuestosRetenidos en <impuestos> del comprobante.

    Regla: suma el atributo 'importe' tanto de nodos hijo (<trasladado>/<retenido>)
    como del nodo plural (<trasladados .../>/<retenidos .../>) cuando viene sin hijos.
    """

    def sumar_importes_en_plural(nodo_plural: ET.Element, child_tag: str) -> tuple[bool, Decimal]:
        total_local = Decimal("0")
        found_local = False

        # Caso A: <plural><child importe="..."/></plural>
        for child in list(nodo_plural):
            if quita_namespace(child.tag) != child_tag:
                continue
            d = _parse_decimal(child.get("importe"))
            if d is None:
                continue
            found_local = True
            total_local += d

        # Caso B: <plural importe="..." .../>
        if len(list(nodo_plural)) == 0:
            d = _parse_decimal(nodo_plural.get("importe"))
            if d is not None:
                found_local = True
                total_local += d

        return found_local, total_local

    def set_totales_en_impuestos(nodo_impuestos: ET.Element) -> None:
        total_tras = Decimal("0")
        total_ret = Decimal("0")
        found_tras = False
        found_ret = False

        for child in list(nodo_impuestos):
            local = quita_namespace(child.tag)
            if local == "trasladados":
                f, t = sumar_importes_en_plural(child, "trasladado")
                found_tras = found_tras or f
                total_tras += t
            elif local == "retenidos":
                f, t = sumar_importes_en_plural(child, "retenido")
                found_ret = found_ret or f
                total_ret += t

        if found_tras:
            nodo_impuestos.set("totalImpuestosTrasladados", _format_2_dec(total_tras))
        elif "totalImpuestosTrasladados" in nodo_impuestos.attrib:
            del nodo_impuestos.attrib["totalImpuestosTrasladados"]

        if found_ret:
            nodo_impuestos.set("totalImpuestosRetenidos", _format_2_dec(total_ret))
        elif "totalImpuestosRetenidos" in nodo_impuestos.attrib:
            del nodo_impuestos.attrib["totalImpuestosRetenidos"]

    def walk(nodo: ET.Element, parent_local: str) -> None:
        for child in list(nodo):
            child_local = quita_namespace(child.tag)
            # Solo en impuestos a nivel comprobante
            if child_local == "impuestos" and parent_local == "comprobante":
                set_totales_en_impuestos(child)
            walk(child, child_local)

    walk(comprobante_root, quita_namespace(comprobante_root.tag))
    return comprobante_root


def asegurar_impuestos_comprobante_desde_entrada(
    comprobante_root: ET.Element,
    datos_documento: dict,
    es_formato_sat_directo: bool,
) -> ET.Element:
    """Asegura que el nodo impuestos del comprobante incluya trasladados y retenidos.

    La entrada (wrapper) típicamente trae: datos_documento['Impuestos']['Impuesto'].
    Si el mapping no genera retenidos, aquí se agregan.

    Estructura de salida (estilo Dovela actual):
      <impuestos>
        <trasladados base="..." importe="..." .../>
        <retenidos base="..." importe="..." .../>
      </impuestos>
    """

    # Obtener lista de impuestos desde la entrada
    if es_formato_sat_directo:
        impuestos_data = datos_documento.get('Impuestos', {})
    else:
        impuestos_data = datos_documento.get('Impuestos', {})

    if not isinstance(impuestos_data, dict):
        return comprobante_root

    impuestos_list = impuestos_data.get('Impuesto', [])
    if isinstance(impuestos_list, dict):
        impuestos_list = [impuestos_list]
    if not isinstance(impuestos_list, list) or not impuestos_list:
        return comprobante_root

    # Encontrar/crear nodo <impuestos> bajo comprobante
    nodo_impuestos = comprobante_root.find('impuestos')
    if nodo_impuestos is None:
        nodo_impuestos = ET.SubElement(comprobante_root, 'impuestos')

    # Evitar duplicados: conservar solo 1 nodo trasladados y 1 nodo retenidos
    existentes_tras = [c for c in list(nodo_impuestos) if quita_namespace(c.tag) == 'trasladados']
    existentes_ret = [c for c in list(nodo_impuestos) if quita_namespace(c.tag) == 'retenidos']

    nodo_tras = existentes_tras[0] if existentes_tras else ET.SubElement(nodo_impuestos, 'trasladados')
    nodo_ret = existentes_ret[0] if existentes_ret else ET.SubElement(nodo_impuestos, 'retenidos')

    for extra in existentes_tras[1:]:
        nodo_impuestos.remove(extra)
    for extra in existentes_ret[1:]:
        nodo_impuestos.remove(extra)

    total_base_tras = _parse_decimal(nodo_tras.get('base')) or Decimal('0')
    total_importe_tras = _parse_decimal(nodo_tras.get('importe')) or Decimal('0')
    total_base_ret = _parse_decimal(nodo_ret.get('base')) or Decimal('0')
    total_importe_ret = _parse_decimal(nodo_ret.get('importe')) or Decimal('0')

    # Consolidar por tipo
    for impuesto in impuestos_list:
        if not isinstance(impuesto, dict):
            continue
        tipo = str(impuesto.get('Tipo', '')).upper()

        base = impuesto.get('Base')
        importe = impuesto.get('Importe')
        clave = impuesto.get('ClaveImpuesto')
        tasa = impuesto.get('Tasa')
        tipo_factor = impuesto.get('TipoFactor')

        d_base = _parse_decimal(base)
        d_importe = _parse_decimal(importe)

        if tipo in ('RETENCION', 'R'):
            if d_base is not None:
                total_base_ret += d_base
            if d_importe is not None:
                total_importe_ret += d_importe
            if clave and not nodo_ret.get('impuesto'):
                nodo_ret.set('impuesto', str(clave))
            if tasa and not nodo_ret.get('tasaOCuota'):
                nodo_ret.set('tasaOCuota', str(tasa))
            if tipo_factor and not nodo_ret.get('tipoFactor'):
                nodo_ret.set('tipoFactor', str(tipo_factor))
        else:
            if d_base is not None:
                total_base_tras += d_base
            if d_importe is not None:
                total_importe_tras += d_importe
            if clave and not nodo_tras.get('impuesto'):
                nodo_tras.set('impuesto', str(clave))
            if tasa and not nodo_tras.get('tasaOCuota'):
                nodo_tras.set('tasaOCuota', str(tasa))
            if tipo_factor and not nodo_tras.get('tipoFactor'):
                nodo_tras.set('tipoFactor', str(tipo_factor))

    # Setear importes/base consolidados (si hay valor)
    if total_base_tras != Decimal('0'):
        nodo_tras.set('base', _format_2_dec(total_base_tras))
    if total_importe_tras != Decimal('0'):
        nodo_tras.set('importe', _format_2_dec(total_importe_tras))
    if total_base_ret != Decimal('0'):
        nodo_ret.set('base', _format_2_dec(total_base_ret))
    if total_importe_ret != Decimal('0'):
        nodo_ret.set('importe', _format_2_dec(total_importe_ret))

    # Si no hubo retenidos realmente, remover el nodo vacío para no ensuciar
    if (nodo_ret.get('base') is None and nodo_ret.get('importe') is None and not nodo_ret.attrib):
        try:
            nodo_impuestos.remove(nodo_ret)
        except ValueError:
            pass

    return comprobante_root


def enviar_peticion_xml(endpoint: str, mensaje_xml: str,
                        id_ticket: str, cliente: str, conn_mongo: MongoClient) -> Tuple[str, str]:
    """
    Envía una petición HTTP POST con un payload en formato XML al PAC.
    Después de un timbrado exitoso, envía la respuesta a un servicio externo (IF).

    Args:
        endpoint (str): URL del servicio al que se enviará la petición
        mensaje_xml (str): Cuerpo de la petición en formato XML
        id_ticket (str): Identificador del ticket para recuperar datos de MongoDB
        cliente (str): Identificador del cliente
        conn_mongo (MongoClient)

    Returns:
        Tuple[str, str]: Respuesta de la petición y un mensaje descriptivo.
    """
    from utils.util_integration import envio_respuesta_pac_a_if
    from utils.client_config import fetch_client_config
    
    # Obtener configuración del cliente para el endpoint BF (Bóveda Fiscal)
    try:
        client_config = fetch_client_config(conn_mongo, cliente)
        # Intentar primero con el nuevo nombre, luego con el antiguo para compatibilidad
        endpoint_bf = client_config.get("endpoints", {}).get("boveda_fiscal") or \
                      client_config.get("endpoints", {}).get("integracion_if")
        if endpoint_bf:
            print(f"[DEBUG] Endpoint BF configurado: {endpoint_bf}")
        else:
            print(f"[DEBUG] No se configuró endpoint BF para el cliente {cliente}")
    except Exception as e:
        print(f"[WARNING] No se pudo obtener endpoint BF: {str(e)}")
        endpoint_bf = None
    # Debug: verificar que el XML contiene el flexHeaders con Transaction
    if "Transaction" in mensaje_xml:
        print(f"[DEBUG] ✅ XML contiene 'Transaction'")
        import re
        match = re.search(r'clave="Transaction".*?valor="([^"]+)"', mensaje_xml)
        if match:
            print(f"[DEBUG] ✅ Valor Transaction: ...{match.group(1)[-10:]} (long: {len(match.group(1))})")
        else:
            print(f"[DEBUG] ⚠️ No pudo extraer valor de Transaction")
    else:
        print(f"[DEBUG] ❌ XML NO contiene 'Transaction'")
        print(f"[DEBUG] Primeros 300 chars: {mensaje_xml[:300]}")
    
    # Función auxiliar para enviar al BF
    def enviar_a_bf(response_data, status_code):
        """Helper para enviar respuesta al BF si está configurado"""
        if not endpoint_bf:
            return  # No hacer nada si no está configurado
        
        try:
            # Console log: visibilidad de la petición al endpoint de Bóveda Fiscal
            payload_type = type(response_data).__name__
            payload_preview = ""
            if isinstance(response_data, dict):
                payload_preview = f"keys={list(response_data.keys())[:20]}"
            else:
                s = str(response_data)
                payload_preview = s[:500]

            print(
                "[BF][REQUEST] "
                f"endpoint={endpoint_bf} status_code_pac={status_code} cliente={cliente} id_ticket={id_ticket} "
                f"payload_type={payload_type} payload_preview={payload_preview}"
            )

            status_bf, text_bf = envio_respuesta_pac_a_if(
                endpoint_bf,
                response_data,
                status_code,
                cliente,
                id_ticket
            )
            # El logging detallado ya se hace dentro de envio_respuesta_pac_a_bf
            # Solo mostramos un resumen en consola
            if status_bf == 200:
                print(f"[BF] ✅ Notificación enviada exitosamente")
            elif status_bf == 0:
                print(f"[BF] ⚠️ Servicio BF no disponible (timbrado completado)")
            else:
                print(f"[BF] ⚠️ BF respondió con status {status_bf}")
        except Exception as e:
            # Capturar cualquier error inesperado para que no afecte el flujo
            print(f"[BF] ⚠️ Error al notificar: {str(e)[:100]}")
    
    # Debug: mostrar endpoint y preview del XML
    print(f"[DEBUG] Endpoint PAC: {endpoint}")
    print(f"[DEBUG] Tamaño del XML a enviar: {len(mensaje_xml)} bytes")
    print(f"[DEBUG] Primeros 500 chars del XML: {mensaje_xml[:500]}")
    
    headers = {"Content-Type": "application/xml"}
    response_timbrado = requests.post(endpoint, headers=headers, data=mensaje_xml)
    
    print(f"[DEBUG] Response Status Code: {response_timbrado.status_code}")
    
    if response_timbrado.status_code == 204:
        error_msg = (
            "El PAC respondió con HTTP 204 (No Content). "
            "Esto significa que recibió la petición pero no devolvió respuesta. "
            "Posibles causas: endpoint incorrecto, XML mal formado, o falta autenticación."
        )
        print(f"[ERROR PAC] {error_msg}")
        enviar_a_bf({"error": error_msg}, 204)
        return f"<error><mensaje>{error_msg}</mensaje></error>", "error_pac_204_no_content"
    
    if response_timbrado.status_code != 200:
        print(f"[ERROR PAC] Status Code: {response_timbrado.status_code}")
        print(f"[ERROR PAC] Response Headers: {dict(response_timbrado.headers)}")
        print(f"[ERROR PAC] Response Body (primeros 1000 chars): {response_timbrado.text[:1000]}")
        enviar_a_bf({"error": response_timbrado.text}, response_timbrado.status_code)
        return response_timbrado.text, f"error_api_timbrado (HTTP {response_timbrado.status_code})"

    # Intentar parsear la respuesta como XML o JSON
    print(f"[DEBUG] Intentando parsear respuesta del PAC...")
    print(f"[DEBUG] Tamaño de la respuesta: {len(response_timbrado.text)} bytes")
    print(f"[DEBUG] Primeros 200 chars de la respuesta: {response_timbrado.text[:200]}")
    
    content_type = response_timbrado.headers.get('Content-Type', '').lower()
    print(f"[DEBUG] Content-Type: {content_type}")
    
    # Detectar si es JSON
    if 'application/json' in content_type or response_timbrado.text.strip().startswith('{'):
        try:
            import json
            datos_timbrado = json.loads(response_timbrado.text)
            # Evitar imprimir strings base64 gigantes (como xml o pdf) completos en el log
            debug_info = {
                k: (f"{v[:50]}... ({len(v)} chars)" if isinstance(v, str) and len(v) > 100 and k in ('xml', 'pdf', 'xml_b64', 'pdf_b64') else v)
                for k, v in datos_timbrado.items()
            }
            print(f"[DEBUG] JSON parseado correctamente: {debug_info}")
            
            # Enviar respuesta completa al BF
            enviar_a_bf(datos_timbrado, response_timbrado.status_code)
            
            # Verificar si fue exitoso
            if datos_timbrado.get("codigo") == 10 or datos_timbrado.get("codigo") == "10":
                print(f"[DEBUG] ✅ Timbrado exitoso (código 10)")
                # Retornar JSON original para no perder campos como 'pdf'.
                return response_timbrado.text, datos_timbrado.get("uuid", "")
            else:
                # Error del PAC en formato JSON
                mensaje_error = datos_timbrado.get("mensaje", "Error desconocido")
                print(f"[ERROR PAC] Error en JSON: {mensaje_error}")
                xml_error = f"""<?xml version="1.0"?>
<RepuestaAPIRest>
    <codigo>{datos_timbrado.get('codigo', '')}</codigo>
    <mensaje>{mensaje_error}</mensaje>
</RepuestaAPIRest>"""
                return xml_error, mensaje_error
        except json.JSONDecodeError as e:
            print(f"[ERROR PAC] Error parseando JSON: {str(e)}")
            enviar_a_bf({"error": f"JSON inválido: {str(e)}"}, response_timbrado.status_code)
            return (
                f"<error><mensaje>Error parseando JSON del PAC: {str(e)}</mensaje></error>",
                "error_json_invalido"
            )
    
    # Si no es JSON, intentar parsear como XML
    try:
        datos_timbrado = xmltodict.parse(response_timbrado.text)
    except Exception as e:
        print(f"[ERROR PAC] La respuesta NO es XML ni JSON válido")
        print(f"[ERROR PAC] Error de parsing: {str(e)}")
        print(f"[ERROR PAC] Respuesta completa (primeros 2000 chars):")
        print(response_timbrado.text[:2000])
        enviar_a_bf({"error": f"Respuesta inválida: {str(e)}", "raw": response_timbrado.text[:500]}, response_timbrado.status_code)
        return (
            f"<error><mensaje>El PAC devolvió una respuesta no válida: {str(e)}</mensaje><respuesta_pac>{response_timbrado.text[:500]}</respuesta_pac></error>",
            f"error_respuesta_invalida_pac"
        )
    
    datos_timbrado = datos_timbrado.get("RepuestaAPIRest", datos_timbrado)
    
    # Enviar respuesta completa al BF
    enviar_a_bf(datos_timbrado, response_timbrado.status_code)
    
    # Verificar si fue exitoso (código 10)
    if datos_timbrado.get("codigo") == "10":
        print(f"[DEBUG] ✅ Timbrado exitoso XML (código 10)")
        return response_timbrado.text, datos_timbrado.get("uuid", "")

    if "fue procesado con anterioridad" in datos_timbrado.get("mensaje", ""):
        return manejar_respuesta_anterior(datos_timbrado, mensaje_xml, endpoint, id_ticket, cliente,
                                          conn_mongo)

    # Error del PAC en formato XML
    mensaje_error = datos_timbrado.get("mensaje", "Error desconocido")
    print(f"[ERROR PAC] Error en XML: {mensaje_error}")
    return response_timbrado.text, mensaje_error


def manejar_respuesta_anterior(
        datos_timbrado: dict,
        mensaje_xml: str,
        endpoint: str,
        id_ticket: str,
        cliente: str,
        conn_mongo: MongoClient
) -> Tuple[str, str]:
    """
    Maneja la respuesta cuando el documento ya fue procesado anteriormente.

    Args:
        datos_timbrado (dict): Datos del timbrado
        mensaje_xml (str): Cuerpo de la petición en formato XML
        endpoint (str): URL del servicio
        endpoint_archivos (str): URL base para generar las URLs de archivos
        id_ticket (str): Identificador del ticket
        cliente (str): Identificador del cliente
        conn_mongo (MongoClient):

    Returns:
        Tuple[str, str]: Respuesta y mensaje descriptivo.
    """
    response_anterior = recupera_response_mongo(id_ticket, cliente, conn_mongo)
    if not response_anterior:
        return "", datos_timbrado.get("mensaje", "No se pudo recuperar response de MongoDB")
    
    response_d = xmltodict.parse(response_anterior)

    if isinstance(response_d, dict) and response_d.get("RepuestaAPIRest", {}).get("codigo") == "10":
        return response_anterior, ", ".join([datos_timbrado.get("mensaje", ""), "Se recupera response timbrado"])
        # return response_anterior, ", ".join([datos_timbrado.get("mensaje", ""), "Se recupera response timbrado"])

    if isinstance(response_d, dict) and response_d.get("RepuestaAPIRest", {}).get("codigo") == "1":
        xml_reprocesa = agrega_flex_reprocesa(mensaje_xml)
        return enviar_peticion_xml(endpoint, xml_reprocesa, id_ticket, cliente, conn_mongo)

    return "", datos_timbrado.get("mensaje", "")
    # return datos_timbrado, datos_timbrado.get("mensaje", "")
    # crear_respuesta_error(datos_timbrado.get("mensaje", "")), datos_timbrado.get("mensaje", "")


def recupera_response_mongo(id_ticket: str, cliente: str, conn: MongoClient) -> str:
    db = conn[cliente]
    collection = db["cu"]
    res = collection.find_one({"_id": id_ticket}, {"_id": 0, "fecha_procesamiento": 0, "input_payload": 0})
    if res and "response" in res:
        return res["response"]
    return ""


def obtiene_customer_trx_id(payload: str) -> Optional[str]:
    """Obtiene ``customer_trx_id`` del nodo adenda/addenda del XML de entrada."""
    try:
        root = ET.fromstring(payload)
    except (ET.ParseError, TypeError):
        return None

    def local_name(name: str) -> str:
        return name.rsplit("}", 1)[-1].lower()

    for adenda in root.iter():
        if local_name(adenda.tag) not in {"adenda", "addenda"}:
            continue
        for node in adenda.iter():
            if local_name(node.tag) == "customer_trx_id" and node.text and node.text.strip():
                return node.text.strip()
            for key, value in node.attrib.items():
                if local_name(key) == "customer_trx_id" and value and value.strip():
                    return value.strip()
    return None


def recupera_emision_por_customer_trx_id(
        customer_trx_id: Optional[str], cliente: str, conn: MongoClient
) -> Optional[Dict[str, Any]]:
    """Recupera una emisión previa de ``cu`` por su folio de adenda."""
    if not customer_trx_id:
        return None
    return conn[cliente]["cu"].find_one(
        {"customer_trx_id": customer_trx_id}, {"_id": 1, "response": 1}
    )


def agrega_flex_reprocesa(mensaje_xml: str) -> str:
    root = ET.fromstring(mensaje_xml)
    nodo_flex = ET.Element("flexHeaders")
    nodo_flex.attrib = {"clave": "REPROCESAR", "nombre": "REPROCESAR", "valor": "Y"}
    root.insert(3, nodo_flex)
    xml_bytes = ET.tostring(root, encoding='utf-8')
    return xml_bytes.decode('utf-8')


def guarda_response_mongo(
        response: str, id_ticket: str, cliente: str, conn: MongoClient,
        payload: str, customer_trx_id: Optional[str] = None
) -> None:
    """
    Guarda la respuesta del timbrado en MongoDB.
    
    Args:
        response: Respuesta XML del PAC
        id_ticket: ID único del ticket
        cliente: Nombre del cliente
        conn: Conexión a MongoDB
        payload: XML de entrada original
    """
    insert_mongo = {}
    db = conn[cliente]
    collection = db["cu"]
    
    insert_mongo["_id"] = id_ticket
    insert_mongo["fecha_procesamiento"] = datetime.now()
    insert_mongo["input_payload"] = payload
    insert_mongo["response"] = response
    if customer_trx_id:
        insert_mongo["customer_trx_id"] = customer_trx_id
    
    try:
        collection.update_one({"_id": id_ticket}, {'$set': insert_mongo}, upsert=True)
    except Exception as exc:
        from pymongo.errors import NotPrimaryError
        if not isinstance(exc, NotPrimaryError):
            raise
        from utils.util_dependencies import get_resilient_mongo_client, get_mongo_uri
        fresh_conn = get_resilient_mongo_client(get_mongo_uri())
        try:
            fresh_conn[cliente]["cu"].update_one(
                {"_id": id_ticket}, {'$set': insert_mongo}, upsert=True
            )
        finally:
            fresh_conn.close()



def genera_flex_line_pedimento(informacion_aduanera: dict):
    flex_lines = []
    map_flex_pedimento = {
        "fechapedimento": "FechaDePedimento",
        "aduana": "Aduana"
    }
    for clave, valor in map_flex_pedimento.items():
        nodo_flex = ET.Element("flexLines")
        nodo_flex.attrib = {"clave": clave, "nombre": clave, "valor": informacion_aduanera.get(valor, ".")}
        flex_lines.append(nodo_flex)
    return flex_lines


def agregar_espacio_extra(cadena):
    """
    Agrega un espacio adicional a cada espacio simple en la cadena,
    pero no agrega más espacios si ya hay un doble espacio.

    :param cadena: Cadena de texto a procesar.
    :return: Cadena con espacios adicionales.
    """
    # Reemplazar espacios simples por dobles, pero no afectar espacios dobles o más
    return re.sub(r'(?<! ) (?! )', '  ', cadena)
