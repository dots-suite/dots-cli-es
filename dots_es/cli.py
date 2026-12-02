import json
import pprint
import re
import os
import csv
import itertools
from datetime import datetime, timezone
import time
from functools import lru_cache
from typing import Any, Optional
from importlib import resources

import click
import httpx
import asyncio
from elasticsearch import Elasticsearch
from lxml import etree

from dots_es.config_loader import load_config, es_basic_auth

from dots_es.api.search_fields import SEARCH_FIELDS, SearchField, get_value, SearchFieldFamily, build_filtered_temporal_metadata


# ============================================================
# SIMPLE APP OBJECT
# ============================================================

class App:
    def __init__(self, config_dict: dict):
        """Initialize the application with configuration and Elasticsearch client.

        :param config_dict: Flattened configuration dictionary
        :type config_dict: dict
        """
        self.config = config_dict
        # Initialize Elasticsearch client if URL is provided
        self.elasticsearch = Elasticsearch(
            [self.config["ELASTICSEARCH_URL"]],
            basic_auth=es_basic_auth()
        ) if self.config.get("ELASTICSEARCH_URL") else None

        # Combined indexes string for ES
        self.all_indexes = f"{self.config['FRAGMENT_INDEX']},{self.config['RESOURCE_INDEX']}"

        # Store excluded collections as lowercase for case-insensitive comparison
        self.excluded_collections = {c.lower() for c in self.config.get("ADDITIONAL_EXCLUDED_COLLECTIONS", [])}

        # Placeholder for indexing statistics
        self.index_stats = {}

# ============================================================
# CLI CONTEXT OBJECT
# ============================================================

class CLIContext:
    """
    Object shared across CLI commands.
    Holds config and lazily builds App when needed.
    """

    def __init__(self, config_dict: dict):
        self.config = config_dict
        self._app: Optional[App] = None

    @property
    def app(self) -> App:
        """Lazy instantiation of App."""
        if self._app is None:
            self._app = App(self.config)
        return self._app

# ============================================================
# FUNCTIONS
# ============================================================

clean_tags = re.compile('<.*?>')
body_tag = re.compile('<body(?:(?:.|\n)*?)>((?:.|\n)*?)</body>')

app = None

XML_NS = {"tei": "http://www.tei-c.org/ns/1.0"}
# Deleting a large index can take longer than the httpx default of 5 s
ES_DELETE_TIMEOUT = 120

ts = datetime.now(timezone.utc).strftime("%Y_%m_%d_%H_%M")

def count_csv_rows(csv_path: str) -> int:
    """Compte le nombre de lignes (hors header) dans un CSV."""
    if not os.path.isfile(csv_path):
        return 0

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        rows = list(reader)

    # 0 ou 1 ligne → uniquement le header
    return max(0, len(rows) - 1)

def format_duration(seconds: float) -> str:
    """Formate une durée en HH:MM:SS."""
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

def report_timing(csv_path: str, row: dict):
    header = [
        "timestamp",
        "level",
        "id",
        "parent_id",
        "duration_sec",
        "duration_hms",
    ]
    ensure_csv_file(csv_path, header)

    with open(csv_path, mode="a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=header)
        writer.writerow(row)

def ensure_csv_file(csv_path: str, header: list):
    """Crée le fichier CSV avec header si n'existe pas."""
    os.makedirs(os.path.dirname(csv_path), exist_ok=True)
    if not os.path.isfile(csv_path):
        with open(csv_path, mode="w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=header)
            writer.writeheader()

def get_indexation_csv_paths(app):
    """
    Retourne les chemins des fichiers CSV horodatés pour CE run
    """
    base_dir = "indexation_reporting"
    os.makedirs(base_dir, exist_ok=True)

    return {
        "dts_sanitization": os.path.join(
            base_dir,
            f"{ts}_metadata_dts_sanitization.csv"
        ),
        "document_exceptions": os.path.join(
            base_dir,
            f"{ts}_{app.config['FRAGMENT_INDEX']}_indexation_exceptions.csv"
        ),
        "document_no_text": os.path.join(
            base_dir,
            f"{ts}_{app.config['FRAGMENT_INDEX']}_no_text.csv"
        ),
        "collection_exceptions": os.path.join(
            base_dir,
            f"{ts}_collection_exceptions.csv"
        ),
        "timing": os.path.join(
            base_dir,
            f"{ts}_dots_indexation_timing.csv"
        ),
        "indexed_passages_report": os.path.join(
            base_dir,
            f"{ts}_indexed_passages_report.csv"
        ),
        "passage_exceptions": os.path.join(
            base_dir,
            f"{ts}_passage_exceptions.csv"
        )
    }

def sanitize_dts_json(data: dict, app, collection_id: str):
    """
    Nettoie récursivement le JSON DTS :
    - supprime les clés vides
    - nettoie dict ET list
    - reporte les anomalies
    """

    anomalies = []

    def clean(value, path="root"):
        # Cas dictionnaire
        if isinstance(value, dict):
            cleaned = {}
            for k, v in value.items():
                current_path = f"{path}.{k}"

                # Clé vide
                if not k or k.strip() == "":
                    anomalies.append({
                        "collection_id": collection_id,
                        "path": current_path,
                        "error": "empty_key",
                        "value": str(v)
                    })
                    continue

                cleaned_value = clean(v, current_path)
                cleaned[k] = cleaned_value

            return cleaned

        # Cas liste
        elif isinstance(value, list):
            cleaned_list = []
            for idx, item in enumerate(value):
                cleaned_item = clean(item, f"{path}[{idx}]")
                cleaned_list.append(cleaned_item)
            return cleaned_list

        # Valeur simple
        else:
            return value

    cleaned_data = clean(data)

    if anomalies:
        report_dts_sanitization(app, collection_id, anomalies)
    #print('cleaned data ', cleaned_data)
    return cleaned_data

def report_indexation_event(csv_path: str, row: dict, header: list):
    # ensure_csv_file crée le dossier ET écrit l'en-tête si le fichier n'existe
    # pas encore : sans cela, les rapports qui ne sont pas pré-créés au début de
    # la commande index (passage_exceptions, metadata_dts_sanitization) étaient
    # produits sans ligne d'en-tête.
    ensure_csv_file(csv_path, header)

    with open(csv_path, mode="a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=header)
        writer.writerow(row)

def report_passages_indexation(app, resource_id: str, passage_id: str):
    _csv_path = get_indexation_csv_paths(app)["indexed_passages_report"]
    report_indexation_event(
        csv_path=_csv_path,
        header=[
            "timestamp",
            "resource_id",
            "passage_id"
        ],
        row={
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "resource_id": resource_id,
            "passage_id": passage_id
        }
    )

def report_indexation_exception(app, resource_id: str, passage_id: str, error: Exception, context: str):
    _csv_path = get_indexation_csv_paths(app)["document_exceptions"]
    report_indexation_event(
        csv_path=_csv_path,
        header=[
            "timestamp",
            "resource_id",
            "passage_id",
            "error_type",
            "error_message",
            "context"
        ],
        row={
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "resource_id": resource_id,
            "passage_id": passage_id,
            "error_type": type(error).__name__,
            "error_message": str(error),
            "context": context
        }
    )

def report_no_text_passage(app, resource_id: str, passage_id: str, nav: dict):
    _csv_path = get_indexation_csv_paths(app)["document_no_text"]
    report_indexation_event(
        csv_path=_csv_path,
        header=[
            "timestamp",
            "resource_id",
            "passage_id",
            "citeType",
            "level",
            "reason",
            "context"
        ],
        row={
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "resource_id": resource_id,
            "passage_id": passage_id,
            "citeType": nav.get("citeType"),
            "level": nav.get("level"),
            "reason": "NoIndexableText",
            "context": "index_resource_passages"
        }
    )

def report_collection_exception(app, collection_id: str, error: Exception, context: str):
    _csv_path = get_indexation_csv_paths(app)["collection_exceptions"]
    report_indexation_event(
        csv_path=_csv_path,
        header=["timestamp", "collection_id", "error_type", "error_message", "context"],
        row={
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "collection_id": collection_id,
            "error_type": type(error).__name__,
            "error_message": str(error),
            "context": context
        }
    )

def report_passage_indexation_errors(app, resource_id: str, passage_id: str, error: Exception):
    _csv_path = get_indexation_csv_paths(app)["passage_exceptions"]
    report_indexation_event(
        csv_path=_csv_path,
        header=[
            "timestamp",
            "resource_id",
            "passage_id",
            "error_type",
            "error_message",
            "context"
        ],
        row={
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "resource_id": resource_id,
            "passage_id": passage_id,
            "error_type": type(error).__name__,
            "error_message": str(error),
            "context": "passage_indexation"
        }
    )

def report_resource_indexation_errors(app, resource_id: str, error: Exception):
    _csv_path = get_indexation_csv_paths(app)["document_exceptions"]
    report_indexation_event(
        csv_path=_csv_path,
        header=[
            "timestamp",
            "resource_id",
            "error_type",
            "error_message",
            "context"
        ],
        row={
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "resource_id": resource_id,
            "error_type": type(error).__name__,
            "error_message": str(error),
            "context": "document_indexation"
        }
    )


def report_dts_sanitization(app, collection_id: str, anomalies: list[dict]):
    _csv_path = get_indexation_csv_paths(app)["dts_sanitization"]

    header = [
        "timestamp",
        "collection_id",
        "json_path",
        "error_type",
        "value"
    ]

    for anomaly in anomalies:
        report_indexation_event(
            csv_path=_csv_path,
            header=header,
            row={
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "collection_id": collection_id,
                "json_path": anomaly.get("path"),
                "error_type": anomaly.get("error"),
                "value": anomaly.get("value"),
            }
        )

def load_excluded_collections_from_settings(settings_path: str) -> set:
    """
    Parcourt les *.conf.json d'un dossier et extrait excludeCollectionIds.

    Retourne les ids tels que fournis dans les fichiers, sans normalisation:
    ThunderDots compare exactement, un id majuscule ne doit pas être abaissé.
    """
    excluded = set()

    if not settings_path or not os.path.isdir(settings_path):
        return excluded

    for filename in os.listdir(settings_path):
        if not filename.endswith(".conf.json"):
            continue

        filepath = os.path.join(settings_path, filename)

        try:
            with open(filepath, encoding="utf-8") as f:
                data = json.load(f)

            for coll_id in data.get("excludeCollectionIds", []):
                if coll_id:
                    excluded.add(coll_id)

        except Exception as e:
            print(f"⚠️ Impossible de lire {filepath}: {e}")

    return excluded

def extract_passage_text(element, nav_index=None) -> str:
    """
    Extrait le texte d'un élément TEI dans l'ordre naturel de lecture.
    - Exclut uniquement les descendants avec xml:id dans nav_index.
    - Inclut tout texte direct et variantes (<sic>, <corr>, <lem>, <rdg>, etc.).
    """
    if nav_index is None:
        nav_index = {}

    def _recurse(el):
        texts = []

        xmlid = el.get("{http://www.w3.org/XML/1998/namespace}id")
        # ignorer uniquement descendants dans nav_index
        if el != element and xmlid in nav_index:
            return texts

        # texte avant enfants
        if el.text:
            texts.append(el.text)

        # parcourir enfants
        for child in el:
            texts.extend(_recurse(child))
            # texte après enfant (tail)
            if child.tail:
                texts.append(child.tail)

        return texts

    all_texts = _recurse(element)
    # nettoyage : retirer espaces, tabs, newlines inutiles
    cleaned_texts = [t.strip() for t in all_texts if t.strip()]
    return " ".join(cleaned_texts)


def remove_html_tags(text):
    return re.sub(clean_tags, ' ', text)

def normalize_text(text: str) -> str:
    """
    Nettoie le texte TEI :
    - supprime espaces / retours parasites
    - normalise les espaces
    """
    if not text:
        return ""

    # remplace tous les blancs (espaces, \n, \t) par un espace
    text = re.sub(r"\s+", " ", text)

    return text.strip()

def extract_body(text):
    match = re.search(body_tag, text)
    if match:
        return match.group(1)
    return text


def delete_index(app, index_name):
    """Delete an index, raising when Elasticsearch refuses; a missing index is only reported."""
    url = '/'.join([app.config['ELASTICSEARCH_URL'], index_name])
    print(f"Deleting {index_name} index.")
    with httpx.Client(auth=es_basic_auth(), timeout=ES_DELETE_TIMEOUT) as client:
        res = client.delete(url)
    if res.status_code == 404:
        print(f"{index_name} n'existe pas, rien à supprimer.")
        return
    if not str(res.status_code).startswith("20"):
        raise RuntimeError(
            f"❌ {index_name} n'a PAS été supprimé (HTTP {res.status_code}) : {res.text}"
        )


def load_elastic_conf(app, index_name, rebuild=False):
    url = '/'.join([app.config['ELASTICSEARCH_URL'], index_name])
    res = None
    try:
        if rebuild:
            delete_index(app, index_name)
        with resources.files("dots_es").joinpath("elasticsearch", "_global.conf.json").open('r') as _global:
            global_settings = json.load(_global)

            with resources.files("dots_es").joinpath("elasticsearch", f"{index_name}.conf.json").open('r') as f:
                payload = json.load(f)
                payload["settings"] = global_settings
                print("UPDATE INDEX CONFIGURATION:", index_name)
                with httpx.Client(auth=es_basic_auth()) as client:
                    res = client.put(url, json=payload)
                    if not str(res.status_code).startswith("20"):
                        try:
                            error_type = res.json().get("error", {}).get("type", "")
                        except Exception:
                            error_type = ""

                        if error_type == "resource_already_exists_exception":
                            raise RuntimeError(
                                f"❌ La configuration de {index_name} n'a PAS été appliquée : "
                                f"l'index existe déjà. "
                                f"Relancer avec --rebuild pour le supprimer puis le recréer "
                                f"(⚠️ toutes les données de {index_name} seront perdues et à réindexer)."
                            )

                        raise RuntimeError(
                            f"❌ La configuration de {index_name} n'a PAS été appliquée "
                            f"(HTTP {res.status_code}) : {res.text}"
                        )

    except FileNotFoundError as e:
        print(str(e))
        print("conf not found", flush=True, end=" ")
    except Exception as e:
        # Les RuntimeError levées ci-dessus portent déjà le corps de la réponse
        if res is not None and not isinstance(e, RuntimeError):
            print(res.text, flush=True, end=" ")
        print(str(e), flush=True, end=" ")
        raise e

def update_conf_internal(cli_ctx: CLIContext, indexes=None, rebuild=False):
    app = cli_ctx.app
    if indexes is None:
        indexes = app.all_indexes
    if isinstance(indexes, list):
        indexes = ",".join(indexes)
    elif not isinstance(indexes, str):
        indexes = str(indexes)

    for name in indexes.split(','):
        name = name.strip()
        if name:
            load_elastic_conf(app, name, rebuild=rebuild)

def split_collection_ids(collections) -> list:
    """Collection ids of the --collections option, blanks dropped."""
    return [cid.strip() for cid in (collections or "").split(",") if cid.strip()]


def collections_purge_query(collection_ids: list) -> dict:
    """
    Every document of the given collections, at any depth: collection_facets
    lists each ancestor as `id###label`, the prefix the search API filters on.
    A resource id passed to --collections matches through resource_id.
    """
    return {
        "bool": {
            "should": [
                *({"prefix": {"collection_facets": f"{cid}###"}} for cid in collection_ids),
                {"terms": {"resource_id": collection_ids}},
            ],
            "minimum_should_match": 1,
        }
    }


def purge_collections(app, es, collection_ids: list):
    """
    Delete the documents of the collections about to be reindexed: indexing only
    adds or overwrites, so resources removed or renamed in DTS would stay searchable.
    """
    query = collections_purge_query(collection_ids)

    for index_name in (app.config["FRAGMENT_INDEX"], app.config["RESOURCE_INDEX"]):
        if not es.indices.exists(index=index_name):
            continue
        res = es.options(request_timeout=ES_DELETE_TIMEOUT).delete_by_query(
            index=index_name,
            query=query,
            conflicts="proceed",
            refresh=True,
        )
        print(f"🧹 {index_name} : {res.get('deleted', 0)} documents de {', '.join(collection_ids)} supprimés avant réindexation")
        if res.get("failures"):
            raise RuntimeError(f"❌ Purge de {index_name} incomplète : {res['failures'][:3]}")


def new_indexation_counts() -> dict:
    """Documents indexed and refused by Elasticsearch, and why, for one run."""
    return {
        "passages": {"indexed": 0, "failed": 0},
        "resources": {"indexed": 0, "failed": 0},
        "reasons": {},
    }


def error_reason(error) -> str:
    """
    Short and stable cause of a refusal, so that identical refusals add up:
    a bulk item error (dict), an Elasticsearch ApiError (its body) or any exception.
    """
    if isinstance(error, dict):
        detail = error
    else:
        body = getattr(error, "body", None)
        detail = body.get("error") if isinstance(body, dict) else None

    if isinstance(detail, dict):
        reason = f"{detail.get('type', 'error')}: {detail.get('reason', '')}"
    else:
        reason = f"{type(error).__name__}: {error}"

    # "[1:59] mapping set to strict…": the position differs from one document to the next
    reason = re.sub(r"\[\d+:\d+\]\s*", "", reason).strip()
    return reason[:200]


def record_failure(counts: dict, kind: str, reason: str):
    counts[kind]["failed"] += 1
    counts["reasons"][reason] = counts["reasons"].get(reason, 0) + 1


def has_failures(counts: dict) -> bool:
    return counts["passages"]["failed"] > 0 or counts["resources"]["failed"] > 0


def format_indexation_summary(counts: dict, durations: dict, reports: list, purged_collections: list) -> str:
    """
    End-of-run summary: what was indexed and refused, why, where the details
    are, and a verdict that cannot be mistaken for a success.
    """
    passages, resources = counts["passages"], counts["resources"]
    lines = [
        "",
        "=" * 60,
        "📊  Résumé de l’indexation",
        "=" * 60,
        f"📄  Passages indexés                  : {passages['indexed']} / {passages['indexed'] + passages['failed']}",
        f"📁  Ressources indexées               : {resources['indexed']} / {resources['indexed'] + resources['failed']}",
    ]

    if has_failures(counts):
        lines += [
            f"❌  Passages refusés                  : {passages['failed']}",
            f"❌  Ressources refusées               : {resources['failed']}",
            "────────────────────────",
            "Causes des refus :",
        ]
        top = sorted(counts["reasons"].items(), key=lambda item: -item[1])[:3]
        lines += [f"   {count} × {reason}" for reason, count in top]

        unmapped = sorted({
            field
            for reason in counts["reasons"]
            if "strict_dynamic_mapping_exception" in reason
            for field in re.findall(r"dynamic introduction of \[([^\]]+)\]", reason)
        })
        if unmapped:
            lines.append(
                f"💡  Champ(s) absent(s) du mapping de l’index : {', '.join(unmapped)}. "
                "S’il figure dans dots_es/elasticsearch/<index>.conf.json, lancer "
                "`dots-es-cli --config=<env> update-conf --rebuild` puis réindexer ; "
                "sinon, l’ajouter d’abord à cette conf."
            )

        existing = [path for path in reports if os.path.exists(path)]
        if existing:
            lines.append("Détail : " + ", ".join(existing))

    lines += [
        "────────────────────────",
        f"⏱️  Durée indexation documents        : {format_duration(durations['documents'])}",
        f"⏱️  Durée indexation fragments        : {format_duration(durations['fragments'])}",
        f"⏱️  Durée totale d'indexation         : {format_duration(durations['total'])}",
        "=" * 60,
    ]

    indexed = passages["indexed"] + resources["indexed"]
    failed = passages["failed"] + resources["failed"]

    if failed == 0:
        lines.append("✅  Indexation réussie")
    elif indexed == 0:
        lines.append("❌  ÉCHEC : aucun document indexé")
    else:
        lines.append(f"⚠️  INDEXATION PARTIELLE : {failed} documents refusés")

    if failed and purged_collections:
        lines.append(
            f"⚠️  {', '.join(purged_collections)} purgée(s) avant réindexation : "
            "les documents refusés n’y sont plus cherchables."
        )

    lines.append("=" * 60)
    return "\n".join(lines)


def warn_on_mapping_drift(app, es, index_name):
    """
    Signale qu'un index existant ne porte pas le mapping de son fichier de conf.

    Un index créé implicitement par un premier es.index() hérite du mapping
    dynamique par défaut : chaque nouvelle clé d'objet (ex. fragment_metadata.<key>)
    devient un champ, et l'index finit par heurter index.mapping.total_fields.limit (1000).
    """
    try:
        conf = resources.files("dots_es").joinpath(
            "elasticsearch", f"{index_name}.conf.json"
        )
        with conf.open('r') as f:
            expected = json.load(f).get("mappings", {}).get("dynamic")
    except FileNotFoundError:
        return

    if expected is None:
        return

    try:
        live = es.indices.get_mapping(index=index_name)[index_name]["mappings"].get("dynamic")
    except Exception as e:
        print(f"⚠️ Impossible de lire le mapping de {index_name}: {e}")
        return

    if live != expected:
        print(
            f"⚠️ Index {index_name} : mapping 'dynamic={live or 'true (défaut ES)'}' en base alors que "
            f"dots_es/elasticsearch/{index_name}.conf.json attend 'dynamic={expected}'. "
            f"La conf n'a jamais été appliquée à cet index."
            f"`update-conf --indexes {index_name} --rebuild` (⚠️ réindexation nécessaire)."
        )

def normalize_extension_key(key: str) -> str:
    """
    Normalize DTS extension keys for Elasticsearch:
    - replace ':' by '_'
    """
    return key.replace(":", "_")

def normalize_metadata_value(value):
    """
    Normalise une valeur DTS (dc / extensions) pour ES :
    - dict → @id / label
    - list → liste de valeurs normalisées
    - scalar → string
    """
    if value is None:
        return ""

    if isinstance(value, dict):
        return (
            value.get("@id")
            or value.get("id")
            or value.get("label")
            or str(value)
        )

    if isinstance(value, list):
        values = []
        for v in value:
            nv = normalize_metadata_value(v)
            if nv is not None:
                values.append(nv)
        return values or [""]

    # int, float, str, bool…
    return str(value)

def build_ancestor_cache(nav_index: dict) -> dict:
    cache = {}

    def compute(pid):
        if pid in cache:
            return cache[pid]

        node = nav_index.get(pid)
        if not node or not node.get("parent"):
            cache[pid] = []
            return []

        parent_id = node["parent"]
        parent = nav_index.get(parent_id)

        if not parent:
            cache[pid] = []
            return []

        ancestors = compute(parent_id) + [{
            "id": parent["id"],
            "level": parent.get("level"),
            "citeType": parent.get("citeType"),
            "title": parent.get("title")
        }]

        cache[pid] = ancestors
        return ancestors

    for pid in nav_index:
        compute(pid)

    return cache

def get_ancestors(passage_id: str, nav_index: dict) -> list:
    ancestors = []
    current = nav_index.get(passage_id)

    while current and current.get("parent"):
        parent_id = current["parent"]
        parent = nav_index.get(parent_id)
        if not parent:
            break
        ancestors.insert(0, {
            "id": parent["id"],
            "level": parent.get("level"),
            "citeType": parent.get("citeType"),
            "title": parent.get("title")
        })
        current = parent

    return ancestors

def build_ancestor_cache_from_fragments(fragments: list[dict]) -> dict:
    cache = {}

    fragment_by_id = {
        f.get("id"): f
        for f in fragments
        if f.get("id")
    }

    def compute(pid):
        if pid in cache:
            return cache[pid]

        node = fragment_by_id.get(pid)
        if not node:
            cache[pid] = []
            return []

        parent_id = node.get("parent")
        if not parent_id:
            cache[pid] = []
            return []

        parent = fragment_by_id.get(parent_id)
        if not parent:
            cache[pid] = []
            return []

        ancestors = compute(parent_id) + [{
            "id": parent.get("id"),
            "level": parent.get("level"),
            "citeType": parent.get("citeType"),
            "title": parent.get("head") or parent.get("title")
        }]

        cache[pid] = ancestors
        return ancestors

    for pid in fragment_by_id:
        compute(pid)

    return cache

async def build_navigation_index(app, dts_url: str, resource_id: str, client: httpx.AsyncClient = None) -> dict[Any, Any] | None:
    data = None
    own_client = False
    if client is None:
        client = httpx.AsyncClient()
        own_client = True

    for attempt in range(3):
        try:
            response = await client.get(
                f"{dts_url}/navigation",
                params={"resource": resource_id, "down": -1}
            )
            response.raise_for_status()
            data = response.json()
            #print('build_navigation_index' , dts_url, resource_id, response)
            break

        except httpx.HTTPStatusError as e:
            if attempt == 2:
                # log proprement l'erreur HTTP
                report_indexation_event(
                    csv_path=get_indexation_csv_paths(app)["document_exceptions"],
                    header=[
                        "timestamp",
                        "resource_id",
                        "passage_id",
                        "error_type",
                        "error_message",
                        "context"
                    ],
                    row={
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "resource_id": resource_id,
                        "passage_id": '',
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                        "context": "dts_navigation"
                    }
                )
                return None  # skip
            await asyncio.sleep(0.5)

        except Exception as e:
            # log toute autre erreur réseau / JSON
            report_indexation_event(
                csv_path=get_indexation_csv_paths(app)["document_exceptions"],
                header=[
                    "timestamp",
                    "resource_id",
                    "passage_id",
                    "error_type",
                    "error_message",
                    "context"
                ],
                row={
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "resource_id": resource_id,
                    "passage_id": '',
                    "error_type": type(e).__name__,
                    "error_message": str(e),
                    "context": "dts_navigation_unexpected"
                }
            )
            return None

    if own_client:
        await client.aclose()

    if data is None:
        return None

    nav = {}
    for item in data.get("member", []):
        # attention utilisez 'identifier' au lieu de 'id'
        passage_id = item.get("identifier")
        if not passage_id:
            continue  # ignore les items sans identifiant

        nav[passage_id] = {
            "id": passage_id,
            "citeType": item.get("citeType", None),
            "level": item.get("level", None),
            "title": item.get("dublinCore", {}).get("title", None),
            "parent": item.get("parent", None)
        }
    #print('build_navigation_index result : ', nav)
    return nav


def extract_resource_metadata(resource_meta_response: dict) -> dict:
    """
    Extrait les métadonnées DTS d'une Resource depuis /collection?id=RESOURCE_ID
    """
    metadata = {}

    # ─────────────────────────────
    # Standard DTS fields
    # ─────────────────────────────

    if "description" in resource_meta_response:
        metadata["description"] = resource_meta_response.get("description")

    if "@id" in resource_meta_response:
        metadata["id"] = resource_meta_response.get("@id")

    # ─────────────────────────────
    # Dublin Core (flat structure)
    # ─────────────────────────────

    dc = resource_meta_response.get("dublincore", {})
    if isinstance(dc, dict):
        for key, value in dc.items():
            if value is None:
                continue
            metadata[key] = value

    # ─────────────────────────────
    # Extensions DTS (normalised)
    # ─────────────────────────────

    ext = resource_meta_response.get("extensions", {})
    if isinstance(ext, dict):
        normalized_extensions = {}
        for key, value in ext.items():
            if value is None:
                continue
            normalized_key = normalize_extension_key(key)
            normalized_extensions[normalized_key] = value

        if normalized_extensions:
            metadata["extensions"] = normalized_extensions

    return metadata


def allowed_metadata_paths():
    """
    Retourne les chemins DTS autorisés dans resource_metadata.

    Les chemins viennent exclusivement du contrat SearchField.
    """

    return {
        field.path
        for field in SEARCH_FIELDS
        if field.index
    }

def filter_resource_metadata(
    resource_metadata: dict
) -> dict:
    """
    Filtre resource_metadata selon SearchField.

    Une métadonnée DTS absente de SEARCH_FIELDS
    est supprimée.

    Exemple :

    conservé :
        dublincore.creator

    supprimé :
        extensions.creditText
        extensions.@context
    """

    allowed = allowed_metadata_paths()

    filtered = {}

    for field_path in allowed:

        value = get_value(
            resource_metadata,
            SearchField(
                path=field_path
            )
        )

        if value is None:
            continue

        target = filtered

        parts = field_path.split(".")

        for part in parts[:-1]:
            target = target.setdefault(
                part,
                {}
            )

        target[parts[-1]] = value

    return filtered


@lru_cache(maxsize=1)
def allowed_dublincore_keys() -> frozenset:
    """
    Clés Dublin Core autorisées par SEARCH_FIELDS (sans le préfixe "dublincore.").
    """
    return frozenset(
        field.path.removeprefix("dublincore.")
        for field in SEARCH_FIELDS
        if field.family == SearchFieldFamily.DCT
        and field.path.startswith("dublincore.")
    )


@lru_cache(maxsize=1)
def allowed_extension_keys() -> frozenset:
    """
    Clés d'extensions autorisées par SEARCH_FIELDS (sans le préfixe "extensions.").

    Seule la famille SCHEMA est retenue : "@context" et les champs DOTS
    n'atteignent jamais l'index.
    """
    return frozenset(
        field.path.removeprefix("extensions.")
        for field in SEARCH_FIELDS
        if field.family == SearchFieldFamily.SCHEMA
        and field.path.startswith("extensions.")
    )


def filter_metadata_block(block, allowed_keys) -> dict:
    """
    Garde les clés autorisées d'un bloc de métadonnées DTS
    (dublincore / extensions) et normalise leurs valeurs pour ES.
    """
    filtered = {}

    if not isinstance(block, dict):
        return filtered

    for key, value in block.items():

        if key not in allowed_keys:
            continue

        normalized = normalize_metadata_value(value)

        if normalized is None:
            continue

        filtered[key] = normalized

    return filtered


def extract_fragment_metadata(fragment: dict) -> dict:
    """
    Métadonnées propres d'un fragment ThunderDots (>= 0.1.7).

    ThunderDots les place sous fragment["metadata"] : dublincore et extensions
    viennent du membre de navigation DTS, tei des dates trouvées par
    temporal_xpath. dublincore et extensions suivent le même contrat
    SEARCH_FIELDS que les ressources ; le bloc tei n'existe que si
    FRAGMENT_TEMPORAL_XPATH est configuré.
    """
    source_metadata = fragment.get("metadata") or {}

    fragment_metadata = {
        "dublincore": filter_metadata_block(
            source_metadata.get("dublincore"),
            allowed_dublincore_keys()
        ),
        "extensions": filter_metadata_block(
            source_metadata.get("extensions"),
            allowed_extension_keys()
        ),
    }

    tei = source_metadata.get("tei")

    if isinstance(tei, dict) and tei:
        fragment_metadata["tei"] = {
            key: normalize_metadata_value(value)
            for key, value in tei.items()
        }

    return fragment_metadata


# Width of each corpus_order segment: fixed, so that the strings sort like the corpus
CORPUS_ORDER_WIDTH = 6


def corpus_order_segment(position: int) -> str:
    return str(position).zfill(CORPUS_ORDER_WIDTH)


def extract_metadata(
    response,
    parent_id=None,
    parent_path=None,
    parent_path_ids=None,
    parent_corpus_order=None,
    position=1
):
    """
    Extrait les métadonnées d'une ressource DTS.

    Le résultat est le bloc resource_metadata.
    Il contient uniquement les métadonnées sources autorisées
    par SEARCH_FIELDS.
    """

    obj_id = response.get("@id") or response.get("id")

    title = response.get("title") or obj_id

    path = (
        title
        if not parent_path
        else f"{parent_path} > {title}"
    )

    path_ids = (
        [obj_id]
        if not parent_path_ids
        else parent_path_ids + [obj_id]
    )


    metadata = {
        "id": obj_id,
        "type": response.get("@type"),

        "title": title,
        "description": response.get("description"),

        "parent_id": parent_id,

        "path": path,
        "path_ids": path_ids,
        # Position of each ancestor in its parent, then of this object: the corpus order
        "corpus_order": "/".join(filter(None, [parent_corpus_order, corpus_order_segment(position)])),
        "level": len(path_ids) - 1,

        "dtsVersion": response.get("dtsVersion"),
        "totalItems": response.get("totalItems"),
        "totalChildren": response.get("totalChildren"),
        "totalParents": response.get("totalParents"),

        "download": response.get("download"),
    }


    # ==========================================================
    # Dublin Core / schema extensions, filtered by SEARCH_FIELDS
    # ==========================================================

    source_metadata = response.get("metadata", {})

    metadata["dublincore"] = filter_metadata_block(
        source_metadata.get("dublincore"),
        allowed_dublincore_keys()
    )

    metadata["extensions"] = filter_metadata_block(
        source_metadata.get("extensions"),
        allowed_extension_keys()
    )


    # ==========================================================
    # Members
    # ==========================================================

    members = {}

    raw_members = response.get("member", [])

    if isinstance(raw_members, list):

        for member in raw_members:

            if not isinstance(member, dict):
                continue

            member_id = (
                member.get("@id")
                or member.get("id")
            )

            member_title = (
                member.get("title")
                or member_id
            )

            if member_id:
                members[member_id] = member_title


    metadata["members"] = members


    # ==========================================================
    # Fragments
    # ==========================================================

    metadata["fragments"] = response.get(
        "fragments",
        []
    )


    return metadata

#10juillet def extract_metadata(response, parent_id=None, parent_path=None, parent_path_ids=None):
#     obj_id = response.get("@id") or response.get("id")
#     title = response.get("title") or obj_id
#     #print('extract metadata \n')
#     #pprint.pprint(response)
#     path = title if not parent_path else f"{parent_path} > {title}"
#     path_ids = [obj_id] if not parent_path_ids else parent_path_ids + [obj_id]
#
#     metadata = {
#         "id": obj_id,
#         "type": response.get("@type"),
#         "title": title,
#         "description": response.get("description"),
#
#         "parent_id": parent_id,
#         "path": path,
#         "path_ids": path_ids,
#         "level": len(path_ids) - 1,
#
#         "dtsVersion": response.get("dtsVersion"),
#         "totalItems": response.get("totalItems"),
#         "totalChildren": response.get("totalChildren"),
#         "totalParents": response.get("totalParents"),
#
#         "download": response.get("download")
#     }
#
#     # Add Dublin Core:
#     dublincore = {}
#     dc = response.get("metadata", {}).get("dublincore", {})
#
#     if isinstance(dc, dict):
#         for key, value in dc.items():
#             normalized = normalize_metadata_value(value)
#             if normalized is None:
#                 continue
#             dublincore[key] = normalized
#
#     metadata["dublincore"] = dublincore
#
#     # Add extensions:
#     extensions = {}
#
#     ext = response.get("metadata", {}).get("extensions", {})
#     if isinstance(ext, dict):
#         for key, value in ext.items():
#             normalized = normalize_metadata_value(value)
#             if normalized is None:
#                 continue
#             extensions[key] = normalized
#
#     metadata["extensions"] = extensions
#
#     # Add members:
#     members = {}
#     mbers = response.get("member", [])
#     if isinstance(mbers, dict):
#         for key, value in dc.items():
#             if value is None:
#                 continue
#
#             # transform to a string if this is a dict or a list
#             if isinstance(value, dict):
#                 # for example, only use label/id if they exist
#                 value = value.get("label") or value.get("@id") or str(value)
#             elif isinstance(value, list):
#                 normalized = []
#                 for v in value:
#                     if isinstance(v, dict):
#                         normalized.append(
#                             v.get("label") or v.get("@id") or str(v)
#                         )
#                     else:
#                         normalized.append(str(v))
#                 value = ", ".join(normalized)
#             elif not isinstance(value, str):
#                 value = str(value)
#             members[key] = value
#     metadata["members"] = members
#     metadata["fragments"] = response.get("fragments", [])
#
#     return metadata

def sanitize_resource_metadata(
    resource_metadata: dict
):
    """
    Supprime uniquement les données lourdes
    non destinées au document ES.
    """

    cleaned = dict(resource_metadata)

    cleaned.pop(
        "fragments",
        None
    )

    cleaned.pop(
        "members",
        None
    )

    # Labels of the path are kept in collection_facets; corpus_order is on the document itself
    cleaned.pop("path", None)
    cleaned.pop("corpus_order", None)

    return cleaned

#10juillet def sanitize_resource_metadata(resource_metadata: dict) -> dict:
#     """
#     Return a clean copy of resource_metadata without heavy/internal fields.
#     """
#     cleaned = dict(resource_metadata)
#     cleaned.pop("fragments", None)  # 👈 suppression clé
#     return cleaned

def build_collection_facets(collection_metadata):
    path_ids = collection_metadata.get("path_ids") or []
    path = collection_metadata.get("path") or ""

    labels = [p.strip() for p in path.split(" > ") if p.strip()]

    return [
        f"{cid}###{label}"
        for cid, label in zip(path_ids, labels)
    ]


def collect_resource_collection_scopes(out_dir: str) -> dict:
    """
    Union, per resource, of the collections it belongs to: a DTS resource may
    have several parents, and the crawl writes one JSONL line per branch.
    """
    scopes = {}

    for name in sorted(os.listdir(out_dir)):
        if not name.endswith("_documents.jsonl"):
            continue

        with open(os.path.join(out_dir, name), "r", encoding="utf-8") as f:
            for line in f:
                try:
                    doc = json.loads(line)
                except json.JSONDecodeError:
                    continue

                resource_id = doc.get("resource_id")
                if not resource_id:
                    continue

                scope = scopes.setdefault(
                    resource_id,
                    {"collections": [], "collection_facets": []}
                )

                known = {
                    coll.get("collection_id")
                    for coll in scope["collections"]
                }
                for coll in doc.get("collections") or []:
                    if coll.get("collection_id") not in known:
                        scope["collections"].append(coll)
                        known.add(coll.get("collection_id"))

                for facet in doc.get("collection_facets") or []:
                    if facet not in scope["collection_facets"]:
                        scope["collection_facets"].append(facet)

    return scopes


# Bounds of one bulk request, well under Elasticsearch http.max_content_length (100 MB)
BULK_MAX_DOCS = 1000
BULK_MAX_BYTES = 20_000_000


def bulk_chunks(lines, max_docs: int = BULK_MAX_DOCS, max_bytes: int = BULK_MAX_BYTES):
    """
    Group JSONL lines into chunks small enough for one bulk request each.
    """
    chunk, size = [], 0

    for line in lines:
        if chunk and (len(chunk) >= max_docs or size + len(line) > max_bytes):
            yield chunk
            chunk, size = [], 0

        chunk.append(line)
        size += len(line)

    if chunk:
        yield chunk


def apply_collection_scope(doc: dict, scopes: dict) -> dict:
    """
    Replace the single-branch collections of a document by their union.
    Passages inherit the scope of their resource, so one table serves both.
    """
    scope = scopes.get(doc.get("resource_id"))
    if not scope:
        return doc

    # Passages only carry the facet keys, the collections live on the resource
    if "collections" in doc:
        doc["collections"] = scope["collections"]
    doc["collection_facets"] = scope["collection_facets"]

    return doc


# Fragment ThunderDots returns for a resource without navigation: the whole text
WHOLE_DOCUMENT_ID = "__DOCUMENT__"


def whole_document_fields(resource_metadata: dict, resource_temporal: dict) -> dict:
    """
    Level, type, title, metadata and dates of a whole-document fragment, taken from its resource.
    """
    return {
        "citeType": "text",
        "level": 1,
        "title": resource_metadata.get("title"),
        "fragment_metadata": extract_fragment_metadata({"metadata": {
            "dublincore": resource_metadata.get("dublincore"),
            "extensions": resource_metadata.get("extensions"),
        }}),
        "fragment_temporal": resource_temporal,
    }


async def index_resource_passages_async(
    app,
    resource_id: str,
    collections: list,
    resource_metadata: dict,
    client: httpx.AsyncClient = None
):
    """
    Index passages of a DTS resource using pre-normalized fragments only.
    No TEI parsing, no navigation index: everything comes from resource_metadata["fragments"].
    """

    collection_metadata = collections[0]
    collection_id = collection_metadata["id"]

    print("index_resource_passages (fragments mode)", resource_id)
    print("index used for resource indexation", app.config["RESOURCE_INDEX"])

    fragments = resource_metadata.get("fragments") or []

    #10juillet temporal = getattr(app, "thunderdots_temporal", {}).get(resource_id, {})

    resource_temporal = getattr(app, "thunderdots_temporal", {}).get(resource_id, {})
    temporal = build_filtered_temporal_metadata(resource_temporal)

    async_client_provided = client is not None
    client = client or httpx.AsyncClient()

    passages = []

    # ---------------------------------------------------------------------
    # Ancestor cache (NEW LOGIC)
    # ---------------------------------------------------------------------
    ancestor_cache = build_ancestor_cache_from_fragments(fragments)

    # ---------------------------------------------------------------------
    # FALLBACK: no fragments → single fulltext passage
    # ---------------------------------------------------------------------
    if not fragments:
        try:
            document_passage = {
                "resource_id": resource_id,
                "passage_id": "__fulltext__",
                "type": "fragment",
                "citeType": "text",
                "level": 1,
                "content": normalize_text(
                    resource_metadata.get("metadata", {}).get("text", "")
                ),
                "path_ids": resource_metadata.get("path_ids"),
                "corpus_order": f"{resource_metadata.get('corpus_order')}/{corpus_order_segment(1)}",
                "ancestors": [],
                # Resource metadata, dates and collections live in RESOURCE_INDEX only
                "collection_facets": build_collection_facets(collection_metadata)
            }

            passages.append(document_passage)
            app.index_stats["passages"] += 1

            report_passages_indexation(app, resource_id, "__fulltext__")

        except Exception as e:
            report_indexation_exception(
                app=app,
                resource_id=resource_id,
                passage_id="__fulltext__",
                error=e,
                context="index_resource_passages_fallback_no_fragments"
            )

    # ---------------------------------------------------------------------
    # MAIN LOOP: fragments → passages
    # ---------------------------------------------------------------------
    for rank, fragment in enumerate(fragments, start=1):
        try:
            passage_id = fragment.get("id")
            if not passage_id:
                continue

            text = normalize_text(fragment.get("content") or fragment.get("head") or "")
            if not text:
                report_no_text_passage(
                    app=app,
                    resource_id=resource_id,
                    passage_id=passage_id,
                    nav=fragment
                )
                continue

            ancestors = ancestor_cache.get(passage_id, [])

            document_passage = {
                "resource_id": resource_id,
                "passage_id": passage_id,
                "type": "fragment",
                "citeType": fragment.get("citeType"),
                "level": fragment.get("level"),
                "title": fragment.get("head"),
                "content": text,
                "fragment_metadata": extract_fragment_metadata(fragment),
                # Dates of the fragment itself; the resource's stay on the
                # resource document. ThunderDots never copies one into the other.
                "fragment_temporal": build_filtered_temporal_metadata(
                    fragment.get("temporal") or {}
                ),
                "path_ids": resource_metadata.get("path_ids"),
                # Rank of the fragment in the ThunderDots list, which follows the navigation
                "corpus_order": f"{resource_metadata.get('corpus_order')}/{corpus_order_segment(rank)}",
                "ancestors": ancestors,
                # Resource metadata, dates and collections live in RESOURCE_INDEX only
                "collection_facets": build_collection_facets(collection_metadata)
            }

            # A resource without fragments is searchable at level 1 like any other text
            if passage_id == WHOLE_DOCUMENT_ID:
                document_passage.update(whole_document_fields(resource_metadata, temporal))

            passages.append(document_passage)
            app.index_stats["passages"] += 1

            report_passages_indexation(app, resource_id, passage_id)

        except Exception as e:
            report_indexation_exception(
                app=app,
                resource_id=resource_id,
                passage_id=fragment.get("id"),
                error=e,
                context="index_resource_passages_fragment_loop"
            )

    # ---------------------------------------------------------------------
    # WRITE PASSAGES JSONL
    # ---------------------------------------------------------------------
    if passages:
        collection_passages_jsonl_path = f"out/{collection_id}_passages.jsonl"
        with open(collection_passages_jsonl_path, "a", encoding="utf-8") as f:
            for passage in passages:
                f.write(json.dumps(passage, ensure_ascii=False) + "\n")

    # ---------------------------------------------------------------------
    # RESOURCE DOCUMENT JSONL
    # ---------------------------------------------------------------------
    document = {
        "resource_id": resource_id,
        "type": "Resource",
        "corpus_order": resource_metadata.get("corpus_order"),
        "resource_metadata": sanitize_resource_metadata(
                    resource_metadata
                ),
                #10juillet "resource_metadata": sanitize_resource_metadata(resource_metadata),
        "temporal": temporal,
        "collections": [{
            "collection_id": collection_metadata["id"],
        }],
        "collection_facets": build_collection_facets(collection_metadata),
    }

    collection_documents_jsonl_path = f"out/{collection_id}_documents.jsonl"
    with open(collection_documents_jsonl_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(document, ensure_ascii=False) + "\n")

    app.index_stats["resources"] += 1
    print(f"Document de la ressource écrit dans {collection_documents_jsonl_path}")

    if not async_client_provided:
        await client.aclose()

# async def index_resource_passages_async(
#     app,
#     resource_id: str,
#     collections: list,
#     resource_metadata: dict,
#     client: httpx.AsyncClient = None
# ):
#     """
#     Index passages of a DTS resource asynchronously using httpx.AsyncClient.
#     All original logic and comments are preserved.
#     """
#     collection_metadata = collections[0]
#
#     collection_id = collection_metadata["id"]
#     dts_url = app.config["DTS_URL"]
#     print('index_resource_passages', resource_id)
#     print('index used for resource indexation', app.config["FRAGMENT_INDEX"])
#
#     # Async fetch navigation index
#     nav_index = await build_navigation_index(app, dts_url, resource_id, client=client)
#
#     if nav_index is None:
#         return  # there was an error getting the navigation : we skip the document and go to the next one
#
#     ancestor_cache = build_ancestor_cache(nav_index)
#
#
#     async_client_provided = client is not None
#     client = client or httpx.AsyncClient()  # Shared async client for connection pooling
#
#     # Fetch TEI document asynchronously
#     try:
#         xml_response = await client.get(
#             f"{dts_url}/document",
#             params={"resource": resource_id}
#         )
#         xml_response.raise_for_status()
#     except Exception as e:
#         report_indexation_exception(
#             app=app,
#             resource_id=resource_id,
#             passage_id="__fulltext__",
#             error=e,
#             context="index_resource_passages_document_fetch"
#         )
#         if not async_client_provided:
#             await client.aclose()
#         return
#
#     parser = etree.XMLParser(collect_ids=False)
#     start = time.perf_counter()
#     root = etree.XML(xml_response.content, parser)  # type: ignore
#     XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
#
#     wanted_ids = set(nav_index.keys())
#
#     xmlid_index = {}
#
#     for elem in root.iter():
#         xml_id = elem.get(XML_ID)
#
#         if xml_id in wanted_ids:
#             xmlid_index[xml_id] = elem
#
#             if len(xmlid_index) == len(wanted_ids):
#                 break
#     print("XML parse took", time.perf_counter() - start)
#     # Initialise list to store passages to add to JSONL file
#     passages = []
#     document = None
#
#     # FALLBACK : no DTS fragments for the resource → index all <text>
#     if not nav_index:
#         try:
#             text_nodes = root.xpath("//tei:text", namespaces=XML_NS)
#             if not text_nodes:
#                 raise ValueError("No <tei:text> found in TEI document")
#
#             full_text = normalize_text(
#                 extract_passage_text(text_nodes[0], nav_index={})
#             )
#
#             if not full_text:
#                 raise ValueError("Empty fulltext extracted")
#
#             document_passage = {
#                 "resource_id": resource_id,
#                 "passage_id": "__fulltext__",
#                 "citeType": "text",
#                 "level": 1,
#                 "content": full_text,
#                 "path": resource_metadata["path"],
#                 "path_ids": resource_metadata["path_ids"],
#                 "ancestors": [],
#                 "collections": [{
#                     "collection_id": collection_metadata["id"],
#                     "collection_title": collection_metadata["title"],
#                     "path": collection_metadata["path"],
#                     "path_ids": collection_metadata["path_ids"],
#                     "level": collection_metadata["level"],
#                     "dublincore": collection_metadata.get("dublincore", {}),
#                 }],
#                 "collection_facets": [
#                     f'{collection_metadata["id"]}###{collection_metadata["title"]}'
#                 ],
#                 "resource_metadata": resource_metadata
#             }
#
#             passages.append(document_passage)
#
#             # Passages counter
#             app.index_stats["passages"] += 1
#
#             report_passages_indexation(app, resource_id, '__fulltext__')
#
#         except Exception as e:
#             report_indexation_exception(
#                 app=app,
#                 resource_id=resource_id,
#                 passage_id="__fulltext__",
#                 error=e,
#                 context="index_resource_passages_fulltext_fallback"
#             )
#
#         # Skip main loop if no navigation index
#         nav_index = {}
#
#     # Verifying if nav_index actually exist in TEI
#     for passage_id in nav_index:
#         try:
#             el = xmlid_index.get(passage_id)
#
#             if el is None:
#                 raise IndexError("xml:id not found in TEI document")
#
#         except Exception as e:
#             report_indexation_exception(
#                 app=app,
#                 resource_id=resource_id,
#                 passage_id=passage_id,
#                 error=e,
#                 context="index_resource_passages"
#             )
#             print(
#                 f"⚠️ Passage {passage_id} absent du TEI "
#                 f"(resource {resource_id}) → loggé"
#             )
#             continue
#
#         if not isinstance(el, etree._Element):
#             print("⚠️ Skipping non-element", el)
#             continue
#
#         text = normalize_text(extract_passage_text(el, nav_index=nav_index))
#
#         if not text:
#             report_no_text_passage(
#                 app=app,
#                 resource_id=resource_id,
#                 passage_id=passage_id,
#                 nav=nav_index.get(passage_id, {})
#             )
#             continue
#
#         nav = nav_index.get(passage_id, {})
#
#         ancestors = ancestor_cache.get(passage_id, [])
#
#         document_passage = {
#             "resource_id": resource_id,
#             "passage_id": passage_id,
#             "citeType": nav.get("citeType"),
#             "level": nav.get("level"),
#             "title": nav.get("title"),
#             "content": text,
#             "path": resource_metadata["path"],
#             "path_ids": resource_metadata["path_ids"],
#             "ancestors": ancestors,
#             "collections": [{
#                 "collection_id": collection_metadata["id"],
#                 "collection_title": collection_metadata["title"],
#                 "path": collection_metadata["path"],
#                 "path_ids": collection_metadata["path_ids"],
#                 "level": collection_metadata["level"],
#                 "dublincore": collection_metadata.get("dublincore", {}),
#             }],
#             "collection_facets": [
#                 f'{collection_metadata["id"]}###{collection_metadata["title"]}'
#             ],
#             "resource_metadata": resource_metadata
#         }
#
#         passages.append(document_passage)
#         app.index_stats["passages"] += 1
#         report_passages_indexation(app, resource_id, passage_id)
#
#     # Add all passages by collection to a JSONL file
#     if passages:
#         collection_passages_jsonl_path = f"out/{collection_id}_passages.jsonl"
#         with open(collection_passages_jsonl_path, 'a', encoding='utf-8') as f:
#             for passage in passages:
#                 f.write(json.dumps(passage) + '\n')
#
#     # Create Resource document object
#     document = {
#         "type": "Resource",
#         "level": 0,
#         "resource_metadata": resource_metadata,
#         "collections": [{
#                 "collection_id": collection_metadata["id"],
#                 "collection_title": collection_metadata["title"],
#                 "path": collection_metadata["path"],
#                 "path_ids": collection_metadata["path_ids"],
#                 "level": collection_metadata["level"],
#                 "dublincore": collection_metadata.get("dublincore", {}),
#             }],
#         "collection_facets": [
#             f'{collection_metadata["id"]}###{collection_metadata["title"]}'
#         ]
#     }
#
#     # Add all Resources by collection to a JSONL file
#     collection_documents_jsonl_path = f"out/{collection_id}_documents.jsonl"
#     with open(collection_documents_jsonl_path, 'a', encoding='utf-8') as f:
#         f.write(json.dumps(document) + '\n')
#
#     app.index_stats['resources'] += 1
#     print(f"Document de la ressource écrit dans {collection_documents_jsonl_path}")
#
#     if not async_client_provided:
#         await client.aclose()

import httpx

async def fetch_collection(app, collection_id: str):
    """
    Fetch collection details from the DTS asynchronously.
    """
    dts_url = app.config["DTS_URL"]
    # Si on récupère la collection racine (root_collection_id), ne pas inclure `id`
    if len(collection_id) == 0:
        params = {}  # Pas de paramètres, on va chercher la collection DTS racine sans `id`
    else:
        params = {"id": collection_id}  # Utiliser l'ID pour d'autres collections

    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            response = await client.get(
                f"{dts_url}/collection",
                params=params
            )
            response.raise_for_status()
            return sanitize_dts_json(response.json(), app, collection_id)  # Returns the collection metadata
        except httpx.HTTPStatusError as e:
            print(f"⚠️ HTTP Error when fetching collection {collection_id}: {e}")
            report_collection_exception(app, collection_id, e, context="fetch_collection_http_error")
        except Exception as e:
            print(f"⚠️ General error when fetching collection {collection_id}: {e}")
            report_collection_exception(app, collection_id, e, context="fetch_collection_exception")
    return None


async def get_parent_collection(
    app, current_id, stop_at, stop_at_name, client=None, cache=None
):
    """
    Fetch the parent collection of `current_id` from the DTS API.

    Reuses `client` (created if None) and memoizes the result in `cache` keyed by
    current_id, including None on error, so shared ancestors are fetched once.
    Returns [parent_id, parent_label, title] or None.
    """
    dts_url = app.config["DTS_URL"]
    client = client or httpx.AsyncClient(timeout=30.0)
    if cache is not None and current_id in cache:
        return cache[current_id]

    try:
        # Fetch metadata for the current collection
        response = await client.get(f"{dts_url}/collection", params={"id": current_id, "nav": 'parents'})
        response.raise_for_status()  # Check for errors in the response

        # Parse response
        data = response.json()
        # Extract the parent ID from the metadata
        if data.get("member"):
            parent_id = data["member"][0]["@id"]
            parent_label = data["member"][0]['title']
        else:
            parent_id = stop_at
            parent_label = stop_at_name

        result = [parent_id, parent_label, data.get("title")] if parent_id else None
        if cache is not None:
            cache[current_id] = result
        return result

    except Exception as e:
        print(f"⚠️ Error fetching parent collection ID for {current_id}: {e}")
        if cache is not None:
            cache[current_id] = None
        return None  # In case of an error, return None


async def build_parent_chain(
    app,
    collection_id: str,
    stop_at: str | None = None,
    stop_at_name: str | None = None,
    client=None,
    cache=None,
) -> list[list[str]]:
    """
    Build the parent breadcrumb chain for a target collection.
    Stops if stop_at is reached (optional).
    Returns a list of collection_ids from root -> target.
    """
    chain = []
    chain_label = []
    current_id = collection_id

    while current_id:
        if current_id in chain:
            # Prevent infinite loops
            break

        result = await get_parent_collection(app, current_id, stop_at, stop_at_name, client=client, cache=cache)
        if result is None:
            break
        chain.insert(0, current_id)  # prepend to have root -> target
        current_name = result[2]

        if current_id != stop_at:
            chain_label.insert(0, current_name)
        parent_id = result[0]
        parent_label = result[1]
        if stop_at and parent_id == stop_at:
            chain.insert(0, parent_id)
            chain_label.insert(0, parent_label)
            break
        current_id = parent_id

    return [chain, chain_label]


# Prefix that keeps this cache apart from get_parent_collection's per-id entries
ANCESTOR_MEMBERS_CACHE_PREFIX = "members:"


async def get_collection_members(app, collection_id, client=None, cache=None) -> list[dict] | None:
    """
    Fetch the `member` list of a collection from the DTS API.

    Memoizes in `cache` under a prefixed key, because get_parent_collection
    stores a breadcrumb under the bare collection id. Returns None on error
    (also cached, so a failing ancestor is requested once).
    """
    dts_url = app.config["DTS_URL"]
    client = client or httpx.AsyncClient(timeout=30.0)
    key = ANCESTOR_MEMBERS_CACHE_PREFIX + collection_id
    if cache is not None and key in cache:
        return cache[key]

    try:
        response = await client.get(f"{dts_url}/collection", params={"id": collection_id})
        response.raise_for_status()
        members = response.json().get("member") or []
    except Exception as e:
        print(f"⚠️ Error fetching members of collection {collection_id}: {e}")
        report_collection_exception(app, collection_id, e, context="ancestor_members_http_error")
        members = None

    if cache is not None:
        cache[key] = members
    return members


async def fetch_ancestor_positions(app, chain: list[str], *, client, cache) -> dict[str, int]:
    """
    Position of each collection of `chain` (root -> target) among its parent's members.

    Returns {child_id: position}, position being the 1-based index of child_id
    in its parent's `member` list. A member absent from a parent, or a parent
    whose members cannot be fetched, is left out rather than raising.
    """
    positions = {}

    for parent_id, child_id in itertools.pairwise(chain):
        members = await get_collection_members(app, parent_id, client=client, cache=cache)

        for position, member in enumerate(members or [], start=1):
            if isinstance(member, dict) and member.get("@id") == child_id:
                positions[child_id] = position
                break

    return positions


def reachable_chains(app, targets, chains, root_collection_id):
    """
    Keep the parent chains of the targeted collections that reach the root.

    A collection unknown to the DTS, or whose ancestry breaks before the root,
    has no place in the tree: it is reported and skipped, so that the other
    targeted collections are still indexed.
    """
    reachable = []

    for collection_id, (chain, chain_label) in zip(targets, chains):
        if len(chain) < 2 or chain[0] != root_collection_id:
            message = f"collection {collection_id} not found under {root_collection_id}"
            print(f"⚠️ Collection {collection_id} introuvable sous {root_collection_id} : ignorée")
            report_collection_exception(app, collection_id, LookupError(message), context="target_collection_not_found")
            continue

        reachable.append((chain, chain_label))

    return reachable


async def fetch_walk_root(
    app,
    collection_ids: list[str],
    root_collection_id: str,
    *,
    client: httpx.AsyncClient,
    cache: dict,
) -> str:
    """
    Return the highest ancestor shared by the targeted collections, strictly below
    `root_collection_id`, so that a targeted indexing walks only the relevant subtree.

    Targets unknown to the DTS are reported and skipped. Falls back to
    `root_collection_id` when no target is left or when the shared ancestor cannot be
    determined, which keeps the full walk correct.
    """
    if not collection_ids:
        return root_collection_id

    targets = sorted(collection_ids)
    chains = await asyncio.gather(
        *(
            build_parent_chain(
                app,
                coll,
                stop_at=root_collection_id,
                stop_at_name=app.config["TARGET_COLLECTION_NAME"],
                client=client,
                cache=cache,
            )
            for coll in targets
        )
    )
    reachable = reachable_chains(app, targets, chains, root_collection_id)
    if not reachable or not all(
        chain[0] == root_collection_id for chain, _ in reachable
    ):
        return root_collection_id

    # The walk root is an ancestor of the targets but never the root itself: drop both
    # ends. A target that is a direct child of the root has no ancestor to walk from,
    # so it becomes the walk root, which indexes exactly the same subtree.
    branches = [chain[1:] for chain, _ in reachable]
    candidates = [branch[:-1] or branch for branch in branches]

    prefix = candidates[0]
    for branch in candidates[1:]:
        common = []
        for a, b in zip(prefix, branch):
            if a != b:
                break
            common.append(a)
        prefix = common

    return prefix[-1] if prefix else root_collection_id


def walk_root_context(chain: list[str], chain_label: list[str], positions: dict[str, int]) -> dict:
    """
    Context the crawl needs to start at `chain[-1]` as if it descended from `chain[0]`.

    `chain_label` holds the titles root -> walk root; `positions` the rank of each
    child among its parent members. The parent path/metadata is that of `chain[-2]`,
    whose corpus order is built like extract_metadata builds it: the root crawled at
    position 1, then each intermediate ancestor at its own rank.
    """
    parent_path = " > ".join(chain_label[:-1]) or None

    return {
        "parent_id": chain[-2],
        "parent_path": parent_path,
        "parent_path_ids": chain[:-1],
        "parent_corpus_order": "/".join(
            [corpus_order_segment(1)]
            + [corpus_order_segment(positions[cid]) for cid in chain[1:-1]]
        )
        or None,
        "position": positions[chain[-1]],
    }


async def resource_worker(
    queue: asyncio.Queue,
    app,
    client: httpx.AsyncClient,
):
    while True:

        item = await queue.get()

        if item is None:
            queue.task_done()
            break

        try:
            await index_resource_passages_async(
                app=app,
                resource_id=item["resource_id"],
                collections=item["collections"],
                resource_metadata=item["resource_metadata"],
                client=client
            )

        except Exception as e:
            print(
                f"⚠️ Worker error on resource {item['resource_id']}: {e}"
            )

        finally:
            queue.task_done()


# async def crawl_branch(app, chain: list[str], chain_label: list[str], collection_index: str, target_collections: set | None, visited: set, semaphore: asyncio.Semaphore, resource_queue: asyncio.Queue | None = None, parent_id=None, parent_path=None, parent_path_ids=None,
#     in_target_branch=False):
#     """
#     Crawl a single branch of collections from root -> target.
#     Only indexes collections in target_collections or non-excluded.
#     """
#     print('crawl_branch debug chain', chain)
#     print('crawl_branch debug chain_label', chain_label)
#     for collection_id in chain:
#         collection_id_lc = collection_id.lower()
#
#         is_target = (
#                 target_collections is not None
#                 and collection_id_lc in {c.lower() for c in target_collections}
#         )
#
#         in_target_branch = in_target_branch or is_target
#         print('crawl_branch debug target_collections, is_target, in_target_branch', collection_id, collection_id_lc, target_collections,
#               is_target, in_target_branch)
#         async with semaphore:
#             # Skip already visited collections
#             if collection_id in visited:
#                 continue
#             visited.add(collection_id)
#
#             # Fetch collection details
#             try:
#                 data = await fetch_collection(app, collection_id)  # async helper
#             except Exception as e:
#                 print(f"⚠️ Impossible de récupérer la collection {collection_id}: {e}")
#                 report_collection_exception(app, collection_id, e, context="crawl_branch_fetch")
#                 continue
#             print("data for collection_id", collection_id + '\n')
#
#             if not data or data.get("@type") != "Collection":
#                 continue
#
#             # Decide whether to index this collection
#             index_current = (
#                 collection_id_lc not in app.excluded_collections
#                 and (target_collections is None or in_target_branch)
#             )
#             print('index_current test ', collection_id_lc not in app.excluded_collections)
#             print('index_current test 2 ', target_collections is None)
#             print('index_current test 3 ', collection_id in chain)
#             print('index_current test 4 ', target_collections is None or in_target_branch)
#             print('index_current test for collection_id_lc ', collection_id_lc, index_current)
#
#             # Extract collection metadata and path_ids
#             collection_metadata = extract_metadata(
#             data,
#             parent_id=parent_id,
#             parent_path=parent_path,
#             parent_path_ids=parent_path_ids
#             )
#
#             collection_es_id = collection_metadata.get("id") or f"collection_{collection_id}"
#
#             if index_current:
#                 print('indexing collection index_current', index_current)
#                 await index_collection(app, collection_metadata)  # async helper: writes JSONL + stats
#
#             # Crawl members recursively
#             for member in data.get("member", []):
#                 member_type = member.get("@type")
#                 member_id = member.get("@id")
#                 member_chain_label = member.get("title")
#                 if not member_id:
#                     continue
#                 member_chain = [member_id]
#                 member_chain_label = [member_chain_label]
#                 print('recursive crawling member ', member_id)
#                 if member_type == "Collection":
#                     # Always (?) explore the branch for target collections
#
#                     print("looping throught member_id", member_id + '\n')
#
#                     # ── Exclusion explicite : coupe la branche sans requête HTTP ──
#                     if member_id.lower() in app.excluded_collections:
#                         print(f"Skipping excluded collection member: {member_id}")
#                         app.index_stats["excluded_collections"] = app.index_stats.get("excluded_collections", 0) + 1
#                         continue
#
#                     print('crawled member : ', member)
#                     await crawl_branch(
#                         app=app,
#                         chain=member_chain,
#                         chain_label= member_chain_label,
#                         collection_index=collection_index,
#                         target_collections=target_collections,
#                         visited=visited,
#                         semaphore=semaphore,
#                         resource_queue=resource_queue,
#                         parent_id=collection_es_id,
#                         parent_path=collection_metadata.get("path"),
#                         parent_path_ids=collection_metadata.get("path_ids"),
#                         in_target_branch = in_target_branch
#                     )
#
#                 elif member_type == "Resource":
#                     # Only index resources if parent or descendant is targeted
#                     if index_current:
#                         resource_metadata = extract_metadata(
#                             member,
#                             parent_id=parent_id,
#                             parent_path=collection_metadata.get("path"),
#                             parent_path_ids=collection_metadata.get("path_ids")
#                         )
#
#                         if resource_queue is not None:
#
#                             await resource_queue.put(
#                                 {
#                                     "resource_id": member_id,
#                                     "collections": [collection_metadata],
#                                     "resource_metadata": resource_metadata
#                                 }
#                             )
#
#                         else:
#
#                             await index_resource_passages_async(
#                                 app=app,
#                                 resource_id=member_id,
#                                 collections=[collection_metadata],
#                                 resource_metadata=resource_metadata
#                             )
#
# async def crawl_collection(app, collection_id: str, collection_index: str, target_collections: set | None = None, parent_id=None, parent_path=None, parent_path_ids=None):
#     """
#     Entry point to crawl collections.
#     Handles full tree or only branches leading to target_collections.
#     """
#     semaphore = asyncio.Semaphore(app.config.get("MAX_CONCURRENT_REQUESTS", 5))
#     visited = set()
#
#     resource_queue = asyncio.Queue(maxsize=200)
#
#     client = httpx.AsyncClient(
#         timeout=httpx.Timeout(
#             connect=10.0,
#             read=120.0,
#             write=30.0,
#             pool=30.0
#         ),
#         limits=httpx.Limits(
#             max_connections=10,
#             max_keepalive_connections=10
#         )
#     )
#
#     RESOURCE_WORKERS = app.config.get(
#         "RESOURCE_WORKERS",
#         5
#     )
#
#     workers = [
#         asyncio.create_task(
#             resource_worker(
#                 queue=resource_queue,
#                 app=app,
#                 client=client
#             )
#         )
#         for _ in range(RESOURCE_WORKERS)
#     ]
#
#     root_collection_id = app.config['TARGET_COLLECTION']
#     root_collection_name = app.config['TARGET_COLLECTION_NAME']
#
#     if target_collections:
#         tasks = []
#         for coll in target_collections:
#             # Build breadcrumb from root to target
#             print('crawl debug', root_collection_name)
#             result = await build_parent_chain(app, coll, stop_at=root_collection_id, stop_at_name=root_collection_name)
#             chain = result[0]
#             chain_label = result[1]
#             print('crawl_collection debug chain', chain)
#             print('crawl_collection debug chain_label', chain_label)
#             parent_id = chain[-2]
#             print('crawl_collection debug parent_id', parent_id)
#             tasks.append(crawl_branch(app, chain, chain_label, collection_index, target_collections, visited, semaphore, resource_queue, parent_id, parent_path, parent_path_ids))
#         await asyncio.gather(*tasks)
#
#         await resource_queue.join()
#
#         for _ in workers:
#             await resource_queue.put(None)
#
#         await asyncio.gather(*workers)
#
#         await client.aclose()
#
#     else:
#         # Full tree crawl
#         await crawl_branch(
#             app=app,
#             chain=[root_collection_id],
#             chain_label=[],
#             collection_index=collection_index,
#             target_collections=None,
#             visited=visited,
#             semaphore=semaphore,
#             resource_queue=resource_queue,
#             parent_id=root_collection_id,
#             parent_path=None,
#             parent_path_ids=None
#         )

async def crawl_branch(app, chain: list[str], chain_label: list[str], target_collections: set | None, visited: set, semaphore: asyncio.Semaphore, resource_queue: asyncio.Queue | None = None, parent_id=None, parent_path=None, parent_path_ids=None,
    in_target_branch=False, parent_corpus_order=None, position=1):
    """
    Crawl a single branch of collections from root -> target.
    Only indexes collections in target_collections or non-excluded.
    """

    print('crawl_branch debug chain', chain)
    print('crawl_branch debug chain_label', chain_label)

    # ─────────────────────────────────────────────
    # Thunderdots lookup tables (ONE TIME BUILD)
    # ─────────────────────────────────────────────
    collection_results = {
        c.get("@id") or c.get("id"): c
        for c in app.thunderdots_results.get("collection_results", [])
        if c.get("@id") or c.get("id")
    }

    resource_results = {
        r.get("@id") or r.get("id"): {
            **r,
            "path": r.get("path") or [],
            "path_ids": r.get("path_ids") or []
        }
        for r in app.thunderdots_results.get("resource_results", [])
    }

    for collection_id in chain:
        collection_id_lc = collection_id.lower()

        is_target = (
                target_collections is not None
                and collection_id_lc in {c.lower() for c in target_collections}
        )

        in_target_branch = in_target_branch or is_target

        print(
            'crawl_branch debug target_collections, is_target, in_target_branch',
            collection_id,
            collection_id_lc,
            target_collections,
            is_target,
            in_target_branch
        )

        async with semaphore:

            if collection_id in visited:
                continue
            visited.add(collection_id)

            # ─────────────────────────────
            # REPLACEMENT FETCH_COLLECTION
            # ─────────────────────────────
            data = collection_results.get(collection_id)

            if not data or data.get("@type") != "Collection":
                continue

            print("data for collection_id", collection_id + '\n')

            index_current = (
                collection_id_lc not in app.excluded_collections
                and (target_collections is None or in_target_branch)
            )

            print('index_current test ', collection_id_lc not in app.excluded_collections)
            print('index_current test 2 ', target_collections is None)
            print('index_current test 3 ', collection_id in chain)
            print('index_current test 4 ', target_collections is None or in_target_branch)
            print('index_current test for collection_id_lc ', collection_id_lc, index_current)

            collection_metadata = extract_metadata(
                data,
                parent_id=parent_id,
                parent_path=parent_path,
                parent_path_ids=parent_path_ids,
                parent_corpus_order=parent_corpus_order,
                position=position
            )

            collection_es_id = collection_metadata.get("id") or f"collection_{collection_id}"

            if index_current:
                # The root target collection itself is not counted
                if collection_metadata.get("id", "").lower() != app.config.get("TARGET_COLLECTION", "").lower():
                    if collection_metadata.get("parent_id", "").lower() == app.config.get("TARGET_COLLECTION", "").lower():
                        app.index_stats["projects"] += 1
                    else:
                        app.index_stats["collections"] += 1

            # ─────────────────────────────
            # MEMBERS LOOP (UNCHANGED LOGIC)
            # ─────────────────────────────
            for member_position, member in enumerate(data.get("member", []), start=1):

                member_type = member.get("@type")
                member_id = member.get("@id")
                member_chain_label = member.get("title")

                if not member_id:
                    continue

                member_chain = [member_id]
                member_chain_label = [member_chain_label]

                print('recursive crawling member ', member_id)

                if member_type == "Collection":

                    print("looping throught member_id", member_id + '\n')

                    if member_id.lower() in app.excluded_collections:
                        print(f"Skipping excluded collection member: {member_id}")
                        app.index_stats["excluded_collections"] = app.index_stats.get("excluded_collections", 0) + 1
                        continue

                    print('crawled member : ', member)

                    await crawl_branch(
                        app=app,
                        chain=member_chain,
                        chain_label=member_chain_label,
                        target_collections=target_collections,
                        visited=visited,
                        semaphore=semaphore,
                        resource_queue=resource_queue,
                        parent_id=collection_es_id,
                        parent_path=collection_metadata.get("path"),
                        parent_path_ids=collection_metadata.get("path_ids"),
                        in_target_branch=in_target_branch,
                        parent_corpus_order=collection_metadata.get("corpus_order"),
                        position=member_position
                    )

                elif member_type == "Resource":

                    if index_current:

                        # ─────────────────────────────
                        # REPLACEMENT extract_metadata RESOURCE
                        # ─────────────────────────────
                        data = resource_results.get(member_id)

                        # ThunderDots omits a resource whose TEI document does
                        # not parse; skipping one must not abort the whole crawl.
                        if not data:
                            print(f"Skipped resource absent from ThunderDots results: {member_id}")
                            continue

                        # injection du contexte crawl (inchangé fonctionnellement)

                        resource_metadata = extract_metadata(
                            data,
                            parent_id=parent_id,
                            parent_path=collection_metadata.get("path"),
                            parent_path_ids=collection_metadata.get("path_ids"),
                            parent_corpus_order=collection_metadata.get("corpus_order"),
                            position=member_position
                        )

                        #10juillet resource_metadata = extract_metadata(
                        #     data,
                        #     parent_id=parent_id,
                        #     parent_path=collection_metadata.get("path"),
                        #     parent_path_ids=collection_metadata.get("path_ids")
                        # )

                        # resource_metadata = {
                        #     **data,
                        #     "parent_id": parent_id,
                        #     "parent_path": collection_metadata.get("path"),
                        #     "parent_path_ids": collection_metadata.get("path_ids")
                        # }

                        if resource_queue is not None:

                            await resource_queue.put(
                                {
                                    "resource_id": member_id,
                                    "collections": [collection_metadata],
                                    "resource_metadata": resource_metadata
                                }
                            )

                        else:

                            await index_resource_passages_async(
                                app=app,
                                resource_id=member_id,
                                collections=[collection_metadata],
                                resource_metadata=resource_metadata
                            )


async def crawl_collection(app, collection_id: str, target_collections: set | None = None, parent_id=None, parent_path=None, parent_path_ids=None, parent_corpus_order=None, position=1):
    """
    Entry point to crawl collections.
    Handles full tree or only branches leading to target_collections.
    """
    semaphore = asyncio.Semaphore(app.config.get("MAX_CONCURRENT_REQUESTS", 5))
    visited = set()

    resource_queue = asyncio.Queue(maxsize=200)

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=10.0,
            read=120.0,
            write=30.0,
            pool=30.0
        ),
        limits=httpx.Limits(
            max_connections=10,
            max_keepalive_connections=10
        )
    )

    RESOURCE_WORKERS = app.config.get(
        "RESOURCE_WORKERS",
        5
    )

    workers = [
        asyncio.create_task(
            resource_worker(
                queue=resource_queue,
                app=app,
                client=client
            )
        )
        for _ in range(RESOURCE_WORKERS)
    ]

    root_collection_id = app.config['TARGET_COLLECTION']
    root_collection_name = app.config['TARGET_COLLECTION_NAME']

    if target_collections:
        tasks = []
        cache = {}
        targets = sorted(target_collections)
        chains = await asyncio.gather(*(
            build_parent_chain(app, coll, stop_at=root_collection_id, stop_at_name=root_collection_name, client=client, cache=cache)
            for coll in targets
        ))
        # The walk started below the root, so the crawl starts at the walk root:
        # drop the ancestors listed by parent_path_ids, whose context is passed down.
        offset = len(parent_path_ids or [])
        for chain, chain_label in reachable_chains(app, targets, chains, root_collection_id):
            tasks.append(
                crawl_branch(
                    app=app,
                    chain=chain[offset:],
                    chain_label=chain_label[offset:],
                    target_collections=target_collections,
                    visited=visited,
                    semaphore=semaphore,
                    resource_queue=resource_queue,
                    parent_id=parent_id,
                    parent_path=parent_path,
                    parent_path_ids=parent_path_ids,
                    parent_corpus_order=parent_corpus_order,
                    position=position,
                )
            )
        await asyncio.gather(*tasks)

    else:
        # Full tree crawl
        await crawl_branch(
            app=app,
            chain=[root_collection_id],
            chain_label=[],
            target_collections=None,
            visited=visited,
            semaphore=semaphore,
            resource_queue=resource_queue,
            parent_id=root_collection_id,
            parent_path=None,
            parent_path_ids=None
        )

    await resource_queue.join()

    for _ in workers:
        await resource_queue.put(None)

    await asyncio.gather(*workers)

    await client.aclose()


def build_fragment_params(app) -> dict:
    """
    fragment_params passed to ThunderDots.

    With at least one metadata source, ThunderDots (temporal_index="auto")
    computes a temporal index per fragment from the fragment's own metadata.
    FRAGMENT_TEMPORAL_XPATH, evaluated relative to each fragment, adds the
    TEI dates (@when, @notBefore/@notAfter, @from/@to or text) under "tei".
    """
    fragment_params = {
        "metadata_dublincore": None,
        "metadata_extensions": None,
    }

    temporal_xpath = app.config.get("FRAGMENT_TEMPORAL_XPATH")

    if temporal_xpath:
        fragment_params["temporal_xpath"] = temporal_xpath

    return fragment_params


async def dotsplorer(app, collections):
    """
        Commande principale d'indexation :
        - Purge /out
        - Crawl des collections et resources
        - Écriture des fichiers JSONL
        - Indexation Elasticsearch via index_jsonl()
        - Optionally, limit indexing to specific collections with --collections.
    """
    # Purge previous DTS fetch result (/out folder)
    out_dir = os.path.join(os.getcwd(), "out")
    if not os.path.exists(out_dir):
        os.makedirs(out_dir, exist_ok=True)
    for filename in os.listdir(out_dir):
        file_path = os.path.join(out_dir, filename)
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
        except Exception as e:
            print(f"⚠️ Impossible to purge {file_path}: {e}")
    print("Folder /out purged prior fetching/crawl DTS")

    # Crawl DTS collections to extract collection/resource/fragment data for indexing
    try:
        # collection racine DTS
        root_collection_id = app.config['TARGET_COLLECTION'] or ""
        print('dosplorer TARGET_COLLECTION', app.config['TARGET_COLLECTION'], root_collection_id, len(root_collection_id))
        if len(root_collection_id) == 0:
            dts_root_collection = await fetch_collection(app, "")
            print('dosplorer dts_root_collection response', dts_root_collection)
            app.config['TARGET_COLLECTION'] = dts_root_collection["@id"]
            app.config['TARGET_COLLECTION_NAME'] = dts_root_collection["title"]
        else:
            root_collection = await fetch_collection(app, root_collection_id)
            app.config['TARGET_COLLECTION_NAME'] = root_collection["title"]
        root_collection_id = app.config['TARGET_COLLECTION']
        print('dosplorer root_collection_id', root_collection_id, app.config['TARGET_COLLECTION_NAME'])
        print("Crawling DTS collections and resources from root_collection_id: ", root_collection_id, app.config['TARGET_COLLECTION_NAME'])

        # collection exclusion
        settings_excluded = load_excluded_collections_from_settings(
            app.config.get("CUSTOM_SETTINGS_PATH")
        )
        print("A custom setting folder was defined: ", app.config.get("CUSTOM_SETTINGS_PATH"))
        print("These settings will exclude the following collections ids: ", settings_excluded)

        manual_excluded = app.config.get("ADDITIONAL_EXCLUDED_COLLECTIONS")
        print("You have manually also excluded the following collections ids:", manual_excluded)

        # ThunderDots compares exclusions exactly (ids as provided), while the crawl
        # checks lower-cased ids, so keep both forms.
        raw_excluded = settings_excluded | set(manual_excluded or [])

        app.excluded_collections = {c.lower() for c in raw_excluded}

        # split et suppression des espaces autour
        target_collections = (
            {c.strip() for c in collections.split(",") if c.strip()}
            if collections
            else None  # tout indexer
        )
        if target_collections:
            print(f"Collections ciblées pour l'indexation: {target_collections}")

        # statistiques partagées du run d'indexation
        app.index_stats = {
            "projects": 0,  # collections sans parent
            "collections": 0,  # collections avec parent
            "excluded_collections": 0, # collections exclues
            "resources": 0,
            "passages": 0,
            "bulk_es_errors": 0
        }

        start_time = time.perf_counter()

        print("Crawling DTS collections and resources from root_collection_id …", root_collection_id)
        # fichiers horodatés (calculés après que app soit créé)
        csv_paths = get_indexation_csv_paths(app)

        # création des fichiers de reporting vides avec header
        ensure_csv_file(csv_paths["document_exceptions"], [
            "timestamp", "resource_id", "passage_id", "error_type", "error_message", "context"
        ])
        ensure_csv_file(csv_paths["document_no_text"], [
            "timestamp", "resource_id", "passage_id", "citeType", "level", "reason", "context"
        ])
        ensure_csv_file(csv_paths["collection_exceptions"], [
            "timestamp", "collection_id", "error_type", "error_message", "context"
        ])
        ensure_csv_file(csv_paths["indexed_passages_report"], [
            "timestamp", "resource_id", "passage_id"
        ])

        from thunderdots import ThunderDots
        print("Building Thunderdots global graph...")

        # A targeted indexing only walks the branch leading to its targets: walking
        # the whole corpus from the root wastes the fetch and returns collections
        # the crawl will ignore anyway.
        # Context the crawl starts from: the target collection itself, see walk_root_context
        walk_context = {
            "parent_id": None,
            "parent_path": None,
            "parent_path_ids": None,
            "parent_corpus_order": None,
            "position": 1,
        }
        async with httpx.AsyncClient(timeout=30.0) as walk_client:
            walk_root = await fetch_walk_root(
                app,
                list(target_collections or []),
                root_collection_id,
                client=walk_client,
                cache={},
            )

            # A walk started below the root never crawls the ancestors of the walk
            # root: the crawl receives them as its starting context, as if it had
            # descended from the root, so paths and corpus order stay identical.
            if walk_root.lower() != root_collection_id.lower():
                chain, chain_label = await build_parent_chain(
                    app,
                    walk_root,
                    stop_at=root_collection_id,
                    stop_at_name=app.config["TARGET_COLLECTION_NAME"],
                    client=walk_client,
                    cache={},
                )
                if len(chain) < 2 or chain[0] != root_collection_id:
                    print(f"⚠️ Parent chain of {walk_root} does not reach {root_collection_id}")
                    report_collection_exception(
                        app,
                        walk_root,
                        LookupError(f"parent chain does not reach {root_collection_id}"),
                        context="walk_root_parent_chain_not_found",
                    )
                    walk_root = root_collection_id
                else:
                    positions = await fetch_ancestor_positions(
                        app, chain, client=walk_client, cache={}
                    )
                    first_missing = next(
                        (cid for cid in chain[1:] if cid not in positions), None
                    )
                    if first_missing:
                        print(f"⚠️ Position of {first_missing} in its parent is unknown")
                        report_collection_exception(
                            app,
                            first_missing,
                            LookupError("ancestor position not found"),
                            context="walk_root_position_not_found",
                        )
                        walk_root = root_collection_id
                    else:
                        walk_context = walk_root_context(chain, chain_label, positions)
        if walk_root != root_collection_id:
            print(
                f"ThunderDots walk limited to {walk_root} "
                f"(target collection {root_collection_id})"
            )

        td = ThunderDots(
            endpoint_dts=app.config['DTS_URL'],
            collection_params={
                "collection_id": walk_root,
                "excluded_ids": raw_excluded,
                "metadata_dublincore": None,
                "metadata_extensions": None,
            },
            resource_params={
                "fragment_mode": "navigation",
                "metadata_dublincore": None,
                "metadata_extensions": None,
                "add_head_to_content": False,
            },
            fragment_params=build_fragment_params(app),
        )

        td.fetch()
        td_results = td.results()

        elastic_docs = td.to_elastic_documents(
            include_fragments=False
        )

        # A walk started below the root never emits the ancestors of the walk root;
        # their context is injected at crawl time, so the root itself is only needed
        # by a full walk starting at the root.
        collection_results = td_results.setdefault("collection_results", [])
        root_present = any(
            (c.get("@id") or c.get("id")) == root_collection_id
            for c in collection_results
        )
        if walk_root == root_collection_id and not root_present:
            root_node = await fetch_collection(app, root_collection_id)
            if root_node:
                collection_results.append(root_node)
                print(f"Root collection {root_collection_id} injected in ThunderDots results")

        # on le garde globalement accessible pour les facettes / autocomplete
        app.thunderdots_results = td_results

        app.thunderdots_temporal = {
            doc["id"]: doc.get("temporal", {})
            for doc in elastic_docs
        }

        print("Thunderdots graph built")

        await crawl_collection(
            app=app,
            collection_id=root_collection_id,
            target_collections=target_collections,
            **walk_context
        )
        # ─────────────────────────────
        # Résumé de fin d’indexation
        # ─────────────────────────────

        doc_errors = count_csv_rows(csv_paths["document_exceptions"])
        doc_no_text = count_csv_rows(csv_paths["document_no_text"])
        collection_errors = count_csv_rows(csv_paths["collection_exceptions"])

        end_time = time.perf_counter()
        duration = format_duration(end_time - start_time)

        stats = app.index_stats

        target = app.config.get("TARGET_COLLECTION")
        print('dosplorer target', target)

        if target:
            title = f"📊  Résumé du crawler de la collection cible {target}"
        else:
            title = "📊  Résumé du crawler"

        print("\n" + "=" * 60)
        print(title)
        print("=" * 60)
        print(f"🗂️  Projets (collections racine) : {stats['projects']}")
        print(f"📁  Sous-collections             : {stats['collections']}")
        print(f"📄  Resources crawlées           : {stats['resources']}")
        print(f"🧩  Passages crawlées            : {stats['passages']}")
        print(f"📁  Collections exclues          : {stats['excluded_collections']}")
        print("────────────────────────")
        print(f"📄  Passages en erreur           : {doc_errors}")
        print(f"📄  Passages sans texte          : {doc_no_text}")
        print(f"🗂️  Collections en erreur        : {collection_errors}")
        print("────────────────────────")
        print(f"🕒  Timestamp du crawler             : {ts}")
        print(f"⏱️  Durée totale du crawler          : {duration}")
        print("=" * 60 + "\n")
        #print("DTS collections and documents indexed successfully.")

    except Exception as e:
        print('Indexation error (collections): ', str(e))
        # The caller must know: a failed crawl purges nothing
        raise

def make_cli():
    """ Creates a Command Line Interface for everydays tasks

    :return: Click groum
    """

    @click.group()
    @click.option('--config', default="staging", type=click.Choice(["local", "staging", "prod"]), help="select appropriate .yml file to use", show_default=True)
    @click.pass_context
    def cli(ctx, config):
        config_dict = load_config(config)
        ctx.obj = CLIContext(config_dict)

    @click.command("search")
    @click.argument('query')
    @click.option('--indexes', required=False, default=None, help="index names separated by a comma")
    @click.option('-t', '--term', is_flag=True, help="use a term instead of a whole query")
    @click.pass_obj
    def search(cli_ctx: CLIContext, query, indexes, term):
        """
        Perform a search using the provided query. Use --term or -t to simply search a term.
        """
        app = cli_ctx.app
        indexes = indexes or app.all_indexes

        if term:
            es_query = {
                "query_string": {
                    "query": query
                }
            }
        else:
            es_query = {
                "match": {
                    "content": query
                }
            }

        result = app.elasticsearch.search(
            index=indexes,
            query=es_query
        )

        print("\n", "=" * 12, " RESULT ", "=" * 12)
        pprint.pprint(result)

    @click.command("update-conf")
    @click.option('--indexes', default=None, help="index names separated by a comma")
    @click.option('--rebuild', is_flag=True, help="truncate the index before updating its configuration")
    @click.pass_obj
    def update_conf(cli_ctx: CLIContext, indexes, rebuild):
        """
        Update the index configuration and mappings
        """
        update_conf_internal(cli_ctx, indexes=indexes, rebuild=rebuild)

    @click.command("delete")
    @click.option('--indexes', required=True, help="index names separated by a comma")
    @click.pass_obj
    def delete_indexes(cli_ctx: CLIContext, indexes):
        """
        Delete the indexes
        """
        app = cli_ctx.app
        indexes = indexes or app.all_indexes

        for name in indexes.split(','):
            delete_index(app, name.strip())

    @click.command("index")
    @click.option("--collections", "-c", default=None,
                  help="Comma separated collection ids to index, ex: coll1, coll2,coll3")
    @click.pass_obj
    def index(cli_ctx: CLIContext, collections):
        """
            Commande principale d'indexation :
            - Purge /out
            - Crawl des collections et resources
            - Écriture des fichiers JSONL
            - Indexation Elasticsearch via index_jsonl()
                - passages (FRAGMENT_INDEX)
                - documents (RESOURCE_INDEX)
            - Optionally, limit indexing to specific collections with --collections.
        """

       # crawler and extract DTS data
        app = cli_ctx.app
        es = app.elasticsearch
        doc_index = app.config["FRAGMENT_INDEX"]
        resource_index = app.config["RESOURCE_INDEX"]
        print('index collections:', collections)
        print('index _index_name:', app.config['FRAGMENT_INDEX'])
        print('index _index_name:', app.config['RESOURCE_INDEX'])
        crawl_failed = False
        try:
            asyncio.run(dotsplorer(
                app=app,
                collections=collections
            ))

        except Exception as e:
            crawl_failed = True
            print('dotsplorer error (collections): ', str(e))


        # Indexation ES
        # try:
        for index_name in (doc_index, resource_index):
            if not es.indices.exists(index=index_name):
                print(f"⚠️ Index {index_name} not found → creating with correct mapping")
                # Appel positionnel correct pour update_conf
                update_conf_internal(cli_ctx, indexes=index_name, rebuild=True)
            else:
                print(f"✅ Index {index_name} exists, nothing to do for mapping")
                warn_on_mapping_drift(app, es, index_name)
        # except Exception as e:
        #     print(f"❌ Erreur lors de la vérification ou création de l’index {doc_index}: {e}")
        #     return

        out_dir = os.path.join(os.getcwd(), "out")
        if not os.path.exists(out_dir):
            print("⚠️ Aucun dossier /out trouvé.")
            return

        # Lister tous les fichiers JSONL dans /out
        all_files = [f for f in os.listdir(out_dir) if f.endswith(".jsonl")]

        # Purge only once the crawl has produced something to index: a failed
        # crawl must not empty the collections it was meant to refresh.
        collection_ids = split_collection_ids(collections)
        if collection_ids:
            if not all_files:
                print("⚠️ Aucun fichier JSONL produit par le crawl : purge et indexation annulées.")
                return
            if crawl_failed:
                print("⚠️ Crawl interrompu : pas de purge, les documents déjà indexés sont conservés.")
            else:
                purge_collections(app, es, collection_ids)

        # Union the collections of every resource before indexing: otherwise
        # the last branch written overwrites the branches seen before it.
        collection_scopes = collect_resource_collection_scopes(out_dir)
        multi_parent = sum(
            1 for scope in collection_scopes.values()
            if len(scope["collections"]) > 1
        )
        print(
            f"Portée des collections : {len(collection_scopes)} ressources, "
            f"dont {multi_parent} rattachées à plusieurs collections"
        )

        # -----------------------------
        # 1 Indexer les passages
        # -----------------------------
        start_fragments_indexation = time.perf_counter()
        counts = new_indexation_counts()

        passage_files = [f for f in all_files if f.endswith("_passages.jsonl")]
        for passage_file in passage_files:
            path = os.path.join(out_dir, passage_file)
            with open(path, "r", encoding="utf-8") as f:
                # One bulk request for a whole collection can exceed the ES request size limit
                for lines in bulk_chunks(f):
                    bulk_actions = []
                    for line in lines:
                        try:
                            doc = json.loads(line)
                            apply_collection_scope(doc, collection_scopes)

                            bulk_actions.append({"index": {"_index": app.config["FRAGMENT_INDEX"],
                                                           "_id": f'{doc["resource_id"]}::{doc["passage_id"]}'}})
                            bulk_actions.append(doc)

                            # bulk_actions.append({
                            #     "update": {
                            #         "_index": app.config["FRAGMENT_INDEX"],
                            #         "_id": f'{doc["resource_id"]}::{doc["passage_id"]}'
                            #     }
                            # })
                            #
                            # bulk_actions.append({
                            #     "scripted_upsert": True,
                            #     "script": {
                            #         "lang": "painless",
                            #         "source": MERGE_COLLECTIONS_SCRIPT,
                            #         "params": {
                            #             "collections": doc.get("collections", [])
                            #         }
                            #     },
                            #     "upsert": doc
                            # })
                        except Exception as e:
                            record_failure(counts, "passages", error_reason(e))
                            report_passage_indexation_errors(
                                app,
                                resource_id=doc.get("resource_id", "*"),
                                passage_id=doc.get("passage_id", "*"),
                                error=e
                            )
                    if bulk_actions:
                        try:
                            response = app.elasticsearch.bulk(body=bulk_actions, refresh=False)
                        except Exception as e:
                            # The whole request failed: none of its passages is indexed
                            for _ in range(len(bulk_actions) // 2):
                                record_failure(counts, "passages", error_reason(e))
                            report_passage_indexation_errors(app, resource_id="*", passage_id="*", error=e)
                        else:
                            for item in response.get("items", []):
                                if "error" not in item.get("index", {}):
                                    counts["passages"]["indexed"] += 1
                            if response.get("errors"):
                                for item in response.get("items", []):
                                    action = item.get("index", {})
                                    if "error" in action:
                                        record_failure(counts, "passages", error_reason(action["error"]))
                                        es_id = action.get("_id", "")
                                        passage_id = es_id.split("::", 1)[1] if "::" in es_id else es_id
                                        resource_id = es_id.split("::", 1)[0] if "::" in es_id else "*"
                                        report_passage_indexation_errors(
                                            app,
                                            resource_id=resource_id,
                                            passage_id=passage_id,
                                            error=Exception(action["error"].get("reason", "ES bulk error"))
                                        )
                                app.index_stats["bulk_es_errors"] += 1
                    app.index_stats["passages_indexed"] = app.index_stats.get("passages_indexed", 0) + len(bulk_actions) // 2

        end_fragments_indexation = time.perf_counter()

        # -----------------------------
        # 2 Indexer les documents
        # -----------------------------
        start_documents_indexation = time.perf_counter()

        document_files = [f for f in all_files if f.endswith("_documents.jsonl")]
        # A multi-parent resource appears in several files: index it once,
        # carrying the union of its collections.
        indexed_resources = set()
        for document_file in document_files:
            path = os.path.join(out_dir, document_file)
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        doc = json.loads(line)

                        if doc.get("resource_id") in indexed_resources:
                            continue

                        apply_collection_scope(doc, collection_scopes)
                        app.elasticsearch.index(
                            index=app.config["RESOURCE_INDEX"],
                            id=doc["resource_metadata"]["id"],
                            body=doc
                        )
                        indexed_resources.add(doc.get("resource_id"))
                        app.index_stats["resources_indexed"] = app.index_stats.get("resources_indexed", 0) + 1
                        counts["resources"]["indexed"] += 1
                    except Exception as e:
                        record_failure(counts, "resources", error_reason(e))
                        report_resource_indexation_errors(app, resource_id=doc.get("resource_id", "*"), error=e)

        end_documents_indexation = time.perf_counter()

        timer_documents_indexation = end_documents_indexation - start_documents_indexation
        timer_fragments_indexation = end_fragments_indexation - start_fragments_indexation
        timer_total_indexation = timer_documents_indexation + timer_fragments_indexation

        # -----------------------------
        # Reporting des durées par phase
        # -----------------------------
        timing_csv = get_indexation_csv_paths(app)["timing"]
        _now = datetime.now(timezone.utc).isoformat()

        for _phase_id, _duration in (
            ("fragments_indexation", timer_fragments_indexation),
            ("documents_indexation", timer_documents_indexation),
            ("total_indexation", timer_total_indexation),
        ):
            report_timing(timing_csv, {
                "timestamp": _now,
                "level": "phase",
                "id": _phase_id,
                "parent_id": "total_indexation" if _phase_id != "total_indexation" else "",
                "duration_sec": round(_duration, 3),
                "duration_hms": format_duration(_duration),
            })

        csv_paths = get_indexation_csv_paths(app)
        print(format_indexation_summary(
            counts,
            durations={
                "documents": timer_documents_indexation,
                "fragments": timer_fragments_indexation,
                "total": timer_total_indexation,
            },
            reports=[csv_paths["passage_exceptions"], csv_paths["document_exceptions"]],
            purged_collections=collection_ids if not crawl_failed else [],
        ))

        # A failed run must fail for the shell and the scripts that chain it
        if has_failures(counts):
            raise SystemExit(1)



    cli.add_command(delete_indexes)
    cli.add_command(update_conf)
    cli.add_command(index)
    cli.add_command(search)
    return cli


def main():
    """Console entry point for the DoTS indexing CLI."""
    make_cli()()


if __name__ == "__main__":
    main()
