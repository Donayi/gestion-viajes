import { apiFetch } from "@/services/api-client";
import type {
  CreateEvidenciaPayload,
  EvidenciaResponse,
  PresignUploadRequest,
  PresignUploadResponse,
  TipoEvidencia
} from "@/types/evidencia";

export function getTiposEvidenciaRequest() {
  return apiFetch<TipoEvidencia[]>("/viajes/catalogos/tipos-evidencia");
}

export function getPresignedUrlRequest(payload: PresignUploadRequest) {
  return apiFetch<PresignUploadResponse>("/evidencias/presign-upload", {
    method: "POST",
    body: JSON.stringify(payload),
    headers: {
      "Content-Type": "application/json"
    }
  });
}

export async function uploadFileToR2(uploadUrl: string, file: File) {
  const response = await fetch(uploadUrl, {
    method: "PUT",
    headers: {
      "Content-Type": file.type || "application/octet-stream"
    },
    body: file
  });

  if (!response.ok) {
    throw new Error("No fue posible subir el archivo a almacenamiento");
  }
}

export function createEvidenciaRequest(viajeId: number, payload: CreateEvidenciaPayload) {
  return apiFetch<EvidenciaResponse>(`/viajes/${viajeId}/evidencias`, {
    method: "POST",
    body: JSON.stringify(payload),
    headers: {
      "Content-Type": "application/json"
    }
  });
}

export function getEvidenciasByViajeRequest(viajeId: number) {
  return apiFetch<EvidenciaResponse[]>(`/viajes/${viajeId}/evidencias`);
}

export function getDescargaEvidenciaRequest(viajeId: number, evidenciaId: number) {
  return apiFetch<{ url: string }>(`/viajes/${viajeId}/evidencias/${evidenciaId}/descarga`);
}

export async function openSignedFile(request: () => Promise<{ url: string }>, filename?: string) {
  if (!filename) {
    // Reservar la pestaña durante el clic para evitar el bloqueo de ventanas emergentes.
    const tab = window.open("about:blank", "_blank");
    if (!tab) throw new Error("Permite las ventanas emergentes para abrir el archivo.");
    tab.opener = null;
    try {
      const { url } = await request();
      tab.location.replace(url);
    } catch (error) {
      tab.close();
      throw error;
    }
    return;
  }

  const { url } = await request();
  const response = await fetch(url, { credentials: "omit", referrerPolicy: "no-referrer" });
  if (!response.ok) throw new Error("No fue posible descargar el archivo.");
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await response.blob());
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}
