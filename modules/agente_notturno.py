# -*- coding: utf-8 -*-
"""agente_notturno.py — esecuzione non presidiata delle Richieste AdE.

Un altro programma (es. eAgente, da un'attività pianificata) lancia:

    cita_browser.py --richiesta C:\\percorso\\richiesta.json

Se cITA Browser è già aperto, il comando arriva all'istanza aperta col canale IPC
che esiste già; altrimenti parte una nuova istanza, che a fine lavoro si chiude.

Il browser esegue gli stessi flussi dei pulsanti (login dal profilo, wizard,
Veloce, Massive, download della risposta): qui non si rifà niente, si chiamano
le funzioni già pronte e si raccolgono gli esiti. Durante l'esecuzione le
finestre di avviso diventano righe di log (nessuno le potrebbe chiudere).

richiesta.json:
{
  "esito": "C:\\percorso\\esito.json",        # obbligatorio: dove scrivere l'esito
  "inattivita_min": 15,                     # facoltativo: passo fermo da N minuti = fallito
  "passi": [
    {"tipo": "veloce",   "piva": "...", "da": "AAAA-MM-GG", "a": "AAAA-MM-GG",
     "categorie": ["fe_emesse", "fe_ricevute"]},                 # max 30 giorni
    {"tipo": "massiva",  "piva": "...", "da": "...", "a": "...",
     "tipi": ["corrispettivi"], "tipo_corr": "RT"},              # max 90 giorni
     # tipi validi: fatture_emesse, fatture_ricevute, fatture_disposizione, corrispettivi
    {"tipo": "risposta", "piva": "...", "id": "<id richiesta massiva>"},
    {"tipo": "ricevute", "piva": "...",                         # notifiche SdI per idSdi
     "fatture": [{"id_sdi": "...", "verso": "emessa"|"ricevuta"|"trasmessa",
                  "data": "AAAA-MM-GG", "numero": "..."}]}       # data = invio/accoglienza SdI
  ]
}

esito.json (riscritto dopo ogni passo; "stato" diventa "finito" alla fine):
{
  "stato": "in_corso" | "finito", "inizio": ..., "fine": ..., "ok": bool,
  "passi": [ {<passo>, "ok": bool, "errore": "...", "file": [...], "dettagli": {...},
              "avvisi": [...], "log": [...]} ]
}
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

OPZIONE = "--richiesta"
INTERVALLO_CONTROLLO_MS = 5000
ATTESA_DOPO_AVVISO_S = 20          # dopo un avviso, se il browser è fermo il passo è fallito
INATTIVITA_MIN_DEFAULT = 15        # passo senza nessuna riga di log da N minuti = fallito
ATTESA_LIBERO_S = 120              # prima di un passo, attesa che il browser sia libero


def _adesso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm_piva(piva) -> str:
    s = str(piva or "").strip().upper()
    if s.startswith("IT"):
        s = s[2:]
    return s


def _percorso_richiesta(args: list) -> str | None:
    args = list(args or [])
    for i, a in enumerate(args):
        if a == OPZIONE and i + 1 < len(args):
            return args[i + 1]
        if isinstance(a, str) and a.startswith(OPZIONE + "="):
            return a.split("=", 1)[1]
    return None


def da_avvio(browser, args: list) -> None:
    """Chiamata all'avvio dell'istanza: se lanciata con --richiesta, esegue e poi chiude."""
    p = _percorso_richiesta(args)
    if p:
        _avvia(browser, p, chiudi_alla_fine=True)


def gestisci_args(browser, args: list) -> bool:
    """Chiamata per gli argomenti arrivati via IPC da un secondo processo.
    True se era una richiesta dell'agente (gli argomenti non vanno aperti come file)."""
    p = _percorso_richiesta(args)
    if not p:
        return False
    # Istanza già aperta (forse da un utente): a fine lavoro resta aperta.
    _avvia(browser, p, chiudi_alla_fine=False)
    return True


def _avvia(browser, percorso: str, chiudi_alla_fine: bool) -> None:
    try:
        richiesta = json.loads(Path(percorso).read_text(encoding="utf-8-sig"))
    except Exception as e:
        # Senza richiesta leggibile non c'è nemmeno il percorso dell'esito: si scrive
        # accanto alla richiesta, con lo stesso nome + .esito.json
        _scrivi_json(Path(str(percorso) + ".esito.json"), {
            "stato": "finito", "ok": False, "inizio": _adesso(), "fine": _adesso(),
            "errore": f"richiesta illeggibile: {e}", "passi": []})
        if chiudi_alla_fine:
            QTimer.singleShot(1000, QApplication.instance().quit)
        return
    esito_path = Path(richiesta.get("esito") or (str(percorso) + ".esito.json"))
    corrente = getattr(browser, "_agente", None)
    if corrente is not None and not corrente.finito:
        _scrivi_json(esito_path, {
            "stato": "finito", "ok": False, "inizio": _adesso(), "fine": _adesso(),
            "errore": "cITA Browser sta già eseguendo un'altra richiesta dell'agente",
            "passi": []})
        return
    browser._agente = AgenteNotturno(browser, richiesta, esito_path, chiudi_alla_fine)
    browser._agente.parti()


def _scrivi_json(path: Path, dati: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(dati, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


class AgenteNotturno:
    def __init__(self, browser, richiesta: dict, esito_path: Path, chiudi_alla_fine: bool):
        self.b = browser
        self.richiesta = richiesta
        self.esito_path = esito_path
        self.chiudi_alla_fine = chiudi_alla_fine
        self.inattivita_s = 60 * float(richiesta.get("inattivita_min") or INATTIVITA_MIN_DEFAULT)
        self.passi = [dict(p) for p in (richiesta.get("passi") or []) if isinstance(p, dict)]
        self.esiti: list[dict] = []
        self.idx = -1
        self.corrente: dict | None = None
        self.finito = False
        self.inizio = _adesso()
        self._ultima_attivita = time.monotonic()
        self._attesa_libero_da = 0.0
        self._originali: dict = {}
        self._timer = QTimer()
        self._timer.setInterval(INTERVALLO_CONTROLLO_MS)
        self._timer.timeout.connect(self._controllo)

    # ── avvio / fine ────────────────────────────────────────────────────────
    def parti(self):
        self._non_presidiato(True)
        self._log_generale(f"Richiesta agente: {len(self.passi)} passi, esito in {self.esito_path}")
        self._scrivi_esito()
        self._timer.start()
        QTimer.singleShot(500, self._prossimo)

    def _termina(self):
        if self.finito:
            return
        self.finito = True
        self._timer.stop()
        self._non_presidiato(False)
        self._scrivi_esito()
        if self.chiudi_alla_fine:
            QTimer.singleShot(2000, QApplication.instance().quit)

    def _scrivi_esito(self):
        _scrivi_json(self.esito_path, {
            "stato": "finito" if self.finito else "in_corso",
            "inizio": self.inizio,
            "fine": _adesso() if self.finito else "",
            "ok": bool(self.esiti) and all(e.get("ok") for e in self.esiti)
                  and len(self.esiti) == len(self.passi),
            "cartella_download": str(self.b.download_dir),
            "passi": self.esiti,
        })

    # ── modalità non presidiata: avvisi → log ───────────────────────────────
    def _non_presidiato(self, attiva: bool):
        if attiva:
            self._originali = {
                "information": QMessageBox.information, "warning": QMessageBox.warning,
                "critical": QMessageBox.critical, "question": QMessageBox.question,
                "getItem": QInputDialog.getItem,
                "_dl_log": self.b.__dict__.get("_dl_log"), "_wiz_log": self.b.__dict__.get("_wiz_log"),
                "_salva_b64": self.b.__dict__.get("_salva_b64"),
            }
            QMessageBox.information = self._finestra("informazione")
            QMessageBox.warning = self._finestra("avviso")
            QMessageBox.critical = self._finestra("errore")
            QMessageBox.question = self._domanda
            QInputDialog.getItem = self._scelta
            # log e file salvati del browser: si leggono anche per l'esito
            dl_log, wiz_log, salva = self.b._dl_log, self.b._wiz_log, self.b._salva_b64

            def _dl_log(msg, *a, **k):
                self._registra_log(msg)
                return dl_log(msg, *a, **k)

            def _wiz_log(msg, *a, **k):
                self._registra_log(msg)
                return wiz_log(msg, *a, **k)

            def _salva_b64(*a, **k):
                p = salva(*a, **k)
                if p and self.corrente is not None:
                    self.corrente["file"].append(str(p))
                return p

            self.b._dl_log, self.b._wiz_log, self.b._salva_b64 = _dl_log, _wiz_log, _salva_b64
        else:
            o = self._originali
            if not o:
                return
            QMessageBox.information = o["information"]
            QMessageBox.warning = o["warning"]
            QMessageBox.critical = o["critical"]
            QMessageBox.question = o["question"]
            QInputDialog.getItem = o["getItem"]
            for nome in ("_dl_log", "_wiz_log", "_salva_b64"):
                if o.get(nome) is None:
                    self.b.__dict__.pop(nome, None)      # torna il metodo della classe
                else:
                    setattr(self.b, nome, o[nome])
            self._originali = {}

    def _finestra(self, gravita: str):
        def _fn(_parent, titolo="", testo="", *a, **k):
            riga = f"[{gravita}] {titolo}: {str(testo).strip()}"
            self._registra_log(riga)
            if self.corrente is not None:
                self.corrente["avvisi"].append(riga)
                if gravita != "informazione":
                    self.corrente["_avviso_ts"] = time.monotonic()
            return QMessageBox.StandardButton.Ok
        return _fn

    def _domanda(self, _parent, titolo="", testo="", *a, **k):
        # Nessuno può rispondere: la risposta prudente è No.
        self._registra_log(f"[domanda, risposto No] {titolo}: {str(testo).strip()}")
        return QMessageBox.StandardButton.No

    def _scelta(self, _parent, titolo="", etichetta="", *a, **k):
        self._registra_log(f"[scelta annullata] {titolo}: {etichetta}")
        return "", False

    def _registra_log(self, msg):
        self._ultima_attivita = time.monotonic()
        if self.corrente is not None:
            self.corrente["log"].append(str(msg))

    def _log_generale(self, msg):
        try:
            self.b._dl_log(msg)
        except Exception:
            pass

    # ── sequenza dei passi ──────────────────────────────────────────────────
    def _prossimo(self):
        if self.finito:
            return
        self.idx += 1
        if self.idx >= len(self.passi):
            self.corrente = None
            self._termina()
            return
        passo = self.passi[self.idx]
        self.corrente = {**passo, "ok": False, "errore": "", "file": [], "dettagli": {},
                         "avvisi": [], "log": [], "inizio": _adesso(), "fine": ""}
        self._ultima_attivita = time.monotonic()
        self._attesa_libero_da = time.monotonic()
        self._prova_avvio()

    def _prova_avvio(self):
        """Il passo parte solo a browser libero (un utente potrebbe star scaricando)."""
        if self.finito or self.corrente is None or self.corrente.get("_avviato"):
            return
        if self.b._dl_occupato():
            if time.monotonic() - self._attesa_libero_da > ATTESA_LIBERO_S:
                self._chiudi_passo(False, "cITA Browser occupato in un altro download")
                return
            QTimer.singleShot(3000, self._prova_avvio)
            return
        self.corrente["_avviato"] = True
        self._ultima_attivita = time.monotonic()
        try:
            errore = self._esegui(self.corrente)
        except Exception as e:
            errore = f"errore interno: {e}"
        if errore:
            self._chiudi_passo(False, errore)

    def _chiudi_passo(self, ok: bool, errore: str = "", dettagli: dict | None = None):
        c = self.corrente
        if c is None or c.get("fine"):
            return
        c["ok"] = bool(ok)
        if errore and not c["errore"]:
            c["errore"] = errore
        if dettagli:
            c["dettagli"].update(dettagli)
        c["fine"] = _adesso()
        for k in [k for k in c if k.startswith("_")]:
            c.pop(k, None)
        self.esiti.append(c)
        self.corrente = None
        self._scrivi_esito()
        # Una richiesta lasciata a metà (timeout) può avere il browser ancora occupato:
        # i passi seguenti aspettano che si liberi, altrimenti falliscono da soli.
        QTimer.singleShot(1500, self._prossimo)

    def _controllo(self):
        """Ogni 5 s: un avviso col browser fermo, o un passo muto da troppo, chiude il passo."""
        c = self.corrente
        if self.finito or c is None or not c.get("_avviato"):
            return
        ts = c.get("_avviso_ts")
        if ts and time.monotonic() - ts > ATTESA_DOPO_AVVISO_S and not self.b._dl_occupato():
            self._chiudi_passo(False, c["avvisi"][-1] if c["avvisi"] else "interrotto da un avviso")
            return
        if time.monotonic() - self._ultima_attivita > self.inattivita_s:
            self._chiudi_passo(False, f"nessuna attività da {int(self.inattivita_s // 60)} minuti")

    # ── esecuzione di un passo ──────────────────────────────────────────────
    def _richiesta_base(self, passo: dict) -> tuple[dict | None, str]:
        piva = _norm_piva(passo.get("piva"))
        if not piva:
            return None, "piva mancante"
        sogg = None
        for s in self.b._soggetti_attivi():
            if _norm_piva(s.get("piva")) == piva:
                sogg = s
                break
        if sogg is None:
            return None, f"la partita IVA {piva} non è in nessun profilo di cITA Browser"
        prof = self.b._profilo_login_per_piva(piva)
        if not self.b._ha_credenziali(prof):
            # Senza credenziali il browser proseguirebbe aspettando un login a mano
            return None, (f"il profilo di cITA Browser per {piva} non ha le credenziali "
                          f"per il login automatico")
        r = {"soggetto": sogg, "piva": piva, "cf": str(sogg.get("cf") or piva).upper(),
             "tipo_utenza": sogg.get("tipo_utenza", "")}
        return r, ""

    @staticmethod
    def _date(passo: dict, max_gg: int) -> tuple[str, str, str]:
        try:
            da = date.fromisoformat(str(passo.get("da")))
            a = date.fromisoformat(str(passo.get("a")))
        except Exception:
            return "", "", "date mancanti o non valide (AAAA-MM-GG)"
        if a < da:
            return "", "", "la data iniziale è dopo quella finale"
        # stesso conteggio dei form di cITA Browser (ade_core.valida_intervallo)
        if (a - da).days > max_gg:
            return "", "", (f"periodo di {(a - da).days + 1} giorni: il massimo è "
                            f"{max_gg + 1} giorni estremi compresi")
        return da.isoformat(), a.isoformat(), ""

    def _esegui(self, passo: dict) -> str:
        from modules import ade_core as AC
        tipo = passo.get("tipo")
        if tipo not in ("veloce", "massiva", "risposta", "ricevute"):
            return f"tipo di passo sconosciuto: {tipo}"
        if tipo in ("veloce", "massiva"):
            _da, _a, err = self._date(passo, AC.VELOCE_MAX_GG if tipo == "veloce"
                                      else AC.MASSIVA_MAX_GG)
            if err:
                return err
        if tipo == "massiva":
            ignoti = [t for t in (passo.get("tipi") or []) if t not in AC.MASS_TIPI_LABEL]
            if ignoti:
                return (f"tipi di richiesta massiva sconosciuti: {', '.join(map(str, ignoti))} "
                        f"(validi: {', '.join(AC.MASS_TIPI_LABEL)})")
        if tipo == "ricevute":
            _items, err = self._voci_ricevute(passo)
            if err:
                return err
        r, err = self._richiesta_base(passo)
        if err:
            return err
        if tipo == "veloce":
            da, a, err = self._date(passo, AC.VELOCE_MAX_GG)
            if err:
                return err
            cat = [c for c in (passo.get("categorie") or [AC.CAT_FE_EMESSE, AC.CAT_FE_RICEVUTE])
                   if c != AC.CAT_CORRISPETTIVI]
            r.update({"modo": "veloce", "da": da, "a": a, "categorie": cat})
            self._log_generale(f"[agente] Veloce {r['piva']} {da}..{a} {cat}")
            self.b._esegui_richiesta_veloce(r)
            return ""
        if tipo == "massiva":
            da, a, err = self._date(passo, AC.MASSIVA_MAX_GG)
            if err:
                return err
            tipi = passo.get("tipi") or [AC.MASS_CORRISPETTIVI]
            ignoti = [t for t in tipi if t not in AC.MASS_TIPI_LABEL]
            if ignoti:
                return (f"tipi di richiesta massiva sconosciuti: {', '.join(map(str, ignoti))} "
                        f"(validi: {', '.join(AC.MASS_TIPI_LABEL)})")
            r.update({"modo": "massiva", "da": da, "a": a, "tipi": tipi,
                      "tipo_corr": passo.get("tipo_corr") or "RT"})
            self._log_generale(f"[agente] Massiva {r['piva']} {da}..{a} {tipi}")
            self.b._esegui_richiesta_massiva(r)
            return ""
        if tipo == "ricevute":
            items, err = self._voci_ricevute(passo)
            if err:
                return err
            self._log_generale(f"[agente] Ricevute SdI {r['piva']}: {len(items)} fatture")
            self._scarica_ricevute(r, items)
            return ""
        if tipo == "risposta":
            id_r = str(passo.get("id") or "").strip()
            if not id_r:
                return "id della richiesta massiva mancante"
            self._log_generale(f"[agente] Risposta {id_r} per {r['piva']}")
            self._scarica_risposta(r, id_r)
            return ""
        return f"tipo di passo sconosciuto: {tipo}"

    @staticmethod
    def _voci_ricevute(passo: dict) -> tuple[list, str]:
        """Le voci per scarica_ricevute_batch. La data serve: la ricerca nel monitoraggio
        guarda 5 giorni attorno all'invio, senza data cercherebbe attorno a oggi."""
        verso_tipo = {"emessa": "emesse", "ricevuta": "ricevute", "trasmessa": "trasmessa"}
        items, errori = [], []
        for i, f in enumerate(passo.get("fatture") or [], 1):
            id_sdi = str((f or {}).get("id_sdi") or "").strip()
            verso = str((f or {}).get("verso") or "").strip().lower()
            data = str((f or {}).get("data") or "").strip()
            if not id_sdi:
                errori.append(f"voce {i}: id_sdi mancante")
                continue
            if verso not in verso_tipo:
                errori.append(f"voce {i} ({id_sdi}): verso deve essere emessa, ricevuta o trasmessa")
                continue
            try:
                date.fromisoformat(data[:10])
            except Exception:
                errori.append(f"voce {i} ({id_sdi}): data mancante o non valida (AAAA-MM-GG)")
                continue
            items.append({"id_sdi": id_sdi, "numero": str(f.get("numero") or id_sdi),
                          "tipo": verso_tipo[verso], "data": data[:10], "data_acc": data[:10]})
        if errori:
            return [], "; ".join(errori)
        if not items:
            return [], "nessuna fattura indicata"
        return items, ""

    def _scarica_ricevute(self, r: dict, items: list):
        """Sessione del soggetto (il monitoraggio usa i soli cookie), poi la funzione
        già pronta dell'Hub fatture. Finisce passando da _on_done → fine_veloce."""
        def _dopo_utenza(ok):
            if self.corrente is None:
                return
            if not ok:
                self._chiudi_passo(False, self.corrente["avvisi"][-1] if self.corrente["avvisi"]
                                   else "login o scelta utenza AdE non riusciti")
                return

            def _vai():
                tab = self.b._tab_ivaservizi()
                if not tab:
                    self._chiudi_passo(False, "nessuna scheda AdE aperta dopo il login")
                    return
                try:
                    self.b.tabs.setCurrentWidget(tab)   # la funzione usa la scheda corrente
                except Exception:
                    pass
                self.b.scarica_ricevute_batch(items)
            QTimer.singleShot(2500, _vai)

        self.b._assicura_utenza(r, _dopo_utenza)

    def _scarica_risposta(self, r: dict, id_r: str):
        """Come 'Lista richieste' → download, ma senza tabella: sessione del soggetto,
        area mass-web, poi lo stesso download (dettaglio → tracc → zip)."""
        tipo_r = ""
        try:
            from modules.richieste_store import RichiesteMassiveStore
            st = RichiesteMassiveStore()._reqs.get(id_r, {})
            tipo_r = st.get("tipo", "") or st.get("sottotipo", "")
        except Exception:
            pass

        def _dopo_utenza(ok):
            if self.corrente is None:
                return
            if not ok:
                self._chiudi_passo(False, self.corrente["avvisi"][-1] if self.corrente["avvisi"]
                                   else "login o scelta utenza AdE non riusciti")
                return

            def _vai():
                tab = self.b._tab_ivaservizi()
                if not tab:
                    self._chiudi_passo(False, "nessuna scheda AdE aperta dopo il login")
                    return
                self.b._page_for_dl = tab.page()
                self.b._posiziona_mass_web(
                    tab, lambda: self.b._scarica_dopo_chiusura(id_r, tipo_r))
            QTimer.singleShot(2500, _vai)

        self.b._assicura_utenza(r, _dopo_utenza)

    # ── agganci chiamati da cita_browser.py a fine flusso ───────────────────
    def fine_veloce(self, report: dict) -> bool:
        """Da _on_done (Veloce e Ricevute SdI). True = gestito qui (niente finestra degli esiti)."""
        c = self.corrente
        if c is None or c.get("tipo") not in ("veloce", "ricevute"):
            return False
        veloce = c.get("tipo") == "veloce"
        if veloce:
            try:
                self.b._salva_falliti()     # i falliti restano recuperabili come col pulsante
            except Exception:
                pass
        errori = list(report.get("errori", []) or [])
        # _dl_falliti è del Veloce: per le ricevute sarebbe quello di un passo precedente
        falliti = list(getattr(self.b, "_dl_falliti", []) or []) if veloce else []
        self._chiudi_passo(not errori and not falliti,
                           "" if not (errori or falliti) else
                           f"{len(errori)} errori, {len(falliti)} download falliti",
                           {"scaricate": report.get("scaricate", 0),
                            "metadati": report.get("metadati", 0),
                            "in_attesa": len(report.get("in_attesa", []) or []),
                            "errori": [str(e) for e in errori][:50],
                            "falliti": [{k: f.get(k, "") for k in ("numero", "data", "tipo", "http")}
                                        for f in falliti][:200],
                            # le voci delle liste AdE (idSdi, numero, data, ricezione...): servono a chi
                            # riceve i file per collegarli al documento. Solo i valori semplici.
                            "elenco": [{k: v for k, v in f.items()
                                        if isinstance(v, (str, int, float, bool)) or v is None}
                                       for f in (getattr(self.b, "_all_fatture", []) or [])
                                       if isinstance(f, dict)][:5000] if veloce else []})
        return True

    def fine_massiva(self, info: dict, inviati: list, falliti: list, limite: list,
                     limite_msg: str, incongruente: bool):
        """Da _riepilogo_massivo (prima che azzeri le liste)."""
        c = self.corrente
        if c is None or c.get("tipo") != "massiva":
            return
        errore = ""
        if incongruente:
            errore = "AdE: Partita IVA incongruente (utenza di lavoro di un altro soggetto)"
        elif limite:
            errore = f"limite giornaliero AdE raggiunto: {', '.join(limite)} {limite_msg}".strip()
        elif falliti:
            errore = "richieste non inviate: " + ", ".join(str(f) for f in falliti)
        self._chiudi_passo(bool(inviati) and not errore, errore,
                           {"inviate": [{"id": v.get("id"), "sub": v.get("sub"),
                                         "cartella": v.get("subdir")} for v in inviati],
                            "periodo": f"{info.get('da', '')}..{info.get('a', '')}"})

    def fine_risposta(self, ctx: dict, result):
        """Da _on_file_richiesta (finally): zip salvato oppure risposta non pronta/errore."""
        c = self.corrente
        if c is None or c.get("tipo") != "risposta" or str(c.get("id")) != str(ctx.get("id")):
            return
        if isinstance(result, dict) and result.get("ok"):
            nome = f"{ctx.get('id')}_fileProdotto1.zip"
            trovati = [p for p in (self.b.download_dir / "massive" / "corrispettivi" / nome,
                                   self.b.download_dir / "massive" / "fatture" / nome) if p.exists()]
            c["file"].extend(str(p) for p in trovati)
            self._chiudi_passo(bool(trovati), "" if trovati else "zip non trovato dopo il salvataggio")
            return
        status = result.get("status", "") if isinstance(result, dict) else ""
        err = result.get("error", "") if isinstance(result, dict) else str(result)
        # Una risposta non ancora elaborata dall'AdE finisce qui: chi chiama riprova
        # nei giorni seguenti (fino a 5 dall'invio).
        self._chiudi_passo(False, f"risposta non scaricata (HTTP {status}): {str(err)[:300]}",
                           {"http": status})
