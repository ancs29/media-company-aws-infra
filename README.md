# Media Company AWS Infrastructure

AWS CDK (Python) app that provisions the data platform for a media company: a medallion-style data lake (landing → bronze → silver → gold), the networking it runs in, Glue processing jobs orchestrated by managed Airflow (MWAA), a private Redshift Serverless warehouse, and a streaming pipeline for subscriber "unsubscribe" events.

## Architecture

The app deploys seven stacks, defined in [infra/stacks/](infra/stacks/) and wired together in [infra/app.py](infra/app.py).

### `DataStack` — [data_stack.py](infra/stacks/data_stack.py)

| Resource | Purpose |
| --- | --- |
| `LandingS3` bucket | Raw drop zone for incoming files |
| `BronzeS3` / `SilverS3` / `GoldS3` buckets | Medallion data lake layers |
| `ScriptsS3` bucket | Glue job scripts, deployed from [infra/glue/](infra/glue/) (placeholders) |
| Glue databases `bronze`, `silver`, `gold` | Data catalog databases, one per lake layer |

**Lake Formation** governs bronze, silver and gold. Landing holds raw files, not tables, so it stays on plain IAM.
- The CDK deploy role is added as a Lake Formation admin, so CloudFormation can create grants in this and later stacks. Full table access is enabled, so Glue Spark jobs can read and write whole tables with Lake Formation credentials.
- Each layer's bucket is registered without hybrid access mode, with its own role (`BronzeLocationRole`, `SilverLocationRole`, `GoldLocationRole`) allowed to list, read, write and delete in that bucket only. Lake Formation narrows the credentials it hands out to what each principal was granted.
- Tables in the three databases are created without the `IAMAllowedPrincipals` grant, so only Lake Formation grants give access to them.

### `NetworkStack` — [network_stack.py](infra/stacks/network_stack.py)

- VPC `10.0.0.0/16` across up to 3 AZs, with a `/24` subnet per AZ for each tier:
  - `public`
  - `private_egress` (outbound internet through NAT)
  - `private_isolated` (no internet access)
- A single NAT gateway, which saves cost but is not fault tolerant across AZs.
- An S3 gateway endpoint, so isolated subnets can still reach S3.
- A Glue interface endpoint (private DNS) in the isolated subnets, so Glue jobs there can reach the Glue API and Data Catalog.
- A Lake Formation interface endpoint (private DNS) in the isolated subnets, so Glue jobs there can get Lake Formation's S3 credentials for governed tables.
- Interface endpoints (private DNS) in the isolated subnets for MWAA, which has no NAT there: `airflow.api`, `airflow.env`, `airflow.ops` (MWAA control plane), `sqs` (Celery task queue), `logs` and `monitoring` (CloudWatch), `kms` (queue encryption).
- VPC flow logs.

### `StreamingStack` — [streaming_stack.py](infra/stacks/streaming_stack.py)

Depends on `NetworkStack` (the VPC).

```
Firehose (UnsubscribeStream) ──▶ UnsubscribeS3 ──(Object Created)──▶ EventBridge rule ──▶ UnsubscribeLambda
```

- **`UnsubscribeS3` bucket** holds the unsubscribe events delivered by Firehose. It is the only bucket with EventBridge notifications enabled.
- **Firehose delivery stream** writes unsubscribe events to `UnsubscribeS3`, logging to its own CloudWatch log group.
- **EventBridge rule** matches S3 `Object Created` events on the unsubscribe bucket.
- **Lambda** (`python3.14`, code in [infra/lambda/](infra/lambda/)) runs in the isolated subnets and has read access to the unsubscribe bucket. The handler in [unsubscribe_event.py](infra/lambda/unsubscribe_event.py) is currently a placeholder.
- **IAM**: explicit roles for Firehose, the Lambda and CDK's bucket-notifications helper, passed with `without_policy_updates()`.

### `ProcessingStack` — [processing_stack.py](infra/stacks/processing_stack.py)

Depends on `DataStack` (landing and scripts buckets, Glue databases) and `NetworkStack` (the VPC).

| Job | Glue connection | Flow |
| --- | --- | --- |
| `validate_api` | egress subnet (NAT) | external APIs → bronze |
| `validate` | isolated subnet | landing → bronze |
| `clean` | isolated subnet | bronze → silver |
| `curate` | isolated subnet | silver → gold |
| `aggregate` | isolated subnet | gold → gold |

- All five are PySpark ETL jobs (Glue 6.0) running placeholder scripts.
- Two `NETWORK` Glue connections share one security group with the self-referencing all-TCP rule Spark needs.
- One explicit IAM role per job, passed with `without_policy_updates()`.
- Coarse Lake Formation grants per job on the databases its flow uses: `DESCRIBE` on the database and, on all its tables, `SELECT` to read or `ALL` to write. Lake Formation hands out the S3 credentials, including deletes for writers, so jobs can overwrite partitions idempotently and expire old snapshots. The roles have no S3 access to the lake buckets; `validate` reads landing through IAM.
- Tables are Iceberg and are created outside the jobs: with no `glue:CreateTable` or `glue:DeleteTable` in IAM, no job can create or drop a table.

### `OrchestrationStack` — [orchestration_stack.py](infra/stacks/orchestration_stack.py)

Depends on `NetworkStack` (the VPC) and `ProcessingStack` (the Glue jobs).

- **MWAA environment** (Airflow 3.0.6, `mw1.micro`) in two isolated subnets, with a private-only web server. MWAA creates the endpoints for its own metadata database and web server; `NetworkStack` has the ones for the AWS services Airflow calls.
- **`DagsS3` bucket** (versioned, public access blocked, as MWAA requires). DAGs are deployed under `dags/` from [infra/dags/](infra/dags/) (placeholder), the same way as the Glue scripts.
- **Security group** with the self-referencing all-traffic rule MWAA requires.
- **IAM**: an explicit execution role with AWS's minimum MWAA permissions, scoped to this environment and bucket, plus starting and following runs of the five Glue jobs. No Lake Formation grants: Airflow never touches the lake's data. An explicit role for the DAG deployment helper, passed with `without_policy_updates()`.

### `ConsumerStack` — [consumer_stack.py](infra/stacks/consumer_stack.py)

Depends on `NetworkStack` (the VPC).

- Redshift Serverless namespace and workgroup, private (`publicly_accessible=False`) in the isolated subnets, with enhanced VPC routing.
- Admin password managed by Redshift in Secrets Manager.
- A Redshift Identity Center application, attached to the namespace, with its Lake Formation query integration enabled: analysts query as their Identity Center user (trusted identity propagation), and Lake Formation decides what of gold they see. Redshift prefixes their groups with `AWSIDC:`.
- `RedshiftIdcRole`, used by Redshift only to read the Identity Center instance and applications. No IAM role gives access to gold: gold is queried in place, with no COPY, through Lake Formation's grants.

### `BIStack` — [bi_stack.py](infra/stacks/bi_stack.py)

Depends on `DataStack` (gold database) and `ConsumerStack` (Redshift workgroup and Identity Center application).

```
analyst ─▶ Identity Center group bi-eu ─▶ access portal ─▶ Query Editor v2
        ─▶ Redshift (as the analyst) ─▶ Lake Formation ─▶ gold (grants to bi-eu)
```

- **Identity Center**:
  - per region (US, EU, APAC): a group, assigned to the account (with the permission set below) and to the Redshift application. Group membership is managed in Identity Center;
  - a Query Editor v2 Identity Center application;
  - one permission set for all analysts that only opens Query Editor v2 and connects to the workgroup. It gives no data access.
  - The instance ARN and identity store ID in [config.py](infra/config.py) are placeholders.
- **Lake Formation grants** (Lake Formation itself is set up in `DataStack`): each region's group gets `DESCRIBE` on the gold database and `SELECT` on all its tables. There are no tables yet, so there are no regional row rules.

Steps outside CDK:
1. **Connect Lake Formation to Identity Center** (`CreateLakeFormationIdentityCenterConfiguration`; no CloudFormation resource). Assumed done.
2. **Once gold tables exist**, create a data cell filter per region and table (`AWS::LakeFormation::DataCellsFilter`) that keeps that region's rows, and replace each group's `SELECT` on all tables with `SELECT` on its filters.
3. **In Redshift (SQL)**: create a role per group (`CREATE ROLE "AWSIDC:<group name>"`), create one external schema over the gold database with no IAM role (`CREATE EXTERNAL SCHEMA gold FROM DATA CATALOG DATABASE '<gold database>'`), and grant `USAGE` on it to the three roles.

## Project layout

```
.
├── infra/
│   ├── app.py              # CDK entry point: builds the seven stacks
│   ├── cdk.json            # CDK config (run cdk commands from this folder)
│   ├── config.py           # Per-environment account/region settings
│   ├── dags/               # Airflow DAGs (placeholder)
│   ├── glue/               # Glue job scripts (placeholders)
│   ├── lambda/             # Lambda function source code
│   └── stacks/             # Stack definitions
├── requirements.txt        # CDK runtime dependencies
└── requirements-dev.txt    # Test dependencies
```

## Prerequisites

- Python 3.x with `venv`
- Node.js and the AWS CDK CLI: `npm install -g aws-cdk`
- AWS credentials for the target account (for example `aws configure` or `AWS_PROFILE`)
- The target account/region bootstrapped once: `cdk bootstrap`

## Setup

From the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
```

## Environments

Environments are defined in [infra/config.py](infra/config.py) as `dev`, `uat` and `prod`, each with an AWS account and region. Choose one with the `env` context value. If you don't pass one, `dev` is used:

```bash
cdk deploy --all -c env=uat
```

To add an environment, add an entry to `ENVS` in `config.py`.

## Usage

Run all CDK commands from the `infra/` directory, because that's where `cdk.json` is:

```bash
cd infra
cdk ls                       # list stacks
cdk synth                    # generate CloudFormation templates
cdk diff -c env=dev          # compare with what's deployed
cdk deploy --all -c env=dev  # deploy all stacks
cdk destroy --all -c env=dev # tear down
```

CDK deploys the stacks in dependency order: `DataStack` and `NetworkStack` first, then `StreamingStack`, `ProcessingStack` and `ConsumerStack`, and `BIStack` and `OrchestrationStack` last.

`cdk synth` ends with "Synthesis finished with errors", but still writes every template. Both errors are expected:
- **No AWS credentials**: `NetworkStack` can't look up the account's availability zones, so it uses dummy AZs.
- **`CloudFormation-Validate::F3006`**: CDK's bundled list of resource types per region doesn't include `AWS::Redshift::RedshiftIdcApplication` (`ConsumerStack`) or `AWS::Redshift::QEV2IdcApplication` (`BIStack`) for eu-west-1. This is an offline check, not a check against AWS. These resource types are newer and the list may be behind. Since the project is never deployed, the error is left in place rather than acknowledged in code.

## Type checking

Lines that pass an IAM principal (`iam.ServicePrincipal(...)`) end with `# pyright: ignore[reportArgumentType]`. This is a false positive, not a bug in the code: CDK is written in TypeScript and its Python bindings are generated from it (jsii). In the generated Python, `ServicePrincipal.add_to_principal_policy` names its parameter `_statement` while the `IPrincipal` interface names it `statement`, so Pyright decides a `ServicePrincipal` is not an `IPrincipal`. The code runs and synthesizes correctly.

## Tests

There are no tests yet. Once there are, run them from the repository root:

```bash
pytest
```
