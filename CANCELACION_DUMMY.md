# Cancelación simulada configurable por cliente

En el documento `application_configuration` de `<cliente>.cu_config`, agregar:

```json
{
  "cancelacion": {
    "modo": "dummy",
    "base_url_acuses_dummy": "https://apps.com"
  }
}
```

`base_url_acuses_dummy` es opcional y su valor predeterminado es `https://apps.com`.
El dummy devuelve `mensaje: " Cancelado Sin Aceptación"`, `codigo: 1`,
`xml: <base>/<cliente>/acuses/<uuid>.xml` y
`pdf: <base>/<uuid>/acuses/<uuid>.pdf`. No llama al proveedor ni genera archivos.
El UUID proviene del request y el cliente del contexto autenticado existente.
Mantiene los requisitos existentes de autenticación, modelo de entrada y conexión MongoDB.

Para usar el proveedor, cambiar `cancelacion.modo` a `real` y configurar
`endpoints.cancelacion`. Este modo envía la solicitud al endpoint configurado,
independientemente de `ambiente`, y conserva la interpretación original de
`codigo` y `mensaje`: en éxito devuelve `mensaje: "Cancelación Exitosa"`,
`codigo: 1`, `xml: null`, `pdf: null`. Los errores nunca activan el dummy.
Modo ausente o inválido devuelve HTTP 500; todos los clientes que usen cancelación
deben configurar explícitamente el modo antes de utilizar esta versión.

Los registros simulados se guardan en `cu_cancelacion_dummy`; los reales siguen
en `cu`. Ambos incluyen `modo_cancelacion`, también registrado en métricas.

La configuración se almacena en caché por proceso. Después de modificar MongoDB,
reiniciar todas las instancias de la API o invalidar la entrada del cliente
en cada proceso mediante `get_config_cache().invalidate(cliente)`.

Validación local: `python -m unittest discover -s tests -p test_cancelacion.py -v`.
