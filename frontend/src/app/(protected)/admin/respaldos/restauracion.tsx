import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/services/api-client";
import {
  admitirRestauracion, consultarDisponibilidad, consultarRestauracion, solicitarDesafio,
  type Desafio, type EstadoRestauracion,
} from "@/services/respaldos.service";
import type { RespaldoAdministrativo } from "@/types/respaldo";

const pending = "pendiente";
const uncertain = "Admisión incierta. Solicita una revisión antes de cualquier otro intento. No se repetirá el envío.";
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function Confirmacion({ item, storageKey, close, track }: {
  item: RespaldoAdministrativo;
  storageKey: string;
  close: () => void;
  track: (id: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const sending = useRef(false);
  const [busy, setBusy] = useState(false);
  const [challenge, setChallenge] = useState<Desafio | null>(null);
  const [phrase, setPhrase] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);

  function expire() {
    setChallenge(null);
    setPhrase("");
    setError("El desafío venció. Vuelve a identificarte.");
  }

  useEffect(() => {
    if (!challenge) return;
    const timer = window.setTimeout(expire, Date.parse(challenge.expires_at) - Date.now());
    return () => window.clearTimeout(timer);
  }, [challenge]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending.current) return;
    sending.current = true;
    setBusy(true);
    setError("");
    let dispatched = false;
    try {
      if (!challenge) {
        const input = event.currentTarget.elements.namedItem("password") as HTMLInputElement;
        const request = solicitarDesafio(item.id_respaldo, input.value);
        input.value = "";
        const response = await request;
        if (!(Date.parse(response.expires_at) > Date.now())) return expire();
        setChallenge(response);
        return;
      }
      if (phrase !== challenge.confirmation_phrase) return;
      if (!(Date.parse(challenge.expires_at) > Date.now())) return expire();
      const key = crypto.randomUUID();
      sessionStorage.setItem(storageKey, pending);
      dispatched = true;
      setChallenge(null);
      setPhrase("");
      const accepted = await admitirRestauracion(item.id_respaldo, challenge, phrase, key);
      if (accepted.admision !== "CONFIRMADA" || !uuid.test(accepted.id_operacion)) {
        return track(pending);
      }
      sessionStorage.setItem(storageKey, accepted.id_operacion);
      track(accepted.id_operacion);
    } catch (err) {
      if (dispatched) {
        if (!(err instanceof ApiError && err.status === 409 &&
          ["CONFIRMATION_INVALID", "CONFIRMATION_EXPIRED"].includes(err.message))) {
          return track(pending);
        }
        sessionStorage.removeItem(storageKey);
        setError("Confirmación inválida o vencida. Solicita otro desafío.");
      } else {
        setError(err instanceof ApiError && err.message === "REAUTHENTICATION_FAILED"
          ? "Contraseña incorrecta." : "No se pudo autorizar la solicitud. Comprueba el acceso y la disponibilidad.");
      }
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  return (
    <dialog ref={dialog} aria-labelledby="restore-title" onCancel={(e) => {
      e.preventDefault();
      if (!sending.current) close();
    }} className="w-11/12 max-w-lg rounded-2xl p-6 text-sm text-slate-800 shadow-xl backdrop:bg-slate-900/50">
      <form className="space-y-4" onSubmit={submit} autoComplete="off">
        <h2 id="restore-title" className="text-xl font-semibold">Restaurar en destino aislado</h2>
        <p className="break-all rounded-lg bg-slate-100 p-3">{item.nombre_archivo}<br />{item.id_respaldo}</p>
        <p>Se restaurará una copia en una base aislada. La base operativa permanecerá intacta.</p>
        {challenge ? (
          <>
            <p>Escribe exactamente esta frase antes de {new Date(challenge.expires_at).toLocaleString()}.</p>
            <code className="block break-all rounded-lg bg-amber-50 p-3">{challenge.confirmation_phrase}</code>
            <input key="phrase" aria-label="Frase de confirmación" className="w-full rounded-lg border p-3"
              value={phrase} onChange={(e) => setPhrase(e.target.value)} onPaste={(e) => e.preventDefault()}
              onDrop={(e) => e.preventDefault()} spellCheck={false} required />
          </>
        ) : (
          <label className="block">Contraseña del administrador
            <input key="password" type="password" name="password" autoComplete="off" disabled={busy}
              className="mt-1 w-full rounded-lg border p-3" required />
          </label>
        )}
        {error && <p role="alert" className="text-red-700">{error}</p>}
        <div className="flex justify-end gap-3">
          <Button variant="secondary" disabled={busy} onClick={close}>Cancelar</Button>
          <Button type="submit" loading={busy} disabled={!!challenge && phrase !== challenge.confirmation_phrase}>
            {challenge ? "Confirmar restauración" : "Solicitar desafío"}
          </Button>
        </div>
      </form>
    </dialog>
  );
}

export function useRestauracion(actor: number | null) {
  const storageKey = `dafreq:restauracion:${actor}`;
  const [owner, setOwner] = useState("");
  const [eligible, setEligible] = useState<string[]>([]);
  const [selected, select] = useState<RespaldoAdministrativo | null>(null);
  const [operation, setOperation] = useState("");
  const [state, setState] = useState<EstadoRestauracion | null>(null);
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setOwner(storageKey);
    setOperation("");
    select(null);
    setState(null);
    setEligible([]);
    setNotice("Comprobando disponibilidad…");
    if (!actor) return;
    const controller = new AbortController();
    const { signal } = controller;
    async function load() {
      try {
        const saved = sessionStorage.getItem(storageKey);
        if (saved) {
          setOperation(uuid.test(saved) ? saved : pending);
          return;
        }
        const ids = await consultarDisponibilidad(signal);
        if (signal.aborted) return;
        setEligible(ids);
        setNotice(ids.length ? "Restauración disponible en un destino aislado." :
          "Restauración deshabilitada. Sin respaldos compatibles o destino ya utilizado.");
      } catch {
        if (!signal.aborted) setNotice("Restauración deshabilitada o sin autorización.");
      }
    }
    void load();
    return () => controller.abort();
  }, [actor, storageKey]);

  useEffect(() => {
    if (!operation || owner !== storageKey || operation === pending || !actor) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number | undefined;
    setNotice("Admisión confirmada. Consultando el estado persistido…");
    async function poll() {
      try {
        const data = await consultarRestauracion(operation, signal);
        if (signal.aborted) return;
        if (data.id_operacion !== operation) throw new Error();
        setState(data);
        if (data.fase !== "FINALIZADA") timer = window.setTimeout(poll, 3000);
      } catch {
        if (signal.aborted) return;
        setState(null);
        setNotice("Seguimiento detenido. Comprueba tu autorización y recarga para consultar. No repitas el envío.");
      }
    }
    void poll();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [actor, operation, owner, storageKey]);

  const active = !!actor && owner === storageKey;
  const verified = state?.fase === "FINALIZADA" && state.resultado === "VERIFICADA" && !state.requiere_revision;
  return {
    action: (item: RespaldoAdministrativo) => active && !operation && item.estado === "DISPONIBLE" &&
      eligible.includes(item.id_respaldo) && (
        <Button className="ml-2" disabled={!!selected} onClick={() => select(item)}>Restaurar</Button>
      ),
    panel: active && (
      <>
        <div role="status" className={`rounded-2xl p-4 text-sm ${verified ? "bg-emerald-50 text-emerald-900" :
          state?.requiere_revision || operation === pending ? "bg-amber-50 text-amber-900" : "bg-slate-100 text-slate-800"}`}>
          {state ? (
            <>
              <p className="break-all">Operación {state.id_operacion} · Respaldo {state.id_respaldo}</p>
              <strong>{state.fase} {state.resultado}</strong>
              {state.requiere_revision && <p>Revisión obligatoria. No repitas la operación.</p>}
              {verified && <p>Restauración verificada en el destino aislado.</p>}
            </>
          ) : operation === pending ? uncertain : notice}
        </div>
        {selected && <Confirmacion item={selected} storageKey={storageKey} close={() => select(null)}
          track={(id) => { select(null); setOperation(id); }} />}
      </>
    ),
  };
}
