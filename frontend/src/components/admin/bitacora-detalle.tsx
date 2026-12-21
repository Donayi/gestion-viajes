import { useEffect, useState } from "react";

import { AdminModal } from "@/components/admin/admin-modal";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/loading-state";
import { ApiError } from "@/services/api-client";
import { getBitacoraEvento } from "@/services/bitacora.service";
import type { BitacoraEventoDetalleResponse, BitacoraValoresPublicos } from "@/types/bitacora";

type Props = {
  eventoId: string;
  onClose: () => void;
  onForbidden: () => void;
};

const etiquetas = { activo: "Activo", id_rol: "ID de rol", nombre: "Nombre", anio: "Año" };
const claves = Object.keys(etiquetas) as (keyof BitacoraValoresPublicos)[];
const nombres = new Map<string, string>(Object.entries(etiquetas));

function valor(datos: BitacoraValoresPublicos | null, campo: keyof BitacoraValoresPublicos) {
  const dato = datos?.[campo];
  if (dato === undefined) return "No disponible";
  if (dato === null) return "Sin valor";
  if (typeof dato === "boolean") return dato ? "Sí" : "No";
  return String(dato);
}

function Movimiento({ evento }: { evento: BitacoraEventoDetalleResponse }) {
  const { valores_anteriores: antes, valores_posteriores: despues, campos_modificados: cambios } = evento;
  const campos = claves.filter((k) => antes?.[k] !== undefined || despues?.[k] !== undefined);
  const datos = [
    ["Fecha y hora", new Date(evento.ocurrido_at).toLocaleString("es-MX")],
    ["Resultado", evento.resultado],
    ["Responsable", evento.actor_nombre ?? evento.actor_tipo],
    ["Usuario y rol", [evento.actor_username, evento.actor_rol].filter(Boolean).join(" · ")],
    ["Categoría", evento.categoria],
    ["Módulo", evento.modulo],
    ["Acción", evento.accion.replaceAll("_", " ")],
    ["Entidad", [evento.entidad_tipo, evento.entidad_id].filter(Boolean).join(" #")],
  ];

  return (
    <div className="space-y-5 break-words text-sm text-slate-800">
      <dl className="grid grid-cols-2 gap-4">
        {datos.map(([titulo, texto]) => (
          <div key={titulo}>
            <dt className="text-slate-500">{titulo}</dt>
            <dd className="font-medium">{texto || "—"}</dd>
          </div>
        ))}
      </dl>
      {evento.motivo && <p className="rounded-xl bg-amber-50 p-3"><strong>Motivo</strong> · {evento.motivo}</p>}
      {cambios.length > 0 && (
        <div>
          <h4 className="font-semibold">Campos modificados</h4>
          <ul className="mt-2 flex flex-wrap gap-2">
            {cambios.map((campo) => (
              <li key={campo} className="rounded-lg bg-slate-100 px-2 py-1">
                {nombres.get(campo) ?? campo.replaceAll("_", " ")}
              </li>
            ))}
          </ul>
        </div>
      )}
      {campos.length > 0 ? (
        <table className="w-full table-fixed text-left">
          <thead><tr><th>Campo</th><th>Anterior</th><th>Posterior</th></tr></thead>
          <tbody>
            {campos.map((campo) => (
              <tr key={campo} className="border-t">
                <th scope="row" className="py-3">{etiquetas[campo]}</th>
                <td>{valor(antes, campo)}</td>
                <td>{valor(despues, campo)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : <p className="text-slate-500">Sin valores adicionales disponibles.</p>}
    </div>
  );
}

export function BitacoraDetalle({ eventoId, onClose, onForbidden }: Props) {
  const [evento, setEvento] = useState<BitacoraEventoDetalleResponse | null>(null);
  const [error, setError] = useState("");
  const [intento, setIntento] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setError("");
    getBitacoraEvento(eventoId, signal)
      .then((detalle) => {
        if (!signal.aborted) setEvento(detalle);
      })
      .catch((err: unknown) => {
        if (signal.aborted) return;
        if (err instanceof ApiError && err.status === 401) return;
        if (err instanceof ApiError && err.status === 403) return onForbidden();
        setError(err instanceof ApiError && err.status === 404
          ? "El movimiento solicitado no está disponible."
          : "No fue posible cargar el detalle del movimiento.");
      });
    return () => controller.abort();
  }, [eventoId, intento, onForbidden]);

  return (
    <div className="[overflow-wrap:anywhere] [&_p:has(+h3)]:hidden">
      <AdminModal open title="Detalle del movimiento" description={eventoId} onClose={onClose}>
        {error ? (
          <div role="alert" className="space-y-3 text-red-700">
            <p>{error}</p>
            <Button variant="outline" onClick={() => setIntento((n) => n + 1)}>Reintentar</Button>
          </div>
        ) : evento ? (
          <Movimiento evento={evento} />
        ) : (
          <LoadingState label="Cargando detalle..." />
        )}
      </AdminModal>
    </div>
  );
}
