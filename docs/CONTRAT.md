# Contrat d'interface v1

Source de vérité partagée entre l'API, le worker, la plateforme et la CI. Toute modification passe par une PR relue par les rôles concernés.

**Validé par :** API ☐ · Worker ☐ · Plateforme ☑ · CI & Ops ☐

## 1. Ressources AWS (Floci)

| Élément | Valeur |
|---|---|
| Endpoint (dans le réseau Docker) | `http://floci:4566` |
| Région | `us-east-1` |
| Bucket S3 | `uploads` |
| Queue SQS | `jobs` |
| Dead-letter queue | `jobs-dlq` avec `maxReceiveCount=3` |
| Table DynamoDB | `results`, clé de partition `job_id` (String) |
| Clé des fichiers S3 | `<job_id>/<nom_du_fichier>` |

## 2. Message SQS (JSON, publié par l'API)

```json
{
  "job_id": "3f2b8c1e-5a4d-4c2e-9a1b-7d6e5f4a3b2c",
  "bucket": "uploads",
  "key": "3f2b8c1e-5a4d-4c2e-9a1b-7d6e5f4a3b2c/rapport.pdf",
  "filename": "rapport.pdf"
}
```

Tous les champs sont des chaînes de caractères. Le worker lit le fichier avec `bucket` et `key`.

## 3. Item DynamoDB (`results`)

| Attribut | Type | Écrit par | Remarque |
|---|---|---|---|
| `job_id` | S | API | Clé de partition (UUID v4) |
| `status` | S | API puis worker | `PENDING`, `DONE` ou `FAILED` |
| `filename` | S | API | Nom d'origine du fichier |
| `created_at` | S | API | Date ISO 8601 UTC |
| `lines` | N | worker | Nombre de lignes (si `DONE`) |
| `words` | N | worker | Nombre de mots (si `DONE`) |
| `bytes` | N | worker | Nombre d'octets (si `DONE`) |
| `sha256` | S | worker | Empreinte hexadécimale du fichier (si `DONE`) |
| `error` | S | worker | Motif de l'échec (si `FAILED`) |

L'API crée l'item en `PENDING` avant de publier le message. Le worker met l'item à jour, sans le recréer.

## 4. API HTTP (port 8000)

| Route | Requête | Réponses |
|---|---|---|
| `POST /upload` | `multipart/form-data`, champ `file` | `202` `{"job_id": "..."}` ; `400` fichier absent ; `413` fichier trop gros |
| `GET /status/<job_id>` | aucune | `200` l'item DynamoDB en JSON ; `404` job inconnu |
| `GET /healthz` | aucune | `200` `{"status": "ok"}` |
| `GET /metrics` | aucune | `200` format texte Prometheus |

Ordre dans `POST /upload` : écriture S3, puis item DynamoDB `PENDING`, puis message SQS, puis réponse `202`.

## 5. Gestion des erreurs du worker

| Cas | Décision |
|---|---|
| Succès | Écrire `DONE` avec `lines`, `words`, `bytes`, `sha256`, puis supprimer le message |
| Fichier S3 absent | Écrire `FAILED` avec `error`, puis supprimer le message (réessayer ne servirait à rien) |
| Message illisible (JSON invalide, champ manquant) | Ne pas supprimer le message : SQS le renvoie, et après 3 réceptions il part en `jobs-dlq` |

## 6. Métriques Prometheus

| Service | Port | Métriques |
|---|---|---|
| API | 8000 (`/metrics`) | `api_requests_total{route,status}`, `api_request_duration_seconds{route}` |
| Worker | 9100 (`/metrics`) | `worker_jobs_total{status="done\|failed"}`, `worker_job_duration_seconds` |

## 7. Configuration commune

| Variable | Défaut |
|---|---|
| `AWS_ENDPOINT_URL` | `http://floci:4566` |
| `AWS_REGION` | `us-east-1` |
| `BUCKET_NAME` | `uploads` |
| `QUEUE_NAME` | `jobs` |
| `TABLE_NAME` | `results` |

## 8. Secrets

- Docker secrets : `aws_access_key_id` et `aws_secret_access_key`.
- Lecture : fichiers `/run/secrets/aws_access_key_id` et `/run/secrets/aws_secret_access_key`.
- Si un secret est absent (mode Compose en développement) : repli sur les variables d'environnement `AWS_ACCESS_KEY_ID` et `AWS_SECRET_ACCESS_KEY`.
