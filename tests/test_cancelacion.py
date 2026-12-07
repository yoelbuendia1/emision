import unittest
from unittest.mock import MagicMock, patch

import requests

from utils.util_cancelacion import enviar_solicitud_cancelacion, guarda_response_mongo


class CancelacionTests(unittest.TestCase):
    def setUp(self):
        self.solicitud = {"uuid": "uuid-prueba", "rfc": "RFC", "cveMotivo": "02"}

    @patch("utils.util_cancelacion.requests.post")
    def test_dummy_no_llama_proveedor_y_usa_uuid_y_cliente(self, post):
        response, uuid = enviar_solicitud_cancelacion(
            None, self.solicitud, None, "dummy", "cliente-prueba"
        )
        self.assertEqual(uuid, "uuid-prueba")
        self.assertEqual(response, {
            "mensaje": " Cancelado Sin Aceptación", "codigo": 1,
            "xml": "https://apps.com/cliente-prueba/acuses/uuid-prueba.xml",
            "pdf": "https://apps.com/uuid-prueba/acuses/uuid-prueba.pdf",
        })
        post.assert_not_called()

    def test_dummy_base_url_configurable(self):
        response, _ = enviar_solicitud_cancelacion(
            None, self.solicitud, None, "dummy", "cliente", "https://dummy.example/"
        )
        self.assertEqual(response["xml"], "https://dummy.example/cliente/acuses/uuid-prueba.xml")

    @patch("utils.util_cancelacion.requests.post")
    def test_real_conserva_contrato_original(self, post):
        post.return_value.status_code = 200
        for codigo in (200, 201):
            post.return_value.json.return_value = {"codigo": codigo}
            response, uuid = enviar_solicitud_cancelacion(
                "https://proveedor.example/cancelar", self.solicitud, None, "real", "cliente"
            )
            self.assertEqual(response, {
                "mensaje": "Cancelación Exitosa", "codigo": 1, "xml": None, "pdf": None
            })
            self.assertEqual(uuid, self.solicitud["uuid"])
        self.assertEqual(post.call_args.args[0], "https://proveedor.example/cancelar")

    @patch("utils.util_cancelacion.requests.post")
    def test_real_error_http_y_error_proveedor(self, post):
        post.return_value.status_code = 500
        response, _ = enviar_solicitud_cancelacion("url", self.solicitud, None, "real", "cliente")
        self.assertEqual(response["codigo"], 0)
        self.assertIn("HTTP: 500", response["mensaje"])
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"codigo": 0, "mensaje": "Rechazada"}
        response, _ = enviar_solicitud_cancelacion("url", self.solicitud, None, "real", "cliente")
        self.assertEqual(response["codigo"], 0)
        self.assertIn("Rechazada", response["mensaje"])
        self.assertIsNone(response["xml"])

    @patch("utils.util_cancelacion.requests.post", side_effect=requests.ConnectionError)
    def test_real_no_recurre_a_dummy_si_falla(self, post):
        with self.assertRaises(requests.ConnectionError):
            enviar_solicitud_cancelacion("url", self.solicitud, None, "real", "cliente")

    @patch("utils.util_cancelacion.requests.post")
    def test_modo_invalido_no_llama_proveedor(self, post):
        with self.assertRaises(ValueError):
            enviar_solicitud_cancelacion("url", self.solicitud, None, "prod", "cliente")
        post.assert_not_called()

    def test_persistencia_dummy_separada_de_real(self):
        for modo, collection in (("dummy", "cu_cancelacion_dummy"), ("real", "cu")):
            conn = MagicMock()
            response = {"codigo": 1}
            guarda_response_mongo(response, "uuid-prueba", "cliente", conn, "{}", modo=modo)
            conn["cliente"].__getitem__.assert_called_once_with(collection)
            update = conn["cliente"][collection].update_one.call_args
            self.assertEqual(update.args[1]["$set"]["modo_cancelacion"], modo)
            self.assertTrue(update.kwargs["upsert"])
            self.assertEqual(response, {"codigo": 1})


if __name__ == "__main__":
    unittest.main()
