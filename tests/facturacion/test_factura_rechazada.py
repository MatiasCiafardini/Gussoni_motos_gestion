from __future__ import annotations

import pytest
from sqlalchemy import text

from tests.conftest import build_factura_payload
from tests.fixtures.arca_fakes import FakeWSFE


def test_factura_rechazada_revierte_stock_y_cancela_venta(
    db,
    cliente_id,
    vehiculo_id,
    factura_service_factory,
):
    svc = factura_service_factory(
        wsfe=FakeWSFE(ultimo_autorizado=0, aprobada=False, errores=["10016 - rechazo controlado"])
    )
    cabecera, items = build_factura_payload(cliente_id, vehiculo_id)

    factura_id = svc.create_factura_completa(cabecera, items)
    result = svc.autorizar_en_arca(factura_id)

    factura = db.execute(text("SELECT * FROM facturas WHERE id=:id"), {"id": factura_id}).mappings().first()
    vehiculo_estado = db.execute(text("SELECT estado_stock_id FROM vehiculos WHERE id=:id"), {"id": vehiculo_id}).scalar()
    venta_estado = db.execute(text("SELECT estado_id FROM ventas WHERE id=:id"), {"id": factura["venta_id"]}).scalar()
    anulaciones = db.execute(
        text("SELECT COUNT(*) FROM stock_movimientos WHERE vehiculo_id=:id AND tipo_movimiento='ANULACION'"),
        {"id": vehiculo_id},
    ).scalar()

    assert result["rechazada"] is True
    assert factura["estado_id"] == 15
    assert factura["cae"] is None
    assert vehiculo_estado == 1
    assert venta_estado == 33
    assert anulaciones == 1
    assert "rechazo controlado" in result["mensaje"]


@pytest.mark.parametrize("bloqueo", [None, "numero", "stock", "respuesta_incompleta"])
def test_sincroniza_factura_rechazada_despues_de_guardar(
    db, cliente_id, vehiculo_id, factura_service_factory, monkeypatch, bloqueo
):
    wsfe = FakeWSFE(aprobada=False)
    svc = factura_service_factory(wsfe=wsfe)
    cabecera, items = build_factura_payload(cliente_id, vehiculo_id)
    factura_id = svc.create_factura_completa(cabecera, items)
    assert svc.autorizar_en_arca(factura_id)["rechazada"]
    numero = wsfe.solicitudes[0]["factura"]["numero"]

    assert svc.sincronizar_borradores_con_arca()["procesadas"] == 0
    svc.preparar_reenvio_rechazada(db, factura_id)
    db.execute(
        text("UPDATE facturas SET observaciones = 'Corrección guardada' WHERE id = :id"),
        {"id": factura_id},
    )
    if bloqueo == "numero":
        wsfe.ultimo_autorizado = numero
    if bloqueo == "respuesta_incompleta":
        monkeypatch.setattr(wsfe, "fe_comp_ultimo_autorizado", lambda **kwargs: {})
    if bloqueo == "stock":
        db.execute(text("UPDATE vehiculos SET estado_stock_id = 3 WHERE id = :id"), {"id": vehiculo_id})
    db.commit()

    wsfe.aprobada = True
    resumen = svc.sincronizar_borradores_con_arca()
    factura = svc._repo(db).get_by_id(factura_id)
    venta_estado = db.execute(
        text("SELECT estado_id FROM ventas WHERE id = :id"), {"id": factura["venta_id"]}
    ).scalar_one()
    stock_estado = db.execute(
        text("SELECT estado_stock_id FROM vehiculos WHERE id = :id"), {"id": vehiculo_id}
    ).scalar_one()

    assert factura["numero"] == numero
    if bloqueo:
        assert resumen["omitidas"] == 1
        assert len(wsfe.solicitudes) == 1
        assert factura["cae"] is None
        assert factura["estado_id"] == (
            svc.ESTADO_RECHAZADA if bloqueo == "stock" else svc.ESTADO_PENDIENTE_AFIP
        )
        assert venta_estado == 33
        assert stock_estado == (3 if bloqueo == "stock" else 1)
    else:
        assert resumen["aprobadas"] == 1
        assert len(wsfe.solicitudes) == 2
        assert wsfe.solicitudes[1]["factura"]["observaciones"] == "Corrección guardada"
        assert factura["estado_id"] == svc.ESTADO_AUTORIZADA
        assert factura["cae"] == wsfe.cae
        assert venta_estado == 31
        assert stock_estado == 3
