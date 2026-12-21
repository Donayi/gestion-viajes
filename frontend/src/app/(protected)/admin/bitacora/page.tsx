"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";

import { AdminEmptyState } from "@/components/admin/admin-empty-state";
import { AdminPageHeader } from "@/components/admin/admin-page-header";
import { AdminTableShell } from "@/components/admin/admin-table-shell";
import { BitacoraDetalle } from "@/components/admin/bitacora-detalle";
import { BitacoraFiltrosForm } from "@/components/admin/bitacora-filtros";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/loading-state";
import { StatusBadge } from "@/components/ui/status-badge";
import { useSession } from "@/hooks/use-session";
import { canSeeBitacora } from "@/lib/permissions";
import { ApiError } from "@/services/api-client";
import { getBitacoraEventos } from "@/services/bitacora.service";
import type { BitacoraEventoListaResponse, BitacoraFiltros } from "@/types/bitacora";

export default function BitacoraPage() {
  const { status, user } = useSession();
  const router = useRouter();
  const permitido = canSeeBitacora(user);

  useEffect(() => {
    if (status === "authenticated" && !permitido) {
      router.replace("/dashboard");
    }
  }, [permitido, router, status]);

  if (status === "loading") {
    return <LoadingState label="Validando acceso administrativo..." />;
  }

  if (status === "anonymous") return null;

  if (!permitido) {
    return <LoadingState label="Redirigiendo al dashboard..." />;
  }

  return <ListadoBitacora key={user?.id_usuario} />;
}

const variantes = { EXITOSO: "success", RECHAZADO: "warning", FALLIDO: "danger" } as const;
const fecha = new Intl.DateTimeFormat("es-MX", { dateStyle: "medium", timeStyle: "medium" });

function ListadoBitacora() {
  const router = useRouter();
  const [consulta, setConsulta] = useState({ filtros: {} as BitacoraFiltros, page: 1, page_size: 25 });
  const [datos, setDatos] = useState<BitacoraEventoListaResponse | null>(null);
  const [error, setError] = useState("");
  const [denegado, setDenegado] = useState(false);
  const [eventoId, setEventoId] = useState<string | null>(null);

  const denegar = useCallback(() => {
    setEventoId(null);
    setDatos(null);
    setDenegado(true);
    router.replace("/dashboard");
  }, [router]);

  useEffect(() => {
    if (denegado) return;
    const controller = new AbortController();
    const { signal } = controller;
    const { filtros, page, page_size } = consulta;
    setDatos(null);
    setError("");
    getBitacoraEventos({ ...filtros, page, page_size }, signal)
      .then((respuesta) => {
        if (!signal.aborted) setDatos(respuesta);
      })
      .catch((err: unknown) => {
        if (signal.aborted) return;
        if (err instanceof ApiError && err.status === 401) return;
        if (err instanceof ApiError && err.status === 403) {
          denegar();
          return;
        }
        setError(err instanceof ApiError ? err.message : "No fue posible cargar los movimientos.");
      });
    return () => controller.abort();
  }, [consulta, denegado, denegar]);

  if (denegado) return <LoadingState label="Redirigiendo al dashboard..." />;

  const conFiltros = Object.values(consulta.filtros).some(Boolean);
  const paginas = datos ? Math.max(1, Math.ceil(datos.total / datos.page_size)) : 1;
  const actualizar = () => setConsulta({ ...consulta });

  return (
    <div className="space-y-6">
      <AdminPageHeader
        eyebrow="Administración"
        title="Bitácora de movimientos"
        description="Historial de operaciones registradas en el sistema."
        actions={<Button variant="secondary" onClick={actualizar}>Actualizar</Button>}
      />
      <BitacoraFiltrosForm onAplicar={(filtros) => setConsulta({ ...consulta, filtros, page: 1 })} />
      {error ? (
        <div role="alert" className="space-y-3 rounded-2xl bg-red-50 p-5 text-red-800">
          <p>{error}</p>
          <Button variant="outline" onClick={actualizar}>Reintentar</Button>
        </div>
      ) : !datos ? (
        <LoadingState label="Cargando movimientos..." />
      ) : (
        <AdminTableShell title={`Movimientos (${datos.total})`}>
          {datos.items.length === 0 ? (
            <AdminEmptyState
              title={conFiltros ? "Sin coincidencias" : "Sin movimientos"}
              description={conFiltros ? "Prueba otros filtros o limpia la búsqueda." : "Todavía no hay movimientos registrados."}
            />
          ) : (
            <table className="min-w-full text-left text-sm text-slate-700">
              <thead className="bg-slate-50">
                <tr>
                  {["Fecha y hora", "Responsable", "Módulo", "Acción", "Entidad", "Resultado", "Detalle"].map((titulo) => (
                    <th key={titulo} scope="col" className="px-4 py-3">{titulo}</th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {datos.items.map((evento) => (
                  <tr key={evento.id_evento} className="[&>td]:px-4 [&>td]:py-4">
                    <td className="whitespace-nowrap">{fecha.format(new Date(evento.ocurrido_at))}</td>
                    <td>
                      <p className="font-medium">{evento.actor_nombre ?? evento.actor_tipo}</p>
                      <p className="text-xs text-slate-500">
                        {[evento.actor_username, evento.actor_rol].filter(Boolean).join(" · ")}
                      </p>
                    </td>
                    <td>{evento.modulo}</td>
                    <td>{evento.accion.replaceAll("_", " ")}</td>
                    <td>{[evento.entidad_tipo, evento.entidad_id].filter(Boolean).join(" #") || "—"}</td>
                    <td><StatusBadge variant={variantes[evento.resultado]}>{evento.resultado}</StatusBadge></td>
                    <td>
                      <Button size="sm" variant="secondary" onClick={() => setEventoId(evento.id_evento)}>
                        Ver detalle
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <div className="flex flex-wrap items-center justify-between gap-3 border-t p-4 text-sm">
            <label>Por página
              <select
                className="ml-2 rounded-lg border p-2"
                value={datos.page_size}
                onChange={(e) => setConsulta({ ...consulta, page: 1, page_size: Number(e.target.value) })}
              >
                {[25, 50, 100].map((n) => <option key={n}>{n}</option>)}
              </select>
            </label>
            <span>Página {datos.page} de {paginas}</span>
            <div className="flex gap-2">
              <Button variant="secondary" disabled={datos.page <= 1}
                onClick={() => setConsulta({ ...consulta, page: datos.page - 1 })}>Anterior</Button>
              <Button variant="secondary" disabled={datos.page >= paginas}
                onClick={() => setConsulta({ ...consulta, page: datos.page + 1 })}>Siguiente</Button>
            </div>
          </div>
        </AdminTableShell>
      )}
      {eventoId && (
        <BitacoraDetalle
          key={eventoId}
          eventoId={eventoId}
          onClose={() => setEventoId(null)}
          onForbidden={denegar}
        />
      )}
    </div>
  );
}
