import { apiFetch } from "@/services/api-client";
import type {
  BitacoraEventoDetalleResponse,
  BitacoraEventoListaResponse,
  BitacoraFiltros,
} from "@/types/bitacora";

export function getBitacoraEventos(filtros: BitacoraFiltros = {}, signal?: AbortSignal) {
  const params = new URLSearchParams();
  for (const [nombre, valor] of Object.entries(filtros)) {
    if (valor == null || String(valor).trim() === "") continue;
    params.set(nombre, String(valor));
  }

  const query = params.toString();
  return apiFetch<BitacoraEventoListaResponse>(`/bitacora${query ? `?${query}` : ""}`, {
    cache: "no-store",
    signal,
  });
}

export function getBitacoraEvento(eventoId: string, signal?: AbortSignal) {
  return apiFetch<BitacoraEventoDetalleResponse>(`/bitacora/${encodeURIComponent(eventoId)}`, {
    cache: "no-store",
    signal,
  });
}
