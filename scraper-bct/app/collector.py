"""Collecte BCT : récupération, validation et persistance des données officielles.

Version TN corrigée, 10 décembre 2026.

Principes :
- Jamais de date de cotation déduite de l'horloge du serveur.
- Un cours moyen ne constitue PAS un cours d'achat ou de vente.
- Aucune ligne ne compte comme insérée avant l'exécution SQL réussie.
- Les erreurs sont visibles (status=partial/error), sans faux succès.
- Ce collecteur n'effectue AUCUNE publication WordPress.

Compatibilité : conserve collect_bct, collect_bct_indicators_detail,
backfill_archive, collect_all_bct et les principales clés de retour.

IMPORTANT : la base doit accepter NULL dans ExchangeRate.taux_achat et
ExchangeRate.taux_vente. Vérifier/migrer le schéma AVANT le déploiement.
Le consommateur éditorial doit vérifier status == 'success',
publication_ready et date_cotation_bct avant de générer un brouillon.
"""
from __future__ import annotations

import datetime as dt
import logging
import random
import re
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.bct_client import BctClient
from app.config import settings
from app.models import BctMacroIndicator, ExchangeRate, ExecutionLog
from app.parser import parse_archive_page, parse_bct_index, parse_indicators_page

logger = logging.getLogger(__name__)
_TUNIS_TZ = ZoneInfo("Africa/Tunis")
_CODE_DEVISE = re.compile(r"^[A-Z]{3}$")


def _date_execution_tunis() -> dt.date:
    """Date de l'exécution pour l'audit uniquement, jamais date de cotation."""
    return dt.datetime.now(_TUNIS_TZ).date()


def _parse_source_date(value: Any, *, label: str) -> dt.date:
    """Exige une date réellement présente dans la source et lisible sans déduction."""
    if isinstance(value, dt.datetime):
        date = value.date()
    elif isinstance(value, dt.date):
        date = value
    elif isinstance(value, str):
        v = value.strip()
        try:
            date = dt.date.fromisoformat(v)
        except ValueError:
            try:
                date = dt.datetime.strptime(v, "%d/%m/%Y").date()
            except ValueError as exc:
                raise ValueError(f"{label} invalide : {v!r}") from exc
    else:
        raise ValueError(f"{label} absente ou de type invalide")
    if date > _date_execution_tunis():
        raise ValueError(f"{label} future : {date.isoformat()}")
    return date


def _decimal(v: Any, *, label: str, positive: bool = False) -> Decimal:
    """Conserve la précision décimale et rejette NaN, infini et valeurs invalides."""
    if isinstance(v, bool) or v is None:
        raise ValueError(f"{label} absent ou invalide")
    try:
        n = Decimal(str(v).strip().replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} non numérique") from exc
    if not n.is_finite() or (positive and n <= 0):
        raise ValueError(f"{label} non fini ou non positif")
    return n


def _valid_currency(d: dict[str, Any]) -> dict[str, Any]:
    """Valide un cours déjà normalisé 'pour 1 devise' par le parser BCT.

    Aucun recalcul silencieux : si la valeur brute et l'unité sont numériques,
    leur quotient doit être cohérent avec le cours normalisé (écart de petit
    arrondi toléré, pas une conversion à partir d'un nombre arbitraire).
    """
    if not isinstance(d, dict):
        raise ValueError("entrée devise non structurée")
    code = str(d.get("code") or "").upper().strip()
    if not _CODE_DEVISE.fullmatch(code):
        raise ValueError("code devise absent ou invalide")
    unit = _decimal(d.get("unite"), label=f"unité {code}", positive=True)
    rate = _decimal(d.get("taux_moyen_pour_1"), label=f"cours moyen {code}", positive=True)
    raw_value = d.get("valeur_brute")
    if raw_value is None:
        raise ValueError(f"valeur BCT brute absente pour {code}")
    raw = _decimal(raw_value, label=f"valeur brute {code}", positive=True)
    # Une tolérance de 0,0001 TND / unité n'autorise pas une erreur d'échelle.
    if abs(raw / unit - rate) > Decimal("0.0001"):
        raise ValueError(
            f"normalisation incohérente pour {code} (unité source et cours par 1 devise)"
        )
    return {
        "code": code,
        "rate": rate,
        "unit": unit,
        "raw_value": str(raw_value),
        "raw_html": d.get("raw_html"),
    }


def _execution_log(
    session: Session,
    *,
    execution_id: uuid.UUID,
    step: str,
    status: str,
    message: str,
    start: float,
    payload: dict[str, Any] | None = None,
) -> None:
    """Journalisation de fin de tâche, séparée des données métier."""
    try:
        session.add(
            ExecutionLog(
                execution_id=execution_id,
                agent_name="scraper-bct",
                agent_step=step,
                status=status,
                message=message,
                duree_ms=int((time.perf_counter() - start) * 1000),
                payload_json=payload or {},
            )
        )
        session.commit()
    except Exception:  # noqa: BLE001
        session.rollback()
        logger.exception("Impossible de journaliser la collecte %s / %s", execution_id, step)


def _error_result(
    session: Session,
    *,
    execution_id: uuid.UUID,
    step: str,
    message: str,
    start: float,
    date_execution: dt.date,
) -> dict[str, Any]:
    logger.error("Collecte BCT bloquée (%s) : %s", step, message)
    _execution_log(
        session,
        execution_id=execution_id,
        step=step,
        status="error",
        message=message,
        start=start,
        payload={"date_execution": date_execution.isoformat(), "publication_ready": False},
    )
    return {
        "execution_id": str(execution_id),
        "status": "error",
        "step": step,
        "message": message,
        "date_execution": date_execution.isoformat(),
        "date_cotation": None,
        "date_cotation_bct": None,
        "publication_ready": False,
    }


def collect_bct(session: Session, execution_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Collecte les cours moyens BCT et indicateurs de la page d'accueil.

    Pour une génération automatisée, n'utiliser les données QUE lorsque
    publication_ready == True. Une réponse partial impose une revue humaine.
    """
    execution_id = execution_id or uuid.uuid4()
    started = time.perf_counter()
    date_execution = _date_execution_tunis()
    client = BctClient()

    try:
        html = client.fetch_index()
        parsed = parse_bct_index(html)
        date_cotation = _parse_source_date(
            parsed.get("date_cotation"), label="date de cotation de la page BCT"
        )
        devises = parsed.get("devises") or []
        indicators = parsed.get("indicators") or []
    except Exception as exc:  # noqa: BLE001
        logger.exception("Échec de la lecture ou de la validation de la page BCT")
        return _error_result(
            session,
            execution_id=execution_id,
            step="fetch_or_parse",
            message=str(exc),
            start=started,
            date_execution=date_execution,
        )

    valid_rates: list[dict[str, Any]] = []
    errors_detail: list[str] = []
    seen: set[str] = set()
    for d in devises:
        try:
            row = _valid_currency(d)
            if row["code"] in seen:
                raise ValueError(f"doublon devise {row['code']}")
            seen.add(row["code"])
            valid_rates.append(row)
        except ValueError as exc:
            errors_detail.append(str(exc))

    if not valid_rates:
        return _error_result(
            session,
            execution_id=execution_id,
            step="validation",
            message="Aucune devise BCT valide ; " + "; ".join(errors_detail[:5]),
            start=started,
            date_execution=date_execution,
        )

    devises_ok = 0
    indicators_ok = 0
    now_utc = dt.datetime.now(dt.timezone.utc)
    source_url = settings.BCT_INDEX_URL

    # Séparer chaque écriture dans un SAVEPOINT : aucune erreur SQL n'est
    # ignorée et le nombre de lignes OK correspond aux opérations exécutées.
    for d in valid_rates:
        try:
            with session.begin_nested():
                stmt = pg_insert(ExchangeRate).values(
                    devise_code=d["code"],
                    date_cotation=date_cotation,
                    taux_achat=None,  # la source ne publie PAS un cours d'achat
                    taux_vente=None,  # la source ne publie PAS un cours de vente
                    taux_moyen=d["rate"],
                    source_url=source_url,
                    fiabilite="haute",
                    raw_data_json={
                        "unite_bct": str(d["unit"]),
                        "valeur_brute": d["raw_value"],
                        "raw_html": d["raw_html"],
                        "date_execution": date_execution.isoformat(),
                        "cours_disponible": "moyen_uniquement",
                    },
                    timestamp_collecte=now_utc,
                )
                stmt = stmt.on_conflict_do_update(
                    constraint="uq_rate_devise_date",
                    set_={
                        "taux_achat": None,
                        "taux_vente": None,
                        "taux_moyen": stmt.excluded.taux_moyen,
                        "raw_data_json": stmt.excluded.raw_data_json,
                        "timestamp_collecte": now_utc,
                        "fiabilite": "haute",
                    },
                )
                session.execute(stmt)
            devises_ok += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("Échec écriture devise %s", d["code"])
            errors_detail.append(f"enregistrement {d['code']} : {type(exc).__name__}")

    for ind in indicators:
        try:
            if not isinstance(ind, dict):
                raise ValueError("indicateur non structuré")
            ind_date = _parse_source_date(
                ind.get("date_cotation"), label=f"date indicateur {ind.get('type')}"
            )
            ind_value = _decimal(ind.get("valeur"), label=f"indicateur {ind.get('type')}")
            ind_type = str(ind.get("type") or "").strip()
            if not ind_type:
                raise ValueError("type d'indicateur absent")
            with session.begin_nested():
                session.add(
                    BctMacroIndicator(
                        indicateur_type=ind_type,
                        valeur=ind_value,
                        unite=ind.get("unite"),
                        date_cotation=ind_date,
                        source_url=source_url,
                        fiabilite="haute",
                        raw_data_json={
                            "periode_str": ind.get("periode_str"),
                            "raw_snippet": ind.get("raw_snippet"),
                            "date_execution": date_execution.isoformat(),
                        },
                        timestamp_collecte=now_utc,
                    )
                )
                session.flush()  # détecte les contraintes SQL dans le savepoint
            indicators_ok += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Indicateur ignoré (%s) : %s", (ind or {}).get("type") if isinstance(ind, dict) else "?", exc)
            errors_detail.append(f"indicateur invalide ou non inséré : {str(exc)[:90]}")

    try:
        session.commit()
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        logger.exception("Échec COMMIT données BCT")
        return _error_result(
            session,
            execution_id=execution_id,
            step="database_commit",
            message=f"échec transaction BCT : {type(exc).__name__}",
            start=started,
            date_execution=date_execution,
        )

    status = "error" if devises_ok == 0 else ("partial" if errors_detail else "success")
    # Un seul taux validé peut être utile en BD ; l'article automatisé demande
    # au moins les deux devises majeures vérifiées (EUR et USD).
    published_codes = {r["code"] for r in valid_rates}
    publication_ready = status == "success" and {"EUR", "USD"}.issubset(published_codes)
    fiabilite = "haute" if publication_ready else ("moyenne" if devises_ok else "basse")
    payload = {
        "date_cotation_bct": date_cotation.isoformat(),
        "date_execution": date_execution.isoformat(),
        "devises_ok": devises_ok,
        "indicators_ok": indicators_ok,
        "erreurs": errors_detail[:20],
        "publication_ready": publication_ready,
    }
    _execution_log(
        session,
        execution_id=execution_id,
        step="collect",
        status=status,
        message=f"{devises_ok} devises, {indicators_ok} indicateurs, {len(errors_detail)} erreurs",
        start=started,
        payload=payload,
    )
    return {
        "execution_id": str(execution_id),
        "date_cotation": date_cotation.isoformat(),  # compatibilité historique
        "date_cotation_bct": date_cotation.isoformat(),
        "date_execution": date_execution.isoformat(),
        "devises_collectees": devises_ok,
        "indicateurs_collectes": indicators_ok,
        "fiabilite_globale": fiabilite,
        "duree_ms": int((time.perf_counter() - started) * 1000),
        "status": status,
        "publication_ready": publication_ready,
        "errors_detail": errors_detail[:20],
    }


# ============================================================
# Collecte indicateurs.jsp (Sprint 3)
# ============================================================

def collect_bct_indicators_detail(
    session: Session, execution_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """Collecte des sections détaillées, sans inventer les dates manquantes."""
    execution_id = execution_id or uuid.uuid4()
    started = time.perf_counter()
    date_execution = _date_execution_tunis()
    client = BctClient()
    try:
        html = client.fetch_indicators_page()
        rows = parse_indicators_page(html)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Échec collecte indicateurs.jsp")
        return _error_result(
            session,
            execution_id=execution_id,
            step="fetch_indicators",
            message=str(exc),
            start=started,
            date_execution=date_execution,
        )

    inserted = skipped = errors = 0
    errors_detail: list[str] = []
    for row in rows:
        try:
            if not isinstance(row, dict):
                raise ValueError("section non structurée")
            if row.get("valeur_principale") is None:
                skipped += 1
                continue
            ind_type = str(row.get("type") or "").strip()
            if not ind_type:
                raise ValueError("type absent")
            date_cotation = _parse_source_date(
                row.get("date_cotation"), label=f"date section {ind_type}"
            )
            valeur = _decimal(row["valeur_principale"], label=f"valeur {ind_type}")
            with session.begin_nested():
                session.add(
                    BctMacroIndicator(
                        indicateur_type=ind_type,
                        valeur=valeur,
                        unite=row.get("unite"),
                        date_cotation=date_cotation,
                        source_url=settings.BCT_INDICATORS_URL,
                        fiabilite="haute",
                        raw_data_json={
                            "section_id": row.get("section_id"),
                            "label": row.get("label"),
                            "row_label": row.get("row_label"),
                            "valeurs_brutes": row.get("valeurs_brutes"),
                            "raw_snippet": row.get("raw_snippet"),
                            "date_execution": date_execution.isoformat(),
                        },
                        timestamp_collecte=dt.datetime.now(dt.timezone.utc),
                    )
                )
                session.flush()
            inserted += 1
        except Exception as exc:  # noqa: BLE001
            errors += 1
            msg = f"section {row.get('type') if isinstance(row, dict) else '?'} : {str(exc)[:100]}"
            errors_detail.append(msg)
            logger.warning("%s", msg)

    try:
        session.commit()
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        return _error_result(
            session,
            execution_id=execution_id,
            step="commit_indicators",
            message=f"échec transaction indicateurs : {type(exc).__name__}",
            start=started,
            date_execution=date_execution,
        )

    status = "error" if inserted == 0 else ("partial" if errors else "success")
    _execution_log(
        session,
        execution_id=execution_id,
        step="collect_indicators",
        status=status,
        message=f"{inserted} sections insérées, {skipped} vides, {errors} erreurs",
        start=started,
        payload={
            "inserted": inserted,
            "skipped": skipped,
            "rows_parsed": len(rows),
            "errors_detail": errors_detail[:20],
            "date_execution": date_execution.isoformat(),
        },
    )
    return {
        "execution_id": str(execution_id),
        "sections_inserees": inserted,
        "sections_ignorees": skipped,
        "sections_total": len(rows),
        "duree_ms": int((time.perf_counter() - started) * 1000),
        "status": status,
        "errors_detail": errors_detail[:20],
        "publication_ready": False,  # ces indicateurs ne déclenchent pas d'article seuls
    }


# ============================================================
# Backfill historique via cours_archiv.jsp
# ============================================================

def backfill_archive(
    session: Session,
    date_from: dt.date,
    date_to: dt.date,
    *,
    delay_min_sec: float = 3.0,
    delay_max_sec: float = 6.0,
    skip_weekends: bool = True,
    execution_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Backfill : une date demandée doit correspondre à la date BCT retournée.

    Contrôle d'intégrité : en cas de page sans date ou d'écart de date, aucun
    taux n'est inséré pour ce jour (même si une liste de devises apparaît).
    """
    execution_id = execution_id or uuid.uuid4()
    started = time.perf_counter()
    date_execution = _date_execution_tunis()
    if date_from > date_to:
        return _error_result(
            session,
            execution_id=execution_id,
            step="backfill_archive",
            message="date_from doit être <= date_to",
            start=started,
            date_execution=date_execution,
        )
    if delay_min_sec < 0 or delay_max_sec < delay_min_sec:
        return _error_result(
            session,
            execution_id=execution_id,
            step="backfill_archive",
            message="bornes de délai invalides",
            start=started,
            date_execution=date_execution,
        )

    bct = BctClient()
    inserted = skipped = errors = 0
    devises_total = 0
    errors_detail: list[dict[str, str]] = []
    client = None
    try:
        client = bct.open_archive_session()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Impossible d'ouvrir une session d'archive BCT")
        return _error_result(
            session,
            execution_id=execution_id,
            step="backfill_archive",
            message=f"ouverture archive impossible : {type(exc).__name__}",
            start=started,
            date_execution=date_execution,
        )

    current = date_from
    try:
        while current <= date_to:
            if skip_weekends and current.weekday() >= 5:
                skipped += 1
                current += dt.timedelta(days=1)
                continue

            date_iso = current.isoformat()
            try:
                html = bct.fetch_archive(client, date_iso)
                devises, parsed_date = parse_archive_page(html)
                effective_date = _parse_source_date(
                    parsed_date, label=f"date de cotation de l'archive {date_iso}"
                )
                if effective_date != current:
                    raise ValueError(
                        f"date archive {effective_date.isoformat()} différente de la date demandée {date_iso}"
                    )
                if not devises:
                    raise ValueError("aucune devise fournie par la page d'archive")

                valid_rates = [_valid_currency(d) for d in devises]
                codes = [d["code"] for d in valid_rates]
                if len(set(codes)) != len(codes):
                    raise ValueError("devises en double dans l'archive")
                now_utc = dt.datetime.now(dt.timezone.utc)
                for d in valid_rates:
                    stmt = pg_insert(ExchangeRate).values(
                        devise_code=d["code"],
                        date_cotation=effective_date,
                        taux_achat=None,
                        taux_vente=None,
                        taux_moyen=d["rate"],
                        source_url=BctClient.COURS_ARCHIV_URL,
                        fiabilite="haute",
                        source_type="backfill_archive",
                        raw_data_json={
                            "unite_bct": str(d["unit"]),
                            "valeur_brute": d["raw_value"],
                            "queried_date": date_iso,
                            "date_execution": date_execution.isoformat(),
                            "cours_disponible": "moyen_uniquement",
                        },
                        timestamp_collecte=now_utc,
                    )
                    stmt = stmt.on_conflict_do_update(
                        constraint="uq_rate_devise_date",
                        set_={
                            "taux_achat": None,
                            "taux_vente": None,
                            "taux_moyen": stmt.excluded.taux_moyen,
                            "raw_data_json": stmt.excluded.raw_data_json,
                            "source_type": "backfill_archive",
                            "timestamp_collecte": now_utc,
                            "fiabilite": "haute",
                        },
                    )
                    session.execute(stmt)
                session.commit()  # totalité de la journée ou rien
                inserted += 1
                devises_total += len(valid_rates)
                logger.info("Archive BCT validée : %s (%s devises)", date_iso, len(valid_rates))
            except Exception as exc:  # noqa: BLE001
                session.rollback()  # interdit les données partielles de la journée
                errors += 1
                errors_detail.append({"date": date_iso, "error": str(exc)[:180]})
                logger.warning("Archive BCT rejetée pour %s : %s", date_iso, exc)

            current += dt.timedelta(days=1)
            if current <= date_to:
                time.sleep(random.uniform(delay_min_sec, delay_max_sec))
    finally:
        try:
            if client is not None:
                client.close()
        except Exception:  # noqa: BLE001
            logger.exception("Impossible de fermer la session archive BCT")

    status = "error" if inserted == 0 else ("partial" if errors else "success")
    duree_ms = int((time.perf_counter() - started) * 1000)
    _execution_log(
        session,
        execution_id=execution_id,
        step="backfill_archive",
        status=status,
        message=f"{inserted} jours OK, {skipped} ignorés, {errors} erreurs, {devises_total} devises",
        start=started,
        payload={
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "date_execution": date_execution.isoformat(),
            "inserted": inserted,
            "skipped": skipped,
            "errors": errors,
            "devises_total": devises_total,
            "errors_detail": errors_detail[:50],
        },
    )
    return {
        "execution_id": str(execution_id),
        "status": status,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "date_execution": date_execution.isoformat(),
        "days_ok": inserted,
        "days_skipped": skipped,
        "days_with_errors": errors,
        "devises_inserees": devises_total,
        "duree_secondes": duree_ms // 1000,
        "errors_detail": errors_detail[:20],
        "publication_ready": False,  # backfill = stockage, pas de publication automatique
    }


def collect_all_bct(session: Session, execution_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Collecte taux + indicateurs et expose explicitement le feu vert éditorial."""
    execution_id = execution_id or uuid.uuid4()
    r1 = collect_bct(session, execution_id=execution_id)
    r2 = collect_bct_indicators_detail(session, execution_id=execution_id)
    if r1["status"] == "error" and r2["status"] == "error":
        status = "error"
    elif r1["status"] == "success" and r2["status"] == "success":
        status = "success"
    else:
        status = "partial"
    return {
        "execution_id": str(execution_id),
        "status": status,
        "publication_ready": r1.get("publication_ready", False) and status == "success",
        "date_cotation_bct": r1.get("date_cotation_bct"),
        "date_execution": r1.get("date_execution"),
        "index_jsp": r1,
        "indicateurs_jsp": r2,
    }
