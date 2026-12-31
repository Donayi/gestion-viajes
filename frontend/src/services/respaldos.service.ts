import { apiDownload, apiFetch } from "@/services/api-client";
import type { ListaRespaldosAdministrativos, RespaldoAdministrativo } from "@/types/respaldo";

export function getRespaldosRequest() {
  return apiFetch<ListaRespaldosAdministrativos>("/respaldos?page=1&page_size=100");
}

export function generateRespaldoRequest() {
  return apiFetch<RespaldoAdministrativo>("/respaldos/manual", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
}

export function downloadRespaldoRequest(respaldoId: string) {
  return apiDownload(`/respaldos/${encodeURIComponent(respaldoId)}/descarga`);
}

export type Desafio = {
  id_confirmacion: string;
  challenge_token: string;
  confirmation_phrase: string;
  expires_at: string;
};

export type EstadoRestauracion = {
  id_operacion: string;
  id_respaldo: string;
  fase: "ADMITIDA" | "RECLAMADA" | "INICIO_FISICO_AUTORIZADO" | "FINALIZADA";
  resultado: "VERIFICADA" | "REVERTIDA" | "NO_INICIADA" | "APLICADA_NO_VERIFICADA" | "INDETERMINADA" | null;
  requiere_revision: boolean;
};

export function consultarDisponibilidad(signal: AbortSignal) {
  return apiFetch<string[]>("/respaldos/restauraciones/disponibilidad", { signal, cache: "no-store" });
}

export function solicitarDesafio(id: string, password: string) {
  return apiFetch<Desafio>(`/respaldos/${encodeURIComponent(id)}/restauraciones/desafio`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password }), redirect: "error",
  });
}

export function admitirRestauracion(id: string, desafio: Desafio, frase: string, clave: string) {
  return apiFetch<{ id_operacion: string; admision: "CONFIRMADA"; nueva: boolean }>(
    `/respaldos/${encodeURIComponent(id)}/restauraciones`, {
      method: "POST", redirect: "error",
      headers: { "Content-Type": "application/json", "Idempotency-Key": clave },
      body: JSON.stringify({ challenge_token: desafio.challenge_token, confirmation_phrase: frase }),
    },
  );
}

export function consultarRestauracion(id: string, signal: AbortSignal) {
  return apiFetch<EstadoRestauracion>(`/respaldos/restauraciones/${encodeURIComponent(id)}`, {
    signal, cache: "no-store",
  });
}
